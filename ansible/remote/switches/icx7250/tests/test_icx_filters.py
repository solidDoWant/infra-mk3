"""Tests for filter_plugins/icx.py.

    python3 -m unittest discover -s ansible/remote/switches/icx7250/tests
"""

import os
import sys
import time
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "filter_plugins"))

import icx  # noqa: E402

CONFIG = """Current configuration:
!
ver 08.0.95pT213
!
lag switch-01_QSFP_1/4 dynamic id 100
 lacp-timeout short
 lag-mac 2000.0000.0064
 ports ethe 1/2/1 to 1/2/4
 port-name "switch-01 QSFP 1/4/1" ethernet 1/2/1
!
vlan 100 name Management by port
 tagged lag 100
 untagged ethe 1/1/1 to 1/1/3 ethe 1/1/23
 spanning-tree 802-1w
!
vlan 510 by port
 pvlan type isolated
!
hostname switch-02
clock timezone us Central
!
interface ethernet 1/1/23
 port-name ap-01
!
end
"""


class Test(unittest.TestCase):
    def test_blocks(self):
        blocks = icx.icx_config_blocks(CONFIG)
        self.assertIn("hostname switch-02", blocks)
        self.assertEqual(icx.icx_block(blocks, r"vlan 510( |$)"), ["pvlan type isolated"])
        self.assertEqual(icx.icx_block(blocks, r"interface ethernet 1/1/23$"), ["port-name ap-01"])
        self.assertEqual(icx.icx_block(blocks, r"lag \S+ dynamic id 100$")[1], "lag-mac 2000.0000.0064")
        self.assertIsNone(icx.icx_block(blocks, r"vlan 999( |$)"))

    def test_ports(self):
        self.assertEqual(
            icx.icx_ports("ethe 1/1/1 to 1/1/3 ethe 1/1/23 lag 100"),
            ["ethernet 1/1/1", "ethernet 1/1/2", "ethernet 1/1/3", "ethernet 1/1/23", "lag 100"],
        )
        with self.assertRaises(ValueError):
            icx.icx_ports("ethe 1/1/1 to 1/2/3")

    def test_vlan_members(self):
        vlan = icx.icx_block(icx.icx_config_blocks(CONFIG), r"vlan 100( |$)")
        self.assertEqual(icx.icx_vlan_members(vlan, "tagged"), ["lag 100"])
        self.assertEqual(
            icx.icx_vlan_members(vlan, "untagged"),
            ["ethernet 1/1/1", "ethernet 1/1/2", "ethernet 1/1/23", "ethernet 1/1/3"],
        )

    def test_time(self):
        self.assertEqual(icx.icx_zone("us central"), "America/Chicago")
        self.assertEqual(icx.icx_zone("us Central"), "America/Chicago")
        with self.assertRaises(ValueError):
            icx.icx_zone("gmt GMT+00")
        now = icx.icx_now("us central")
        self.assertLess(abs(now["epoch"] - time.time()), 5)
        date = datetime.strptime(now["date"], "%m-%d-%Y").strftime("%b %d %Y")
        self.assertLessEqual(abs(icx.icx_clock_epoch([now["time"], date], "us central") - now["epoch"]), 1)
        self.assertIsNone(icx.icx_clock_epoch(["", ""], "us central"))


if __name__ == "__main__":
    unittest.main()
