import os
import re
import time
import queue
import logging
import threading
import ipaddress
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from typing import Callable, Optional
from netmiko import ConnectHandler
from netmiko.exceptions import NetmikoTimeoutException, NetmikoAuthenticationException
from concurrent.futures import ThreadPoolExecutor

# ==============================================================================
# GLOBALS AND FLAGS
# ==============================================================================

stop_event = threading.Event()
active_connections = {}
connections_lock = threading.Lock()

# ==============================================================================
# Logging Configuration
# ==============================================================================

netmiko_logger = logging.getLogger("netmiko")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_PATH = os.path.join(PROJECT_ROOT, "copy-tftp-flash.log")
LOG_RETENTION_DAYS = 30
LOG_LEVEL = logging.INFO
LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

MASK = "********"
MIN_SECRET_LENGTH = 4

_DEVICE_LINE_START = r"(?:^|(?<=write_channel: b')|(?<=read_channel: ))[ \t\r]*"
_SECRET_TOKEN = r"[^\s'\\]+"
_SECRET_TO_EOL = r"[^\r\n'\\]+"

SENSITIVE_PATTERNS = [
    re.compile(rf"(?P<keep>{_DEVICE_LINE_START}{keep})(?P<secret>{secret})", re.IGNORECASE | re.MULTILINE)
    for keep, secret in (
        (r"enable\s+(?:password|secret)(?:\s+level\s+\d+)?(?:\s+\d{1,2})?\s+", _SECRET_TOKEN),
        (r"username\s+\S+.*?\b(?:password|secret)(?:\s+\d{1,2})?\s+", _SECRET_TOKEN),
        (r"snmp-server\s+community\s+", _SECRET_TOKEN),
        (r"snmp-server\s+user\s+\S+.*?\bauth\s+", _SECRET_TO_EOL),
        (r"(?:tacacs-server|radius-server)\s+.*?\bkey(?:\s+\d{1,2})?\s+", _SECRET_TOKEN),
        (r"key(?:-string)?(?!\s+chain)(?:\s+\d{1,2})?\s+", _SECRET_TOKEN),
    )
]


class LogSanitizer(logging.Filter):
    def __init__(self):
        super().__init__()
        self._secrets = set()
        self._lock = threading.Lock()

    def register(self, *values):
        with self._lock:
            self._secrets.update(v for v in values if v and len(v) >= MIN_SECRET_LENGTH)

    def clear(self):
        with self._lock:
            self._secrets.clear()

    def sanitize(self, text):
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            text = text.replace(secret, MASK)
        for pattern in SENSITIVE_PATTERNS:
            text = pattern.sub(lambda m: m.group("keep") + MASK, text)
        return text

    def filter(self, record):
        record.msg = self.sanitize(record.getMessage())
        record.args = None
        return True


def build_file_handler(log_path, backup_count=LOG_RETENTION_DAYS):
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    handler = TimedRotatingFileHandler(
        log_path,
        when="midnight",
        backupCount=backup_count,
        encoding="UTF-8",
        delay=True,
    )
    handler.setLevel(LOG_LEVEL)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    sanitizer = LogSanitizer()
    handler.addFilter(sanitizer)
    handler.parallelios_sanitizer = sanitizer
    return handler


def _sanitizers():
    return [
        h.parallelios_sanitizer
        for h in netmiko_logger.handlers
        if getattr(h, "parallelios_sanitizer", None) is not None
    ]


def setup_logging(log_path=LOG_PATH):
    for handler in list(netmiko_logger.handlers):
        if getattr(handler, "parallelios_sanitizer", None) is not None:
            netmiko_logger.removeHandler(handler)
            handler.close()
    netmiko_logger.setLevel(LOG_LEVEL)
    handler = build_file_handler(log_path)
    netmiko_logger.addHandler(handler)
    return handler


def register_secrets(*values):
    for sanitizer in _sanitizers():
        sanitizer.register(*values)


def clear_secrets():
    for sanitizer in _sanitizers():
        sanitizer.clear()

# ==============================================================================
# Validation of entered IP addresses
# ==============================================================================

def validate_ips(ip_string, multiple=False):
    if multiple:
        raw_list = [ip.strip() for ip in re.split(r"[,\n]", ip_string) if ip.strip()]
        valid_ips = []
        invalid_ips = []

        for ip in raw_list:
            try:
                ipaddress.IPv4Address(ip)
                valid_ips.append(ip)
            except ValueError:
                invalid_ips.append(ip)
        return valid_ips, invalid_ips
    else:
        try:
            ipaddress.IPv4Address(ip_string.strip())
            return True
        except ValueError:
            return False

