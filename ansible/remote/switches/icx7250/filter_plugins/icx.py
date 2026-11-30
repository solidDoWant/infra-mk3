"""Filters for reading FastIron (ICX) state in setup.yaml.

The commscope.icx modules can't read this firmware's state (FastIron
08.0.95): on a switch that already matches, icx_system, icx_interface and
icx_vlan still report changes and re-send their whole config. So setup.yaml
compares against `show running-config` itself, and these filters parse it.
"""

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

# FastIron `clock timezone us <zone>` names (with `clock summer-time`) ->
# canonical IANA zones. The US/* aliases aren't installed everywhere.
_US_ZONES = {
    "alaska": "America/Anchorage",
    "aleutian": "America/Adak",
    "arizona": "America/Phoenix",
    "central": "America/Chicago",
    "east-indiana": "America/Indiana/Indianapolis",
    "eastern": "America/New_York",
    "hawaii": "Pacific/Honolulu",
    "michigan": "America/Detroit",
    "mountain": "America/Denver",
    "pacific": "America/Los_Angeles",
    "samoa": "Pacific/Pago_Pago",
}


def icx_config_blocks(config):
    """Split `show running-config` into top-level lines and their children.

    Returns a dict mapping each top-level line (e.g. "vlan 100 name
    Management by port", "hostname switch-02") to the list of its indented
    child lines, stripped. Lines that are only "!" end a block.
    """
    blocks = {}
    current = None
    for raw in config.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.strip() == "!":
            current = None
            continue
        if line.startswith(" "):
            if current is not None:
                blocks[current].append(line.strip())
            continue
        current = line.strip()
        blocks.setdefault(current, [])
    return blocks


def icx_block(blocks, pattern):
    """Return the children of the first top-level line matching `pattern`
    (a regex anchored at the start), or None if there's none."""
    regex = re.compile(pattern)
    for header, children in blocks.items():
        if regex.match(header):
            return children
    return None


def icx_ports(text):
    """Expand a FastIron port list into module-style names.

    "ethe 1/1/1 to 1/1/3 ethe 1/1/23 lag 100" ->
    ["ethernet 1/1/1", "ethernet 1/1/2", "ethernet 1/1/3",
     "ethernet 1/1/23", "lag 100"]
    """
    tokens = text.split()
    ports = []
    i = 0
    while i < len(tokens):
        kind = tokens[i]
        if kind in ("ethe", "ethernet") and i + 1 < len(tokens):
            start = tokens[i + 1]
            if i + 3 < len(tokens) and tokens[i + 2] == "to":
                end = tokens[i + 3]
                prefix, first = start.rsplit("/", 1)
                end_prefix, last = end.rsplit("/", 1)
                if prefix != end_prefix:
                    raise ValueError(f"port range across modules: {start} to {end}")
                ports.extend(f"ethernet {prefix}/{n}" for n in range(int(first), int(last) + 1))
                i += 4
            else:
                ports.append(f"ethernet {start}")
                i += 2
        elif kind == "lag" and i + 1 < len(tokens):
            ports.append(f"lag {tokens[i + 1]}")
            i += 2
        else:
            i += 1
    return ports


def icx_vlan_members(children, kind):
    """All "untagged" or "tagged" ports listed in a VLAN block's children."""
    ports = []
    for line in children or []:
        if line.startswith(kind + " "):
            ports.extend(icx_ports(line[len(kind) + 1:]))
    return sorted(set(ports))


def icx_zone(name):
    """IANA zone for a FastIron timezone like "us central"."""
    parts = name.lower().split()
    if len(parts) == 2 and parts[0] == "us" and parts[1] in _US_ZONES:
        return _US_ZONES[parts[1]]
    raise ValueError(f"no IANA zone known for FastIron timezone {name!r}")


def icx_now(name):
    """The current time in the switch's timezone, as `clock set` wants it:
    {"time": "HH:MM:SS", "date": "MM-DD-YYYY", "epoch": seconds}."""
    now = datetime.now(ZoneInfo(icx_zone(name)))
    return {
        "time": now.strftime("%H:%M:%S"),
        "date": now.strftime("%m-%d-%Y"),
        "epoch": int(now.timestamp()),
    }


def icx_clock_epoch(clock, name):
    """Seconds since the epoch for the switch's `show clock` reading, parsed
    as ["HH:MM:SS", "Mon DD YYYY"] in the switch's timezone. None if empty."""
    time, date = clock
    if not time or not date:
        return None
    local = datetime.strptime(f"{date} {time}", "%b %d %Y %H:%M:%S")
    return int(local.replace(tzinfo=ZoneInfo(icx_zone(name))).astimezone(timezone.utc).timestamp())


class FilterModule:
    def filters(self):
        return {
            "icx_config_blocks": icx_config_blocks,
            "icx_block": icx_block,
            "icx_ports": icx_ports,
            "icx_vlan_members": icx_vlan_members,
            "icx_zone": icx_zone,
            "icx_now": icx_now,
            "icx_clock_epoch": icx_clock_epoch,
        }
