# SPDX-License-Identifier: GPL-2.0-only
"""Moving virtual machines between hosts (driven by the LSX-VE Management Console): see hv/migration.py."""
from __future__ import annotations

import os
import re
import secrets
import time
import xml.etree.ElementTree as ET

from ..common import security, validate as v
from ..host import hardware, vbios
from ..hv import domxml, migration as mig
from .context import Ctx, handler
from .httpd import HTTPError, Request, Response, json_response

INCOMING_TTL = 24 * 3600
RE_TARGET = re.compile(r"^(vd|sd|hd)[a-z]{1,2}$")
RE_PCI = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
RE_USBID = re.compile(r"^[0-9a-f]{4}$")
RE_DEVID = re.compile(r"^(pci:[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]|usb:[0-9a-f]{4}:[0-9a-f]{4})$")
MAX_XML = 2 * 1024 * 1024


def _xml(x, field: str) -> str:
    if not isinstance(x, str) or not 20 <= len(x) <= MAX_XML or "\x00" in x:
        raise v.ValidationError(field, "must be an XML document")
    s = x
    try:
        ET.fromstring(s)
    except ET.ParseError as e:
        raise v.ValidationError(field, f"not valid XML: {e}")
    return s


def _nic_target(x, field):
    if not isinstance(x, dict):
        raise v.ValidationError(field, "must be an object")
    kind = v.choice(x.get("type", "network"), f"{field}.type", ("network", "bridge"))
    src = v.name(x.get("source"), f"{field}.source") if kind == "network" else v.ifname(x.get("source"), f"{field}.source")
    return {"type": kind, "source": src}


def _hostdev_target(x, field):
    if x is None:
        return None
    if not isinstance(x, dict):
        raise v.ValidationError(field, "must be an object or null")
    t = v.choice(x.get("type"), f"{field}.type", ("pci", "usb"))
    if t == "pci":
        return {"type": "pci", "address": v.string(str(x.get("address", "")).lower(), f"{field}.address", 12, 12, RE_PCI)}
    return {"type": "usb", "vendor": v.string(str(x.get("vendor", "")).lower(), f"{field}.vendor", 4, 4, RE_USBID),
            "product": v.string(str(x.get("product", "")).lower(), f"{field}.product", 4, 4, RE_USBID)}


def _package(p) -> dict:
    """The part of a source package the target relies on (validated; the XML is adapted, never used as it is)."""
    if not isinstance(p, dict):
        raise v.ValidationError("package", "must be an object")
    if p.get("version") != mig.PACKAGE_VERSION:
        raise v.ValidationError("package", "the source host runs another LSX-VE version: update both hosts")
    out = {"uuid": v.uuid(p.get("uuid"), "package.uuid").lower(), "name": v.vm_name(p.get("name"), "package.name"),
           "state": v.string(p.get("state", ""), "package.state", 0, 20), "xml": _xml(p.get("xml"), "package.xml"),
           "firmware": v.choice(p.get("firmware", "bios"), "package.firmware", ("bios", "uefi")),
           "secure_boot": bool(p.get("secure_boot")), "tpm": bool(p.get("tpm")), "template": bool(p.get("template")),
           "autostart": bool(p.get("autostart")),
           "nvram_path": p.get("nvram_path") if isinstance(p.get("nvram_path"), str) else None,
           "loader": p.get("loader") if isinstance(p.get("loader"), str) else None,
           "host_cpu": p.get("host_cpu") if isinstance(p.get("host_cpu"), str) else "",
           "host_uuid": p.get("host_uuid") if isinstance(p.get("host_uuid"), str) else ""}
    for k in ("live_xml", "persist_xml"):
        if p.get(k):
            out[k] = _xml(p[k], f"package.{k}")

    def disk(x, f):
        if not isinstance(x, dict):
            raise v.ValidationError(f, "must be an object")
        return {"target": v.string(x.get("target"), f + ".target", 3, 5, RE_TARGET),
                "format": v.choice(x.get("format") or "raw", f + ".format", ("qcow2", "raw")),
                "capacity": v.integer(x.get("capacity") or 0, f + ".capacity", 0, 2 ** 60),
                "allocation": v.integer(x.get("allocation") or 0, f + ".allocation", 0, 2 ** 60),
                "physical": v.integer(x.get("physical") or 0, f + ".physical", 0, 2 ** 60),
                "readonly": bool(x.get("readonly")), "block": bool(x.get("block")),
                "unsupported": x.get("unsupported"), "datastore": x.get("datastore"), "backing": x.get("backing"),
                "shareable": bool(x.get("shareable"))}
    out["disks"] = v.list_of(p.get("disks") or [], "package.disks", disk, 26)
    out["nic_count"] = len(ET.fromstring(out["xml"]).findall("devices/interface"))

    def snap(x, f):
        if not isinstance(x, dict):
            raise v.ValidationError(f, "must be an object")
        return {"name": v.string(x.get("name"), f + ".name", 1, 200), "xml": _xml(x.get("xml"), f + ".xml"),
                "current": bool(x.get("current")), "created": v.integer(x.get("created") or 0, f + ".created", 0, 2 ** 40),
                "parent": x.get("parent") if isinstance(x.get("parent"), str) else None}
    out["snapshots"] = v.list_of(p.get("snapshots") or [], "package.snapshots", snap, 256)
    out["hostdevs"] = [h for h in (p.get("hostdevs") or []) if isinstance(h, dict) and RE_DEVID.match(str(h.get("id", "")))]
    if any(d.get("unsupported") for d in out["disks"]):
        raise v.ValidationError("package.disks", "the VM has a device that cannot be moved")
    return out