# ==============================================================================
# MD5 hash extraction and exact comparison
# ==============================================================================

def extract_md5(text):
    match = re.search(r"\b[a-fA-F0-9]{32}\b", text)
    return match.group(0).lower() if match else None


def md5_matches(text, expected_md5):
    found_hash = extract_md5(text)
    return found_hash is not None and found_hash == expected_md5.strip().lower()


def is_valid_md5(value):
    return re.fullmatch(r"[a-fA-F0-9]{32}", value.strip()) is not None

# ==============================================================================
# Available space verification
# ==============================================================================

def check_space(conn, filesystem, file_size_bytes, log_func):
    if file_size_bytes is None:
        log_func("File size not provided. Skipping free disk space verification.", "warning")
        return True

    log_func(f"Verifying available flash space at: {filesystem}...", "warning")

    output = conn.send_command_timing(f"dir {filesystem}", read_timeout=15)

    match = re.search(r"(\d+)\s+bytes\s+free", output)

    if not match:
        log_func(f"Could not determine free space on {filesystem}. Proceeding with copy.", "warning")
        return True

    free_bytes = int(match.group(1))
    free_mb = free_bytes / (1024 * 1024)
    file_mb = file_size_bytes / (1024 * 1024)

    if free_bytes > file_size_bytes:
        log_func(f"Free space: {free_mb:.1f} MB | File: {file_mb:.1f} MB — OK", "success")
        return True
    else:
        log_func(
            f"INSUFFICIENT SPACE! Available: {free_mb:.1f} MB | Required: {file_mb:.1f} MB",
            "error",
        )
        return False

# ==============================================================================
# Copy prompt handling — only the latest device response is inspected, so a
# prompt that was already answered is never answered again.
# ==============================================================================

MAX_COPY_PROMPTS = 5


def answer_copy_prompts(conn, output, answer_for):
    latest = output
    for _ in range(MAX_COPY_PROMPTS):
        answer = answer_for(latest)
        if answer is None:
            break
        latest = conn.send_command_timing(answer, read_timeout=0)
        output += latest
    return output

# ==============================================================================
# Vendor adapter
# ==============================================================================

@dataclass
class VendorAdapter:
    device_type: str
    filesystem: str
    supports_enable: bool
    auth_error_suffix: str
    is_platform: Callable[[str], bool]
    validate_os: Callable[[str, str, Callable], None]
    verify_cmd: Callable[[str], str]
    copy_cmd: Callable[[str, str], str]
    handle_copy_prompts: Callable[[object, str], str]
    handle_enable: Callable[[object, bool, str, Callable], None]
    late_prompt_answer: Optional[Callable[[str], Optional[str]]] = None

# ==============================================================================
# Shared per-device session and batch orchestration
# ==============================================================================

FAST_TIMEOUTS = {
    "conn_timeout": 10,
    "auth_timeout": 10,
    "banner_timeout": 15,
    "timeout": 15,
}


def _timestamp():
    return datetime.now().strftime("%H:%M:%S")


class DeviceContext:
    def __init__(self, ip, log_callback):
        self.ip = ip
        self.display_id = ip
        self._log_callback = log_callback

    def log(self, msg, tag="info"):
        formatted_log = f"[{self.display_id}] {msg}"
        if tag == "error":
            netmiko_logger.error(formatted_log)
        elif tag == "warning":
            netmiko_logger.warning(formatted_log)
        else:
            netmiko_logger.info(formatted_log)
        self._log_callback(self.display_id, msg, tag)

    def set_display_id_from_prompt(self, conn):
        prompt = conn.find_prompt()
        self.display_id = prompt.replace("#", "").replace(">", "").strip()


