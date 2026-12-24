# SPDX-License-Identifier: GPL-2.0-only
"""Backups to LSX-BS backup servers: servers, backup and restore of VMs and LXC containers, backup jobs.

What is backed up and how the guest is held still is decided here; the data is moved by worker processes of
lsxve-agent (backup/jobs.py) straight between the disks and the backup server.

* running VM: libvirt pull backup. QEMU freezes a point in time of all disks (with the guest agent: with flushed file
  systems) and hands it out over NBD on 127.0.0.1 while the VM goes on; blocks the VM overwrites meanwhile are kept in
  a scratch file.
* powered-off VM and template: the disk images are read with qemu-nbd.
* container: frozen (or shut down) while its files are read.
"""
from __future__ import annotations

import base64
import concurrent.futures
import json
import os
import threading
import time
import uuid as uuidlib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .. import __version__
from ..agent.client import AgentError
from ..backup import protocol as lbtp
from ..common import log, schedule, validate as v
from ..ct import lxc
from ..host import hardware, vbios
from ..hv import domxml, migration as mig
from .httpd import HTTPError

LOG = log.get("lsxve.backups")

KEEP = ("last", "hourly", "daily", "weekly", "monthly", "yearly")
CONFIG = "config"                                          # blob with the definition of the guest
MAX_CONFIG = 48 * 1024 * 1024
BUSY_WAIT = 600                                            # seconds a job waits for another task on the guest
STATUS_TIMEOUT = 5


def keep_rules(k, field: str = "keep") -> dict:
    if k is None:
        return {}
    if not isinstance(k, dict):
        raise v.ValidationError(field, "must be an object")
    out = {r: v.integer(k.get(r) or 0, f"{field}.{r}", 0, 10000) for r in KEEP}
    return {r: n for r, n in out.items() if n}


def options(o) -> dict:
    """Options of one backup run, by hand or of a job."""
    o = o if isinstance(o, dict) else {}
    return {"ct_mode": v.choice(o.get("ct_mode", "suspend"), "ct_mode", ("suspend", "stop")),
            "quiesce": v.boolean(o.get("quiesce", True), "quiesce"),
            "limit_mib": v.integer(o.get("limit_mib") or 0, "limit_mib", 0, 100000),
            "keep": keep_rules(o.get("keep"))}


def backup_xml(disks: List[dict], port: int, scratch: Dict[str, str]) -> str:
    """libvirt <domainbackup>: ``disks`` are handed out, everything else is left alone."""
    root = ET.Element("domainbackup", {"mode": "pull"})
    ET.SubElement(root, "server", {"transport": "tcp", "name": "127.0.0.1", "port": str(port)})
    ds = ET.SubElement(root, "disks")
    for d in disks:
        if d["target"] not in scratch:
            ET.SubElement(ds, "disk", {"name": d["target"], "backup": "no"})
            continue
        e = ET.SubElement(ds, "disk", {"name": d["target"], "backup": "yes", "type": "file", "exportname": d["target"]})
        ET.SubElement(e, "scratch", {"file": scratch[d["target"]]})
    return ET.tostring(root, encoding="unicode")


def why_not(pkg: dict) -> Optional[str]:
    """Why this VM cannot be backed up."""
    for d in pkg["disks"]:
        if d.get("unsupported"):
            return f"disk {d['target']} is a {d['unsupported']}"
        if d.get("shareable"):
            return f"disk {d['target']} is shared with other VMs"
        if not d.get("datastore") and not d.get("readonly"):
            return f"disk {d['target']} is not in a datastore"
    if not [d for d in pkg["disks"] if d.get("datastore")]:
        return "the VM has no virtual disk"
    if pkg["state"] not in ("running", "paused", "shutoff", "crashed"):
        return f"the VM is {pkg['state']}; resume it or power it off first"
    return None


def set_name(xml: str, name: str) -> str:
    root = ET.fromstring(xml)
    el = root.find("name")
    if el is None:
        el = ET.Element("name")
        root.insert(0, el)
    el.text = name
    return domxml.tostring(root)


def without_passwords(xml: str) -> str:
    """The VNC password stays on this host; a restored VM gets a new one."""
    root = ET.fromstring(xml)
    for g in root.findall("devices/graphics"):
        g.attrib.pop("passwd", None)
    return domxml.tostring(root)


def ct_id(host_uuid: str, name: str) -> str:
    return f"{host_uuid[:8].lower()}-{name}"


