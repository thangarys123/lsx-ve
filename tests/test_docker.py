# SPDX-License-Identifier: GPL-2.0-only
"""Docker containers (lsxve.ct.docker) against a stand-in for Podman's API: python -m unittest tests/test_docker.py"""
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from fake_podman import FakePodman, frame, hexid  # noqa: E402
from lsxve.common.validate import ValidationError  # noqa: E402
from lsxve.ct import docker, lxc  # noqa: E402

NGINX = "docker.io/library/nginx:latest"


class Base(unittest.TestCase):
    def setUp(self):
        self.p = FakePodman()
        for m in (mock.patch.object(docker, "_connect", self.p.connect), mock.patch.object(docker, "_ready", True),
                  mock.patch.object(docker, "available", lambda: True), mock.patch.object(docker, "START_CHECK_SECONDS", 0),
                  mock.patch.object(lxc, "validate_mounts", lambda x: [{"readonly": False, **m} for m in x or []])):
            m.start()
            self.addCleanup(m.stop)
        self.addCleanup(self.p.close)

    def create(self, name="web", image="nginx", **kw):
        return docker.create({"name": name, "image": image, "created_by": "root", **kw})


class Names(unittest.TestCase):
    def test_image_references(self):
        d = "sha256:" + "a" * 64
        for given, want in (("nginx", NGINX), ("nginx:1.27", "docker.io/library/nginx:1.27"),
                            ("docker.io/nginx", NGINX), ("index.docker.io/library/nginx", NGINX),
                            ("grafana/grafana", "docker.io/grafana/grafana:latest"), ("ghcr.io/a/b:v1", "ghcr.io/a/b:v1"),
                            ("localhost:5000/x", "localhost:5000/x:latest"), ("nginx:1.27@" + d, "docker.io/library/nginx@" + d)):
            self.assertEqual(docker.normalize_image(given), want)
            self.assertEqual(docker.normalize_image(want), want)
        for bad in ("", "Nginx", "a b", "http://x/y", "../x", "nginx:", "-x", "a//b", "nginx@sha256:1", "x\ny", "nginx?a=b",
                    "example.com/", None, 5):
            with self.assertRaises(ValidationError, msg=repr(bad)):
                docker.normalize_image(bad)


