"""Keyless SSM features: an interactive shell in its own terminal window, and port-forwarding
tunnels run in the background by this app. Neither needs PuTTY, an SSH key or sshd."""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import threading
from dataclasses import asdict, dataclass

from . import paths
from .commands import format_command_line, profile_region_args
from .config import INSTANCE_ID_RE
from .connect import CREATE_NO_WINDOW, hint_for, run_aws

log = logging.getLogger("sssh")

CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
_TITLE_UNSAFE = re.compile(r"[^\w .()\-]")


# ==================================================================== shell
def shell_command(aws: str, target: str, profile: str, region: str) -> list[str]:
    return [aws, "ssm", "start-session", "--target", target, *profile_region_args(profile, region)]


def open_shell_window(aws: str, target: str, profile: str, region: str, title: str) -> subprocess.Popen:
    """Start the session in a new console window (Windows Terminal, if it is the default
    terminal). cmd keeps the window open when the session fails, so the error can be read."""
    inner = format_command_line(shell_command(aws, target, profile, region))
    safe_title = _TITLE_UNSAFE.sub("", title) or "SSM shell"
    command = f'"{os.environ.get("ComSpec", "cmd.exe")}" /s /c "title {safe_title} & {inner} || pause"'
    log.debug("Shell window command: %s", command)
    return subprocess.Popen(command, env=paths.tool_env(), creationflags=CREATE_NEW_CONSOLE)


# ==================================================================== tunnels
def _valid_port(text: str) -> bool:
    return text.isdigit() and 1 <= int(text) <= 65535


@dataclass
class TunnelSpec:
    """localhost:<local_port>  ->  <remote_host or the instance>:<remote_port>, via the instance."""

    local_port: str
    remote_port: str
    remote_host: str = ""  # empty: the instance itself
    instance_id: str = ""
    instance_name: str = ""
    profile: str = ""
    region: str = ""

    def validate(self) -> list[str]:
        errors = []
        if not _valid_port(self.local_port):
            errors.append("Local port must be a number between 1 and 65535.")
        if not _valid_port(self.remote_port):
            errors.append("Remote port must be a number between 1 and 65535.")
        if self.remote_host and (" " in self.remote_host or "," in self.remote_host):
            errors.append(f"'{self.remote_host}' is not a valid host name.")
        if not self.instance_id:
            errors.append("Choose the instance to tunnel through (the target above).")
        elif not INSTANCE_ID_RE.match(self.instance_id):
            errors.append(f"'{self.instance_id}' does not look like an instance ID (i-... or mi-...).")
        return errors

    def destination(self) -> str:
        return f"{self.remote_host or 'instance'}:{self.remote_port}"

    def through(self) -> str:
        return f"{self.instance_name} ({self.instance_id})" if self.instance_name else self.instance_id

    def command(self, aws: str) -> list[str]:
        parameters = {"portNumber": [self.remote_port], "localPortNumber": [self.local_port]}
        document = "AWS-StartPortForwardingSession"
        if self.remote_host:
            parameters["host"] = [self.remote_host]
            document = "AWS-StartPortForwardingSessionToRemoteHost"
        return [aws, "ssm", "start-session", "--target", self.instance_id, "--document-name", document,
                "--parameters", json.dumps(parameters, separators=(",", ":")),
                *profile_region_args(self.profile, self.region)]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "TunnelSpec":
        return cls(**{k: str(v) for k, v in data.items() if k in cls.__dataclass_fields__})


def local_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


