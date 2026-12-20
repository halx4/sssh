"""Connection settings entered in the form, and the app's own preferences."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

INSTANCE_ID_RE = re.compile(r"^(i-[0-9a-f]{8}([0-9a-f]{9})?|mi-[0-9a-f]{17})$")
LISTEN_RE = re.compile(r"^([^\s:]+:)?(\d{1,5})$")  # "8080" or "127.0.0.1:8080"
DEST_RE = re.compile(r"^[^\s:,]+:(\d{1,5})$")  # "db.internal:5432"

FORWARD_KINDS = ("L", "R", "D")

# Offered in the Region dropdown as "code — name"; any other region code can be typed.
AWS_REGION_NAMES = {
    "us-east-1": "US East (N. Virginia)",
    "us-east-2": "US East (Ohio)",
    "us-west-1": "US West (N. California)",
    "us-west-2": "US West (Oregon)",
    "ca-central-1": "Canada (Central)",
    "ca-west-1": "Canada West (Calgary)",
    "mx-central-1": "Mexico (Central)",
    "sa-east-1": "South America (São Paulo)",
    "eu-central-1": "Europe (Frankfurt)",
    "eu-central-2": "Europe (Zurich)",
    "eu-north-1": "Europe (Stockholm)",
    "eu-south-1": "Europe (Milan)",
    "eu-south-2": "Europe (Spain)",
    "eu-west-1": "Europe (Ireland)",
    "eu-west-2": "Europe (London)",
    "eu-west-3": "Europe (Paris)",
    "il-central-1": "Israel (Tel Aviv)",
    "me-central-1": "Middle East (UAE)",
    "me-south-1": "Middle East (Bahrain)",
    "af-south-1": "Africa (Cape Town)",
    "ap-east-1": "Asia Pacific (Hong Kong)",
    "ap-east-2": "Asia Pacific (Taipei)",
    "ap-south-1": "Asia Pacific (Mumbai)",
    "ap-south-2": "Asia Pacific (Hyderabad)",
    "ap-northeast-1": "Asia Pacific (Tokyo)",
    "ap-northeast-2": "Asia Pacific (Seoul)",
    "ap-northeast-3": "Asia Pacific (Osaka)",
    "ap-southeast-1": "Asia Pacific (Singapore)",
    "ap-southeast-2": "Asia Pacific (Sydney)",
    "ap-southeast-3": "Asia Pacific (Jakarta)",
    "ap-southeast-4": "Asia Pacific (Melbourne)",
    "ap-southeast-5": "Asia Pacific (Malaysia)",
    "ap-southeast-6": "Asia Pacific (New Zealand)",
    "ap-southeast-7": "Asia Pacific (Thailand)",
    "cn-north-1": "China (Beijing)",
    "cn-northwest-1": "China (Ningxia)",
    "us-gov-east-1": "AWS GovCloud (US-East)",
    "us-gov-west-1": "AWS GovCloud (US-West)",
}
AWS_REGIONS = list(AWS_REGION_NAMES)
# Shape of region codes, so newer regions not in the list above are accepted too.
REGION_RE = re.compile(r"^[a-z]{2}(-gov|-iso[a-z]?)?-[a-z]+-\d{1,2}$")


def is_valid_region(name: str) -> bool:
    return name in AWS_REGIONS or bool(REGION_RE.match(name))


def region_label(code: str) -> str:
    """'eu-west-1' -> 'eu-west-1  —  Europe (Ireland)'; unknown codes stay as they are."""
    name = AWS_REGION_NAMES.get(code)
    return f"{code}  —  {name}" if name else code


def region_code(text: str) -> str:
    """The region code in what the Region field holds: a code, a full 'code — name' entry,
    or a region's name ('Europe (Ireland)' or just 'Ireland')."""
    text = text.strip()
    if not text:
        return ""
    first = text.split()[0]
    if first in AWS_REGION_NAMES or REGION_RE.match(first):
        return first
    wanted = text.lower()
    matches = []
    for code, name in AWS_REGION_NAMES.items():
        # the part in brackets, e.g. "ireland"; not "us-east" (GovCloud), which a half-typed
        # "us-east-1" would match
        short = name[name.find("(") + 1:-1].lower() if "(" in name else ""
        if wanted == name.lower() or (wanted == short and "-" not in short):
            matches.append(code)
    return matches[0] if len(matches) == 1 else text