class Spec(Base):
    def test_defaults_and_errors(self):
        s = docker.validate_spec({"name": "web", "image": "nginx"})
        self.assertEqual((s["image"], s["network"], s["restart"], s["env"], s["memory_mib"]), (NGINX, "nat", "unless-stopped", {}, 0))
        ok = {"name": "web", "image": "nginx"}
        for bad in ({"name": "a b"}, {"name": "web-lsxve-old"}, {"command": "echo 'x"}, {"env": {"A B": "x"}}, {"env": {"A": "x\ny"}},
                    {"env": ["A=x"]}, {"ports": [{"host_port": 0, "container_port": 80}]},
                    {"ports": [{"host_port": 443, "container_port": 443}]}, {"ports": [{"host_port": 22, "container_port": 22}]},
                    {"ports": [{"host_port": 8080, "container_port": 80}] * 2},
                    {"network": "host", "ports": [{"host_port": 8080, "container_port": 80}]}, {"network": "br0"},
                    {"volumes": [{"volume": "/etc", "target": "/x"}]}, {"volumes": [{"volume": "v", "target": "/proc/x"}]},
                    {"volumes": [{"volume": "v", "target": "/a/../../b"}]}, {"volumes": [{"volume": "v", "target": "/x:rw"}]},
                    {"volumes": [{"volume": "a", "target": "/x"}, {"volume": "b", "target": "/x/"}]},
                    {"volumes": [{"volume": "a", "target": "/x"}], "mounts": [{"source": "/srv/a", "target": "/x"}]},
                    {"memory_mib": 4}, {"cpus": -1}, {"cpus": True}, {"cpus": 0.01}, {"restart": "maybe"}, {"tty": 1}):
            with self.assertRaises(ValidationError, msg=repr(bad)):
                docker.validate_spec({**ok, **bad})
        # 53/udp next to 53/tcp is no duplicate, and the host's own TCP ports are free for UDP
        docker.validate_spec({**ok, "ports": [{"host_port": 443, "container_port": 443, "protocol": "udp"},
                                              {"host_port": 53, "container_port": 53}, {"host_port": 53, "container_port": 53, "protocol": "udp"}]})

    def test_container_storage_cannot_be_mounted(self):
        with mock.patch.object(docker, "graphroot", lambda: "/lsxve/datastores/datastore1/docker"), \
                mock.patch.object(docker.os.path, "realpath", lambda p: p):
            for src in ("/lsxve/datastores/datastore1/docker", "/lsxve/datastores/datastore1/docker/volumes", "/lsxve/datastores/datastore1"):
                with self.assertRaises(ValidationError):
                    docker.validate_spec({"name": "web", "image": "nginx", "mounts": [{"source": src, "target": "/x"}]})
            docker.validate_spec({"name": "web", "image": "nginx", "mounts": [{"source": "/lsxve/datastores/datastore1/docker-data", "target": "/x"}]})

    def test_request_body(self):
        s = docker.validate_spec({"name": "web", "image": "nginx", "command": "nginx -g 'daemon off;'", "env": {"A": "b=c"},
                                  "ports": [{"host_port": 8080, "container_port": 80}, {"host_port": 8081, "container_port": 80}],
                                  "volumes": [{"volume": "data", "target": "/data", "readonly": True}], "memory_mib": 256, "cpus": 0.5})
        b = docker._body(s, "root")
        h = b["HostConfig"]
        self.assertEqual(b["Cmd"], ["nginx", "-g", "daemon off;"])
        self.assertEqual(b["Env"], ["A=b=c"])
        self.assertEqual(h["PortBindings"], {"80/tcp": [{"HostIp": "", "HostPort": "8080"}, {"HostIp": "", "HostPort": "8081"}]})
        self.assertEqual(h["Binds"], ["data:/data:ro"])
        self.assertEqual((h["Memory"], h["MemorySwap"], h["NanoCpus"], h["NetworkMode"]), (268435456, 268435456, 500_000_000, "lsxve"))
        self.assertEqual(json.loads(b["Labels"][docker.LABEL]), s)
        self.assertNotIn("SecurityOpt", h)
        self.assertFalse({"Privileged", "Devices", "CapAdd", "PidMode"} & set(h))
        self.assertNotIn("Cmd", docker._body(docker.validate_spec({"name": "w", "image": "nginx"}), ""))   # the image's own command
        m = docker._body({**s, "mounts": [{"source": "/srv/www", "target": "/www", "readonly": False}]}, "")
        self.assertEqual(m["HostConfig"]["SecurityOpt"], ["label=disable"])
        self.assertIn("/srv/www:/www:rw", m["HostConfig"]["Binds"])


