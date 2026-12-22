# SPDX-License-Identifier: GPL-2.0-only
"""Docker (OCI) application containers, run by Podman.

Runs inside lsxve-agent (root). The agent talks to Podman's Docker-compatible
REST API on its own root-only Unix socket (/run/podman/podman.sock, started on
demand by systemd). Containers are therefore children of systemd scopes, not of
the agent: restarting the agent never touches a running container, and the
agent's own sandbox (PrivateTmp, ...) does not leak into them.

* Images come from any registry over HTTPS; short names mean Docker Hub, as
  with Docker ("nginx" is docker.io/library/nginx:latest).
* What LSX-VE created is described by a JSON label on the container (LABEL).
  Editing recreates the container from that description: the old one is kept
  until the new one has started, and is put back when anything fails.
  Containers created by other tools are listed and can be operated, not edited.
* Containers on the NAT network share the bridge network NETWORK, where they
  reach each other by name.
* There is no privileged mode, no device access and no host PID namespace.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import shlex
import signal
import socket
import struct
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from ..common import config, log, proc
from ..common import validate as v
from ..common.validate import ValidationError
from . import lxc
from .lxc import CtError

LOG = log.setup("lsxve.docker")

PODMAN = "/usr/bin/podman"
SOCKET = "/run/podman/podman.sock"
API = "/v1.41"                      # Docker API; /v5.0.0/libpod is Podman's own (statistics of all containers)
STORAGE_CONF = Path("/etc/containers/storage.conf")
DEFAULT_GRAPHROOT = "/var/lib/containers/storage"
SETUP_MARKER = Path("/var/lib/containers/.lsxve-setup")
NETWORK = "lsxve"
LABEL = "lsxve.spec"
LABEL_BY = "lsxve.created_by"
OLD_SUFFIX = "-lsxve-old"           # the previous container while an edit is under way
LOG_MAX = "10m"                     # per container; container output stays out of the host journal
LOG_BYTES = 1024 * 1024
START_CHECK_SECONDS = 1.0
ACTIONS = ("start", "stop", "restart", "kill", "pause", "unpause")
RESTART = ("no", "on-failure", "unless-stopped", "always")
NETWORKS = ("nat", "host", "none")
STATES = {"configured": "created", "initialized": "created", "created": "created", "running": "running",
          "paused": "paused", "stopping": "stopping", "removing": "removing", "stopped": "stopped", "exited": "stopped"}

RE_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")
RE_IMAGE_ID = re.compile(r"^(sha256:)?[0-9a-f]{64}$")
RE_EXEC = re.compile(r"^[0-9a-f]{64}$")
RE_VOLUME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RE_ANON = re.compile(r"^[0-9a-f]{64}$")   # volumes Podman names itself (VOLUME in the image)
RE_REPO = re.compile(r"^[a-z0-9]+(?:(?:\.|_|__|-+)[a-z0-9]+)*$")
RE_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
RE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
RE_REGISTRY = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?$")


# --------------------------------------------------------------------------- HTTP over the Unix socket
def _connect(timeout: float) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(SOCKET)
    except BaseException:
        s.close()
        raise
    return s


class _Conn(http.client.HTTPConnection):
    def __init__(self, timeout: float):
        super().__init__("d", timeout=timeout)

    def connect(self) -> None:
        self.sock = _connect(self.timeout)


def _message(data: bytes) -> str:
    try:
        j = json.loads(data)
        return str(j.get("message") or j.get("cause") or j)
    except (ValueError, AttributeError):
        return data.decode("utf-8", "replace").strip()


def _fail(status: int, data: bytes) -> CtError:
    msg = _message(data)[:600] or f"Podman answered with HTTP {status}"
    if "address already in use" in msg:
        msg = "a published port is already used on this host: " + msg
    return CtError({404: "not_found", 409: "conflict"}.get(status, "command"), msg)


def _open(method: str, path: str, query: Optional[dict], body, headers: Optional[dict],
          timeout: float) -> Tuple[_Conn, http.client.HTTPResponse]:
    url = path + ("?" + urllib.parse.urlencode(query) if query else "")
    h = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    c = _Conn(timeout)
    try:
        c.request(method, url, body=data, headers=h)
        return c, c.getresponse()
    except socket.timeout:
        c.close()
        raise CtError("timeout", "Podman did not answer in time")
    except (OSError, http.client.HTTPException) as e:
        c.close()
        raise CtError("unavailable", f"Podman is not reachable ({getattr(e, 'strerror', None) or e})")


def _raw(method: str, path: str, query: Optional[dict] = None, body=None, timeout: float = 60) -> bytes:
    c, r = _open(method, path, query, body, None, timeout)
    try:
        data = r.read()
    except socket.timeout:
        raise CtError("timeout", "Podman did not answer in time")
    except (OSError, http.client.HTTPException) as e:
        raise CtError("unavailable", f"the connection to Podman broke ({e})")
    finally:
        c.close()
    if r.status >= 400:
        raise _fail(r.status, data)
    return data


def _call(method: str, path: str, query: Optional[dict] = None, body=None, timeout: float = 60):
    data = _raw(method, path, query, body, timeout)
    if not data.strip():
        return None
    try:
        return json.loads(data)
    except ValueError:
        raise CtError("command", "Podman sent an answer that is not JSON")


def _q(s: str, safe: str = "") -> str:
    return urllib.parse.quote(s, safe=safe)


def _c(name: str, what: str = "") -> str:
    return f"{API}/containers/{_q(name)}" + (f"/{what}" if what else "")


# --------------------------------------------------------------------------- set-up of the host
_setup_lock = threading.Lock()
_ready = False


def available() -> bool:
    return proc.which(PODMAN)


def graphroot(text: Optional[str] = None) -> str:
    """Directory with images, containers and volumes."""
    if text is None:
        try:
            text = STORAGE_CONF.read_text(encoding="utf-8")
        except OSError:
            return DEFAULT_GRAPHROOT
    m = re.search(r'^[ \t]*graphroot[ \t]*=[ \t]*"([^"\n]+)"', text, re.M)
    return m.group(1).rstrip("/") if m else DEFAULT_GRAPHROOT


def with_graphroot(text: str, path: str) -> str:
    """storage.conf with graphroot replaced (only the line in effect, never a comment)."""
    return re.sub(r'^([ \t]*graphroot[ \t]*=[ \t]*)"[^"\n]*"', lambda m: f'{m.group(1)}"{path}"', text, count=1,
                  flags=re.M)


def _setup_storage() -> None:
    """Keep images and containers on datastore1 instead of the small system partition. Only on a host where
    Podman still has its stock setting and no data; anything an administrator chose is left alone."""
    try:
        text = STORAGE_CONF.read_text(encoding="utf-8")
    except OSError:
        return
    stock = Path(DEFAULT_GRAPHROOT)
    if graphroot(text) != DEFAULT_GRAPHROOT or any((stock / n).exists() for n in ("db.sql", "libpod", "overlay")):
        return
    ds1 = config.DATASTORE_ROOT / "datastore1"
    if not (os.path.ismount(ds1) or (ds1 / ".lsxve-datastore").is_file()):
        return
    path = ds1 / "docker"
    new = with_graphroot(text, path.as_posix())
    if graphroot(new) != path.as_posix():
        return
    path.mkdir(mode=0o700, exist_ok=True)
    # container-selinux knows the labels below the stock directory; give the new one the same rules
    if proc.which("/usr/sbin/semanage"):
        proc.run(["/usr/sbin/semanage", "fcontext", "-a", "-e", DEFAULT_GRAPHROOT, path.as_posix()], timeout=180, check=False)
        proc.run(["/usr/sbin/restorecon", "-R", path.as_posix()], timeout=120, check=False)
    lxc._write_atomic(STORAGE_CONF, new, 0o644)
    LOG.info("Docker images and containers will be stored in %s", path)


def prepare() -> None:
    """Once per agent start, before the first use: storage location, units, a half-finished edit."""
    global _ready
    if _ready:
        return
    if not available():
        raise CtError("unavailable", "Podman is not installed on this host (Manage > Update installs it)")
    with _setup_lock:
        if _ready:
            return
        ctl = "/usr/bin/systemctl"
        if not SETUP_MARKER.exists():
            _setup_storage()
            # start containers at boot and stop them cleanly at shutdown (stock Podman unit; not waited for),
            # and publish the ports again after a firewalld reload
            proc.run([ctl, "enable", "--now", "--no-block", "podman-restart.service"], timeout=60, check=False)
            proc.run([ctl, "enable", "--now", "--no-block", "netavark-firewalld-reload.service"], timeout=60, check=False)
            proc.run([ctl, "enable", "podman.socket"], timeout=60, check=False)
            SETUP_MARKER.parent.mkdir(parents=True, exist_ok=True)
            SETUP_MARKER.write_text(f"{int(time.time())}\n")
        proc.run([ctl, "start", "podman.socket"], timeout=60)
        try:
            recover()
        except CtError as e:
            LOG.warning("checking for unfinished edits failed: %s", e)
        _ready = True


def startup() -> None:
    """Called from the agent's start-up thread."""
    if available():
        try:
            prepare()
        except Exception as e:  # noqa: BLE001 - never take the agent down; tried again at the first use
            LOG.error("Podman set-up failed: %s", e)


