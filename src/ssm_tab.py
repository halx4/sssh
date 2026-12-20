"""The "SSM (no key)" tab: a shell in its own terminal window, and port-forwarding tunnels."""

from __future__ import annotations

import logging
import time
import tkinter as tk
from tkinter import messagebox, ttk

from .config import ConnectionConfig
from .connect import SsmShellChecks, StepFailed
from .picker import InstancePicker
from .ssm import Tunnel, TunnelSpec, open_shell_window
from .tooltip import Tooltip, ui_scale

log = logging.getLogger("sssh")

STATUS_ICONS = {"Running": "● Running", "Starting": "◌ Starting", "Stopping": "◌ Stopping",
                "Failed": "✖ Failed", "Ended": "○ Ended", "Stopped": "○ Stopped"}


class SsmTab:
    def __init__(self, app, parent: ttk.Frame):
        self.app = app
        self.tunnels: dict[str, Tunnel] = {}  # tree item id -> tunnel
        self._next_id = 0
        self._auto_remote_port = ""

        # -- target
        frame = ttk.LabelFrame(parent, text="Target", padding=8)
        frame.pack(fill=tk.X, pady=(0, 6))
        frame.columnconfigure(1, weight=1)
        self.picker = InstancePicker(app.directory, app.root, frame, 0, app._row)

        # -- shell
        frame = ttk.LabelFrame(parent, text="Shell", padding=8)
        frame.pack(fill=tk.X, pady=(0, 6))
        self.btn_shell = ttk.Button(frame, text="Start shell", style="Connect.TButton", command=self._on_start_shell)
        self.btn_shell.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, 10))
        ttk.Label(frame, text="Opens the instance's shell in a new terminal window. No SSH key needed.").grid(
            row=0, column=1, sticky="w")
        ttk.Label(frame, text="You log in as ssm-user: run 'sudo su - ubuntu' (or ec2-user) to switch user.",
                  foreground="gray").grid(row=1, column=1, sticky="w")
        self.var_skip_checks = tk.BooleanVar(value=False)
        skip = ttk.Checkbutton(frame, text="Skip checks before connecting",
                               variable=self.var_skip_checks, command=app._save_settings)
        skip.grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        Tooltip(skip, "Start shell normally checks two things with AWS before opening the shell: that "
                      "your AWS credentials work, and that the instance is online in SSM. Together they "
                      "take about 5-8 seconds.\n\n"
                      "Tick this to skip them and open the shell straight away. The quick local checks "
                      "(settings, tools) still run.\n\n"
                      "Downside: an expired login or a stopped instance then only shows up as an error "
                      "in the shell window. If the reason is unclear, untick this and start the shell "
                      "again.")

        # -- tunnels
        frame = ttk.LabelFrame(parent, text="Port forwarding tunnels (no SSH key needed)", padding=8)
        frame.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        frame.columnconfigure(1, weight=1)
        self.tree = ttk.Treeview(frame, columns=("local", "dest", "through", "status"), show="headings", height=6)
        for col, text, width in (("local", "Local port", 80), ("dest", "Destination", 220),
                                 ("through", "Through instance", 200), ("status", "Status", 100)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=round(width * ui_scale(frame)), stretch=col in ("dest", "through"))
        self.tree.grid(row=0, column=0, columnspan=4, sticky="nsew")
        self.tree.bind("<Double-Button-1>", lambda _e: self._on_toggle_selected())
        frame.rowconfigure(0, weight=1)

        self.var_local, self.var_host, self.var_remote = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.var_local.trace_add("write", lambda *_: self._on_local_port_changed())
        for col, text in enumerate(("Local port", "Remote host (empty = the instance)", "Remote port")):
            ttk.Label(frame, text=text).grid(row=1, column=col, sticky="w", pady=(6, 0))
        ttk.Entry(frame, textvariable=self.var_local, width=10).grid(row=2, column=0, sticky="w")
        ttk.Entry(frame, textvariable=self.var_host).grid(row=2, column=1, sticky="ew", padx=4)
        ttk.Entry(frame, textvariable=self.var_remote, width=10).grid(row=2, column=2, sticky="w")
        ttk.Button(frame, text="Add", width=7, command=self._on_add).grid(row=2, column=3, sticky="e", padx=(4, 0))

        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Button(buttons, text="Start", width=8, command=self._on_start_selected).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Stop", width=8, command=self._on_stop_selected).pack(side=tk.LEFT, padx=4)
        ttk.Button(buttons, text="Remove", width=8, command=self._on_remove_selected).pack(side=tk.LEFT)
        ttk.Label(frame, text="A tunnel goes through the target chosen above when you click Add. "
                              "Double-click a tunnel to start or stop it. Several tunnels can share a "
                              "local port, but only one of them can run at a time.",
                  foreground="gray", wraplength=520).grid(row=4, column=0, columnspan=4, sticky="w", pady=(6, 0))

    # ================================================================ settings
    def load(self, settings) -> None:
        self.var_skip_checks.set(bool(settings.ssm_skip_aws_checks))
        target = settings.ssm_target or {}
        self.picker.set(target.get("profile", ""), target.get("region", ""), target.get("instance_id", ""))
        for data in settings.ssm_tunnels or []:
            if isinstance(data, dict):
                self._add_tunnel(TunnelSpec.from_dict(data))

    def store(self, settings) -> None:
        settings.ssm_skip_aws_checks = self.var_skip_checks.get()
        profile, region = self.picker.scope()
        settings.ssm_target ={"profile": profile, "region": region, "instance_id": self.picker.instance_id()}
        settings.ssm_tunnels = [t.spec.to_dict() for t in self.tunnels.values()]

    def active_tunnels(self) -> list[Tunnel]:
        return [t for t in self.tunnels.values() if t.active]

    def stop_all(self) -> None:
        for tunnel in self.active_tunnels():
            tunnel.stop(end_session=False)

    # ================================================================ shell
    def _target_config(self) -> ConnectionConfig:
        profile, region = self.picker.scope()
        return ConnectionConfig(profile=profile, region=region, instance_id=self.picker.instance_id())

    def _on_start_shell(self) -> None:
        self.app._save_settings()
        cfg = self._target_config()
        skip_checks = self.var_skip_checks.get()
        name = self.picker.instance_name()
        self.btn_shell.configure(state="disabled")
        self.app.var_status.set("Starting shell: running checks...")
        log.info("=" * 60)
        log.info("SSM shell to %s", f"{name} ({cfg.instance_id})" if name else cfg.instance_id or "(no instance)",
                 extra={"tag": "step"})

        def work():
            status = "Ready."
            try:
                aws = SsmShellChecks(skip_checks).run(cfg)
                process = open_shell_window(aws, cfg.instance_id, cfg.profile, cfg.region,
                                            f"SSM {name or cfg.instance_id}")
            except StepFailed as exc:
                log.error("FAILED at %s: %s", exc.step, exc.message)
                if exc.hint:
                    log.info("Hint: %s", exc.hint, extra={"tag": "hint"})
                status = f"Shell failed at {exc.step}. See the log."
            except Exception as exc:  # noqa: BLE001 - unexpected bug: show it, don't crash
                log.exception("Unexpected error: %s", exc)
                status = "Unexpected error. See the log."
            else:
                log.info("      OK  Shell window opened. If the session fails, the window stays open "
                         "with the error.", extra={"tag": "ok"})
                status = f"Shell open for {cfg.instance_id}."
                self.app.run_in_thread(self._watch_shell, process, cfg.instance_id)
                self.app.call_in_ui(self.app.minimize_if_wanted)

            def done():
                self.btn_shell.configure(state="normal")
                self.app.var_status.set(status)

            self.app.call_in_ui(done)

        self.app.run_in_thread(work)

    @staticmethod
    def _watch_shell(process, target: str) -> None:
        started = time.monotonic()
        process.wait()
        log.info("Shell window for %s closed after %.0f s.", target, time.monotonic() - started)

    # ================================================================ tunnels
    def _on_local_port_changed(self) -> None:
        """Remote port follows the local port (the usual case) until the user changes it."""
        current = self.var_remote.get().strip()
        if current and current != self._auto_remote_port:
            return
        self._auto_remote_port = self.var_local.get().strip()
        self.var_remote.set(self._auto_remote_port)

    def _on_add(self) -> None:
        profile, region = self.picker.scope()
        spec = TunnelSpec(local_port=self.var_local.get().strip(), remote_port=self.var_remote.get().strip(),
                          remote_host=self.var_host.get().strip(), instance_id=self.picker.instance_id(),
                          instance_name=self.picker.instance_name(), profile=profile, region=region)
        errors = spec.validate()
        # Several tunnels may share a local port (only one can run at a time); exact copies are pointless.
        if any(t.spec == spec for t in self.tunnels.values()):
            errors.append("This exact tunnel is already in the list.")
        if errors:
            messagebox.showerror("Add tunnel", "\n".join(errors), parent=self.app.root)
            return
        self._add_tunnel(spec)
        self.var_local.set("")
        self.var_host.set("")
        self.var_remote.set("")
        self.app._save_settings()

    def _add_tunnel(self, spec: TunnelSpec) -> None:
        iid = f"t{self._next_id}"
        self._next_id += 1
        tunnel = Tunnel(spec, lambda t, iid=iid: self.app.call_in_ui(lambda: self._show(iid)))
        self.tunnels[iid] = tunnel
        self.tree.insert("", "end", iid=iid)
        self._show(iid)

    def _show(self, iid: str) -> None:
        tunnel = self.tunnels.get(iid)
        if tunnel is None or not self.tree.exists(iid):
            return
        spec = tunnel.spec
        self.tree.item(iid, values=(spec.local_port, spec.destination(), spec.through(),
                                    STATUS_ICONS.get(tunnel.status, tunnel.status)))

    def _selected(self) -> list[tuple[str, Tunnel]]:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Tunnels", "Select a tunnel in the list first.", parent=self.app.root)
        return [(iid, self.tunnels[iid]) for iid in selection if iid in self.tunnels]

    def _start(self, tunnel: Tunnel) -> None:
        """Start a tunnel unless another one already holds its local port."""
        if tunnel.busy:
            return
        holder = next((t for t in self.tunnels.values()
                       if t is not tunnel and t.busy and t.spec.local_port == tunnel.spec.local_port), None)
        if holder:
            state = holder.status.lower() if holder.active else "starting"
            message = (f"Local port {tunnel.spec.local_port} is in use by the tunnel to "
                       f"{holder.spec.destination()} through {holder.spec.through()} ({state}). "
                       "Stop that one first.")
            log.warning("%s Not started: %s", tunnel.tag, message)
            messagebox.showwarning("Start tunnel", message, parent=self.app.root)
            return
        tunnel.claim()  # in this (UI) thread, so the next check already sees the port as taken
        self.app.run_in_thread(tunnel.start)

    def _on_start_selected(self) -> None:
        for _iid, tunnel in self._selected():
            self._start(tunnel)

    def _on_stop_selected(self) -> None:
        for _iid, tunnel in self._selected():
            self.app.run_in_thread(tunnel.stop)

    def _on_toggle_selected(self) -> None:
        for _iid, tunnel in self._selected():
            if tunnel.active:
                self.app.run_in_thread(tunnel.stop)
            else:
                self._start(tunnel)

    def _on_remove_selected(self) -> None:
        selected = self._selected()
        if any(t.active for _iid, t in selected) and not messagebox.askyesno(
                "Remove tunnel", "Stop and remove the selected running tunnel(s)?", parent=self.app.root):
            return
        for iid, tunnel in selected:
            self.app.run_in_thread(tunnel.stop)
            del self.tunnels[iid]
            self.tree.delete(iid)
        if selected:
            self._restore_fields(selected[0][1].spec)
        self.app._save_settings()

    def _restore_fields(self, spec: TunnelSpec) -> None:
        """Put a removed tunnel back in the fields (as PuTTY does), including the target it
        went through, so it can be edited and added again."""
        self.picker.set(spec.profile, spec.region, spec.instance_id)
        self.var_local.set(spec.local_port)  # auto-fills the remote port...
        self.var_host.set(spec.remote_host)
        self.var_remote.set(spec.remote_port)  # ...which the real one then replaces
        if spec.remote_port != self._auto_remote_port:
            self._auto_remote_port = ""  # a port of the user's own: don't overwrite it later