class Containers(Base):
    def test_create_downloads_the_image_and_starts(self):
        seen = []
        real = docker._report
        with mock.patch.object(docker, "_report", lambda k, p, t: (seen.append((k, p)), real(k, p, t))):
            r = self.create(ports=[{"host_port": 8080, "container_port": 80}], env={"PW": "x"}, memory_mib=128)
        self.assertEqual(r["message"], "Container web created")
        self.assertTrue(all(k == "web" for k, _ in seen))
        self.assertEqual([p for _, p in seen], sorted(p for _, p in seen))       # never backwards
        self.assertEqual(docker.progress("web"), {"percent": 0, "text": ""})      # nothing left behind
        self.assertIn("lsxve", self.p.networks)
        c = docker.list_containers()[0]
        self.assertEqual((c["name"], c["state"], c["managed"], c["memory_mib"], c["memory_used"]), ("web", "running", True, 128, 42 * 1048576))
        self.assertEqual(c["ports"], [{"host_port": 8080, "container_port": 80, "protocol": "tcp"}])
        self.assertNotIn("PW", json.dumps(c))                                     # the list never shows variables
        d = docker.get("web")
        self.assertEqual((d["spec"]["env"], d["created_by"], d["network"], d["restart"]), ({"PW": "x"}, "root", "nat", "unless-stopped"))
        self.assertEqual(d["command"], "/entrypoint.sh run 'daemon off;'")
        with self.assertRaises(lxc.CtError) as e:
            self.create()
        self.assertEqual(e.exception.kind, "conflict")

    def test_no_download_when_the_image_is_there(self):
        self.p.add_image(NGINX)
        self.create()
        self.assertFalse([r for r in self.p.requests if r[1] == "/images/create"])

    def test_download_errors(self):
        for image, text in (("missing", "manifest unknown"), ("broken", "unexpected EOF")):
            with self.assertRaises(lxc.CtError) as e:
                self.create(image=image)
            self.assertIn(text, e.exception.message)
        self.assertEqual(self.p.containers, {})

    def test_registry_login_is_used_and_not_kept(self):
        ref = "registry.example.com/app:1"
        self.p.registry_users[ref] = ("bob", "s3cret")
        with self.assertRaises(lxc.CtError):
            self.create(image=ref)
        self.create(image=ref, registry={"username": "bob", "password": "s3cret"})
        self.assertNotIn("s3cret", json.dumps(self.p.containers["web"]["body"]))

    def test_start_problems_are_reported(self):
        self.p.busy_ports.add(8080)
        with self.assertRaises(lxc.CtError) as e:
            self.create(ports=[{"host_port": 8080, "container_port": 80}])
        self.assertIn("created but could not be started: a published port is already used", e.exception.message)
        self.assertEqual(docker.get("web")["state"], "created")
        self.p.exits.add("docker.io/library/alpine:latest")
        self.assertIn("stopped right away with exit code 1", self.create("a", "alpine")["message"])

    def test_actions_and_logs(self):
        self.create(start=False)
        self.assertEqual(docker.logs("web")["text"], "")
        for a, st in (("start", "running"), ("pause", "paused"), ("unpause", "running"), ("restart", "running"), ("stop", "stopped"),
                      ("stop", "stopped"), ("start", "running"), ("kill", "stopped")):
            self.assertEqual(docker.action("web", a)["state"], st, a)
        self.assertEqual(docker.logs("web")["text"], "listening on port 80\nwarning: no configuration\n")
        self.assertEqual(docker.logs("web", tail=1)["text"], "warning: no configuration\n")
        self.create("term", tty=True)
        self.assertEqual(docker.logs("term", tail=1)["text"], "warning: no configuration\n")
        with self.assertRaises(ValidationError):
            docker.action("web", "exec")
        self.assertEqual(docker.demux(frame(1, "a") + frame(2, "ž") + b"\1\0"), "až".encode())

    def test_name_must_match_exactly(self):
        self.create()
        for n in (self.p.containers["web"]["id"][:12], "nope"):         # Podman itself accepts the beginning of an ID
            with self.assertRaises(lxc.CtError) as e:
                docker.delete(n)
            self.assertEqual(e.exception.kind, "not_found")
        with self.assertRaises(ValidationError):
            docker.get("../images")
        self.assertIn("web", self.p.containers)

    def test_delete_keeps_named_volumes(self):
        self.p.image_volumes[NGINX] = ["/cache"]
        for vols in (False, True):
            self.create(volumes=[{"volume": "data", "target": "/data"}])
            docker.delete("web", volumes=vols)
            self.assertIn("data", self.p.volumes)
        self.assertEqual(len(self.p.volumes), 2)                        # data and the unnamed one of the first round


