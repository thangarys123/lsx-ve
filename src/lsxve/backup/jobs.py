# SPDX-License-Identifier: GPL-2.0-only
"""Backup and restore data transfers for lsxve-agent (root).

The API (api/backups.py) decides what is backed up and talks to libvirt; here the data is moved: every transfer is a
worker process (worker.py) which the API starts, polls and may cancel by the id it got. The paths of a job are checked:
only disks in a datastore, LVM volumes and iSCSI disks, and only containers of this host.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from ..common import log, proc, validate as v
from ..common.validate import ValidationError
from ..ct import lxc
from ..host import vmio
from ..hv.migration import PORT_RANGE
from .protocol import RE_SNAPSHOT_TIME

LOG = log.get("lsxve.backup")
RE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RE_DISK = re.compile(r"^(vd|sd|hd)[a-z]{1,2}$")
RE_LV = re.compile(r"^/dev/[A-Za-z0-9+_.][A-Za-z0-9+_.-]*/[A-Za-z0-9+_.][A-Za-z0-9+_.-]*$")
RE_ISCSI = re.compile(r"^/dev/disk/by-path/[A-Za-z0-9:.+_-]*iscsi-iqn[A-Za-z0-9:.+_-]*$")
RE_FP = re.compile(r"^[0-9a-f]{64}$")
RE_BLOB = re.compile(r"^[A-Za-z0-9._-]{1,60}$")
KEEP_DONE = 3600                                         # seconds the end of a job can still be asked for
CT_MODES = ("suspend", "stop")
ENV = {"PATH": "/usr/sbin:/usr/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
WORKER = "import sys; sys.path.insert(0, sys.argv[1]); from lsxve.backup.worker import main; sys.exit(main())"

_jobs: Dict[str, "Job"] = {}
_lock = threading.Lock()


class Job:
    def __init__(self, what: str):
        self.id = secrets.token_hex(8)
        self.what = what
        self.p: Optional[subprocess.Popen] = None
        self.cancelled = False
        self.ended: Optional[float] = None
        self.state = {"state": "running", "done": 0, "total": 0, "message": "Starting"}

    def public(self) -> dict:
        return {"id": self.id, **self.state}


# --------------------------------------------------------------------------- checks
def _server(x) -> dict:
    if not isinstance(x, dict):
        raise ValidationError("server", "must be an object")
    return {"address": v.host_or_ip(x.get("address"), "server.address"), "port": v.integer(x.get("port"), "server.port", 1, 65535),
            "fingerprint": v.string(x.get("fingerprint"), "server.fingerprint", 64, 64, RE_FP),
            "token": v.string(x.get("token"), "server.token", 1, 100), "secret": v.string(x.get("secret"), "server.secret", 8, 200),
            "datastore": v.string(x.get("datastore"), "server.datastore", 1, 64, RE_ID),
            "client": v.string(x.get("client", "LSX-VE"), "server.client", 1, 100)}


def _ref(x, writing: bool) -> dict:
    if not isinstance(x, dict):
        raise ValidationError("backup", "must be an object")
    out = {"type": v.choice(x.get("type"), "backup.type", ("vm", "ct")), "id": v.string(x.get("id"), "backup.id", 1, 128, RE_ID),
           "time": v.string(x.get("time"), "backup.time", 16, 16, RE_SNAPSHOT_TIME)}
    if writing:
        out["meta"] = x.get("meta") if isinstance(x.get("meta"), dict) else {}
        blobs = x.get("blobs") or {}
        if not isinstance(blobs, dict) or not all(isinstance(b, str) and RE_BLOB.match(k) for k, b in blobs.items()):
            raise ValidationError("backup.blobs", "invalid")
        out["blobs"] = blobs
    return out


def check_disk_path(path, writing: bool) -> tuple:
    """(path, block device?) of a disk that a job may read or write."""
    path = v.string(path, "path", 2, 500)
    if not path.startswith("/dev/"):
        return str(vmio._inside_roots(path, True)), False
    real = os.path.realpath(path)
    if not (RE_LV.match(path) and re.match(r"^/dev/dm-\d+$", real)) and not RE_ISCSI.match(path):
        raise ValidationError("path", f"{path} is not a volume of a datastore")
    if not stat.S_ISBLK(os.stat(real).st_mode):
        raise ValidationError("path", f"{path} is not a block device")
    with open("/proc/self/mountinfo", encoding="utf-8") as f:
        st = os.stat(real).st_rdev
        if f" {os.major(st)}:{os.minor(st)} " in f.read():
            raise ValidationError("path", f"{path} is mounted on this host")
    return path, True


def _disks(x, writing: bool) -> List[dict]:
    def one(d, f):
        if not isinstance(d, dict):
            raise ValidationError(f, "must be an object")
        out = {"name": v.string(d.get("name"), f + ".name", 3, 5, RE_DISK)}
        if d.get("port") and not writing:                # a running VM: QEMU hands out the disk on this local port
            return {**out, "port": v.integer(d["port"], f + ".port", *PORT_RANGE), "export": out["name"]}
        path, block = check_disk_path(d.get("path"), writing)
        return {**out, "path": path, "block": block, "format": v.choice(d.get("format"), f + ".format", ("raw", "qcow2"))}
    out = v.list_of(x or [], "disks", one, 26)
    if not out:
        raise ValidationError("disks", "no disk")
    return out


# --------------------------------------------------------------------------- running
def _launch(what: str, run: Callable[["Job"], dict]) -> dict:
    job = Job(what)
    with _lock:
        now = time.time()
        for k in [k for k, j in _jobs.items() if j.ended and now - j.ended > KEEP_DONE]:
            del _jobs[k]
        _jobs[job.id] = job

    def body():
        try:
            res = run(job)
            job.state = {**job.state, "state": "done", "result": res}
        except Exception as e:  # noqa: BLE001 - told to the API
            LOG.warning("%s failed: %s", what, e)
            job.state = {**job.state, "state": "failed", "error": getattr(e, "message", None) or str(e) or e.__class__.__name__}
        job.ended = time.time()
    threading.Thread(target=body, name=f"backup-{job.id}", daemon=True).start()
    return job.public()


def _work(job: Job, spec: dict) -> dict:
    """Run one worker process to its end."""
    if job.cancelled:
        raise RuntimeError("Cancelled")
    src = str(Path(__file__).resolve().parents[2])
    p = subprocess.Popen([sys.executable, "-I", "-c", WORKER, src], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=ENV)
    job.p = p
    errs: List[bytes] = []
    t = threading.Thread(target=lambda: errs.append(p.stderr.read()[-2000:]), daemon=True)
    t.start()
    last: dict = {}
    try:
        p.stdin.write(json.dumps(spec).encode())
        p.stdin.close()
        if job.cancelled:
            p.send_signal(signal.SIGTERM)
        for line in p.stdout:
            last = json.loads(line)
            if "result" not in last and "error" not in last:
                job.state = {**job.state, **{k: last[k] for k in ("done", "total", "message") if k in last}}
        p.wait(60)
    except BrokenPipeError:
        p.wait(60)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        p.stdout.close()
        t.join(5)
        p.stderr.close()
        job.p = None
    if "result" in last:
        return last["result"]
    raise RuntimeError("Cancelled" if job.cancelled else last.get("error") or
                       f"the transfer ended unexpectedly: {b''.join(errs).decode('utf-8', 'replace').strip()[-400:]}")


def start_disks(server: dict, backup: dict, disks: list, restore: bool = False, limit_mib: int = 0) -> dict:
    """Back up or restore the disks of a VM."""
    restore = v.boolean(restore, "restore")
    spec = {"kind": "restore_disks" if restore else "backup_disks", "server": _server(server), "backup": _ref(backup, not restore),
            "disks": _disks(disks, restore), "limit_mib": v.integer(limit_mib or 0, "limit_mib", 0, 100000)}
    return _launch(f"{'restore' if restore else 'backup'} of {spec['backup']['id']}", lambda job: _work(job, spec))


def poll(id: str) -> dict:  # noqa: A002
    j = _jobs.get(str(id))
    if j is None:
        raise ValidationError("id", "the transfer was interrupted (host agent restarted)")
    return j.public()


def cancel(id: str) -> dict:  # noqa: A002
    j = _jobs.get(str(id))
    if j is None or j.ended:
        return {"message": "The transfer has already ended"}
    j.cancelled = True
    p = j.p
    if p is not None:
        try:
            p.send_signal(signal.SIGTERM)
        except OSError:
            pass
    return {"message": "Cancelling"}


# --------------------------------------------------------------------------- containers
def start_ct(name: str, server: dict, backup: dict, mode: str = "suspend", limit_mib: int = 0) -> dict:
    """Back up a container. A running one is frozen (or shut down) until its files are read, then goes on."""
    name = lxc._need_ready(name)
    mode = v.choice(mode, "mode", CT_MODES)
    spec = {"kind": "backup_tree", "server": _server(server), "backup": _ref(backup, True),
            "limit_mib": v.integer(limit_mib or 0, "limit_mib", 0, 100000)}

    def run(job: Job) -> dict:
        st = lxc._state(name)
        again = ""
        try:
            if st == "running" and mode == "stop":
                job.state["message"] = "Shutting the container down"
                again = "start"
                lxc.action(name, "shutdown")
            elif st == "running":
                job.state["message"] = "Freezing the container"
                again = "unfreeze"
                lxc.action(name, "freeze")
            elif st not in ("stopped", "frozen"):
                raise RuntimeError(f"the container is {st}")
            items = lxc.parse_config((lxc._dir(name) / "config").read_text())
            kind, _ = lxc._rootfs_spec(items)
            spec["own_fs"] = kind == "loop"
            if kind == "loop" and lxc._state(name) != "stopped":
                # the disk image is mounted in the container only; it must not be mounted a second time
                pid = lxc._info(name).get("pid")
                if not pid:
                    raise RuntimeError("the container has no running process")
                spec["root"] = f"/proc/{int(pid)}/root/"
                return _work(job, spec)
            with lxc._rootfs_dir(name) as root:
                spec["root"] = str(root)
                return _work(job, spec)
        finally:
            if again:
                try:
                    if again == "start" or lxc._state(name) == "frozen":
                        lxc.action(name, again)
                except Exception as e:  # noqa: BLE001
                    LOG.error("container %s could not be %s after its backup: %s", name, "started" if again == "start" else "resumed", e)
                    raise RuntimeError(f"the container could not be {'started' if again == 'start' else 'resumed'} after the backup: {e}")
    return _launch(f"backup of container {name}", run)


def restore_ct(name: str, server: dict, backup: dict, spec: dict, replace: bool = False, limit_mib: int = 0) -> dict:
    """Create container ``name`` from a backup. Its configuration is written anew from ``spec``: nothing that LXC would
    run (hooks, includes) comes from the backup server. With ``replace`` the old container is deleted once all files
    of the backup are here."""
    name = lxc.ct_name(name)
    lxc._require_lxc()
    replace = v.boolean(replace, "replace")
    if not isinstance(spec, dict):
        raise ValidationError("spec", "must be an object")
    work = {"kind": "restore_tree", "server": _server(server), "backup": _ref(backup, False)}
    s = {"bridge": v.ifname(spec.get("bridge"), "bridge"), "unprivileged": v.boolean(spec.get("unprivileged", True), "unprivileged"),
         "memory_mib": v.integer(spec.get("memory_mib") or 0, "memory_mib", 0, 4 * 1024 * 1024),
         "cpus": v.integer(spec.get("cpus") or 0, "cpus", 0, 1024),
         "disk_bytes": v.integer(spec.get("disk_bytes") or 0, "disk_bytes", 0, 2 ** 56),
         "autostart": v.boolean(spec.get("autostart", False), "autostart"),
         "description": v.text(spec.get("description") or "", "description", 1000), "os": v.text(spec.get("os") or "", "os", 200),
         "ipv4": v.ipv4_interface(spec["ipv4"], "ipv4") if spec.get("ipv4") else "",
         "gateway": v.ip_address(spec["gateway"], "gateway", 4) if spec.get("gateway") and spec.get("ipv4") else "",
         "mac": v.mac(spec["mac"], "mac") if spec.get("mac") else "",
         "source_label": v.text(spec.get("source_label") or "", "source_label", 200),
         "created_by": v.string(spec.get("created_by") or "", "created_by", 0, 64)}
    if s["bridge"] not in lxc._bridges():
        raise ValidationError("bridge", f"bridge {s['bridge']} does not exist on this host")
    exists = lxc._exists(name) or lxc._dir(name).exists()
    if exists and not replace:
        raise lxc.CtError("conflict", f"A container named '{name}' already exists")
    if exists:
        lxc._need_stopped(name, "replace it")
    base = Path(lxc.lxcpath())

    def run(job: Job) -> dict:
        base.mkdir(parents=True, exist_ok=True)
        os.chmod(base, 0o755)
        d = base / f".restore-{job.id}"                          # not a container name: never listed or started
        mnt = None
        try:
            d.mkdir(mode=0o755)
            if s["disk_bytes"]:
                if s["disk_bytes"] > 0 and shutil.disk_usage(base).free < 64 * 1024 * 1024:
                    raise RuntimeError(f"the datastore of {base} is full")
                img = d / lxc.DISK_IMAGE
                with open(img, "wb") as fh:
                    fh.truncate(s["disk_bytes"])
                os.chmod(img, 0o600)
                proc.run(["/usr/sbin/mkfs.ext4", "-q", "-F", "-L", name[:16], str(img)], timeout=600)
                lxc.MNT_BASE.mkdir(parents=True, exist_ok=True)
                os.chmod(lxc.MNT_BASE, 0o700)
                root = lxc.MNT_BASE / d.name
                root.mkdir(mode=0o700)
                mnt = root
                proc.run(["/usr/bin/mount", "-t", "ext4", "-o", "loop,nosuid,nodev", str(img), str(root)], timeout=120)
            else:
                root = d / "rootfs"
                root.mkdir(mode=0o755)
            res = _work(job, {**work, "root": str(root)})
            if mnt:
                proc.run(["/usr/bin/umount", str(mnt)], timeout=600)
                mnt.rmdir()
                mnt = None
            if job.cancelled:
                raise RuntimeError("Cancelled")
            final = lxc._dir(name)
            rootfs = f"loop:{final / lxc.DISK_IMAGE}" if s["disk_bytes"] else f"dir:{final / 'rootfs'}"
            cfg = lxc._base_config(name, s["bridge"], s["unprivileged"], include_common=True)
            if s["mac"]:
                cfg = re.sub(r"(?m)^lxc\.net\.0\.hwaddr = .*$", f"lxc.net.0.hwaddr = {s['mac']}", cfg)
            cfg += f"lxc.rootfs.path = {rootfs}\nlxc.uts.name = {name}\n"
            lxc._write_atomic(d / "config", cfg)
            if exists:
                job.state["message"] = "Replacing the old container"
                lxc.delete(name)
            os.rename(d, final)
            changes = lxc._resource_keys(s["memory_mib"], s["cpus"])
            changes.update({lxc.K_AUTO: "1" if s["autostart"] else None, lxc.K_LINK: s["bridge"]})
            lxc.set_keys(name, changes)
            lxc._write_meta(name, {"description": s["description"], "created": time.time(), "created_by": s["created_by"],
                                   "source_label": s["source_label"], "os": s["os"], "ipv4": s["ipv4"], "gateway": s["gateway"],
                                   "disk_gib": round(s["disk_bytes"] / 1024 ** 3, 1) or None})
            LOG.info("container %s restored from a backup", name)
            return {**res, "name": name}
        finally:
            if mnt:
                proc.run(["/usr/bin/umount", str(mnt)], timeout=600, check=False)
                try:
                    mnt.rmdir()
                except OSError:
                    pass
            if d.exists() and not (mnt and os.path.ismount(mnt)):
                shutil.rmtree(d, ignore_errors=True)
    return _launch(f"restore of container {name}", run)
