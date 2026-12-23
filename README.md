# omini-plugin-proxmox

[Omini](https://github.com/riccardoalv/omini) plugin for **Proxmox VE**, through its official REST API with an API token. It reads a single host or a whole cluster, and reports every VM and container as its own device, **placed under the node that runs it**; one that is shut down stays there, offline.

It reads with `GET` requests only, and never starts, stops or refreshes anything (not even the package list). The only changes it makes, when asked from Omini, are to a VM's or container's network device: its VLANs, or switching its link on or off (below), with a token that has the role for it.

> **Experimental.** This plugin was built from the official API documentation and tested against recorded answers shaped like the documented ones, not on a real Proxmox VE host yet. Reports from real hosts are welcome.

## What it reads

| Data | Used for |
|---|---|
| Nodes of the cluster (or the single host) and their addresses | One device per node |
| Per node: CPU (% and number of CPUs), memory (% and used of installed), swap, load, uptime, Proxmox VE version, CPU model | Node health |
| Per node: network interfaces — NICs, bridges, bonds, VLANs, with status, members, IPs (IPv4 and IPv6), comments, default gateways (IPv4 and IPv6) | Ports of the node (bonds as LAGs, their ports as members) |
| Per node: storage usage (root filesystem + each active storage; a shared one, such as NFS or Ceph, only on the first node by name that has it active, so it is not counted once per node) | Node health (disks) |
| Per node: pending updates — only if the token may read them (see below) | Node health |
| Running VMs (QEMU) and containers (LXC): name, CPU (% and vCPUs), memory (assigned; % and used for containers only — a VM's memory as the host sees it includes the guest's caches, so it is not reported as use), uptime, OS type, root disk (containers) | One device per guest, with its own health in the device panel |
| Each guest's network devices (`net0`…`netN`): MAC, bridge, whether it is switched on (`link_down`, a setting: the link state itself is not known) | Guest MACs, and which node it hangs under |
| Guest IPs, IPv4 and IPv6 (global and ULA; link-local `fe80::` left out): QEMU guest agent (VMs), container interfaces (LXC), static IPs in the config (`ip`, `ip6`) | Guest addresses |
| Byte counters of each guest NIC (the host's `tap`/`veth` devices) | Guest traffic |

**Stopped guests** are reported too, marked `stopped`, from their configuration alone: name, model, OS type, vCPUs and memory assigned, network devices (MACs, bridge, VLANs, static IPs in the config). Nothing live (CPU %, memory used, uptime, disk use, traffic, the guest agent's or the container's addresses: the guest agent and the container's interfaces are not asked, they answer only while it runs). Omini draws them offline under their node, whatever a router still remembers of them (an ARP entry, a DHCP lease), and raises no "device offline" alert for them: they were shut down on purpose. This needs an Omini that knows stopped devices (1.15 or later); an older one gets running guests only, as before. Templates are never reported. Works with Proxmox VE 7 and later (8.x and 9.x documented), and needs Omini 1.7 or later (the SDK with the plugin toolkit).

### How guests are placed

Each guest is reported as a device (role `server`, key = the MAC of its first NIC) with a neighbor of protocol `other`:

```json
{"local_port": "net0", "protocol": "other", "remote_name": "pve1", "remote_port": "vmbr0",
 "remote_mac": "<the node's MAC, when known>", "remote_ip": "192.168.1.10", "remote_platform": "Proxmox VE"}
```

so Omini draws it under the node that runs it, on the bridge it is attached to, even with several Proxmox hosts on the network.

## Install

**Integrations → Add → Proxmox VE** (when it is in Omini's plugin catalog), or install it from its address, `https://github.com/riccardoalv/omini-plugin-proxmox`.

## Create the API token

Use a dedicated user and an API token with the built-in **PVEAuditor** role (read-only) on `/`, with **privilege separation** on — the token then has only the permissions given to it, never more than its user. See [User Management → API tokens](https://pve.proxmox.com/pve-docs/chapter-pveum.html#pveum_tokens) in the Proxmox VE docs.

From the shell of any node:

```bash
pveum user add omini@pve --comment "Omini (read-only)"
pveum acl modify / --users omini@pve --roles PVEAuditor
pveum user token add omini@pve omini --privsep 1
pveum acl modify / --tokens 'omini@pve!omini' --roles PVEAuditor
```

The third command prints the token **secret** once: copy it.

Or in the web interface:

1. **Datacenter → Permissions → Users → Add**: user `omini`, realm *Proxmox VE authentication server* (`pve`). No password is needed.
2. **Datacenter → Permissions → Add → User Permission**: path `/`, user `omini@pve`, role **PVEAuditor**, *Propagate* on.
3. **Datacenter → Permissions → API Tokens → Add**: user `omini@pve`, token ID `omini`, **Privilege Separation** checked. Copy the secret shown.
4. **Datacenter → Permissions → Add → API Token Permission**: path `/`, token `omini@pve!omini`, role **PVEAuditor**, *Propagate* on. (With privilege separation, a token without its own permission sees nothing.)

PVEAuditor on `/` gives what the plugin needs: `Sys.Audit` (node status, network, cluster), `VM.Audit` (guests and their configuration), `Datastore.Audit` (storage). **Test connection** in Omini lists any missing privilege.

### Optional extras

- **Guest IPs of VMs** come from the QEMU guest agent (installed and enabled in the VM). The API asks for `VM.GuestAgent.Audit` (Proxmox VE 9; check that your PVEAuditor role has it, else add a role with it on `/vms`). Without it — or without the agent — VMs are still placed under their node, only without IPs; Omini's network scan usually finds them by MAC.
- **Pending updates**: the update list (`GET /nodes/{node}/apt/update`, only read, never refreshed) requires `Sys.Modify`, which also allows changing a node's network and services. It is **not** recommended for Omini, and PVEAuditor does not have it: the node then shows its version only.

### LAGs

A Linux bond (`type: bond` in the node's network, its ports in `slaves`) is reported as a port of type `lag`, and each of its ports names it (`lag: bond0`), so Omini draws the cables of a bond as one link. Open vSwitch bonds (`OVSBond`) are reported as LAGs too. **Spanning tree** is not reported: the API only says whether a bridge has STP on (`bridge_stp`, off by default on Proxmox VE), never a port's state or role.

### Configuration backups

Omini keeps a history of each device's configuration (once a day and after each change it makes). The plugin gives, as sorted JSON:

- **each node**: its network configuration (`GET /nodes/{node}/network`, sorted by interface), without live state (`active`, `exists`, `priority`);
- **each VM and container** that Omini shows (stopped ones too, where Omini shows them): its configuration (`GET /nodes/{node}/{qemu|lxc}/{vmid}/config`) and its type and ID, without `digest` (a checksum), `lock` (a running task) and the secrets `cipassword` (cloud-init password, even hashed) and `sshkeys`.

Only configuration goes in, so two backups differ only when the configuration changed. Omini never restores them. They need no extra privilege: PVEAuditor's `Sys.Audit` and `VM.Audit` already read both.

### To put VMs in VLANs (optional)

From a VM's or container's panel in Omini (**Network → Move to another VLAN**, or the VLANs tab's ports) the plugin changes the **tag** and **trunks** of its network device (`port.vlans`): `PUT /nodes/{node}/{qemu|lxc}/{vmid}/config` with `netN`. Nothing else of the guest changes. A running guest takes it at once (network hotplug); one with hotplug off gets it at its next restart, and Omini says so. The config is read again (every 2 seconds, up to 30) until it shows the change; one it does not show by then is put back as it was, and the error ends "(undone)" (or "(could not be undone: check it in Proxmox VE)"). A change Proxmox VE refuses is not undone: nothing was changed.

- The bridge must be **VLAN aware** (the node → System → Network → `vmbr1` → *VLAN aware*), or an Open vSwitch bridge (which always tags); the plugin never changes the host's network, and asks for it when it is off.
- The token needs, besides PVEAuditor, a role with **VM.Config.Network** on `/vms` and **SDN.Use** on the bridge (Proxmox VE 8+):

```sh
pveum role add OminiNetwork --privs "VM.Config.Network SDN.Use"
pveum acl modify /vms --tokens 'omini@pve!omini' --roles OminiNetwork
pveum acl modify /sdn/zones/localnetwork --tokens 'omini@pve!omini' --roles OminiNetwork
```

(Grant the same to the user `omini@pve`: with privilege separation, a token never has more than its user.) Without them the plugin keeps reading, and a VLAN change says which role it needs.

### To switch a guest's network device on or off (optional)

From a port of a VM or container in Omini (**Disable** / **Enable**) the plugin sets or clears `link_down=1` on that network device (`port.enabled`), with the same `PUT /nodes/{node}/{qemu|lxc}/{vmid}/config` and `netN`, and the same role (**VM.Config.Network**, above). The rest of the device (bridge, tag, trunks, firewall) is kept. Like the cable being pulled: the guest keeps its configuration and sees no link. The config is read again to check it, and put back as it was when it does not show the change (as above); a guest with network hotplug off gets it at its next restart, and Omini says so.

## Form fields

| Field | Example | Notes |
|---|---|---|
| Address | `https://192.168.1.10:8006` | Any node of a cluster: the others are read through it. Port 8006 is used when none is given (write `:443` explicitly behind a reverse proxy). |
| API token ID | `omini@pve!omini` | `user@realm!token` |
| API token secret | `6f6a4f3c-…` | Stored encrypted by Omini, never logged |
| Verify the TLS certificate (Advanced) | off | Proxmox VE uses a self-signed certificate by default |
| Timeout, seconds (Advanced) | `30` | How long to wait for each answer of the API (5 to 120); raise it if Proxmox VE does not answer in time |

## How it works

Every request is a `GET` to `https://<host>:8006/api2/json/…` with the header `Authorization: PVEAPIToken=<user>@<realm>!<tokenid>=<secret>` ([Proxmox VE API](https://pve.proxmox.com/wiki/Proxmox_VE_API), [API viewer](https://pve.proxmox.com/pve-docs/api-viewer/)). Guests are read a few at a time; each request waits up to 30 s by default (the *Timeout* field); a refused connection or a busy node (429, 503) is asked again twice (after 1 and 2 s), a request that times out once; one node or guest failing never fails the others.

| Endpoint | Privilege | Read for |
|---|---|---|
| [`/version`](https://pve.proxmox.com/pve-docs/api-viewer/#/version) | any | Checks it is Proxmox VE |
| [`/nodes`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes) | any | Nodes and whether they are online (offline nodes are skipped) |
| [`/cluster/status`](https://pve.proxmox.com/pve-docs/api-viewer/#/cluster/status) | Sys.Audit | Address of each node (also on a single host) |
| [`/nodes/{node}/status`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/status) | Sys.Audit | `cpu`, `memory`, `swap`, `rootfs`, `loadavg`, `uptime`, `pveversion`, `cpuinfo.model` |
| [`/nodes/{node}/network`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/network) | any | `iface`, `type` (eth/bridge/bond/vlan/OVS…), `active`, `bridge_ports`, `slaves`, `vlan-raw-device`, `vlan-id`, `cidr`/`cidr6`, `gateway`, `comments`, `options` (`hwaddress`) |
| [`/nodes/{node}/storage`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/storage) | Datastore.Audit | `total` / `used` of each active storage |
| [`/nodes/{node}/apt/update`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/apt/update) (GET only) | Sys.Modify (optional) | Pending updates already known to the node |
| [`/nodes/{node}/netstat`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/netstat) | Sys.Audit | Byte counters of each guest NIC (`in` = received by the guest) |
| [`/nodes/{node}/qemu`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/qemu), [`/nodes/{node}/lxc`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/lxc) | VM.Audit | Guests: `vmid`, `name`, `status`, `template`, `cpu`, `mem`/`maxmem`, `uptime`, `disk`/`maxdisk` |
| [`/nodes/{node}/qemu/{vmid}/config`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/qemu/{vmid}/config), [`/nodes/{node}/lxc/{vmid}/config`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/lxc/{vmid}/config) | VM.Audit | `net[n]` (`virtio=MAC,bridge=vmbr0,tag=…,link_down=…` / `name=eth0,hwaddr=MAC,bridge=…,ip=…`), `ostype`, `agent` |
| [`/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces) | VM.GuestAgent.Audit | VM IPs, matched to NICs by MAC (only when the agent is enabled in the config) |
| [`/nodes/{node}/lxc/{vmid}/interfaces`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/lxc/{vmid}/interfaces) | VM.Audit | Container IPs |

CPU of nodes and guests is reported by the API as a fraction (0–1) and turned into a percentage; guest CPU is relative to the guest's own vCPUs.

## Known limitations

- **No MAC addresses for the node's own NICs.** The API does not expose them. The plugin uses a `hwaddress` line from the node's `/etc/network/interfaces` when there is one (on the management bridge, else on the physical port behind it); otherwise the node's key is `proxmox:<node name>` and its guests point to it by IP and name. Adding `hwaddress <MAC of the port>` to `vmbr0` (described in the [Proxmox VE 7 upgrade guide](https://pve.proxmox.com/wiki/Upgrade_from_6.x_to_7.0#Linux_Bridge_MAC-Address_Change)) makes the node match the MAC Omini's network scan sees. Not verified on a real host: that the API returns this line among `options`.
- **No node traffic counters, link speeds or temperatures**: the API only offers averaged rates (RRD), which are not counters, and no sensors. They are left empty, never estimated.
- **Physical disks** (`/nodes/{node}/disks/list`) are not read: their SMART health and wear have no place in Omini's data model yet; storage usage is reported instead.
- **Default gateway** is reported as a gateway with status `unknown` (Proxmox VE does not monitor it); the node is a server, so its uplink is not drawn as a WAN.
- **Guests without a network device** are not reported (nothing to place them by). Guest VLANs (tag and trunks) are reported only for NICs on a VLAN-aware or Open vSwitch bridge, the ones Omini can change.
- A guest that moves to another node (migration) moves with the next collection.
- **A stopped guest is never changed**: its VLANs and link are changed only while it runs (Omini offers changes on devices that are online only).

### Not verified on hardware

- That `/nodes/{node}/network` returns `slaves` for bonds as a space-separated string (as in `/etc/network/interfaces`), and `ovs_bonds` / `ovs_ports` for Open vSwitch.
- That `cipassword` comes back from `GET …/qemu/{vmid}/config` (hashed) and `sshkeys` URL-encoded: both are left out of backups either way.
- That `lock` appears in a guest's config only while a task (backup, migration, snapshot) holds it.

## Development

The plugin uses [uv](https://docs.astral.sh/uv/) and expects the Omini repository next to it (the SDK is in `../omini/sdk/python`):

```bash
uv run pytest          # tests, against answers shaped like the API docs (tests/fixtures)
uv run ruff check .    # lint
uv run ruff format .   # format
```

Run it from a local Omini without installing it: `OMINI_PLUGIN_DIRS=../omini-plugin-proxmox make run` in the Omini repository; every collection uses the current code.

## License

MIT
