"""Turns Proxmox VE API answers into Omini devices: one per node, plus one per
guest (VM or container), hung under the node that runs it; a stopped guest is
reported stopped, from its configuration (where the running Omini knows it)."""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, TypeVar
from urllib.parse import urlsplit

from omini_sdk import (
    Config,
    ConfigBackup,
    Device,
    Firmware,
    Gateway,
    Interface,
    Neighbor,
    PluginError,
    PortVlans,
    Storage,
    log,
)
from omini_sdk import optional as sdk_optional
from omini_sdk.changes import Failed, apply_verify
from omini_sdk.http import settings

from omini_proxmox.client import Client, Forbidden, NotFound, Unavailable, segment

T = TypeVar("T")

MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")

# Privilege (and where the PVEAuditor role must be granted) per piece of data.
PRIVILEGES = {
    "node": "Sys.Audit on /nodes (PVEAuditor on /)",
    "guests": "VM.Audit on /vms (PVEAuditor on /)",
    "storage": "Datastore.Audit on /storage (PVEAuditor on /)",
    "agent": "VM.GuestAgent.Audit on /vms (guest IPs from the QEMU guest agent)",
}

# Guest reads run a few at a time: a cluster may run dozens of guests.
WORKERS = 6


def client_from(cfg: Config) -> Client:
    url, token_id, secret = cfg.str("url"), cfg.str("token_id"), cfg.str("token_secret")
    if not url or not token_id or not secret:
        raise PluginError("the address, API token ID and API token secret are required")
    if "!" not in token_id or "@" not in token_id.split("!", 1)[0]:
        raise PluginError("the API token ID looks like user@realm!name, e.g. omini@pve!omini")
    return Client(
        url,
        token_id.strip(),
        secret.strip(),
        **{**settings(cfg), "timeout": wait_s(cfg)},
    )


def wait_s(cfg: Config) -> float:
    """How long to wait for each answer: the "timeout_s" field, 5 to 120 s."""
    return float(min(max(cfg.int("timeout_s", 30) or 30, 5), 120))


# --- parsing helpers -------------------------------------------------------


