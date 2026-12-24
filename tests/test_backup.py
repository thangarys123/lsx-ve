# SPDX-License-Identifier: GPL-2.0-only
"""Backup and restore: NBD client, tar splitting, worker, backup manager - against a real LBTP server (LSX-BS, checked out
next to this repository) and stand-ins for libvirt, QEMU and lsxve-agent.
Run: python -m unittest tests/test_backup.py"""
import base64
import contextlib
import hashlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BS = ROOT.parent / "lsx-ve-bs"
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).resolve().parent)]
_tmp = tempfile.mkdtemp(prefix="lsxve-backup-test-")
os.environ.update(LSXVE_DEV="1", LSXVE_DEV_ROOT=_tmp, LSXBS_DEV="1", LSXBS_DEV_ROOT=_tmp)
if BS.is_dir():
    sys.path.append(str(BS / "src"))

from fake_nbd import FakeNbd  # noqa: E402
from lsxve.agent.client import AgentError  # noqa: E402
from lsxve.api import backups  # noqa: E402
from lsxve.api.httpd import HTTPError  # noqa: E402
from lsxve.backup import jobs, nbd, protocol as p, tarsplit, worker  # noqa: E402
from lsxve.common import db as dbm  # noqa: E402
from lsxve.common.validate import ValidationError  # noqa: E402

M = p.CHUNK_SIZE
VM = "11111111-2222-4333-8444-555555555555"
HOST = "abcdef01-0000-4000-8000-000000000001"


def tearDownModule():
    shutil.rmtree(_tmp, ignore_errors=True)


def disk(chunks, seed=1, holes=()):
    r = random.Random(seed)
    return bytearray(b"".join(bytes(M) if i in holes else r.randbytes(M) for i in range(chunks)))


def client(srv, export=""):
    import socket
    return nbd.NbdClient(socket.create_connection(("127.0.0.1", srv.port), 5), export, 10)


class Nbd(unittest.TestCase):
    def serve(self, *a, **kw):
        s = FakeNbd(*a, **kw)
        self.addCleanup(s.close)
        return s

    def read(self, srv, export=""):
        c = client(srv, export)
        out = b"".join(bytes(x) if isinstance(x, int) else bytes(x) for x in c.chunks(M))
        c.close()
        return out

    def test_read_skips_holes(self):
        data = disk(9, holes=(1, 2, 5, 8)) + bytearray(b"end" * 1000 + bytes(1096))
        s = self.serve({"vda": data})
        self.assertEqual(self.read(s, "vda"), bytes(data))
        self.assertLessEqual(s.read_bytes, 5 * M + 4096)             # the holes were not read
        c = client(s, "vda")
        self.assertEqual([x if isinstance(x, int) else len(x) for x in c.chunks(M)][1:3], [M, M])

    def test_small_and_odd_sizes(self):
        for n in (0, 512, M - 512, M, M + 512, 3 * M + 1024):
            data = bytearray(random.Random(n).randbytes(n))
            self.assertEqual(self.read(self.serve(data)), bytes(data), n)

    def test_old_server_without_structured_replies(self):
        data = disk(3, holes=(1,))
        self.assertEqual(self.read(self.serve(data, structured=False)), bytes(data))

    def test_errors(self):
        s = self.serve({"vda": disk(2)})
        with self.assertRaisesRegex(nbd.NbdError, "no such export"):
            client(s, "vdb")
        for structured in (True, False):
            s = self.serve(disk(3), structured=structured)
            s.fail_at = M + 5
            with self.assertRaisesRegex(nbd.NbdError, "I/O error"):
                self.read(s)

    def test_write(self):
        data = bytearray(b"\xff" * 6 * M)
        s = self.serve(data)
        w = client(s).writer()
        want = bytearray(data)
        for i in (0, 2, 5):
            block = random.Random(i).randbytes(M)
            w.write(i * M, block)
            want[i * M:(i + 1) * M] = block
        w.zeroes(3 * M, M)
        want[3 * M:4 * M] = bytes(M)
        w.flush()
        self.assertEqual(data, want)
        self.assertEqual(s.flushed, 1)
        with self.assertRaises(nbd.NbdError):
            client(self.serve(bytearray(M), read_only=True)).writer()


def make_tar(files, fmt=tarfile.PAX_FORMAT):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w", format=fmt) as t:
        for n, d in files:
            i = tarfile.TarInfo(n)
            i.size, i.mtime = len(d), 1700000000
            t.addfile(i, io.BytesIO(d))
    return b.getvalue()


def cut(data, step=100003):
    f = io.BytesIO(data)
    return list(tarsplit.split(lambda n: f.read(min(n, step))))