def recover() -> None:
    """An edit interrupted by a crash or power loss leaves NAME-lsxve-old behind: put it back when the new
    container was never created, remove it when it was."""
    names = {_row_name(r) for r in _rows()}
    for n in sorted(names):
        if not n.endswith(OLD_SUFFIX):
            continue
        base = n[:-len(OLD_SUFFIX)]
        if base in names:
            LOG.warning("removing %s, left over from an interrupted edit", n)
            _raw("DELETE", _c(n), {"force": "true", "v": "false"}, timeout=120)
        else:
            LOG.warning("restoring container %s after an interrupted edit", base)
            _raw("POST", _c(n, "rename"), {"name": base})


# --------------------------------------------------------------------------- names and validation
def normalize_image(ref, field: str = "image") -> str:
    """Full reference of an image, with Docker's rules for short names."""
    ref = v.string(ref, field, 1, 255)
    name, at, digest = ref.partition("@")
    if at and not RE_DIGEST.match(digest):
        raise ValidationError(field, "the digest must be sha256: and 64 hexadecimal digits")
    first, slash, rest = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        registry, path = first, rest
    else:
        registry, path = "docker.io", name
    if registry == "index.docker.io":
        registry = "docker.io"
    path, colon, tag = path.partition(":")
    parts = path.split("/")
    if not RE_REGISTRY.match(registry) or not all(RE_REPO.match(p) for p in parts) or (colon and not RE_TAG.match(tag)):
        raise ValidationError(field, "must be an image such as nginx, nginx:1.27 or ghcr.io/owner/name:tag")
    if registry == "docker.io" and len(parts) == 1:
        path = "library/" + path
    out = f"{registry}/{path}"
    if digest:                              # the digest decides; Podman refuses a tag next to it
        return f"{out}@{digest}"
    return f"{out}:{tag or 'latest'}"


