#!/usr/bin/python
"""Configure a TP-Link Easy Smart switch (TL-SG108E, TL-SG108PE) through its
web UI, the only management interface it has (no CLI, no SNMP).

The UI keeps its state in JavaScript objects (`var qvlan_ds = {...}`) inside
the *Rpm.htm pages, and every form is a plain GET to a .cgi endpoint. This
module reads those objects, compares them with what was asked for, and only
sends the forms whose part of the state differs. After the VLAN steps it reads
the state back and fails if the switch didn't take it.

Order matters, because the switch refuses some intermediate states (a port
must always be in at least one VLAN, and its PVID VLAN must contain it), and
because the new IP address ends the session:
  1. switch name
  2. 802.1Q mode on (this erases any port-based VLAN setup)
  3. VLAN memberships, keeping each port in its current PVID VLAN
  4. PVIDs
  5. VLAN memberships as asked, then delete VLANs that weren't asked for
  6. password
  7. IP address (last: the switch moves to it right away)
"""

import http.client
import http.cookiejar
import ipaddress
import re
import urllib.parse
import urllib.request

DOCUMENTATION = r"""
module: tplink_easy_smart
short_description: Configure a TP-Link Easy Smart switch through its web UI
options:
  host:
    description: Address the switch answers on now.
    required: true
  username:
    default: admin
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
    description: Device description (1-32 of A-Z, a-z, 0-9, _ and -).
  ip_address:
    description: Static address in CIDR form, or "dhcp".
  gateway:
    description: Default gateway for a static address.
  vlans:
    description: >-
      Every 802.1Q VLAN the switch should have: list of {vid, name, untagged,
      tagged}, ports numbered from 1. VLAN 1 can't be deleted; when it isn't
      listed it's left with no ports. Other VLANs not listed are deleted.
    type: list
  pvids:
    description: >-
      Port -> PVID. Defaults to the one VLAN each port is untagged in.
    type: dict
"""

PORT_COUNT = 8
# The per-port membership values the qvlanSet.cgi form uses.
UNTAGGED, TAGGED, NOT_MEMBER = 0, 1, 2
VLAN_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{0,10}$")
SWITCH_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
PASSWORD_RE = re.compile(r"^[A-Za-z0-9_]{6,16}$")


class SwitchError(Exception):
    pass


###############################################################################
# Pure helpers (unit tested in tests/).
###############################################################################
def _js_value(text):
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    try:
        return int(text, 0)
    except ValueError:
        return text


def parse_js_object(page, name):
    """Parse `var NAME = { key:value, key:[a,b], ... }` from a UI page.

    The objects are flat: values are scalars or arrays of scalars, and none of
    the strings the switch accepts can contain a comma or a bracket.
    """
    m = re.search(r"var\s+" + re.escape(name) + r"\s*=\s*\{", page)
    if not m:
        raise SwitchError(f"{name} not found in page")
    end = page.index("}", m.end())
    body = page[m.end():end]
    result = {}
    for key, value in re.findall(r"(\w+)\s*:\s*(\[[^\]]*\]|[^,\n]+)", body):
        if value.startswith("["):
            items = [i for i in value[1:-1].split(",") if i.strip()]
            result[key] = [_js_value(i) for i in items]
        else:
            result[key] = _js_value(value)
    return result


def login_ok(page):
    """Whether logon.cgi accepted the password: logonInfo[0] is 0 on success
    and 1 for a wrong password. Don't judge by whether pages load: a failed
    login still gets a cookie, and while an earlier session from the same
    address is open, that cookie reads every page."""
    m = re.search(r"logonInfo\s*=\s*new Array\(\s*(\d+)", page)
    if not m:
        raise SwitchError("no logonInfo in the login response")
    return m.group(1) == "0"


def ports_to_mask(ports):
    mask = 0
    for port in ports:
        mask |= 1 << (int(port) - 1)
    return mask


def mask_to_ports(mask, port_count=PORT_COUNT):
    return [p for p in range(1, port_count + 1) if mask & (1 << (p - 1))]


