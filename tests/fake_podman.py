# SPDX-License-Identifier: GPL-2.0-only
"""A small stand-in for Podman's Docker-compatible API, for the unit tests and for trying the web
console without a host. It follows the request and answer formats of Podman 5.8 (pkg/api/handlers/compat)
as far as lsxve.ct.docker uses them, listens on a TCP port instead of a Unix socket, and runs nothing."""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import re
import socket
import struct
import threading
import time
import urllib.parse


def hexid(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def frame(stream: int, text: str) -> bytes:
    b = text.encode()
    return bytes([stream, 0, 0, 0]) + struct.pack(">I", len(b)) + b


class FakePodman:
    def __init__(self):
        self.containers: dict = {}          # name -> container
        self.images: dict = {}              # reference -> image id
        self.volumes: dict = {}
        self.networks: set = set()
        self.image_volumes: dict = {}       # reference -> [paths] (VOLUME of the image)
        self.fail_start: dict = {}          # image reference -> error message
        self.exits: set = set()             # image references whose container ends at once
        self.busy_ports: set = set()
        self.registry_users: dict = {}      # reference -> (user, password)
        self.requests: list = []
        self.pull_delay = 0.0
        self.serial = 0
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                url = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(url.query))
                path = urllib.parse.unquote(re.sub(r"^/v[0-9.]+", "", url.path))
                body = json.loads(raw) if raw else None
                fake.requests.append((self.command, path, q, body))
                fake.handle(self, self.command, path, q, body)
            do_GET = do_POST = do_DELETE = _go

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def connect(self, timeout: float) -> socket.socket:
        return socket.create_connection(self.server.server_address, timeout=timeout)

    # -- answers
    @staticmethod
    def send(h, code: int, obj=None, raw: bytes = b""):
        data = json.dumps(obj).encode() if obj is not None else raw
        h.send_response(code)
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        if code not in (204, 304):
            h.wfile.write(data)

    def error(self, h, code: int, msg: str):
        self.send(h, code, {"cause": msg, "message": msg, "response": code})

    def chunks(self, h, lines):
        h.send_response(200)
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        for x in lines:
            b = (json.dumps(x) + "\n").encode()
            h.wfile.write(b"%x\r\n%s\r\n" % (len(b), b))
            h.wfile.flush()
            time.sleep(self.pull_delay)
        h.wfile.write(b"0\r\n\r\n")

    # -- state
    def add_image(self, ref: str, size: int = 50 * 1048576):
        self.serial += 1
        self.images[ref] = {"id": "sha256:" + hexid(f"{ref}{self.serial}"), "size": size, "created": int(time.time()) - 86400}

    def find(self, name: str):
        for c in self.containers.values():
            if c["name"] == name or c["id"].startswith(name):
                return c
        return None

    def handle(self, h, method, path, q, body):
        parts = path.strip("/").split("/")
        if path == "/version":
            return self.send(h, 200, {"Version": "5.8.5"})
        if path == "/libpod/containers/stats":
            return self.send(h, 200, {"Error": None, "Stats": [
                {"ContainerID": c["id"], "Name": c["name"], "CPUNano": 5_000_000_000, "MemUsage": 42 * 1048576}
                for c in self.containers.values() if c["state"] == "running"]})
        if parts[0] == "containers":
            return self.containers_api(h, method, parts[1:], q, body)
        if parts[0] == "images":
            return self.images_api(h, method, path, q)
        if parts[0] == "exec":
            return self.exec_api(h, method, parts[1], parts[2], q, body)
        if parts[0] == "networks":
            if method == "POST":
                self.networks.add(body["Name"])
                return self.send(h, 201, {"Id": hexid(body["Name"]), "Warning": ""})
            if parts[1] not in self.networks:
                return self.error(h, 404, "network not found")
            return self.send(h, 200, {"Name": parts[1]})
        if parts[0] == "volumes":
            if method == "DELETE":
                n = parts[1]
                if n not in self.volumes:
                    return self.error(h, 404, "no such volume")
                if any(m.get("Name") == n for c in self.containers.values() for m in c["mounts"]):
                    return self.error(h, 409, "volume is being used")
                del self.volumes[n]
                return self.send(h, 204)
            return self.send(h, 200, {"Volumes": [{"Name": n, "Driver": "local", "Mountpoint": f"/store/volumes/{n}/_data",
                                                   "CreatedAt": t} for n, t in self.volumes.items()], "Warnings": []})
        return self.error(h, 404, "Not Found")

    def images_api(self, h, method, path, q):
        if path == "/images/create":
            ref = q["fromImage"]
            want = self.registry_users.get(ref)
            if want:
                got = json.loads(base64.urlsafe_b64decode(h.headers.get("X-Registry-Auth") or "e30=") or b"{}")
                if (got.get("username"), got.get("password")) != want:
                    return self.error(h, 500, "unauthorized: authentication required")
            if "missing" in ref:
                return self.send(h, 404, {"message": f"reading manifest latest in {ref}: manifest unknown"})
            total = 60 * 1048576
            lines = [{"status": "Pulling fs layer", "progressDetail": {}, "id": "aaaaaaaaaaaa"}]
            lines += [{"status": "Downloading", "progressDetail": {"current": total * i // 10, "total": total},
                       "id": "aaaaaaaaaaaa"} for i in range(1, 11)]
            if "broken" in ref:
                lines += [{"progressDetail": {}, "errorDetail": {"message": "unexpected EOF"}, "error": "unexpected EOF"}]
                return self.chunks(h, lines)
            lines += [{"status": "Download complete", "progressDetail": {}, "id": "aaaaaaaaaaaa"}]
            self.chunks(h, lines)
            self.add_image(ref, total)
            return None
        if path == "/images/json":
            by_id: dict = {}
            for ref, i in self.images.items():
                e = by_id.setdefault(i["id"], {"Id": i["id"], "RepoTags": [], "Size": i["size"], "Created": i["created"]})
                if not ref.startswith("sha256:"):
                    e["RepoTags"].append(ref)
            for c in self.containers.values():      # an image replaced by a newer one stays, without a name
                by_id.setdefault(c["image_id"], {"Id": c["image_id"], "RepoTags": [], "Size": 1, "Created": 1})
            return self.send(h, 200, list(by_id.values()))
        ref = path[len("/images/"):]
        if method == "DELETE":
            ref = next((k for k, i in self.images.items() if k == ref or i["id"] == "sha256:" + ref), None)
            if not ref:
                return self.error(h, 404, "no such image")
            if any(c["image_id"] == self.images[ref]["id"] for c in self.containers.values()):
                return self.error(h, 409, "image is in use by a container")
            del self.images[ref]
            return self.send(h, 200, [{"Untagged": ref}])
        ref = ref[:-len("/json")]
        if ref not in self.images:
            return self.error(h, 404, "no such image")
        return self.send(h, 200, {"Id": self.images[ref]["id"]})

    def containers_api(self, h, method, parts, q, body):
        if parts == ["json"]:
            return self.send(h, 200, [self.row(c) for c in self.containers.values()])
        if parts == ["create"]:
            name, img = q["name"], body["Image"]
            if name in self.containers:
                return self.error(h, 500, f'container create: the container name "{name}" is already in use')
            if img not in self.images:
                return self.error(h, 404, "no such image")
            mode = body["HostConfig"]["NetworkMode"]
            if mode not in ("host", "none") and mode not in self.networks:
                return self.error(h, 500, f"unable to find network with name or ID {mode}")
            mounts = []
            for b in body["HostConfig"].get("Binds") or []:
                src, dst, opt = b.split(":")
                if src.startswith("/"):
                    mounts.append({"Type": "bind", "Source": src, "Destination": dst, "RW": opt == "rw"})
                else:
                    self.volumes.setdefault(src, "2026-12-22T10:00:00+01:00")
                    mounts.append({"Type": "volume", "Name": src, "Source": f"/store/volumes/{src}/_data",
                                   "Destination": dst, "RW": opt == "rw"})
            for p in self.image_volumes.get(img, []):
                if all(m["Destination"] != p for m in mounts):
                    self.serial += 1
                    n = hexid(f"{name}{p}{self.serial}")
                    self.volumes[n] = "2026-12-22T10:00:00+01:00"
                    mounts.append({"Type": "volume", "Name": n, "Source": f"/store/volumes/{n}/_data", "Destination": p, "RW": True})
            self.serial += 1
            self.containers[name] = {"name": name, "id": hexid(f"{name}{self.serial}"), "body": body, "state": "created",
                                     "image_id": self.images[img]["id"], "mounts": mounts, "exit": 0, "created": int(time.time())}
            return self.send(h, 201, {"Id": self.containers[name]["id"], "Warnings": []})
        c = self.find(parts[0])
        if not c:
            return self.error(h, 404, f'no container with name or ID "{parts[0]}" found: no such container')
        if method == "DELETE":
            del self.containers[c["name"]]
            return self.send(h, 204)
        what = parts[1]
        if what == "json":
            return self.send(h, 200, self.inspect(c))
        if what == "logs":
            tty = c["body"]["Tty"]
            lines = [(1, "listening on port 80\n"), (2, "warning: no configuration\n")][-int(q["tail"]):]
            return self.send(h, 200, raw=b"".join(t.encode() if tty else frame(s, t) for s, t in lines))
        if what == "rename":
            if q["name"] in self.containers:
                return self.error(h, 409, "name is in use")
            del self.containers[c["name"]]
            c["name"] = q["name"]
            self.containers[c["name"]] = c
            return self.send(h, 204)
        if what == "exec":
            return self.send(h, 201, {"Id": hexid("exec" + c["name"])})
        if what in ("start", "restart"):
            img = c["body"]["Image"]
            if img in self.fail_start:
                return self.error(h, 500, self.fail_start[img])
            for binds in c["body"]["HostConfig"]["PortBindings"].values():
                for b in binds:
                    if int(b["HostPort"]) in self.busy_ports:
                        return self.error(h, 500, f"rootlessport listen tcp 0.0.0.0:{b['HostPort']}: bind: address already in use")
            c["state"] = "exited" if img in self.exits else "running"
            c["exit"] = 1 if img in self.exits else 0
        elif what in ("stop", "kill"):
            if c["state"] in ("exited", "created") and what == "stop":
                return self.send(h, 304)
            c["state"], c["exit"] = "exited", 0 if what == "stop" else 137
        elif what == "pause":
            c["state"] = "paused"
        elif what == "unpause":
            c["state"] = "running"
        return self.send(h, 204)

    def networks_of(self, c):
        mode = c["body"]["HostConfig"]["NetworkMode"]
        ip = "10.89.0.%d" % (2 + sorted(self.containers).index(c["name"])) if c["state"] == "running" else ""
        return {} if mode in ("host", "none") else {mode: {"IPAddress": ip}}

    def row(self, c):
        ports = []
        for k, binds in c["body"]["HostConfig"]["PortBindings"].items():
            port, proto = k.split("/")
            ports += [{"IP": "0.0.0.0", "PrivatePort": int(port), "PublicPort": int(b["HostPort"]), "Type": proto} for b in binds]
        up = {"running": "Up 2 minutes", "paused": "Up 2 minutes (Paused)", "created": "Created"}
        return {"Id": c["id"], "Names": ["/" + c["name"]], "Image": c["body"]["Image"], "ImageID": c["image_id"],
                "Created": c["created"], "Ports": ports, "Labels": c["body"]["Labels"],
                "State": {"created": "created"}.get(c["state"], c["state"]),
                "Status": up.get(c["state"], f"Exited ({c['exit']}) 5 seconds ago"),
                "NetworkSettings": {"Networks": self.networks_of(c)}, "Mounts": c["mounts"]}

    def inspect(self, c):
        b, host = c["body"], c["body"]["HostConfig"]
        return {"Id": c["id"], "Name": "/" + c["name"], "Created": "2026-12-22T09:00:00.0Z", "Path": "/entrypoint.sh",
                "Args": b.get("Cmd") or ["run", "daemon off;"], "Image": c["image_id"], "RestartCount": 0,
                "State": {"Status": c["state"], "ExitCode": c["exit"], "StartedAt": "2026-12-22T09:00:01.0Z",
                          "FinishedAt": "0001-01-01T00:00:00Z", "OOMKilled": False, "Error": ""},
                "Config": {"Image": b["Image"], "Env": ["PATH=/usr/bin", *b["Env"]], "Labels": b["Labels"], "Tty": b["Tty"]},
                "HostConfig": {"NetworkMode": host["NetworkMode"], "PortBindings": host["PortBindings"],
                               "RestartPolicy": host["RestartPolicy"], "Memory": host.get("Memory", 0),
                               "CpuPeriod": 100000 if host.get("NanoCpus") else 0, "CpuQuota": host.get("NanoCpus", 0) // 10000},
                "Mounts": c["mounts"], "NetworkSettings": {"Networks": self.networks_of(c)}}

    def exec_api(self, h, method, eid, what, q, body):
        c = next((c for c in self.containers.values() if hexid("exec" + c["name"]) == eid), None)
        if not c:
            return self.error(h, 404, "no such exec session")
        if what == "json":
            return self.send(h, 200, {"ID": eid, "ContainerID": c["id"], "Running": False, "Pid": 0})
        if what == "resize":
            return self.send(h, 201)
        if "scratch" in c["body"]["Image"]:
            return self.error(h, 500, "crun: executable file `sh` not found in $PATH: No such file or directory")
        # hijacked connection: a "shell" that echoes, until "exit"
        s = h.connection
        s.sendall(b"HTTP/1.1 101 UPGRADED\r\nContent-Type: application/vnd.docker.raw-stream\r\nConnection: Upgrade\r\n"
                  b"Upgrade: tcp\r\n\r\n/ # ")
        line = b""
        while True:
            try:
                d = s.recv(1024)
            except OSError:
                break
            if not d:
                break
            line += d
            s.sendall(d.replace(b"\r", b"\r\n/ # "))
            if b"exit\r" in line:
                break
        h.close_connection = True
        return None