def _target(x, field: str) -> str:
    t = v.string(x, field, 2, 200, lxc.RE_MOUNT_PATH).rstrip("/")
    if ".." in t.split("/") or any(t == d or t.startswith(d + "/") for d in lxc.MOUNT_TARGET_DENY_TREES):
        raise ValidationError(field, "must be a directory in the container such as /data")
    return t


def _reserved_ports() -> set:
    cfg = config.load()
    return {22, int(cfg.get("https_port") or 443), int(cfg.get("http_redirect_port") or 80)}


def _port(x, field: str) -> dict:
    if not isinstance(x, dict):
        raise ValidationError(field, "must be an object")
    p = {"host_port": v.integer(x.get("host_port"), f"{field}.host_port", 1, 65535),
         "container_port": v.integer(x.get("container_port"), f"{field}.container_port", 1, 65535),
         "protocol": v.choice(x.get("protocol", "tcp"), f"{field}.protocol", ("tcp", "udp"))}
    if p["protocol"] == "tcp" and p["host_port"] in _reserved_ports():
        raise ValidationError(f"{field}.host_port", f"port {p['host_port']} is used by the host itself (web console, SSH)")
    return p


def _volume(x, field: str) -> dict:
    if not isinstance(x, dict):
        raise ValidationError(field, "must be an object")
    return {"volume": v.string(x.get("volume"), f"{field}.volume", 1, 64, RE_VOLUME),
            "target": _target(x.get("target"), f"{field}.target"),
            "readonly": v.boolean(x.get("readonly", False), f"{field}.readonly")}


def _mounts(x, on_host: bool) -> List[dict]:
    if not on_host:         # the unprivileged API may not be able to look into the directory
        return v.list_of(x or [], "mounts", lambda m, f: m, lxc.MAX_MOUNTS)
    out = lxc.validate_mounts(x)
    root = os.path.realpath(graphroot())
    for i, m in enumerate(out):
        src = m["source"].rstrip("/")
        if (src + "/").startswith(root + "/") or (root + "/").startswith(src + "/"):
            raise ValidationError(f"mounts[{i}].source", "contains the storage of the Docker containers; choose another directory")
    return out


def _cpus(x) -> float:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 <= x <= 1024:
        raise ValidationError("cpus", "must be a number between 0 and 1024")
    if 0 < x < 0.05:
        raise ValidationError("cpus", "must be 0 (no limit) or at least 0.05")
    return round(float(x), 2)


def validate_registry(x) -> Optional[dict]:
    """Credentials for one download. They are never stored."""
    if not x:
        return None
    if not isinstance(x, dict):
        raise ValidationError("registry", "must be an object")
    return {"username": v.string(x.get("username"), "registry.username", 1, 256),
            "password": v.string(x.get("password"), "registry.password", 1, 4096, strip=False)}


def validate_spec(spec, on_host: bool = True) -> dict:
    """What a container is made of. on_host: in the agent, where host directories can be checked."""
    if not isinstance(spec, dict):
        raise ValidationError("spec", "must be an object")
    out = {"name": v.name(spec.get("name")), "image": normalize_image(spec.get("image"))}
    if out["name"].endswith(OLD_SUFFIX):
        raise ValidationError("name", f"names ending in {OLD_SUFFIX} are reserved")
    out["command"] = v.string(spec.get("command", ""), "command", 0, 4000)
    try:
        shlex.split(out["command"])
    except ValueError:
        raise ValidationError("command", "has an unfinished quotation")
    env = spec.get("env") or {}
    if not isinstance(env, dict) or len(env) > 200:
        raise ValidationError("env", "must be an object with at most 200 variables")
    out["env"] = {v.string(k, "env", 1, 128, RE_ENV): v.string(x, f"env.{k}", 0, 8192, strip=False) for k, x in env.items()}
    out["network"] = v.choice(spec.get("network", "nat"), "network", NETWORKS)
    out["ports"] = v.list_of(spec.get("ports") or [], "ports", _port, 64)
    if out["ports"] and out["network"] != "nat":
        raise ValidationError("ports", "ports are published only on the NAT network")
    seen = set()
    for i, p in enumerate(out["ports"]):
        key = (p["host_port"], p["protocol"])
        if key in seen:
            raise ValidationError(f"ports[{i}].host_port", f"port {key[0]}/{key[1]} is listed twice")
        seen.add(key)
    out["volumes"] = v.list_of(spec.get("volumes") or [], "volumes", _volume, 16)
    out["mounts"] = _mounts(spec.get("mounts"), on_host)
    targets = [x["target"] for x in out["volumes"]] + \
              [str(m.get("target")).rstrip("/") for m in out["mounts"] if isinstance(m, dict)]
    if len(set(targets)) != len(targets):
        raise ValidationError("volumes", "two volumes or directories use the same path in the container")
    out["memory_mib"] = v.integer(spec.get("memory_mib", 0), "memory_mib", 0, 4 * 1024 * 1024)
    if 0 < out["memory_mib"] < 16:
        raise ValidationError("memory_mib", "must be 0 (no limit) or at least 16")
    out["cpus"] = _cpus(spec.get("cpus", 0))
    out["restart"] = v.choice(spec.get("restart", "unless-stopped"), "restart", RESTART)
    out["tty"] = v.boolean(spec.get("tty", False), "tty")
    out["description"] = v.text(spec.get("description", ""), "description", 1000)
    return out