def run_device_session(
    ip, connect_params, body, log_callback, results_queue, auth_error_suffix=None, connect_message=None,
):
    if stop_event.is_set():
        results_queue.put((ip, ip, "failed", "Interrupted by user"))
        return

    ctx = DeviceContext(ip, log_callback)
    outcome = "failed"
    value = "Unknown error"

    try:
        if connect_message:
            ctx.log(connect_message, "device")
        conn = ConnectHandler(host=ip, **connect_params)
        with connections_lock:
            active_connections[ip] = conn

        outcome, value = body(conn, ctx)

        conn.disconnect()

    except NetmikoTimeoutException as e:
        first_line = str(e).splitlines()[0]
        outcome, value = "failed", first_line
        ctx.log(f"{_timestamp()} - ERROR {first_line}", "error")

    except NetmikoAuthenticationException:
        reason = f"Authentication failed for {ip}"
        if auth_error_suffix:
            reason = f"{reason} — {auth_error_suffix}"
        outcome, value = "failed", reason
        ctx.log(f"{_timestamp()} - ERROR {reason}", "error")

    except Exception as e:
        with connections_lock:
            conn_to_close = active_connections.get(ip)
        if conn_to_close:
            try:
                conn_to_close.disconnect()
            except Exception:
                pass

        outcome = "failed"
        if stop_event.is_set():
            value = "Interrupted by user"
            ctx.log(f"{_timestamp()} - INTERRUPTED", "error")
        else:
            value = str(e)
            ctx.log(f"{_timestamp()} - ERROR {value}", "error")

    finally:
        with connections_lock:
            active_connections.pop(ip, None)
            results_queue.put((ip, ctx.display_id, outcome, value))


def run_batch(worker, devices, worker_kwargs, secrets, on_complete, max_workers):
    stop_event.clear()
    results_queue = queue.Queue()
    details = []

    register_secrets(*secrets)
    try:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(worker, ip=ip, results_queue=results_queue, **worker_kwargs)
                for ip in devices
            ]
            for future in futures:
                future.result()
    finally:
        clear_secrets()
        while not results_queue.empty():
            details.append(results_queue.get())
        success_count = sum(1 for d in details if d[2] != "failed")
        on_complete(success_count, len(devices), details)

# ==============================================================================
# Per-device transfer + MD5 verification
# ==============================================================================

def process_single_device(
    adapter,
    ip,
    tftp_ip,
    ios_filename,
    md5_hash,
    username,
    password,
    enable_secret,
    use_enable,
    file_size,
    log_callback,
    results_queue,
    transfer_timeout,
):
    fatal_errors = ["%Error", "Timed out", "Invalid", "refused", "not found"]

    def extract_error_line(text):
        for line in text.splitlines():
            if any(e in line for e in fatal_errors):
                return line.strip()
        return "Unidentified TFTP Error"

    connect_params = {
        "device_type": adapter.device_type,
        "username": username,
        "password": password,
        "global_delay_factor": 1,
    }
    if adapter.supports_enable:
        connect_params["secret"] = enable_secret if enable_secret else None

    def body(conn, ctx):
        log = ctx.log
        outcome = "failed"
        reason = "Interrupted by user"

        show_ver = conn.send_command_timing("show version", read_timeout=10)
        adapter.validate_os(show_ver, ip, log)

        adapter.handle_enable(conn, use_enable, enable_secret, log)

        ctx.set_display_id_from_prompt(conn)
        display_id = ctx.display_id

        log(f"Checking for file '{ios_filename}' on '{display_id}'...", "warning")
        log(f"{_timestamp()} - Calculating MD5 hash on device — this can take a few minutes for large files...", "warning")

        res = conn.send_command_timing(adapter.verify_cmd(ios_filename), read_timeout=0)

        md5_check_timestamp = _timestamp()
        if md5_matches(res, md5_hash):
            log(f"{md5_check_timestamp} - Local MD5 hash matches. Skipping file copy for '{display_id}'.", "success")
            return "skipped", "MD5 already matches"

        device_hash = extract_md5(res)
        if device_hash:
            log(
                f"{md5_check_timestamp} - MD5 hash mismatch (expected: {md5_hash.strip().lower()} | "
                f"device: {device_hash}). Proceeding with copy for '{display_id}'",
                "device",
            )
        else:
            log(f"{md5_check_timestamp} - File not found on device. Proceeding with copy for '{display_id}'", "device")

        if stop_event.is_set():
            return outcome, reason

        if not check_space(conn, adapter.filesystem, file_size, log):
            raise Exception("Insufficient space on device")

        log(f"{_timestamp()} - Starting TFTP transfer for '{display_id}'...", "warning")

        output = conn.send_command_timing(adapter.copy_cmd(tftp_ip, ios_filename), read_timeout=0)
        output = adapter.handle_copy_prompts(conn, output)

        if any(e in output for e in fatal_errors):
            raise Exception(extract_error_line(output))

        log(f"Transfer operation in progress (Waiting for {transfer_timeout // 60} min)...", "warning")

        start_time = time.time()
        copy_finished = False
        accumulated = output
        answered_upto = len(accumulated)
        silence_count = 0
        guard_prompts = adapter.late_prompt_answer is not None

        while time.time() - start_time < transfer_timeout:
            if stop_event.is_set():
                raise Exception("Cancelled by user")

            chunk = conn.read_channel()

            if chunk:
                accumulated += chunk
                silence_count = 0

                if any(e in accumulated for e in fatal_errors):
                    raise Exception(extract_error_line(accumulated))

                if guard_prompts:
                    answer = adapter.late_prompt_answer(accumulated[answered_upto:])
                    if answer is not None:
                        conn.write_channel(answer)
                        answered_upto = len(accumulated)
                        time.sleep(1)
                        continue

                if "#" in chunk or ">" in chunk:
                    copy_finished = True
                    break
            else:
                silence_count += 1

                if silence_count >= 10:
                    try:
                        prompt = conn.find_prompt()
                        if "#" in prompt or ">" in prompt:
                            copy_finished = True
                            break
                    except Exception:
                        pass
                    silence_count = 0

            time.sleep(1)

        if not copy_finished:
            raise Exception(f"Copy timed out after {transfer_timeout // 60} min")

        log("Checking integrity of copied file...", "warning")
        log(f"{_timestamp()} - Calculating MD5 hash on device — this can take a few minutes for large files...", "warning")
        res_final = conn.send_command_timing(
            adapter.verify_cmd(ios_filename), read_timeout=0, last_read=15.0
        )

        if md5_matches(res_final, md5_hash):
            outcome, reason = "copied", "Copied and MD5 verified"
            log("Copy complete and MD5 verified successfully!", "success")
            log(f"{_timestamp()} - Finished TFTP transfer for '{display_id}'", "success")
        else:
            expected_hash = md5_hash.strip().lower()
            device_hash = extract_md5(res_final) or "not computed"
            outcome = "failed"
            reason = f"MD5 mismatch after copy (expected: {expected_hash} | device: {device_hash})"
            log(f"{_timestamp()} - ERROR! Copy failed! MD5 hash does not match! Expected: {expected_hash} | Device: {device_hash}", "error")

        return outcome, reason

    run_device_session(
        ip, connect_params, body, log_callback, results_queue,
        auth_error_suffix=adapter.auth_error_suffix,
        connect_message=f"Connecting to '{ip}'...",
    )