def normalize_vlans(vlans, port_count=PORT_COUNT):
    """Asked-for VLANs as {vid: {"name", "tagged", "untagged"}} with port masks.
    VLAN 1 is always present: it can't be deleted, only emptied."""
    result = {}
    for vlan in vlans or []:
        vid = int(vlan["vid"])
        if not 1 <= vid <= 4094:
            raise SwitchError(f"VLAN {vid} out of range")
        name = vlan.get("name") or ""
        if not VLAN_NAME_RE.match(name):
            raise SwitchError(
                f"VLAN {vid} name {name!r}: at most 10 of A-Z, a-z, 0-9, _ and -"
            )
        tagged = ports_to_mask(vlan.get("tagged") or [])
        untagged = ports_to_mask(vlan.get("untagged") or [])
        if tagged & untagged:
            raise SwitchError(f"VLAN {vid}: ports both tagged and untagged")
        if (tagged | untagged) >> port_count:
            raise SwitchError(f"VLAN {vid}: port number above {port_count}")
        if vid != 1 and not tagged | untagged:
            raise SwitchError(f"VLAN {vid} has no ports (the switch needs one)")
        result[vid] = {"name": name, "tagged": tagged, "untagged": untagged}
    result.setdefault(1, {"name": "", "tagged": 0, "untagged": 0})
    return result


def derive_pvids(vlans, pvids=None, port_count=PORT_COUNT):
    """Port -> PVID: the explicit ones, else the one VLAN the port is untagged
    in. Every port must end up with a PVID VLAN that contains it."""
    pvids = {int(k): int(v) for k, v in (pvids or {}).items()}
    for port in range(1, port_count + 1):
        bit = 1 << (port - 1)
        if port in pvids:
            vid = pvids[port]
            if vid not in vlans or not (vlans[vid]["tagged"] | vlans[vid]["untagged"]) & bit:
                raise SwitchError(f"port {port}: PVID {vid} doesn't contain it")
            continue
        untagged_in = [vid for vid, v in vlans.items() if v["untagged"] & bit]
        if len(untagged_in) != 1:
            raise SwitchError(
                f"port {port} is untagged in {untagged_in or 'no VLAN'}; "
                "give its PVID in pvids"
            )
        pvids[port] = untagged_in[0]
    return pvids


def current_vlans(qvlan_ds):
    """{vid: {"name", "tagged", "untagged"}} from the switch's qvlan_ds."""
    if not qvlan_ds.get("state"):
        return {}
    return {
        vid: {"name": name, "tagged": tag, "untagged": untag}
        for vid, name, tag, untag in zip(
            qvlan_ds["vids"], qvlan_ds["names"], qvlan_ds["tagMbrs"], qvlan_ds["untagMbrs"]
        )
    }


def membership_types(vlan, port_count=PORT_COUNT):
    """The selType_N values qvlanSet.cgi wants for one VLAN."""
    types = {}
    for port in range(1, port_count + 1):
        bit = 1 << (port - 1)
        if vlan["untagged"] & bit:
            types[port] = UNTAGGED
        elif vlan["tagged"] & bit:
            types[port] = TAGGED
        else:
            types[port] = NOT_MEMBER
    return types


def keep_pvid_ports(wanted, current, vid, current_pvids):
    """`wanted` for VLAN `vid`, plus the ports that still have `vid` as PVID,
    kept in their current mode, so the switch accepts the change before the
    PVIDs move."""
    keep = ports_to_mask(p for p, v in current_pvids.items() if v == vid)
    cur = current.get(vid, {"tagged": 0, "untagged": 0})
    extra = keep & ~(wanted["tagged"] | wanted["untagged"])
    return {
        "name": wanted["name"],
        "tagged": wanted["tagged"] | (extra & cur["tagged"]),
        "untagged": wanted["untagged"] | (extra & ~cur["tagged"]),
    }


def same_vlan(a, b):
    """Membership equality; names only count when one was asked for."""
    return (
        a["tagged"] == b["tagged"]
        and a["untagged"] == b["untagged"]
        and (not b["name"] or a["name"] == b["name"])
    )


def describe_vlans(vlans):
    return {
        str(vid): {
            "name": v["name"],
            "untagged": mask_to_ports(v["untagged"]),
            "tagged": mask_to_ports(v["tagged"]),
        }
        for vid, v in sorted(vlans.items())
    }