class Recreate(Base):
    def test_change_keeps_everything_else(self):
        self.p.image_volumes[NGINX] = ["/cache"]
        self.create(env={"A": "1"}, ports=[{"host_port": 8080, "container_port": 80}], volumes=[{"volume": "data", "target": "/data"}])
        before = docker.get("web")
        docker.recreate("web", {"memory_mib": 512})
        after = docker.get("web")
        self.assertNotEqual(before["id"], after["id"])
        self.assertEqual({**before["spec"], "memory_mib": 512}, after["spec"])
        self.assertEqual((after["state"], after["memory_mib"], after["created_by"]), ("running", 512, "root"))
        self.assertEqual(before["mounts"], after["mounts"])             # also the volume nobody named
        self.assertEqual(list(self.p.containers), ["web"])

    def test_stopped_stays_stopped(self):
        self.create(start=False)
        docker.recreate("web", {"description": "x"})
        self.assertEqual(docker.get("web")["state"], "created")

    def test_newest_image(self):
        self.create()
        old = docker.get("web")["image_id"]
        docker.recreate("web", pull=True)
        self.assertNotEqual(docker.get("web")["image_id"], old)
        self.assertEqual(docker.get("web")["image"], NGINX)

    def test_failure_puts_the_old_container_back(self):
        self.create(ports=[{"host_port": 8080, "container_port": 80}])
        before = docker.get("web")
        self.p.busy_ports.add(9090)
        for changes in ({"ports": [{"host_port": 9090, "container_port": 80}]}, {"image": "missing"}):
            with self.assertRaises(lxc.CtError):
                docker.recreate("web", changes)
            now = docker.get("web")
            self.assertEqual((now["id"], now["state"], now["spec"]), (before["id"], "running", before["spec"]))
            self.assertEqual(list(self.p.containers), ["web"])

    def test_only_own_containers_and_known_settings(self):
        self.create()
        with self.assertRaises(ValidationError):
            docker.recreate("web", {"privileged": True})
        self.p.containers["web"]["body"]["Labels"] = {}
        self.assertFalse(docker.list_containers()[0]["managed"])
        self.assertIsNone(docker.get("web")["spec"])
        with self.assertRaises(lxc.CtError) as e:
            docker.recreate("web", {"memory_mib": 64})
        self.assertEqual(e.exception.kind, "conflict")

    def test_interrupted_edit_is_repaired(self):
        self.create("a")
        self.create("b")
        docker._raw("POST", docker._c("a", "rename"), {"name": "a" + docker.OLD_SUFFIX})      # crash before the new one existed
        old_b = self.p.containers["b"]["id"]
        docker._raw("POST", docker._c("b", "rename"), {"name": "b" + docker.OLD_SUFFIX})
        self.create("b")                                                                     # crash before the old one was removed
        docker.recover()
        self.assertEqual(sorted(self.p.containers), ["a", "b"])
        self.assertNotEqual(self.p.containers["b"]["id"], old_b)


class ImagesAndVolumes(Base):
    def test_images(self):
        self.create()
        docker.image_pull("redis")
        self.p.images["docker.io/library/redis:7"] = self.p.images["docker.io/library/redis:latest"]
        used, free = [next(i for i in docker.images() if i["used_by"] == u) for u in (["web"], [])]
        with self.assertRaises(lxc.CtError) as e:
            docker.image_delete(used["id"])
        self.assertIn("web", e.exception.message)
        self.assertEqual(len(free["tags"]), 2)
        docker.image_delete(free["id"])                                 # every tag of the image
        self.assertEqual(list(self.p.images), [NGINX])
        docker.image_pull("redis")
        self.assertEqual(docker.image_prune()["deleted"], 1)
        self.assertEqual(list(self.p.images), [NGINX])
        for bad in ("nginx", "a" * 63, "../containers/web"):
            with self.assertRaises(ValidationError):
                docker.image_delete(bad)

    def test_volumes(self):
        self.create(volumes=[{"volume": "data", "target": "/data"}])
        self.assertEqual([(x["name"], x["used_by"], x["unnamed"]) for x in docker.volumes()], [("data", ["web"], False)])
        with self.assertRaises(lxc.CtError):
            docker.volume_delete("data")
        docker.delete("web")
        docker.volume_delete("data")
        self.assertEqual(docker.volumes(), [])