def transfer_and_verify_all(
    process_func,
    tftp_ip,
    ios_filename,
    md5_hash,
    devices,
    username,
    password,
    enable_secret,
    use_enable,
    file_size,
    log_callback,
    on_complete,
    max_workers,
    transfer_timeout,
):
    run_batch(
        process_func,
        devices,
        {
            "tftp_ip": tftp_ip,
            "ios_filename": ios_filename,
            "md5_hash": md5_hash,
            "username": username,
            "password": password,
            "enable_secret": enable_secret,
            "use_enable": use_enable,
            "file_size": file_size,
            "log_callback": log_callback,
            "transfer_timeout": transfer_timeout,
        },
        (password, enable_secret),
        on_complete,
        max_workers,
    )

# ==============================================================================
# show version parsing
# ==============================================================================

_PARSE_FLAGS = re.IGNORECASE | re.MULTILINE

VERSION_PATTERNS = [
    re.compile(p, _PARSE_FLAGS)
    for p in (
        r"^\s*NXOS:\s+version\s+(\d[\w.()]*)",
        r"^\s*system:\s+version\s+(\d[\w.()]*)",
        r"^\s*kickstart:\s+version\s+(\d[\w.()]*)",
        r"^.*\bIOS\b.*?Software.*?,\s*Version\s+(\d[\w.()]*)",
    )
]
GENERIC_VERSION_REGEX = re.compile(r"\bversion[:\s]+(\d[\w.()]*)", re.IGNORECASE)
VERSION_NOISE = ("bios", "gpl", "license", "loader", "rom:", "bootstrap", "firmware")

MODEL_PATTERNS = [
    re.compile(p, _PARSE_FLAGS)
    for p in (
        r"^\s*Model number\s*:\s*(\S+)",
        r"^\s*cisco\s+(.+?)\s+chassis",
        r"^\s*cisco\s+(\S+)\s+\(.*?\)\s+processor",
    )
]

IMAGE_PATTERNS = [
    re.compile(p, _PARSE_FLAGS)
    for p in (
        r'System image file is "([^"]+)"',
        r"^\s*NXOS image file is:\s*(\S+)",
        r"^\s*system image file is:\s*(\S+)",
    )
]


def _first_match(patterns, text):
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            return match.group(1).strip()
    return None