###############################################################################
# Talking to the switch.
###############################################################################
class EasySmartSwitch:
    def __init__(self, host, username, timeout=15):
        self.base = f"http://{host}/"
        self.username = username
        self.timeout = timeout
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )

    def get(self, path, params=None):
        url = self.base + path
        if params is not None:
            url += "?" + urllib.parse.urlencode(params)
        with self.opener.open(url, timeout=self.timeout) as response:
            return response.read().decode("latin1")

    def post(self, path, params):
        data = urllib.parse.urlencode(params).encode()
        with self.opener.open(self.base + path, data, timeout=self.timeout) as response:
            return response.read().decode("latin1")

    def login(self, password):
        self.cookies.clear()
        data = urllib.parse.urlencode(
            {"username": self.username, "password": password, "cpassword": "", "logon": "Login"}
        ).encode()
        with self.opener.open(self.base + "logon.cgi", data, timeout=self.timeout) as response:
            page = response.read().decode("latin1")
        return login_ok(page) and "info_ds" in self.get("SystemInfoRpm.htm")

    def read(self):
        return {
            "info": parse_js_object(self.get("SystemInfoRpm.htm"), "info_ds"),
            "ip": parse_js_object(self.get("IpSettingRpm.htm"), "ip_ds"),
            "qvlan": parse_js_object(self.get("Vlan8021QRpm.htm"), "qvlan_ds"),
            "pvid": parse_js_object(self.get("Vlan8021QPvidRpm.htm"), "pvid_ds"),
        }

    def set_name(self, name):
        self.get("system_name_set.cgi", {"sysName": name})

    def enable_8021q(self):
        self.get("qvlanSet.cgi", {"qvlan_en": 1, "qvlan_mode": "Apply"})

    def set_vlan(self, vid, vlan):
        params = {"vid": vid, "vname": vlan["name"]}
        for port, kind in membership_types(vlan).items():
            params[f"selType_{port}"] = kind
        params["qvlan_add"] = "Add/Modify"
        self.get("qvlanSet.cgi", params)

    def delete_vlans(self, vids):
        params = [("selVlans", vid) for vid in vids] + [("qvlan_del", "Delete")]
        self.get("qvlanSet.cgi?" + urllib.parse.urlencode(params))

    def set_pvid(self, ports, vid):
        self.get("vlanPvidSet.cgi", {"pbm": ports_to_mask(ports), "pvid": vid})

    def set_password(self, old, new):
        """The account form is the only one the UI posts (method=post); the
        switch drops a GET to it. It may also drop the connection once the
        password changed, so the caller checks by logging in again."""
        try:
            self.post(
                "usr_account_set.cgi",
                {
                    "txt_username": self.username,
                    "txt_oldpwd": old,
                    "txt_userpwd": new,
                    "txt_confirmpwd": new,
                },
            )
        except (http.client.HTTPException, ConnectionError):
            pass

    def set_ip(self, interface, gateway):
        if interface == "dhcp":
            self.get("ip_setting.cgi", {"dhcpSetting": "enable"})
            return
        self.get(
            "ip_setting.cgi",
            {
                "dhcpSetting": "disable",
                "ip_address": str(interface.ip),
                "ip_netmask": str(interface.netmask),
                "ip_gateway": gateway,
            },
        )


def ip_matches(ip_ds, interface, gateway):
    if interface == "dhcp":
        return ip_ds["state"] == 1
    return (
        ip_ds["state"] == 0
        and ip_ds["ipStr"] == [str(interface.ip)]
        and ip_ds["netmaskStr"] == [str(interface.netmask)]
        and ip_ds["gatewayStr"] == [gateway]
    )


