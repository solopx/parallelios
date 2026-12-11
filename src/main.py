import ipaddress
import math
import os
import threading
import tkinter as tk
from tkinter import messagebox

from gui import build_gui, COLORS
import ios_engine
import nxos_engine
from engine_core import (
    validate_ips,
    stop_event,
    active_connections,
    check_versions_all,
    check_free_space_all,
    is_valid_md5,
    setup_logging,
)

ADAPTERS = (nxos_engine.NXOS_ADAPTER, ios_engine.IOS_ADAPTER)


def read_file_size(size_raw):
    if not size_raw:
        return True, None
    try:
        mb = float(size_raw)
        if not math.isfinite(mb):
            raise ValueError
    except ValueError:
        messagebox.showerror("Error", "Invalid file size. Please enter a value in MB.")
        return False, None
    if mb <= 0:
        messagebox.showerror("Error", "File size must be greater than zero.")
        return False, None
    return True, int(mb * 1024 * 1024)


def main():
    setup_logging()
    w = build_gui()

    root              = w["root"]
    output_box        = w["output_box"]
    btn_start         = w["btn_start"]
    btn_stop          = w["btn_stop"]
    btn_check_versions = w["btn_check_versions"]
    btn_check_free_space = w["btn_check_free_space"]

    def log_callback(display_id, msg, tag):
        def _insert():
            output_box.insert(tk.END, f"[{display_id}] {msg}\n", tag)
            if not output_box.tag_ranges("sel"):
                output_box.see(tk.END)
        root.after(0, _insert)

    def _emit_results_table(title, rows, stat_label, tag, value_header=None):
        if not rows:
            return
        rows = sorted(rows, key=lambda d: ipaddress.ip_address(d[0]))
        ip_width = max(max(len(d[0]) for d in rows), len("Device IP"))
        host_width = max(max(len(d[1]) for d in rows), len("Hostname"))

        output_box.insert(tk.END, f"\n{title}\n", tag)
        header = (
            "  " + "Stat".ljust(6) + " " * 4
            + "Device IP".ljust(ip_width) + " " * 5
            + "Hostname".ljust(host_width)
        )
        if value_header:
            header += " " * 4 + value_header
        output_box.insert(tk.END, header + "\n", tag)

        for ip, display_id, _, value in rows:
            line = f"  {stat_label} - [{ip.ljust(ip_width)}] - [{display_id.ljust(host_width)}]"
            if value_header:
                line += f"   {value}"
            output_box.insert(tk.END, line + "\n", tag)

    def on_complete(success_count, total, details):
        def _update():
            summary_tag = "success" if success_count == total else "error"
            output_box.insert(tk.END, "\n--- Tasks Completed ---\n", "header")
            output_box.insert(
                tk.END,
                f"Sucess: {success_count} | Error: {total - success_count}\n",
                summary_tag,
            )

            copied = [d for d in details if d[2] == "copied"]
            skipped = [d for d in details if d[2] == "skipped"]
            failed = [d for d in details if d[2] == "failed"]

            _emit_results_table("Copied & Verified:", copied, "[OK]  ", "success")
            _emit_results_table("MD5 Match (Copy Skipped):", skipped, "[OK]  ", "success")
            _emit_results_table("Failed:", failed, "[Fail]", "error", value_header="Fail Reason")

            if not output_box.tag_ranges("sel"):
                output_box.see(tk.END)
            btn_start.config(state="normal", bg=COLORS["btn_start"])
            btn_check_versions.config(state="normal")
            btn_check_free_space.config(state="normal")
            btn_stop.config(state="disabled", bg=COLORS["btn_stop"])
            w["unlock_inputs"]()
        root.after(0, _update)

    def _finish_operation():
        if not output_box.tag_ranges("sel"):
            output_box.see(tk.END)
        btn_start.config(state="normal", bg=COLORS["btn_start"])
        btn_check_versions.config(state="normal")
        btn_check_free_space.config(state="normal")
        btn_stop.config(state="disabled", bg=COLORS["btn_stop"])
        w["unlock_inputs"]()

    def _emit_check_summary(banner, success_count, total):
        summary_tag = "success" if success_count == total else "error"
        output_box.insert(tk.END, f"\n--- {banner} ---\n", "header")
        output_box.insert(
            tk.END,
            f"Sucess: {success_count} | Error: {total - success_count}\n",
            summary_tag,
        )

    def _emit_check_table(title, details, value_headers, success_columns):
        if not details:
            return
        ordered = sorted(details, key=lambda d: ipaddress.ip_address(d[0]))
        ip_width = max(max(len(d[0]) for d in ordered), len("Device IP"))
        host_width = max(max(len(d[1]) for d in ordered), len("Hostname"))

        rows = []
        for ip, display_id, outcome, value in ordered:
            if outcome == "success":
                columns, tag = success_columns(value)
                rows.append(("[OK]  ", ip, display_id, columns, tag))
            else:
                rows.append(("[Fail]", ip, display_id, [str(value)], "error"))

        widths = [len(h) for h in value_headers]
        for stat, _, _, columns, _ in rows:
            if stat == "[OK]  ":
                widths = [max(wd, len(c)) for wd, c in zip(widths, columns)]

        def join_columns(columns):
            padded = [c.ljust(wd) for c, wd in zip(columns, widths)]
            return "   ".join(padded).rstrip()

        output_box.insert(tk.END, f"\n{title}\n", "header")
        header = (
            "  " + "Stat".ljust(6) + " " * 4
            + "Device IP".ljust(ip_width) + " " * 5
            + "Hostname".ljust(host_width) + " " * 4
            + join_columns(value_headers)
        )
        output_box.insert(tk.END, header + "\n", "header")
        for stat, ip, display_id, columns, tag in rows:
            line = f"  {stat} - [{ip.ljust(ip_width)}] - [{display_id.ljust(host_width)}]   "
            line += join_columns(columns) if stat == "[OK]  " else columns[0]
            output_box.insert(tk.END, line + "\n", tag)

    def on_check_versions_complete(success_count, total, details):
        def _update():
            _emit_check_summary("Version Check Completed", success_count, total)
            _emit_check_table(
                "Current Running Versions:",
                details,
                ["Version", "Model", "Image"],
                lambda v: ([v["version"], v["model"], v["image"]], "success"),
            )
            _finish_operation()
        root.after(0, _update)

    def on_check_free_space_complete(success_count, total, details):
        def _free_space_columns(v):
            fits = {None: "-", True: "YES", False: "NO"}[v["fits"]]
            tag = "error" if v["fits"] is False else "success"
            return [f"{v['free_mb']:.1f} / {v['total_mb']:.1f} MB", v["filesystem"], fits], tag

        def _update():
            _emit_check_summary("Free Space Check Completed", success_count, total)
            _emit_check_table(
                "Current Free Space:",
                details,
                ["Free / Total", "Filesystem", "File Fits"],
                _free_space_columns,
            )
            _finish_operation()
        root.after(0, _update)

    def check_versions():
        ips_raw  = w["entry_ips"].get("1.0", tk.END).strip()
        username = w["entry_user"].get().strip()
        password = w["entry_pass"].get().strip()

        # Check Versions only needs Devices + Credentials — not the copy-related fields.
        if not all([ips_raw, username, password]):
            messagebox.showerror("Error", "Please fill in Devices, User and Pass!")
            return

        raw_list, invalid_ips = validate_ips(ips_raw, multiple=True)

        if invalid_ips:
            error_msg = "The following device IPs are invalid:\n\n" + "\n".join(invalid_ips)
            messagebox.showerror("Invalid IPs", error_msg)
            return

        devices = list(dict.fromkeys(raw_list))

        if not devices:
            messagebox.showerror("Error", "No device IP addresses were provided!")
            return

        try:
            max_workers = int(w["entry_workers"].get().strip())
            if not (1 <= max_workers <= 99):
                raise ValueError
        except ValueError:
            messagebox.showerror("Error", "Max Workers must be a whole number between 1 and 99.")
            return

        btn_start.config(state="disabled", bg=COLORS["btn_start_disabled"])
        btn_check_versions.config(state="disabled")
        btn_check_free_space.config(state="disabled")
        btn_stop.config(state="normal", bg=COLORS["btn_stop"])
        w["lock_inputs"]()
        output_box.delete("1.0", tk.END)

        threading.Thread(
            target=check_versions_all,
            args=(
                devices,
                username,
                password,
                log_callback,
                on_check_versions_complete,
                max_workers,
            ),
            daemon=True,
        ).start()

    def check_free_space():
        ips_raw  = w["entry_ips"].get("1.0", tk.END).strip()
        username = w["entry_user"].get().strip()
        password = w["entry_pass"].get().strip()

        # Check Free Space only needs Devices + Credentials — not the copy-related fields.
        if not all([ips_raw, username, password]):
            messagebox.showerror("Error", "Please fill in Devices, User and Pass!")
            return

        raw_list, invalid_ips = validate_ips(ips_raw, multiple=True)

        if invalid_ips:
            error_msg = "The following device IPs are invalid:\n\n" + "\n".join(invalid_ips)
            messagebox.showerror("Invalid IPs", error_msg)
            return

        devices = list(dict.fromkeys(raw_list))

        if not devices:
            messagebox.showerror("Error", "No device IP addresses were provided!")
            return

        try:
            max_workers = int(w["entry_workers"].get().strip())
            if not (1 <= max_workers <= 99):
                raise ValueError
        except ValueError:
            messagebox.showerror("Error", "Max Workers must be a whole number between 1 and 99.")
            return

        size_ok, file_size = read_file_size(w["entry_file_size"].get().strip())
        if not size_ok:
            return

        btn_start.config(state="disabled", bg=COLORS["btn_start_disabled"])
        btn_check_versions.config(state="disabled")
        btn_check_free_space.config(state="disabled")
        btn_stop.config(state="normal", bg=COLORS["btn_stop"])
        w["lock_inputs"]()
        output_box.delete("1.0", tk.END)

        threading.Thread(
            target=check_free_space_all,
            args=(
                ADAPTERS,
                devices,
                username,
                password,
                w["entry_enable_pass"].get() if w["enable_var"].get() else None,
                w["enable_var"].get(),
                file_size,
                log_callback,
                on_check_free_space_complete,
                max_workers,
            ),
            daemon=True,
        ).start()

    def start_copy():
        tftp     = w["entry_tftp"].get().strip()
        file     = w["entry_ios"].get().strip()
        md5      = w["entry_md5"].get().strip()
        ips_raw  = w["entry_ips"].get("1.0", tk.END).strip()
        size_raw = w["entry_file_size"].get().strip()

        # Required field validation
        if not all([tftp, file, md5, ips_raw]):
            messagebox.showerror("Error", "Please fill all required fields!")
            return

        if not is_valid_md5(md5):
            messagebox.showerror(
                "MD5 Error",
                f"The MD5 hash '{md5}' is invalid!\n\n"
                "It must have exactly 32 hexadecimal characters (0-9, a-f).",
            )
            return

        if not validate_ips(tftp, multiple=False):
            messagebox.showerror("IP Error", f"The TFTP Server IP '{tftp}' is invalid!")
            return

        raw_list, invalid_ips = validate_ips(ips_raw, multiple=True)

        if invalid_ips:
            error_msg = "The following device IPs are invalid:\n\n" + "\n".join(invalid_ips)
            messagebox.showerror("Invalid IPs", error_msg)
            return

        devices = list(dict.fromkeys(raw_list))

        if not devices:
            messagebox.showerror("Error", "No device IP addresses were provided!")
            return

        size_ok, file_size = read_file_size(size_raw)
        if not size_ok:
            return

        # Max Workers and Transfer Timeout: must be integers between 1 and 99
        try:
            max_workers = int(w["entry_workers"].get().strip())
            if not (1 <= max_workers <= 99):
                raise ValueError
        except ValueError:
            messagebox.showerror("Error", "Max Workers must be a whole number between 1 and 99.")
            return

        try:
            timeout_min = int(w["entry_timeout"].get().strip())
            if not (1 <= timeout_min <= 99):
                raise ValueError
        except ValueError:
            messagebox.showerror("Error", "Transfer Timeout must be a whole number between 1 and 99 minutes.")
            return

        btn_start.config(state="disabled", bg=COLORS["btn_start_disabled"])
        btn_check_versions.config(state="disabled")
        btn_check_free_space.config(state="disabled")
        btn_stop.config(state="normal", bg=COLORS["btn_stop"])
        w["lock_inputs"]()
        output_box.delete("1.0", tk.END)
        module = w["module_var"].get()
        engine = nxos_engine if module == "Cisco NX-OS" else ios_engine

        threading.Thread(
            target=engine.transfer_and_verify_all,
            args=(
                tftp,
                file,
                md5,
                devices,
                w["entry_user"].get(),
                w["entry_pass"].get(),
                w["entry_enable_pass"].get() if w["enable_var"].get() else None,
                w["enable_var"].get(),
                file_size,
                log_callback,
                on_complete,
                max_workers,
                timeout_min * 60,
            ),
            daemon=True,
        ).start()

    def abort_transfer():
        stop_event.set()
        for ip in list(active_connections.keys()):
            try:
                active_connections[ip].remote_conn.close()
            except Exception:
                pass

    def stop_copy():
        if messagebox.askyesno("Confirm", "Abort the current operation?"):
            abort_transfer()
            btn_stop.config(state="disabled", bg=COLORS["btn_stop"])
            w["unlock_inputs"]()

    def on_closing():
        if btn_stop.cget("state") == "normal":
            if messagebox.askyesno(
                "Confirm Exit",
                "A transfer is currently in progress.\n"
                "Closing now will abort it. Are you sure you want to exit?",
            ):
                abort_transfer()
                os._exit(0)
        else:
            root.destroy()

    btn_start.config(command=start_copy)
    btn_check_versions.config(command=check_versions)
    btn_check_free_space.config(command=check_free_space)
    btn_stop.config(command=stop_copy)
    root.protocol("WM_DELETE_WINDOW", on_closing)

    root.mainloop()


if __name__ == "__main__":
    main()