def extract_version(output):
    version = _first_match(VERSION_PATTERNS, output)
    if version:
        return version
    for line in output.splitlines():
        if any(noise in line.lower() for noise in VERSION_NOISE):
            continue
        match = GENERIC_VERSION_REGEX.search(line)
        if match:
            return match.group(1)
    return None


def extract_model(output):
    return _first_match(MODEL_PATTERNS, output)


def extract_image(output):
    return _first_match(IMAGE_PATTERNS, output)

# ==============================================================================
# Version check — read-only, no enable mode needed for either vendor.
# Connects with device_type="cisco_ios" unconditionally: IOS and NX-OS share
# practically identical session_preparation(), so a single "show version"
# works against both without detecting the vendor before connecting.
# ==============================================================================

def check_version_single_device(
    ip,
    username,
    password,
    log_callback,
    results_queue,
):
    connect_params = {
        "device_type": "cisco_ios",
        "username": username,
        "password": password,
        "global_delay_factor": 1,
        **FAST_TIMEOUTS,
    }

    def body(conn, ctx):
        ctx.set_display_id_from_prompt(conn)

        output = conn.send_command_timing("show version", read_timeout=10)
        version = extract_version(output)
        if not version:
            raise Exception(f"Could not extract version from output: {output.strip()[:100]!r}")

        info = {
            "version": version,
            "model": extract_model(output) or "-",
            "image": extract_image(output) or "-",
        }
        ctx.log(
            f"{ctx.display_id} = {info['version']} | Model: {info['model']} | Image: {info['image']}",
            "success",
        )
        return "success", info

    run_device_session(ip, connect_params, body, log_callback, results_queue)


def check_versions_all(
    devices,
    username,
    password,
    log_callback,
    on_complete,
    max_workers,
):
    run_batch(
        check_version_single_device,
        devices,
        {"username": username, "password": password, "log_callback": log_callback},
        (password,),
        on_complete,
        max_workers,
    )

# ==============================================================================
# Free space check — read-only, vendor adapter detected per device.
# ==============================================================================

def check_free_space_single_device(
    adapters,
    ip,
    username,
    password,
    enable_secret,
    use_enable,
    file_size,
    log_callback,
    results_queue,
):
    connect_params = {
        "device_type": "cisco_ios",
        "username": username,
        "password": password,
        "secret": enable_secret if enable_secret else None,
        "global_delay_factor": 1,
        **FAST_TIMEOUTS,
    }

    def body(conn, ctx):
        show_ver = conn.send_command_timing("show version", read_timeout=10)
        adapter = next((a for a in adapters if a.is_platform(show_ver)), None)
        if adapter is None:
            raise Exception("Unsupported platform")

        adapter.handle_enable(conn, use_enable, enable_secret, ctx.log)

        ctx.set_display_id_from_prompt(conn)

        output = conn.send_command_timing(f"dir {adapter.filesystem}", read_timeout=15)

        free_match = re.search(r"(\d+)\s+bytes\s+free", output)
        total_match = re.search(r"(\d+)\s+bytes\s+total", output)
        if not free_match or not total_match:
            raise Exception(f"Could not determine free space from output: {output.strip()[:100]!r}")

        free_bytes = int(free_match.group(1))
        info = {
            "filesystem": adapter.filesystem,
            "free_mb": free_bytes / (1024 * 1024),
            "total_mb": int(total_match.group(1)) / (1024 * 1024),
            "fits": None if file_size is None else free_bytes > file_size,
        }

        summary = f"{ctx.display_id} = {info['free_mb']:.1f} MB free / {info['total_mb']:.1f} MB total ({adapter.filesystem})"
        if info["fits"] is None:
            ctx.log(summary, "success")
        elif info["fits"]:
            ctx.log(f"{summary} — file fits ({file_size / (1024 * 1024):.1f} MB)", "success")
        else:
            ctx.log(f"{summary} — INSUFFICIENT SPACE for file ({file_size / (1024 * 1024):.1f} MB)", "error")
        return "success", info

    run_device_session(ip, connect_params, body, log_callback, results_queue)


def check_free_space_all(
    adapters,
    devices,
    username,
    password,
    enable_secret,
    use_enable,
    file_size,
    log_callback,
    on_complete,
    max_workers,
):
    run_batch(
        check_free_space_single_device,
        devices,
        {
            "adapters": adapters,
            "username": username,
            "password": password,
            "enable_secret": enable_secret,
            "use_enable": use_enable,
            "file_size": file_size,
            "log_callback": log_callback,
        },
        (password, enable_secret),
        on_complete,
        max_workers,
    )
