"""Pre-flight checks and PuTTY launch, as numbered steps that each log their outcome."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

from . import paths, winscp_sessions
from .commands import build_proxy_command, build_putty_args, format_command_line, profile_region_args
from .config import ConnectionConfig

log = logging.getLogger("sssh")

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Known AWS CLI error fragments -> what the user should do about them.
_HINTS = [
    ("TargetNotConnected", "SSM cannot reach the instance: it is stopped, or its SSM agent is offline."),
    ("AWS-StartPortForwardingSessionToRemoteHost", "Forwarding to another host needs SSM agent 3.1.1374.0 "
     "or newer on the instance, and permission to use that SSM document."),
    ("SessionManagerPlugin is not found", "aws cannot find session-manager-plugin. Add its folder "
     "(usually C:\\Program Files\\Amazon\\SessionManagerPlugin\\bin) to PATH."),
    ("could not be found", "This AWS profile does not exist. Check ~/.aws/config or pick another profile."),
    ("Token has expired", "Your SSO session has expired. Run 'aws sso login --profile <name>', then retry."),
    ("SSO session", "Your SSO session is missing or expired. Run 'aws sso login --profile <name>', then retry."),
    ("Unable to locate credentials", "No credentials found for this profile. Check its setup in ~/.aws."),
    ("ExpiredToken", "The credentials have expired. Refresh them, then retry."),
    ("InvalidClientTokenId", "The access key is invalid or for the wrong partition/region."),
    ("You must specify a region", "Set a region, or add one to the profile in ~/.aws/config."),
    ("AccessDenied", "Your IAM identity is not allowed to make this call."),
    ("Could not connect to the endpoint", "Check the region name and your network/proxy connection."),
]


def hint_for(text: str) -> str | None:
    for fragment, hint in _HINTS:
        if fragment.lower() in text.lower():
            return hint
    return None


PUTTY_URL = "https://www.chiark.greenend.org.uk/~sgtatham/putty/latest.html"
AWS_CLI_URL = "https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html"
WINSCP_URL = "https://winscp.net/eng/download.php"
SSM_PLUGIN_URL = ("https://docs.aws.amazon.com/systems-manager/latest/userguide/"
                  "session-manager-working-with-install-plugin.html")


def _tool_version(cmd: list[str]) -> str:
    """Run a tool's version command; return its first output line or raise RuntimeError."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=30, env=paths.tool_env(), creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(str(exc)) from exc
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        raise RuntimeError(output or f"exit code {result.returncode}")
    return output.splitlines()[0].strip() if output else ""


def _file_version(path: str) -> str:
    """Version from an .exe's version resource (without running it), e.g. "6.7.0"; "" if unknown."""
    try:
        import ctypes
        from ctypes import wintypes

        version = ctypes.windll.version
        size = version.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        data = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(path, 0, size, data):
            return ""
        info, length = ctypes.c_void_p(), wintypes.UINT()
        if not version.VerQueryValueW(data, "\\", ctypes.byref(info), ctypes.byref(length)):
            return ""
        ms, ls = ctypes.cast(info, ctypes.POINTER(wintypes.DWORD * 4)).contents[2:4]
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}"
    except Exception:  # noqa: BLE001 - only used for display
        return ""


