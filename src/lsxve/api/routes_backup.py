# SPDX-License-Identifier: GPL-2.0-only
"""Backup servers, backups and backup jobs: see backups.py."""
from __future__ import annotations

import re

from ..backup.protocol import RE_SNAPSHOT_TIME, LbtpError
from ..common import validate as v
from ..ct import lxc
from .backups import BackupManager, options
from .context import Ctx, handler
from .httpd import HTTPError, Request, Response, json_response

RE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _ref(x, typ=None) -> tuple:
    get = x.get if isinstance(x, dict) else (lambda k: None)
    return (typ or v.choice(get("type"), "type", ("vm", "ct")), v.string(get("id"), "id", 1, 128, RE_ID),
            v.string(get("time"), "time", 16, 16, RE_SNAPSHOT_TIME))


def _lbtp(fn):
    """Errors of the backup server become HTTP errors."""
    @handler
    async def wrapped(req: Request) -> Response:
        try:
            return await fn(req)
        except LbtpError as e:
            code = {"forbidden": 403, "not_found": 404, "conflict": 409, "invalid": 422, "protected": 409}.get(e.code, 502)
            raise HTTPError(code, f"Backup server: {e.message}", "backup_server")
    return wrapped


def register(ctx: Ctx) -> None:
    r = ctx.router
    bm: BackupManager = ctx.backups

    def sid(req: Request) -> int:
        try:
            return int(req.params["id"])
        except ValueError:
            raise HTTPError(404, "not found", "not_found")

    # -- servers
    @_lbtp
    async def servers(req: Request) -> Response:
        return json_response(await ctx.run(bm.servers))

    @_lbtp
    async def server_add(req: Request) -> Response:
        s = await ctx.run(bm.save_server, req.json())
        ctx.audit(req, "backup.server.add", s["name"], address=s["address"], datastore=s["datastore"])
        ctx.bus.event("info", "storage", f"Backup server {s['name']} added", "host", s["name"], req.username)
        return json_response(s, 201)

    @_lbtp
    async def server_edit(req: Request) -> Response:
        s = await ctx.run(bm.save_server, req.json(), sid(req))
        ctx.audit(req, "backup.server.edit", s["name"], address=s["address"], datastore=s["datastore"])
        return json_response(s)

    @_lbtp
    async def server_delete(req: Request) -> Response:
        s = await ctx.run(bm.delete_server, sid(req))
        ctx.audit(req, "backup.server.remove", s["name"])
        ctx.bus.event("info", "storage", f"Backup server {s['name']} removed", "host", s["name"], req.username)
        return json_response({"message": f"{s['name']} removed; its backups stay on the server"})

    # -- backups on a server
    @_lbtp
    async def backups(req: Request) -> Response:
        return json_response(await ctx.run(lambda: bm.groups(bm.server(sid(req)))))

    @_lbtp
    async def describe(req: Request) -> Response:
        ref = _ref({k: (req.query.get(k) or [None])[0] for k in ("type", "id", "time")})
        return json_response(await ctx.run(lambda: bm.describe(bm.server(sid(req)), *ref)))

    def on_server(op: str, args, action: str):
        @_lbtp
        async def fn(req: Request) -> Response:
            b = req.json()
            t, i, when = _ref(b)

            def run():
                s = bm.server(sid(req))
                with bm.connect(s) as c:
                    return s, c.call(op, datastore=s["datastore"], type=t, id=i, time=when, **args(b))
            s, res = await ctx.run(run)
            ctx.audit(req, action, f"{t}/{i}/{when}", server=s["name"])
            ctx.bus.broadcast("backup", {"type": t, "id": i})
            return json_response(res)
        return fn

    # -- backup and restore
    @_lbtp
    async def vm_backups(req: Request) -> Response:
        return json_response(await ctx.run(bm.of_guest, "vm", v.uuid(req.params["uuid"]).lower()))

    @_lbtp
    async def ct_backups(req: Request) -> Response:
        name = lxc.ct_name(req.params["name"])
        return json_response(await ctx.run(lambda: bm.of_guest("ct", bm.ct_backup_id(name))))

    def backup_now(vm: bool):
        @_lbtp
        async def fn(req: Request) -> Response:
            b = req.json()
            gid = v.uuid(req.params["uuid"]).lower() if vm else lxc.ct_name(req.params["name"])
            opts, comment = options(b), v.text(b.get("comment") or "", "comment", 200)
            s = await ctx.run(bm.server, b.get("server"))
            t = await ctx.run(bm.start_vm if vm else bm.start_ct, gid, s, opts, req.username, comment)
            ctx.audit(req, "backup.create", t["target_name"], "submitted", server=s["name"])
            return json_response(t, 202)
        return fn

    def restore(vm: bool):
        @_lbtp
        async def fn(req: Request) -> Response:
            b = req.json()
            _, i, when = _ref(b, "vm" if vm else "ct")
            s = await ctx.run(bm.server, b.get("server"))
            t = await ctx.run(bm.start_restore_vm if vm else bm.start_restore_ct, s, i, when, b, req.username)
            ctx.audit(req, "backup.restore", t["target_name"], "submitted", server=s["name"], backup=f"{i}/{when}",
                      replace=bool(b.get("replace")))
            return json_response(t, 202)
        return fn

    @_lbtp
    async def active(req: Request) -> Response:
        return json_response(bm.active())

    def cancel(vm: bool):
        @_lbtp
        async def fn(req: Request) -> Response:
            t = req.params["task"]
            run = bm.running.get(t)
            if run and run["type"] != ("vm" if vm else "ct"):
                raise HTTPError(404, "no such task", "not_found")
            res = await ctx.run(bm.cancel, t)
            ctx.audit(req, "backup.cancel", run["name"] if run else t)
            return json_response(res)
        return fn

    # -- jobs
    @_lbtp
    async def jobs(req: Request) -> Response:
        return json_response(await ctx.run(bm.jobs))

    @_lbtp
    async def job_add(req: Request) -> Response:
        j = await ctx.run(bm.save_job, req.json())
        ctx.audit(req, "backup.job.add", j["name"])
        return json_response(j, 201)

    @_lbtp
    async def job_edit(req: Request) -> Response:
        j = await ctx.run(bm.save_job, req.json(), sid(req))
        ctx.audit(req, "backup.job.edit", j["name"])
        return json_response(j)

    @_lbtp
    async def job_delete(req: Request) -> Response:
        j = await ctx.run(bm.delete_job, sid(req))
        ctx.audit(req, "backup.job.delete", j["name"])
        return json_response({"message": f"Backup job {j['name']} deleted"})

    @_lbtp
    async def job_run(req: Request) -> Response:
        res = await ctx.run(bm.run_job, sid(req), req.username)
        ctx.audit(req, "backup.job.run", str(sid(req)))
        return json_response(res, 202)

    @_lbtp
    async def job_cancel(req: Request) -> Response:
        res = await ctx.run(bm.cancel_job, sid(req))
        ctx.audit(req, "backup.job.cancel", str(sid(req)))
        return json_response(res)

    p = "/api/v1/backup"
    r.add("GET", p + "/servers", servers, "storage.view")
    r.add("POST", p + "/servers", server_add, "storage.manage")
    r.add("PATCH", p + "/servers/{id}", server_edit, "storage.manage")
    r.add("DELETE", p + "/servers/{id}", server_delete, "storage.manage")
    r.add("GET", p + "/servers/{id}/backups", backups, "storage.view")
    r.add("GET", p + "/servers/{id}/describe", describe, "storage.view")
    r.add("POST", p + "/servers/{id}/delete", on_server("delete", lambda b: {}, "backup.delete"), "storage.manage")
    r.add("POST", p + "/servers/{id}/notes", on_server("set_notes", lambda b: {"notes": v.text(b.get("notes") or "", "notes", 1000)},
                                                       "backup.notes"), "storage.manage")
    r.add("POST", p + "/servers/{id}/protect", on_server(
        "set_protected", lambda b: {"protected": v.boolean(b.get("protected"), "protected")}, "backup.protect"), "storage.manage")
    r.add("GET", p + "/active", active, "storage.view")
    r.add("GET", p + "/jobs", jobs, "storage.view")
    r.add("POST", p + "/jobs", job_add, "storage.manage")
    r.add("PATCH", p + "/jobs/{id}", job_edit, "storage.manage")
    r.add("DELETE", p + "/jobs/{id}", job_delete, "storage.manage")
    r.add("POST", p + "/jobs/{id}/run", job_run, "storage.manage")
    r.add("POST", p + "/jobs/{id}/cancel", job_cancel, "storage.manage")
    r.add("GET", "/api/v1/vms/{uuid}/backups", vm_backups, "vm.view")
    r.add("POST", "/api/v1/vms/{uuid}/backups", backup_now(True), "vm.snapshot")
    r.add("GET", "/api/v1/containers/{name}/backups", ct_backups, "ct.view")
    r.add("POST", "/api/v1/containers/{name}/backups", backup_now(False), "ct.snapshot")
    r.add("POST", p + "/restore/vm", restore(True), "vm.manage")
    r.add("POST", p + "/restore/ct", restore(False), "ct.manage")
    r.add("POST", p + "/cancel/vm/{task}", cancel(True), "vm.snapshot")
    r.add("POST", p + "/cancel/ct/{task}", cancel(False), "ct.snapshot")