def _body(s: dict, created_by: str, extra_binds: Optional[List[str]] = None) -> dict:
    """Request body of the Docker API for a validated spec."""
    binds = [f"{x['volume']}:{x['target']}:{'ro' if x['readonly'] else 'rw'}" for x in s["volumes"]]
    binds += [f"{m['source']}:{m['target']}:{'ro' if m['readonly'] else 'rw'}" for m in s["mounts"]]
    ports: Dict[str, List[dict]] = {}
    for p in s["ports"]:
        ports.setdefault(f"{p['container_port']}/{p['protocol']}", []).append({"HostIp": "", "HostPort": str(p["host_port"])})
    host = {
        "NetworkMode": {"nat": NETWORK}.get(s["network"], s["network"]),
        "PortBindings": ports,
        "Binds": binds + (extra_binds or []),
        "RestartPolicy": {"Name": s["restart"]},
        "LogConfig": {"Type": "k8s-file", "Config": {"max-size": LOG_MAX}},
    }
    if s["memory_mib"]:
        host["Memory"] = host["MemorySwap"] = s["memory_mib"] * 1048576      # equal: no swap on top
    if s["cpus"]:
        host["NanoCpus"] = int(round(s["cpus"] * 100)) * 10_000_000
    if s["mounts"]:
        # a datastore directory keeps its own SELinux label (VM disks may live next to it), so SELinux
        # must not confine the container's processes to container files
        host["SecurityOpt"] = ["label=disable"]
    body = {"Image": s["image"], "Env": [f"{k}={x}" for k, x in s["env"].items()], "Tty": s["tty"], "OpenStdin": s["tty"],
            "ExposedPorts": {k: {} for k in ports}, "HostConfig": host,
            "Labels": {LABEL: json.dumps(s, separators=(",", ":")), LABEL_BY: created_by}}
    if s["command"]:
        body["Cmd"] = shlex.split(s["command"])
    if s["network"] != "host" and lxc.RE_CT.match(s["name"]):
        body["Hostname"] = s["name"]
    return body


# --------------------------------------------------------------------------- reading
def _row_name(r: dict) -> str:
    return ((r.get("Names") or [""])[0] or "").lstrip("/")


def _spec_of(labels: Optional[dict]) -> Optional[dict]:
    try:
        s = json.loads((labels or {}).get(LABEL, ""))
    except ValueError:
        return None
    return s if isinstance(s, dict) and s.get("name") and s.get("image") else None


def _ips(net: Optional[dict]) -> List[str]:
    return [n["IPAddress"] for n in ((net or {}).get("Networks") or {}).values() if n and n.get("IPAddress")]


def _usage() -> Dict[str, dict]:
    """CPU time and memory of the running containers, by container ID."""
    try:
        j = _call("GET", "/v5.0.0/libpod/containers/stats", {"stream": "false"}, timeout=20) or {}
    except CtError as e:
        LOG.debug("container statistics: %s", e)
        return {}
    return {s["ContainerID"]: {"cpu_ns": s.get("CPUNano"), "memory_used": s.get("MemUsage")}
            for s in j.get("Stats") or [] if s.get("ContainerID")}


def _rows() -> List[dict]:
    return [r for r in _call("GET", f"{API}/containers/json", {"all": "true"}) or [] if _row_name(r)]


def list_containers() -> List[dict]:
    if not available():
        return []
    prepare()
    rows = _rows()
    usage = _usage() if any(r.get("State") == "running" for r in rows) else {}
    out = []
    for r in rows:
        name = _row_name(r)
        s = _spec_of(r.get("Labels")) or {}
        ports, seen = [], set()
        for p in r.get("Ports") or []:
            key = (p.get("PublicPort"), p.get("PrivatePort"), p.get("Type") or "tcp")
            if key[0] and key not in seen:  # listed once per host address
                seen.add(key)
                ports.append({"host_port": key[0], "container_port": key[1], "protocol": key[2]})
        out.append({
            "name": name, "id": str(r.get("Id", ""))[:12], "image": r.get("Image", ""),
            "state": STATES.get(str(r.get("State", "")).lower(), "unknown"), "status": r.get("Status", ""),
            "created": r.get("Created"), "ports": sorted(ports, key=lambda p: (p["host_port"], p["protocol"])),
            "ips": _ips(r.get("NetworkSettings")), "managed": s.get("name") == name,
            "restart": s.get("restart", ""), "memory_mib": s.get("memory_mib", 0), "cpus": s.get("cpus", 0),
            "network": s.get("network", ""), "description": s.get("description", ""),
            **usage.get(r.get("Id"), {"cpu_ns": None, "memory_used": None}),
        })
    return sorted(out, key=lambda c: c["name"].lower())


def _inspect(name: str) -> dict:
    prepare()
    try:
        j = _call("GET", _c(name, "json")) or {}
    except CtError as e:
        if e.kind == "not_found":
            raise CtError("not_found", f"Container '{name}' does not exist")
        raise
    if (j.get("Name") or "").lstrip("/") != name:   # Podman also accepts the beginning of an ID
        raise CtError("not_found", f"Container '{name}' does not exist")
    return j


