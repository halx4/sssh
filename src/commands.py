"""Build the PuTTY command line and the SSM proxy command it runs."""

from __future__ import annotations

import shlex
import subprocess

from .config import ConnectionConfig

# Placeholders swapped for PuTTY's %host / %port after escaping the rest.
_HOST = "PCHOSTPLACEHOLDER"
_PORT = "PCPORTPLACEHOLDER"


def putty_escape(text: str) -> str:
    """PuTTY expands backslash escapes and %-tokens in proxy commands; make text literal."""
    return text.replace("\\", "\\\\").replace("%", "%%")


def putty_unescape(text: str) -> str:
    out, i = [], 0
    while i < len(text):
        ch, nxt = text[i], text[i + 1 : i + 2]
        if (ch == "\\" and nxt in ("\\", "%")) or (ch == "%" and nxt == "%"):
            out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def profile_region_args(profile: str, region: str) -> list[str]:
    args = []
    if profile:
        args += ["--profile", profile]
    if region:
        args += ["--region", region]
    return args


def build_proxy_command(cfg: ConnectionConfig, mode: str, aws_exe: str, helper: list[str]) -> str:
    """The command PuTTY runs as its 'local proxy'; profile and region are baked in."""
    if mode == "helper":
        args = [*helper, "--proxy", "--target", _HOST, "--port", _PORT]
    else:
        args = [aws_exe, "ssm", "start-session", "--target", _HOST,
                "--document-name", "AWS-StartSSHSession", "--parameters", f"portNumber={_PORT}"]
    args += profile_region_args(cfg.profile, cfg.region)
    line = putty_escape(subprocess.list2cmdline(args))
    return line.replace(_HOST, "%host").replace(_PORT, "%port")


def build_putty_args(putty_exe: str, cfg: ConnectionConfig, proxy_command: str) -> list[str]:
    args = [putty_exe, "-ssh", "-P", cfg.port]
    if cfg.user:
        args += ["-l", cfg.user]
    if cfg.key_file:
        args += ["-i", cfg.key_file]
    for fw in cfg.forwards:
        args += fw.cli_args()
    args += ["-proxycmd", proxy_command, cfg.instance_id]
    return args


def format_command_line(args: list[str]) -> str:
    return subprocess.list2cmdline(args)


def parse_proxy_command(command: str) -> dict:
    """Pull profile, region and mode back out of a saved proxy command."""
    text = putty_unescape(command or "")
    try:
        tokens = [t.strip('"') for t in shlex.split(text, posix=False)]
    except ValueError:
        tokens = text.split()

    def value_after(flag: str) -> str:
        for i, tok in enumerate(tokens[:-1]):
            if tok == flag:
                return tokens[i + 1]
        return ""

    is_helper = "--proxy" in tokens
    return {
        "profile": value_after("--profile"),
        "region": value_after("--region"),
        "mode": "helper" if is_helper else "aws",
        "is_ssm": is_helper or ("ssm" in tokens and "start-session" in tokens),
    }