class Tar(unittest.TestCase):
    def files(self):
        r = random.Random(4)
        out = [(f"./etc/f{i:04d}", r.randbytes(r.randrange(0, 60000))) for i in range(400)]
        out += [(f"./var/{'long' * 40}/{i}-ž", r.randbytes(3000)) for i in range(40)]
        out += [("./var/big", r.randbytes(9 * 1024 * 1024 + 17)), ("./var/zz", b"x")]
        return out

    def test_nothing_is_lost(self):
        for fmt in (tarfile.PAX_FORMAT, tarfile.GNU_FORMAT):
            t = make_tar(self.files(), fmt)
            for step in (511, 100003, 10 ** 7):
                parts = cut(t, step)
                self.assertEqual(b"".join(parts), t)
                self.assertLessEqual(max(map(len, parts)), tarsplit.MAX_CHUNK)
                self.assertGreater(min(len(x) for x in parts[:-1]), 0)

    def test_a_new_file_changes_few_chunks(self):
        a = self.files()
        b = a[:50] + [("./etc/f0049a", b"new file" * 500)] + a[50:]
        x, y = ({hashlib.sha256(c).digest() for c in cut(make_tar(f))} for f in (a, b))
        self.assertGreater(len(x), 6)
        self.assertLessEqual(len(y - x), 2)

    def test_process_id_of_tar(self):
        def tar(pid):
            return make_tar([(f"./a/GNUSparseFile.{pid}/f", b"x" * 700), ("./b", b"y")], tarfile.USTAR_FORMAT)
        a, b = (b"".join(cut(tar(n))) for n in (77, 123456))
        self.assertEqual(a, b)
        with tarfile.open(fileobj=io.BytesIO(a)) as t:
            self.assertEqual(t.getnames(), ["./a/GNUSparseFile.0/f", "./b"])

    def test_damage(self):
        t = make_tar(self.files())
        with self.assertRaises(tarsplit.TarError):
            cut(t[:len(t) // 2])
        with self.assertRaises(tarsplit.TarError):
            cut(b"no tar at all" * 1000)


XML = f"""<domain type='kvm'><name>web</name><uuid>{VM}</uuid><memory unit='MiB'>512</memory><vcpu>1</vcpu>
<os><type arch='x86_64' machine='q35'>hvm</type></os><devices>
<disk type='file' device='disk'><driver name='qemu' type='qcow2'/><source file='/lsxve/datastores/ds1/web_0.qcow2'/><target dev='vda' bus='virtio'/></disk>
<disk type='block' device='disk'><driver name='qemu' type='raw'/><source dev='/dev/vg0/web_1'/><target dev='vdb' bus='virtio'/></disk>
<disk type='file' device='cdrom'><target dev='sda' bus='sata'/></disk>
<interface type='network'><mac address='52:54:00:aa:bb:cc'/><source network='default'/><model type='virtio'/></interface>
<graphics type='vnc' passwd='geheim' port='-1'/></devices></domain>"""


class FakeError(Exception):
    def get_error_message(self):
        return str(self)


class FakeDom:
    def __init__(self, hv, uuid, xml, state="running"):
        self.hv, self.uuid, self.xml, self.state = hv, uuid, xml, state
        self.log, self.agent, self.nbd = [], True, None

    def fsFreeze(self):
        if not self.agent:
            raise FakeError("Guest agent is not responding")
        self.log.append("freeze")

    def fsThaw(self):
        self.log.append("thaw")

    def backupBegin(self, xml, checkpoint, flags):
        self.log.append("begin")
        self.backup_xml = xml
        x = ET.fromstring(xml)
        names = [d.get("exportname") for d in x.findall("disks/disk") if d.get("backup") == "yes"]
        # the state at this moment; what the VM writes later must not be seen
        self.nbd = FakeNbd({n: bytearray(self.hv.disks[n]) for n in names}, ports=(int(x.find("server").get("port")),))
        for n in names:
            self.hv.disks[n][:100] = b"\xee" * 100

    def abortJob(self):
        self.log.append("abort")
        self.nbd.close()

    def UUIDString(self):
        return self.uuid


class FakeHv:
    """The part of driver.Hypervisor and migration.Migrations that backups use."""

    seed = 100

    def __init__(self):
        FakeHv.seed += 2                                                # the server keeps the chunks of the other tests
        self.disks = {"vda": disk(5, self.seed, (2, 3)), "vdb": disk(2, self.seed + 1)}
        self.doms = {VM: FakeDom(self, VM, XML)}
        self.volumes = {}
        self.fail_define = None
        self.log = []
        self.snapshots = []

    def _dom(self, uuid):
        if uuid not in self.doms:
            raise RuntimeError("not found")
        return self.doms[uuid]

    @staticmethod
    def name(xml):
        return ET.fromstring(xml).findtext("name")

    def vm_brief(self, uuid):
        d = self._dom(uuid)
        return {"uuid": uuid, "name": self.name(d.xml), "state": d.state, "template": False}

    def list_vms(self):
        return [{"uuid": u, "name": self.name(d.xml), "state": d.state} for u, d in self.doms.items()]

    def list_networks(self):
        return [{"name": "default", "active": True}, {"name": "lab", "active": True}]

    def list_pools(self):
        return [{"name": "ds1", "active": True, "type": "dir", "available": 10 ** 12}, {"name": "vg0", "active": True, "type": "logical", "available": 10 ** 11}]

    def list_volumes(self, ds):
        return [{"name": n} for n in ["web_0.qcow2", "web_1", *map(os.path.basename, self.volumes)]]

    def list_host_devices(self):
        return {"pci": [], "usb": []}

    def pool_dir(self, name):
        if name != "ds1":
            raise RuntimeError("not a directory")
        return "/lsxve/datastores/ds1"

    def iso_path(self, name):
        raise RuntimeError("no such ISO")

    def capabilities(self):
        return {"uefi": True, "secure_boot": True, "tpm": True, "host_uuid": HOST}

    def set_autostart(self, uuid, on):
        self.log.append(("autostart", uuid, on))

    def power(self, uuid, action):
        self.doms[uuid].state = "running"

    def _paths_in_use(self):
        return {s.get("file") or s.get("dev"): [u] for u, d in self.doms.items() for s in ET.fromstring(d.xml).findall("devices/disk/source")}

    def delete_vm(self, uuid, disks):
        self.log.append(("delete", self.name(self.doms[uuid].xml), disks))
        del self.doms[uuid]

    # -- Migrations
    lv = types.SimpleNamespace(libvirtError=FakeError)

    def package(self, uuid, mode):
        d = self._dom(uuid)
        disks = []
        for x in ET.fromstring(d.xml).findall("devices/disk"):
            if x.get("device") == "cdrom":
                continue
            s, t = x.find("source"), x.find("target").get("dev")
            disks.append({"target": t, "path": s.get("file") or s.get("dev"), "format": x.find("driver").get("type"), "readonly": False,
                          "shareable": False, "datastore": "ds1", "volume": "v", "capacity": len(self.disks[t]), "allocation": 1000,
                          "physical": 1000, "backing": None, "block": x.get("type") == "block"})
        return {"version": 1, "mode": mode, "uuid": uuid, "name": self.name(d.xml), "state": d.state, "xml": d.xml, "os_type": "linux",
                "firmware": "uefi", "secure_boot": False, "tpm": False, "vcpus": 1, "memory_mib": 512, "template": False, "disks": disks,
                "cdroms": [{"target": "sda", "iso": "gone.iso"}], "nics": [{"type": "network", "source": "default", "mac": "52:54:00:aa:bb:cc"}],
                "hostdevs": [], "snapshots": self.snapshots, "nvram_path": "/var/lib/libvirt/qemu/nvram/web_VARS.fd", "loader": None,
                "host_uuid": HOST, "autostart": False}

    def state_of(self, pkg, tpm):
        return {"nvram": base64.b64encode(b"nvram of the vm").decode(), "tpm": None}

    def create_disk(self, ds, name, capacity, fmt):
        block = ds == "vg0"
        path = f"/dev/vg0/{name}" if block else f"/lsxve/datastores/{ds}/{name}.{'qcow2' if fmt == 'qcow2' else 'img'}"
        self.volumes[path] = bytearray((b"\xaa" if block else b"\0") * capacity)        # an old volume holds old data
        return {"datastore": ds, "volume": name, "path": path, "block": block, "format": "raw" if block else fmt}

    def delete_volume_path(self, path):
        self.log.append(("volume", path))
        self.volumes.pop(path, None)

    def define(self, xml, snaps, plan):
        n = self.name(xml)
        self.log.append(("define", n))
        if self.fail_define and self.fail_define == n:
            self.fail_define = None
            raise FakeError("unsupported configuration")
        u = ET.fromstring(xml).findtext("uuid")
        self.doms[u] = FakeDom(self, u, xml, "shutoff")
        return u, []


class FakeAgent:
    """Runs the operations of lsxve-agent in this process."""

    def __init__(self, hv):
        self.hv, self.calls, self.state = hv, [], None
        self.ops = {"backup.start_disks": jobs.start_disks, "backup.poll": jobs.poll, "backup.cancel": jobs.cancel,
                    "migration.write_state": self.write_state, "ct.list": lambda: [{"name": "proxy"}]}

    def write_state(self, **a):
        self.state = a

    def call(self, op, timeout=None, **a):
        if op != "backup.poll":
            self.calls.append(op)
        try:
            return self.ops[op](**json.loads(json.dumps(a)))
        except ValidationError as e:
            raise AgentError("validation", e.message, e.field)


class FakeTasks:
    def __init__(self):
        self.n, self.tasks, self.busy = 0, {}, set()

    def submit(self, kind, desc, fn, user, target="", target_name="", category=""):
        if target in self.busy:
            raise HTTPError(409, "Another task is already running", "busy")
        self.busy.add(target)
        self.n += 1
        t = {"id": f"t{self.n}", "kind": kind, "state": "running", "messages": [], "target_name": target_name}
        self.tasks[t["id"]] = t
        tc = types.SimpleNamespace(id=t["id"], progress=lambda pct, msg="": t["messages"].append((pct, msg)))

        def run():
            try:
                t["result"], t["state"] = fn(tc), "success"
            except Exception as e:  # noqa: BLE001
                t["error"], t["state"] = str(e), "error"
            self.busy.discard(target)
            t["done"].set()
        t["done"] = threading.Event()
        threading.Thread(target=run, daemon=True).start()
        return t


@unittest.skipUnless(shutil.which("openssl") and BS.is_dir(), "needs openssl and the LSX-BS sources next to this repository")
class Manager(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from lsxbs.common import db as bsdb
        from lsxbs.lbtp.server import Service
        from lsxbs.store import datastore as store
        cls.store = store
        d = tempfile.mkdtemp(dir=_tmp)
        cert, key = os.path.join(d, "c.pem"), os.path.join(d, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout", key, "-out", cert,
                        "-subj", "/CN=lsxbs"], check=True, capture_output=True, env={**os.environ, "MSYS_NO_PATHCONV": "1"})
        cls.bsdb = bsdb.Database(Path(d, "bs.db"))
        cls.ds = store.Datastore.create("main", os.path.join(d, "main"))
        cls.bsdb.execute("INSERT INTO datastores(name, path, created) VALUES('main',?,0)", (str(cls.ds.path),))
        cls.bsdb.execute("INSERT INTO tokens(name, secret_hash, datastore, rights, created) VALUES('ve1',?,'main','prune',0)",
                         (hashlib.sha256(b"secret12").hexdigest(),))
        cls.svc = Service(cls.bsdb, cert, key)
        ready = threading.Event()
        threading.Thread(target=cls.svc.serve, args=("127.0.0.1", 0, ready), daemon=True).start()
        ready.wait(10)
        cls.key = p.make_uri("127.0.0.1", cls.svc.port, "ve1", "secret12", "main", p.server_fingerprint("127.0.0.1", cls.svc.port))

    @classmethod
    def tearDownClass(cls):
        cls.svc.stop()

    def setUp(self):
        shutil.rmtree(self.ds.path / "vm", ignore_errors=True)
        shutil.rmtree(self.ds.path / "ct", ignore_errors=True)
        self.hv = FakeHv()
        self.agent = FakeAgent(self.hv)
        self.events = []
        self.ctx = types.SimpleNamespace(
            hv=self.hv, agent=self.agent, tasks=FakeTasks(), db=dbm.Database(Path(tempfile.mkdtemp(dir=_tmp), "t.db")),
            bus=types.SimpleNamespace(broadcast=lambda *a: None, event=lambda *a: self.events.append(a)), require_not_maintenance=lambda: None)
        self.bm = backups.BackupManager(self.ctx)
        self.bm.m = self.hv
        self.srv = self.bm.server(self.bm.save_server({"name": "nas", "key": self.key})["id"])
        env = dict(jobs.ENV)
        env.update({k: os.environ[k] for k in ("SYSTEMROOT", "PATH") if k in os.environ})      # Windows sockets need it
        for patch in (mock.patch.object(jobs, "ENV", env), mock.patch.object(jobs, "check_disk_path", lambda x, w: (x, x.startswith("/dev/")))):
            patch.start()
            self.addCleanup(patch.stop)

    def in_process(self):
        """Workers run in this process, with memory in the place of the disk images."""
        test = self

        class Mem:
            def __init__(self, d):
                data = test.hv.volumes.get(d["path"])
                if data is None:
                    data = test.hv.disks[{"web_0.qcow2": "vda", "web_1": "vdb"}[os.path.basename(d["path"])]]
                self.srv = FakeNbd(data)
                self.nbd = client(self.srv)

            def close(self):
                self.nbd.close()
                self.srv.close()

        def work(job, spec):
            worker._cancel.clear()
            stop = threading.Event()

            def watch():
                while not stop.wait(0.02):
                    if job.cancelled:
                        worker._cancel.set()
            threading.Thread(target=watch, daemon=True).start()
            try:
                return worker.KINDS[spec["kind"]](spec)
            except p.LbtpError as e:
                raise RuntimeError("Cancelled" if e.code == "cancelled" else e.message)
            finally:
                stop.set()
        for patch in (mock.patch.object(jobs, "_work", work), mock.patch.object(worker, "emit", lambda **k: None),
                      mock.patch.object(worker, "open_disk", lambda d, ro: worker.Export(d["port"], d["export"]) if d.get("port") else Mem(d))):
            patch.start()
            self.addCleanup(patch.stop)

    def wait(self, t):
        self.assertTrue(t["done"].wait(60), "the task did not end")
        return t

    def backup(self, **opts):
        return self.wait(self.bm.start_vm(VM, self.srv, backups.options(opts), "root"))

    def snaps(self):
        r = self.bm.of_guest("vm", VM)
        self.assertEqual(r[0]["error"], "")
        return r[0]["snapshots"]

    # -- servers
    def test_server(self):
        s = self.bm.servers()[0]
        self.assertTrue(s["online"])
        self.assertNotIn("secret", s)
        self.assertEqual(s["rights"], "prune")
        for key in ("lbtp://x", self.key.replace("secret12", "wrong-one"), self.key[:-4] + "0000"):
            with self.assertRaises(ValidationError):
                self.svc._fails.clear()
                self.bm.save_server({"name": "other", "key": key})
        self.svc._fails.clear()
        with self.assertRaises(ValidationError):
            self.bm.save_server({"name": "nas", "key": self.key})
        self.assertEqual(self.bm.save_server({"name": "nas2"}, s["id"])["name"], "nas2")
        self.bm.save_job({"name": "j", "server_id": s["id"], "schedule": {"every": "never"}, "selection": {"mode": "all"}})
        with self.assertRaises(HTTPError):
            self.bm.delete_server(s["id"])

    # -- backup
    def test_running_vm_with_the_real_worker_process(self):
        before = {k: bytes(d) for k, d in self.hv.disks.items()}
        t = self.backup()
        self.assertEqual(t["state"], "success", t.get("error"))
        dom = self.hv.doms[VM]
        self.assertEqual(dom.log, ["freeze", "begin", "thaw", "abort"])
        x = ET.fromstring(dom.backup_xml)
        scratch = [e.get("file") for e in x.iter("scratch")]
        self.assertEqual(len(scratch), 2)
        for f in scratch:
            self.assertRegex(f, r"^/lsxve/datastores/ds1/\.lsxve-backup-11111111-\d{8}T\d{6}Z-vd[ab]$")
        snap = self.snaps()[0]
        self.assertEqual((snap["meta"]["name"], snap["meta"]["mode"]), ("web", "live"))
        with self.bm.connect(self.srv) as c:
            r = p.BackupReader(c, "main", "vm", VM, snap["time"])
            for d in ("vda", "vdb"):
                got = b"".join(bytes(n) if b is None else bytes(b) for _, n, b in r.chunks(f"disk-{d}"))
                self.assertEqual(got, before[d], d)                 # the state at the start, not the writes after it
            cfg = bytes(r.blob("config"))
        self.assertNotIn(b"geheim", cfg)

    def test_guest_agent_is_optional(self):
        self.in_process()
        self.hv.doms[VM].agent = False
        self.assertEqual(self.backup()["state"], "success")
        self.assertEqual(self.hv.doms[VM].log, ["begin", "abort"])
        self.assertEqual(self.snaps()[0]["meta"]["mode"], "live, not quiesced")

    def test_second_backup_sends_only_changes(self):
        self.in_process()
        self.hv.doms[VM].state = "shutoff"
        self.assertIn(self.backup()["result"]["stats"]["new_chunks"], (5, 6))      # 5 and the zeros, if no other test sent them
        self.hv.disks["vda"][M + 5] ^= 1
        time.sleep(1.1)
        self.assertEqual(self.backup()["result"]["stats"]["new_chunks"], 1)
        self.assertEqual(self.hv.doms[VM].log, [])
        time.sleep(1.1)
        t = self.backup(keep={"last": 1})
        self.assertIn("2 old backup(s) removed", t["result"]["message"])
        self.assertEqual(len(self.snaps()), 1)

    def test_failure_ends_the_libvirt_job_and_leaves_no_backup(self):
        self.in_process()
        d = self.hv.doms[VM]
        real = d.backupBegin

        def begin(*a):
            real(*a)
            d.nbd.fail_at = M + 1
        d.backupBegin = begin
        t = self.backup()
        self.assertEqual(t["state"], "error")
        self.assertIn("I/O error", t["error"])
        self.assertEqual(d.log[-1], "abort")
        self.assertEqual(self.snaps(), [])
        self.assertEqual(self.bm.running, {})

    def test_refused_vms(self):
        pkg = self.hv.package(VM, "cold")
        self.assertIsNone(backups.why_not(pkg))
        for change, text in (({"shareable": True}, "shared"), ({"datastore": None}, "not in a datastore"), ({"unsupported": "lun"}, "lun")):
            self.assertIn(text, backups.why_not({**pkg, "disks": [{**pkg["disks"][0], **change}]}))
        self.assertIn("shutting-down", backups.why_not({**pkg, "state": "shutting-down"}))

    def test_cancel(self):
        self.in_process()
        d = self.hv.doms[VM]
        real = d.backupBegin

        def begin(*a):
            real(*a)
            d.nbd.on_read = lambda off: time.sleep(0.3)
        d.backupBegin = begin
        t = self.bm.start_vm(VM, self.srv, backups.options({}), "root")
        for _ in range(200):
            if self.bm.running.get(t["id"], {}).get("job"):
                break
            time.sleep(0.01)
        self.bm.cancel(t["id"])
        self.assertEqual((self.wait(t)["state"], t["error"]), ("error", "Cancelled"))
        self.assertEqual(d.log[-1], "abort")
        self.assertEqual(self.snaps(), [])

    # -- restore
    def restore(self, **b):
        s = self.snaps()[-1]
        return self.wait(self.bm.start_restore_vm(self.srv, VM, s["time"], {"datastore": "ds1", **b}, "root"))

    def prepared(self):
        self.in_process()
        self.hv.doms[VM].state = "shutoff"
        self.want = {k: bytes(d) for k, d in self.hv.disks.items()}
        self.assertEqual(self.backup()["state"], "success")
        self.hv.log.clear()

    def restored(self, uuid):
        return {x.find("target").get("dev"): bytes(self.hv.volumes[x.find("source").get("file") or x.find("source").get("dev")])
                for x in ET.fromstring(self.hv.doms[uuid].xml).findall("devices/disk") if x.get("device") == "disk"}

    def test_restore_as_a_copy(self):
        self.prepared()
        with self.assertRaises(ValidationError):                       # the name is taken by the original
            self.restore()
        t = self.restore(name="web2", networks=[{"type": "network", "source": "lab"}])
        self.assertEqual(t["state"], "success", t.get("error"))
        u = t["result"]["uuid"]
        self.assertNotEqual(u, VM)
        self.assertEqual(self.restored(u), self.want)
        x = ET.fromstring(self.hv.doms[u].xml)
        self.assertEqual(x.findtext("name"), "web2")
        self.assertIsNone(x.find("devices/interface/mac"))
        self.assertEqual(x.find("devices/interface/source").get("network"), "lab")
        self.assertIn(("autostart", u, False), self.hv.log)
        self.assertEqual(base64.b64decode(self.agent.state["nvram"]), b"nvram of the vm")
        self.assertEqual(set(self.hv.doms), {VM, u})                    # nothing of the check is left

    def test_restore_on_volumes_overwrites_old_data(self):
        self.prepared()
        t = self.restore(name="web3", datastore="vg0")
        self.assertEqual(t["state"], "success", t.get("error"))
        self.assertEqual(self.restored(t["result"]["uuid"]), self.want)

    def test_restore_of_a_deleted_vm_keeps_its_identity(self):
        self.prepared()
        del self.hv.doms[VM]
        t = self.restore()
        self.assertEqual((t["state"], t["result"]["uuid"]), ("success", VM))
        self.assertIn("52:54:00:aa:bb:cc", self.hv.doms[VM].xml)

    def test_replace(self):
        self.prepared()
        self.hv.volumes["/lsxve/datastores/ds1/web_0.qcow2"] = bytearray(5)
        self.hv.doms[VM].state = "running"
        with self.assertRaisesRegex(HTTPError, "power off"):
            self.restore(replace=True)
        self.hv.doms[VM].state = "shutoff"
        t = self.restore(replace=True)
        self.assertEqual(t["state"], "success", t.get("error"))
        self.assertEqual(self.restored(VM), self.want)
        self.assertIn(("delete", "web", False), self.hv.log)
        self.assertIn(("volume", "/lsxve/datastores/ds1/web_0.qcow2"), self.hv.log)
        self.assertGreater(self.hv.log.index(("volume", "/lsxve/datastores/ds1/web_0.qcow2")), self.hv.log.index(("define", "web")))

    def test_failed_replace_puts_the_old_vm_back(self):
        self.prepared()
        self.hv.fail_define = "web"
        t = self.restore(replace=True)
        self.assertEqual(t["state"], "error")
        self.assertIn("/web_0.qcow2", self.hv.doms[VM].xml)
        self.assertEqual(self.hv.volumes, {})                           # only the new disks were removed
        self.assertNotIn(("volume", "/lsxve/datastores/ds1/web_0.qcow2"), self.hv.log)

    def test_powered_on_meanwhile(self):
        self.prepared()
        real = self.hv.delete_vm

        def delete(uuid, disks):
            if uuid == VM:
                raise RuntimeError("Power off the VM before deleting it")
            real(uuid, disks)
        self.hv.delete_vm = delete
        t = self.restore(replace=True)
        self.assertIn("Power off", t["error"])
        self.assertIn(VM, self.hv.doms)
        self.assertEqual(self.hv.volumes, {})

    def test_describe(self):
        self.prepared()
        d = self.bm.describe(self.srv, "vm", VM, self.snaps()[0]["time"])
        self.assertEqual((d["name"], d["exists"], len(d["disks"]), d["nics"][0]["source"]), ("web", "web", 2, "default"))

    # -- jobs
    def test_job(self):
        self.in_process()
        self.hv.doms[VM].state = "shutoff"
        gone = "99999999-2222-4333-8444-555555555555"
        with self.assertRaises(ValidationError):
            self.bm.save_job({"name": "n", "server_id": self.srv["id"], "schedule": {"every": "never"}, "selection": {"mode": "selected"}})
        j = self.bm.save_job({"name": "night", "server_id": self.srv["id"], "schedule": {"every": "day", "at": "02:00"},
                              "selection": {"mode": "selected", "vms": [VM, gone]}, "options": {"keep": {"daily": 7}}})
        self.assertGreater(j["next_run"], time.time())
        self.ctx.db.execute("UPDATE backup_jobs SET next_run=1")
        self.bm.tick()
        for _ in range(300):
            if not self.bm.jobs_running:
                break
            time.sleep(0.05)
        j = self.bm.jobs()[0]
        self.assertEqual(j["last_state"], "error")
        self.assertTrue(j["last_message"].startswith("1 of 2 backed up"), j["last_message"])
        self.assertGreater(j["next_run"], time.time())
        self.assertEqual(len(self.snaps()), 1)
        self.assertEqual(self.events[-1][:2], ("error", "backup"))
        self.assertEqual(self.bm.guests({"mode": "all", "vms": [VM], "cts": []}), [("ct", "proxy", "proxy")])

    def test_interrupted_job_is_marked(self):
        self.bm.save_job({"name": "n", "server_id": self.srv["id"], "schedule": {"every": "never"}, "selection": {"mode": "all"}})
        self.ctx.db.execute("UPDATE backup_jobs SET last_state='running'")
        backups.BackupManager(self.ctx)
        self.assertEqual(self.bm.jobs()[0]["last_state"], "error")

    # -- containers
    def test_container_files(self):
        tar = next((t for t in (shutil.which("tar"), "C:/Program Files/Git/usr/bin/tar.exe") if t and os.path.exists(t) and
                    b"GNU tar" in subprocess.run([t, "--version"], capture_output=True).stdout), None)
        if not tar:
            self.skipTest("GNU tar not found")
        src, dst = Path(tempfile.mkdtemp(dir=_tmp)), Path(tempfile.mkdtemp(dir=_tmp))
        r = random.Random(8)
        for i in range(60):
            f = src / f"d{i % 5}" / f"f{i}"
            f.parent.mkdir(exist_ok=True)
            f.write_bytes(r.randbytes(r.randrange(200000)))
        (src / "big").write_bytes(r.randbytes(6 * M + 3))
        plain = [a for a in worker.TAR_CREATE if "acls" not in a and "xattr" not in a]
        spec = {k: self.srv[k] for k in ("address", "port", "fingerprint", "token", "secret", "datastore")}
        ref = {"type": "ct", "id": "abcdef01-proxy", "time": "20260101T000000Z", "meta": {"name": "proxy"}}
        local = ["--force-local"] if os.name == "nt" else []
        worker._cancel.clear()
        with mock.patch.multiple(worker, TAR=tar, ENV=None, TAR_CREATE=local + plain, emit=lambda **k: None,
                                 TAR_EXTRACT=local + ["--extract", "--file=-"]):
            a = worker.backup_tree({"server": spec, "backup": ref, "root": src.as_posix()})
            (src / "d0" / "f0new").write_bytes(b"new")
            b = worker.backup_tree({"server": spec, "backup": {**ref, "time": "20260102T000000Z"}, "root": src.as_posix()})
            self.assertGreater(a["stats"]["new_chunks"], 5)
            self.assertLessEqual(b["stats"]["new_chunks"], 2)
            worker.restore_tree({"server": spec, "backup": {**ref, "time": "20260102T000000Z"}, "root": dst.as_posix()})
            with self.assertRaisesRegex(worker.WorkError, "tar failed"):
                worker.backup_tree({"server": spec, "backup": {**ref, "time": "20260103T000000Z"}, "root": (src / "none").as_posix()})
        want, got = ({str(f.relative_to(d)): f.read_bytes() for d2 in [d] for f in d2.rglob("*") if f.is_file()} for d in (src, dst))
        self.assertEqual(got, want)
        self.assertEqual(self.ds.times("ct", "abcdef01-proxy"), ["20260101T000000Z", "20260102T000000Z"])


class Containers(unittest.TestCase):
    """What the agent does around the transfer: the container always goes on, and is replaced only by a complete one."""
    SRV = {"address": "10.0.0.5", "port": 8471, "fingerprint": "a" * 64, "token": "t", "secret": "s" * 20, "datastore": "main"}
    REF = {"type": "ct", "id": "abcdef01-proxy", "time": "20260101T000000Z"}

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(dir=_tmp))
        self.state, self.log, self.work = "running", [], []
        self.broken = None
        lxc = jobs.lxc

        def action(name, what):
            self.log.append(what)
            self.state = {"freeze": "frozen", "unfreeze": "running", "shutdown": "stopped", "start": "running"}[what]

        def work(job, spec):
            self.work.append((self.state, spec))
            if self.broken:
                raise RuntimeError(self.broken)
            if spec["kind"] == "restore_tree":
                Path(spec["root"], "new").write_text("new")
            return {"size": 1}

        def delete(name):
            self.log.append("delete")
            shutil.rmtree(self.base / name)

        @contextlib.contextmanager
        def rootfs(name):
            yield self.base / name / "rootfs"
        self.make("proxy", "dir:/x")
        for k, f in {"_need_ready": lambda n: n, "_state": lambda n: self.state, "action": action, "_dir": lambda n: self.base / n,
                     "_info": lambda n: {"pid": 4711}, "_rootfs_dir": rootfs, "_require_lxc": lambda: None, "_bridges": lambda: ["br0"],
                     "_exists": lambda n: (self.base / n).exists(), "lxcpath": lambda: str(self.base), "delete": delete,
                     "_need_stopped": self.need_stopped, "_write_meta": lambda n, m: self.log.append(("meta", n)),
                     "set_keys": lambda n, c: self.log.append(("keys", n)),
                     "_base_config": lambda *a, **k: "lxc.net.0.hwaddr = 00:16:3e:00:00:01\n"}.items():
            p = mock.patch.object(lxc, k, f)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(jobs, "_work", work)
        p.start()
        self.addCleanup(p.stop)

    def need_stopped(self, name, why):
        if self.state != "stopped":
            raise jobs.lxc.CtError("conflict", f"stop {name} to {why}")

    def make(self, name, rootfs):
        (self.base / name / "rootfs").mkdir(parents=True, exist_ok=True)
        (self.base / name / "rootfs" / "old").write_text("old")
        (self.base / name / "config").write_text(f"lxc.rootfs.path = {rootfs}\n")

    def end(self, job):
        t = time.monotonic() + 20
        while (r := jobs.poll(job["id"]))["state"] == "running":
            self.assertLess(time.monotonic(), t)
            time.sleep(.01)
        return r

    def test_frozen_or_stopped_while_the_files_are_read(self):
        for mode, held, log in (("suspend", "frozen", ["freeze", "unfreeze"]), ("stop", "stopped", ["shutdown", "start"])):
            for fail in (None, "server gone"):
                self.state, self.log, self.work, self.broken = "running", [], [], fail
                r = self.end(jobs.start_ct("proxy", self.SRV, self.REF, mode))
                self.assertEqual(r["state"], "failed" if fail else "done", (mode, r))
                self.assertEqual((self.work[0][0], self.log, self.state), (held, log, "running"))

    def test_container_that_was_not_running_stays_so(self):
        for st in ("stopped", "frozen"):
            self.state, self.log = st, []
            self.assertEqual(self.end(jobs.start_ct("proxy", self.SRV, self.REF))["state"], "done")
            self.assertEqual((self.log, self.state), ([], st))

    def test_disk_image_of_a_running_container_is_not_mounted_twice(self):
        self.make("proxy", "loop:/x/rootdev")
        self.assertEqual(self.end(jobs.start_ct("proxy", self.SRV, self.REF))["state"], "done")
        self.assertEqual(self.work[0][1]["root"], "/proc/4711/root/")
        self.assertTrue(self.work[0][1]["own_fs"])

    def test_restore(self):
        spec = {"bridge": "br0", "mac": "00:16:3e:12:34:56"}
        self.assertEqual(self.end(jobs.restore_ct("copy", self.SRV, self.REF, spec))["state"], "done")
        cfg = (self.base / "copy" / "config").read_text()
        self.assertIn("lxc.net.0.hwaddr = 00:16:3e:12:34:56", cfg)
        self.assertIn(f"lxc.rootfs.path = dir:{self.base / 'copy' / 'rootfs'}", cfg)
        self.assertEqual((self.base / "copy" / "rootfs" / "new").read_text(), "new")
        self.assertEqual(sorted(x.name for x in self.base.iterdir()), ["copy", "proxy"])
        with self.assertRaises(jobs.lxc.CtError):
            jobs.restore_ct("proxy", self.SRV, self.REF, spec)
        with self.assertRaises(ValidationError):
            jobs.restore_ct("other", self.SRV, self.REF, {"bridge": "br9"})

    def test_replace_only_with_a_complete_backup(self):
        with self.assertRaises(jobs.lxc.CtError):                       # still running
            jobs.restore_ct("proxy", self.SRV, self.REF, {"bridge": "br0"}, True)
        self.state, self.broken = "stopped", "chunk is damaged"
        self.assertEqual(self.end(jobs.restore_ct("proxy", self.SRV, self.REF, {"bridge": "br0"}, True))["state"], "failed")
        self.assertEqual([x.name for x in self.base.iterdir()], ["proxy"])
        self.assertTrue((self.base / "proxy" / "rootfs" / "old").exists())
        self.assertNotIn("delete", self.log)
        self.broken = None
        self.assertEqual(self.end(jobs.restore_ct("proxy", self.SRV, self.REF, {"bridge": "br0"}, True))["state"], "done")
        self.assertEqual([x.name for x in (self.base / "proxy" / "rootfs").iterdir()], ["new"])


class Checks(unittest.TestCase):
    def test_job_checks(self):
        srv = {"address": "10.0.0.5", "port": 8471, "fingerprint": "a" * 64, "token": "t", "secret": "s" * 20, "datastore": "main"}
        ref = {"type": "vm", "id": VM, "time": "20260101T000000Z"}
        for d in ({"name": "vda", "path": "/etc/shadow", "format": "raw"}, {"name": "vda", "path": "/dev/sda", "format": "raw"},
                  {"name": "x/y", "path": "/lsxve/datastores/a", "format": "raw"}, {"name": "vda", "port": 22}):
            with self.assertRaises((ValidationError, OSError), msg=str(d)):
                jobs.start_disks(srv, ref, [d])
        with self.assertRaises(ValidationError):                        # a port is never written to
            jobs.start_disks(srv, ref, [{"name": "vda", "port": 49152}], restore=True)
        for bad in ({"fingerprint": "zz"}, {"datastore": "../x"}, {"address": "a b"}):
            with self.assertRaises(ValidationError):
                jobs.start_disks({**srv, **bad}, ref, [{"name": "vda", "port": 49152}])

    def test_secrets_are_not_logged(self):
        text = (ROOT / "src/lsxve/agent/server.py").read_text(encoding="utf-8")
        s = re.search(r"_SECRET_ARGS = \{(.*?)\}   #", text, re.S).group(1)
        self.assertIn('"secret"', s)
        self.assertIn('"blobs"', s)

    def test_options(self):
        self.assertEqual(backups.options({"keep": {"last": 3, "daily": 0}})["keep"], {"last": 3})
        for bad in ({"keep": {"last": -1}}, {"ct_mode": "x"}, {"limit_mib": -5}):
            with self.assertRaises(ValidationError):
                backups.options(bad)


if __name__ == "__main__":
    unittest.main()
