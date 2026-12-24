# SPDX-License-Identifier: GPL-2.0-only
"""Moves the data of one backup or restore: a process of its own, started by lsxve-agent as root (jobs.py).

The job comes as JSON on stdin (jobs.check has validated it), progress goes as JSON lines to stdout; the last line is
{"result": ...} or {"error": "..."}. SIGTERM cancels: an unfinished backup is removed by the server, what a restore
has written so far is removed by whoever created it.
"""
from __future__ import annotations

import base64
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Optional

from . import nbd, tarsplit
from .protocol import CHUNK_SIZE, BackupReader, BackupWriter, Client, LbtpError

QEMU_NBD = "/usr/bin/qemu-nbd"
TAR = "/usr/bin/tar"
ENV = {"PATH": "/usr/sbin:/usr/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
TAR_CREATE = ["--create", "--file=-", "--format=posix", "--sort=name", "--one-file-system", "--numeric-owner", "--sparse", "--acls",
              "--xattrs", "--xattrs-include=user.*", "--xattrs-include=security.capability",
              # no access times and process ids in the headers: they would make every header a new one
              "--pax-option=delete=atime,delete=ctime,exthdr.name=%d/PaxHeaders/%f"]
TAR_EXTRACT = ["--extract", "--file=-", "--preserve-permissions", "--same-owner", "--numeric-owner", "--acls", "--xattrs",
               "--xattrs-include=user.*", "--xattrs-include=security.capability"]
_cancel = threading.Event()
_out = threading.Lock()


class WorkError(Exception):
    pass


def emit(**msg) -> None:
    with _out:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


class Progress:
    """Progress of the whole job, at most twice a second."""

    def __init__(self, total: int, what: str):
        self.total, self.what, self.base, self.last = total, what, 0, 0.0

    def __call__(self, done: int, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self.last >= 0.5:
            self.last = now
            emit(done=self.base + done, total=self.total, message=self.what)

    def next(self, size: int) -> None:
        self.base += size
        self(0, True)


class Throttle:
    """Limits the bytes read from the disk per second."""

    def __init__(self, mib: int):
        self.rate = mib * 1024 * 1024
        self.t = time.monotonic()

    def __call__(self, n: int) -> None:
        now = time.monotonic()
        self.t = max(self.t, now - 1) + n / self.rate
        if self.t > now:
            time.sleep(self.t - now)


def _cancelled() -> bool:
    return _cancel.is_set()


def _check() -> None:
    if _cancel.is_set():
        raise LbtpError("cancelled", "cancelled")


# --------------------------------------------------------------------------- disks
class Image:
    """A disk image opened by qemu-nbd on a private unix socket."""

    def __init__(self, path: str, fmt: str, read_only: bool):
        self.dir = tempfile.mkdtemp(prefix="lsxve-nbd-")        # 0700 root
        sock = os.path.join(self.dir, "s")
        argv = [QEMU_NBD, f"--socket={sock}", f"--format={fmt}", "--shared=1", "--persistent",
                "--read-only" if read_only else "--discard=unmap", path]
        self.err = tempfile.TemporaryFile()
        self.p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self.err, env=ENV)
        self.nbd: Optional[nbd.NbdClient] = None
        try:
            end = time.monotonic() + 30
            while True:
                if self.p.poll() is not None:
                    self.err.seek(0)
                    raise WorkError(f"{path} cannot be opened: {self.err.read(600).decode('utf-8', 'replace').strip()}")
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    s.connect(sock)
                    break
                except OSError:
                    s.close()
                    if time.monotonic() > end:
                        raise WorkError(f"{path} cannot be opened: qemu-nbd did not start")
                    time.sleep(0.05)
            self.nbd = nbd.NbdClient(s)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self.nbd:
            self.nbd.close()
        self.p.terminate()                                       # closes the image cleanly
        try:
            self.p.wait(60)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        self.err.close()
        for f in ("s",):
            try:
                os.unlink(os.path.join(self.dir, f))
            except OSError:
                pass
        try:
            os.rmdir(self.dir)
        except OSError:
            pass


class Export:
    """A disk of a running VM, exported by QEMU itself."""

    def __init__(self, port: int, export: str):
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=30)
        except OSError as e:
            raise WorkError(f"the running VM does not hand out its disk: {e}")
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.nbd = nbd.NbdClient(s, export)

    def close(self) -> None:
        self.nbd.close()


def open_disk(d: dict, read_only: bool):
    if d.get("port"):
        return Export(d["port"], d["export"])
    return Image(d["path"], d["format"], read_only)


# --------------------------------------------------------------------------- jobs
def connect(srv: dict) -> Client:
    return Client(srv["address"], srv["port"], srv["fingerprint"], srv["token"], srv["secret"], srv.get("client", "LSX-VE"))


def _backup(job: dict, body: Callable) -> dict:
    b = job["backup"]
    with connect(job["server"]) as c:
        w = BackupWriter(c, job["server"]["datastore"], b["type"], b["id"], b["time"], b["meta"], cancelled=_cancelled)
        try:
            for name, data in b.get("blobs", {}).items():
                w.blob(name, base64.b64decode(data))
            body(w)
            _check()
            emit(message="Finishing the backup")
            snap = w.finish()
        except BaseException:
            w.abort()
            raise
        return {"time": b["time"], "size": snap["size"], "stats": {**w.stats, **(snap.get("stats") or {})}}


