# TP-Link Easy Smart switches (switch-03, switch-04)

| Name      | Model                    | Firmware                       | Management IP | Uplink               |
| --------- | ------------------------ | ------------------------------ | ------------- | -------------------- |
| switch-03 | TL-SG108E v6.0           | 1.0.0 Build 20250710           | 10.1.0.130    | port 8 → switch-02 1/1/21 |
| switch-04 | TL-SG108PE v5.0 (PoE+)   | 1.0.1 Build 20260929           | 10.1.0.131    | port 8 → switch-02 1/1/22 |

Both run the same "Easy Smart" firmware family, so one playbook covers both.

## Limitations

These limits shaped the port layout below:

* **Web UI only, over plain HTTP.** There's no CLI, SSH, SNMP or HTTPS. The playbook drives the web UI instead (see [the module](../ansible/remote/switches/tl-sg108e/library/tplink_easy_smart.py)). Passwords and session cookies cross the management VLAN unencrypted.
* **The management interface is fixed to the switch's internal VLAN 1.** The IP settings page shows `vlan: 1`, but there's no field to change it. Untagged traffic on the management VLAN gets into internal VLAN 1 through the uplink, so the management VLAN (100) is **untagged** on the uplink, and `local_vid: 1` in [network.yaml](network.yaml) records the mapping. TP-Link community reports say the management interface may answer on any VLAN. That's unverified, so treat it as reachable from every port.
* **No PVLAN or port isolation, so switch-04's IoT devices aren't isolated.** They're in the plain IoT VLAN (600) and can reach each other and the rest of that VLAN. Isolating them upstream doesn't work: switch-04 needs management untagged on its single uplink, and switch-02 refuses to put an isolated PVLAN port (610) in a normal VLAN untagged (`Error: Port 1/1/22 PVLAN type mismatch`). The switch's own "MTU VLAN" mode isolates ports, but it can't run alongside 802.1Q. Asymmetric VLANs need the IoT VLAN untagged on the uplink, where management already is. A second uplink for management would make both possible; it was decided against.
* **VLAN names** are at most 10 characters of `A-Za-z0-9_-`. The playbook uses the first word of the network.yaml name ("User devices" → "User").
* **Passwords** are 6-16 characters of `A-Za-z0-9_`.
* **Login check:** a wrong password still gets a session cookie, and while an earlier session from the same address is open, that cookie can read every page. Only the `logonInfo` value in the login response (0 = success, 1 = wrong password) is reliable.

## Factory reset and firmware

1. Hold the **Reset** pinhole for about 6 seconds with the switch powered on, until the LEDs flash. The factory login is `admin` / `admin` at <http://192.168.0.1> (static) or a DHCP address.
2. Update the firmware from TP-Link's download page for the exact hardware version (System Tools → Firmware Upgrade). The configuration survives the upgrade.

## Production configuration

Update the following files with your own values:
* [Ansible values (credentials)](../ansible/remote/switches/tl-sg108e/group_vars/tl_sg108e.sops.yaml)

The playbook makes the following changes, in this order, sending only what differs from the switch's state:
* Set the device description to the hostname
* Turn on 802.1Q VLAN mode
* Set VLAN memberships and PVIDs from [network.yaml](network.yaml), and delete VLANs it doesn't list
* Set the password from the SOPS file
* Set the static management IP address (last, because the switch moves to it right away)

Once a switch has its management address:

```shell
task tl-sg108e:full-configuration           # or append -- --check --diff for a dry run
```

The first run, while the switch still has a DHCP address and the factory or an old password:

```shell
cd ansible
ansible-playbook remote/switches/tl-sg108e/setup.yaml --limit 10.1.0.130 \
  -e ansible_host=<current address> -e ansible_password=<current password>
```

## Port configuration and VLAN assignment reference

`U` = untagged, `T` = tagged. "Management" is VLAN 100 on the wire and VLAN 1 inside the switch.

### switch-03

| Port | Untagged VLAN | Tagged VLANs | PVID | Connected to         |
| ---- | ------------- | ------------ | ---- | -------------------- |
| 1    | Management    | User devices | 1    | switch-05 port 8     |
| 2-6  | User devices  |              | 400  | user devices         |
| 7    | User devices  |              | 400  | **faulty, don't use** |
| 8    | Management    | User devices | 1    | switch-02 1/1/21     |

switch-03's management interface is reachable through ports 1 and 8. switch-05 manages through port 1.

Port 7 is faulty: its link comes up at 1 Gbps and the cable test passes, but it receives almost nothing (about 90 frames, ~10% of them errors, over hours with a switch and two PCs behind it). The same cable and Netgear worked right away on ports 1 and 2.

### switch-04

| Port | Untagged VLAN        | Tagged VLANs         | PVID | Connected to       |
| ---- | -------------------- | -------------------- | ---- | ------------------ |
| 1-7  | IoT devices          |                      | 600  | IoT devices (PoE)  |
| 8    | Management           | IoT devices          | 1    | switch-02 1/1/22   |

# Relevant links

* [TL-SG108E downloads](https://www.tp-link.com/us/support/download/tl-sg108e/)
* [TL-SG108PE downloads](https://www.tp-link.com/us/support/download/tl-sg108pe/)
* [Community thread: Easy Smart management VLAN](https://community.tp-link.com/en/business/forum/topic/642958)