def register(ctx: Ctx) -> None:
    r = ctx.router
    hv = ctx.hv
    m = mig.Migrations(hv, ctx.agent)
    incoming = ctx.migrations

    def _expire() -> None:
        now = time.time()
        for k in [k for k, s in incoming.items() if s["expires"] < now]:
            s = incoming.pop(k)
            try:
                _undo(s)
            except Exception:  # noqa: BLE001
                pass

    # -- source host ----------------------------------------------------------------------------------------
    @handler
    async def package(req: Request) -> Response:
        uuid = v.uuid(req.params["uuid"])
        mode = v.choice((req.query.get("mode") or ["cold"])[0], "mode", ("cold", "live"))
        pkg = await ctx.run(m.package, uuid, mode)
        # firmware state: complete for a powered-off VM; for a live migration only the NVRAM (the TPM state
        # travels in the migration stream)
        with_state = (req.query.get("state") or ["1"])[0] != "0"     # state=0: for planning only
        if with_state and (mode == "live" or pkg["state"] == "shutoff"):
            pkg["firmware_state"] = await ctx.run(m.state_of, pkg, mode == "cold")
        ctx.audit(req, "vm.migration.package", pkg["name"], "success", mode=mode)
        return json_response(pkg)

    @handler
    async def migrate(req: Request) -> Response:
        uuid = v.uuid(req.params["uuid"])
        b = req.json()
        t = b.get("target") if isinstance(b.get("target"), dict) else {}
        target = {"address": v.host_or_ip(t.get("address"), "target.address"),
                  "port": v.integer(t.get("port") or 443, "target.port", 1, 65535),
                  "thumbprint": v.string(t.get("thumbprint"), "target.thumbprint", 95, 95,
                                         re.compile(r"^([0-9A-Fa-f]{2}:){31}[0-9A-Fa-f]{2}$"))}
        ticket = v.string(b.get("ticket"), "ticket", 20, 100, re.compile(r"^[A-Za-z0-9_-]+$"))
        mem_port = v.integer(b.get("mem_port"), "mem_port", *mig.PORT_RANGE)
        nbd_port = v.integer(b.get("nbd_port"), "nbd_port", *mig.PORT_RANGE)
        dest_xml = _xml(b.get("dest_xml"), "dest_xml")
        persist_xml = _xml(b.get("persist_xml"), "persist_xml")
        disks = v.list_of(b.get("disks") or [], "disks", lambda x, f: v.string(x, f, 3, 5, RE_TARGET), 26)
        bw = v.integer(b.get("bandwidth_mib") or 0, "bandwidth_mib", 0, 100000)
        brief = await ctx.run(hv.vm_brief, uuid)
        if brief["state"] != "running":
            raise HTTPError(409, f"{brief['name']} is not running", "conflict")
        user = req.username
        ctx.audit(req, "vm.migrate", brief["name"], "submitted", target=target["address"])

        def run(tc):
            res = m.migrate_live(uuid, target, ticket, mem_port, nbd_port, dest_xml, persist_xml, disks, bw,
                                 tc.progress, tls=not os.environ.get("LSXVE_DEV_MIGRATION_PLAIN"))
            ctx.bus.event("info", "vm", f"Virtual machine {brief['name']} moved to {target['address']} while running",
                          uuid, brief["name"], user)
            return res
        task = ctx.tasks.submit("vm.migrate", f"Migrate {brief['name']} to {target['address']} (live)", run, user,
                                f"vm:{uuid}", brief["name"], "vm")
        return json_response(task, 202)

    @handler
    async def migrate_cancel(req: Request) -> Response:
        uuid = v.uuid(req.params["uuid"])
        res = await ctx.run(m.abort_job, uuid)
        ctx.audit(req, "vm.migrate.cancel", uuid)
        return json_response(res)

    # -- target host ----------------------------------------------------------------------------------------
    def _undo(s: dict) -> None:
        """Remove what an unfinished incoming migration created."""
        exists = False
        try:
            hv._dom(s["uuid"])
            exists = True
        except Exception:  # noqa: BLE001
            pass
        if s["mode"] == "live":
            if exists:
                return          # the VM arrived: nothing to undo
            for d in s["created"]:
                m.delete_volume_path(d["path"])
        else:
            if s.get("defined"):
                return
            for u in s["uploads"]:
                try:
                    hv.delete_volume(u["datastore"], u["file"])
                except Exception:  # noqa: BLE001
                    pass
        if s.get("state_written") and not exists:
            try:
                ctx.agent.call("migration.remove_state", timeout=60, uuid=s["uuid"], nvram_path=s.get("nvram"),
                               tpm=False)
            except Exception:  # noqa: BLE001
                pass

    def prepare(b: dict, user: str) -> dict:
        mode = v.choice(b.get("mode"), "mode", ("cold", "live"))
        pkg = _package(b.get("package"))
        ds = v.name(v.require(b, "datastore"), "datastore")
        nets = v.list_of(b.get("networks") or [], "networks", _nic_target, 16)
        if len(nets) != pkg["nic_count"]:
            raise v.ValidationError("networks", f"give one network for each of the {pkg['nic_count']} network adapter(s)")
        keep = v.boolean(b.get("keep_identity", True), "keep_identity") or mode == "live"
        cd_in = b.get("cdroms") or {}
        hd_in = b.get("hostdevs") or {}
        if not isinstance(cd_in, dict) or not isinstance(hd_in, dict):
            raise v.ValidationError("cdroms", "cdroms and hostdevs must be objects")
        caps = hv.capabilities()
        if pkg["host_uuid"] and pkg["host_uuid"] == caps.get("host_uuid"):
            raise HTTPError(409, "the source and the target are the same host (same host UUID)", "conflict")
        if pkg["firmware"] == "uefi" and not caps["uefi"]:
            raise HTTPError(409, "this host has no UEFI firmware (OVMF)", "conflict")
        if pkg["secure_boot"] and not caps["secure_boot"]:
            raise HTTPError(409, "this host has no Secure Boot firmware", "conflict")
        if pkg["tpm"] and not caps["tpm"]:
            raise HTTPError(409, "this host has no virtual TPM (swtpm)", "conflict")
        names = {x["name"] for x in hv.list_vms()}
        if pkg["name"] in names:
            raise HTTPError(409, f"a virtual machine named {pkg['name']} already exists on this host", "conflict")
        if keep:
            try:
                hv._dom(pkg["uuid"])
                raise HTTPError(409, f"a virtual machine with the UUID {pkg['uuid']} already exists on this host",
                                "conflict")
            except HTTPError:
                raise
            except Exception:  # noqa: BLE001 - not found: good
                pass
        net_names = {n["name"]: n for n in hv.list_networks()}
        for i, n in enumerate(nets):
            if n["type"] == "network" and (n["source"] not in net_names or not net_names[n["source"]]["active"]):
                raise v.ValidationError(f"networks[{i}].source", f"network {n['source']} does not exist or is not active")
        pools = {p["name"]: p for p in hv.list_pools()}
        if ds not in pools or not pools[ds].get("active"):
            raise v.ValidationError("datastore", f"datastore {ds} is not available")
        disks = [d for d in pkg["disks"] if d.get("datastore")]
        if not disks:
            raise HTTPError(409, "the VM has no virtual disk to move", "conflict")
        for d in pkg["disks"]:
            if not d.get("datastore") and not d["readonly"]:
                raise HTTPError(409, f"disk {d['target']} is not in a datastore", "conflict")
            if d.get("backing"):
                raise HTTPError(409, f"disk {d['target']} uses a backing file", "conflict")
        avail = int(pools[ds].get("available") or 0)
        need = sum(d["physical"] if mode == "cold" else (d["allocation"] or d["capacity"]) for d in disks)
        if need > avail:
            raise HTTPError(409, f"not enough free space in datastore {ds}: {need >> 30} GiB needed, "
                                 f"{avail >> 30} GiB free", "conflict")
        # CD/DVD media: an ISO of the same name in this host's library, else ejected
        cdroms = {}
        for tgt, iso in cd_in.items():
            if not RE_TARGET.match(str(tgt)):
                raise v.ValidationError("cdroms", f"bad drive {tgt!r}")
            if iso:
                cdroms[tgt] = hv.iso_path(v.string(iso, "cdroms", 1, 200, v.RE_FILENAME))
        # passed-through devices (powered-off moves only): a device of this host, or removed
        hostdevs = {}
        if mode == "cold" and hd_in:
            plan_devs = []
            for sid, tgt in hd_in.items():
                if not RE_DEVID.match(str(sid)):
                    raise v.ValidationError("hostdevs", f"bad device id {sid!r}")
                new = _hostdev_target(tgt, f"hostdevs[{sid}]")
                if new is None:
                    continue
                src = next((h for h in pkg["hostdevs"] if h["id"] == sid), {})
                if src.get("rom"):
                    try:
                        new["rom_path"] = vbios.rom_path(vbios.check_name(src["rom"]))
                    except v.ValidationError:
                        pass
                if new["type"] == "pci":
                    why = hardware.pci_passthrough_blocker(new["address"])
                    if why:
                        raise v.ValidationError("hostdevs", f"PCI device {new['address']} cannot be passed through: {why}")
                hostdevs[sid] = new
                plan_devs.append(new)
            used = hv.list_host_devices()
            busy = {d["id"]: d["used_by"] for d in used["pci"] + used["usb"] if d["used_by"]}
            for h in plan_devs:
                hid = domxml.hostdev_id(h)
                if busy.get(hid):
                    raise HTTPError(409, f"{hid} is already used by {', '.join(busy[hid])}", "conflict")
            hv._check_hostdev_plan([], [], plan_devs, False)
        slug = v.file_slug(pkg["name"])
        plan = {"nics": nets, "cdroms": cdroms, "hostdevs": hostdevs, "vnc_password": None if mode == "live"
                else domxml.vnc_password()}
        if not keep:
            plan["uuid"] = None
            plan["macs"] = [None] * pkg["nic_count"]
        if pkg["nvram_path"]:
            plan["nvram"] = mig.default_nvram_path(pkg["name"])
        if pkg["loader"] and not os.path.exists(pkg["loader"]):
            plan["drop_loader"] = True
        mid = secrets.token_hex(8)
        state = {"id": mid, "mode": mode, "uuid": pkg["uuid"], "name": pkg["name"], "user": user, "datastore": ds,
                 "expires": time.time() + INCOMING_TTL, "created": [], "uploads": [], "nvram": plan.get("nvram"),
                 "autostart": pkg["autostart"], "keep": keep}
        out = {"id": mid, "mode": mode, "name": pkg["name"], "keep_identity": keep}
        fs = b.get("firmware_state") if isinstance(b.get("firmware_state"), dict) else {}
        if mode == "live":
            if pkg["state"] != "running" or not pkg.get("live_xml") or not pkg.get("persist_xml"):
                raise HTTPError(409, f"{pkg['name']} is not running", "conflict")
            if hostdevs or pkg["hostdevs"]:
                raise HTTPError(409, "a VM with PCI or USB devices of its host cannot move while it runs", "conflict")
            if pkg["snapshots"]:
                raise HTTPError(409, "a VM with snapshots cannot move while it runs", "conflict")
            why = m.check_cpu(pkg["host_cpu"])
            if why:
                raise HTTPError(409, why, "conflict")
            created = []
            vols = {x["name"] for x in hv.list_volumes(ds)}
            try:
                for i, d in enumerate(disks):
                    n, base = 0, f"{slug}_{i}"
                    while any(x == base or x.startswith(base + ".") for x in vols):
                        n += 1
                        base = f"{slug}_{i}-{n}"
                    vols.add(base)
                    created.append(m.create_disk(ds, base, d["capacity"], d["format"]))
                plan["disks"] = {d["target"]: {"path": c["path"], "block": c["block"], "format": c["format"]}
                                 for d, c in zip(disks, created)}
                plan["serial_dir"] = _serial_dir(ds)
                dest_xml = mig.rewrite_domain_xml(pkg["live_xml"], plan)
                persist_xml = mig.rewrite_domain_xml(pkg["persist_xml"], plan)
                if plan.get("nvram") and fs.get("nvram"):
                    ctx.agent.call("migration.write_state", timeout=120, uuid=pkg["uuid"], nvram_path=plan["nvram"],
                                   nvram=fs["nvram"])
                    state["state_written"] = True
                ports = mig.free_ports(2)
            except Exception:
                for c in created:
                    m.delete_volume_path(c["path"])
                raise
            state.update(created=created, ticket=mig.new_ticket(), mem_port=ports[0], nbd_port=ports[1])
            out.update(ticket=state["ticket"], mem_port=ports[0], nbd_port=ports[1], dest_xml=dest_xml,
                       persist_xml=persist_xml, disks=[d["target"] for d in disks])
        else:
            pdir = hv.pool_dir(ds)    # files are copied as they are: a directory or NFS datastore
            vols = {x["name"] for x in hv.list_volumes(ds)}
            uploads = []
            for i, d in enumerate(disks):
                ext = ".qcow2" if d["format"] == "qcow2" else ".img"
                n, base = 0, f"{slug}_{i}"
                fname = base + ext
                while fname in vols:
                    n += 1
                    fname = f"{base}-{n}{ext}"
                vols.add(fname)
                uploads.append({"target": d["target"], "datastore": ds, "file": fname, "size": d["physical"],
                                "format": d["format"], "capacity": d["capacity"], "path": f"{pdir.rstrip('/')}/{fname}"})
            plan["disks"] = {u["target"]: {"path": u["path"], "block": False, "format": u["format"]} for u in uploads}
            plan["serial_dir"] = pdir
            state.update(uploads=uploads, plan=plan, xml=mig.rewrite_domain_xml(pkg["xml"], plan),
                         snapshots=pkg["snapshots"], firmware_state={"nvram": fs.get("nvram"), "tpm": fs.get("tpm")})
            out["uploads"] = [{k: u[k] for k in ("target", "datastore", "file", "size")} for u in uploads]
        incoming[mid] = state
        return out

    def _serial_dir(ds: str):
        try:
            return hv.pool_dir(ds)
        except Exception:  # noqa: BLE001 - a block datastore: file serial ports are dropped
            return None

    @handler
    async def incoming_create(req: Request) -> Response:
        _expire()
        out = await ctx.run(prepare, req.json(), req.username)
        ctx.audit(req, "vm.migration.incoming", out["name"], "success", mode=out["mode"], id=out["id"])
        return json_response(out, 201)

    def _get(mid: str) -> dict:
        s = incoming.get(v.string(mid, "id", 16, 16, re.compile(r"^[0-9a-f]{16}$")))
        if not s:
            raise HTTPError(404, "no such incoming migration (expired or already finished)", "not_found")
        return s

    def finish_cold(s: dict, power_on: bool, tc) -> dict:
        tc.progress(5, "Checking the copied disks")
        hv.refresh_pool(s["datastore"])
        for u in s["uploads"]:
            path = hv.volume_path(u["datastore"], u["file"])
            if u["format"] == "qcow2":
                info = ctx.agent.call("vmio.image_info", timeout=120, path=path)
                if info.get("format") != "qcow2" or info.get("backing"):
                    raise mig.MigrationError(f"{u['file']} is not the expected qcow2 disk")
                if u["capacity"] and info.get("virtual_size") and int(info["virtual_size"]) != int(u["capacity"]):
                    raise mig.MigrationError(f"{u['file']} has another size than the source disk")
        tc.progress(40, "Registering the virtual machine")
        snap_plan = {k: val for k, val in s["plan"].items() if k not in ("uuid", "macs")}
        uuid, notes = m.define(s["xml"], s["snapshots"], snap_plan)
        s["defined"] = True
        fs = s.get("firmware_state") or {}
        if (s.get("nvram") and fs.get("nvram")) or fs.get("tpm"):
            tc.progress(70, "Restoring UEFI variables and TPM state")
            try:
                ctx.agent.call("migration.write_state", timeout=120, uuid=uuid, nvram_path=s.get("nvram"),
                               nvram=fs.get("nvram") if s.get("nvram") else None, tpm=fs.get("tpm"))
            except Exception as e:  # noqa: BLE001
                notes.append(f"UEFI variables / TPM state could not be restored: {e}")
        if s.get("autostart"):
            try:
                hv.set_autostart(uuid, True)
            except Exception as e:  # noqa: BLE001
                notes.append(f"autostart could not be set: {e}")
        if power_on:
            tc.progress(90, "Powering on")
            ctx.require_not_maintenance()
            hv.power(uuid, "start")
        ctx.bus.event("info", "vm", f"Virtual machine {s['name']} arrived from another host", uuid, s["name"], s["user"])
        return {"uuid": uuid, "name": s["name"], "notes": notes,
                "message": f"{s['name']} registered" + (f" ({'; '.join(notes)})" if notes else "")}

    @handler
    async def incoming_finish(req: Request) -> Response:
        s = _get(req.params["id"])
        b = req.json() if req.body else {}
        power_on = v.boolean(b.get("power_on", False), "power_on")
        if s["mode"] == "live":
            def check():
                dom = m.find(s["uuid"])
                if s.get("autostart"):
                    try:
                        hv.set_autostart(s["uuid"], True)
                    except Exception:  # noqa: BLE001
                        pass
                return {"uuid": dom.UUIDString(), "name": dom.name(), "state": hv._state(dom), "notes": []}
            res = await ctx.run(check)
            incoming.pop(s["id"], None)
            ctx.bus.event("info", "vm", f"Virtual machine {s['name']} arrived from another host while running",
                          s["uuid"], s["name"], req.username)
            ctx.audit(req, "vm.migration.finish", s["name"], "success", mode="live")
            return json_response(res)
        if s.get("finishing"):
            raise HTTPError(409, "this migration is already being finished", "conflict")
        s["finishing"] = True
        user = req.username

        def run(tc):
            try:
                res = finish_cold(s, power_on, tc)
                incoming.pop(s["id"], None)
                return res
            finally:
                s["finishing"] = False
        ctx.audit(req, "vm.migration.finish", s["name"], "submitted", mode="cold")
        t = ctx.tasks.submit("vm.migration.receive", f"Register {s['name']} moved from another host", run, user,
                             f"vm:{s['name']}", s["name"], "vm")
        return json_response(t, 202)

    @handler
    async def incoming_abort(req: Request) -> Response:
        s = _get(req.params["id"])
        incoming.pop(s["id"], None)
        await ctx.run(_undo, s)
        ctx.audit(req, "vm.migration.abort", s["name"], "success")
        return json_response({"message": f"Incoming migration of {s['name']} cancelled"})

    async def tunnel(req: Request, reader, writer) -> None:
        ticket = (req.query.get("ticket") or [""])[0]
        channel = (req.query.get("channel") or [""])[0]
        if req.headers.get("upgrade", "").lower() != mig.TUNNEL_UPGRADE or channel not in mig.CHANNELS:
            raise HTTPError(400, "bad tunnel request", "bad_request")
        now = time.time()
        s = next((x for x in incoming.values() if x["mode"] == "live" and x.get("ticket") and x["expires"] > now
                  and security.consteq(x["ticket"], ticket)), None)
        if s is None:
            raise HTTPError(403, "invalid or expired migration ticket", "forbidden")
        dest = ("unix", mig.libvirt_socket()) if channel == "rpc" else \
            ("tcp", s["mem_port"] if channel == "mem" else s["nbd_port"])
        await mig.serve_tunnel(reader, writer, dest)

    r.add("GET", "/api/v1/vms/{uuid}/migration", package, "vm.manage")
    r.add("POST", "/api/v1/vms/{uuid}/migrate", migrate, "vm.manage")
    r.add("POST", "/api/v1/vms/{uuid}/migrate/cancel", migrate_cancel, "vm.manage")
    r.add("POST", "/api/v1/migration/incoming", incoming_create, "vm.manage", max_body=64 * 1024 * 1024)
    r.add("POST", "/api/v1/migration/incoming/{id}/finish", incoming_finish, "vm.manage")
    r.add("POST", "/api/v1/migration/incoming/{id}/abort", incoming_abort, "vm.manage")
    r.add("GET", "/api/v1/migration/tunnel", tunnel, None, auth=False, csrf=False, upgrade=True)
