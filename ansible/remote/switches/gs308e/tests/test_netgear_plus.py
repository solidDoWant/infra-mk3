"""Tests for library/netgear_plus.py.

    python3 -m unittest discover -s ansible/remote/switches/gs308e/tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "library"))

import netgear_plus as ng  # noqa: E402

# Trimmed from a GS308E (firmware V1.00.08EN).
CF_PAGE = """<form method="post" action="8021qCf.cgi">
<input class="radioStyle" type='radio' value='Disable' name='status' disabled />
<input class="radioStyle" type='radio' value='Enable' name='status' disabled checked/>
<input type="hidden" name="hiddVlan" value="">
<tr class="vlanID" class="tableTr"><td class="def firstCol"><input type="checkbox" name="vlanck0" value="1" onclick="checkOnclick('vlanID')" /></td>
<tr class="vlanID" class="tableTr"><td class="def firstCol"><input type="checkbox" name="vlanck1" value="400" onclick="checkOnclick('vlanID')" /></td>
<input type="hidden" name='hash' id='hash' value='21728'>
<input type=hidden name='err_msg' id='err_msg' value='' disabled>
"""

CF_OFF_PAGE = """<input class="radioStyle" type='radio' value='Disable' name='status' disabled checked/>
<input class="radioStyle" type='radio' value='Enable' name='status' disabled />"""

MEMBER_PAGE = """<select name="VLAN_ID" id="vlanIdOption">
<option value="1">1</option>
<option value="400" selected>400</option>
</select>
<input name="hiddenMem" id="hiddenMem" value="11111112" type="hidden">"""

PVID_PAGE = """<tr class="portID"><td class="def firstCol def_center"><input type="checkbox" class='checkbox' name="port1" rownumber="" value="checked" onclick="checkBoxOnclick();"></td> <td class="def" sel="text">1<input type="hidden" value="1"></td> <td class="def" sel="input">400</td> </tr>
<tr class="portID"><td class="def firstCol def_center"><input type="checkbox" class='checkbox' name="port2" rownumber="" value="checked" onclick="checkBoxOnclick();"></td> <td class="def" sel="text">2<input type="hidden" value="2"></td> <td class="def" sel="input">1</td> </tr>"""

INFO_PAGE = """<input type='text' name='switch_name' id='switch_name' value='switch-05' size='15' maxlength='20'>
<select name='dhcpmode' id='dhcpmode'><option value='0'>Disable</option><option value='1'>Enable</option></select>
<input type='hidden' name='dhcp_mode' id='dhcp_mode' value='0'>
<input type='text' name='ip_address' value='10.1.0.132'>
<input type='text' name='subnet_mask' value='255.255.0.0'>
<input type='text' name='gateway_address' value='10.1.0.254'>
<input type="hidden" name='hash' id='hash' value='6969'>"""

# switch-05 in docs/network.yaml.
SWITCH_05 = [
    {"vid": 1, "untagged": [8]},
    {"vid": 400, "untagged": [1, 2, 3, 4, 5, 6, 7], "tagged": [8]},
]


class LoginTest(unittest.TestCase):
    def test_hash(self):
        # The page's merge(): characters alternate, the longer string's tail
        # is appended.
        self.assertEqual(
            ng.login_hash("abc", "12345"),
            ng.hashlib.md5(b"a1b2c345").hexdigest(),
        )
        self.assertEqual(
            ng.login_hash("abcdef", "12"),
            ng.hashlib.md5(b"a1b2cdef").hexdigest(),
        )


class ParseTest(unittest.TestCase):
    def test_cf(self):
        self.assertTrue(ng.parse_8021q_enabled(CF_PAGE))
        self.assertFalse(ng.parse_8021q_enabled(CF_OFF_PAGE))
        self.assertEqual(ng.parse_vlan_ids(CF_PAGE), [1, 400])
        self.assertEqual(ng.page_hash(CF_PAGE), "21728")

    def test_membership(self):
        vid, mem = ng.parse_membership(MEMBER_PAGE)
        self.assertEqual(vid, 400)
        self.assertEqual(
            ng.parse_membership_string(mem),
            {"untagged": [1, 2, 3, 4, 5, 6, 7], "tagged": [8]},
        )

    def test_pvids(self):
        self.assertEqual(ng.parse_pvids(PVID_PAGE), {1: 400, 2: 1})

    def test_info(self):
        info = ng.input_values(INFO_PAGE)
        self.assertEqual(info["switch_name"], "switch-05")
        iface = ng.ipaddress.ip_interface("10.1.0.132/16")
        self.assertTrue(ng.ip_matches(info, iface, "10.1.0.254"))
        self.assertFalse(ng.ip_matches(info, iface, "10.1.0.1"))
        self.assertFalse(ng.ip_matches(info, "dhcp", None))


class PlanTest(unittest.TestCase):
    def test_membership_string(self):
        vlans = ng.normalize_vlans(SWITCH_05)
        self.assertEqual(ng.membership_string(vlans[400]), "11111112")
        self.assertEqual(ng.membership_string(vlans[1]), "33333331")

    def test_pvids(self):
        vlans = ng.normalize_vlans(SWITCH_05)
        self.assertEqual(
            ng.derive_pvids(vlans),
            {1: 400, 2: 400, 3: 400, 4: 400, 5: 400, 6: 400, 7: 400, 8: 1},
        )

    def test_keep_pvid_ports(self):
        current = {1: {"untagged": list(range(1, 9)), "tagged": []}}
        wanted = ng.normalize_vlans(SWITCH_05)[1]
        step = ng.keep_pvid_ports(wanted, current, 1, {p: 1 for p in range(1, 9)})
        self.assertEqual(step["untagged"], list(range(1, 9)))
        step = ng.keep_pvid_ports(wanted, current, 1, {8: 1})
        self.assertEqual(step["untagged"], [8])

    def test_rejects(self):
        for bad in (
            [{"vid": 0, "untagged": [1]}],
            [{"vid": 10, "untagged": [1], "tagged": [1]}],
            [{"vid": 10, "untagged": [9]}],
        ):
            with self.assertRaises(ng.SwitchError, msg=bad):
                ng.normalize_vlans(bad)

    def test_password_rule(self):
        self.assertTrue(ng.PASSWORD_RE.match("Abcdef12"))
        self.assertFalse(ng.PASSWORD_RE.match("abcdef12"))
        self.assertFalse(ng.PASSWORD_RE.match("Abcdefgh"))
        self.assertFalse(ng.PASSWORD_RE.match("Ab1"))


if __name__ == "__main__":
    unittest.main()