class Tunnel:
    """One port-forwarding session run in the background. `on_change(tunnel)` is called from
    worker threads whenever the status changes."""

    def __init__(self, spec: TunnelSpec, on_change):
        self.spec = spec
        self.on_change = on_change
        self.status = "Stopped"
        self.process: subprocess.Popen | None = None
        self.session_id = ""
        self._stopping = False
        self._claimed = False  # Start was clicked; start() is about to run in a worker thread

    @property
    def tag(self) -> str:
        return f"[tunnel :{self.spec.local_port}]"

    @property
    def active(self) -> bool:
        return self.process is not None and self.process.poll() is None

    @property
    def busy(self) -> bool:
        """Holds (or is about to hold) its local port: being started, running or stopping."""
        return self._claimed or self.active

    def claim(self) -> None:
        """Call in the UI thread before start() runs in a worker, so a second tunnel on the
        same local port cannot also be started in the meantime."""
        self._claimed = True

    def _set(self, status: str) -> None:
        self.status = status
        self.on_change(self)

    def start(self) -> None:
        try:
            self._start()
        finally:
            self._claimed = False  # from here on `active` tells whether it holds the port

    def _start(self) -> None:
        if self.active:
            return
        errors = self.spec.validate()
        if errors:
            log.error("%s %s", self.tag, " ".join(errors))
            self._set("Failed")
            return
        aws = paths.find_aws()
        if not aws or not paths.find_ssm_plugin():
            log.error("%s The AWS CLI or the Session Manager plugin is missing. Use 'Check tools'.", self.tag)
            self._set("Failed")
            return
        if local_port_in_use(int(self.spec.local_port)):
            log.error("%s Local port %s is already in use on this PC. Pick another local port, or stop "
                      "whatever is using it.", self.tag, self.spec.local_port)
            self._set("Failed")
            return
        command = self.spec.command(aws)
        log.info("%s Starting: localhost:%s -> %s through %s", self.tag, self.spec.local_port,
                 self.spec.destination(), self.spec.through(), extra={"tag": "step"})
        log.debug("%s %s", self.tag, format_command_line(command))
        self._stopping = False
        self.session_id = ""
        try:
            self.process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", env=paths.tool_env(),
                creationflags=CREATE_NO_WINDOW)
        except OSError as exc:
            log.error("%s Could not start aws: %s", self.tag, exc)
            self._set("Failed")
            return
        self._set("Starting")
        threading.Thread(target=self._watch, args=(self.process,), daemon=True).start()

    def _watch(self, process: subprocess.Popen) -> None:
        output = []
        for raw in process.stdout:
            line = raw.strip()
            if not line:
                continue
            output.append(line)
            match = re.search(r"SessionId:?\s+(\S+?)\.?$", line)
            if match and not self.session_id:
                self.session_id = match.group(1)
            if "Connection accepted" in line:
                log.debug("%s %s", self.tag, line)  # one per client connection: details only
                continue
            log.info("%s %s", self.tag, line, extra={"tag": "proxy"})
            if "Waiting for connections" in line:
                self._set("Running")
                log.info("%s Ready: connect to localhost:%s", self.tag, self.spec.local_port, extra={"tag": "ok"})
        code = process.wait()
        if self._stopping:
            log.info("%s Stopped.", self.tag)
            self._set("Stopped")
            return
        text = "\n".join(output)
        log.warning("%s Tunnel ended (exit code %d).", self.tag, code)
        hint = hint_for(text)
        if hint:
            log.info("Hint: %s", hint, extra={"tag": "hint"})
        self._set("Failed" if code else "Ended")

    def stop(self, end_session: bool = True) -> None:
        process = self.process
        if process is None or process.poll() is not None:
            return
        self._stopping = True
        self._set("Stopping")
        # aws.exe runs session-manager-plugin.exe, which holds the local port: end the whole tree.
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True,
                       creationflags=CREATE_NO_WINDOW)
        if end_session and self.session_id:
            threading.Thread(target=self._terminate_session, args=(self.session_id,), daemon=True).start()

    def _terminate_session(self, session_id: str) -> None:
        """Tell SSM the session is over (it would otherwise notice after a while)."""
        aws = paths.find_aws()
        if not aws:
            return
        try:
            run_aws(aws, ["ssm", "terminate-session", "--session-id", session_id],
                    self.spec.profile, self.spec.region, timeout=60)
            log.debug("%s Session %s terminated.", self.tag, session_id)
        except Exception as exc:  # noqa: BLE001 - best effort
            log.debug("%s Could not terminate session %s: %s", self.tag, session_id, exc)