def _state(j: dict) -> str:
    return STATES.get(str((j.get("State") or {}).get("Status", "")).lower(), "unknown")


def _host_cpus(host: dict) -> float:
    if host.get("NanoCpus"):
        return round(host["NanoCpus"] / 1e9, 2)
    if (host.get("CpuQuota") or 0) > 0 and host.get("CpuPeriod"):
        return round(host["CpuQuota"] / host["CpuPeriod"], 2)
    return 0


def get(name: str) -> dict:
    name = v.name(name)
    j = _inspect(name)
    cfg, host, st = j.get("Config") or {}, j.get("HostConfig") or {}, j.get("State") or {}
    spec = _spec_of(cfg.get("Labels"))
    managed = bool(spec) and spec.get("name") == name
    ports = []
    for k, binds in (host.get("PortBindings") or {}).items():
        port, _, proto = k.partition("/")
        ports += [{"host_port": int(b.get("HostPort") or 0), "container_port": int(port), "protocol": proto or "tcp"}
                  for b in binds or []]
    use = _usage().get(j.get("Id"), {}) if _state(j) == "running" else {}
    return {
        "name": name, "id": str(j.get("Id", ""))[:12], "image": cfg.get("Image", ""), "image_id": j.get("Image", ""),
        "state": _state(j), "exit_code": st.get("ExitCode"), "oom_killed": bool(st.get("OOMKilled")),
        "error": st.get("Error") or "", "started": st.get("StartedAt"), "finished": st.get("FinishedAt"),
        "health": (st.get("Health") or {}).get("Status") or "", "restarts": j.get("RestartCount") or 0,
        "created": j.get("Created"), "created_by": (cfg.get("Labels") or {}).get(LABEL_BY, ""),
        "command": " ".join(shlex.quote(str(x)) for x in [j.get("Path") or "", *(j.get("Args") or [])] if x != ""),
        "env": [str(e) for e in cfg.get("Env") or []], "tty": bool(cfg.get("Tty")),
        "network": spec["network"] if managed and spec.get("network") else host.get("NetworkMode", ""),
        "ips": _ips(j.get("NetworkSettings")),
        "ports": sorted(ports, key=lambda p: (p["host_port"], p["protocol"])),
        "mounts": [{"type": m.get("Type", ""), "name": m.get("Name", ""), "source": m.get("Source", ""),
                    "target": m.get("Destination", ""), "readonly": not m.get("RW", True),
                    "unnamed": bool(RE_ANON.match(m.get("Name") or ""))} for m in j.get("Mounts") or []],
        "restart": (host.get("RestartPolicy") or {}).get("Name") or "no",
        "memory_mib": int(host.get("Memory") or 0) // 1048576, "cpus": _host_cpus(host),
        "managed": managed, "spec": spec if managed else None, "description": spec.get("description", "") if managed else "",
        "cpu_ns": use.get("cpu_ns"), "memory_used": use.get("memory_used"),
    }


def status() -> dict:
    out = {"available": available(), "version": "", "storage": graphroot(), "error": ""}
    if out["available"]:
        try:
            prepare()
            out["storage"] = graphroot()
            out["version"] = str((_call("GET", f"{API}/version", timeout=20) or {}).get("Version", ""))
        except (CtError, proc.CommandError) as e:
            out["error"] = str(e)
    return out


def demux(data: bytes) -> bytes:
    """Container output in Docker's framing: 1 byte stream, 3 bytes zero, 4 bytes length, data."""
    out, pos = [], 0
    while pos + 8 <= len(data):
        n = struct.unpack(">I", data[pos + 4:pos + 8])[0]
        out.append(data[pos + 8:pos + 8 + n])
        pos += 8 + n
    return b"".join(out)


def logs(name: str, tail: int = 500, timestamps: bool = False) -> dict:
    name = v.name(name)
    tail = v.integer(tail, "tail", 1, 5000)
    timestamps = v.boolean(timestamps, "timestamps")
    j = _inspect(name)
    if _state(j) == "created":              # never started: there is no log yet
        return {"name": name, "text": "", "truncated": False}
    data = _raw("GET", _c(name, "logs"), {"stdout": "true", "stderr": "true", "tail": tail,
                                          "timestamps": "true" if timestamps else "false"})
    if not (j.get("Config") or {}).get("Tty"):
        data = demux(data)
    return {"name": name, "text": data[-LOG_BYTES:].decode("utf-8", "replace"), "truncated": len(data) > LOG_BYTES}


# --------------------------------------------------------------------------- progress of downloads
_progress: Dict[str, dict] = {}
_progress_lock = threading.Lock()


def _report(key: str, percent: int, text: str) -> None:
    with _progress_lock:
        _progress[key] = {"percent": max(0, min(99, int(percent))), "text": text}


def progress(key: str) -> dict:
    with _progress_lock:
        return dict(_progress.get(str(key), {"percent": 0, "text": ""}))


def _clear(key: str) -> None:
    with _progress_lock:
        _progress.pop(key, None)


def _mb(n: float) -> str:
    return f"{n / 1048576:.0f} MiB"


# --------------------------------------------------------------------------- images
def _image_id(ref: str) -> Optional[str]:
    try:
        return (_call("GET", f"{API}/images/{_q(ref, '/:@')}/json") or {}).get("Id")
    except CtError as e:
        if e.kind == "not_found":
            return None
        raise


