# Netgear Plus switch (switch-05)

| Name      | Model  | Firmware   | Management IP | Uplink                    |
| --------- | ------ | ---------- | ------------- | ------------------------- |
| switch-05 | GS308E | V1.00.08EN | 10.1.0.132    | port 8 → switch-03 port 7 |

## Limitations

* **Web UI only, over plain HTTP.** There's no CLI, SSH, SNMP or HTTPS. The playbook drives the web UI instead (see [the module](../ansible/remote/switches/gs308e/library/netgear_plus.py)). The login sends md5(password interleaved with a random number), which is no real protection, and passwords on the change-password form travel as plain text.
* **The management interface is fixed to the switch's internal VLAN 1.** The UI has no management VLAN setting. So the management VLAN (100) is **untagged** on the uplink, and `local_vid: 1` in [network.yaml](network.yaml) records the mapping. Untagged traffic from switch-03 port 7 is VLAN 100.
* **Few sessions at once.** The playbook always logs out. Don't leave a browser logged in while it runs.
* **No PoE**, either as a power source or as a powered device. The PoE model is the GS308EP.
* **Passwords** are 6-20 characters with an upper case letter, a lower case letter and a digit; the only allowed symbols are `!@#$%^&*()`.

## Factory reset

Hold the **Reset** pinhole for about 7 seconds with the switch powered on. The factory password is `password`, the switch takes a DHCP address, and the switch asks for a new password at the first login.

## Production configuration

Update the following files with your own values:
* [Ansible values (credentials)](../ansible/remote/switches/gs308e/group_vars/gs308e.sops.yaml)

The playbook makes the following changes, in this order, sending only what differs from the switch's state:
* Turn on advanced 802.1Q VLAN mode
* Add VLANs, then set memberships and PVIDs from [network.yaml](network.yaml), and delete VLANs it doesn't list
* Set the password from the SOPS file
* Set the switch name and the static management IP address (one form, last, because the switch moves to the new address right away)

Once the switch has its management address:

```shell
task gs308e:full-configuration           # or append -- --check --diff for a dry run
```

The first run, while the switch still has a DHCP address and the factory or an old password:

```shell
cd ansible
ansible-playbook remote/switches/gs308e/setup.yaml \
  -e ansible_host=<current address> -e ansible_password=<current password>
```

## Port configuration and VLAN assignment reference

"Management" is VLAN 100 on the wire and VLAN 1 inside the switch.

| Port | Untagged VLAN | Tagged VLANs | PVID | Connected to     |
| ---- | ------------- | ------------ | ---- | ---------------- |
| 1-7  | User devices  |              | 400  | user devices     |
| 8    | Management    | User devices | 1    | switch-03 port 7 |

# Relevant links

* [GS308E support](https://www.netgear.com/support/product/gs308e/)