class Console(Base):
    def open(self, name):
        """open_console() with the socket itself instead of its number (a socket is no file on Windows)."""
        kept = []
        with mock.patch.object(socket.socket, "detach", lambda s: kept.append(s) or 7):
            info, fd = docker.open_console(name, 100, 30)
        self.assertEqual(fd, 7)
        return info, kept[0]

    def test_shell(self):
        self.create()
        info, s = self.open("web")
        s.settimeout(5)
        self.assertEqual(s.recv(100), b"/ # ")                          # nothing after the HTTP header was swallowed
        s.sendall(b"ls\r")
        self.assertEqual(s.recv(100), b"ls\r\n/ # ")
        s.close()
        self.assertEqual(info["exec"], hexid("execweb"))
        start = next(r for r in self.p.requests if r[1].endswith("/start") and r[1].startswith("/exec"))
        self.assertEqual((start[3]["w"], start[3]["h"], start[3]["Tty"]), (100, 30, True))
        docker.console_resize(info["exec"], 120, 40)
        self.assertEqual(self.p.requests[-1][2], {"w": "120", "h": "40"})
        self.assertEqual(docker.console_close(info["exec"]), {})
        with self.assertRaises(ValidationError):
            docker.console_resize("../x", 80, 24)

    def test_no_shell_or_not_running(self):
        self.create("s", "scratchy/scratch")
        with self.assertRaises(lxc.CtError) as e:
            docker.open_console("s")
        self.assertIn("contains no shell", e.exception.message)
        docker.action("s", "stop")
        with self.assertRaises(lxc.CtError) as e:
            docker.open_console("s")
        self.assertIn("not running", e.exception.message)


class HostSetup(unittest.TestCase):
    CONF = '[storage]\ndriver = "overlay"\nrunroot = "/run/containers/storage"\n# graphroot = "/old"\ngraphroot = "/var/lib/containers/storage"\n'

    def test_storage_conf(self):
        self.assertEqual(docker.graphroot(self.CONF), "/var/lib/containers/storage")
        self.assertEqual(docker.graphroot("[storage]\n"), docker.DEFAULT_GRAPHROOT)
        new = docker.with_graphroot(self.CONF, "/lsxve/datastores/datastore1/docker")
        self.assertEqual(docker.graphroot(new), "/lsxve/datastores/datastore1/docker")
        self.assertIn('# graphroot = "/old"\n', new)
        self.assertEqual(new.count("\n"), self.CONF.count("\n"))

    def test_storage_moves_only_from_the_stock_setting(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            conf, stock, ds = td / "storage.conf", td / "stock", td / "ds"
            (ds / "datastore1").mkdir(parents=True)
            text = self.CONF.replace("/var/lib/containers/storage", stock.as_posix())
            conf.write_text(text)
            runs = []
            with mock.patch.object(docker, "STORAGE_CONF", conf), mock.patch.object(docker, "DEFAULT_GRAPHROOT", stock.as_posix()), \
                    mock.patch.object(docker.config, "DATASTORE_ROOT", ds), mock.patch.object(docker.proc, "which", lambda p: True), \
                    mock.patch.object(docker.proc, "run", lambda argv, **k: runs.append(argv)):
                docker._setup_storage()                                 # datastore1 is not a datastore
                self.assertEqual(conf.read_text(), text)
                (ds / "datastore1" / ".lsxve-datastore").write_text("")
                (stock / "overlay").mkdir(parents=True)
                docker._setup_storage()                                 # Podman was already used
                self.assertEqual(conf.read_text(), text)
                (stock / "overlay").rmdir()
                docker._setup_storage()
                want = (ds / "datastore1" / "docker").as_posix()
                self.assertEqual(docker.graphroot(), want)
                self.assertEqual(runs[0], ["/usr/sbin/semanage", "fcontext", "-a", "-e", stock.as_posix(), want])
                runs.clear()
                docker._setup_storage()                                 # not again, and never over an own value
                self.assertEqual(runs, [])

    def test_agent_operations(self):
        src = (ROOT / "src/lsxve/agent/server.py").read_text(encoding="utf-8")
        for op in ("list", "get", "logs", "progress", "images", "volumes", "console_resize", "console_close"):
            self.assertRegex(src, r'READ_ONLY = \{[^}]*"docker\.%s"' % op)
        self.assertIn('"command", "env"}', src)                                    # variables never reach the log
        routes = (ROOT / "src/lsxve/api/routes_docker.py").read_text(encoding="utf-8")
        self.assertIn('SECRET_FIELDS = ("env", "command", "spec")', routes)
        pk = json.loads((ROOT / "build/packages.json").read_text())
        self.assertIn("podman", pk["packages"])
        self.assertIn("podman", pk["host_packages"])


if __name__ == "__main__":
    unittest.main()