def _pull(ref: str, registry: Optional[dict], key: str, span: Tuple[int, int] = (0, 95)) -> None:
    headers = {}
    if registry:
        headers["X-Registry-Auth"] = base64.urlsafe_b64encode(json.dumps(registry).encode()).decode()
    lo, hi = span
    _report(key, lo, f"Downloading {ref}")
    c, r = _open("POST", f"{API}/images/create", {"fromImage": ref}, None, headers, 900)
    layers: Dict[str, List[int]] = {}
    best, error = 0.0, ""
    try:
        if r.status >= 400:
            raw = r.read()
            try:                            # {"message": ...}, or a line of the progress stream with "error"
                j = json.loads(raw.splitlines()[0])
                msg = j.get("message") or j.get("error") or (j.get("errorDetail") or {}).get("message") or str(j)
            except (ValueError, IndexError, AttributeError):
                msg = _message(raw)
            raise CtError("command", f"cannot download {ref}: {str(msg)[:500]}")
        for line in r:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            err = m.get("error") or (m.get("errorDetail") or {}).get("message")
            if err:
                error = str(err)
                continue
            d = m.get("progressDetail") or {}
            if d.get("total"):
                layers[m.get("id", "")] = [int(d.get("current") or 0), int(d["total"])]
            elif m.get("id") in layers and "complete" in str(m.get("status", "")):
                layers[m["id"]][0] = layers[m["id"]][1]
            total = sum(x[1] for x in layers.values())
            if total:
                done = sum(min(x) for x in layers.values())
                best = max(best, done / total)      # new layers appear while others are already running
                _report(key, int(lo + (hi - lo) * best), f"Downloading {ref} ({_mb(done)} of {_mb(total)})")
    except socket.timeout:
        raise CtError("timeout", f"downloading {ref} stopped: no data for 15 minutes")
    except (OSError, http.client.HTTPException) as e:
        raise CtError("command", f"downloading {ref} was interrupted ({e})")
    finally:
        c.close()
    if error:
        raise CtError("command", f"cannot download {ref}: {error[:500]}")


def images() -> List[dict]:
    if not available():
        return []
    prepare()
    used: Dict[str, List[str]] = {}
    for r in _rows():
        used.setdefault(str(r.get("ImageID", "")), []).append(_row_name(r))
    out = []
    for i in _call("GET", f"{API}/images/json") or []:
        tags = sorted(t for t in i.get("RepoTags") or [] if t and "<none>" not in t)
        out.append({"id": i.get("Id", ""), "tags": tags, "size": i.get("Size"), "created": i.get("Created"),
                    "used_by": sorted(used.get(i.get("Id", ""), []))})
    return sorted(out, key=lambda i: (not i["tags"], i["tags"][:1], i["id"]))


def image_pull(image: str, registry: Optional[dict] = None) -> dict:
    ref = normalize_image(image)
    registry = validate_registry(registry)
    prepare()
    key = "image:" + ref
    try:
        _pull(ref, registry, key)
    finally:
        _clear(key)
    return {"image": ref, "message": f"{ref} downloaded"}


def _remove_image(i: dict) -> None:
    for ref in i["tags"] or [i["id"].replace("sha256:", "")]:
        _raw("DELETE", f"{API}/images/{_q(ref, '/:@')}", {"force": "false"}, timeout=300)


def image_delete(image_id: str) -> dict:
    want = v.string(image_id, "image", 64, 71, RE_IMAGE_ID).replace("sha256:", "")
    for i in images():
        if i["id"].replace("sha256:", "") != want:
            continue
        if i["used_by"]:
            raise CtError("conflict", "The image is used by " + ", ".join(i["used_by"]))
        _remove_image(i)
        return {"message": f"Image {(i['tags'] or [want[:12]])[0]} deleted"}
    raise CtError("not_found", "The image does not exist")


def image_prune() -> dict:
    """Delete every image no container uses."""
    n = 0
    for i in images():
        if i["used_by"]:
            continue
        try:
            _remove_image(i)
        except CtError as e:                # for example the parent of another image
            LOG.info("image %s kept: %s", i["id"][:19], e)
            continue
        n += 1
    return {"deleted": n, "message": f"{n} unused image{'' if n == 1 else 's'} deleted"}


# --------------------------------------------------------------------------- volumes
def volumes() -> List[dict]:
    if not available():
        return []
    prepare()
    used: Dict[str, set] = {}
    for r in _rows():
        for m in r.get("Mounts") or []:
            if m.get("Type") == "volume" and m.get("Name"):
                used.setdefault(m["Name"], set()).add(_row_name(r))
    rows = [{"name": x["Name"], "path": x.get("Mountpoint", ""), "created": x.get("CreatedAt", ""),
             "unnamed": bool(RE_ANON.match(x["Name"])), "used_by": sorted(used.get(x["Name"], ()))}
            for x in (_call("GET", f"{API}/volumes") or {}).get("Volumes") or []]
    return sorted(rows, key=lambda x: (x["unnamed"], x["name"].lower()))


def volume_delete(volume: str) -> dict:
    volume = v.string(volume, "volume", 1, 64, RE_VOLUME)
    for x in volumes():
        if x["name"] == volume:
            if x["used_by"]:
                raise CtError("conflict", f"Volume {volume} is used by " + ", ".join(x["used_by"]))
            _raw("DELETE", f"{API}/volumes/{_q(volume)}", timeout=300)
            return {"message": f"Volume {volume} deleted"}
    raise CtError("not_found", f"Volume '{volume}' does not exist")


