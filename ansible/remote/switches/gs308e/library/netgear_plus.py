#!/usr/bin/python
"""Configure a Netgear Plus switch (GS308E) through its web UI, the only
management interface it has (no CLI, no SNMP).

The login posts md5(password interleaved with a random number from the login
page) and gets a session cookie. Every form is a POST that must carry the
session's `hash` token. The switch allows very few sessions at once, so this
module always logs out.

Like the TP-Link module, it reads each part of the state, only posts the forms
whose part differs, and reads the VLANs back afterwards. The order keeps every
port in its PVID VLAN until the PVIDs move, and sets the IP address last
because the switch moves to it right away.
"""

import hashlib
import html
import http.cookiejar
import ipaddress
import itertools
import re
import urllib.parse
import urllib.request

DOCUMENTATION = r"""
module: netgear_plus
short_description: Configure a Netgear Plus switch through its web UI
options:
  host:
    description: Address the switch answers on now.
    required: true
  password:
    description: The password the switch should end up with.
    required: true
  login_passwords:
    description: >-
      Passwords to try after I(password), such as the factory default. When
      one of these works, the password is changed to I(password).
    type: list
    default: []
  hostname:
    description: Switch name.
  ip_address:
    description: Static address in CIDR form, or "dhcp".
  gateway:
    description: Default gateway for a static address.
  vlans:
    description: >-
      Every advanced 802.1Q VLAN the switch should have: list of {vid,
      untagged, tagged}, ports numbered from 1. VLAN 1 can't be deleted; when
      it isn't listed it's left with no ports. Other VLANs not listed are
      deleted.
    type: list
  pvids:
    description: Port -> PVID. Defaults to the one VLAN each port is untagged in.
    type: dict
"""

PORT_COUNT = 8
# The per-port characters of the membership form's hiddenMem string.
UNTAGGED, TAGGED, NOT_MEMBER = "1", "2", "3"
PASSWORD_RE = re.compile(r"^(?=.*\d)(?=.*[a-z])(?=.*[A-Z])[0-9a-zA-Z!@#$%^&*()]{6,20}$")
SWITCH_NAME_RE = re.compile(r"^[\x20-\x7e]{0,20}$")


class SwitchError(Exception):
    pass


###############################################################################
# Pure helpers (unit tested in tests/).
###############################################################################
def login_hash(password, rand):
    """What the login page's JavaScript posts: md5 of the password and the
    random number interleaved character by character."""
    merged = "".join(a + b for a, b in itertools.zip_longest(password, rand, fillvalue=""))
    return hashlib.md5(merged.encode()).hexdigest()


def input_values(page):
    """name -> value of the page's <input> elements (the last one wins)."""
    values = {}
    for tag in re.findall(r"<input\b[^>]*>", page):
        name = re.search(r"""\bname\s*=\s*["']([^"']*)["']""", tag)
        value = re.search(r"""\bvalue\s*=\s*["']([^"']*)["']""", tag)
        if name:
            values[name.group(1)] = html.unescape(value.group(1)) if value else ""
    return values


def page_hash(page):
    m = re.search(r"""name=['"]hash['"][^>]*value=['"](\d+)['"]""", page)
    if not m:
        raise SwitchError("no hash token in page (not logged in?)")
    return m.group(1)


def parse_vlan_ids(page):
    """VLAN IDs from 8021qCf.htm, in the order the page lists them."""
    return [int(v) for v in re.findall(r'name="vlanck\d+" value="(\d+)"', page)]


def parse_8021q_enabled(page):
    m = re.search(r"value='(Enable|Disable)'\s+name='status'[^>]*checked", page)
    if not m:
        raise SwitchError("can't tell whether advanced 802.1Q is on")
    return m.group(1) == "Enable"


