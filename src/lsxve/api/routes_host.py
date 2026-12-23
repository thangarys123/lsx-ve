# SPDX-License-Identifier: GPL-2.0-only
"""Host summary, monitoring, configuration, security and log endpoints."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import threading
import time

from .. import PRODUCT, __build__, __version__
from ..agent.client import AgentError
from ..common import config, proc, validate as v
from ..host import hardware, update
from . import tls
from .context import Ctx, handler
from .httpd import HTTPError, Request, Response, json_response

RE_UNIT = re.compile(r"^[A-Za-z0-9@._:-]{1,80}$")


def register(ctx: Ctx) -> None:
    r = ctx.router
    hv = ctx.hv

    def _storage_totals() -> dict:
        try:
            pools = hv.list_pools()
            cap = sum(p["capacity"] for p in pools if p["active"])
            used = sum(p["allocation"] for p in pools if p["active"])
            return {"capacity": cap, "used": used, "free": cap - used, "datastores": len(pools)}
        except Exception:
            try:
                du = shutil.disk_usage("/var/lib/libvirt/images" if os.path.exists("/var/lib/libvirt/images") else "/")
                return {"capacity": du.total, "used": du.used, "free": du.free, "datastores": 0}
            except OSError:
                return {"capacity": 0, "used": 0, "free": 0, "datastores": 0}

    def _summary() -> dict:
        s = hardware.summary()
        hvs = hv.status()
        counts = {"running": 0, "stopped": 0, "paused": 0, "templates": 0}
        if hvs.get("available"):
            try:
                counts = hv.counts()
            except Exception:
                pass
        sensors = hardware.sensors()
        health = "unknown" if not sensors else ("critical" if any(x["status"] == "critical" for x in sensors) else
                                                 "warning" if any(x["status"] == "warning" for x in sensors) else "normal")
        last = ctx.sampler.history[-1] if ctx.sampler.history else None
        return {**s, "product": PRODUCT, "version": __version__, "build": __build__, "management": hardware.management_addresses(),
                "hypervisor": hvs, "vms": counts, "storage": _storage_totals(), "health": health,
                "sensors_count": len(sensors), "current": last}

    @handler
    async def public_info(req: Request) -> Response:
        return json_response({"product": PRODUCT, "version": __version__, "build": __build__, "hostname": hardware.hostname()})

    def rpm_probe(rpm_list: list, install: list = None) -> dict:
        """Which of a release's Rocky Linux / EPEL packages this host has in an older version or lacks."""
        return ctx.agent.call("host.rpm_status", timeout=120, rpms=rpm_list, install=install or [])

    @contextlib.contextmanager
    def _rpm_progress(tc, lo: int, hi: int):
        """While host.rpm_upgrade runs, read the agent's dnf progress once a second and show it as task
        progress between lo and hi, with what dnf is doing (downloading 3 of 52 packages, ...)."""
        stop = threading.Event()
        words = {"downloading": "downloading packages", "installing": "installing",
                 "verifying": "verifying", "metadata": "reading the package repositories"}

        def poll() -> None:
            last = None
            while not stop.wait(1.0):
                try:
                    p = ctx.agent.call("host.rpm_progress", timeout=5)
                except Exception:  # noqa: BLE001 - an agent without the call (or busy): keep the last value
                    continue
                if not p or not p.get("running"):
                    continue
                pct = lo + (hi - lo) * int(p.get("percent") or 0) // 100
                step = words.get(p.get("phase") or "", "")
                if p.get("total"):
                    step += f" {p.get('done', 0)} / {p['total']}"
                cur = (pct, step)
                if cur != last:
                    last = cur
                    tc.progress(pct, "Installing Rocky Linux updates" + (f": {step}" if step else ""))

        th = threading.Thread(target=poll, name="rpm-progress", daemon=True)
        th.start()
        try:
            yield
        finally:
            stop.set()
            th.join(timeout=3)

    # updates from the GitHub repository (host/update.py: check + download, host/updater.py: install)
    @handler
    async def update_status(req: Request) -> Response:
        return json_response(update.status())

    @handler
    async def update_check(req: Request) -> Response:
        if not update.enabled():
            raise HTTPError(409, 'Updates are switched off on this host ("update_url": "off").')
        st = await ctx.run(update.check, None, rpm_probe)
        ctx.audit(req, "host.update.check", (st.get("latest") or {}).get("version", ""),
                  "failure" if st.get("error") else "success")
        return json_response(st)

    @handler
    async def update_channel(req: Request) -> Response:
        """Release or beta; looks for the newest update of the chosen channel right away."""
        b = req.json()
        name = v.choice(b.get("channel") if isinstance(b, dict) else None, "channel", update.CHANNELS)
        if not update.enabled():
            raise HTTPError(409, 'Updates are switched off on this host ("update_url": "off").')
        try:
            await ctx.run(update.set_channel, name)
        except update.UpdateError as e:
            raise HTTPError(409, str(e), "update_channel")
        ctx.audit(req, "host.update.channel", name)
        return json_response(await ctx.run(update.check, None, rpm_probe))

    @handler
    async def update_install(req: Request) -> Response:
        if not update.enabled():
            raise HTTPError(409, 'Updates are switched off on this host ("update_url": "off").')
        st = await ctx.run(update.check, None, rpm_probe)   # always install what the source names right now
        latest = st.get("latest") or {}
        if st.get("error"):
            raise HTTPError(502, f"The update source could not be read: {st['error']}", "update_source")
        if not st.get("available"):
            raise HTTPError(409, f"LSX-VE {__version__} (build {__build__}) and its packages are up to date", "up_to_date")
        if not st.get("installable"):
            raise HTTPError(409, f"LSX-VE {latest.get('version')} has no update package in its manifest", "no_package")
        user = req.username
        ver = latest["version"]
        lsx = bool(st.get("lsxve_available")) and bool(latest.get("package"))   # new LSX-VE software
        rpm_list = latest.get("rpms") or []
        n_rpm = int((st.get("rpm_updates") or {}).get("count") or 0)            # outdated Rocky / EPEL packages
        target = f"LSX-VE {ver}" if lsx else "Rocky Linux updates"
        pkg = latest.get("package")
        beta = " (beta)" if latest.get("channel") == "beta" else ""

        # task progress = what Manage > Update shows like a desktop OS update: 0-35 downloading LSX-VE,
        # 35-94 installing (verify, Rocky Linux packages with dnf, LSX-VE), 94-100 restarting the
        # management services; see updatePhase in HostManage.tsx
        def run(tc):
            """Install, and record every part in the update history - also when it fails."""
            done: list = []
            try:
                return run_steps(tc, done)
            except Exception as e:
                planned = ([{"kind": "rpm", "title": f"Rocky Linux updates: {n_rpm} package{'s' if n_rpm != 1 else ''}"}]
                           if n_rpm and not any(d["kind"] == "rpm" for d in done) else []) +                           ([{"kind": "lsxve", "title": f"LSX-VE {ver}{beta}"}]
                           if lsx and not any(d["kind"] == "lsxve" for d in done) else [])
                for d in planned:
                    d.update(ok=False, error=str(getattr(e, "message", e))[:300])
                done += planned
                raise
            finally:
                now = time.time()
                update.add_history([{"id": tc.id, "time": now, "ok": True, **d} for d in done])

        def run_steps(tc, done: list):
            res: dict = {"version": __version__, "build": __build__, "services_restart": lsx}
            reasons: list = []
            if lsx:
                tc.progress(0, f"Downloading LSX-VE {ver} (build {latest['build']})")
                name = update.download(pkg, lambda pct, msg: tc.progress(pct * 35 // 100, msg))
                tc.progress(37, "Verifying the update package")
                ctx.agent.call("host.update_prepare", timeout=300, file=name, sha256=pkg["sha256"], version=ver)
            if n_rpm:
                # before LSX-VE: if dnf fails, nothing of LSX-VE has changed yet (dnf itself is all-or-nothing)
                tc.progress(40, f"Installing Rocky Linux updates: {n_rpm} package{'s' if n_rpm != 1 else ''} (dnf)")
                with _rpm_progress(tc, 40, 75):
                    r = ctx.agent.call("host.rpm_upgrade", timeout=3700, rpms=rpm_list,
                                       install=latest.get("install") or [])
                res["rpms_upgraded"] = r.get("upgraded", 0) + len(r.get("installed") or [])   # updated + new
                ks = r.get("kernel_state") or {}
                if ks.get("restart_needed") and ks.get("newest"):
                    reasons.append(f"Linux kernel {ks['newest']}")
                waiting = r.get("waiting") or []
                wait_ids = {(x["name"], x["arch"]) for x in waiting}
                names = [f"{x['name']} {x['evr']}" for x in (st.get("rpm_updates") or {}).get("pending") or []
                         if (x["name"], x.get("arch")) not in wait_ids] + [f"{n} (new)" for n in r.get("installed") or []]
                detail = ", ".join(names[:40]) + (f", +{len(names) - 40} more" if len(names) > 40 else "")
                if waiting:
                    res["rpms_waiting"] = waiting
                    later = ", ".join(f"{x['name']} {x['evr']}" for x in waiting[:10])
                    detail += (" · " if detail else "") + (f"not on this host's mirror yet (installed with a later update): "
                                                           f"{later}")
                    ctx.bus.event("warning", "host", f"{len(waiting)} Rocky Linux update(s) are not on this host's "
                                                     f"package mirror yet and stay pending: {later}", "host", target, user)
                done.append({"kind": "rpm", "title": f"Rocky Linux updates: {res['rpms_upgraded']} package"
                             f"{'s' if res['rpms_upgraded'] != 1 else ''}", "kernel": ks.get("newest") if reasons else None,
                             "detail": detail})
                ctx.bus.event("info", "host", f"Rocky Linux updates installed: {res['rpms_upgraded']} package(s)"
                              + (f", new kernel {ks['newest']}" if reasons else ""), "host", target, user)
            if lsx:
                tc.progress(75, f"Installing LSX-VE {ver}")
                res.update(ctx.agent.call("host.update_install", timeout=1200, version=ver))
                res["services_restart"] = True
                done.append({"kind": "lsxve", "title": f"LSX-VE {ver}{beta}",
                             "detail": f"build {latest['build']}, updated from {__version__} (build {__build__})",
                             "changes": update.new_notes(latest)})
                reasons += list(res.get("reboot_reasons") or [])
                if latest.get("reboot"):              # the release itself asks for a restart (build.py --reboot)
                    reasons.append("the release asks for a restart")
            before = update.status()                  # a restart still pending from earlier stays pending
            if before.get("reboot_pending"):
                reasons = list(before.get("reboot_reasons") or []) + reasons
            reasons = list(dict.fromkeys(reasons))
            res["reboot_required"], res["reboot_reasons"] = bool(reasons), reasons
            if lsx or reasons:
                rec = update.status().get("last_install") or {}
                if lsx:
                    rec = {k: res.get(k) for k in ("version", "build", "previous", "previous_build", "installed")}
                    rec["channel"] = latest.get("channel") or "release"
                rec.update(reboot_required=bool(reasons), reboot_reasons=reasons,
                           installed=rec.get("installed") or time.time())
                try:
                    update.UPDATE_DIR.mkdir(parents=True, exist_ok=True)
                    update.INSTALL_FILE.write_text(json.dumps(rec))
                except OSError:
                    pass
            try:                                      # refresh what the page shows (packages now current)
                update.check(None, rpm_probe)
            except Exception:  # noqa: BLE001
                pass
            if not lsx:
                tc.progress(100, f"Rocky Linux updates installed: {res.get('rpms_upgraded', 0)} package(s)")
                return {**res, "message": f"Rocky Linux updates installed: {res.get('rpms_upgraded', 0)} package(s)"}
            ctx.bus.event("info", "host", f"LSX-VE {ver} installed (was {__version__}); "
                                          "management services are restarting", "host", target, user)
            tc.progress(94, "Restarting the management services")
            res.update(ctx.agent.call("host.update_finish", timeout=60, version=ver))   # restart in 4 s
            return res

        what = (f"LSX-VE {ver}{beta}" if lsx else "") + (" and " if lsx and n_rpm else "") + \
            (f"{n_rpm} Rocky Linux update{'s' if n_rpm != 1 else ''}" if n_rpm else "")
        ctx.audit(req, "host.update.install", ver, "submitted", rpms=n_rpm)
        t = ctx.tasks.submit("host.update", f"Install {what}", run, user, "host:update", target, "host")
        return json_response(t, 202)

    @handler
    async def update_history(req: Request) -> Response:
        """Installed updates, newest first: the history file, plus older update tasks recorded before it."""
        def collect():
            rows = update.history()
            seen = {e.get("id") for e in rows}
            for t in ctx.db.all("SELECT * FROM tasks WHERE kind='host.update' ORDER BY created DESC LIMIT 200"):
                if t["id"] in seen or t["state"] in ("queued", "running"):
                    continue
                rows.append({"id": t["id"], "kind": "task", "title": (t["description"] or "").replace("Install ", "", 1),
                             "time": t.get("finished") or t["created"], "ok": t["state"] == "success",
                             "error": None if t["state"] == "success" else (t.get("message") or "")[:300]})
            # entries recorded before release notes existed: take the notes of that version from the manifest
            notes = {c["version"]: c for c in (update.status().get("latest") or {}).get("changes") or []}
            for e in rows:
                m = re.match(r"^LSX-VE (\d+\.\d+\.\d+)", e.get("title") or "")
                if m and not e.get("changes") and m.group(1) in notes:
                    e["changes"] = [notes[m.group(1)]]
            rows.sort(key=lambda e: e.get("time") or 0, reverse=True)
            return rows[:update.HISTORY_MAX]
        return json_response(await ctx.run(collect))

    @handler
    async def summary(req: Request) -> Response:
        return json_response(await ctx.run(_summary))

    @handler
    async def hw(req: Request) -> Response:
        def collect():
            return {"dmi": hardware.dmi(), "cpu": hardware.cpu_info(), "memory": hardware.memory_info(),
                    "pci": hardware.pci_devices(), "sensors": hardware.sensors(), "nics": hardware.physical_nics(),
                    "firmware": hardware.firmware_mode(), "secure_boot": hardware.secure_boot(),
                    "iommu": hardware.iommu_enabled(), "kvm": hardware.kvm_status()}
        return json_response(await ctx.run(collect))

    @handler
    async def metrics(req: Request) -> Response:
        since = float(req.q("since", "0") or 0)
        return json_response({"interval": ctx.cfg["metrics_interval"], "samples": ctx.sampler.series(since),
                              "vms": ctx.last_vm_stats})

    # -- configuration --------------------------------------------------
    @handler
    async def host_config(req: Request) -> Response:
        def collect():
            out = {"hostname": hardware.hostname(), "agent": True, "errors": {}}
            for key, op in (("time", "host.get_time"), ("dns", "host.get_dns"), ("ssh", "host.get_ssh")):
                try:
                    out[key] = ctx.agent.call(op, timeout=20)
                except AgentError as e:
                    out[key] = None
                    if e.kind == "unavailable":      # agent socket not reachable at all
                        out["agent"] = False
                        out["agent_error"] = e.message
                    else:                            # a single read failed; the agent itself works
                        out["errors"][key] = e.message
                except Exception as e:  # noqa
                    out[key] = None
                    out["errors"][key] = str(e)
            return out
        return json_response(await ctx.run(collect))

    @handler
    async def timezones(req: Request) -> Response:
        return json_response(await ctx.run(ctx.agent.call, "host.list_timezones"))

    def change(op: str, action: str, perm_event: str, build):
        @handler
        async def h(req: Request) -> Response:
            args = build(req.json())
            try:
                res = await ctx.run(ctx.agent.call, op, **args)
            except Exception:
                ctx.audit(req, action, "", "failure", **{k: val for k, val in args.items() if k != "password"})
                raise
            ctx.audit(req, action, "", **{k: val for k, val in args.items() if k != "password"})
            ctx.bus.event("info", "host", perm_event.format(**args) if "{" in perm_event else perm_event, "host",
                          hardware.hostname(), req.username)
            return json_response(res)
        return h

    r.add("GET", "/api/v1/public/info", public_info, auth=False)
    r.add("GET", "/api/v1/host/summary", summary, "host.view")
    r.add("GET", "/api/v1/host/update", update_status, "host.view")
    r.add("POST", "/api/v1/host/update/check", update_check, "host.config")
    r.add("PUT", "/api/v1/host/update/channel", update_channel, "host.config")
    r.add("POST", "/api/v1/host/update/install", update_install, "host.config")
    r.add("GET", "/api/v1/host/update/history", update_history, "host.view")
    r.add("GET", "/api/v1/host/hardware", hw, "host.view")
    r.add("GET", "/api/v1/host/metrics", metrics, "host.view")
    r.add("GET", "/api/v1/host/config", host_config, "host.view")
    r.add("GET", "/api/v1/host/timezones", timezones, "host.view")
    r.add("PUT", "/api/v1/host/hostname", change("host.set_hostname", "host.hostname", "Host name changed to {hostname}",
                                                 lambda b: {"hostname": v.hostname(v.require(b, "hostname"))}),
          "host.config")
    r.add("PUT", "/api/v1/host/dns", change("host.set_dns", "host.dns", "DNS configuration changed",
                                            lambda b: {"servers": v.list_of(b.get("servers", []), "servers",
                                                                            lambda x, f: v.ip_address(x, f), 4),
                                                       "search": v.list_of(b.get("search", []), "search", v.hostname, 6)}),
          "host.config")
    r.add("PUT", "/api/v1/host/ntp", change("host.set_ntp", "host.ntp", "NTP configuration changed",
                                            lambda b: {"servers": v.list_of(b.get("servers", []), "servers",
                                                                            v.host_or_ip, 8),
                                                       "enabled": v.boolean(b.get("enabled", True), "enabled")}),
          "host.config")
    r.add("PUT", "/api/v1/host/timezone", change("host.set_timezone", "host.timezone", "Time zone set to {tz}",
                                                 lambda b: {"tz": v.string(v.require(b, "timezone"), "timezone", 1, 64,
                                                                           v.RE_TZ)}), "host.config")
    r.add("PUT", "/api/v1/host/ssh", change("host.set_ssh", "host.ssh", "SSH configuration changed",
                                            lambda b: {"enabled": v.boolean(v.require(b, "enabled"), "enabled"),
                                                       "permit_root_login": v.choice(
                                                           b.get("permit_root_login", "prohibit-password"),
                                                           "permit_root_login", ("yes", "no", "prohibit-password"))}),
          "host.config")
    r.add("POST", "/api/v1/host/firewall", change("firewall.change", "host.firewall", "Firewall rule {op}: {value}",
                                                  lambda b: {"op": v.choice(b.get("op"), "op", ("add", "remove")),
                                                             "kind": v.choice(b.get("kind"), "kind", ("service", "port")),
                                                             "value": v.string(b.get("value"), "value", 1, 64)}),
          "host.config")
    r.add("PUT", "/api/v1/host/root-password", change("host.set_root_password", "host.root_password",
                                                      "Host root password changed",
                                                      lambda b: {"password": v.password(v.require(b, "password"))}),
          "security.manage")

    @handler
    async def firewall(req: Request) -> Response:
        return json_response(await ctx.run(ctx.agent.call, "firewall.status"))

    @handler
    async def services(req: Request) -> Response:
        return json_response(await ctx.run(ctx.agent.call, "host.list_services"))

    @handler
    async def service_action(req: Request) -> Response:
        name = v.string(req.params["name"], "name", 1, 40, RE_UNIT)
        action = v.choice(req.params["action"], "action", ("start", "stop", "restart", "enable", "disable"))
        res = await ctx.run(ctx.agent.call, "host.service_action", name=name, action=action)
        ctx.audit(req, "host.service", name, action=action)
        ctx.bus.event("info", "host", f"Service {name}: {action}", "host", hardware.hostname(), req.username)
        return json_response(res)

    @handler
    async def power(req: Request) -> Response:
        b = req.json()
        action = v.choice(b.get("action"), "action", ("reboot", "poweroff"))
        if b.get("confirm") != hardware.hostname():
            raise v.ValidationError("confirm", "type the host name to confirm")
        reason = v.text(b.get("reason", ""), "reason", 200)
        ctx.audit(req, f"host.{action}", hardware.hostname(), reason=reason)
        ctx.bus.event("warning", "host", f"Host {'reboot' if action == 'reboot' else 'shutdown'} requested"
                      + (f": {reason}" if reason else ""), "host", hardware.hostname(), req.username)
        return json_response(await ctx.run(ctx.agent.call, "host.power", action=action))

    # -- certificates ---------------------------------------------------
    @handler
    async def cert_info(req: Request) -> Response:
        return json_response(await ctx.run(tls.info))

    @handler
    async def cert_install(req: Request) -> Response:
        b = req.json()
        cert = v.text(v.require(b, "certificate"), "certificate", 64 * 1024)
        key = v.text(v.require(b, "private_key"), "private_key", 32 * 1024)
        if ctx.ssl_ctx is None:
            raise HTTPError(409, "TLS is not enabled on this listener")
        try:
            res = await ctx.run(tls.install, cert, key, ctx.ssl_ctx)
        except ValueError as e:
            ctx.audit(req, "host.certificate.install", "", "failure", error=str(e))
            raise HTTPError(422, str(e), "invalid_certificate")
        ctx.audit(req, "host.certificate.install", res.get("subject", ""))
        ctx.bus.event("info", "host", "Custom TLS certificate installed", "host", hardware.hostname(), req.username)
        return json_response(res)

    @handler
    async def cert_regen(req: Request) -> Response:
        if ctx.ssl_ctx is None:
            raise HTTPError(409, "TLS is not enabled on this listener")
        mg = hardware.management_addresses()
        ips = [a.split("/")[0] for a in mg["ipv4"] + mg["ipv6"]]
        await ctx.run(tls.generate_self_signed, hardware.hostname(), ips)
        ctx.ssl_ctx.load_cert_chain(str(tls.CERT), str(tls.KEY))
        ctx.audit(req, "host.certificate.regenerate", hardware.hostname())
        ctx.bus.event("info", "host", "Self-signed TLS certificate regenerated", "host", hardware.hostname(), req.username)
        return json_response(await ctx.run(tls.info))

    # -- logs -----------------------------------------------------------
    @handler
    async def logs(req: Request) -> Response:
        args = ["/usr/bin/journalctl", "--no-pager", "-o", "json", "-q"]
        lines = v.integer(req.q("lines", "200"), "lines", 1, 2000)
        args += ["-n", str(lines)]
        unit = req.q("unit")
        if unit:
            args += ["-u", v.string(unit, "unit", 1, 80, RE_UNIT)]
        prio = req.q("priority")
        if prio:
            args += ["-p", v.choice(prio, "priority", ("emerg", "alert", "crit", "err", "warning", "notice", "info",
                                                      "debug"))]
        grep = req.q("grep")
        if grep:
            args += ["--case-sensitive=false", "-g", v.string(grep, "grep", 1, 100)]
        boot = req.q("boot")
        if boot == "current":
            args += ["-b"]
        if not proc.which("/usr/bin/journalctl"):
            raise HTTPError(503, "journalctl is not available on this system")

        def run():
            cp = proc.run(args, timeout=30, check=False)
            out = []
            for line in cp.stdout.splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                msg = e.get("MESSAGE")
                if isinstance(msg, list):
                    msg = bytes(msg).decode("utf-8", "replace")
                out.append({"ts": int(e.get("__REALTIME_TIMESTAMP", 0)) / 1e6, "priority": int(e.get("PRIORITY", 6)),
                            "unit": e.get("_SYSTEMD_UNIT") or e.get("SYSLOG_IDENTIFIER", ""),
                            "ident": e.get("SYSLOG_IDENTIFIER", ""), "pid": e.get("_PID"), "message": msg})
            return out
        return json_response(await ctx.run(run))

    r.add("GET", "/api/v1/host/firewall", firewall, "host.view")
    r.add("GET", "/api/v1/host/services", services, "host.view")
    r.add("POST", "/api/v1/host/services/{name}/{action}", service_action, "host.config")
    r.add("POST", "/api/v1/host/power", power, "host.power")
    r.add("GET", "/api/v1/host/certificate", cert_info, "host.view")
    r.add("POST", "/api/v1/host/certificate", cert_install, "host.config", max_body=128 * 1024)
    r.add("POST", "/api/v1/host/certificate/regenerate", cert_regen, "host.config")
    r.add("GET", "/api/v1/host/logs", logs, "logs.view")
