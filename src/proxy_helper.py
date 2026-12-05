"""Proxy-helper mode: PuTTY runs this instead of aws directly, so the SSM session's
messages and exit code land in proxy.log, which the app shows in its log screen.

stdin/stdout carry the SSH connection, so nothing here may write to stdout.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime

from . import paths
from .commands import profile_region_args, format_command_line

MAX_LOG_BYTES = 1_000_000


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="sssh --proxy")
    parser.add_argument("--proxy", action="store_true")
    parser.add_argument("--target", required=True)
    parser.add_argument("--port", default="22")
    parser.add_argument("--profile", default="")
    parser.add_argument("--region", default="")
    args = parser.parse_args(argv)

    log_path = paths.proxy_log_path()
    if log_path.exists() and log_path.stat().st_size > MAX_LOG_BYTES:
        log_path.replace(log_path.with_suffix(".log.1"))

    with open(log_path, "a", encoding="utf-8") as log_file:

        def write(message: str) -> None:
            log_file.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {args.target}: {message}\n")
            log_file.flush()

        def report(message: str) -> None:  # to the log and to PuTTY's Event Log
            write(message)
            if sys.stderr:
                sys.stderr.write(message + "\n")
                sys.stderr.flush()

        aws = paths.find_aws()
        if not aws:
            report("ERROR: aws.exe not found on PATH or in Program Files")
            return 2

        cmd = [aws, "ssm", "start-session", "--target", args.target,
               "--document-name", "AWS-StartSSHSession", "--parameters", f"portNumber={args.port}",
               *profile_region_args(args.profile, args.region)]
        write("starting: " + format_command_line(cmd))
        try:
            # stdin/stdout are inherited, so the SSH bytes flow straight between PuTTY and aws.
            proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, env=paths.tool_env())
        except OSError as exc:
            report(f"ERROR: could not start aws: {exc}")
            return 2

        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                report(f"aws: {line}")
        code = proc.wait()
        write(f"SSM session ended, exit code {code}")
        return code