def parse_membership(page):
    """(vid, hiddenMem) shown on a 8021qMembe page."""
    vid = re.search(r'<option value="(\d+)" selected', page)
    mem = re.search(r'name="hiddenMem" id="hiddenMem" value="([123]+)"', page)
    if not vid or not mem:
        raise SwitchError("can't read VLAN membership page")
    return int(vid.group(1)), mem.group(1)


def parse_pvids(page):
    """Port -> PVID from portPVID.htm's table."""
    rows = re.findall(
        r'name="port(\d+)".*?sel="input">\s*(\d+)\s*<', page, re.S
    )
    if not rows:
        raise SwitchError("can't read the PVID table")
    return {int(port): int(pvid) for port, pvid in rows}


def membership_string(vlan, port_count=PORT_COUNT):
    chars = []
    for port in range(1, port_count + 1):
        if port in vlan["untagged"]:
            chars.append(UNTAGGED)
        elif port in vlan["tagged"]:
            chars.append(TAGGED)
        else:
            chars.append(NOT_MEMBER)
    return "".join(chars)


def parse_membership_string(mem):
    return {
        "untagged": [i for i, c in enumerate(mem, 1) if c == UNTAGGED],
        "tagged": [i for i, c in enumerate(mem, 1) if c == TAGGED],
    }


def normalize_vlans(vlans, port_count=PORT_COUNT):
    """Asked-for VLANs as {vid: {"untagged": [...], "tagged": [...]}}.
    VLAN 1 is always present: it can't be deleted, only emptied."""
    result = {}
    for vlan in vlans or []:
        vid = int(vlan["vid"])
        if not 1 <= vid <= 4094:
            raise SwitchError(f"VLAN {vid} out of range")
        untagged = sorted(int(p) for p in vlan.get("untagged") or [])
        tagged = sorted(int(p) for p in vlan.get("tagged") or [])
        if set(untagged) & set(tagged):
            raise SwitchError(f"VLAN {vid}: ports both tagged and untagged")
        if any(not 1 <= p <= port_count for p in untagged + tagged):
            raise SwitchError(f"VLAN {vid}: port number outside 1-{port_count}")
        result[vid] = {"untagged": untagged, "tagged": tagged}
    result.setdefault(1, {"untagged": [], "tagged": []})
    return result


def derive_pvids(vlans, pvids=None, port_count=PORT_COUNT):
    pvids = {int(k): int(v) for k, v in (pvids or {}).items()}
    for port in range(1, port_count + 1):
        if port in pvids:
            vid = pvids[port]
            if vid not in vlans or port not in vlans[vid]["untagged"] + vlans[vid]["tagged"]:
                raise SwitchError(f"port {port}: PVID {vid} doesn't contain it")
            continue
        untagged_in = [vid for vid, v in vlans.items() if port in v["untagged"]]
        if len(untagged_in) != 1:
            raise SwitchError(
                f"port {port} is untagged in {untagged_in or 'no VLAN'}; "
                "give its PVID in pvids"
            )
        pvids[port] = untagged_in[0]
    return pvids


def keep_pvid_ports(wanted, current, vid, current_pvids):
    """`wanted` for VLAN `vid`, plus the ports that still have `vid` as PVID,
    kept in their current mode."""
    cur = current.get(vid, {"untagged": [], "tagged": []})
    untagged, tagged = set(wanted["untagged"]), set(wanted["tagged"])
    for port, pvid in current_pvids.items():
        if pvid != vid or port in untagged | tagged:
            continue
        (tagged if port in cur["tagged"] else untagged).add(port)
    return {"untagged": sorted(untagged), "tagged": sorted(tagged)}


def same_vlan(a, b):
    return sorted(a["untagged"]) == sorted(b["untagged"]) and sorted(a["tagged"]) == sorted(
        b["tagged"]
    )