def check_tools(putty_path: str = "") -> bool:
    """Check PuTTY, AWS CLI v2 and the Session Manager plugin are installed and run (and
    WinSCP, which is optional).
    Logs one line per finding; returns True when nothing is missing or broken."""
    problems = 0

    def ok(message, *args):
        log.info("      OK  " + message, *args, extra={"tag": "ok"})

    def fail(message, *args):
        nonlocal problems
        problems += 1
        log.error("      MISSING  " + message, *args)

    log.info("Checking PuTTY, AWS CLI, Session Manager plugin and WinSCP...", extra={"tag": "step"})

    # PuTTY: putty.exe has no console version flag, so ask plink.exe, installed next to it.
    putty = putty_path or paths.find_putty()
    if putty_path and not Path(putty_path).is_file():
        fail("PuTTY not found at the path set under Options: %s", putty_path)
    elif not putty:
        fail("PuTTY (putty.exe) not found on PATH or in Program Files. Install it: %s", PUTTY_URL)
    else:
        plink = Path(putty).with_name("plink.exe")
        version = "(version unknown)"
        if plink.is_file():
            try:
                version = _tool_version([str(plink), "-V"]).split(":")[-1].strip()  # "Release 0.83"
            except RuntimeError:
                pass
        ok("PuTTY %s: %s", version, putty)

    # AWS CLI: version 2 is what the app is built and tested with.
    aws = paths.find_aws()
    if not aws:
        fail("AWS CLI not found on PATH or in Program Files. Install AWS CLI v2: %s", AWS_CLI_URL)
    else:
        try:
            version = _tool_version([aws, "--version"])  # "aws-cli/2.x.y Python/... Windows/..."
        except RuntimeError as exc:
            fail("AWS CLI at %s does not run: %s", aws, exc)
        else:
            number = version.split()[0].partition("/")[2] if version.startswith("aws-cli/") else ""
            if number.startswith("2."):
                ok("AWS CLI %s: %s", number, aws)
            else:
                fail("AWS CLI v2 is required, found '%s' at %s. Install v2: %s", version, aws, AWS_CLI_URL)

    # Session Manager plugin: must run, and be on the Windows PATH so aws finds it from PuTTY.
    plugin = paths.find_ssm_plugin()
    if not plugin:
        fail("Session Manager plugin not found. Install it: %s", SSM_PLUGIN_URL)
    else:
        try:
            version = _tool_version([plugin, "--version"])
        except RuntimeError as exc:
            fail("Session Manager plugin at %s does not run: %s", plugin, exc)
        else:
            ok("Session Manager plugin %s: %s", version, plugin)
        if paths.on_windows_path(plugin):
            ok("The plugin's folder is on the Windows PATH, so saved PuTTY sessions can use it.")
        else:
            fail("The plugin's folder is not on the Windows PATH. Connecting from this app still works, "
                 "but saved sessions opened in PuTTY fail with 'Remote side unexpectedly closed'. "
                 "Add this folder to PATH, then sign out and in again: %s", Path(plugin).parent)

    # WinSCP: optional, only for "Save to WinSCP", so not finding it is not a problem.
    winscp = paths.find_winscp()
    if not winscp:
        log.info("      --  WinSCP not found (optional, only needed for 'Save to WinSCP' and 'Load from WinSCP'): %s", WINSCP_URL)
    else:
        ok("WinSCP %s: %s", _file_version(winscp) or "(version unknown)", winscp)
        ini = winscp_sessions.ini_file(winscp)
        if ini:
            log.warning("      NOTE  WinSCP keeps its sites in %s, not the registry, so sites saved with "
                        "'Save to WinSCP' will not show in it. Switch WinSCP to registry storage: "
                        "Options > Preferences > Storage.", ini)

    if problems:
        log.error("Tool check: %d problem(s) found, see above.", problems)
    else:
        log.info("Tool check passed: all tools found and working.", extra={"tag": "ok"})
    return problems == 0


class StepFailed(Exception):
    def __init__(self, step: str, message: str, hint: str | None = None):
        super().__init__(message)
        self.step, self.message, self.hint = step, message, hint


def aws_env() -> dict:
    return {**paths.tool_env(), "AWS_PAGER": ""}


def run_aws(aws: str, args: list[str], profile: str = "", region: str = "", timeout: int = 60):
    cmd = [aws, *args, *profile_region_args(profile, region)]
    log.debug("Running: %s", format_command_line(cmd))
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env=aws_env(), creationflags=CREATE_NO_WINDOW)


