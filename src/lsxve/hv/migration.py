# SPDX-License-Identifier: GPL-2.0-only
"""Moving virtual machines between LSX-VE hosts: cold (powered off) and live (running) migration.

The LSX-VE Management Console drives a migration through the API of both hosts; the hosts need no shared
storage and no trust in each other beyond what the console hands them for one migration.

Cold migration (the VM is powered off)
  1. source  GET  /api/v1/vms/{uuid}/migration       a package: domain XML, disks, NICs, CD/DVD media, devices,
                                                      snapshots, UEFI NVRAM and TPM state
  2. target  POST /api/v1/migration/incoming          checks the plan, reserves file names on the datastore
  3. console copies every disk file (qcow2 as it is, with its internal snapshots) from the source to the target
  4. target  POST /api/v1/migration/incoming/{id}/finish   defines the VM with the same UUID and MAC addresses
                                                      (or new ones for a copy), the chosen network per adapter,
                                                      the disks on the target datastore, NVRAM / TPM state and
                                                      the snapshot tree, then powers it on if asked

Live migration (the VM keeps running)
  1. source  GET  /api/v1/vms/{uuid}/migration?mode=live
  2. target  POST /api/v1/migration/incoming (mode live): creates empty disks of the same size, writes the
     NVRAM, builds the destination XML and issues a one-time ticket for a tunnel through its HTTPS port
  3. source  POST /api/v1/vms/{uuid}/migrate: libvirt migrates the running VM with its disks (NBD drive mirror)
     and memory; the libvirt control connection, the memory stream and the disk streams all run through
     TLS tunnels to the target's port 443 (certificate pinned by its thumbprint, ticket checked by the target),
     so no other port has to be open between the hosts. On success the VM is persistent on the target and
     undefined on the source, whose disks and firmware state are then deleted.
  4. target  POST /api/v1/migration/incoming/{id}/finish   checks that the VM arrived and closes the tunnel

Each side of the tunnel uses 127.0.0.1: QEMU on the target listens on 127.0.0.1:<port>, QEMU on the source
connects to 127.0.0.1:<port>, where LSX-VE listens and forwards the connection through the tunnel.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import posixpath
import random
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Callable, Dict, List, Optional, Tuple

from . import domxml

PACKAGE_VERSION = 1
NVRAM_DIR = "/var/lib/libvirt/qemu/nvram"
PORT_RANGE = (49152, 49215)          # SELinux virt_migration_port_t: QEMU may listen on / connect to these
QEMU_NS = "http://libvirt.org/schemas/domain/qemu/1.0"
TUNNEL_UPGRADE = "lsxve-migration"
CHANNELS = ("rpc", "mem", "nbd")
LIBVIRT_SOCKETS = ("/run/libvirt/virtqemud-sock", "/run/libvirt/libvirt-sock")
RE_TARGET = re.compile(r"^(vd|sd|hd)[a-z]{1,2}$")

# libvirt constants (also available when the bindings are missing, e.g. in unit tests)
MIGRATE_LIVE = 1
MIGRATE_PERSIST_DEST = 8
MIGRATE_UNDEFINE_SOURCE = 16
MIGRATE_NON_SHARED_DISK = 64
MIGRATE_ABORT_ON_ERROR = 4096
MIGRATE_AUTO_CONVERGE = 8192
PARAM_URI = "migrate_uri"
PARAM_DEST_XML = "destination_xml"
PARAM_PERSIST_XML = "persistent_xml"
PARAM_BANDWIDTH = "bandwidth"
PARAM_LISTEN_ADDRESS = "listen_address"
PARAM_MIGRATE_DISKS = "migrate_disks"
PARAM_DISKS_URI = "disks_uri"


class MigrationError(Exception):
    """The migration cannot be done as asked (shown to the user as it is)."""


# ---------------------------------------------------------------------------------------------------------------
# Domain XML for the target host
# ---------------------------------------------------------------------------------------------------------------
def _pci_attrs(address: str) -> dict:
    d, bus, rest = address.split(":")
    slot, fn = rest.split(".")
    return {"domain": f"0x{d}", "bus": f"0x{bus}", "slot": f"0x{slot}", "function": f"0x{fn}"}


def rewrite_domain(root: ET.Element, plan: dict, lenient: bool = False) -> List[str]:
    """Adapt a domain definition from the source host to the target host, in place.

    plan:
      uuid          str: use this UUID; None: drop it (libvirt assigns a new one); key missing: keep it
      macs          list (one per <interface>, in order): MAC to set, or None to drop it (new MAC);
                    key missing: keep the MAC addresses
      disks         {target dev: {"path", "block", "format"}} for every hard disk
      cdroms        {target dev: ISO path or None (ejected)}; a CD/DVD drive missing here is ejected
      nics          [{"type": "network" | "bridge", "source": name}] one per <interface>, in order
      hostdevs      {source device id ("pci:0000:01:00.0", "usb:046d:c52b"): new device dict or None}
                    a device missing here is removed
      nvram         path of the UEFI variable store on the target (None: keep what the XML says)
      serial_dir    directory for serial ports that log to a file (None: such ports are removed)
      vnc_password  new VNC password (None: keep it)
      drop_loader   True if the firmware file named in <loader> does not exist on the target: libvirt then
                    picks the firmware by itself (<os firmware="efi">)
    lenient: for snapshot definitions, which may list disks the VM no longer has: those disks are dropped
    instead of refused. Returns the target names of dropped disks.
    """
    dropped: List[str] = []
    devices = root.find("devices")
    if devices is None:
        raise MigrationError("the VM definition has no devices")
    # never carry over what binds the VM to the source host or bypasses LSX-VE
    for el in list(root):
        if el.tag in ("seclabel", f"{{{QEMU_NS}}}commandline", f"{{{QEMU_NS}}}capabilities",
                      f"{{{QEMU_NS}}}override", f"{{{QEMU_NS}}}deprecation"):
            root.remove(el)
    for d in list(devices):
        for s in d.findall("seclabel"):
            d.remove(s)
        src = d.find("source")
        if src is not None:
            for s in src.findall("seclabel"):
                src.remove(s)
    if "uuid" in plan:
        u = root.find("uuid")
        if plan["uuid"]:
            if u is None:
                u = ET.Element("uuid")
                root.insert(1, u)
            u.text = plan["uuid"]
        elif u is not None:
            root.remove(u)

    # firmware
    os_el = root.find("os")
    if os_el is not None:
        nv = os_el.find("nvram")
        if plan.get("nvram") and nv is not None:
            nv.text = plan["nvram"]
            nv.attrib.pop("type", None)
            for s in nv.findall("source"):
                nv.remove(s)
        if plan.get("drop_loader"):
            for ld in os_el.findall("loader"):
                secure = ld.get("secure")
                os_el.remove(ld)
                if secure == "yes":     # keep the Secure Boot request; libvirt picks the matching firmware
                    os_el.insert(1, ET.Element("loader", {"secure": "yes"}))
            if nv is not None:
                nv.attrib.pop("template", None)
                nv.attrib.pop("templateFormat", None)
            if root.find("os").get("firmware") is None:
                root.find("os").set("firmware", "efi")

    # disks and CD/DVD drives
    disk_plan = plan.get("disks") or {}
    cd_plan = plan.get("cdroms") or {}
    for d in list(devices.findall("disk")):
        kind = d.get("device", "disk")
        tgt = d.find("target")
        dev = tgt.get("dev") if tgt is not None else ""
        if kind == "cdrom":
            path = cd_plan.get(dev)
            d.set("type", "block" if path and path.startswith("/dev/") else "file")
            for tag in ("source", "backingStore"):
                for el in d.findall(tag):
                    d.remove(el)
            if path:
                drv = d.find("driver")
                d.insert(list(d).index(drv) + 1 if drv is not None else 0,
                         ET.Element("source", {"dev": path} if path.startswith("/dev/") else {"file": path}))
            elif tgt is not None:
                tgt.attrib.pop("tray", None)
            continue
        if kind != "disk":
            raise MigrationError(f"{kind} device {dev} cannot be moved to another host")
        if d.get("type") not in ("file", "block", "volume"):
            raise MigrationError(f"disk {dev} is a {d.get('type')} disk; only disks in a datastore can be moved")
        new = disk_plan.get(dev)
        if new is None:
            if lenient:
                devices.remove(d)
                dropped.append(dev)
                continue
            raise MigrationError(f"no target given for disk {dev}")
        d.set("type", "block" if new["block"] else "file")
        for tag in ("source", "backingStore"):
            for el in d.findall(tag):
                d.remove(el)
        drv = d.find("driver")
        if drv is None:
            drv = ET.Element("driver", {"name": "qemu"})
            d.insert(0, drv)
        drv.set("type", new["format"])
        if new["block"] and drv.get("io") == "threads" and drv.get("cache") == "none":
            drv.set("io", "native")
        d.insert(list(d).index(drv) + 1, ET.Element("source", {"dev": new["path"]} if new["block"]
                                                    else {"file": new["path"]}))

    # network adapters
    ifaces = devices.findall("interface")
    nic_plan = plan.get("nics")
    if nic_plan is not None and len(nic_plan) != len(ifaces):
        raise MigrationError(f"the VM has {len(ifaces)} network adapter(s), {len(nic_plan)} network(s) given")
    macs = plan.get("macs")
    for i, iface in enumerate(ifaces):
        if iface.get("type") not in ("network", "bridge"):
            raise MigrationError(f"network adapter {i + 1} is of type {iface.get('type')}, which cannot be moved")
        if nic_plan is not None:
            n = nic_plan[i]
            iface.set("type", n["type"])
            for el in iface.findall("source"):
                iface.remove(el)
            mac = iface.find("mac")
            iface.insert(list(iface).index(mac) + 1 if mac is not None else 0,
                         ET.Element("source", {"network": n["source"]} if n["type"] == "network"
                                    else {"bridge": n["source"]}))
        t = iface.find("target")       # vnetN belongs to the source host
        if t is not None and (t.get("dev") or "").startswith(("vnet", "macvtap", "tap")):
            iface.remove(t)
        if macs is not None:
            m = iface.find("mac")
            if i < len(macs) and macs[i]:
                if m is None:
                    m = ET.Element("mac")
                    iface.insert(0, m)
                m.set("address", macs[i])
            elif m is not None:
                iface.remove(m)

    # passed-through devices
    hd_plan = plan.get("hostdevs") or {}
    for el in list(devices.findall("hostdev")):
        h = domxml._parse_hostdev(el)
        new = hd_plan.get(h["id"]) if h else None
        if not new:
            devices.remove(el)
            continue
        src = el.find("source")
        if new["type"] == "pci":
            a = src.find("address")
            for k, val in _pci_attrs(new["address"]).items():
                a.set(k, val)
        else:
            src.find("vendor").set("id", f"0x{new['vendor']}")
            src.find("product").set("id", f"0x{new['product']}")
            for tag in ("address",):          # the USB bus/device number of the source host
                for x in src.findall(tag):
                    src.remove(x)
        for r in el.findall("rom"):
            if not new.get("rom_path"):
                el.remove(r)
            else:
                r.set("file", new["rom_path"])

    # serial ports that write to a file in a datastore of the source host
    for tag in ("serial", "console"):
        for el in list(devices.findall(tag)):
            if el.get("type") != "file":
                continue
            src = el.find("source")
            path = src.get("path") if src is not None else None
            if plan.get("serial_dir") and path:
                src.set("path", posixpath.join(plan["serial_dir"], posixpath.basename(path)))
            else:
                devices.remove(el)
    if devices.find("filesystem") is not None:
        raise MigrationError("folders shared from the host (virtiofs) cannot be moved to another host")
    if plan.get("vnc_password"):
        for g in devices.findall("graphics"):
            if g.get("type") == "vnc":
                g.set("passwd", plan["vnc_password"])
                g.set("port", "-1")
                g.set("autoport", "yes")
    return dropped


def rewrite_domain_xml(xml: str, plan: dict) -> str:
    root = ET.fromstring(xml)
    rewrite_domain(root, plan)
    return domxml.tostring(root)


def rewrite_snapshot_xml(xml: str, plan: dict) -> str:
    """A snapshot definition of the source host with the VM definitions inside it adapted (REDEFINE)."""
    snap = ET.fromstring(xml)
    dropped: List[str] = []
    for tag in ("domain", "inactiveDomain"):
        el = snap.find(tag)
        if el is not None:
            dropped += rewrite_domain(el, plan, lenient=True)
    disks = snap.find("disks")
    if disks is not None:
        for d in list(disks.findall("disk")):
            if d.get("name") in dropped:
                disks.remove(d)
            else:
                for s in d.findall("source"):   # external snapshot files are not supported anyway
                    d.remove(s)
    return domxml.tostring(snap)


def snapshot_order(snaps: List[dict]) -> List[dict]:
    """Parents before children (REDEFINE needs the parent to exist)."""
    by_name = {s["name"]: s for s in snaps}
    out: List[dict] = []
    seen = set()

    def add(s, depth=0):
        if s["name"] in seen or depth > 1000:
            return
        p = s.get("parent")
        if p and p in by_name:
            add(by_name[p], depth + 1)
        seen.add(s["name"])
        out.append(s)
    for s in sorted(snaps, key=lambda x: (x.get("created") or 0, x["name"])):
        add(s)
    return out


def interface_macs(xml: str) -> List[Optional[str]]:
    root = ET.fromstring(xml)
    out = []
    for i in root.findall("devices/interface"):
        m = i.find("mac")
        out.append(m.get("address") if m is not None else None)
    return out


def default_nvram_path(name: str) -> str:
    return f"{NVRAM_DIR}/{name}_VARS.fd"


def migrate_params(dest_xml: str, persist_xml: str, mem_port: int, nbd_port: int, disks: List[str],
                   bandwidth_mib: int = 0) -> Tuple[dict, int]:
    """libvirt migrate3 parameters and flags of a live migration through the tunnel."""
    params = {PARAM_DEST_XML: dest_xml, PARAM_PERSIST_XML: persist_xml,
              PARAM_URI: f"tcp://127.0.0.1:{mem_port}", PARAM_LISTEN_ADDRESS: "127.0.0.1",
              PARAM_DISKS_URI: f"tcp://127.0.0.1:{nbd_port}"}
    if disks:
        params[PARAM_MIGRATE_DISKS] = list(disks)
    if bandwidth_mib:
        params[PARAM_BANDWIDTH] = int(bandwidth_mib)
    flags = (MIGRATE_LIVE | MIGRATE_PERSIST_DEST | MIGRATE_UNDEFINE_SOURCE | MIGRATE_ABORT_ON_ERROR |
             MIGRATE_AUTO_CONVERGE | (MIGRATE_NON_SHARED_DISK if disks else 0))
    return params, flags


# ---------------------------------------------------------------------------------------------------------------
# Ports and tickets
# ---------------------------------------------------------------------------------------------------------------
def port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def free_ports(n: int, avoid: Tuple[int, ...] = ()) -> List[int]:
    ports = list(range(PORT_RANGE[0], PORT_RANGE[1] + 1))
    random.shuffle(ports)
    out = [p for p in ports if p not in avoid and port_free(p)][:n]
    if len(out) < n:
        raise MigrationError("no free migration port (49152-49215) on this host")
    return out


def new_ticket() -> str:
    return secrets.token_urlsafe(32)


def thumbprint(der: bytes) -> str:
    return ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())


# ---------------------------------------------------------------------------------------------------------------
# Tunnel: source side (blocking, threads)
# ---------------------------------------------------------------------------------------------------------------
class Tunnel:
    """Opens byte streams to the target host: an HTTPS request upgraded to a raw tunnel (one per connection)."""

    def __init__(self, address: str, port: int, fingerprint: str, ticket: str, tls: bool = True,
                 timeout: float = 30):
        self.address, self.port, self.ticket, self.tls, self.timeout = address, port, ticket, tls, timeout
        self.fingerprint = (fingerprint or "").upper()

    def open(self, channel: str) -> Tuple[socket.socket, bytes]:
        raw = socket.create_connection((self.address, self.port), timeout=self.timeout)
        try:
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock = raw
            if self.tls:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE          # pinned by thumbprint below
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                sock = ctx.wrap_socket(raw, server_hostname=self.address)
                got = thumbprint(sock.getpeercert(binary_form=True) or b"")
                if got != self.fingerprint:
                    raise MigrationError(f"the certificate of the target host changed (thumbprint {got})")
            host = f"[{self.address}]" if ":" in self.address else self.address
            q = urllib.parse.urlencode({"ticket": self.ticket, "channel": channel})
            sock.sendall((f"GET /api/v1/migration/tunnel?{q} HTTP/1.1\r\nHost: {host}:{self.port}\r\n"
                          f"Connection: Upgrade\r\nUpgrade: {TUNNEL_UPGRADE}\r\n\r\n").encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    raise MigrationError("the target host closed the tunnel")
                buf += chunk
                if len(buf) > 65536:
                    raise MigrationError("bad answer from the target host")
            head, rest = buf.split(b"\r\n\r\n", 1)
            status = head.split(b"\r\n", 1)[0].decode("latin-1")
            if " 101 " not in status + " ":
                body = rest.decode("utf-8", "replace")[:300]
                raise MigrationError(f"the target host refused the tunnel: {status} {body}".strip())
            sock.settimeout(None)
            return sock, rest
        except BaseException:
            raw.close()
            raise


def _pump(src: socket.socket, dst: socket.socket, counter: Optional[list] = None) -> None:
    try:
        while True:
            data = src.recv(1024 * 1024)
            if not data:
                break
            dst.sendall(data)
            if counter is not None:
                counter[0] += len(data)
    except OSError:
        pass
    finally:
        for s, how in ((dst, socket.SHUT_WR), (src, socket.SHUT_RD)):
            try:
                s.shutdown(how)
            except OSError:
                pass


class Forwarder:
    """Listens on 127.0.0.1:<port> and forwards every connection through a new tunnel of one channel."""

    def __init__(self, tunnel: Tunnel, channel: str, port: int = 0):
        self.tunnel, self.channel = tunnel, channel
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.srv.bind(("127.0.0.1", port))
        except OSError:
            self.srv.close()
            raise MigrationError(f"port {port} is in use on the source host; start the migration again")
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]
        self.closed = False
        self.errors: List[str] = []
        self.bytes = [0]
        self._socks: List[socket.socket] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._accept, name=f"migrate-{channel}", daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        while not self.closed:
            try:
                local, _ = self.srv.accept()
            except OSError:
                break
            threading.Thread(target=self._serve, args=(local,), daemon=True).start()

    def _serve(self, local: socket.socket) -> None:
        try:
            remote, rest = self.tunnel.open(self.channel)
        except Exception as e:  # noqa: BLE001
            self.errors.append(str(e))
            local.close()
            return
        with self._lock:
            self._socks += [local, remote]
        try:
            if rest:
                local.sendall(rest)
            t = threading.Thread(target=_pump, args=(remote, local), daemon=True)
            t.start()
            _pump(local, remote, self.bytes)
            t.join()
        except OSError:
            pass
        finally:
            local.close()
            remote.close()

    def close(self) -> None:
        self.closed = True
        try:
            self.srv.close()
        except OSError:
            pass
        with self._lock:
            for s in self._socks:
                try:
                    s.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------------------------------------------
# Tunnel: target side (asyncio, inside the API server)
# ---------------------------------------------------------------------------------------------------------------
async def _apipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(1024 * 1024)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            if writer.can_write_eof():
                writer.write_eof()
            else:
                writer.close()
        except (OSError, RuntimeError):
            pass


async def serve_tunnel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, dest: Tuple[str, object]) -> None:
    """Connect to dest (("unix", path) or ("tcp", port) on 127.0.0.1), answer 101 and copy bytes both ways."""
    try:
        if dest[0] == "unix":
            r2, w2 = await asyncio.wait_for(asyncio.open_unix_connection(str(dest[1])), 15)
        else:
            r2, w2 = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", int(dest[1])), 15)
    except (OSError, asyncio.TimeoutError) as e:
        body = f'{{"error":{{"code":"unavailable","message":"tunnel endpoint not reachable: {type(e).__name__}"}}}}'
        writer.write((f"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                      f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n{body}").encode())
        await writer.drain()
        return
    writer.write(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: {TUNNEL_UPGRADE}\r\nConnection: Upgrade\r\n\r\n"
                 .encode())
    await writer.drain()
    try:
        await asyncio.gather(_apipe(reader, w2), _apipe(r2, writer))
    finally:
        try:
            w2.close()
        except (OSError, RuntimeError):
            pass


def libvirt_socket() -> str:
    for p in LIBVIRT_SOCKETS:
        if os.path.exists(p):
            return p
    return LIBVIRT_SOCKETS[-1]


# ---------------------------------------------------------------------------------------------------------------
# Hypervisor side (libvirt)
# ---------------------------------------------------------------------------------------------------------------
class Migrations:
    """Source and target operations; hv is the driver.Hypervisor, agent the lsxve-agent client."""

    def __init__(self, hv, agent):
        self.hv = hv
        self.agent = agent

    @property
    def lv(self):
        from . import driver
        return driver.libvirt

    # -- source ---------------------------------------------------------------------------------------------
    def package(self, uuid: str, mode: str) -> dict:
        """Everything the target needs to know about the VM (no disk data)."""
        lv = self.lv
        hv = self.hv
        dom = hv._dom(uuid)
        state = hv._state(dom)
        if not dom.isPersistent():
            raise MigrationError("only VMs registered on the host can be moved")
        inactive = hv._xml(dom, inactive=True)
        cfg = domxml.parse_domain(inactive)
        root = ET.fromstring(inactive)
        c = hv.conn()
        disks, cdroms = [], []
        for d in root.findall("devices/disk"):
            tgt = d.find("target")
            dev = tgt.get("dev") if tgt is not None else ""
            src = d.find("source")
            path = (src.get("file") or src.get("dev")) if src is not None else None
            drv = d.find("driver")
            if d.get("device") == "cdrom":
                iso, size = None, 0
                if path and not path.startswith("/dev/"):
                    try:
                        vol = c.storageVolLookupByPath(path)
                        if vol.storagePoolLookupByVolume().name() == "iso":
                            iso, size = vol.name(), vol.info()[1]
                    except lv.libvirtError:
                        pass
                cdroms.append({"target": dev, "path": path, "iso": iso, "size": size,
                               "host_drive": os.path.basename(path) if path and path.startswith("/dev/") else None})
                continue
            if d.get("device", "disk") != "disk":
                disks.append({"target": dev, "unsupported": f"{d.get('device')} device"})
                continue
            entry = {"target": dev, "bus": tgt.get("bus") if tgt is not None else "", "path": path,
                     "format": (drv.get("type") if drv is not None else "") or "raw",
                     "readonly": d.find("readonly") is not None, "shareable": d.find("shareable") is not None,
                     "datastore": None, "volume": None, "capacity": 0, "allocation": 0, "physical": 0,
                     "backing": None, "block": d.get("type") == "block"}
            if path:
                try:
                    vol = c.storageVolLookupByPath(path)
                    _, cap, alloc = vol.info()
                    vx = ET.fromstring(vol.XMLDesc(0))
                    phys = vx.findtext("physical")
                    entry.update(datastore=vol.storagePoolLookupByVolume().name(), volume=vol.name(),
                                 capacity=cap, allocation=alloc,
                                 physical=int(phys) if phys and phys.isdigit() else (cap if entry["block"] else alloc),
                                 backing=vx.findtext("backingStore/path"))
                except lv.libvirtError:
                    pass
            disks.append(entry)
        nics = [{"index": i, "mac": n["mac"], "type": n["type"], "source": n["source"], "model": n["model"]}
                for i, n in enumerate(cfg["nics"])]
        snaps = []
        current = None
        try:
            if dom.hasCurrentSnapshot(0):
                current = dom.snapshotCurrent(0).getName()
        except lv.libvirtError:
            pass
        for s in dom.listAllSnapshots(0):
            sx = s.getXMLDesc(getattr(lv, "VIR_DOMAIN_SNAPSHOT_XML_SECURE", 1))
            info = domxml.parse_snapshot(sx)
            snaps.append({**info, "xml": sx, "current": info["name"] == current})
        os_el = root.find("os")
        nvram = os_el.findtext("nvram") if os_el is not None else None
        loader = os_el.findtext("loader") if os_el is not None else None
        host_cpu = ""
        try:
            hc = ET.fromstring(c.getCapabilities()).find("host/cpu")
            if hc is not None:
                host_cpu = domxml.tostring(hc)
        except lv.libvirtError:
            pass
        pkg = {
            "version": PACKAGE_VERSION, "mode": mode, "uuid": dom.UUIDString(), "name": dom.name(), "state": state,
            "xml": inactive, "os_type": cfg["os_type"], "firmware": cfg["firmware"], "secure_boot": cfg["secure_boot"],
            "tpm": cfg["tpm"], "vcpus": cfg["vcpus"], "memory_mib": cfg["memory_mib"], "template": cfg["template"],
            "disks": disks, "cdroms": cdroms, "nics": nics, "hostdevs": hv._name_hostdevs(cfg["hostdevs"]),
            "snapshots": snapshot_order(snaps), "nvram_path": nvram or None, "loader": loader or None,
            "host_cpu": host_cpu, "host_uuid": hv.capabilities().get("host_uuid"),
            "autostart": bool(dom.autostart()), "blockers": {"cold": [], "live": []},
        }
        if state == "running":
            flags = lv.VIR_DOMAIN_XML_SECURE | getattr(lv, "VIR_DOMAIN_XML_MIGRATABLE", 8)
            pkg["live_xml"] = dom.XMLDesc(flags)
            pkg["persist_xml"] = dom.XMLDesc(flags | lv.VIR_DOMAIN_XML_INACTIVE)
        pkg["blockers"] = blockers(pkg)
        return pkg

    def state_of(self, pkg: dict, with_tpm: bool) -> dict:
        """UEFI NVRAM (and TPM state for a cold migration) of the VM, base64."""
        if not pkg.get("nvram_path") and not (with_tpm and pkg.get("tpm")):
            return {"nvram": None, "tpm": None}
        return self.agent.call("migration.read_state", timeout=120, uuid=pkg["uuid"],
                               nvram_path=pkg.get("nvram_path"), tpm=bool(with_tpm and pkg.get("tpm")))

    def migrate_live(self, uuid: str, target: dict, ticket: str, mem_port: int, nbd_port: int, dest_xml: str,
                     persist_xml: str, disks: List[str], bandwidth_mib: int,
                     progress: Callable[[int, str], None], tls: bool = True) -> dict:
        """Run the live migration on the source host (blocking)."""
        lv = self.lv
        hv = self.hv
        dom = hv._dom(uuid)
        if hv._state(dom) != "running":
            raise MigrationError("the VM is not running")
        name = dom.name()
        cfg = domxml.parse_domain(hv._xml(dom, inactive=True))
        old_paths = [d["path"] for d in cfg["disks"] if d["path"] and not d["readonly"]]
        root = ET.fromstring(hv._xml(dom, inactive=True))
        nvram = root.findtext("os/nvram")
        tunnel = Tunnel(target["address"], int(target.get("port") or 443), target.get("thumbprint") or "", ticket, tls)
        fwd: List[Forwarder] = []
        try:
            fwd.append(Forwarder(tunnel, "mem", mem_port))
            fwd.append(Forwarder(tunnel, "nbd", nbd_port))
            rpc = Forwarder(tunnel, "rpc", 0)
            fwd.append(rpc)
            progress(5, "Connecting to the target host")
            try:
                dconn = lv.open(f"qemu+tcp://127.0.0.1:{rpc.port}/system")
            except lv.libvirtError as e:
                raise MigrationError(f"cannot reach the hypervisor of the target host: "
                                     f"{e.get_error_message() or e}; {'; '.join(rpc.errors)}".rstrip("; "))
            params, flags = migrate_params(dest_xml, persist_xml, mem_port, nbd_port, disks, bandwidth_mib)
            holder: dict = {}

            def run():
                try:
                    holder["dom"] = dom.migrate3(dconn, params, flags)
                except Exception as e:  # noqa: BLE001
                    holder["err"] = e
            th = threading.Thread(target=run, name="migrate3", daemon=True)
            th.start()
            started = time.time()
            while th.is_alive():
                th.join(2)
                try:
                    js = dom.jobStats(0)
                except Exception:  # noqa: BLE001 - job finished or domain gone
                    continue
                total = js.get("data_total") or 0
                done = js.get("data_processed") or 0
                dtotal, ddone = js.get("disk_total") or 0, js.get("disk_processed") or 0
                mtotal, mdone = js.get("memory_total") or 0, js.get("memory_processed") or 0
                if dtotal and ddone < dtotal:
                    pct = 10 + int(60 * ddone / dtotal)
                    msg = f"Copying disks: {ddone >> 20} of {dtotal >> 20} MiB"
                elif mtotal:
                    pct = 70 + min(25, int(25 * mdone / max(1, mtotal)))
                    rem = js.get("memory_remaining") or 0
                    msg = f"Copying memory: {mdone >> 20} MiB sent, {rem >> 20} MiB remaining"
                else:
                    pct = 10 + (int(80 * done / total) if total else 0)
                    msg = f"Migrating: {done >> 20} of {total >> 20} MiB"
                progress(min(95, pct), msg + f" ({int(time.time() - started)} s)")
            try:
                dconn.close()
            except Exception:  # noqa: BLE001
                pass
            if "err" in holder:
                e = holder["err"]
                msg = e.get_error_message() if hasattr(e, "get_error_message") else str(e)
                extra = "; ".join(sorted(set(sum((f.errors for f in fwd), []))))
                raise MigrationError(f"live migration failed: {msg}" + (f" ({extra})" if extra else ""))
        finally:
            for f in fwd:
                f.close()
        # the VM runs on the target now; remove what it left here
        progress(97, "Removing the disks on the source host")
        removed, kept = [], []
        c = hv.conn()
        in_use = hv._paths_in_use()
        for p in old_paths:
            if p in in_use:
                kept.append(p)
                continue
            try:
                c.storageVolLookupByPath(p).delete(0)
                removed.append(p)
            except lv.libvirtError:
                kept.append(p)
        try:
            self.agent.call("migration.remove_state", timeout=60, uuid=uuid,
                            nvram_path=nvram if nvram and nvram.startswith(NVRAM_DIR + "/") else None, tpm=True)
        except Exception:  # noqa: BLE001 - leftovers only
            pass
        return {"message": f"{name} moved while running", "removed_disks": removed, "kept_disks": kept}

    def abort_job(self, uuid: str) -> dict:
        dom = self.hv._dom(uuid)
        dom.abortJob()
        return {"message": "Migration cancelled"}

    # -- target ---------------------------------------------------------------------------------------------
    def check_cpu(self, host_cpu_xml: str) -> Optional[str]:
        """Why a VM with the host CPU model of the source cannot run here, or None."""
        lv = self.lv
        if not host_cpu_xml:
            return None
        try:
            r = self.hv.conn().compareCPU(host_cpu_xml, 0)
        except lv.libvirtError as e:
            return f"the CPUs of the two hosts cannot be compared ({e.get_error_message()})"
        if r == getattr(lv, "VIR_CPU_COMPARE_INCOMPATIBLE", 0):
            return ("the CPU of the target host lacks features of the source host's CPU, which the running guest "
                    "uses; move the VM powered off instead")
        return None

    def create_disk(self, datastore: str, name: str, capacity: int, fmt: str) -> dict:
        """An empty disk of the given size for a live migration (libvirt copies the data into it)."""
        lv = self.lv
        pool = self.hv._pool(datastore)
        if not pool.isActive():
            raise MigrationError(f"datastore {datastore} is not active")
        block = self.hv._pool_is_block(pool)
        fmt = "raw" if block else (fmt if fmt in ("qcow2", "raw") else "qcow2")
        vname = name if block else name + (".qcow2" if fmt == "qcow2" else ".img")
        try:
            pool.storageVolLookupByName(vname)
            raise MigrationError(f"a disk named {vname} already exists in datastore {datastore}")
        except lv.libvirtError:
            pass
        flags = lv.VIR_STORAGE_VOL_CREATE_PREALLOC_METADATA if fmt == "qcow2" else 0
        vol = pool.createXML(domxml.build_volume(vname, int(capacity), "" if block else fmt, False), flags)
        return {"datastore": datastore, "volume": vname, "path": vol.path(), "block": block, "format": fmt}

    def delete_volume_path(self, path: str) -> None:
        lv = self.lv
        try:
            self.hv.conn().storageVolLookupByPath(path).delete(0)
        except lv.libvirtError:
            pass

    def define(self, xml: str, snapshots: List[dict], snap_plan: dict) -> Tuple[str, List[str]]:
        """Define the arrived VM and its snapshot tree; returns (uuid, notes)."""
        lv = self.lv
        c = self.hv.conn()
        dom = c.defineXMLFlags(xml, getattr(lv, "VIR_DOMAIN_DEFINE_VALIDATE", 1))
        notes: List[str] = []
        if snapshots:
            uuid = dom.UUIDString()
            macs = interface_macs(self.hv._xml(dom, inactive=True))
            plan = {**snap_plan, "uuid": uuid, "macs": macs}
            redefine = getattr(lv, "VIR_DOMAIN_SNAPSHOT_CREATE_REDEFINE", 1)
            current_flag = getattr(lv, "VIR_DOMAIN_SNAPSHOT_CREATE_CURRENT", 2)
            for s in snapshot_order(snapshots):
                try:
                    dom.snapshotCreateXML(rewrite_snapshot_xml(s["xml"], plan),
                                          redefine | (current_flag if s.get("current") else 0))
                except (lv.libvirtError, MigrationError, ET.ParseError) as e:
                    msg = e.get_error_message() if hasattr(e, "get_error_message") else str(e)
                    notes.append(f"snapshot {s['name']} could not be restored: {msg}")
        return dom.UUIDString(), notes

    def find(self, uuid: str):
        return self.hv._dom(uuid)


def blockers(pkg: dict) -> Dict[str, List[str]]:
    """Why the VM of a package cannot be moved, for each mode."""
    cold: List[str] = []
    live: List[str] = []
    for d in pkg.get("disks") or []:
        if d.get("unsupported"):
            cold.append(f"disk {d['target']} is a {d['unsupported']}")
        elif not d.get("datastore"):
            cold.append(f"disk {d['target']} is not in a datastore")
        elif d.get("backing"):
            cold.append(f"disk {d['target']} uses a backing file")
        if d.get("shareable"):
            cold.append(f"disk {d['target']} is shared with other VMs")
    if not [d for d in pkg.get("disks") or [] if d.get("datastore")]:
        cold.append("the VM has no virtual disk to move")
    if pkg.get("template"):
        live.append("templates are never running")
    live += cold
    if pkg.get("state") != "running":
        live.append("the VM is not running")
    if pkg.get("hostdevs"):
        live.append("the VM uses PCI or USB devices of its host, which cannot move while it runs")
    if pkg.get("snapshots"):
        live.append(f"the VM has {len(pkg['snapshots'])} snapshot(s); libvirt cannot move them with a running VM "
                    "(move it powered off, or delete the snapshots)")
    for cd in pkg.get("cdroms") or []:
        if cd.get("host_drive"):
            live.append(f"CD/DVD drive {cd['target']} uses the host drive {cd['host_drive']}; eject it first")
    return {"cold": cold, "live": live}