###############################################################################
# Talking to the switch.
###############################################################################
class PlusSwitch:
    def __init__(self, host, timeout=15):
        self.base = f"http://{host}/"
        self.timeout = timeout
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )
        self.hash = None

    def _open(self, path, data=None):
        body = None if data is None else urllib.parse.urlencode(data).encode()
        with self.opener.open(self.base + path, body, timeout=self.timeout) as response:
            return response.read().decode("latin1")

    def get(self, path):
        return self._open(path)

    def post(self, path, data, ok_messages=()):
        """Post a form with the session's hash token; fail on the switch's
        message, unless it's one of `ok_messages` (the switch also uses the
        err_msg field for success, e.g. "Password changed.")."""
        page = self._open(path, list(data) + [("hash", self.hash)])
        err = re.search(r"""id=['"]err_msg['"] value=['"]([^'"]+)['"]""", page)
        if err and err.group(1) not in ok_messages:
            raise SwitchError(f"{path}: {err.group(1)}")
        return page

    def login(self, password):
        self.cookies.clear()
        page = self.get("")
        rand = re.search(r"""id="rand"[^>]*value='(\d+)'""", page)
        if not rand:
            raise SwitchError("no login form (another session open?)")
        page = self._open("login.cgi", {"password": login_hash(password, rand.group(1))})
        if not any(c.name == "GS108SID" for c in self.cookies):
            return False
        self.hash = page_hash(self.get("switch_info.htm"))
        return True

    def logout(self):
        if any(c.name == "GS108SID" for c in self.cookies):
            try:
                self.get("logout.cgi")
            except OSError:
                pass

    def read_info(self):
        return input_values(self.get("switch_info.htm"))

    def read_vlans(self):
        """{vid: {"untagged", "tagged"}} and port -> PVID, or ({}, ...) when
        advanced 802.1Q is off."""
        cf = self.get("8021qCf.htm")
        pvids = parse_pvids(self.get("portPVID.htm"))
        if not parse_8021q_enabled(cf):
            return False, {}, pvids
        vids = parse_vlan_ids(cf)
        shown, mem = parse_membership(self.get("8021qMembe.htm"))
        vlans = {shown: parse_membership_string(mem)}
        for vid in vids:
            if vid in vlans:
                continue
            # Picking another VLAN in the page's selector posts the form with
            # VLAN_ID != VLAN_ID_HD, which only shows that VLAN. Without a
            # hiddenMem there's nothing the switch could apply.
            page = self.post("8021qMembe.cgi", [("VLAN_ID", vid), ("VLAN_ID_HD", shown)])
            got, mem = parse_membership(page)
            if got != vid:
                raise SwitchError(f"asked for VLAN {vid}'s members, got VLAN {got}'s")
            vlans[vid] = parse_membership_string(mem)
        return True, vlans, pvids

    def enable_8021q(self):
        self.post("8021qCf.cgi", [("status", "Enable"), ("ACTION", "")])

    def add_vlan(self, vid, count):
        self.post(
            "8021qCf.cgi",
            [
                ("status", "Enable"),
                ("hiddVlan", ""),
                ("ADD_VLANID", vid),
                ("vlanNum", count),
                ("ACTION", "Add"),
            ],
        )

    def delete_vlans(self, listed, vids):
        """`listed` is the page's VLAN order: the checkboxes are numbered by it."""
        data = [("status", "Enable"), ("hiddVlan", ""), ("ADD_VLANID", ""), ("vlanNum", len(listed))]
        data += [(f"vlanck{i}", vid) for i, vid in enumerate(listed) if vid in vids]
        data.append(("ACTION", "Delete"))
        self.post("8021qCf.cgi", data)

    def set_membership(self, vid, vlan):
        self.post(
            "8021qMembe.cgi",
            [("VLAN_ID", vid), ("VLAN_ID_HD", vid), ("hiddenMem", membership_string(vlan))],
        )

    def set_pvid(self, ports, vid):
        self.post("portPVID.cgi", [("pvid", vid)] + [(f"port{p}", "checked") for p in ports])

    def set_info(self, info, name, interface, gateway):
        """switch_info.cgi takes the name and the IP setup together."""
        data = [("switch_name", name)]
        if interface == "dhcp" or (interface is None and info.get("dhcp_mode") == "1"):
            data += [("dhcpmode", "1"), ("dhcp_mode", "1")]
        else:
            if interface is None:
                address, mask = info["ip_address"], info["subnet_mask"]
                gateway = info["gateway_address"]
            else:
                address, mask = str(interface.ip), str(interface.netmask)
            data += [
                ("dhcpmode", "0"),
                ("dhcp_mode", "0"),
                ("ip_address", address),
                ("subnet_mask", mask),
                ("gateway_address", gateway),
            ]
        self.post("switch_info.cgi", data)

    def set_password(self, old, new):
        self.post(
            "user.cgi",
            [("oldPassword", old), ("newPassword", new), ("reNewPassword", new)],
            ok_messages=("Password changed.",),
        )


