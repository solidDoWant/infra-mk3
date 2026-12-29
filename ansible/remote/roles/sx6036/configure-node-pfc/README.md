# configure-node-pfc

Gives Ceph's priority (3) its own lossless traffic class on switch-01's Kubernetes node LAGs, with PFC, ETS and LLDP/DCBX (issue #924). When Ceph sends more data than a node port can take, the switch pauses Ceph's traffic on the senders instead of dropping packets from every flow. Everything else stays in the normal class.

Ceph's OSD pods are annotated `bandwidth.cilium.io/priority: "3"`, so Cilium sets the packet priority and the X710 NICs tag the frames PCP 3. The NICs learn the switch's classes over LLDP (DCBX).

## Running it

`setup.yaml` runs it as the last step of "Configure Kubernetes node ports". To run only this role, for example in a maintenance window:

```sh
# Dry run: read-only checks run, and configuration is printed instead of sent
ansible-playbook remote/switches/sx6036/pfc.yaml -e sx6036_print_only=true
# Apply
ansible-playbook remote/switches/sx6036/pfc.yaml
# Undo: back to the factory DCB/LLDP settings
ansible-playbook remote/switches/sx6036/pfc.yaml -e pfc_enabled=false
```

To keep it undone, set `pfc_enabled: false` in both `setup.yaml` and `pfc.yaml`, so later runs don't turn it back on.

## What it does

The role reads the switch's state and only sends what differs, so a rerun changes nothing. After applying, it reads the state again and fails if anything still differs.

Turning PFC on goes in this order:

1. Turn LLDP off on every port that shouldn't run it. Then turning LLDP on globally doesn't start DCBX on the Proxmox host (Eth1/2), switch-02 (Po100) or the user ports.
2. Map priority 3 to TC1 and the other priorities to TC0 on `Po1`–`Po4`.
3. Set the ETS shares (60/30/5/5), then turn PFC on globally and for priority 3.
4. Turn PFC mode on, one node LAG at a time.
5. Turn LLDP on globally, then on one node member port at a time. `Eth1/9/n` goes before `Eth1/10/n`, so each LAG keeps a member that hasn't changed yet.

Turning it off reverses the order, starting with LLDP on the node members.

After each step 4 or 5 change, the role waits and then checks the LAG. It stops if a LAG that was up at the start doesn't still have both members bundled.

Step 5 also checks the data path on each member. LACP can't catch a data blackhole: LACPDUs go out untagged at control priority, so the bond stays up even if the switch drops the priority-tagged (VID 0) data frames the X710 sends once DCB is on. So the role compares the port's Rx counters before and after the 45 s settle window, and stops if any of these hold:

- the port received fewer than `pfc_datapath_min_unicast` (1000) unicast frames;
- discards plus errors exceed `pfc_datapath_max_loss_ratio` (10%) of them. Normal bursts reach about 1% on these ports, while a switch rejecting the tagged frames would discard close to 100%;
- the X710 isn't an LLDP neighbour.

LAGs that were down at the start, such as on a bench switch or with an unplugged node, are changed without waiting or checking.

The parsing lives in `parse-*.yaml` task files that only read `pfc_out_*` variables, so the parsers can be tested against captured switch output.

Before changing anything, the role saves `show running-config` to `~/.cache/infra-mk3/switch-01/`. The file contains password hashes, so it stays out of the repo.

## MLNX-OS 3.6 notes

Checked against 3.6.8012 and the [3.6.4006 manual](https://delivery04.dhe.ibm.com/sar/CMA/XSA/079p9/0/MLNX-OS_ETH_v3_6_4006_UM.pdf):

- DCB settings for LAG members (PFC mode, priority map) go on the port-channel. The members reject them.
- LLDP is set per member Ethernet port. Per-port receive/transmit and all TLVs, including IEEE DCBX, are on by default. Only the global switch is off.
- `dcb priority-flow-control enable` asks for a typed "yes" unless `force` is given.
- Only TC1 and TC2 can be lossless.
- There is no PFC watchdog. Watch the priority 3 pause counters instead: `show interfaces ethernet <port> counters priority 3`.
- The manual documents `vlan map-priority` for Ethernet ports only. If the switch rejects it on a port-channel, the run stops before PFC is touched. Rerun with `-e pfc_priority_remap=false`. Priority 2, which Linux sets from some TOS values, then shares TC1 with Ceph without being paused.