def _valid_port(text: str) -> bool:
    return text.isdigit() and 1 <= int(text) <= 65535


@dataclass
class PortForward:
    """One PuTTY port forward: L = local, R = remote, D = dynamic (SOCKS)."""

    kind: str
    source: str
    destination: str = ""

    def validate(self) -> list[str]:
        errors = []
        if self.kind not in FORWARD_KINDS:
            errors.append(f"Unknown forward type '{self.kind}'.")
        match = LISTEN_RE.match(self.source)
        if not match or not _valid_port(match.group(2)):
            errors.append(f"Listen port '{self.source}' must be a port, or address:port.")
        if self.kind != "D":
            match = DEST_RE.match(self.destination)
            if not match or not _valid_port(match.group(1)):
                errors.append(f"Destination '{self.destination}' must be host:port.")
        return errors

    def cli_args(self) -> list[str]:
        value = self.source if self.kind == "D" else f"{self.source}:{self.destination}"
        return [f"-{self.kind}", value]

    def to_registry(self) -> str:
        # PuTTY stores "L8080=host:80", "R9000=host:22" and dynamic ones as "D1080".
        if self.kind == "D":
            return f"D{self.source}"
        return f"{self.kind}{self.source}={self.destination}"


def parse_registry_forwards(value: str) -> list[PortForward]:
    forwards = []
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        key, _, dest = item.partition("=")
        if key[:1] in ("4", "6"):  # IPv4/IPv6-only marker
            key = key[1:]
        kind, source = key[:1].upper(), key[1:]
        if dest == "D":  # older in-memory style "L1080=D"
            kind, dest = "D", ""
        if kind in FORWARD_KINDS and source:
            forwards.append(PortForward(kind, source, dest))
    return forwards


def format_registry_forwards(forwards: list[PortForward]) -> str:
    return ",".join(f.to_registry() for f in forwards)


@dataclass
class ConnectionConfig:
    profile: str = ""
    region: str = ""
    instance_id: str = ""
    user: str = "ec2-user"
    port: str = "22"
    key_file: str = ""
    forwards: list[PortForward] = field(default_factory=list)

    def validate(self) -> list[str]:
        errors = []
        if not self.instance_id:
            errors.append("Instance ID is required.")
        elif not INSTANCE_ID_RE.match(self.instance_id):
            errors.append(f"'{self.instance_id}' does not look like an instance ID (i-... or mi-...).")
        if not _valid_port(self.port):
            errors.append("SSH port must be a number between 1 and 65535.")
        for fw in self.forwards:
            errors.extend(fw.validate())
        return errors

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> "ConnectionConfig":
        data = dict(data or {})
        forwards = [PortForward(**f) for f in data.pop("forwards", []) if isinstance(f, dict)]
        known = {k: str(v) for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known, forwards=forwards)


@dataclass
class AppSettings:
    putty_path: str = ""  # empty = auto-detect
    proxy_mode: str = "aws"  # "aws" (aws CLI directly) or "helper" (this app, extra logging)
    session_name: str = ""
    minimize_on_connect: bool = False  # minimize the window once PuTTY / the shell has started
    skip_aws_checks: bool = False  # Connect: skip the credentials / instance-online checks
    window: dict = field(default_factory=dict)  # geometry, maximized, divider position, tab
    last_connection: dict = field(default_factory=dict)
    ssm_skip_aws_checks: bool = False  # SSM tab, Start shell: skip the same checks
    ssm_target: dict = field(default_factory=dict)  # SSM tab: profile, region, instance_id
    ssm_tunnels: list = field(default_factory=list)  # SSM tab: saved tunnel definitions

    @classmethod
    def load(cls, path: Path) -> "AppSettings":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
