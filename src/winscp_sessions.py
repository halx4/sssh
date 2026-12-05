"""Read and write WinSCP sites (HKCU\\Software\\Martin Prikryl\\WinSCP 2\\Sessions).

WinSCP reads the same proxy settings as PuTTY: ProxyMethod 5 (local command) and the command in
ProxyTelnetCommand, with %host / %port and PuTTY's escapes. Checked with WinSCP 6.7.
"""

from __future__ import annotations

import os
import winreg
from dataclasses import dataclass
from pathlib import Path

from .commands import parse_proxy_command
from .config import ConnectionConfig

SESSIONS_KEY = r"Software\Martin Prikryl\WinSCP 2\Sessions"
PROXY_LOCAL_COMMAND = 5
SSH_PROTOCOLS = (0, 1, 2)  # FSProtocol: SCP, SFTP (SCP fallback), SFTP. Others are FTP, WebDAV, S3
_UTF8_MARK = "%EF%BB%BF"  # WinSCP's prefix for key names written as UTF-8


def _escape(data: bytes) -> str:
    return "".join(chr(b) if 0x20 < b <= 0x7E and chr(b) not in " \\*?%" else f"%{b:02X}" for b in data)


def _key_names(name: str) -> list[str]:
    """Registry key names WinSCP accepts for a site name, preferred first. "/" separates
    folders and is kept. Non-ASCII names: UTF-8 (any character), or the ANSI code page."""
    if name.isascii():
        return [_escape(name.encode("ascii"))]
    names = [_UTF8_MARK + _escape(name.encode("utf-8"))]
    try:
        names.append(_escape(name.encode("mbcs", "strict")))
    except UnicodeEncodeError:
        pass
    return names


def _unescape(text: str) -> str:
    """Decode %XX escapes (key names, and file paths stored as C:%5CUsers...). WinSCP writes
    non-ASCII text as UTF-8 after a %EF%BB%BF mark, older entries in the ANSI code page."""
    utf8 = text.startswith(_UTF8_MARK)
    if utf8:
        text = text[len(_UTF8_MARK):]
    buf, i = bytearray(), 0
    while i < len(text):
        if text[i] == "%" and i + 2 < len(text):
            try:
                buf.append(int(text[i + 1:i + 3], 16))
                i += 3
                continue
            except ValueError:
                pass
        buf.extend(text[i].encode("utf-8" if utf8 else "mbcs", "replace"))
        i += 1
    if utf8:
        return buf.decode("utf-8", "replace")
    try:
        return buf.decode("utf-8")  # plain ASCII, or UTF-8 without the mark
    except UnicodeDecodeError:
        return buf.decode("mbcs", "replace")


def _existing_key(name: str) -> str | None:
    for key in _key_names(name):
        try:
            winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{SESSIONS_KEY}\\{key}").Close()
            return key
        except FileNotFoundError:
            continue
    return None


def site_exists(name: str) -> bool:
    return _existing_key(name) is not None


def ini_file(winscp_exe: str | None) -> str | None:
    """WinSCP keeps its settings in WinSCP.ini instead of the registry when that file exists
    next to WinSCP.exe or in %APPDATA%. Sites written to the registry are then not shown."""
    candidates = [Path(winscp_exe).with_name("WinSCP.ini")] if winscp_exe else []
    if os.environ.get("APPDATA"):
        candidates.append(Path(os.environ["APPDATA"], "WinSCP.ini"))
    return next((str(p) for p in candidates if p.is_file()), None)


def save_site(name: str, cfg: ConnectionConfig, proxy_command: str) -> None:
    """Create or update a site. Values not listed here (passwords, folders, preferences...) are
    kept. WinSCP has no port forwarding, so the forwards are not saved."""
    path = f"{SESSIONS_KEY}\\{_existing_key(name) or _key_names(name)[0]}"
    values = {
        "HostName": (winreg.REG_SZ, cfg.instance_id),
        "PortNumber": (winreg.REG_DWORD, int(cfg.port)),
        "UserName": (winreg.REG_SZ, cfg.user),
        # WinSCP stores file paths %-escaped (C:%5CUsers...) and decodes them when reading
        "PublicKeyFile": (winreg.REG_SZ, cfg.key_file.replace("%", "%25").replace("\\", "%5C")),
        "ProxyMethod": (winreg.REG_DWORD, PROXY_LOCAL_COMMAND),
        "ProxyTelnetCommand": (winreg.REG_SZ, proxy_command),
    }
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
        for value_name, (kind, data) in values.items():
            winreg.SetValueEx(key, value_name, 0, kind, data)
        try:  # an FTP/WebDAV/S3 site: back to WinSCP's default, SFTP
            if winreg.QueryValueEx(key, "FSProtocol")[0] not in SSH_PROTOCOLS:
                winreg.DeleteValue(key, "FSProtocol")
        except FileNotFoundError:
            pass


def list_sites() -> list[str]:
    """Site names as WinSCP shows them ("Folder/site"), without folders, workspaces and the
    default settings."""
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, SESSIONS_KEY)
    except FileNotFoundError:
        return []
    names = []
    with root:
        index = 0
        while True:
            try:
                key_name = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            with winreg.OpenKey(root, key_name) as key:
                if _value(key, "IsFolder", 0) or _value(key, "IsWorkspace", 0):
                    continue
            name = _unescape(key_name)
            if name != "Default Settings":
                names.append(name)
    return sorted(names, key=str.lower)


def _value(key, name: str, default):
    try:
        return winreg.QueryValueEx(key, name)[0]
    except FileNotFoundError:
        return default


@dataclass
class LoadedSite:
    config: ConnectionConfig
    is_ssm: bool
    proxy_mode: str
    ssh: bool  # SFTP or SCP; False for FTP, WebDAV, S3


def load_site(name: str) -> LoadedSite:
    key_name = _existing_key(name)
    if key_name is None:
        raise FileNotFoundError(f"no WinSCP site called '{name}'")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{SESSIONS_KEY}\\{key_name}") as key:
        proxy = str(_value(key, "ProxyTelnetCommand", "")) \
            if _value(key, "ProxyMethod", 0) == PROXY_LOCAL_COMMAND else ""
        parsed = parse_proxy_command(proxy) if proxy else {}
        cfg = ConnectionConfig(
            profile=parsed.get("profile", ""),
            region=parsed.get("region", ""),
            instance_id=_unescape(str(_value(key, "HostName", ""))),
            user=_unescape(str(_value(key, "UserName", ""))),
            port=str(_value(key, "PortNumber", 22)),
            key_file=_unescape(str(_value(key, "PublicKeyFile", ""))),
        )
        ssh = _value(key, "FSProtocol", 2) in SSH_PROTOCOLS
    return LoadedSite(cfg, bool(parsed.get("is_ssm")), parsed.get("mode", "aws"), ssh)