# --------------------------------------------------------------------------- changing containers
def _ensure_network() -> None:
    try:
        _call("GET", f"{API}/networks/{NETWORK}")
        return
    except CtError as e:
        if e.kind != "not_found":
            raise
    try:
        _call("POST", f"{API}/networks/create", body={"Name": NETWORK, "Driver": "bridge"})
    except CtError as e:
        if e.kind != "conflict":            # created by a parallel request
            raise


def _create(s: dict, created_by: str, extra_binds: Optional[List[str]] = None) -> None:
    if s["network"] == "nat":
        _ensure_network()
    _call("POST", f"{API}/containers/create", {"name": s["name"]}, _body(s, created_by, extra_binds), timeout=300)


def _start(name: str) -> str:
    """Start and look again a moment later: with a wrong setting many containers stop at once."""
    _raw("POST", _c(name, "start"), timeout=180)
    time.sleep(START_CHECK_SECONDS)
    j = _inspect(name)
    if _state(j) == "stopped":
        return f"it stopped right away with exit code {(j.get('State') or {}).get('ExitCode')} (see its log)"
    return ""


def create(spec: dict) -> dict:
    s = validate_spec(spec)
    registry = validate_registry(spec.get("registry"))
    start = v.boolean(spec.get("start", True), "start")
    by = v.string(spec.get("created_by", ""), "created_by", 0, 64)
    prepare()
    name = s["name"]
    if any(_row_name(r) == name for r in _rows()):
        raise CtError("conflict", f"A container named '{name}' already exists")
    note = ""
    try:
        if registry or not _image_id(s["image"]):
            _pull(s["image"], registry, name, (0, 85))
        _report(name, 88, "Creating the container")
        _create(s, by)
        LOG.info("docker container %s created from %s", name, s["image"])
        if start:
            _report(name, 94, "Starting the container")
            try:
                note = _start(name)
            except CtError as e:
                raise CtError(e.kind, f"Container {name} was created but could not be started: {e.message}")
    finally:
        _clear(name)
    return {"name": name, "message": f"Container {name} created" + (f"; {note}" if note else "")}


def action(name: str, action: str) -> dict:
    name = v.name(name)
    action = v.choice(action, "action", ACTIONS)
    _inspect(name)
    note = ""
    if action == "start":
        note = _start(name)
    else:
        _raw("POST", _c(name, action), timeout=180)
    st = _state(_inspect(name))
    LOG.info("docker container %s: %s -> %s", name, action, st)
    return {"name": name, "state": st, "message": f"Container {name}: {st}" + (f"; {note}" if note else "")}


def delete(name: str, volumes: bool = False) -> dict:
    """volumes: also the unnamed volumes of this container. Named volumes are always kept."""
    name = v.name(name)
    volumes = v.boolean(volumes, "volumes")
    j = _inspect(name)
    unnamed = [m["Name"] for m in j.get("Mounts") or [] if m.get("Type") == "volume" and RE_ANON.match(m.get("Name") or "")]
    if _state(j) == "running":
        _raw("POST", _c(name, "stop"), timeout=180)
    _raw("DELETE", _c(name), {"force": "true", "v": "true" if volumes else "false"}, timeout=300)
    if volumes:
        for n in unnamed:                   # carried over by an edit: not removed together with the container
            try:
                _raw("DELETE", f"{API}/volumes/{_q(n)}", timeout=120)
            except CtError as e:
                if e.kind != "not_found":
                    LOG.warning("volume %s of %s kept: %s", n, name, e)
    LOG.info("docker container %s deleted", name)
    return {"message": f"Container {name} deleted"}


EDITABLE = ("image", "command", "env", "network", "ports", "volumes", "mounts", "memory_mib", "cpus", "restart", "tty",
            "description")


def recreate(name: str, changes: Optional[dict] = None, pull: bool = False, registry: Optional[dict] = None) -> dict:
    """Apply changed settings and / or the newest version of the image. A container's settings are fixed when it
    is created, so it is replaced: volumes and mounted directories stay, other files inside are lost. The old
    container is kept until the new one runs; on any failure it is put back as it was."""
    name = v.name(name)
    pull = v.boolean(pull, "pull")
    changes = changes or {}
    if not isinstance(changes, dict) or set(changes) - set(EDITABLE):
        raise ValidationError("changes", "contains a setting that cannot be changed")
    j = _inspect(name)
    labels = (j.get("Config") or {}).get("Labels") or {}
    old = _spec_of(labels)
    if not old or old.get("name") != name:
        raise CtError("conflict", f"Container {name} was not created with LSX-VE and cannot be edited here")
    state = _state(j)
    if state not in ("running", "stopped", "created"):
        raise CtError("conflict", f"Container {name} is {state}")
    s = validate_spec({**old, **changes, "name": name})
    registry = validate_registry(registry)
    # volumes declared by the image that nobody named: keep their data
    targets = {x["target"] for x in s["volumes"]} | {m["target"] for m in s["mounts"]}
    keep = [f"{m['Name']}:{m['Destination']}:rw" for m in j.get("Mounts") or []
            if m.get("Type") == "volume" and RE_ANON.match(m.get("Name") or "") and m.get("Destination") not in targets]
    running, tmp, renamed, note = state == "running", name + OLD_SUFFIX, False, ""
    try:
        if pull or registry or not _image_id(s["image"]):
            _pull(s["image"], registry, name, (0, 80))
        _report(name, 85, "Replacing the container")
        try:
            if running:
                _raw("POST", _c(name, "stop"), timeout=180)
            _raw("POST", _c(name, "rename"), {"name": tmp})
            renamed = True
            _create(s, labels.get(LABEL_BY, ""), keep)
            if running:
                _report(name, 93, "Starting the container")
                note = _start(name)
        except Exception as e:
            LOG.error("recreating %s failed, putting the previous container back: %s", name, e)
            _roll_back(name, tmp, renamed, running)
            raise CtError(getattr(e, "kind", "command"),
                          f"{getattr(e, 'message', e)} - the previous container was put back unchanged")
        try:
            _raw("DELETE", _c(tmp), {"force": "true", "v": "false"}, timeout=300)
        except CtError as e:                # recover() removes it at the next start of the agent
            LOG.warning("the previous container %s could not be removed: %s", tmp, e)
    finally:
        _clear(name)
    LOG.info("docker container %s recreated", name)
    return {"name": name, "message": f"Container {name} updated" + (f"; {note}" if note else "")}