def mac(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip().lower().replace("-", ":")
    return v if MAC.match(v) and v != "00:00:00:00:00:00" else None


def number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def counter(value: Any) -> int | None:
    n = number(value)
    return int(n) if n is not None and n >= 0 else None


def flag(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str) and value.strip() in ("0", "1"):
        return value.strip() == "1"
    return None


def pct(used: Any, total: Any) -> float | None:
    u, t = number(used), number(total)
    if u is None or not t or t <= 0:
        return None
    return round(min(max(u / t * 100, 0), 100), 1)


def fraction_pct(value: Any) -> float | None:
    """CPU usage as Proxmox reports it (0.0 … 1.0) → percent."""
    n = number(value)
    return None if n is None else round(min(max(n * 100, 0), 100), 1)


def newer_fields(model: type, **values: Any) -> dict[str, Any]:
    """Fields an older SDK does not have are left out, so the plugin keeps
    working on an older Omini."""
    return {k: v for k, v in values.items() if v is not None and k in model.model_fields}


def pve_version(text: Any) -> str | None:
    """'pve-manager/8.2.4/faa83925c9641325' → '8.2.4'."""
    if not isinstance(text, str):
        return None
    m = re.search(r"pve-manager/([^/\s]+)", text)
    return m.group(1) if m else None


def options(text: str) -> dict[str, str]:
    """A property string: 'virtio=AA:BB:..,bridge=vmbr0,tag=20' → dict."""
    out: dict[str, str] = {}
    for part in text.split(","):
        k, sep, v = part.partition("=")
        if sep:
            out[k.strip()] = v.strip()
    return out


def usable_ip(ip: str) -> bool:
    """IPv4 and IPv6 alike (global and ULA); never loopback, link-local
    (fe80::, 169.254/16), unspecified or multicast."""
    try:
        a = ipaddress.ip_address(ip.split("/")[0])
    except ValueError:
        return False
    return not (a.is_loopback or a.is_link_local or a.is_unspecified or a.is_multicast)


def canonical(ip: str) -> str:
    """An address (with or without its prefix) in its short, lower-case form,
    so the same IPv6 address read from the config and from the guest agent
    ('FD00:0:0::5') is kept once."""
    addr, sep, prefix = ip.partition("/")
    try:
        text = str(ipaddress.ip_address(addr.split("%")[0]))
    except ValueError:
        return ip
    return f"{text}/{prefix}" if sep else text


def plain_ips(cidrs: list[str]) -> list[str]:
    """IPv4 first, then IPv6, without prefixes and duplicates."""
    seen: list[str] = []
    for c in cidrs:
        ip = c.split("/")[0]
        if ip not in seen:
            seen.append(ip)
    return sorted(seen, key=lambda ip: (":" in ip, seen.index(ip)))


def optional(
    what: str, missing: list[str], fn: Callable[[], T], default: T, report: bool = True
) -> T:
    """Optional data: a missing privilege or feature never fails the
    collection; a missing privilege is reported (by where PVEAuditor goes)
    unless ``report`` is off."""
    denied: list[str] = []
    out = sdk_optional(what, fn, default, missing=denied)
    if denied and report:
        log.warning("no privilege for %s (%s)", what, PRIVILEGES.get(what, what))
        missing.append(PRIVILEGES.get(what, what))
    return out


def unreachable(e: Unavailable) -> bool:
    """Whether the API was not reached at all (refused connection, timeout),
    rather than answering an error for one path."""
    return e.status is None


# --- nodes -----------------------------------------------------------------

IFACE_TYPES = {
    "eth": "ethernet",
    "bridge": "bridge",
    "OVSBridge": "bridge",
    "bond": "lag",
    "OVSBond": "lag",
    "vlan": "vlan",
}


def iface_mac(row: dict[str, Any]) -> str | None:
    """The API exposes no MAC addresses, except a `hwaddress` line set in
    /etc/network/interfaces, which it returns among the `options`."""
    for opt in row.get("options") or []:
        parts = str(opt).split()
        if parts and parts[0] in ("hwaddress", "hwaddr"):
            for p in parts[1:]:
                if m := mac(p):
                    return m
    return mac(row.get("hwaddress"))


def iface_ips(row: dict[str, Any]) -> list[str]:
    ips = []
    for cidr_key, addr_key, mask_key in (
        ("cidr", "address", "netmask"),
        ("cidr6", "address6", "netmask6"),
    ):
        cidr = row.get(cidr_key)
        if not cidr and row.get(addr_key):
            try:
                cidr = str(
                    ipaddress.ip_interface(f"{row[addr_key]}/{row.get(mask_key) or ''}".rstrip("/"))
                )
            except ValueError:
                cidr = row[addr_key]
        if cidr and usable_ip(str(cidr)):
            ips.append(canonical(str(cidr)))
    return ips


def node_interfaces(rows: list[dict[str, Any]]) -> list[Interface]:
    out = []
    for row in sorted(rows, key=lambda r: str(r.get("iface"))):
        name = row.get("iface")
        if not name or name == "lo":
            continue
        kind = IFACE_TYPES.get(str(row.get("type")), "other")
        members = []
        for key in ("bridge_ports", "slaves", "ovs_ports", "ovs_bonds"):
            members += [m for m in str(row.get(key) or "").split() if m != "none"]
        parent, vlan = row.get("vlan-raw-device"), counter(row.get("vlan-id"))
        if m := re.match(r"^(.+)\.(\d{1,4})$", name):  # eno1.20, vmbr0.20
            parent, vlan, kind = parent or m.group(1), vlan or int(m.group(2)), "vlan"
        out.append(
            Interface(
                name=name,
                description=(row.get("comments") or "").strip() or None,
                type=kind,
                mac=iface_mac(row),
                ips=iface_ips(row) or None,
                parent=parent or None,
                members=members or None,
                up=flag(row.get("active")),
                vlan=vlan if vlan and 1 <= vlan <= 4094 else None,
            )
        )
    mark_lags(out)
    return out


def vlan_capable(row: dict[str, Any]) -> bool:
    """Whether a bridge carries a guest NIC's tag and trunks: a Linux bridge
    with VLAN aware on, or an Open vSwitch bridge (which always tags)."""
    return row.get("type") == "OVSBridge" or bool(flag(row.get("bridge_vlan_aware")))


def mark_lags(ifaces: list[Interface]) -> None:
    """Each port of a Linux bond (its `slaves`) is a member of that LAG.
    An older SDK has no `lag` field: then nothing is marked."""
    if "lag" not in Interface.model_fields:
        return
    by_name = {i.name: i for i in ifaces}
    for bond in ifaces:
        if bond.type != "lag":
            continue
        for name in bond.members or []:
            member = by_name.get(name)
            if member is not None and member.type != "lag":
                member.lag = bond.name


def management(
    ifaces: list[Interface], rows: list[dict[str, Any]], ip_hint: str | None
) -> Interface | None:
    """The interface the node is reached on: the one with the cluster address
    (or the address Omini connects to), else the one with the default gateway."""
    if ip_hint:
        for i in ifaces:
            if any(c.split("/")[0] == ip_hint for c in i.ips or []):
                return i
    with_gw = {r.get("iface") for r in rows if r.get("gateway") or r.get("gateway6")}
    return next((i for i in ifaces if i.name in with_gw), None)


def physical_mac(
    iface: Interface | None, by_name: dict[str, Interface], depth: int = 0
) -> str | None:
    """The MAC of an interface, else of the physical port behind it (bridge →
    bond → port, VLAN → its parent)."""
    if iface is None or depth > 4:
        return None
    if iface.mac:
        return iface.mac
    for name in [*(iface.members or []), *([iface.parent] if iface.parent else [])]:
        if m := physical_mac(by_name.get(name), by_name, depth + 1):
            return m
    return None


def gateways(rows: list[dict[str, Any]]) -> list[Gateway]:
    """The node's default gateways. A hypervisor is not a router: its uplinks
    are not marked as WANs, the gateway is only described."""
    out = []
    for row in rows:
        for key, label in (("gateway", "default gateway"), ("gateway6", "default IPv6 gateway")):
            if row.get(key):
                out.append(
                    Gateway(
                        name=f"{row.get('iface')} {label}",
                        interface=row.get("iface"),
                        address=row[key],
                        status="unknown",
                    )
                )
    return out


def storage(
    status: dict[str, Any], stores: list[dict[str, Any]], shared: set[str] | None = None
) -> list[Storage]:
    """The root filesystem and each active storage. A shared one (NFS, Ceph…:
    the same storage on every node) is reported once, by the first node that
    has it: `shared` holds the names already reported."""
    out = []
    root = status.get("rootfs") or {}
    if counter(root.get("total")):
        out.append(
            Storage(
                mount="/",
                total_bytes=counter(root.get("total")),
                used_bytes=counter(root.get("used")),
            )
        )
    for s in sorted(stores, key=lambda s: str(s.get("storage"))):
        if flag(s.get("active")) is False or flag(s.get("enabled")) is False:
            continue
        if not s.get("storage") or not counter(s.get("total")):
            continue
        if flag(s.get("shared")) and shared is not None:
            if s["storage"] in shared:
                continue
            shared.add(str(s["storage"]))
        out.append(
            Storage(
                mount=str(s["storage"]),
                fs_type=s.get("type"),
                total_bytes=counter(s.get("total")),
                used_bytes=counter(s.get("used")),
            )
        )
    return out


def firmware(version: str | None, updates: list[dict[str, Any]] | None) -> Firmware | None:
    """The installed version, and the updates Proxmox VE already knows about
    (its own last `apt update`): the list is only read, never refreshed."""
    if version is None and updates is None:
        return None
    if updates is None:
        return Firmware(current=version)
    latest = next((u.get("Version") for u in updates if u.get("Package") == "pve-manager"), None)
    return Firmware(
        current=version,
        latest=latest or (version if not updates else None),
        update_available=bool(updates),
        updates=len(updates),
    )


# --- guests ----------------------------------------------------------------

QEMU_OS = {
    "l26": "Linux",
    "l24": "Linux 2.4",
    "win11": "Windows 11",
    "win10": "Windows 10",
    "win8": "Windows 8",
    "win7": "Windows 7",
    "wvista": "Windows Vista",
    "wxp": "Windows XP",
    "w2k8": "Windows Server 2008",
    "w2k3": "Windows Server 2003",
    "w2k": "Windows 2000",
    "solaris": "Solaris",
}
LXC_OS = {
    "debian": "Debian",
    "devuan": "Devuan",
    "ubuntu": "Ubuntu",
    "centos": "CentOS",
    "fedora": "Fedora",
    "opensuse": "openSUSE",
    "archlinux": "Arch Linux",
    "alpine": "Alpine Linux",
    "gentoo": "Gentoo",
    "nixos": "NixOS",
}


@dataclass
class Nic:
    index: int
    mac: str
    bridge: str | None = None
    enabled: bool | None = None  # link_down: an administrative setting, not the carrier
    name: str | None = None  # inside the guest (containers: eth0)
    ips: list[str] = field(default_factory=list)
    tag: int | None = None  # the VLAN of its untagged traffic on a VLAN-aware bridge
    trunks: list[int] = field(default_factory=list)  # VLANs it also gets tagged


def guest_nics(config: dict[str, Any]) -> list[Nic]:
    """net0..netN of a VM ('virtio=AA:BB:..,bridge=vmbr0,tag=20') or a container
    ('name=eth0,bridge=vmbr0,hwaddr=AA:BB:..,ip=192.168.1.50/24')."""
    nics = []
    for key, value in config.items():
        m = re.match(r"^net(\d+)$", key)
        if not m or not isinstance(value, str):
            continue
        opts = options(value)
        found = mac(opts.get("hwaddr")) or mac(opts.get("macaddr"))
        if not found:  # VMs: the model is the key, the MAC its value
            found = next((mac(v) for v in opts.values() if mac(v)), None)
        if not found:
            continue
        nic = Nic(
            index=int(m.group(1)),
            mac=found,
            bridge=opts.get("bridge") or None,
            enabled=opts.get("link_down") != "1",
            name=opts.get("name") or None,
            tag=counter(opts.get("tag")) or None,
            trunks=sorted(
                {int(t) for t in re.split(r"[;,]", opts.get("trunks", "")) if t.strip().isdigit()}
            ),
        )
        for ip_key in ("ip", "ip6"):
            ip = opts.get(ip_key, "")
            if "/" in ip and usable_ip(ip):  # static addresses (not dhcp / manual / auto)
                nic.ips.append(canonical(ip))
        nics.append(nic)
    return sorted(nics, key=lambda n: n.index)


def agent_enabled(config: dict[str, Any]) -> bool:
    """`agent: 1` or `agent: enabled=1,fstrim_cloned_disks=1`."""
    value = str(config.get("agent") or "")
    first = value.split(",", 1)[0]
    return first == "1" or options(value).get("enabled") == "1"


def guest_addresses(rows: Any) -> dict[str, list[str]]:
    """IPs per MAC, from the guest agent's network-get-interfaces (VMs) or
    the container's interfaces: both use `hardware-address` / `ip-addresses`."""
    if isinstance(rows, dict):
        rows = rows.get("result")
    out: dict[str, list[str]] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        m = mac(row.get("hardware-address")) or mac(row.get("hwaddr"))
        if not m:
            continue
        ips = []
        for a in row.get("ip-addresses") or []:
            ip, prefix = a.get("ip-address"), a.get("prefix")
            if isinstance(ip, str) and usable_ip(ip):
                ip = canonical(f"{ip}/{prefix}" if prefix is not None else ip)
                if ip not in ips:
                    ips.append(ip)
        for key in ("inet", "inet6"):  # containers also give them as plain fields
            v = row.get(key)
            if isinstance(v, str) and usable_ip(v) and canonical(v) not in ips:
                ips.append(canonical(v))
        if ips:
            out.setdefault(m, []).extend(ip for ip in ips if ip not in out.get(m, []))
    return out


def netstat_counters(
    rows: list[dict[str, Any]],
) -> dict[tuple[str, int], tuple[int | None, int | None]]:
    """Byte counters of each guest NIC, from the host's tap/veth devices.
    `in` is what the guest received, `out` what it sent."""
    out = {}
    for row in rows:
        dev = str(row.get("dev") or "")
        m = re.match(r"^(?:tap|veth)(\d+)i(\d+)$", dev)
        if m:
            vmid, idx = m.group(1), int(m.group(2))
        elif (m := re.match(r"^net(\d+)$", dev)) and row.get("vmid") is not None:
            vmid, idx = str(row["vmid"]), int(m.group(1))
        else:
            continue
        out[(vmid, idx)] = (counter(row.get("in")), counter(row.get("out")))
    return out


@dataclass
class Host:
    """What a guest needs to know about the node it runs on."""

    node: str
    mac: str | None
    ip: str | None
    # Its bridges that carry a NIC's tag and trunks: only there Omini can change them.
    vlan_bridges: set[str] = field(default_factory=set)


def guest_device(
    c: Client,
    kind: str,
    row: dict[str, Any],
    host: Host,
    counters: dict[tuple[str, int], tuple[int | None, int | None]],
    missing: list[str],
) -> Device | None:
    vmid = row.get("vmid")
    base = f"/nodes/{segment(host.node)}/{kind}/{segment(vmid)}"
    # A stopped guest is reported from its configuration alone: the guest
    # agent and the container's interfaces answer only while it runs.
    stopped = row.get("status") != "running"
    config = optional("guests", missing, lambda: c.get(base + "/config"), None)
    if not isinstance(config, dict):
        return None
    nics = guest_nics(config)
    if not nics:
        log.info("guest %s has no network device: not reported", vmid)
        return None
    if stopped:
        addrs = {}
    elif kind == "qemu" and agent_enabled(config):
        addrs = optional(
            "agent",
            missing,
            lambda: guest_addresses(c.get(base + "/agent/network-get-interfaces")),
            {},
        )
    elif kind == "lxc":
        addrs = optional(
            "guests", missing, lambda: guest_addresses(c.get(base + "/interfaces")), {}
        )
    else:
        addrs = {}
    for nic in nics:
        for ip in addrs.get(nic.mac, []):
            if ip not in nic.ips:
                nic.ips.append(ip)

    interfaces = []
    for nic in nics:
        # A stopped guest's tap or veth device is gone: no counters.
        rx, tx = (None, None) if stopped else counters.get((str(vmid), nic.index), (None, None))
        interfaces.append(
            Interface(
                name=f"net{nic.index}",
                description=nic.name,
                type="other",  # a virtual NIC: no physical jack
                mac=nic.mac,
                ips=nic.ips or None,
                # link_down only says whether it is switched on: the carrier
                # is not known, so up is left empty.
                **newer_fields(Interface, enabled=nic.enabled),
                rx_bytes=rx,
                tx_bytes=tx,
                # Its VLANs (the tag, the trunks): what Omini can change, so
                # only on a bridge that carries them.
                vlans=PortVlans(untagged=nic.tag or 1, tagged=nic.trunks or None)
                if nic.bridge in host.vlan_bridges
                else None,
            )
        )
    ips = plain_ips([ip for nic in nics for ip in nic.ips])
    uplink = next((n for n in nics if n.bridge), nics[0])
    neighbor = Neighbor(
        local_port=f"net{uplink.index}",
        protocol="other",
        remote_name=host.node,
        remote_port=uplink.bridge,
        remote_mac=host.mac,
        remote_ip=host.ip,
        remote_platform="Proxmox VE",
    )
    ostype = str(config.get("ostype") or "")
    disk = []
    live_lxc = kind == "lxc" and not stopped  # a running container: real use
    if live_lxc and counter(row.get("maxdisk")):
        disk = [
            Storage(
                mount="/",
                total_bytes=counter(row.get("maxdisk")),
                used_bytes=counter(row.get("disk")),
            )
        ]
    return Device(
        key=nics[0].mac,
        name=str(
            row.get("name") or config.get("name") or config.get("hostname") or f"{kind} {vmid}"
        ),
        host=next((ip for ip in ips if ":" not in ip), ips[0] if ips else None),
        role="server",
        model="LXC container" if kind == "lxc" else "QEMU/KVM virtual machine",
        os_version=(LXC_OS if kind == "lxc" else QEMU_OS).get(ostype),
        # A stopped guest has no live readings: only what it is configured with.
        uptime_s=None if stopped else counter(row.get("uptime")),
        cpu_pct=None if stopped else fraction_pct(row.get("cpu")),
        # A VM's memory as the host sees it includes the guest's own caches (a
        # TrueNAS with its ZFS cache shows 100 %): not a measure of how full it
        # is, so only what it was given is reported. Containers share the
        # host's kernel: their use is real.
        mem_pct=pct(row.get("mem"), row.get("maxmem")) if live_lxc else None,
        storage=disk or None,
        macs=sorted({n.mac for n in nics}),
        ips=ips or None,
        interfaces=interfaces,
        neighbors=[neighbor],
        **newer_fields(
            Device,
            cpu_count=counter(row.get("cpus") or row.get("maxcpu")) or None,
            mem_total_bytes=counter(row.get("maxmem")),
            mem_used_bytes=counter(row.get("mem")) if live_lxc else None,
            stopped=True if stopped else None,
        ),
    )


def reports_stopped() -> bool:
    """Whether the running Omini knows stopped devices (its SDK has the field).
    An older one would reject them: there, stopped guests are left out."""
    return "stopped" in Device.model_fields


def node_guests(c: Client, node: str, missing: list[str]) -> list[tuple[str, dict[str, Any]]]:
    """Every VM and container of the node, running or not. Templates are left
    out: they never run, they are not machines."""
    out = []
    for kind in ("qemu", "lxc"):
        rows = optional("guests", missing, lambda k=kind: c.get(f"/nodes/{segment(node)}/{k}"), [])
        for row in sorted(rows or [], key=lambda r: counter(r.get("vmid")) or 0):
            if not flag(row.get("template")):
                out.append((kind, row))
    return out


def running_guests(c: Client, node: str, missing: list[str]) -> list[tuple[str, dict[str, Any]]]:
    return [(k, r) for k, r in node_guests(c, node, missing) if r.get("status") == "running"]


def reported_guests(c: Client, node: str, missing: list[str]) -> list[tuple[str, dict[str, Any]]]:
    """The guests collect reports (and backup saves): stopped ones too (drawn
    offline under the node) where the running Omini knows them, else the
    running ones only."""
    if reports_stopped():
        return node_guests(c, node, missing)
    return running_guests(c, node, missing)


# --- a node and its guests ---------------------------------------------------


def node_devices(
    c: Client,
    node: str,
    ip_hint: str | None,
    missing: list[str],
    pool: ThreadPoolExecutor,
    shared: set[str] | None = None,
) -> list[Device]:
    path = f"/nodes/{segment(node)}"
    status = optional("node", missing, lambda: c.get(path + "/status"), {}) or {}
    rows = optional("node", missing, lambda: c.get(path + "/network"), []) or []
    stores = optional("storage", missing, lambda: c.get(path + "/storage"), []) or []
    # Needs Sys.Modify, which PVEAuditor does not have: usually skipped, quietly.
    updates = optional("updates", missing, lambda: c.get(path + "/apt/update"), None, report=False)
    counters = netstat_counters(
        optional("node", missing, lambda: c.get(path + "/netstat"), []) or []
    )

    ifaces = node_interfaces(rows)
    by_name = {i.name: i for i in ifaces}
    mgmt = management(ifaces, rows, ip_hint)
    node_mac = physical_mac(mgmt, by_name)
    if not node_mac:
        log.info("node %s exposes no MAC address (no hwaddress in its network config)", node)
    mgmt_ip = ip_hint
    if not mgmt_ip and mgmt:  # IPv4 first; an IPv6-only node by its IPv6
        mgmt_ip = next(iter(plain_ips(mgmt.ips or [])), None)
    all_ips = plain_ips([ip for i in ifaces for ip in i.ips or []])
    memory, swap = status.get("memory") or {}, status.get("swap") or {}
    load = [n for n in (number(v) for v in status.get("loadavg") or []) if n is not None][:3]
    version = pve_version(status.get("pveversion"))
    cpuinfo = status.get("cpuinfo") or {}

    host_device = Device(
        key=node_mac or f"proxmox:{node}",
        name=node,
        host=mgmt_ip,
        role="server",
        vendor="Proxmox",
        model=cpuinfo.get("model") or None,
        os_version=f"Proxmox VE {version}" if version else None,
        uptime_s=counter(status.get("uptime")),
        cpu_pct=fraction_pct(status.get("cpu")),
        mem_pct=pct(memory.get("used"), memory.get("total")),
        swap_pct=pct(swap.get("used"), swap.get("total")),
        load_avg=load or None,
        storage=storage(status, stores, shared) or None,
        firmware=firmware(version, updates),
        macs=sorted({i.mac for i in ifaces if i.mac}) or None,
        ips=all_ips or None,
        interfaces=ifaces or None,
        gateways=gateways(rows) or None,
        **newer_fields(
            Device,
            cpu_count=counter(cpuinfo.get("cpus")) or None,
            mem_total_bytes=counter(memory.get("total")),
            mem_used_bytes=counter(memory.get("used")),
        ),
    )
    host = Host(
        node=node,
        mac=node_mac,
        ip=mgmt_ip,
        vlan_bridges={str(r["iface"]) for r in rows if r.get("iface") and vlan_capable(r)},
    )
    guests = reported_guests(c, node, missing)
    found = pool.map(lambda g: guest_device(c, g[0], g[1], host, counters, missing), guests)
    return [host_device, *(g for g in found if g is not None)]


def read_version(c: Client) -> dict[str, Any]:
    try:
        version = c.get("/version")
    except Unavailable as e:
        if unreachable(e):
            raise
        raise PluginError(f"{c.base} does not look like Proxmox VE (no version API)") from e
    except (NotFound, Forbidden) as e:
        raise PluginError(f"{c.base} does not look like Proxmox VE (no version API)") from e
    if not isinstance(version, dict):
        raise PluginError(f"{c.base} does not look like Proxmox VE (no version API)")
    return version


def cluster_nodes(c: Client, missing: list[str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The nodes (one for a single host) and the address of each one."""
    try:
        nodes = c.get("/nodes")
    except Unavailable as e:
        if unreachable(e):
            raise
        raise PluginError(f"could not list the nodes of {c.base}") from e
    except (NotFound, Forbidden) as e:
        raise PluginError(f"could not list the nodes of {c.base}") from e
    members = optional("node", missing, lambda: c.get("/cluster/status"), []) or []
    ips = {
        m["name"]: m["ip"]
        for m in members
        if m.get("type") == "node" and m.get("name") and m.get("ip")
    }
    return sorted(nodes or [], key=lambda n: str(n.get("node"))), ips


def connected_ip(c: Client) -> str | None:
    host = urlsplit(c.base).hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return None
    return host


# --- plugin entry points -------------------------------------------------------


# Proxmox VE filters guest lists by permission: a token without VM.Audit gets
# an empty list, not an error.
NO_GUESTS = (
    "No running VMs or containers visible: if there are some, the API token cannot "
    "see them (it needs VM.Audit: role PVEAuditor on / with Propagate, given to the "
    "token itself when privilege separation is on)"
)


def collect(cfg: Config) -> list[Device]:
    c = client_from(cfg)
    try:
        read_version(c)
        missing: list[str] = []
        nodes, ips = cluster_nodes(c, missing)
        devices: list[Device] = []
        shared: set[str] = set()  # shared storages already reported, by name
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for n in nodes:
                name = n.get("node")
                if not name:
                    continue
                if n.get("status") == "offline":
                    log.info("node %s is offline: skipped", name)
                    continue
                # A single host is reached at the address Omini connects to.
                hint = ips.get(name) or (connected_ip(c) if len(nodes) == 1 else None)
                try:
                    devices += node_devices(c, name, hint, missing, pool, shared)
                except PluginError:
                    raise
                except Exception:  # one node failing never breaks the others
                    log.exception("could not read node %s", name)
        if not any(d.neighbors for d in devices):
            log.warning(NO_GUESTS)
        if missing:
            log.warning("missing privileges: %s", ", ".join(sorted(set(missing))))
        return devices
    finally:
        c.close()


def test(cfg: Config) -> str:
    c = client_from(cfg)
    try:
        version = read_version(c)
        missing: list[str] = []
        nodes, _ = cluster_nodes(c, missing)
        online = [n["node"] for n in nodes if n.get("node") and n.get("status") != "offline"]
        guests = 0
        for name in online:
            optional("node", missing, lambda n=name: c.get(f"/nodes/{segment(n)}/status"), None)
            guests += len(running_guests(c, name, missing))
        label = f"Proxmox VE {version.get('version') or version.get('release') or ''}".strip()
        msg = (
            f"Connected to {label}: {len(online)} node{'s' if len(online) != 1 else ''}, "
            f"{guests} running guest{'s' if guests != 1 else ''}"
        )
        if not guests:
            msg += ". " + NO_GUESTS
        if missing:
            msg += ". Missing privileges: " + "; ".join(sorted(set(missing)))
        return msg
    finally:
        c.close()


# --- backup --------------------------------------------------------------------

# Live state in a network row: whether the interface is up / exists now, and
# its position in the file (shifts when another interface is added).
NETWORK_STATE = {"active", "exists", "priority"}
# A guest config's checksum, a lock held by a running task (backup, migrate)
# and secrets (the cloud-init password, even hashed, and the SSH keys).
GUEST_LEAVE_OUT = {"digest", "lock", "cipassword", "sshkeys"}


def as_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def network_backup(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A node's /etc/network/interfaces as the API gives it, without live state."""
    return [
        {k: v for k, v in row.items() if k not in NETWORK_STATE}
        for row in sorted(rows, key=lambda r: str(r.get("iface")))
        if isinstance(row, dict)
    ]


def guest_backup(kind: str, vmid: Any, config: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": kind,
        "vmid": counter(vmid),
        "config": {k: v for k, v in config.items() if k not in GUEST_LEAVE_OUT},
    }


def node_backups(c: Client, node: str, ip_hint: str | None) -> list[ConfigBackup]:
    """The node's network configuration, then the configuration of each guest
    collect reports (a stopped one's reads the same), keyed as collect reports
    them."""
    path = f"/nodes/{segment(node)}"
    missing: list[str] = []
    out: list[ConfigBackup] = []
    rows = optional("node", missing, lambda: c.get(path + "/network"), None)
    if isinstance(rows, list):
        ifaces = node_interfaces(rows)
        node_mac = physical_mac(management(ifaces, rows, ip_hint), {i.name: i for i in ifaces})
        out.append(
            ConfigBackup(
                device=node_mac or f"proxmox:{node}",
                format="json",
                content=as_json({"node": node, "network": network_backup(rows)}),
            )
        )
    for kind, row in reported_guests(c, node, missing):
        vmid = row.get("vmid")
        config = optional(
            "guests", missing, lambda k=kind, v=vmid: c.get(f"{path}/{k}/{segment(v)}/config"), None
        )
        if not isinstance(config, dict):
            continue
        nics = guest_nics(config)
        if not nics:  # collect does not report it either
            continue
        out.append(
            ConfigBackup(
                device=nics[0].mac,
                format="json",
                content=as_json(guest_backup(kind, vmid, config)),
            )
        )
    if missing:
        log.warning("backup of %s: missing privileges: %s", node, ", ".join(sorted(set(missing))))
    return out


def backup(cfg: Config) -> list[ConfigBackup]:
    """Each node's network configuration and each guest's configuration (the
    guests collect reports), as sorted JSON. Only configuration:
    no status, counters or uptimes, so that two backups differ only when the
    configuration changed."""
    c = client_from(cfg)
    try:
        read_version(c)
        nodes, ips = cluster_nodes(c, [])
        out: list[ConfigBackup] = []
        for n in nodes:
            name = n.get("node")
            if not name or n.get("status") == "offline":
                continue
            hint = ips.get(name) or (connected_ip(c) if len(nodes) == 1 else None)
            try:
                out += node_backups(c, name, hint)
            except PluginError:
                raise
            except Exception:  # one node failing never breaks the others
                log.exception("could not back up node %s", name)
        return out
    finally:
        c.close()


# --- changes -------------------------------------------------------------------

CHANGE_ROLE = (
    "the API token may not change the VMs' network devices: give its user a role with "
    "VM.Config.Network on the VMs (see the plugin's README)"
)
NIC_KEY = re.compile(r"^net\d+$")


def with_vlans(value: str, vlans: dict[str, Any]) -> str:
    """A NIC's property string with its tag and trunks replaced (the rest as it is)."""
    parts = [p for p in value.split(",") if p and not p.startswith(("tag=", "trunks="))]
    untagged = vlans.get("untagged")
    tagged = [int(t) for t in vlans.get("tagged") or [] if int(t) != (untagged or 1)]
    if untagged and int(untagged) != 1:
        parts.append(f"tag={int(untagged)}")
    if tagged:
        parts.append("trunks=" + ";".join(str(t) for t in sorted(tagged)))
    return ",".join(parts)


def change_read(c: Client, path: str) -> Any:
    """A read a change needs: a refusal is said, never an unexpected error."""
    try:
        return c.get(path)
    except Forbidden as e:
        raise PluginError(CHANGE_ROLE) from e
    except NotFound as e:
        raise PluginError(f"could not read {e.resource} from Proxmox VE") from e
    except Unavailable as e:
        raise PluginError(f"could not read {e.resource} from Proxmox VE ({e})") from e


def same_nic(value: Any, wanted: str) -> bool:
    """Whether a NIC's property string has the options wanted, in any order."""
    return isinstance(value, str) and options(value) == options(wanted)


def find_guest(c: Client, key: str) -> tuple[str, str, str, dict[str, Any]]:
    """(node, kind, vmid, config) of the running guest whose first MAC is key.
    A stopped guest is offline on the map, and Omini changes only devices that
    are online: it is never looked for."""
    missing: list[str] = []
    nodes, _ = cluster_nodes(c, missing)
    for n in nodes:
        node = str(n.get("node") or "")
        for kind, row in running_guests(c, node, missing):
            vmid = str(row.get("vmid"))
            config = change_read(c, f"/nodes/{segment(node)}/{kind}/{segment(vmid)}/config")
            nics = guest_nics(config) if isinstance(config, dict) else []
            if nics and nics[0].mac == key:
                return node, kind, vmid, config
    raise PluginError(f"no running VM or container has the MAC {key}")


def with_link(value: str, enabled: bool) -> str:
    """A NIC's property string switched on (no link_down) or off (link_down=1)."""
    parts = [p for p in value.split(",") if p and not p.startswith("link_down=")]
    if not enabled:
        parts.append("link_down=1")
    return ",".join(parts)


# How long a change waits for Proxmox VE to show it (the SDK's window).
VERIFY_S = 30
POLL_S = 2


def put_nic(c: Client, base: str, port: str, current: str, wanted: str) -> None:
    """PUT a NIC's new property string, then read the config again until it
    has it; one it does not show is put back as it was."""
    if wanted == current:
        return
    path = base + "/config"
    restart: list[bool] = []

    def verify() -> bool:
        try:
            after = c.get(path) or {}
        except Forbidden as e:
            raise Failed(CHANGE_ROLE) from e
        # Proxmox VE prints a NIC back in its own key order (a container's
        # type=veth last): the options are compared, not the text.
        if same_nic(after.get(port), wanted):
            return True
        pending = optional("guests", [], lambda: c.get(base + "/pending"), []) or []
        if any(p.get("key") == port and same_nic(p.get("pending"), wanted) for p in pending):
            restart.append(True)  # saved: kept for the guest's next start
            return True
        return False

    try:
        apply_verify(
            lambda: c.put(path, {port: wanted}),
            verify,
            undo=lambda: c.put(path, {port: current}),
            timeout=VERIFY_S,
            interval=POLL_S,
            message=f"Proxmox VE did not apply the change to {port}",
            check_in="in Proxmox VE",
            undo_failed_apply=False,  # one PUT: all or nothing
        )
    except Forbidden as e:
        raise PluginError(CHANGE_ROLE) from e
    if restart:
        raise PluginError(
            f"saved, but {port} changes only when the guest restarts "
            "(network hotplug is off for it)"
        )


def apply(cfg: Config, change: Any) -> list[Device]:
    """A VM's (or container's) network device: its VLANs (port.vlans), the tag
    and trunks on a VLAN-aware bridge, or its link (port.enabled), switched
    on or off with link_down. Proxmox applies a network device to a running
    guest at once (hotplug); the config is read again to check it, and a
    change that waits for a restart is reported as such."""
    if change.kind == "port.vlans":
        if not isinstance(change.value, dict):
            raise PluginError("port.vlans needs the port's VLANs")
    elif change.kind == "port.enabled":
        if not isinstance(change.value, bool):
            raise PluginError("port.enabled needs true or false")
    else:
        raise PluginError(f"this plugin cannot apply {change.kind}")
    port = str(change.port or "")
    if not NIC_KEY.match(port):  # any other key of the config is not a NIC
        raise PluginError(f"{port or 'the port'} is not a network device (net0, net1…)")
    c = client_from(cfg)
    try:
        node, kind, vmid, config = find_guest(c, change.device)
        current = config.get(port)
        if not isinstance(current, str):
            raise PluginError(f"the guest has no network device {port}")
        base = f"/nodes/{segment(node)}/{kind}/{segment(vmid)}"
        if change.kind == "port.enabled":
            put_nic(c, base, port, current, with_link(current, change.value))
        else:
            bridge = options(current).get("bridge", "")
            untagged = change.value.get("untagged") or 1
            if untagged != 1 or change.value.get("tagged"):
                rows = change_read(c, f"/nodes/{segment(node)}/network") or []
                row = next((r for r in rows if r.get("iface") == bridge), {})
                if not vlan_capable(row):
                    raise PluginError(
                        f"{bridge} on {node} is not VLAN aware: turn it on in Proxmox "
                        f"(the node → System → Network → {bridge} → VLAN aware), then try again"
                    )
            put_nic(c, base, port, current, with_vlans(current, change.value))
    finally:
        c.close()
    return collect(cfg)
