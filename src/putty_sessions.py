"""Read and write PuTTY saved sessions (HKCU\\Software\\SimonTatham\\PuTTY\\Sessions)."""

from __future__ import annotations

import winreg
from dataclasses import dataclass

from .commands import parse_proxy_command
from .config import ConnectionConfig, format_registry_forwards, parse_registry_forwards

SESSIONS_KEY = r"Software\SimonTatham\PuTTY\Sessions"
DEFAULT_SESSION = "Default Settings"
PROXY_LOCAL_COMMAND = 5


def munge(name: str) -> str:
    """Encode a session name the way PuTTY does for registry key names."""
    out = []
    for i, ch in enumerate(name):
        if ch in " \\*?%" or not (" " < ch <= "~") or (ch == "." and i == 0):
            out.extend(f"%{b:02X}" for b in ch.encode("mbcs", "replace"))
        else:
            out.append(ch)
    return "".join(out)


def unmunge(key: str) -> str:
    buf, i = bytearray(), 0
    while i < len(key):
        if key[i] == "%" and i + 2 < len(key):
            try:
                buf.append(int(key[i + 1 : i + 3], 16))
                i += 3
                continue
            except ValueError:
                pass
        buf.extend(key[i].encode("mbcs", "replace"))
        i += 1
    return buf.decode("mbcs", "replace")


def list_sessions() -> list[str]:
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, SESSIONS_KEY)
    except FileNotFoundError:
        return []
    names = []
    with root:
        index = 0
        while True:
            try:
                sub = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            name = unmunge(sub)
            if name != DEFAULT_SESSION:
                names.append(name)
    return sorted(names, key=str.lower)


def session_exists(name: str) -> bool:
    try:
        winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{SESSIONS_KEY}\\{munge(name)}").Close()
        return True
    except FileNotFoundError:
        return False


def save_session(name: str, cfg: ConnectionConfig, proxy_command: str) -> None:
    """Create or update a session. Values not listed here (colours, fonts...) are kept."""
    values = {
        "Present": (winreg.REG_DWORD, 1),
        "HostName": (winreg.REG_SZ, cfg.instance_id),
        "Protocol": (winreg.REG_SZ, "ssh"),
        "PortNumber": (winreg.REG_DWORD, int(cfg.port)),
        "UserName": (winreg.REG_SZ, cfg.user),
        "PublicKeyFile": (winreg.REG_SZ, cfg.key_file),
        "ProxyMethod": (winreg.REG_DWORD, PROXY_LOCAL_COMMAND),
        "ProxyTelnetCommand": (winreg.REG_SZ, proxy_command),
        "PortForwardings": (winreg.REG_SZ, format_registry_forwards(cfg.forwards)),
        "WarnOnClose": (winreg.REG_DWORD, 0),  # "Warn before closing window": off
    }
    path = f"{SESSIONS_KEY}\\{munge(name)}"
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
        for value_name, (kind, data) in values.items():
            winreg.SetValueEx(key, value_name, 0, kind, data)


@dataclass
class LoadedSession:
    config: ConnectionConfig
    proxy_method: int
    proxy_command: str
    is_ssm: bool
    proxy_mode: str


def load_session(name: str) -> LoadedSession:
    path = f"{SESSIONS_KEY}\\{munge(name)}"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:

        def get(value_name, default):
            try:
                return winreg.QueryValueEx(key, value_name)[0]
            except FileNotFoundError:
                return default

        host = str(get("HostName", ""))
        user = str(get("UserName", ""))
        if "@" in host:  # PuTTY also accepts "user@host" in the host field
            host_user, host = host.rsplit("@", 1)
            user = user or host_user
        proxy_method = int(get("ProxyMethod", 0))
        proxy_command = str(get("ProxyTelnetCommand", ""))
        parsed = parse_proxy_command(proxy_command) if proxy_method == PROXY_LOCAL_COMMAND else {}
        cfg = ConnectionConfig(
            profile=parsed.get("profile", ""),
            region=parsed.get("region", ""),
            instance_id=host,
            user=user,
            port=str(get("PortNumber", 22)),
            key_file=str(get("PublicKeyFile", "")),
            forwards=parse_registry_forwards(str(get("PortForwardings", ""))),
        )
    return LoadedSession(cfg, proxy_method, proxy_command,
                         bool(parsed.get("is_ssm")), parsed.get("mode", "aws"))
