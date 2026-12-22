# SPDX-License-Identifier: GPL-2.0-only
"""Docker container endpoints (containers, images, volumes, console).

Every operation goes through lsxve-agent (docker.* operations), which validates
its arguments again and talks to Podman. Downloads, creation, edits, power
operations and deletions run as tasks. The permissions are those of LXC
containers (ct.*). Environment variables and commands often hold passwords:
only users who may edit containers (ct.manage) see them.
"""
from __future__ import annotations

import asyncio
import threading
import time

from ..common import security, validate as v
from ..ct import docker
from . import terminal
from .context import Ctx, handler
from .httpd import Request, Response, WebSocket, json_response

POWER_LABELS = {"start": "Start", "stop": "Stop", "restart": "Restart", "kill": "Kill", "pause": "Pause",
                "unpause": "Resume"}
CREATE_FIELDS = set(docker.EDITABLE) | {"name", "start", "registry"}
SECRET_FIELDS = ("env", "command", "spec")


def _name(req: Request) -> str:
    return v.name(req.params["name"])


def _object(req: Request) -> dict:
    b = req.json()
    if not isinstance(b, dict):
        raise v.ValidationError("body", "must be an object")
    return b


def _only(b: dict, allowed: set) -> None:
    extra = sorted(set(b) - allowed)
    if extra:
        raise v.ValidationError(extra[0], "is not a known setting")


