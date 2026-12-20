"""Tests for library/tplink_easy_smart.py.

    python3 -m unittest discover -s ansible/remote/switches/tl-sg108e/tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "library"))

import tplink_easy_smart as ts  # noqa: E402

# Trimmed from a TL-SG108PE 5.0 (firmware 1.0.1) with a leftover VLAN setup.
QVLAN_PAGE = """<!DOCTYPE html>
<script>
var qvlan_ds = {
state:1,
portNum:8,
vids:[
1,400,500,600
],
count:4,
maxVids:32,
names:[
'Default','Devices','Guests','IoT'
],
tagMbrs:[
0x0,0x1,0x80,0x81
],
untagMbrs:[
0xFF,0xFE,0x1,0x0
],
lagIds:[
0,0,0,0,0,0,0,0
],
lagMbrs:[
0,0x0,0x0
]
}
var tip = ""
</script>"""

IP_PAGE = """<script>
var ip_ds = {
state:1,
vlan:1,
maxVlan:4094,
ipStr:[
"10.4.1.144"
],
netmaskStr:[
"255.255.0.0"
],
gatewayStr:[
"10.4.0.254"
]
}
var tip = ""
</script>"""

DISABLED_PAGE = """<script>
var qvlan_ds = {
state:0,
portNum:8,
vids:[],
count:0,
maxVids:32,
names:[],
tagMbrs:[],
untagMbrs:[],
lagIds:[0,0,0,0,0,0,0,0],
lagMbrs:[0,0x0,0x0]
}
</script>"""

# switch-04 in docs/network.yaml.
SWITCH_04 = [
    {"vid": 1, "untagged": [8]},
    {"vid": 610, "name": "IoT", "untagged": [1, 2, 3, 4, 5, 6, 7], "tagged": [8]},
]


class ParseTest(unittest.TestCase):
    def test_login(self):
        ok = "<script>var logonInfo = new Array(\n0,\n0,0);\nvar g_Lan = 256;"
        wrong = "<script>var logonInfo = new Array(\n1,\n0,0);"
        self.assertTrue(ts.login_ok(ok))
        self.assertFalse(ts.login_ok(wrong))
        with self.assertRaises(ts.SwitchError):
            ts.login_ok("<html></html>")

    def test_qvlan(self):
        q = ts.parse_js_object(QVLAN_PAGE, "qvlan_ds")
        self.assertEqual(q["state"], 1)
        self.assertEqual(q["vids"], [1, 400, 500, 600])
        self.assertEqual(q["names"], ["Default", "Devices", "Guests", "IoT"])
        self.assertEqual(q["tagMbrs"], [0, 1, 0x80, 0x81])
        self.assertEqual(q["untagMbrs"], [0xFF, 0xFE, 1, 0])
        vlans = ts.current_vlans(q)
        self.assertEqual(ts.mask_to_ports(vlans[600]["tagged"]), [1, 8])

    def test_ip(self):
        ip = ts.parse_js_object(IP_PAGE, "ip_ds")
        self.assertEqual(ip["ipStr"], ["10.4.1.144"])
        self.assertTrue(ts.ip_matches(ip, "dhcp", None))
        self.assertFalse(
            ts.ip_matches(ip, ts.ipaddress.ip_interface("10.1.0.131/16"), "10.1.0.254")
        )
        static = dict(ip, state=0, ipStr=["10.1.0.131"], gatewayStr=["10.1.0.254"])
        self.assertTrue(
            ts.ip_matches(static, ts.ipaddress.ip_interface("10.1.0.131/16"), "10.1.0.254")
        )

    def test_disabled(self):
        q = ts.parse_js_object(DISABLED_PAGE, "qvlan_ds")
        self.assertEqual(q["vids"], [])
        self.assertEqual(ts.current_vlans(q), {})

    def test_missing(self):
        with self.assertRaises(ts.SwitchError):
            ts.parse_js_object(IP_PAGE, "qvlan_ds")


class PlanTest(unittest.TestCase):
    def test_masks(self):
        self.assertEqual(ts.ports_to_mask([1, 8]), 0x81)
        self.assertEqual(ts.mask_to_ports(0x81), [1, 8])

    def test_normalize(self):
        vlans = ts.normalize_vlans(SWITCH_04)
        self.assertEqual(vlans[1]["untagged"], 0x80)
        self.assertEqual(vlans[610]["tagged"], 0x80)
        self.assertEqual(vlans[610]["untagged"], 0x7F)
        # VLAN 1 is always there, empty when not asked for.
        self.assertEqual(ts.normalize_vlans([])[1]["untagged"], 0)

    def test_normalize_rejects(self):
        for bad in (
            [{"vid": 5000, "untagged": [1]}],
            [{"vid": 10, "name": "much-too-long", "untagged": [1]}],
            [{"vid": 10, "name": "a b", "untagged": [1]}],
            [{"vid": 10, "untagged": [1], "tagged": [1]}],
            [{"vid": 10, "untagged": [9]}],
            [{"vid": 10}],
        ):
            with self.assertRaises(ts.SwitchError, msg=bad):
                ts.normalize_vlans(bad)

    def test_pvids(self):
        vlans = ts.normalize_vlans(SWITCH_04)
        pvids = ts.derive_pvids(vlans)
        self.assertEqual(pvids, {1: 610, 2: 610, 3: 610, 4: 610, 5: 610, 6: 610, 7: 610, 8: 1})

    def test_pvids_ambiguous(self):
        vlans = ts.normalize_vlans(
            [{"vid": 1, "untagged": list(range(1, 9))}, {"vid": 20, "untagged": [1]}]
        )
        with self.assertRaises(ts.SwitchError):
            ts.derive_pvids(vlans)
        pvids = ts.derive_pvids(vlans, {"1": 20})
        self.assertEqual(pvids[1], 20)
        with self.assertRaises(ts.SwitchError):
            ts.derive_pvids(vlans, {2: 20})

    def test_keep_pvid_ports(self):
        """Shrinking VLAN 1 to port 8 keeps ports 1-7 while their PVID is 1."""
        current = ts.current_vlans(ts.parse_js_object(QVLAN_PAGE, "qvlan_ds"))
        wanted = ts.normalize_vlans(SWITCH_04)
        pvids = {p: 1 for p in range(1, 9)}
        step = ts.keep_pvid_ports(wanted[1], current, 1, pvids)
        self.assertEqual(step["untagged"], 0xFF)
        self.assertEqual(step["tagged"], 0)
        # Once the PVIDs moved, the asked-for membership goes through as is.
        pvids = ts.derive_pvids(wanted)
        step = ts.keep_pvid_ports(wanted[1], current, 1, pvids)
        self.assertEqual(step["untagged"], 0x80)

    def test_keep_pvid_ports_tagged(self):
        """A kept port stays tagged when it's tagged now."""
        current = {5: {"name": "", "tagged": 0x01, "untagged": 0}}
        wanted = {"name": "", "tagged": 0, "untagged": 0x02}
        step = ts.keep_pvid_ports(wanted, current, 5, {1: 5})
        self.assertEqual(step["tagged"], 0x01)
        self.assertEqual(step["untagged"], 0x02)

    def test_membership_types(self):
        vlan = ts.normalize_vlans(SWITCH_04)[610]
        types = ts.membership_types(vlan)
        self.assertEqual(types[1], ts.UNTAGGED)
        self.assertEqual(types[8], ts.TAGGED)
        types = ts.membership_types(ts.normalize_vlans(SWITCH_04)[1])
        self.assertEqual(types[1], ts.NOT_MEMBER)

    def test_same_vlan(self):
        a = {"name": "IoT", "tagged": 1, "untagged": 2}
        self.assertTrue(ts.same_vlan(a, dict(a, name="")))
        self.assertFalse(ts.same_vlan(a, dict(a, name="Other")))
        self.assertFalse(ts.same_vlan(a, dict(a, tagged=0)))


if __name__ == "__main__":
    unittest.main()