class Connector:
    """Runs the steps for one Connect click. Raises StepFailed on the first hard failure."""

    STEPS = [
        "Check the settings",
        "Find PuTTY, AWS CLI and Session Manager plugin",
        "Check AWS credentials",
        "Check the instance is online in SSM",
        "Check the private key",
        "Start PuTTY",
    ]

    def __init__(self, putty_path: str, proxy_mode: str, skip_aws_checks: bool = False):
        self.putty_path = putty_path
        self.proxy_mode = proxy_mode
        self.skip_aws_checks = skip_aws_checks  # skip steps 3-4 (the slow AWS calls)
        self._current = ""

    # -- logging helpers -------------------------------------------------
    def _step(self, number: int) -> None:
        self._current = f"step {number}/{len(self.STEPS)} ({self.STEPS[number - 1]})"
        log.info("[%d/%d] %s...", number, len(self.STEPS), self.STEPS[number - 1], extra={"tag": "step"})

    def _ok(self, message: str, *args) -> None:
        log.info("      OK  " + message, *args, extra={"tag": "ok"})

    def _detail(self, message: str, *args) -> None:
        log.info("          " + message, *args)

    SKIP_SETTING = "Options > Skip checks before connecting"  # where the user turns the skipping off

    def _skipped(self) -> None:
        log.info("      SKIPPED  (%s)", self.SKIP_SETTING)

    def _warn(self, message: str, *args) -> None:
        log.warning("      WARNING  " + message, *args)

    def _fail(self, message: str, hint: str | None = None) -> StepFailed:
        return StepFailed(self._current, message, hint)

    def _aws(self, aws: str, args: list[str], cfg: ConnectionConfig):
        try:
            result = run_aws(aws, args, cfg.profile, cfg.region)
        except subprocess.TimeoutExpired:
            raise self._fail("The AWS CLI did not answer within 60 seconds.",
                             "Check your network connection and that the profile's login does not wait "
                             "for input (e.g. an MFA code).")
        if result.stderr.strip():
            log.debug("aws stderr: %s", result.stderr.strip())
        return result

    def _aws_error(self, result) -> StepFailed:
        text = (result.stderr or result.stdout).strip() or f"aws exited with code {result.returncode}"
        return self._fail(text, hint_for(text))

    # -- the steps -------------------------------------------------------
    def run(self, cfg: ConnectionConfig) -> subprocess.Popen:
        self._step(1)
        errors = cfg.validate()
        if errors:
            raise self._fail(" ".join(errors))
        self._ok("Target %s, user '%s', SSH port %s, profile '%s', region '%s'",
                 cfg.instance_id, cfg.user or "(PuTTY will ask)", cfg.port,
                 cfg.profile or "default", cfg.region or "from profile")

        self._step(2)
        putty, aws = self._find_tools()

        self._step(3)
        if self.skip_aws_checks:
            self._skipped()
        else:
            self._check_credentials(aws, cfg)

        self._step(4)
        if self.skip_aws_checks:
            self._skipped()
        else:
            self._check_instance(aws, cfg)

        self._step(5)
        self._check_key(cfg)

        self._step(6)
        return self._launch(putty, aws, cfg)

    def _find_tools(self) -> tuple[str, str]:
        if self.putty_path:
            if not Path(self.putty_path).is_file():
                raise self._fail(f"PuTTY not found at '{self.putty_path}'.",
                                 "Fix the PuTTY path under Options, or clear it to auto-detect.")
            putty = self.putty_path
        else:
            putty = paths.find_putty()
            if not putty:
                raise self._fail("putty.exe was not found on PATH or in Program Files.",
                                 "Install PuTTY or set its path under Options.")
        self._ok("PuTTY: %s", putty)
        aws, plugin = self._find_aws_tools()

        # PuTTY sessions started from here get the folders added (see tool_env), but sessions
        # opened from PuTTY itself use Windows' PATH, and aws finds the plugin only through PATH.
        if not paths.on_windows_path(plugin):
            self._warn("The Session Manager plugin folder is not on the Windows PATH. Connecting from "
                       "this app works, but saved sessions opened directly in PuTTY will fail with "
                       "'Remote side unexpectedly closed'. Add this folder to PATH: %s",
                       Path(plugin).parent)
        return putty, aws

    def _find_aws_tools(self) -> tuple[str, str]:
        aws = paths.find_aws()
        if not aws:
            raise self._fail("The AWS CLI (aws.exe) was not found.", f"Install AWS CLI v2: {AWS_CLI_URL}")
        self._ok("AWS CLI: %s", aws)

        plugin = paths.find_ssm_plugin()
        if not plugin:
            raise self._fail("The Session Manager plugin was not found.", f"Install it: {SSM_PLUGIN_URL}")
        self._ok("Session Manager plugin: %s", plugin)
        for missing in paths.missing_tool_dirs():
            self._detail("Not on this app's PATH, adding it for the session: %s", missing)
        return aws, plugin

    def _check_credentials(self, aws: str, cfg: ConnectionConfig) -> None:
        result = self._aws(aws, ["sts", "get-caller-identity", "--output", "json"], cfg)
        if result.returncode != 0:
            raise self._aws_error(result)
        identity = json.loads(result.stdout)
        self._ok("Signed in as %s (account %s)", identity.get("Arn"), identity.get("Account"))

    def _check_instance(self, aws: str, cfg: ConnectionConfig) -> None:
        result = self._aws(aws, ["ssm", "describe-instance-information", "--output", "json",
                                 "--filters", f"Key=InstanceIds,Values={cfg.instance_id}"], cfg)
        if result.returncode != 0:
            if "AccessDenied" in result.stderr:
                self._warn("Not allowed to read SSM instance information; skipping this check.")
                return
            raise self._aws_error(result)
        items = json.loads(result.stdout).get("InstanceInformationList", [])
        if not items:
            raise self._fail(
                f"{cfg.instance_id} is not registered with SSM in region '{cfg.region or 'from profile'}'.",
                "Check the region and profile. The instance must be running, have the SSM agent, and an "
                "IAM role with the AmazonSSMManagedInstanceCore policy.")
        info = items[0]
        status = info.get("PingStatus", "?")
        if status != "Online":
            raise self._fail(f"SSM reports the instance as '{status}' (last seen {info.get('LastPingDateTime')}).",
                             "The instance may be stopped, or its SSM agent cannot reach AWS.")
        self._ok("Online: %s %s, computer name %s, agent %s", info.get("PlatformName", "?"),
                 info.get("PlatformVersion", ""), info.get("ComputerName", "?"), info.get("AgentVersion", "?"))

    def _check_key(self, cfg: ConnectionConfig) -> None:
        if not cfg.key_file:
            self._ok("No key file set: PuTTY will try Pageant, then ask for a password.")
            return
        key = Path(cfg.key_file)
        if not key.is_file():
            raise self._fail(f"Key file not found: {cfg.key_file}")
        if key.suffix.lower() != ".ppk":
            self._warn("'%s' is not a .ppk file. PuTTY needs PuTTY-format keys: convert it with "
                       "PuTTYgen (Conversions > Import key, then Save private key).", key.name)
        else:
            self._ok("Key file: %s", cfg.key_file)

    def _launch(self, putty: str, aws: str, cfg: ConnectionConfig) -> subprocess.Popen:
        proxy = build_proxy_command(cfg, self.proxy_mode, paths.aws_for_proxy_command(aws), paths.helper_argv())
        args = build_putty_args(putty, cfg, proxy)
        mode = "this app's helper (see [proxy] lines below)" if self.proxy_mode == "helper" else "aws CLI directly"
        self._detail("Proxy command (%s): %s", mode, proxy)
        self._detail("PuTTY command: %s", format_command_line(args))
        try:
            process = subprocess.Popen(args, env=paths.tool_env())
        except OSError as exc:
            raise self._fail(f"Could not start PuTTY: {exc}")
        self._ok("PuTTY started (process %d). The SSH session continues in the PuTTY window.", process.pid)
        return process


