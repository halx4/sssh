"""List the instances a profile can see in a region, for the Instance ID dropdown."""

from __future__ import annotations

import json
from dataclasses import dataclass

from .connect import hint_for, run_aws

# Dropdown order of states ("Online" is how the SSM fallback reports a reachable instance).
_STATE_ORDER = {"running": 0, "Online": 0, "pending": 1, "stopping": 2, "stopped": 3}

# Dropdown line colour per state (the whole line is coloured: Tk lists cannot colour one character).
STATE_COLOURS = {
    "running": "#1a7f37", "Online": "#1a7f37",  # green
    "pending": "#b26a00", "stopping": "#b26a00",  # orange
    "stopped": "#c62828", "ConnectionLost": "#c62828", "Inactive": "#c62828",  # red
}
OTHER_STATE_COLOUR = "#777777"  # grey


def state_colour(state: str) -> str:
    return STATE_COLOURS.get(state, OTHER_STATE_COLOUR)


@dataclass
class InstanceInfo:
    instance_id: str
    name: str = ""
    state: str = ""
    detail: str = ""  # instance type (EC2) or platform (SSM)

    def label(self) -> str:
        return f"●  {self.name or '(no name)'}  —  {self.instance_id}  [{self.state}]"

    def describe(self) -> str:
        return " · ".join(p for p in (self.name or "(no Name tag)", self.state, self.detail) if p)


class InstanceListError(Exception):
    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


def _error(result) -> InstanceListError:
    text = (result.stderr or result.stdout).strip() or f"aws exited with code {result.returncode}"
    return InstanceListError(text, hint_for(text))


def _name_tag(tags) -> str:
    for tag in tags or []:
        if tag.get("Key") == "Name":
            return tag.get("Value", "")
    return ""


def _from_ec2(aws: str, profile: str, region: str):
    result = run_aws(aws, [
        "ec2", "describe-instances", "--output", "json",
        "--filters", "Name=instance-state-name,Values=pending,running,stopping,stopped",
        "--query", "Reservations[].Instances[].{id:InstanceId,state:State.Name,type:InstanceType,tags:Tags}",
    ], profile, region, timeout=90)
    if result.returncode != 0:
        return result, None
    items = json.loads(result.stdout or "[]") or []
    return result, [InstanceInfo(i["id"], _name_tag(i.get("tags")), i.get("state") or "", i.get("type") or "")
                    for i in items]


def _from_ssm(aws: str, profile: str, region: str) -> list[InstanceInfo]:
    """Fallback when EC2 listing is not allowed: the nodes SSM knows about."""
    result = run_aws(aws, [
        "ssm", "describe-instance-information", "--output", "json",
        "--query", "InstanceInformationList[].{id:InstanceId,ping:PingStatus,computer:ComputerName,"
                   "platform:PlatformName}",
    ], profile, region, timeout=90)
    if result.returncode != 0:
        raise _error(result)
    items = json.loads(result.stdout or "[]") or []
    return [InstanceInfo(i["id"], i.get("computer") or "", i.get("ping") or "", i.get("platform") or "")
            for i in items]


def list_instances(aws: str, profile: str, region: str) -> tuple[list[InstanceInfo], str]:
    """Returns (instances, source), where source is 'EC2' or 'SSM'."""
    result, found = _from_ec2(aws, profile, region)
    source = "EC2"
    if found is None:
        if not any(code in result.stderr for code in ("UnauthorizedOperation", "AccessDenied")):
            raise _error(result)
        found, source = _from_ssm(aws, profile, region), "SSM"
    # running first, then the other states; within a state alphabetical by name (case ignored),
    # instances without a name last, then by ID
    found.sort(key=lambda i: (_STATE_ORDER.get(i.state, len(_STATE_ORDER)), not i.name,
                              i.name.casefold(), i.instance_id))
    return found, source
