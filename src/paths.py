"""Where the external tools and the app's own files live."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

APP_NAME = "sssh"
APP_TITLE = "sssh — super-ssh"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
# window icon; build.ps1 also bundles it (PROJECT_ROOT is the bundle folder in the .exe)
APP_ICON = PROJECT_ROOT / "assets" / "sssh.ico"


def app_dir() -> Path:
    """Folder for settings and logs: %APPDATA%\\sssh."""
    base = Path(os.environ.get("APPDATA") or str(Path.home()))
    folder = base / APP_NAME
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def settings_path() -> Path:
    return app_dir() / "settings.json"


def app_log_path() -> Path:
    return app_dir() / "app.log"


def proxy_log_path() -> Path:
    return app_dir() / "proxy.log"


def _program_files(*parts: str) -> list[Path]:
    roots = {os.environ.get(v) for v in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)")}
    return [Path(root, *parts) for root in roots if root]


def _find(name: str, defaults: list[Path]) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for candidate in defaults:
        if candidate.is_file():
            return str(candidate)
    return None


def find_putty() -> str | None:
    return _find("putty", _program_files("PuTTY", "putty.exe"))


def find_winscp() -> str | None:
    # "winscp.exe", not "winscp": PATHEXT would find the console tool WinSCP.com first
    local = os.environ.get("LOCALAPPDATA")
    return _find("winscp.exe", _program_files("WinSCP", "WinSCP.exe")
                 + ([Path(local, "Programs", "WinSCP", "WinSCP.exe")] if local else []))


def find_aws() -> str | None:
    return _find("aws", _program_files("Amazon", "AWSCLIV2", "aws.exe"))


def find_ssm_plugin() -> str | None:
    return _find(
        "session-manager-plugin",
        _program_files("Amazon", "SessionManagerPlugin", "bin", "session-manager-plugin.exe"),
    )


def _norm(folder: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expandvars(folder.strip().strip('"'))))


def windows_path_dirs() -> set[str]:
    """Folders on the PATH stored in Windows (machine + user), which is what a freshly
    started PuTTY gets. The app's own PATH can be shorter, e.g. when it was started
    from a terminal with a modified environment."""
    import winreg

    folders = set()
    for hive, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(hive, key) as handle:
                value = winreg.QueryValueEx(handle, "Path")[0]
        except OSError:
            continue
        folders.update(_norm(d) for d in value.split(os.pathsep) if d.strip())
    return folders


def on_windows_path(tool: str) -> bool:
    return _norm(str(Path(tool).parent)) in windows_path_dirs()


def missing_tool_dirs() -> list[str]:
    """Folders of aws.exe and session-manager-plugin.exe that this process's PATH lacks."""
    have = {_norm(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d.strip()}
    missing = []
    for tool in (find_aws(), find_ssm_plugin()):
        if tool:
            folder = str(Path(tool).parent)
            if _norm(folder) not in have and folder not in missing:
                missing.append(folder)
    return missing


def tool_env() -> dict[str, str]:
    """Environment for aws and PuTTY. aws finds session-manager-plugin only through PATH,
    so make sure both folders are on it."""
    env = dict(os.environ)
    extra = missing_tool_dirs()
    if extra:
        env["PATH"] = os.pathsep.join([*extra, env.get("PATH", "")])
    return env


def aws_for_proxy_command(aws_path: str | None) -> str:
    """Plain 'aws' when Windows' PATH finds it (saved sessions then also work on other
    machines); otherwise the full path."""
    if not aws_path or on_windows_path(aws_path):
        return "aws"
    return aws_path


def helper_argv() -> list[str]:
    """Command that starts this app in proxy-helper mode (used inside PuTTY's proxy command)."""
    if getattr(sys, "frozen", False):  # packaged as an .exe later
        return [sys.executable]
    exe = Path(sys.executable)
    # PuTTY talks to the proxy over stdin/stdout, so use the console interpreter.
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        exe = exe.with_name("python.exe")
    return [str(exe), str(PROJECT_ROOT / "run.py")]