def backup_disks(job: dict) -> dict:
    throttle = Throttle(job["limit_mib"]) if job.get("limit_mib") else None
    disks = job["disks"]

    def body(w: BackupWriter):
        opened = []
        try:
            for d in disks:
                opened.append(open_disk(d, True))
            p = Progress(sum(o.nbd.size for o in opened), "Copying disks")
            for d, o in zip(disks, opened):
                p.what = f"Copying disk {d['name']}"
                w.stream(f"disk-{d['name']}", "disk", o.nbd.chunks(CHUNK_SIZE, throttle), p)
                p.next(o.nbd.size)
        finally:
            for o in opened:
                o.close()
    return _backup(job, body)


def restore_disks(job: dict) -> dict:
    b = job["backup"]
    written = 0
    with connect(job["server"]) as c:
        r = BackupReader(c, job["server"]["datastore"], b["type"], b["id"], b["time"])
        sizes = {f["name"]: f["size"] for f in r.manifest["files"]}
        for d in job["disks"]:
            if f"disk-{d['name']}" not in sizes:
                raise WorkError(f"the backup has no disk {d['name']}")
        p = Progress(sum(sizes[f"disk-{d['name']}"] for d in job["disks"]), "Writing disks")
        for d in job["disks"]:
            name = f"disk-{d['name']}"
            p.what = f"Writing disk {d['name']}"
            img = open_disk(d, False)
            try:
                if img.nbd.size < sizes[name]:
                    raise WorkError(f"the new disk {d['name']} is smaller than the one in the backup")
                out = img.nbd.writer()
                for off, n, data in r.chunks(name):
                    _check()
                    if data is not None:
                        out.write(off, data)
                        written += n
                    elif d.get("block"):                         # a new file reads as zeros anyway, a volume may not
                        out.zeroes(off, n)
                    p(off + n)
                out.flush()
            finally:
                img.close()
            p.next(sizes[name])
    return {"written": written}


def backup_tree(job: dict) -> dict:
    """The files of a container as a tar stream."""
    throttle = Throttle(job["limit_mib"]) if job.get("limit_mib") else None
    root = job["root"]

    def body(w: BackupWriter):
        total = 0                                                # unknown unless the container has a file system of its own
        if job.get("own_fs"):
            st = os.statvfs(root)
            total = (st.f_blocks - st.f_bfree) * st.f_frsize
        err = tempfile.TemporaryFile()
        tar = subprocess.Popen([TAR, *TAR_CREATE, "-C", root, "."], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, env=ENV)
        try:
            def read(n: int) -> bytes:
                d = tar.stdout.read1(max(n, 1 << 20))
                if throttle and d:
                    throttle(len(d))
                return d
            w.stream("rootfs", "archive", tarsplit.split(read), Progress(total, "Copying files"))
            code = tar.wait(60)
        finally:
            if tar.poll() is None:
                tar.kill()
                tar.wait()
            tar.stdout.close()
        err.seek(0)
        text = err.read(4000).decode("utf-8", "replace").strip()
        err.close()
        if code not in (0, 1):                                   # 1: a file changed while it was read
            raise WorkError(f"tar failed ({code}): {text[-600:]}")
    return _backup(job, body)


def restore_tree(job: dict) -> dict:
    b = job["backup"]
    with connect(job["server"]) as c:
        r = BackupReader(c, job["server"]["datastore"], b["type"], b["id"], b["time"])
        size = next((f["size"] for f in r.manifest["files"] if f["name"] == "rootfs"), None)
        if size is None:
            raise WorkError("the backup holds no container files")
        p = Progress(size, "Writing files")
        err = tempfile.TemporaryFile()
        tar = subprocess.Popen([TAR, *TAR_EXTRACT, "-C", job["root"]], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err, env=ENV)
        try:
            try:
                for off, n, data in r.chunks("rootfs"):
                    _check()
                    tar.stdin.write(bytes(n) if data is None else data)
                    p(off + n)
                tar.stdin.close()
            except BrokenPipeError:
                pass                                             # tar says why
            code = tar.wait(1800)
        finally:
            if tar.poll() is None:
                tar.kill()
                tar.wait()
        err.seek(0)
        text = err.read(4000).decode("utf-8", "replace").strip()
        err.close()
        if code:
            raise WorkError(f"tar failed ({code}): {text[-600:]}")
    return {"written": size}


KINDS = {"backup_disks": backup_disks, "restore_disks": restore_disks, "backup_tree": backup_tree, "restore_tree": restore_tree}


def main() -> int:
    signal.signal(signal.SIGTERM, lambda *_: _cancel.set())
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass
    job = json.load(sys.stdin)
    try:
        emit(result=KINDS[job["kind"]](job))
        return 0
    except LbtpError as e:
        emit(error="Cancelled" if e.code == "cancelled" else f"Backup server: {e.message}", code=e.code)
    except (WorkError, nbd.NbdError, tarsplit.TarError) as e:
        emit(error=str(e))
    except Exception as e:  # noqa: BLE001 - the last line must always say how it ended
        emit(error=f"{e.__class__.__name__}: {e}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