def _roll_back(name: str, tmp: str, renamed: bool, running: bool) -> None:
    steps: List[Callable[[], object]] = []
    if renamed:
        steps += [lambda: _raw("DELETE", _c(name), {"force": "true", "v": "false"}, timeout=300),
                  lambda: _raw("POST", _c(tmp, "rename"), {"name": name})]
    if running:
        steps.append(lambda: _raw("POST", _c(name, "start"), timeout=180))
    for step in steps:
        try:
            step()
        except CtError as e:
            if e.kind != "not_found":
                LOG.error("putting container %s back: %s", name, e)


# --------------------------------------------------------------------------- console
SHELL = "command -v bash >/dev/null 2>&1 && exec bash; exec sh"


def open_console(name: str, cols: int = 80, rows: int = 24) -> Tuple[dict, int]:
    """Start a shell in the container; returns (info, fd). The fd is the connection to Podman, which carries the
    terminal's bytes in both directions after the HTTP answer. The caller passes it to the API."""
    name = v.name(name)
    cols = v.integer(cols, "cols", 10, 1000)
    rows = v.integer(rows, "rows", 5, 500)
    if _state(_inspect(name)) != "running":
        raise CtError("conflict", f"Container {name} is not running")
    ex = _call("POST", _c(name, "exec"), body={"AttachStdin": True, "AttachStdout": True, "AttachStderr": True, "Tty": True,
                                               "Env": ["TERM=xterm-256color"], "Cmd": ["sh", "-c", SHELL]})["Id"]
    body = json.dumps({"Detach": False, "Tty": True, "h": rows, "w": cols}).encode()
    s = _connect(30)
    try:
        s.sendall(f"POST {API}/exec/{ex}/start HTTP/1.1\r\nHost: d\r\nContent-Type: application/json\r\n"
                  f"Connection: Upgrade\r\nUpgrade: tcp\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        head = b""
        while not head.endswith(b"\r\n\r\n"):       # byte by byte: what follows belongs to the terminal
            b = s.recv(1)
            if not b or len(head) > 16384:
                raise CtError("command", "Podman closed the console connection")
            head += b
        code = int(head.split(b" ", 2)[1])
        if code not in (101, 200):
            data = s.recv(65536)
            msg = _message(data[data.find(b"{"):data.rfind(b"}") + 1] or data)
            if "executable file" in msg:
                msg = "this image contains no shell"
            raise CtError("conflict", f"cannot open a console in {name}: {msg[:300]}")
        s.settimeout(None)
    except socket.timeout:
        s.close()
        raise CtError("timeout", "Podman did not open the console in time")
    except (OSError, ValueError, IndexError) as e:
        s.close()
        raise CtError("command", f"cannot open a console in {name}: {e}")
    except BaseException:
        s.close()
        raise
    LOG.info("console opened for docker container %s", name)
    return {"name": name, "exec": ex}, s.detach()


def console_resize(exec_id: str, cols: int, rows: int) -> dict:
    exec_id = v.string(exec_id, "exec_id", 64, 64, RE_EXEC)
    _raw("POST", f"{API}/exec/{exec_id}/resize",
         {"h": v.integer(rows, "rows", 5, 500), "w": v.integer(cols, "cols", 10, 1000)}, timeout=10)
    return {}


def _in_container(pid: int, container_id: str) -> bool:
    try:
        return bool(container_id) and container_id in Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return False


def console_close(exec_id: str) -> dict:
    """The browser window was closed: hang up the shell, which may otherwise keep running in the container."""
    exec_id = v.string(exec_id, "exec_id", 64, 64, RE_EXEC)
    for sig in ("SIGHUP", "SIGKILL"):
        try:
            j = _call("GET", f"{API}/exec/{exec_id}/json", timeout=10) or {}
        except CtError:                     # already gone
            return {}
        pid = int(j.get("Pid") or 0)
        if not j.get("Running") or pid <= 1 or not _in_container(pid, j.get("ContainerID", "")):
            return {}
        try:
            os.kill(pid, getattr(signal, sig))
        except OSError:
            return {}
        time.sleep(1.5)
    return {}
