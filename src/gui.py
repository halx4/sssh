"""Tkinter window: two tabs on the left (SSH via PuTTY, keyless SSM), activity log on the right."""

from __future__ import annotations

import logging
import logging.handlers
import os
import queue
import re
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

from . import __author__, __version__, paths, putty_sessions, winscp_sessions
from .commands import build_proxy_command, build_putty_args, format_command_line
from .config import AppSettings, ConnectionConfig, PortForward
from .connect import Connector, StepFailed, check_tools
from .picker import AwsDirectory, InstancePicker
from .ssm_tab import SsmTab
from .tooltip import Tooltip, ui_scale

log = logging.getLogger("sssh")

FORWARD_LABELS = {"L": "Local (-L)", "R": "Remote (-R)", "D": "Dynamic SOCKS (-D)"}
FORWARD_KINDS = {label: kind for kind, label in FORWARD_LABELS.items()}
# Tk geometry "WIDTHxHEIGHT+X+Y"; X/Y can be negative ("+-1500") on a monitor left of the main one
_GEOMETRY_RE = re.compile(r"^(?P<w>\d+)x(?P<h>\d+)\+(?P<x>-?\d+)\+(?P<y>-?\d+)$")


def _on_some_monitor(x: int, y: int, width: int) -> bool:
    """Whether the window's title bar would be on a connected monitor, so it can be grabbed."""
    try:
        import ctypes
        from ctypes import wintypes

        monitor_from_point = ctypes.windll.user32.MonitorFromPoint
        monitor_from_point.restype = wintypes.HMONITOR
        monitor_from_point.argtypes = [wintypes.POINT, wintypes.DWORD]
        MONITOR_DEFAULTTONULL = 0
        return bool(monitor_from_point(wintypes.POINT(x + min(width, 400) // 2, y + 10), MONITOR_DEFAULTTONULL))
    except Exception:  # noqa: BLE001 - if unsure, trust the saved position
        return True


def _bring_to_front(root: tk.Tk) -> None:
    """Restore a minimized window (maximized again if it was) and put it in front.
    Windows only lets the foreground app do that: from the background a window just flashes
    on the taskbar. Attaching to the foreground window's input for a moment lifts that limit."""
    try:
        import ctypes
        from ctypes import wintypes

        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
        hwnd = user32.GetParent(root.winfo_id())  # Tk's outer (frame) window
        foreground = user32.GetForegroundWindow()
        other = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        me = kernel32.GetCurrentThreadId()
        attached = bool(other and other != me and user32.AttachThreadInput(me, other, True))
        try:
            SW_RESTORE = 9
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetForegroundWindow(hwnd)
            user32.BringWindowToTop(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(me, other, False)
    except Exception:  # noqa: BLE001 - fall back to Tk's own restore
        root.deiconify()
        root.lift()


class _UiLogHandler(logging.Handler):
    """Hands log lines to the Tk thread through a queue (Tk is not thread-safe)."""

    def __init__(self, ui_queue: queue.Queue):
        super().__init__()
        self.ui_queue = ui_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            tag = getattr(record, "tag", None) or record.levelname
            self.ui_queue.put(("log", (tag, self.format(record))))
        except Exception:
            self.handleError(record)


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = AppSettings.load(paths.settings_path())
        self.ui_queue: queue.Queue = queue.Queue()
        self.forwards: list[PortForward] = []
        self._proxy_log_offset = self._proxy_log_size()
        self.directory = AwsDirectory(self)  # profiles and instance lists, shared by both tabs
        self._closing = False
        self._timers: dict[str, str] = {}  # repeating Tk timers, cancelled on close

        self._build_ui()
        self._restore_window()
        self._setup_logging()
        log.info("%s v%s by %s", paths.APP_NAME, __version__, __author__, extra={"tag": "step"})
        log.info("Settings and logs: %s", paths.app_dir())
        self._fill_form(ConnectionConfig.from_dict(self.settings.last_connection))
        self.var_session.set(self.settings.session_name)
        self.ssm_tab.load(self.settings)

        root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._timers["drain"] = root.after(100, self._drain_ui_queue)
        self._timers["proxy_log"] = root.after(1000, self._tail_proxy_log)

        self.directory.refresh_profiles()

    # ================================================================ threads
    def call_in_ui(self, func) -> None:
        """Run func on the Tk thread (from any thread)."""
        self.ui_queue.put(("call", func))

    @staticmethod
    def run_in_thread(target, *args) -> None:
        threading.Thread(target=target, args=args, daemon=True).start()

    # ================================================================ UI layout
    def _build_ui(self) -> None:
        self.root.title(paths.APP_TITLE)
        style = ttk.Style()
        style.configure("Connect.TButton", font=("Segoe UI", 10, "bold"), padding=(18, 6))
        # Tk scales fonts with the screen's DPI but not Treeview rows, which then clip their
        # text on high-DPI screens: size rows from the font itself.
        linespace = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        style.configure("Treeview", rowheight=linespace + round(6 * ui_scale(self.root)))

        self.paned = paned = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        left, right = ttk.Frame(paned, padding=(0, 0, 6, 0)), ttk.Frame(paned)
        paned.add(left, weight=0)
        paned.add(right, weight=1)
        self._left_pane, self._log_pane = left, right
        self._divider = 0  # divider position and log width, kept while the log is hidden
        self._log_width = 0

        self.notebook = notebook = ttk.Notebook(left)
        notebook.pack(fill=tk.BOTH, expand=True)
        ssh_tab, ssm_tab = ttk.Frame(notebook, padding=8), ttk.Frame(notebook, padding=8)
        notebook.add(ssh_tab, text="  SSH (PuTTY)  ")
        notebook.add(ssm_tab, text="  SSM (no key)  ")

        # Packed top to bottom; when the window is too short, pack cuts the last ones first:
        # Options may be hidden, the Connect buttons above it may not (see _min_height).
        self._build_connection(ssh_tab)
        self._build_forwards(ssh_tab)
        self._build_session(ssh_tab)
        self._build_actions(ssh_tab)
        self._build_options(ssh_tab)
        self.ssm_tab = SsmTab(self, ssm_tab)
        self._build_bottom_bar(left)
        self._build_log(right)

        self._min_height = self._compute_min_height(ssh_tab)
        self.root.minsize(980, self._min_height)

    def _compute_min_height(self, ssh_tab) -> int:
        """The window height that still shows the SSH tab down to its Connect buttons, plus the
        bottom bar: everything but the Options section. Measured, as it depends on the DPI."""
        self.root.update_idletasks()
        notebook = self.notebook
        tabs_req = max(self.root.nametowidget(t).winfo_reqheight() for t in notebook.tabs())
        tab_strip = notebook.winfo_reqheight() - tabs_req  # the tab headers and border
        below_notebook = self._left_pane.winfo_reqheight() - notebook.winfo_reqheight()  # bottom bar
        ssh_needed = ssh_tab.winfo_reqheight() - self._options_frame.winfo_reqheight() - 6  # its pady
        return 2 * 8 + tab_strip + below_notebook + ssh_needed  # 8: the paned window's pady

    @staticmethod
    def _row(frame, row: int, label: str, widget, extra=None) -> None:
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 6), pady=2)
        widget.grid(row=row, column=1, sticky="ew", pady=2)
        if extra is not None:
            extra.grid(row=row, column=2, sticky="w", padx=(6, 0), pady=2)

    def _build_connection(self, parent) -> None:
        frame = ttk.LabelFrame(parent, text="Connection", padding=8)
        frame.pack(fill=tk.X, pady=(0, 6))
        frame.columnconfigure(1, weight=1)
        self.picker = InstancePicker(self.directory, self.root, frame, 0, self._row)  # rows 0-3
        self.var_user, self.var_port, self.var_key = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self._row(frame, 4, "SSH user", ttk.Entry(frame, textvariable=self.var_user))
        self._row(frame, 5, "SSH port", ttk.Entry(frame, textvariable=self.var_port, width=8))
        self._row(frame, 6, "Private key (.ppk)", ttk.Entry(frame, textvariable=self.var_key),
                  ttk.Button(frame, text="Browse...", command=self._browse_key))

    def _build_forwards(self, parent) -> None:
        frame = ttk.LabelFrame(parent, text="Port forwarding (through the SSH session)", padding=8)
        frame.pack(fill=tk.BOTH, expand=True, pady=(0, 6))  # the table takes the window's spare height
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(1, weight=1)
        frame.columnconfigure(2, weight=2)

        self.tree = ttk.Treeview(frame, columns=("kind", "source", "dest"), show="headings", height=4)
        for col, text, width in (("kind", "Type", 130), ("source", "Listen port", 110),
                                 ("dest", "Destination host:port", 220)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=round(width * ui_scale(frame)), stretch=col == "dest")
        self.tree.grid(row=0, column=0, columnspan=4, sticky="nsew")

        self.var_fw_kind = tk.StringVar(value=FORWARD_LABELS["L"])
        self.var_fw_source, self.var_fw_dest = tk.StringVar(), tk.StringVar()
        self._fw_auto_dest = ""  # last destination filled in automatically
        self.var_fw_source.trace_add("write", lambda *_: self._on_forward_source_changed())
        for col, text in enumerate(("Type", "Listen port", "Destination host:port")):
            ttk.Label(frame, text=text).grid(row=1, column=col, sticky="w", pady=(6, 0))
        kind = ttk.Combobox(frame, textvariable=self.var_fw_kind, values=list(FORWARD_KINDS),
                            state="readonly", width=18)
        kind.bind("<<ComboboxSelected>>", lambda _e: self._on_forward_kind())
        kind.grid(row=2, column=0, sticky="w")
        ttk.Entry(frame, textvariable=self.var_fw_source, width=12).grid(row=2, column=1, sticky="ew", padx=4)
        self.ent_fw_dest = ttk.Entry(frame, textvariable=self.var_fw_dest)
        self.ent_fw_dest.grid(row=2, column=2, sticky="ew")
        self.ent_fw_dest.bind("<FocusIn>", lambda _e: self.root.after_idle(self._on_forward_dest_focus))
        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=3, sticky="e", padx=(4, 0))
        ttk.Button(buttons, text="Add", width=7, command=self._on_add_forward).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Remove", width=8, command=self._on_remove_forward).pack(side=tk.LEFT, padx=(4, 0))

    def _build_session(self, parent) -> None:
        frame = ttk.LabelFrame(parent, text="Saved session", padding=8)
        frame.pack(fill=tk.X, pady=(0, 6))
        frame.columnconfigure(1, weight=1)
        self.var_session = tk.StringVar()
        self._row(frame, 0, "Session name", ttk.Entry(frame, textvariable=self.var_session))
        buttons = ttk.Frame(frame)
        buttons.grid(row=1, column=1, sticky="w", pady=(4, 0))
        ttk.Button(buttons, text="Load from PuTTY...", command=self._on_load_session).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Save to PuTTY", command=self._on_save_session).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(buttons, text="Load from WinSCP...", command=self._on_load_winscp).pack(side=tk.LEFT, padx=(4, 0))
        winscp = ttk.Button(buttons, text="Save to WinSCP", command=self._on_save_winscp)
        winscp.pack(side=tk.LEFT, padx=(4, 0))
        Tooltip(winscp, "Saves the connection as a WinSCP site with the same name, for copying files "
                        "(SFTP) through SSM. It uses the same proxy command as PuTTY (see Proxy command).\n\n"
                        "An existing site keeps its other settings. Port forwarding is not saved: "
                        "WinSCP does not do it.\n\n"
                        "The first connection asks you to accept the instance's host key, as PuTTY does.")

    def _build_options(self, parent) -> None:
        self._options_frame = frame = ttk.LabelFrame(parent, text="Options", padding=8)
        frame.pack(fill=tk.X, pady=(0, 6))
        frame.columnconfigure(1, weight=1)
        self.var_putty = tk.StringVar(value=self.settings.putty_path)
        self.var_mode = tk.StringVar(value=self.settings.proxy_mode)
        self._row(frame, 0, "PuTTY path", ttk.Entry(frame, textvariable=self.var_putty),
                  ttk.Button(frame, text="Browse...", command=self._browse_putty))
        ttk.Label(frame, text="(leave empty to find it automatically)", foreground="gray").grid(
            row=1, column=1, sticky="w")
        label = ttk.Label(frame, text="Proxy command ⓘ")
        label.grid(row=2, column=0, sticky="nw", pady=(6, 0))
        Tooltip(label, "Which program PuTTY starts to reach the instance through SSM.\n\n"
                       "PuTTY cannot talk to SSM itself. For each connection it starts a small program "
                       "in the background (its \"proxy command\") and sends the SSH traffic through it. "
                       "That program opens the SSM session to port 22 on the instance.\n\n"
                       "Keep the default. Switch to \"This app's helper\" when a connection fails and "
                       "you cannot tell why.\n\n"
                       "This also applies to sessions saved with \"Save to PuTTY\". \"Load from PuTTY\" "
                       "sets it to match the loaded session.")
        modes = ttk.Frame(frame)
        modes.grid(row=2, column=1, columnspan=2, sticky="w", pady=(6, 0))
        direct = ttk.Radiobutton(modes, text="aws CLI directly (saved sessions work without this app)",
                                 value="aws", variable=self.var_mode)
        direct.pack(anchor="w")
        Tooltip(direct, "PuTTY runs \"aws ssm start-session ...\" itself.\n\n"
                        "+ Saved PuTTY sessions work without this app: open them from PuTTY's own list, "
                        "or give them to a colleague who does not have the app.\n\n"
                        "- If the SSM part fails (expired credentials, instance offline, plugin missing), "
                        "the reason only reaches PuTTY's Event Log. PuTTY just shows \"Remote side "
                        "unexpectedly closed network connection\", and this app's log cannot show why.")
        helper = ttk.Radiobutton(modes, text="This app's helper (logs SSM errors here; saved sessions need this app)",
                                 value="helper", variable=self.var_mode)
        helper.pack(anchor="w")
        Tooltip(helper, "PuTTY runs this app in a helper mode, which then runs \"aws ssm start-session ...\".\n\n"
                        "+ Everything aws reports, plus its exit code, appears live in the activity log as "
                        "green [proxy] lines, so a failed connection shows the real error (for example "
                        "\"TargetNotConnected\" or \"Token has expired\").\n\n"
                        "- Saved PuTTY sessions contain the path to this app. They stop working if the app "
                        "is moved or uninstalled, or on a PC without it.")
        self.var_skip_checks = tk.BooleanVar(value=bool(self.settings.skip_aws_checks))
        skip = ttk.Checkbutton(frame, text="Skip checks before connecting",
                               variable=self.var_skip_checks, command=self._save_settings)
        skip.grid(row=3, column=0, columnspan=3, sticky="w", pady=(6, 0))
        Tooltip(skip, "Connect normally checks two things with AWS before starting PuTTY: that your "
                      "AWS credentials work, and that the instance is online in SSM. Together they take "
                      "about 5-8 seconds.\n\n"
                      "Tick this to skip them and start PuTTY straight away. The quick local checks "
                      "(settings, tools, key file) still run.\n\n"
                      "Downside: an expired login or a stopped instance then only shows up as PuTTY's "
                      "\"Remote side unexpectedly closed\" error. If that happens, untick this and "
                      "connect again to see the exact reason.")

    def _build_actions(self, parent) -> None:
        frame = ttk.Frame(parent)
        frame.pack(fill=tk.X, pady=(0, 8))
        self.btn_connect = ttk.Button(frame, text="Connect", style="Connect.TButton", command=self._on_connect)
        self.btn_connect.pack(side=tk.LEFT)
        ttk.Button(frame, text="Copy PuTTY command", command=self._on_copy_command).pack(side=tk.LEFT, padx=6)

    def _build_bottom_bar(self, parent) -> None:
        """Below both tabs: tool check and the status line."""
        bar = ttk.Frame(parent)
        # packed before the notebook, so a short window cuts the tab's content and not this bar
        bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0), before=self.notebook)
        self.btn_check_tools = ttk.Button(bar, text="Check tools", command=self._on_check_tools)
        self.btn_check_tools.pack(side=tk.LEFT)
        self.var_minimize = tk.BooleanVar(value=bool(self.settings.minimize_on_connect))
        ttk.Checkbutton(bar, text="Minimize after connecting", variable=self.var_minimize,
                        command=self._save_settings).pack(side=tk.LEFT, padx=(10, 0))
        self.var_show_log = tk.BooleanVar(value=True)
        show_log = ttk.Checkbutton(bar, text="Show activity log", variable=self.var_show_log,
                                   command=lambda: self._set_log_visible(self.var_show_log.get()))
        show_log.pack(side=tk.LEFT, padx=(10, 0))
        Tooltip(show_log, "Show or hide the activity log panel (Ctrl+L). While hidden, the log "
                          "keeps recording; show it again to read it.")
        self.root.bind_all("<Control-l>", lambda _e: self._set_log_visible(not self.var_show_log.get()))
        self.var_status = tk.StringVar(value="Ready.")
        ttk.Label(bar, textvariable=self.var_status, foreground="gray").pack(side=tk.LEFT, padx=8)

    def _build_log(self, parent) -> None:
        top = ttk.Frame(parent)
        top.pack(fill=tk.X)
        ttk.Label(top, text="Activity log", font=("Segoe UI", 10, "bold")).pack(side=tk.LEFT)
        self.var_verbose = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Show details", variable=self.var_verbose,
                        command=self._apply_verbosity).pack(side=tk.RIGHT)
        ttk.Button(top, text="Open log folder", command=lambda: os.startfile(paths.app_dir())).pack(
            side=tk.RIGHT, padx=6)
        ttk.Button(top, text="Clear", command=self._clear_log).pack(side=tk.RIGHT)

        body = ttk.Frame(parent)
        body.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
        self.txt_log = tk.Text(body, wrap="word", font=("Consolas", 9), state="disabled",
                               background="#fbfbfb", relief="solid", borderwidth=1)
        scroll = ttk.Scrollbar(body, command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.txt_log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.txt_log.tag_configure("step", font=("Consolas", 9, "bold"), foreground="#0b3d91")
        self.txt_log.tag_configure("ok", foreground="#1a7f37")
        self.txt_log.tag_configure("WARNING", foreground="#9a6700")
        self.txt_log.tag_configure("ERROR", foreground="#c62828", font=("Consolas", 9, "bold"))
        self.txt_log.tag_configure("hint", foreground="#6f42c1")
        self.txt_log.tag_configure("proxy", foreground="#00695c")
        self.txt_log.tag_configure("DEBUG", foreground="#888888")

    # ================================================================ logging
    def _setup_logging(self) -> None:
        log.setLevel(logging.DEBUG)
        log.propagate = False
        file_handler = logging.handlers.RotatingFileHandler(
            paths.app_log_path(), maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
        log.addHandler(file_handler)
        self.ui_handler = _UiLogHandler(self.ui_queue)
        self.ui_handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        log.addHandler(self.ui_handler)
        self._apply_verbosity()

    def _apply_verbosity(self) -> None:
        self.ui_handler.setLevel(logging.DEBUG if self.var_verbose.get() else logging.INFO)

    def _append_log(self, tag: str, text: str) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", text + "\n", tag)
        self.txt_log.configure(state="disabled")
        self.txt_log.see("end")

    def _clear_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")

    def _drain_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    self._append_log(*payload)
                else:
                    payload()
        except queue.Empty:
            pass
        if not self._closing:
            self._timers["drain"] = self.root.after(100, self._drain_ui_queue)

    def _proxy_log_size(self) -> int:
        try:
            return paths.proxy_log_path().stat().st_size
        except OSError:
            return 0

    def _tail_proxy_log(self) -> None:
        """Show new lines written by the proxy helper (a separate process started by PuTTY)."""
        size = self._proxy_log_size()
        if size < self._proxy_log_offset:  # file was rotated
            self._proxy_log_offset = 0
        if size > self._proxy_log_offset:
            try:
                with open(paths.proxy_log_path(), "rb") as fh:
                    fh.seek(self._proxy_log_offset)
                    data = fh.read()
                complete = data[: data.rfind(b"\n") + 1]  # leave half-written lines for later
                self._proxy_log_offset += len(complete)
                for line in complete.decode("utf-8", "replace").splitlines():
                    if line.strip():
                        log.info("[proxy] %s", line, extra={"tag": "proxy"})
            except OSError:
                pass
        if not self._closing:
            self._timers["proxy_log"] = self.root.after(1000, self._tail_proxy_log)

    # ================================================================ form <-> config
    def _form_config(self) -> ConnectionConfig:
        profile, region = self.picker.scope()
        return ConnectionConfig(
            profile=profile,
            region=region,
            instance_id=self.picker.instance_id(),
            user=self.var_user.get().strip(),
            port=self.var_port.get().strip(),
            key_file=self.var_key.get().strip().strip('"'),
            forwards=list(self.forwards),
        )

    def _fill_form(self, cfg: ConnectionConfig) -> None:
        self.picker.set(cfg.profile, cfg.region, cfg.instance_id)
        self.var_user.set(cfg.user)
        self.var_port.set(cfg.port)
        self.var_key.set(cfg.key_file)
        self.forwards = list(cfg.forwards)
        self._refresh_forward_tree()

    def _save_settings(self) -> None:
        self.settings.putty_path = self.var_putty.get().strip().strip('"')
        self.settings.proxy_mode = self.var_mode.get()
        self.settings.session_name = self.var_session.get().strip()
        self.settings.minimize_on_connect = self.var_minimize.get()
        self.settings.skip_aws_checks = self.var_skip_checks.get()
        self.settings.last_connection = self._form_config().to_dict()
        self.ssm_tab.store(self.settings)
        try:
            self.settings.save(paths.settings_path())
        except OSError as exc:
            log.warning("Could not save settings: %s", exc)

    # ================================================================ port forwards (SSH tab)
    def _refresh_forward_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, fw in enumerate(self.forwards):
            dest = "(SOCKS proxy)" if fw.kind == "D" else fw.destination
            self.tree.insert("", "end", iid=str(index), values=(FORWARD_LABELS[fw.kind], fw.source, dest))

    def _on_forward_kind(self) -> None:
        dynamic = FORWARD_KINDS[self.var_fw_kind.get()] == "D"
        self.ent_fw_dest.configure(state="disabled" if dynamic else "normal")
        self._on_forward_source_changed()

    def _on_forward_source_changed(self) -> None:
        """Mirror the listen port into the destination as :<port>, leaving the host for the
        user to paste in front, until the user types a destination of their own."""
        current = self.var_fw_dest.get().strip()
        if FORWARD_KINDS[self.var_fw_kind.get()] == "D":
            if current == self._fw_auto_dest:  # dynamic forwards have no destination
                self._fw_auto_dest = ""
                self.var_fw_dest.set("")
            return
        if current and current != self._fw_auto_dest:
            return  # the user's own destination: leave it alone
        port = self.var_fw_source.get().strip().rsplit(":", 1)[-1]  # "127.0.0.1:8080" -> "8080"
        self._fw_auto_dest = f":{port}" if port else ""
        self.var_fw_dest.set(self._fw_auto_dest)

    def _on_forward_dest_focus(self) -> None:
        """With only the auto-filled ":<port>" in the destination, put the cursor before it
        (instead of selecting it all on Tab) so a pasted host lands in front of the port."""
        if self._fw_auto_dest and self.var_fw_dest.get() == self._fw_auto_dest:
            self.ent_fw_dest.selection_clear()
            self.ent_fw_dest.icursor(0)

    def _on_add_forward(self) -> None:
        kind = FORWARD_KINDS[self.var_fw_kind.get()]
        fw = PortForward(kind, self.var_fw_source.get().strip(),
                         "" if kind == "D" else self.var_fw_dest.get().strip())
        errors = fw.validate()
        if errors:
            messagebox.showerror("Port forward", "\n".join(errors), parent=self.root)
            return
        self.forwards.append(fw)
        self._refresh_forward_tree()
        self.var_fw_source.set("")
        self.var_fw_dest.set("")

    def _on_remove_forward(self) -> None:
        """Remove the selected forwards and put the first one back in the fields, as PuTTY
        does, so an entry can be edited by removing it, changing it and adding it again."""
        selected = sorted(int(iid) for iid in self.tree.selection())
        if not selected:
            return
        removed = self.forwards[selected[0]]
        self.forwards = [fw for i, fw in enumerate(self.forwards) if i not in set(selected)]
        self._refresh_forward_tree()

        self.var_fw_kind.set(FORWARD_LABELS[removed.kind])
        self._on_forward_kind()
        self.var_fw_source.set(removed.source)  # auto-fills the destination...
        self.var_fw_dest.set(removed.destination)  # ...which the real one then replaces
        if removed.destination != self._fw_auto_dest:
            self._fw_auto_dest = ""  # a destination of the user's own: don't overwrite it later

    # ================================================================ connect (SSH tab)
    def _set_busy(self, busy: bool, status: str) -> None:
        self.btn_connect.configure(state="disabled" if busy else "normal")
        self.var_status.set(status)

    def _on_connect(self) -> None:
        self._save_settings()
        cfg = self._form_config()
        connector = Connector(self.settings.putty_path, self.settings.proxy_mode, self.settings.skip_aws_checks)
        self._set_busy(True, "Connecting: running checks...")
        log.info("=" * 60)
        log.info("Connecting to %s", cfg.instance_id or "(no instance ID)", extra={"tag": "step"})

        def work():
            status = "Ready."
            try:
                process = connector.run(cfg)
            except StepFailed as exc:
                log.error("FAILED at %s: %s", exc.step, exc.message)
                if exc.hint:
                    log.info("Hint: %s", exc.hint, extra={"tag": "hint"})
                status = f"Failed at {exc.step}. See the log."
            except Exception as exc:  # noqa: BLE001 - unexpected bug: show it, don't crash
                log.exception("Unexpected error: %s", exc)
                status = "Unexpected error. See the log."
            else:
                status = f"PuTTY running for {cfg.instance_id}."
                self.call_in_ui(lambda: self.session_started(
                    self._watch_putty, process, cfg.instance_id, connector.skip_aws_checks))
            self.call_in_ui(lambda: self._set_busy(False, status))

        self.run_in_thread(work)

    def session_started(self, watch, *args) -> None:
        """UI thread, after a successful Connect / Start shell: run watch(*args) in the background
        until the session window closes. With "Minimize after connecting", minimize now and
        restore when that window closes."""

        def run():
            try:
                watch(*args)
            finally:
                self.call_in_ui(self._session_ended)

        self.run_in_thread(run)
        if self.var_minimize.get():
            self.root.iconify()

    def _session_ended(self) -> None:
        if self.var_minimize.get() and self.root.state() == "iconic":
            _bring_to_front(self.root)

    def _on_check_tools(self) -> None:
        self._save_settings()
        putty_path = self.settings.putty_path
        self.btn_check_tools.configure(state="disabled")
        log.info("=" * 60)

        def work():
            try:
                passed = check_tools(putty_path)
                status = "Tool check passed." if passed else "Tool check found problems. See the log."
            except Exception as exc:  # noqa: BLE001 - unexpected bug: show it, don't crash
                log.exception("Unexpected error during the tool check: %s", exc)
                status = "Tool check failed unexpectedly. See the log."

            def done():
                self.btn_check_tools.configure(state="normal")
                self.var_status.set(status)

            self.call_in_ui(done)

        self.run_in_thread(work)

    @staticmethod
    def _watch_putty(process: subprocess.Popen, target: str, checks_skipped: bool = False) -> None:
        started = time.monotonic()
        code = process.wait()
        seconds = time.monotonic() - started
        if code == 0:
            log.info("PuTTY session to %s closed after %.0f s.", target, seconds)
        else:
            log.warning("PuTTY for %s exited with code %d after %.0f s.", target, code, seconds)
            if seconds < 30:
                log.info("Hint: a quick exit usually means the SSH connection failed. The PuTTY error "
                         "dialog has the reason; switch Options > Proxy command to 'This app's helper' "
                         "to see the SSM messages in this log.", extra={"tag": "hint"})
                if checks_skipped:
                    log.info("Hint: the AWS checks were skipped. Untick 'Skip checks before connecting' "
                             "and connect again: they report expired credentials or an offline instance "
                             "clearly.", extra={"tag": "hint"})

    def _on_copy_command(self) -> None:
        cfg = self._form_config()
        errors = cfg.validate()
        if errors:
            messagebox.showerror("Copy PuTTY command", "\n".join(errors), parent=self.root)
            return
        self._save_settings()
        putty = self.settings.putty_path or paths.find_putty() or "putty.exe"
        proxy = build_proxy_command(cfg, self.settings.proxy_mode,
                                    paths.aws_for_proxy_command(paths.find_aws()), paths.helper_argv())
        command = format_command_line(build_putty_args(putty, cfg, proxy))
        self.root.clipboard_clear()
        self.root.clipboard_append(command)
        log.info("Copied to clipboard: %s", command)

    # ================================================================ PuTTY sessions (SSH tab)
    def _on_save_session(self) -> None:
        name = self.var_session.get().strip()
        cfg = self._form_config()
        errors = ([] if name else ["Enter a session name."]) + cfg.validate()
        if errors:
            messagebox.showerror("Save to PuTTY", "\n".join(errors), parent=self.root)
            return
        if putty_sessions.session_exists(name) and not messagebox.askyesno(
                "Save to PuTTY", f"A PuTTY session called '{name}' already exists.\n\n"
                "Overwrite its connection settings? (Its other settings, such as colours "
                "and fonts, are kept.)", parent=self.root):
            return
        self._save_settings()
        proxy = build_proxy_command(cfg, self.settings.proxy_mode,
                                    paths.aws_for_proxy_command(paths.find_aws()), paths.helper_argv())
        try:
            putty_sessions.save_session(name, cfg, proxy)
        except OSError as exc:
            log.error("Could not save PuTTY session '%s': %s", name, exc)
            return
        log.info("Saved PuTTY session '%s'. It also appears in PuTTY's own session list.", name,
                 extra={"tag": "ok"})
        log.info("    Proxy command: %s", proxy)

    def _on_save_winscp(self) -> None:
        title = "Save to WinSCP"
        name = self.var_session.get().strip()
        cfg = self._form_config()
        errors = ([] if name else ["Enter a session name."]) + cfg.validate()
        if errors:
            messagebox.showerror(title, "\n".join(errors), parent=self.root)
            return
        winscp = paths.find_winscp()
        ini = winscp_sessions.ini_file(winscp)
        if ini and not messagebox.askyesno(
                title, f"WinSCP keeps its sites in a settings file:\n{ini}\n\nThis app saves to the "
                "registry, so WinSCP will not show the site unless it is switched to registry "
                "storage (WinSCP: Options > Preferences > Storage).\n\nSave anyway?",
                icon="warning", parent=self.root):
            return
        if winscp_sessions.site_exists(name) and not messagebox.askyesno(
                title, f"A WinSCP site called '{name}' already exists.\n\nOverwrite its connection "
                "settings? (Its other settings, such as the password, remote folder and "
                "preferences, are kept.)", parent=self.root):
            return
        self._save_settings()
        proxy = build_proxy_command(cfg, self.settings.proxy_mode,
                                    paths.aws_for_proxy_command(paths.find_aws()), paths.helper_argv())
        try:
            winscp_sessions.save_site(name, cfg, proxy)
        except OSError as exc:
            log.error("Could not save WinSCP site '%s': %s", name, exc)
            return
        log.info("Saved WinSCP site '%s'. It appears in WinSCP's Login dialog.", name, extra={"tag": "ok"})
        log.info("    Proxy command: %s", proxy)
        if cfg.forwards:
            log.info("    Port forwarding is not part of WinSCP sites, so it was not saved there.",
                     extra={"tag": "hint"})
        if not winscp:
            log.warning("WinSCP was not found on this PC. The site is saved and appears once WinSCP "
                        "is installed.")
        plugin = paths.find_ssm_plugin()
        if plugin and not paths.on_windows_path(plugin):
            log.warning("The Session Manager plugin folder is not on the Windows PATH, so the site "
                        "will fail in WinSCP ('Server unexpectedly closed network connection'). "
                        "Add this folder to PATH: %s", os.path.dirname(plugin))

    def _on_load_session(self) -> None:
        names = putty_sessions.list_sessions()
        if not names:
            messagebox.showinfo("Load from PuTTY", "PuTTY has no saved sessions.", parent=self.root)
            return
        name = SessionPicker(self.root, names, self.var_session.get().strip()).result
        if not name:
            return
        try:
            loaded = putty_sessions.load_session(name)
        except OSError as exc:
            log.error("Could not read PuTTY session '%s': %s", name, exc)
            return
        self._fill_form(loaded.config)
        self.var_session.set(name)
        log.info("Loaded PuTTY session '%s'.", name)
        if loaded.is_ssm:
            self.var_mode.set(loaded.proxy_mode)
        else:
            log.warning("Session '%s' does not connect through SSM (no 'aws ssm start-session' proxy). "
                        "Host '%s', profile and region were not set. Saving it from here will switch "
                        "it to SSM.", name, loaded.config.instance_id)

    def _on_load_winscp(self) -> None:
        title = "Load from WinSCP"
        names = winscp_sessions.list_sites()
        if not names:
            messagebox.showinfo(title, "WinSCP has no saved sites in the registry.", parent=self.root)
            return
        name = SessionPicker(self.root, names, self.var_session.get().strip(), title=title).result
        if not name:
            return
        try:
            loaded = winscp_sessions.load_site(name)
        except OSError as exc:
            log.error("Could not read WinSCP site '%s': %s", name, exc)
            return
        forwards = self.forwards  # WinSCP sites have none: keep the ones in the form
        self._fill_form(loaded.config)
        self.forwards = forwards
        self._refresh_forward_tree()
        self.var_session.set(name)
        log.info("Loaded WinSCP site '%s'.", name)
        if not loaded.ssh:
            log.warning("Site '%s' is not an SFTP/SCP site (FTP, WebDAV or S3), so it cannot be used "
                        "over SSH as it is. Saving it to WinSCP from here switches it to SFTP.", name)
        if loaded.is_ssm:
            self.var_mode.set(loaded.proxy_mode)
        else:
            log.warning("Site '%s' does not connect through SSM (no 'aws ssm start-session' proxy). "
                        "Host '%s', profile and region were not set. Saving it from here will switch "
                        "it to SSM.", name, loaded.config.instance_id)

    # ================================================================ misc
    def _browse_key(self) -> None:
        path = filedialog.askopenfilename(parent=self.root, title="Private key",
                                          filetypes=[("PuTTY private key", "*.ppk"), ("All files", "*.*")])
        if path:
            self.var_key.set(os.path.normpath(path))

    def _browse_putty(self) -> None:
        path = filedialog.askopenfilename(parent=self.root, title="putty.exe",
                                          filetypes=[("putty.exe", "putty.exe"), ("Programs", "*.exe")])
        if path:
            self.var_putty.set(os.path.normpath(path))

    # ================================================================ window size and position
    DEFAULT_GEOMETRY = "1300x820"

    def _restore_window(self) -> None:
        """Reopen the window as it was closed: size, position, maximized, divider, tab."""
        saved = self.settings.window or {}
        geometry = saved.get("geometry", "")
        match = _GEOMETRY_RE.match(geometry)
        if match and _on_some_monitor(int(match["x"]), int(match["y"]), int(match["w"])):
            self.root.geometry(geometry)
        else:
            self.root.geometry(self.DEFAULT_GEOMETRY)  # first run, or that screen is gone
        self._normal_geometry = self.root.geometry()
        if saved.get("maximized"):
            self.root.state("zoomed")
        if isinstance(saved.get("tab"), int) and 0 <= saved["tab"] < len(self.notebook.tabs()):
            self.notebook.select(saved["tab"])
        if isinstance(saved.get("log_width"), int):
            self._log_width = saved["log_width"]
        if isinstance(saved.get("divider"), int):
            self._divider = saved["divider"]
            self.root.after(100, self._set_divider, saved["divider"])
        if saved.get("log_visible") is False:
            self._set_log_visible(False, resize=False)  # the saved size is already the narrow one
        # remember the normal (not maximized) size and position as the user changes them
        self.root.bind("<Configure>", self._on_root_configure, add="+")

    def _set_divider(self, position: int, attempts: int = 20) -> None:
        """Place the divider once the window has its final size. Until then (e.g. while it is
        being maximized) Tk lays the panes out again and resets it, so retry until it holds."""
        try:
            width = self.paned.winfo_width()
            target = max(300, min(position, width - 300))
            if width > 600:
                self.paned.sashpos(0, target)
            if width > 600 and abs(self.paned.sashpos(0) - target) <= 2:
                return
        except tk.TclError:
            return
        if attempts > 1:
            self.root.after(100, self._set_divider, position, attempts - 1)

    def _log_shown(self) -> bool:
        return str(self._log_pane) in self.paned.panes()

    def _set_log_visible(self, visible: bool, resize: bool = True) -> None:
        """Hide or show the activity log. The window narrows or widens by the log's width (unless
        maximized), so the tabs keep their size."""
        self.var_show_log.set(visible)
        if visible == self._log_shown():
            return
        self.root.update_idletasks()
        resize = resize and self.root.state() == "normal"
        width, height = self.root.winfo_width(), self.root.winfo_height()
        sash = 6  # divider handle
        if not visible:
            if self._log_pane.winfo_ismapped():  # at startup it is not drawn yet: keep the saved values
                self._divider = self.paned.sashpos(0)
                self._log_width = self._log_pane.winfo_width()
            self.paned.forget(self._log_pane)
            self.root.minsize(self._left_pane.winfo_reqwidth() + 16, self._min_height)
            if resize:
                self.root.geometry(f"{max(self._divider + 16, self._left_pane.winfo_reqwidth() + 16)}x{height}")
        else:
            # resized: the tabs keep their current width; maximized: the divider goes back where it was
            left_width = self._left_pane.winfo_width() if resize else self._divider
            self.paned.add(self._log_pane, weight=1)
            self.root.minsize(980, self._min_height)
            if resize:
                log_width = self._log_width if self._log_width > 200 else 500
                new_width = max(min(width + sash + log_width, self.root.winfo_screenwidth()), 980)
                # keep the right edge on screen: move left if needed
                x = max(0, min(self.root.winfo_x(), self.root.winfo_screenwidth() - new_width))
                self.root.geometry(f"{new_width}x{height}+{x}+{self.root.winfo_y()}")
                self.root.update_idletasks()  # apply the new width before placing the divider
            if left_width:
                self._divider = left_width
                self.root.after(50, self._set_divider, left_width)

    def _on_root_configure(self, event) -> None:
        if event.widget is self.root and self.root.state() == "normal":
            self._normal_geometry = self.root.geometry()

    def _remember_window(self) -> None:
        maximized = self.root.state() == "zoomed"
        self.settings.window = {
            "geometry": self._normal_geometry if maximized else self.root.geometry(),
            "maximized": maximized,
            "divider": self.paned.sashpos(0) if self._log_shown() else self._divider,
            "tab": self.notebook.index("current"),
            "log_visible": self._log_shown(),
            "log_width": self._log_pane.winfo_width() if self._log_shown() else self._log_width,
        }

    def _on_close(self) -> None:
        running = self.ssm_tab.active_tunnels()
        if running and not messagebox.askyesno(
                "Quit", f"{len(running)} tunnel(s) are still running. Stop them and quit?", parent=self.root):
            return
        self.ssm_tab.stop_all()
        if self.root.state() != "iconic":  # minimized: keep what was saved before
            self._remember_window()
        self._save_settings()
        self._closing = True  # stop the repeating timers
        for timer in self._timers.values():
            self.root.after_cancel(timer)
        self.root.destroy()


class SessionPicker:
    """Modal list of saved PuTTY sessions or WinSCP sites."""

    def __init__(self, parent: tk.Tk, names: list[str], current: str = "", title: str = "Load from PuTTY"):
        self.result: str | None = None
        self.names = names
        self.win = tk.Toplevel(parent)
        self.win.title(title)
        self.win.transient(parent)
        self.win.geometry("380x420")

        self.var_filter = tk.StringVar()
        self.var_filter.trace_add("write", lambda *_: self._refill())
        ttk.Label(self.win, text="Filter").pack(anchor="w", padx=8, pady=(8, 0))
        entry = ttk.Entry(self.win, textvariable=self.var_filter)
        entry.pack(fill=tk.X, padx=8)
        self.listbox = tk.Listbox(self.win, activestyle="dotbox")
        self.listbox.pack(fill=tk.BOTH, expand=True, padx=8, pady=6)
        self.listbox.bind("<Double-Button-1>", lambda _e: self._ok())
        buttons = ttk.Frame(self.win)
        buttons.pack(fill=tk.X, padx=8, pady=(0, 8))
        ttk.Button(buttons, text="Cancel", command=self.win.destroy).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Load", command=self._ok).pack(side=tk.RIGHT, padx=6)
        self.win.bind("<Return>", lambda _e: self._ok())
        self.win.bind("<Escape>", lambda _e: self.win.destroy())

        self._refill()
        if current in names:
            index = names.index(current)
            self.listbox.selection_set(index)
            self.listbox.see(index)
        entry.focus_set()
        self.win.grab_set()
        parent.wait_window(self.win)

    def _refill(self) -> None:
        text = self.var_filter.get().lower()
        self.listbox.delete(0, "end")
        for name in self.names:
            if text in name.lower():
                self.listbox.insert("end", name)
        if self.listbox.size() and not self.listbox.curselection():
            self.listbox.selection_set(0)

    def _ok(self) -> None:
        selection = self.listbox.curselection()
        if selection:
            self.result = self.listbox.get(selection[0])
            self.win.destroy()


def run() -> None:
    try:  # sharp text on high-DPI screens
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass
    root = tk.Tk()
    try:  # default=: also used by every dialog window
        root.iconbitmap(default=str(paths.APP_ICON))
    except tk.TclError:  # icon missing: keep Tk's own
        pass
    App(root)
    root.mainloop()