def register(ctx: Ctx) -> None:
    r = ctx.router
    agent = ctx.agent

    def follow(tc, key: str, op: str, timeout: float, **args) -> dict:
        """Run an agent operation and show the progress it reports in the task."""
        box: dict = {}

        def work():
            try:
                box["result"] = agent.call(op, timeout=timeout, **args)
            except Exception as e:  # noqa: BLE001 - raised again in the task
                box["error"] = e
        t = threading.Thread(target=work, name=f"follow-{op}", daemon=True)
        t.start()
        last = None
        while True:
            t.join(1.0)
            if not t.is_alive():
                break
            try:
                p = agent.call("docker.progress", timeout=10, key=key)
            except Exception:  # noqa: BLE001 - only the display
                continue
            if p != last and p.get("text"):
                last = p
                tc.progress(p["percent"], p["text"])
        if "error" in box:
            raise box["error"]
        return box["result"]

    def task(kind: str, desc: str, target: str, name: str, req: Request, fn) -> Response:
        def run(tc):
            try:
                return fn(tc)
            finally:
                ctx.bus.broadcast("ct", {"name": name, "change": kind, "docker": True})
        return json_response(ctx.tasks.submit(kind, desc, run, req.username, target, name, "ct"), 202)

    # -- containers --------------------------------------------------------------------------
    @handler
    async def status(req: Request) -> Response:
        return json_response(await ctx.run(agent.call, "docker.status", timeout=300))

    @handler
    async def list_all(req: Request) -> Response:
        return json_response(await ctx.run(agent.call, "docker.list", timeout=90))

    @handler
    async def get(req: Request) -> Response:
        c = await ctx.run(agent.call, "docker.get", timeout=60, name=_name(req))
        if "ct.manage" not in req.permissions:
            for k in SECRET_FIELDS:
                c.pop(k, None)
        return json_response(c)

    @handler
    async def create(req: Request) -> Response:
        b = _object(req)
        _only(b, CREATE_FIELDS)
        s = docker.validate_spec(b, on_host=False)      # fail fast with 422; the agent validates again
        docker.validate_registry(b.get("registry"))
        if v.boolean(b.get("start", True), "start"):
            ctx.require_not_maintenance("Starting containers")
        name = s["name"]
        ctx.audit(req, "docker.create", name, "submitted", image=s["image"], network=s["network"],
                  ports=[f"{p['host_port']}:{p['container_port']}/{p['protocol']}" for p in s["ports"]],
                  volumes=len(s["volumes"]), mounts=[str(m.get("source")) for m in s["mounts"] if isinstance(m, dict)])
        spec = {**b, "created_by": req.username}
        return task("docker.create", f"Create Docker container {name}", f"docker:{name}", name, req,
                    lambda tc: follow(tc, name, "docker.create", 7200, spec=spec))

    @handler
    async def update(req: Request) -> Response:
        name = _name(req)
        b = _object(req)
        _only(b, set(docker.EDITABLE) | {"registry"})
        registry = docker.validate_registry(b.pop("registry", None))
        if not b:
            raise v.ValidationError("body", "no changes supplied")
        # the whole result is checked by the agent, which knows the other settings; checked here is what was sent
        docker.validate_spec({"image": "scratch", "network": "nat", **b, "name": name}, on_host=False)
        ctx.require_not_maintenance("Changing Docker containers")
        ctx.audit(req, "docker.update", name, "submitted", changes=sorted(b))
        return task("docker.update", f"Change Docker container {name}", f"docker:{name}", name, req,
                    lambda tc: follow(tc, name, "docker.recreate", 7200, name=name, changes=b, registry=registry))

    @handler
    async def refresh_image(req: Request) -> Response:
        """The newest version of the container's image, with the same settings."""
        name = _name(req)
        b = _object(req)
        _only(b, {"registry"})
        registry = docker.validate_registry(b.get("registry"))
        ctx.require_not_maintenance("Changing Docker containers")
        ctx.audit(req, "docker.pull", name, "submitted")
        return task("docker.pull", f"Update the image of {name}", f"docker:{name}", name, req,
                    lambda tc: follow(tc, name, "docker.recreate", 7200, name=name, pull=True, registry=registry))

    @handler
    async def delete(req: Request) -> Response:
        name = _name(req)
        vols = req.q("volumes") == "1"
        ctx.audit(req, "docker.delete", name, "submitted", unnamed_volumes=vols)
        return task("docker.delete", f"Delete Docker container {name}", f"docker:{name}", name, req,
                    lambda tc: agent.call("docker.delete", timeout=900, name=name, volumes=vols))

    @handler
    async def power(req: Request) -> Response:
        name = _name(req)
        action = v.choice(req.params["action"], "action", POWER_LABELS)
        if action in ("start", "restart", "unpause"):
            ctx.require_not_maintenance("Starting containers")
        ctx.audit(req, f"docker.power.{action}", name)

        def run(tc):
            res = agent.call("docker.action", timeout=400, name=name, action=action)
            ctx.bus.event("info", "ct", f"Docker container {name}: {POWER_LABELS[action].lower()} ({res.get('state')})",
                          f"docker:{name}", name, req.username)
            return res
        return task(f"docker.power.{action}", f"{POWER_LABELS[action]} Docker container {name}", f"docker:{name}", name,
                    req, run)

    @handler
    async def logs(req: Request) -> Response:
        return json_response(await ctx.run(agent.call, "docker.logs", timeout=90, name=_name(req),
                                           tail=v.integer(req.q("tail") or "500", "tail", 1, 5000),
                                           timestamps=req.q("timestamps") == "1"))

    # -- images and volumes ------------------------------------------------------------------
    @handler
    async def images(req: Request) -> Response:
        return json_response(await ctx.run(agent.call, "docker.images", timeout=90))

    @handler
    async def image_pull(req: Request) -> Response:
        b = _object(req)
        _only(b, {"image", "registry"})
        ref = docker.normalize_image(v.require(b, "image"))
        registry = docker.validate_registry(b.get("registry"))
        ctx.audit(req, "docker.image.pull", ref, "submitted")
        return task("docker.image.pull", f"Download image {ref}", f"image:{ref}", ref, req,
                    lambda tc: follow(tc, "image:" + ref, "docker.image_pull", 7200, image=ref, registry=registry))

    @handler
    async def image_delete(req: Request) -> Response:
        image = v.string(req.params["id"], "image", 64, 71, docker.RE_IMAGE_ID)
        res = await ctx.run(agent.call, "docker.image_delete", timeout=600, image_id=image)
        ctx.audit(req, "docker.image.delete", image)
        return json_response(res)

    @handler
    async def image_prune(req: Request) -> Response:
        ctx.audit(req, "docker.image.prune", "", "submitted")
        return task("docker.image.prune", "Delete unused Docker images", "image:prune", "Docker images", req,
                    lambda tc: agent.call("docker.image_prune", timeout=3600))

    @handler
    async def volumes(req: Request) -> Response:
        return json_response(await ctx.run(agent.call, "docker.volumes", timeout=90))

    @handler
    async def volume_delete(req: Request) -> Response:
        vol = v.string(req.params["name"], "volume", 1, 64, docker.RE_VOLUME)
        res = await ctx.run(agent.call, "docker.volume_delete", timeout=600, volume=vol)
        ctx.audit(req, "docker.volume.delete", vol)
        return json_response(res)

    # -- console: xterm.js <-> WebSocket <-> connection to Podman (a shell in the container) --
    @handler
    async def console_ticket(req: Request) -> Response:
        name = _name(req)
        info = await ctx.run(agent.call, "docker.get", timeout=60, name=name)
        if info["state"] != "running":
            raise v.ValidationError("state", f"Container {name} is not running")
        now = time.time()
        for k in [k for k, t in ctx.console_tickets.items() if t["expires"] < now]:
            ctx.console_tickets.pop(k, None)
        ticket = security.new_token(24)
        ctx.console_tickets[ticket] = {"docker": name, "user_id": req.user["id"], "expires": now + 30,
                                       "session": req.session["token_hash"]}
        ctx.audit(req, "docker.console.open", name)
        return json_response({"ticket": ticket, "name": name, "path": f"/api/v1/docker-console?ticket={ticket}"})

    async def console_ws(req: Request, ws: WebSocket) -> None:
        t = ctx.console_tickets.pop(req.q("ticket", ""), None)
        if not t or "docker" not in t or t["expires"] < time.time() or t["user_id"] != req.user["id"] or \
                t["session"] != req.session["token_hash"] or "ct.console" not in req.permissions:
            await ws.close(4401, "invalid or expired console ticket")
            return
        try:
            cols = v.integer(req.q("cols", "80"), "cols", 10, 1000)
            rows = v.integer(req.q("rows", "24"), "rows", 5, 500)
            info, fd = await ctx.run(agent.call_fd, "docker.console", timeout=60, name=t["docker"], cols=cols, rows=rows)
        except Exception as e:  # noqa: BLE001
            await ws.close(4500, f"console unavailable: {getattr(e, 'message', e)}"[:120])
            return
        size: dict = {"want": (cols, rows), "have": (cols, rows), "busy": False}

        async def send_size() -> None:      # the terminal is Podman's: tell it, one request at a time, newest size last
            size["busy"] = True
            try:
                while size["want"] != size["have"]:
                    c, rw = size["have"] = size["want"]
                    try:
                        await ctx.run(agent.call, "docker.console_resize", timeout=15, exec_id=info["exec"], cols=c, rows=rw)
                    except Exception:  # noqa: BLE001 - the shell may have ended meanwhile
                        return
            finally:
                size["busy"] = False

        def resize(c: int, rw: int) -> None:
            size["want"] = (c, rw)
            if not size["busy"]:
                size["task"] = asyncio.ensure_future(send_size())
        try:
            await terminal.bridge(ws, fd, resize)
        finally:
            try:
                await ctx.run(agent.call, "docker.console_close", timeout=30, exec_id=info["exec"])
            except Exception:  # noqa: BLE001
                pass

    r.add("GET", "/api/v1/docker/status", status, "ct.view")
    r.add("GET", "/api/v1/docker/containers", list_all, "ct.view")
    r.add("POST", "/api/v1/docker/containers", create, "ct.manage")
    r.add("GET", "/api/v1/docker/containers/{name}", get, "ct.view")
    r.add("PATCH", "/api/v1/docker/containers/{name}", update, "ct.manage")
    r.add("DELETE", "/api/v1/docker/containers/{name}", delete, "ct.manage")
    r.add("POST", "/api/v1/docker/containers/{name}/power/{action}", power, "ct.power")
    r.add("POST", "/api/v1/docker/containers/{name}/pull", refresh_image, "ct.manage")
    r.add("GET", "/api/v1/docker/containers/{name}/logs", logs, "ct.console")
    r.add("POST", "/api/v1/docker/containers/{name}/console-ticket", console_ticket, "ct.console")
    r.add("GET", "/api/v1/docker/images", images, "ct.view")
    r.add("POST", "/api/v1/docker/images", image_pull, "ct.manage")
    r.add("POST", "/api/v1/docker/images/prune", image_prune, "ct.manage")
    r.add("DELETE", "/api/v1/docker/images/{id}", image_delete, "ct.manage")
    r.add("GET", "/api/v1/docker/volumes", volumes, "ct.view")
    r.add("DELETE", "/api/v1/docker/volumes/{name}", volume_delete, "ct.manage")
    r.add("GET", "/api/v1/docker-console", console_ws, "ct.console", websocket=True)