def ip_matches(info, interface, gateway):
    if interface == "dhcp":
        return info.get("dhcp_mode") == "1"
    return (
        info.get("dhcp_mode") == "0"
        and info.get("ip_address") == str(interface.ip)
        and info.get("subnet_mask") == str(interface.netmask)
        and info.get("gateway_address") == gateway
    )


def run(params, check_mode):
    if not PASSWORD_RE.match(params["password"]):
        raise SwitchError(
            "password: 6-20 characters with an upper case letter, a lower case "
            "letter and a digit; symbols only from !@#$%^&*()"
        )
    switch = PlusSwitch(params["host"])
    try:
        return _run(switch, params, check_mode)
    finally:
        switch.logout()


def _run(switch, params, check_mode):
    changes = []
    logged_in_with = None
    for candidate in [params["password"]] + list(params["login_passwords"] or []):
        if switch.login(candidate):
            logged_in_with = candidate
            break
    if logged_in_with is None:
        raise SwitchError(f"none of the passwords log in to {params['host']}")

    info = switch.read_info()
    enabled, current, current_pvids = switch.read_vlans()
    before = {
        "hostname": info.get("switch_name"),
        "dhcp": info.get("dhcp_mode") == "1",
        "ip_address": info.get("ip_address"),
        "vlans": {str(k): v for k, v in sorted(current.items())},
        "pvids": current_pvids,
    }

    wanted = wanted_pvids = None
    if params.get("vlans") is not None:
        wanted = normalize_vlans(params["vlans"])
        wanted_pvids = derive_pvids(wanted, params.get("pvids"))

        # Advanced 802.1Q on. Turning it on resets to VLAN 1 everywhere.
        if not enabled:
            changes.append("advanced 802.1Q VLAN mode")
            if check_mode:
                current = {1: {"untagged": list(range(1, PORT_COUNT + 1)), "tagged": []}}
                current_pvids = {p: 1 for p in range(1, PORT_COUNT + 1)}
            else:
                switch.enable_8021q()
                _, current, current_pvids = switch.read_vlans()

        listed = sorted(current)
        for vid in sorted(wanted):
            if vid not in current:
                changes.append(f"add VLAN {vid}")
                if not check_mode:
                    switch.add_vlan(vid, len(listed))
                listed.append(vid)
                current[vid] = {"untagged": [], "tagged": []}

        # Memberships, keeping each port in its current PVID VLAN.
        for vid, vlan in sorted(wanted.items()):
            step = keep_pvid_ports(vlan, current, vid, current_pvids)
            if not same_vlan(current[vid], step):
                changes.append(f"VLAN {vid} members")
                if not check_mode:
                    switch.set_membership(vid, step)
                current[vid] = step

        # PVIDs, grouped by VLAN.
        by_vid = {}
        for port, vid in wanted_pvids.items():
            if current_pvids.get(port) != vid:
                by_vid.setdefault(vid, []).append(port)
        for vid, ports in sorted(by_vid.items()):
            changes.append(f"PVID {vid} on ports {ports}")
            if not check_mode:
                switch.set_pvid(ports, vid)

        # Memberships as asked, then drop the VLANs nobody asked for.
        for vid, vlan in sorted(wanted.items()):
            if not same_vlan(current[vid], vlan):
                if f"VLAN {vid} members" not in changes:
                    changes.append(f"VLAN {vid} members")
                if not check_mode:
                    switch.set_membership(vid, vlan)
        extra = sorted(vid for vid in current if vid not in wanted)
        if extra:
            changes.append(f"delete VLANs {extra}")
            if not check_mode:
                switch.delete_vlans(parse_vlan_ids(switch.get("8021qCf.htm")), extra)

        if not check_mode:
            _, got, got_pvids = switch.read_vlans()
            wrong = sorted(set(got) ^ set(wanted)) + [
                vid for vid in wanted if vid in got and not same_vlan(got[vid], wanted[vid])
            ]
            if wrong or got_pvids != wanted_pvids:
                raise SwitchError(
                    f"the switch didn't take the VLAN config: VLANs {got}, PVIDs {got_pvids}"
                )

    # Password.
    if logged_in_with != params["password"]:
        changes.append("credentials")
        if not check_mode:
            switch.set_password(logged_in_with, params["password"])
            switch.logout()
            if not switch.login(params["password"]):
                raise SwitchError("the new password doesn't log in")

    # Name and IP address, together (one form), last: the switch moves to the
    # new address right away.
    name = params.get("hostname")
    if name is not None and not SWITCH_NAME_RE.match(name):
        raise SwitchError(f"hostname {name!r}: up to 20 printable ASCII characters")
    ip = params.get("ip_address")
    interface = None
    if ip is not None:
        interface = "dhcp" if ip == "dhcp" else ipaddress.ip_interface(ip)
        if interface != "dhcp" and not params.get("gateway"):
            raise SwitchError("a static address needs a gateway")
    name_off = name is not None and info.get("switch_name") != name
    ip_off = interface is not None and not ip_matches(info, interface, params.get("gateway"))
    if name_off:
        changes.append("hostname")
    if ip_off:
        changes.append("IP address")
    if (name_off or ip_off) and not check_mode:
        try:
            switch.set_info(
                info,
                name if name is not None else info.get("switch_name", ""),
                interface if ip_off else None,
                params.get("gateway"),
            )
        except OSError:
            # A new address takes effect mid-request: the switch never
            # answers on the old one. Re-run against the new one to check.
            if not ip_off:
                raise
        if ip_off:
            switch.cookies.clear()  # nothing to log out of at the old address

    after = {
        "hostname": name if name is not None else before["hostname"],
        "dhcp": interface == "dhcp" if interface is not None else before["dhcp"],
        "ip_address": str(interface.ip) if interface not in (None, "dhcp") else before["ip_address"],
        "vlans": {str(k): v for k, v in sorted(wanted.items())} if wanted is not None else before["vlans"],
        "pvids": wanted_pvids if wanted is not None else before["pvids"],
    }
    return changes, before, after


def main():
    from ansible.module_utils.basic import AnsibleModule

    module = AnsibleModule(
        argument_spec={
            "host": {"type": "str", "required": True},
            "password": {"type": "str", "required": True, "no_log": True},
            "login_passwords": {"type": "list", "elements": "str", "default": [], "no_log": True},
            "hostname": {"type": "str"},
            "ip_address": {"type": "str"},
            "gateway": {"type": "str"},
            "vlans": {"type": "list", "elements": "dict"},
            "pvids": {"type": "dict"},
        },
        supports_check_mode=True,
    )
    try:
        changes, before, after = run(module.params, module.check_mode)
    except (SwitchError, OSError) as e:
        module.fail_json(msg=str(e))
    module.exit_json(
        changed=bool(changes),
        changes=changes,
        diff={"before": before, "after": after},
    )


if __name__ == "__main__":
    main()