class BackupManager:
    def __init__(self, ctx):
        self.ctx = ctx
        self.m = mig.Migrations(ctx.hv, ctx.agent)
        self.running: Dict[str, dict] = {}                 # task id -> {"job": agent job, "cancel": bool, ...}
        self.jobs_running: Dict[int, dict] = {}
        self._lock = threading.Lock()
        ctx.db.execute("UPDATE backup_jobs SET last_state='error', last_message='Interrupted by a service restart' "
                       "WHERE last_state='running'")

    # ------------------------------------------------------------------ servers
    def server(self, sid) -> dict:
        r = self.ctx.db.one("SELECT * FROM backup_servers WHERE id=?", (v.integer(sid, "server", 1, 2 ** 53),))
        if not r:
            raise HTTPError(404, "no such backup server", "not_found")
        return r

    @staticmethod
    def public(s: dict) -> dict:
        return {**{k: s[k] for k in ("id", "name", "address", "port", "token", "datastore", "created")},
                "fingerprint": lbtp.fingerprint_text(s["fingerprint"])}

    def spec(self, s: dict) -> dict:
        return {**{k: s[k] for k in ("address", "port", "fingerprint", "token", "secret", "datastore")},
                "client": f"LSX-VE {__version__} {hardware.hostname()}"[:100]}

    def connect(self, s: dict, timeout: float = 60) -> lbtp.Client:
        p = self.spec(s)
        return lbtp.Client(p["address"], p["port"], p["fingerprint"], p["token"], p["secret"], p["client"],
                           timeout=timeout, connect_timeout=min(timeout, 10))

    def status(self, s: dict) -> dict:
        try:
            with self.connect(s, STATUS_TIMEOUT) as c:
                return {"online": True, "server": c.info.get("server", ""), "hostname": c.info.get("hostname", ""),
                        **{k: x for k, x in c.call("status", datastore=s["datastore"]).items() if k != "name"}}
        except lbtp.LbtpError as e:
            return {"online": False, "error": e.message}

    def servers(self) -> List[dict]:
        rows = self.ctx.db.all("SELECT * FROM backup_servers ORDER BY name")
        if not rows:
            return []
        with concurrent.futures.ThreadPoolExecutor(min(8, len(rows))) as pool:
            return [{**self.public(s), **st} for s, st in zip(rows, pool.map(self.status, rows))]

    def save_server(self, b: dict, sid: Optional[int] = None) -> dict:
        """Add a server by its connection key, or change its name or key. The connection is tried first."""
        old = self.server(sid) if sid else None
        name = v.name(b.get("name", old["name"] if old else None), "name")
        if b.get("key") or not old:
            key = v.string(b.get("key"), "key", 20, 2000).strip()
            try:
                new = lbtp.parse_uri(key)
            except lbtp.LbtpError as e:
                raise v.ValidationError("key", e.message)
            new["address"] = v.host_or_ip(new["address"], "key")
        else:
            new = {k: old[k] for k in ("address", "port", "fingerprint", "token", "secret", "datastore")}
        if self.ctx.db.one("SELECT id FROM backup_servers WHERE name=? AND id<>?", (name, sid or 0)):
            raise v.ValidationError("name", f"a backup server named {name} already exists")
        st = self.status({**new, "name": name})
        if not st["online"]:
            raise v.ValidationError("key", st["error"])
        cols = ("name", "address", "port", "fingerprint", "token", "secret", "datastore")
        vals = [{**new, "name": name}[k] for k in cols]
        if old:
            self.ctx.db.execute(f"UPDATE backup_servers SET {', '.join(k + '=?' for k in cols)} WHERE id=?", (*vals, sid))
        else:
            sid = int(self.ctx.db.execute(f"INSERT INTO backup_servers({', '.join(cols)}, created) VALUES(?,?,?,?,?,?,?,?)",
                                          (*vals, time.time())).lastrowid)
        return {**self.public(self.server(sid)), **st}

    def delete_server(self, sid: int) -> dict:
        s = self.server(sid)
        used = self.ctx.db.all("SELECT name FROM backup_jobs WHERE server_id=?", (s["id"],))
        if used:
            raise HTTPError(409, f"{s['name']} is used by the backup job(s) {', '.join(x['name'] for x in used)}", "conflict")
        if any(r["server"] == s["id"] for r in list(self.running.values())):
            raise HTTPError(409, f"a backup or restore with {s['name']} is running", "conflict")
        self.ctx.db.execute("DELETE FROM backup_servers WHERE id=?", (s["id"],))
        return s

    # ------------------------------------------------------------------ backups on a server
    def groups(self, s: dict) -> List[dict]:
        """Every backup on the server's datastore that the access token may see, newest first."""
        with self.connect(s) as c:
            out = []
            for g in c.call("groups", datastore=s["datastore"])["groups"]:
                snaps = c.call("snapshots", datastore=s["datastore"], type=g["type"], id=g["id"])["snapshots"]
                name = next((x["meta"].get("name") for x in snaps if x.get("meta", {}).get("name")), g["id"])
                out.append({**g, "name": name, "snapshots": snaps})
            return sorted(out, key=lambda g: (g["type"], str(g["name"]).lower()))

    def of_guest(self, btype: str, bid: str) -> List[dict]:
        """Backups of one VM or container on all servers."""
        def one(s: dict) -> dict:
            r = {"server": s["id"], "server_name": s["name"], "snapshots": [], "error": ""}
            try:
                with self.connect(s, 15) as c:
                    if any(g["type"] == btype and g["id"] == bid for g in c.call("groups", datastore=s["datastore"])["groups"]):
                        r["snapshots"] = c.call("snapshots", datastore=s["datastore"], type=btype, id=bid)["snapshots"]
            except lbtp.LbtpError as e:
                r["error"] = e.message
            return r
        rows = self.ctx.db.all("SELECT * FROM backup_servers ORDER BY name")
        if not rows:
            return []
        with concurrent.futures.ThreadPoolExecutor(min(8, len(rows))) as pool:
            return list(pool.map(one, rows))

    def config(self, s: dict, btype: str, bid: str, when: str) -> dict:
        """The definition stored in a backup (not checked: restore does that)."""
        with self.connect(s) as c:
            r = lbtp.BackupReader(c, s["datastore"], btype, bid, when)
            raw = r.blob(CONFIG)
            sizes = {f["name"]: f["size"] for f in r.manifest["files"]}
        try:
            cfg = json.loads(bytes(raw)) if len(raw) <= MAX_CONFIG else None
        except ValueError:
            cfg = None
        if not isinstance(cfg, dict) or cfg.get("version") != 1:
            raise HTTPError(409, "this backup was not made by this version of LSX-VE", "conflict")
        cfg["sizes"] = sizes
        return cfg

    def describe(self, s: dict, btype: str, bid: str, when: str) -> dict:
        """What the restore dialog shows."""
        cfg = self.config(s, btype, bid, when)
        if btype == "ct":
            c = cfg.get("container") or {}
            return {"type": "ct", **{k: c.get(k) for k in ("name", "os", "memory_mib", "cpus", "bridge", "disk_gib", "unprivileged",
                                                           "ipv4", "mounts")},
                    "exists": c.get("name") in self._ct_names(), "size": cfg["sizes"].get("rootfs", 0)}
        p = cfg.get("package") or {}
        have = {x["uuid"].lower(): x["name"] for x in self.ctx.hv.list_vms()}
        return {"type": "vm", **{k: p.get(k) for k in ("name", "uuid", "vcpus", "memory_mib", "firmware", "tpm", "os_type")},
                "disks": [{"target": d.get("target"), "capacity": d.get("capacity"), "format": d.get("format"),
                           "datastore": d.get("datastore")} for d in p.get("disks") or [] if f"disk-{d.get('target')}" in cfg["sizes"]],
                "nics": [{"type": n.get("type"), "source": n.get("source"), "mac": n.get("mac")} for n in p.get("nics") or []],
                "exists": have.get(str(p.get("uuid", "")).lower())}

    def _ct_names(self) -> set:
        try:
            return {c["name"] for c in self.ctx.agent.call("ct.list", timeout=60)}
        except AgentError:
            return set()

    # ------------------------------------------------------------------ data transfer
    def _begin(self, tc, s: dict, **info) -> None:
        self.running[tc.id] = {"task": tc.id, "job": None, "cancel": False, "server": s["id"], **info}

    def _check(self, tc) -> None:
        if self.running.get(tc.id, {}).get("cancel"):
            raise RuntimeError("Cancelled")

    def _transfer(self, tc, op: str, lo: int, hi: int, **args) -> dict:
        """Start a transfer in lsxve-agent and follow it to its end."""
        self._check(tc)
        agent = self.ctx.agent
        jid = agent.call(op, timeout=120, **args)["id"]
        run = self.running[tc.id]
        run["job"] = jid
        lost = 0.0
        try:
            while True:
                try:
                    st = agent.call("backup.poll", timeout=30, id=jid)
                    lost = 0.0
                except AgentError as e:
                    if e.kind not in ("unavailable", "timeout"):
                        raise RuntimeError(e.message)
                    lost = lost or time.monotonic()
                    if time.monotonic() - lost > 60:
                        raise
                    time.sleep(2)
                    continue
                if st["state"] == "done":
                    return st["result"]
                if st["state"] == "failed":
                    raise RuntimeError(st["error"])
                total, done = st.get("total") or 0, st.get("done") or 0
                msg = st.get("message", "")
                if total:
                    msg += f": {done / 1024 ** 3:.1f} of {total / 1024 ** 3:.1f} GiB"
                elif done:
                    msg += f": {done / 1024 ** 3:.1f} GiB"
                tc.progress(lo + int((hi - lo) * min(1.0, done / total)) if total else lo, msg)
                time.sleep(1)
        finally:
            run["job"] = None

    def cancel(self, task_id: str) -> dict:
        r = self.running.get(task_id)
        if r is None:
            raise HTTPError(404, "this backup or restore is not running any more", "not_found")
        r["cancel"] = True
        if r["job"]:
            self.ctx.agent.call("backup.cancel", timeout=30, id=r["job"])
        return {"message": "Cancelling"}

    def active(self) -> List[dict]:
        return [{k: r.get(k) for k in ("task", "kind", "type", "id", "name", "server")} for r in list(self.running.values())]

    def _finish_backup(self, tc, s: dict, btype: str, bid: str, name: str, opts: dict, res: dict, notes: List[str]) -> dict:
        """Apply the retention rules and put the result into words."""
        if opts.get("keep"):
            tc.progress(98, "Removing old backups")
            try:
                with self.connect(s) as c:
                    plan = c.call("prune", datastore=s["datastore"], type=btype, id=bid, keep=opts["keep"])["plan"]
                gone = sum(1 for x in plan if not x["keep"])
                if gone:
                    notes.append(f"{gone} old backup(s) removed")
            except lbtp.LbtpError as e:
                notes.append(f"old backups were not removed: {e.message}")
        sent = (res.get("stats") or {}).get("sent")
        size = f"{res['size'] / 1024 ** 3:.1f} GiB" + (f", {sent / 1024 ** 2:.0f} MiB transferred" if isinstance(sent, (int, float)) else "")
        self.ctx.bus.broadcast("backup", {"type": btype, "id": bid})
        return {"time": res["time"], "size": res["size"], "stats": res.get("stats"), "notes": notes,
                "message": f"{name} backed up to {s['name']} ({size})" + (f" - {'; '.join(notes)}" if notes else "")}

    # ------------------------------------------------------------------ backup of a VM
    def _scratch(self, pkg: dict, disks: List[dict], tag: str) -> Dict[str, str]:
        """Scratch file of each disk: next to a disk file, for volumes in the emptiest directory datastore."""
        out, fallback = {}, None
        for d in disks:
            if d["block"]:
                if fallback is None:
                    best = (0, None)
                    for p in self.ctx.hv.list_pools():
                        if p.get("active") and p["name"] != "iso" and p.get("type") in ("dir", "netfs"):
                            best = max(best, (int(p.get("available") or 0), p["name"]), key=lambda x: x[0])
                    if not best[1]:
                        raise RuntimeError("a running VM with disks on LVM or iSCSI needs an active directory or NFS datastore "
                                           "for the blocks it changes during the backup; or power the VM off")
                    fallback = self.ctx.hv.pool_dir(best[1])
                base = fallback
            else:
                base = os.path.dirname(d["path"])
            out[d["target"]] = f"{base.rstrip('/')}/.lsxve-backup-{pkg['uuid'][:8]}-{tag}-{d['target']}"
        return out

    def start_vm(self, uuid: str, s: dict, opts: dict, user: str, comment: str = "", done: Optional[Callable] = None) -> dict:
        b = self.ctx.hv.vm_brief(uuid)
        return self._submit("vm.backup", f"Back up {b['name']} to {s['name']}", f"vm:{uuid}", b["name"], "vm", user, s,
                            {"kind": "backup", "type": "vm", "id": uuid, "name": b["name"]},
                            lambda tc: self._backup_vm(tc, uuid, s, opts, comment), done)

    def _submit(self, kind, desc, target, name, category, user, s, info, fn, done=None) -> dict:
        def run(tc):
            err = None
            self._begin(tc, s, **info)
            try:
                return fn(tc)
            except Exception as e:
                err = getattr(e, "message", None) or (e.get_error_message() if hasattr(e, "get_error_message") else str(e)) or repr(e)
                raise
            finally:
                self.running.pop(tc.id, None)
                if done:
                    done(err)
        return self.ctx.tasks.submit(kind, desc, run, user, target, name, category)

    def _backup_vm(self, tc, uuid: str, s: dict, opts: dict, comment: str) -> dict:
        lv = self.m.lv
        tc.progress(1, "Reading the configuration")
        pkg = self.m.package(uuid, "cold")
        why = why_not(pkg)
        if why:
            raise RuntimeError(why)
        live = pkg["state"] in ("running", "paused")
        notes: List[str] = []
        if pkg.get("snapshots"):
            notes.append("the VM's snapshots are not part of the backup")
        for k in ("live_xml", "persist_xml", "blockers", "host_cpu"):
            pkg.pop(k, None)
        pkg["snapshots"] = []
        pkg["xml"] = without_passwords(pkg["xml"])
        disks = [d for d in pkg["disks"] if d.get("datastore")]
        when = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        jobs = [{"name": d["target"], "path": d["path"], "format": d["format"]} for d in disks]
        dom = None
        mode = "powered off"
        try:
            if live:
                hot = [d for d in disks if not d["readonly"]]
                if hot:
                    port = mig.free_ports(1)[0]
                    xml = backup_xml(pkg["disks"], port, self._scratch(pkg, hot, when))
                    d0 = self.ctx.hv._dom(uuid)
                    frozen = False
                    if opts["quiesce"] and pkg["state"] == "running":
                        tc.progress(2, "Flushing the guest's file systems")
                        try:
                            d0.fsFreeze()
                            frozen = True
                        except lv.libvirtError as e:
                            LOG.info("%s: file systems not frozen: %s", pkg["name"], e)
                    try:
                        tc.progress(3, "Freezing a point in time of the disks")
                        d0.backupBegin(xml, None, 0)
                        dom = d0
                    finally:
                        if frozen:
                            try:
                                d0.fsThaw()
                            except lv.libvirtError as e:
                                LOG.error("%s: file systems could not be thawed: %s", pkg["name"], e)
                                notes.append(f"the guest's file systems could not be thawed: {e}")
                    mode = "live" if frozen else "live, not quiesced"
                    names = {d["target"] for d in hot}
                    jobs = [{"name": j["name"], "port": port} if j["name"] in names else j for j in jobs]
            state = self.m.state_of(pkg, True)
            cfg = {"version": 1, "package": pkg, "firmware_state": state}
            res = self._transfer(tc, "backup.start_disks", 5, 97, server=self.spec(s), disks=jobs, limit_mib=opts["limit_mib"],
                                 backup={"type": "vm", "id": uuid, "time": when, "meta": self._meta(pkg["name"], mode, comment, {
                                     "vcpus": pkg["vcpus"], "memory_mib": pkg["memory_mib"], "os": pkg["os_type"]}),
                                     "blobs": {CONFIG: base64.b64encode(json.dumps(cfg).encode()).decode()}})
        finally:
            if dom is not None:
                try:
                    dom.abortJob()                         # ends the pull backup and removes the scratch files
                except lv.libvirtError as e:
                    LOG.warning("%s: ending the backup job: %s", pkg["name"], e)
        return self._finish_backup(tc, s, "vm", uuid, pkg["name"], opts, res, notes)

    @staticmethod
    def _meta(name: str, mode: str, comment: str, details: dict) -> dict:
        return {"name": name, "host": hardware.hostname(), "mode": mode, "comment": comment, "details": details,
                "source": f"LSX-VE {__version__}"}

    # ------------------------------------------------------------------ backup of a container
    def ct_backup_id(self, name: str) -> str:
        """Containers have no UUID: the id is made of this host's UUID (settled once) and the name."""
        host = self.ctx.db.get_meta("backup_host_id")
        if not host:
            try:
                host = self.ctx.hv.capabilities().get("host_uuid")
            except Exception:  # noqa: BLE001 - containers do not need libvirt
                host = None
            if not host:
                try:
                    host = Path("/etc/machine-id").read_text().strip()
                except OSError:
                    host = uuidlib.uuid4().hex
            self.ctx.db.set_meta("backup_host_id", host)
        return ct_id(host, name)

    def start_ct(self, name: str, s: dict, opts: dict, user: str, comment: str = "", done: Optional[Callable] = None) -> dict:
        name = lxc.ct_name(name)
        return self._submit("ct.backup", f"Back up container {name} to {s['name']}", f"ct:{name}", name, "ct", user, s,
                            {"kind": "backup", "type": "ct", "id": self.ct_backup_id(name), "name": name},
                            lambda tc: self._backup_ct(tc, name, s, opts, comment), done)

    def _backup_ct(self, tc, name: str, s: dict, opts: dict, comment: str) -> dict:
        ct = self.ctx.agent.call("ct.get", timeout=60, name=name)
        for k in ("snapshot_list", "config", "ips", "pid", "cpu_ns", "memory_used", "rootfs", "unit"):
            ct.pop(k, None)
        notes = ["bind mounts are not part of the backup"] if ct.get("mounts") else []
        when = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        bid = self.ct_backup_id(name)
        mode = opts["ct_mode"] if ct["state"] == "running" else "powered off"
        try:
            res = self._transfer(tc, "backup.start_ct", 3, 97, name=name, server=self.spec(s), mode=opts["ct_mode"], limit_mib=opts["limit_mib"],
                                 backup={"type": "ct", "id": bid, "time": when, "meta": self._meta(name, mode, comment, {
                                     "cpus": ct.get("cpus"), "memory_mib": ct.get("memory_mib"), "os": ct.get("os")}),
                                     "blobs": {CONFIG: base64.b64encode(json.dumps({"version": 1, "container": ct}).encode()).decode()}})
        finally:
            self.ctx.bus.broadcast("ct", {"name": name, "change": "backup"})
        return self._finish_backup(tc, s, "ct", bid, name, opts, res, notes)

    # ------------------------------------------------------------------ restore of a VM
    def start_restore_vm(self, s: dict, bid: str, when: str, b: dict, user: str) -> dict:
        from .routes_migration import _nic_target, _package
        hv = self.ctx.hv
        cfg = self.config(s, "vm", bid, when)
        raw = cfg.get("package") if isinstance(cfg.get("package"), dict) else {}
        pkg = _package(raw)
        fs = cfg.get("firmware_state") if isinstance(cfg.get("firmware_state"), dict) else {}
        replace = v.boolean(b.get("replace", False), "replace")
        name = v.vm_name(b.get("name") or pkg["name"], "name")
        ds = v.name(v.require(b, "datastore"), "datastore")
        power_on = v.boolean(b.get("power_on", False), "power_on")
        nets = b.get("networks")
        if nets is None:
            nets = [{"type": n.get("type"), "source": n.get("source")} for n in raw.get("nics") or [] if isinstance(n, dict)]
        nets = v.list_of(nets, "networks", _nic_target, 16)
        if len(nets) != pkg["nic_count"]:
            raise v.ValidationError("networks", f"give one network for each of the {pkg['nic_count']} network adapter(s)")
        active = {n["name"] for n in hv.list_networks() if n["active"]}
        for i, n in enumerate(nets):
            if n["type"] == "network" and n["source"] not in active:
                raise v.ValidationError(f"networks[{i}].source", f"network {n['source']} does not exist or is not active")
        caps = hv.capabilities()
        for want, have, text in ((pkg["firmware"] == "uefi", "uefi", "UEFI firmware (OVMF)"),
                                 (pkg["secure_boot"], "secure_boot", "Secure Boot firmware"), (pkg["tpm"], "tpm", "virtual TPM (swtpm)")):
            if want and not caps[have]:
                raise HTTPError(409, f"this host has no {text}", "conflict")
        vms = {x["uuid"].lower(): x for x in hv.list_vms()}
        old = vms.get(pkg["uuid"])
        if replace:
            if not old:
                raise HTTPError(409, "the VM of this backup is not on this host any more: restore it as a new VM", "conflict")
            if old["state"] not in ("shutoff", "crashed"):
                raise HTTPError(409, f"power off {old['name']} before you replace it", "conflict")
        if any(x["name"] == name and not (replace and x is old) for x in vms.values()):
            raise v.ValidationError("name", f"a virtual machine named {name} already exists on this host")
        pool = next((p for p in hv.list_pools() if p["name"] == ds and p.get("active")), None)
        if not pool:
            raise v.ValidationError("datastore", f"datastore {ds} is not available")
        disks = [{**d, "capacity": int(cfg["sizes"][f"disk-{d['target']}"])} for d in pkg["disks"] if f"disk-{d['target']}" in cfg["sizes"]]
        if not disks:
            raise HTTPError(409, "the backup holds no disk", "conflict")
        need = sum(d["capacity"] if pool.get("type") not in ("dir", "netfs") else min(d["allocation"] or d["capacity"], d["capacity"])
                   for d in disks)
        if need > int(pool.get("available") or 0):
            raise HTTPError(409, f"not enough free space in datastore {ds}: about {need / 1024 ** 3:.0f} GiB needed, "
                                 f"{int(pool.get('available') or 0) / 1024 ** 3:.0f} GiB free", "conflict")
        if power_on:
            self.ctx.require_not_maintenance()
        # the VM gets its old identity back unless a VM with this UUID is here
        plan: dict = {"nics": nets, "vnc_password": domxml.vnc_password(), "cdroms": {}, "hostdevs": {}}
        uuid = pkg["uuid"] if replace or not old else str(uuidlib.uuid4())
        plan["uuid"] = uuid
        if uuid != pkg["uuid"]:
            plan["macs"] = [None] * pkg["nic_count"]
        for cd in raw.get("cdroms") or []:
            iso = cd.get("iso") if isinstance(cd, dict) else None
            if isinstance(iso, str) and iso and mig.RE_TARGET.match(str(cd.get("target"))):
                try:
                    plan["cdroms"][cd["target"]] = hv.iso_path(v.string(iso, "iso", 1, 200, v.RE_FILENAME))
                except Exception:  # noqa: BLE001 - not in this ISO library: the drive stays empty
                    pass
        notes: List[str] = []
        if pkg["hostdevs"]:
            if uuid == pkg["uuid"] and pkg["host_uuid"] and pkg["host_uuid"] == caps.get("host_uuid"):
                plan["hostdevs"] = self._own_devices(pkg["hostdevs"], pkg["uuid"], old["name"] if old else "", notes)
            else:
                notes.append("PCI and USB devices of the host were removed from the VM")
        if pkg["loader"] and not os.path.exists(pkg["loader"]):
            plan["drop_loader"] = True
        if pkg["nvram_path"]:
            plan["nvram"] = mig.default_nvram_path(name)
        try:
            plan["serial_dir"] = hv.pool_dir(ds)
        except Exception:  # noqa: BLE001
            plan["serial_dir"] = None
        xml = set_name(pkg["xml"], name)
        for d in pkg["disks"]:
            if not any(x["target"] == d["target"] for x in disks):
                xml = self._drop_disk(xml, d["target"])
                notes.append(f"disk {d['target']} was not in a datastore and is not part of the backup")
        job = {"uuid": uuid, "name": name, "datastore": ds, "disks": disks, "plan": plan, "xml": xml, "replace": bool(replace),
               "fs": fs, "power_on": power_on, "notes": notes, "copy": uuid != pkg["uuid"],
               "nvram": bool(pkg["nvram_path"]), "id": bid, "time": when, "user": user}
        return self._submit("vm.restore", f"Restore {name} from {s['name']}", f"vm:{uuid}", name, "vm", user, s,
                            {"kind": "restore", "type": "vm", "id": bid, "name": name}, lambda tc: self._restore_vm(tc, s, job))

    def _own_devices(self, wanted: List[dict], uuid: str, old_name: str, notes: List[str]) -> dict:
        """Passed-through devices of a VM that returns to its own host: kept if they are there and free."""
        out = {}
        try:
            have = self.ctx.hv.list_host_devices()
        except Exception:  # noqa: BLE001
            have = {"pci": [], "usb": []}
        free = {d["id"] for d in have["pci"] + have["usb"] if not [u for u in d["used_by"] if u != old_name]}
        for h in wanted:
            hid = h["id"]
            if hid not in free:
                notes.append(f"device {hid} is missing or used by another VM and was removed")
                continue
            kind, rest = hid.split(":", 1)
            dev = {"type": "pci", "address": rest} if kind == "pci" else dict(zip(("type", "vendor", "product"), ("usb", *rest.split(":"))))
            if h.get("rom"):
                try:
                    dev["rom_path"] = vbios.rom_path(vbios.check_name(h["rom"]))
                except v.ValidationError:
                    pass
            out[hid] = dev
        return out

    @staticmethod
    def _drop_disk(xml: str, target: str) -> str:
        root = ET.fromstring(xml)
        devs = root.find("devices")
        for d in list(devs.findall("disk")) if devs is not None else []:
            t = d.find("target")
            if t is not None and t.get("dev") == target and d.get("device", "disk") != "cdrom":
                devs.remove(d)
        return domxml.tostring(root)

    def _restore_vm(self, tc, s: dict, j: dict) -> dict:
        hv, m = self.ctx.hv, self.m
        created: List[dict] = []
        finished = False
        notes = list(j["notes"])
        try:
            tc.progress(1, "Creating the disks")
            slug = v.file_slug(j["name"])
            vols = {x["name"] for x in hv.list_volumes(j["datastore"])}
            for i, d in enumerate(j["disks"]):
                n, base = 0, f"{slug}_{i}"
                while any(x == base or x.startswith(base + ".") for x in vols):
                    n += 1
                    base = f"{slug}_{i}-{n}"
                vols.add(base)
                created.append(m.create_disk(j["datastore"], base, d["capacity"], d["format"]))
            plan = {**j["plan"], "disks": {d["target"]: {k: c[k] for k in ("path", "block", "format")} for d, c in zip(j["disks"], created)}}
            xml = mig.rewrite_domain_xml(j["xml"], plan)
            # libvirt checks the definition before hours of copying, and before an old VM is removed
            self._probe(j, plan)
            self._transfer(tc, "backup.start_disks", 3, 95, server=self.spec(s), restore=True,
                           backup={"type": "vm", "id": j["id"], "time": j["time"]},
                           disks=[{"name": d["target"], "path": c["path"], "format": c["format"]} for d, c in zip(j["disks"], created)])
            self._check(tc)
            tc.progress(96, "Registering the virtual machine")
            leftover: List[str] = []
            old = None
            if j["replace"]:
                old = m.package(j["uuid"], "cold")
                old_state = m.state_of(old, True)
                leftover = [d["path"] for d in old["disks"] if d.get("datastore") and not d["readonly"] and not d["shareable"]]
                hv.delete_vm(j["uuid"], False)             # refuses a VM that was powered on meanwhile
            try:
                uuid, more = m.define(xml, [], {})
            except Exception:
                if old:                                    # put the old VM back: its disks are untouched
                    m.define(old["xml"], [], {})
                    self._write_state(j["uuid"], old.get("nvram_path"), old_state, notes)
                raise
            finished = True
            notes += more
            self._write_state(uuid, j["plan"].get("nvram"), j["fs"], notes)
            used = hv._paths_in_use() if leftover else {}
            for p in leftover:
                if p not in used:
                    m.delete_volume_path(p)
            if j["copy"]:                                  # a copy next to the original must not start with the host
                try:
                    hv.set_autostart(uuid, False)
                except Exception as e:  # noqa: BLE001
                    notes.append(f"autostart could not be switched off: {e}")
            if j["power_on"]:
                tc.progress(99, "Powering on")
                self.ctx.require_not_maintenance()
                hv.power(uuid, "start")
            return {"uuid": uuid, "name": j["name"], "notes": notes,
                    "message": f"{j['name']} restored" + (f" ({'; '.join(notes)})" if notes else "")}
        finally:
            if not finished:
                for c in created:
                    m.delete_volume_path(c["path"])

    def _probe(self, j: dict, plan: dict) -> None:
        """Define the VM under a throw-away name and remove it again."""
        name = f"restore-check-{uuidlib.uuid4().hex[:8]}"
        p = {**plan, "uuid": str(uuidlib.uuid4()), "macs": [None] * len(plan["nics"]), "hostdevs": {}}
        if plan.get("nvram"):
            p["nvram"] = mig.default_nvram_path(name)      # never the file of the VM that is replaced
        uuid, _ = self.m.define(mig.rewrite_domain_xml(set_name(j["xml"], name), p), [], {})
        self.ctx.hv.delete_vm(uuid, False)

    def _write_state(self, uuid: str, nvram_path: Optional[str], fs: dict, notes: List[str]) -> None:
        nv, tpm = fs.get("nvram"), fs.get("tpm")
        if not (nvram_path and nv) and not tpm:
            return
        try:
            self.ctx.agent.call("migration.write_state", timeout=120, uuid=uuid, nvram_path=nvram_path if nv else None,
                                nvram=nv if nvram_path else None, tpm=tpm)
        except AgentError as e:
            notes.append(f"UEFI variables / TPM state could not be restored: {e.message}")

    # ------------------------------------------------------------------ restore of a container
    def start_restore_ct(self, s: dict, bid: str, when: str, b: dict, user: str) -> dict:
        cfg = self.config(s, "ct", bid, when)
        c = cfg.get("container") if isinstance(cfg.get("container"), dict) else {}
        name = lxc.ct_name(b.get("name") or c.get("name"))
        replace = v.boolean(b.get("replace", False), "replace")
        power_on = v.boolean(b.get("power_on", False), "power_on")
        new_id = v.boolean(b.get("new_identity", name != c.get("name")), "new_identity")
        gib = c.get("disk_gib")
        spec = {"bridge": v.ifname(b.get("bridge") or c.get("bridge"), "bridge"), "unprivileged": bool(c.get("unprivileged", True)),
                "memory_mib": int(c.get("memory_mib") or 0), "cpus": int(round(float(c.get("cpus") or 0))),
                "disk_bytes": int(round(float(gib) * 1024)) * 1024 ** 2 if gib else 0, "autostart": bool(c.get("autostart")) and not new_id,
                "description": str(c.get("description") or ""), "os": str(c.get("os") or "")[:200],
                "ipv4": "" if new_id else str(c.get("ipv4") or ""), "gateway": "" if new_id else str(c.get("gateway") or ""),
                "mac": "" if new_id else str(c.get("mac") or ""),
                "source_label": str(c.get("source") or "")[:200], "created_by": user[:64]}
        if spec["ipv4"] == "dhcp":
            spec["ipv4"] = ""
        exists = name in self._ct_names()
        if exists and not replace:
            raise v.ValidationError("name", f"a container named {name} already exists on this host")
        notes = ["bind mounts of the container were not restored"] if c.get("mounts") else []

        def run(tc):
            try:
                self._transfer(tc, "backup.restore_ct", 2, 97, name=name, server=self.spec(s), backup={"type": "ct", "id": bid, "time": when},
                               spec=spec, replace=replace)
                if power_on:
                    tc.progress(98, "Starting the container")
                    self.ctx.agent.call("ct.action", timeout=200, name=name, action="start")
            finally:
                self.ctx.bus.broadcast("ct", {"name": name, "change": "restore"})
            return {"name": name, "message": f"Container {name} restored" + (f" ({'; '.join(notes)})" if notes else "")}
        return self._submit("ct.restore", f"Restore container {name} from {s['name']}", f"ct:{name}", name, "ct", user, s,
                            {"kind": "restore", "type": "ct", "id": bid, "name": name}, run)

    # ------------------------------------------------------------------ backup jobs
    def job(self, jid) -> dict:
        r = self.ctx.db.one("SELECT * FROM backup_jobs WHERE id=?", (v.integer(jid, "id", 1, 2 ** 53),))
        if not r:
            raise HTTPError(404, "no such backup job", "not_found")
        return r

    def job_public(self, j: dict) -> dict:
        sched = json.loads(j["schedule"])
        s = self.ctx.db.one("SELECT name FROM backup_servers WHERE id=?", (j["server_id"],))
        return {**j, "enabled": bool(j["enabled"]), "schedule": sched, "schedule_text": schedule.text(sched),
                "selection": json.loads(j["selection"]), "options": json.loads(j["options"]), "server_name": s["name"] if s else "?",
                "progress": self.jobs_running.get(j["id"], {}).get("text", "")}

    def jobs(self) -> List[dict]:
        return [self.job_public(j) for j in self.ctx.db.all("SELECT * FROM backup_jobs ORDER BY name")]

    @staticmethod
    def selection(x) -> dict:
        x = x if isinstance(x, dict) else {}
        out = {"mode": v.choice(x.get("mode"), "selection.mode", ("all", "selected")),
               "vms": [u.lower() for u in v.list_of(x.get("vms") or [], "selection.vms", v.uuid, 1000)],
               "cts": v.list_of(x.get("cts") or [], "selection.cts", lambda n, f: lxc.ct_name(n), 1000)}
        if out["mode"] == "selected" and not out["vms"] and not out["cts"]:
            raise v.ValidationError("selection", "choose at least one virtual machine or container")
        return out                                         # mode "all": the lists are the exceptions

    def save_job(self, b: dict, jid: Optional[int] = None) -> dict:
        old = self.job_public(self.job(jid)) if jid else {}
        name = v.name(b.get("name", old.get("name")), "name")
        s = self.server(b.get("server_id", old.get("server_id")))
        sched = schedule.validate(b.get("schedule", old.get("schedule")))
        sel = self.selection(b.get("selection", old.get("selection")))
        opts = options(b.get("options", old.get("options")))
        on = v.boolean(b.get("enabled", old.get("enabled", True)), "enabled")
        if self.ctx.db.one("SELECT id FROM backup_jobs WHERE name=? AND id<>?", (name, jid or 0)):
            raise v.ValidationError("name", f"a backup job named {name} already exists")
        row = (name, s["id"], json.dumps(sched), json.dumps(sel), json.dumps(opts), int(on), schedule.next_run(sched, time.time()))
        if jid:
            self.ctx.db.execute("UPDATE backup_jobs SET name=?, server_id=?, schedule=?, selection=?, options=?, enabled=?, next_run=? "
                                "WHERE id=?", (*row, jid))
        else:
            jid = int(self.ctx.db.execute("INSERT INTO backup_jobs(name, server_id, schedule, selection, options, enabled, next_run, "
                                          "created) VALUES(?,?,?,?,?,?,?,?)", (*row, time.time())).lastrowid)
        return self.job_public(self.job(jid))

    def delete_job(self, jid: int) -> dict:
        j = self.job(jid)
        if j["id"] in self.jobs_running:
            raise HTTPError(409, f"the backup job {j['name']} is running", "conflict")
        self.ctx.db.execute("DELETE FROM backup_jobs WHERE id=?", (j["id"],))
        return j

    def guests(self, sel: dict) -> List[tuple]:
        """[(type, id, name)] a job covers now. A chosen guest that is gone is kept, so that it is reported."""
        out: List[tuple] = []
        vms = {x["uuid"].lower(): x["name"] for x in self.ctx.hv.list_vms()}
        cts = {c["name"] for c in self.ctx.agent.call("ct.list", timeout=60)} if sel["mode"] == "all" else set()
        if sel["mode"] == "all":
            out += [("vm", u, n) for u, n in sorted(vms.items(), key=lambda x: x[1].lower()) if u not in sel["vms"]]
            out += [("ct", n, n) for n in sorted(cts) if n not in sel["cts"]]
        else:
            out += [("vm", u, vms.get(u, u)) for u in sel["vms"]]
            out += [("ct", n, n) for n in sel["cts"]]
        return out

    def tick(self) -> None:
        now = time.time()
        for j in self.ctx.db.all("SELECT * FROM backup_jobs WHERE enabled=1 AND next_run IS NOT NULL AND next_run<=?", (now,)):
            # a run that was due while the host was off is made up for once
            self.ctx.db.execute("UPDATE backup_jobs SET next_run=? WHERE id=?", (schedule.next_run(json.loads(j["schedule"]), now), j["id"]))
            try:
                self.run_job(j["id"], "system")
            except HTTPError as e:
                LOG.warning("backup job %s was skipped: %s", j["name"], e.message)

    def run_job(self, jid: int, user: str) -> dict:
        j = self.job(jid)
        with self._lock:
            if j["id"] in self.jobs_running:
                raise HTTPError(409, f"the backup job {j['name']} is already running", "busy")
            self.jobs_running[j["id"]] = {"cancel": False, "text": "Starting", "task": None}
        self.ctx.db.execute("UPDATE backup_jobs SET last_run=?, last_state='running', last_message='' WHERE id=?", (time.time(), j["id"]))
        self.ctx.bus.broadcast("backup", {"job": j["id"]})
        threading.Thread(target=self._job, args=(j, user), name=f"backup-job-{j['id']}", daemon=True).start()
        return {"message": f"Backup job {j['name']} started"}

    def cancel_job(self, jid: int) -> dict:
        r = self.jobs_running.get(jid)
        if not r:
            raise HTTPError(409, "the backup job is not running", "conflict")
        r["cancel"] = True
        t = r["task"]
        if t and t in self.running:
            self.cancel(t)
        return {"message": "Cancelling"}

    def _job(self, j: dict, user: str) -> None:
        """One guest after the other; every guest is a task of its own."""
        run = self.jobs_running[j["id"]]
        ok, failed = 0, []
        try:
            s, opts = self.server(j["server_id"]), json.loads(j["options"])
            guests = self.guests(json.loads(j["selection"]))
            for i, (typ, gid, name) in enumerate(guests):
                if run["cancel"]:
                    failed.append("cancelled")
                    break
                run["text"] = f"{name} ({i + 1} of {len(guests)})"
                self.ctx.bus.broadcast("backup", {"job": j["id"]})
                err = self._one(run, typ, gid, s, opts, user, f"job {j['name']}")
                if err:
                    failed.append(f"{name}: {err}")
                else:
                    ok += 1
            text = "; ".join(failed)[:900] if failed else ""
            msg = f"{ok} of {len(guests)} backed up" + (f" - {text}" if text else "")
        except Exception as e:  # noqa: BLE001 - the result must always be written
            LOG.exception("backup job %s failed", j["name"])
            failed.append(str(e))
            msg = getattr(e, "message", None) or str(e)
        state = "error" if failed else "success"
        self.ctx.db.execute("UPDATE backup_jobs SET last_state=?, last_message=? WHERE id=?", (state, msg, j["id"]))
        self.jobs_running.pop(j["id"], None)
        self.ctx.bus.event("error" if failed else "info", "backup", f"Backup job {j['name']}: {msg}", "host", j["name"], user)
        self.ctx.bus.broadcast("backup", {"job": j["id"]})

    def _one(self, run: dict, typ: str, gid: str, s: dict, opts: dict, user: str, comment: str) -> Optional[str]:
        """Back up one guest and wait for the end; returns the error."""
        end = time.monotonic() + BUSY_WAIT
        while True:
            fin, res = threading.Event(), []

            def done(err, fin=fin, res=res):
                res.append(err)
                fin.set()
            try:
                t = (self.start_vm if typ == "vm" else self.start_ct)(gid, s, opts, user, comment, done)
                break
            except HTTPError as e:                          # another task (a snapshot, a move) works on the guest
                if e.code != "busy" or time.monotonic() > end or run["cancel"]:
                    return e.message
                time.sleep(5)
            except Exception as e:  # noqa: BLE001 - the VM is gone, libvirt is not there
                return str(e)
        run["task"] = t["id"]
        while not fin.wait(1):
            if run["cancel"] and t["id"] in self.running and not self.running[t["id"]]["cancel"]:
                try:
                    self.cancel(t["id"])
                except (HTTPError, AgentError):
                    pass
        run["task"] = None
        return res[0]

    def recover(self) -> None:
        """End backups that a restart of this service left open, else the VM can never be backed up again."""
        for d in self.ctx.hv.conn().listAllDomains(1):      # VIR_CONNECT_LIST_DOMAINS_ACTIVE
            try:
                x = d.backupGetXMLDesc(0)
            except self.m.lv.libvirtError:
                continue
            if "/.lsxve-backup-" in x and not any(r.get("id") == d.UUIDString() for r in list(self.running.values())):
                LOG.warning("ending an interrupted backup of %s", d.name())
                try:
                    d.abortJob()
                except self.m.lv.libvirtError as e:
                    LOG.warning("%s: %s", d.name(), e)