class SsmShellChecks(Connector):
    """Checks before opening a keyless SSM shell: no PuTTY, no key, no SSH user."""

    STEPS = [
        "Check the settings",
        "Find AWS CLI and Session Manager plugin",
        "Check AWS credentials",
        "Check the instance is online in SSM",
    ]
    SKIP_SETTING = "SSM tab > Shell > Skip checks before connecting"

    def __init__(self, skip_aws_checks: bool = False):
        super().__init__("", "aws", skip_aws_checks)

    def run(self, cfg: ConnectionConfig) -> str:  # type: ignore[override]
        """Returns the path of aws.exe to start the session with."""
        self._step(1)
        if not cfg.instance_id:
            raise self._fail("Instance ID is required.")
        errors = [e for e in cfg.validate() if "instance" in e.lower()]
        if errors:
            raise self._fail(" ".join(errors))
        self._ok("Target %s, profile '%s', region '%s'", cfg.instance_id,
                 cfg.profile or "default", cfg.region or "from profile")
        self._step(2)
        aws, _plugin = self._find_aws_tools()
        self._step(3)
        if self.skip_aws_checks:
            self._skipped()
        else:
            self._check_credentials(aws, cfg)
        self._step(4)
        if self.skip_aws_checks:
            self._skipped()
        else:
            self._check_instance(aws, cfg)
        return aws