def run(params, check_mode):
    if not PASSWORD_RE.match(params["password"]):
        raise SwitchError("password: 6-16 of A-Z, a-z, 0-9 and _")
    switch = EasySmartSwitch(params["host"], params["username"])
    changes = []

    logged_in_with = None
    for candidate in [params["password"]] + list(params["login_passwords"] or []):
        if switch.login(candidate):
            logged_in_with = candidate
            break
    if logged_in_with is None:
        raise SwitchError(f"none of the passwords log in to {params['host']}")

    state = switch.read()
    before = {
        "hostname": state["info"]["descriStr"][0],
        "ip": state["ip"],
        "vlans": describe_vlans(current_vlans(state["qvlan"])),
        "pvids": dict(enumerate(state["pvid"]["pvids"], 1)),
    }

    # 1. Name.
    name = params.get("hostname")
    if name is not None:
        if not SWITCH_NAME_RE.match(name):
            raise SwitchError(f"hostname {name!r}: 1-32 of A-Z, a-z, 0-9, _ and -")
        if state["info"]["descriStr"] != [name]:
            changes.append("hostname")
            if not check_mode:
                switch.set_name(name)

    wanted = None
    if params.get("vlans") is not None:
        wanted = normalize_vlans(params["vlans"])
        wanted_pvids = derive_pvids(wanted, params.get("pvids"))

        # 2. 802.1Q on. Turning it on resets the VLANs to VLAN 1 everywhere.
        if not state["qvlan"]["state"]:
            changes.append("802.1Q VLAN mode")
            if check_mode:
                state["qvlan"] = {
                    "state": 1,
                    "vids": [1],
                    "names": ["Default"],
                    "tagMbrs": [0],
                    "untagMbrs": [ports_to_mask(range(1, PORT_COUNT + 1))],
                }
                state["pvid"]["pvids"] = [1] * PORT_COUNT
            else:
                switch.enable_8021q()
                state = switch.read()

        current = current_vlans(state["qvlan"])
        current_pvids = dict(enumerate(state["pvid"]["pvids"], 1))

        # 3. Memberships, keeping each port in its current PVID VLAN.
        for vid, vlan in sorted(wanted.items()):
            step = keep_pvid_ports(vlan, current, vid, current_pvids)
            if vid == 1 and not step["name"]:
                step["name"] = current.get(1, {}).get("name", "")
            if vid not in current or not same_vlan(current[vid], step):
                changes.append(f"VLAN {vid}")
                if not check_mode:
                    switch.set_vlan(vid, step)
                current[vid] = step

        # 4. PVIDs, grouped by VLAN.
        by_vid = {}
        for port, vid in wanted_pvids.items():
            if current_pvids.get(port) != vid:
                by_vid.setdefault(vid, []).append(port)
        for vid, ports in sorted(by_vid.items()):
            changes.append(f"PVID {vid} on ports {ports}")
            if not check_mode:
                switch.set_pvid(ports, vid)

        # 5. Memberships as asked, then drop the VLANs nobody asked for.
        for vid, vlan in sorted(wanted.items()):
            final = dict(vlan)
            if vid == 1 and not final["name"]:
                final["name"] = current.get(1, {}).get("name", "")
            if not same_vlan(current[vid], final):
                if f"VLAN {vid}" not in changes:
                    changes.append(f"VLAN {vid}")
                if not check_mode:
                    switch.set_vlan(vid, final)
        extra = sorted(vid for vid in current if vid not in wanted)
        if extra:
            changes.append(f"delete VLANs {extra}")
            if not check_mode:
                switch.delete_vlans(extra)

        if not check_mode:
            state = switch.read()
            got = current_vlans(state["qvlan"])
            got_pvids = dict(enumerate(state["pvid"]["pvids"], 1))
            wrong = [
                vid for vid, vlan in wanted.items() if vid not in got or not same_vlan(got[vid], vlan)
            ] + [vid for vid in got if vid not in wanted]
            if wrong or got_pvids != wanted_pvids:
                raise SwitchError(
                    "the switch didn't take the VLAN config: "
                    f"VLANs {describe_vlans(got)}, PVIDs {got_pvids}"
                )

    # 6. Password.
    if logged_in_with != params["password"]:
        changes.append("credentials")
        if not check_mode:
            switch.set_password(logged_in_with, params["password"])
            if not switch.login(params["password"]):
                raise SwitchError("the new password doesn't log in")

    # 7. IP address, last: the switch moves to it right away.
    ip = params.get("ip_address")
    if ip is not None:
        interface = "dhcp" if ip == "dhcp" else ipaddress.ip_interface(ip)
        if interface != "dhcp" and not params.get("gateway"):
            raise SwitchError("a static address needs a gateway")
        if not ip_matches(state["ip"], interface, params.get("gateway")):
            changes.append("IP address")
            if not check_mode:
                switch.set_ip(interface, params.get("gateway"))

    after = {
        "hostname": name if name is not None else before["hostname"],
        "ip": ip if ip is not None else before["ip"],
        "vlans": describe_vlans(wanted) if wanted is not None else before["vlans"],
        "pvids": wanted_pvids if wanted is not None else before["pvids"],
    }
    return changes, before, after


def main():
    from ansible.module_utils.basic import AnsibleModule

    module = AnsibleModule(
        argument_spec={
            "host": {"type": "str", "required": True},
            "username": {"type": "str", "default": "admin"},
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
