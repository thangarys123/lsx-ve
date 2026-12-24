// SPDX-License-Identifier: GPL-2.0-only
import { ReactNode, useEffect, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { api, enc } from "../api";
import { TimeChart } from "../chart";
import { Icon } from "../icons";
import { EventRec, useLive } from "../live";
import { useSession } from "../session";
import { Btn, Confirm, DataTable, Dropdown, ErrorBox, Field, Loading, Modal, NameField, Panel, Tabs, useAction, useAsync, VmState } from "../ui";
import { bps, bytes, mib, OS_LABEL, pct, ts } from "../util";
import { GuestBackups } from "./Backup";
import { CloneDialog, DeleteDialog, openConsole, useVmActions } from "./vmActions";

type Hist = { t: number; cpu: number; mem: number | null; rx: number; tx: number; rd: number; wr: number };

const TABS: [string, string][] = [["summary", "Summary"], ["monitor", "Monitor"], ["configure", "Configure"],
  ["datastores", "Datastores"], ["networks", "Networks"], ["snapshots", "Snapshots"], ["backups", "Backups"]];

export function VMDetail() {
  const { uuid = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const { vmVersion, vmStats } = useLive();
  const { data: vm, error, reload } = useAsync(() => api.get(`/api/v1/vms/${uuid}`), [uuid, vmVersion]);
  const tab = TABS.some(([k]) => k === params.get("tab")) ? params.get("tab")! : "summary";
  const setTab = (t: string) => setParams(t === "summary" ? {} : { tab: t }, { replace: true });
  const [dlg, setDlg] = useState<null | "clone" | "template" | "deploy" | "delete" | "snapshot" | "notes" | "export">(null);
  const [edit, setEdit] = useState(params.get("edit") === "1");
  const [hist, setHist] = useState<Hist[]>([]);
  const st = vmStats[uuid];
  useEffect(() => {
    if (st) setHist((h) => [...h.slice(-299), { t: Date.now() / 1000, cpu: st.cpu_pct, mem: st.mem_guest_used ?? null, rx: st.net_rx, tx: st.net_tx, rd: st.disk_read ?? 0, wr: st.disk_write ?? 0 }]);
  }, [st]);
  useEffect(() => {
    setHist([]);
    api.get<any[]>(`/api/v1/vms/${uuid}/metrics`).then((xs) => setHist((h) => h.length > xs.length ? h : xs.slice(-300).map((x) => ({
      t: x.t, cpu: x.cpu_pct, mem: x.mem_guest_used ?? null, rx: x.net_rx, tx: x.net_tx, rd: x.disk_read ?? 0, wr: x.disk_write ?? 0,
    })))).catch(() => {});
  }, [uuid]);

  if (error) return <div className="page"><ErrorBox error={error} onRetry={reload} /></div>;
  if (!vm) return <Loading />;
  const closeEdit = () => { setEdit(false); if (params.get("edit")) setParams({}); reload(); };
  return (
    <div className="page">
      <VmHeader vm={vm} onChanged={reload} onDialog={setDlg} onEdit={() => setEdit(true)} />
      {vm.pending_restart && <div className="alert warn"><Icon name="warn" /><div>Configuration changes take effect at the next power on: {(vm.pending_changes ?? []).join(", ") || "saved settings differ from the running VM"}.</div></div>}
      <Tabs tabs={TABS.map(([k, l]) => [k, k === "snapshots" && vm.snapshots.length ? `${l} (${vm.snapshots.length})` : l])} value={tab} onChange={setTab} />

      {tab === "summary" && <Summary vm={vm} st={st} onTab={setTab} onEdit={() => setEdit(true)} onNotes={() => setDlg("notes")} />}
      {tab === "monitor" && <Monitor vm={vm} hist={hist} st={st} />}
      {tab === "configure" && <Configure vm={vm} onEdit={() => setEdit(true)} />}
      {tab === "datastores" && <VmDatastores vm={vm} />}
      {tab === "networks" && <VmNetworks vm={vm} />}
      {tab === "snapshots" && <Snapshots vm={vm} onChanged={reload} onTake={() => setDlg("snapshot")} />}
      {tab === "backups" && <GuestBackups type="vm" id={vm.uuid} name={vm.name} />}

      {edit && <EditVM vm={vm} onClose={closeEdit} />}
      {(dlg === "clone" || dlg === "template" || dlg === "deploy") && <CloneDialog vm={vm} mode={dlg} onClose={() => setDlg(null)} />}
      {dlg === "delete" && <DeleteDialog vm={vm} onClose={() => setDlg(null)} />}
      {dlg === "snapshot" && <SnapshotDialog vm={vm} onClose={() => { setDlg(null); }} />}
      {dlg === "notes" && <NotesDialog vm={vm} onClose={() => { setDlg(null); reload(); }} />}
      {dlg === "export" && <ExportDialog vm={vm} onClose={() => setDlg(null)} />}
    </div>
  );
}

/* ------------------------------------------------------------------ header (vSphere style) */
function VmHeader({ vm, onChanged, onDialog, onEdit }: { vm: any; onChanged: () => void; onDialog: (d: any) => void; onEdit: () => void }) {
  const { can } = useSession();
  const { power } = useVmActions(onChanged);
  const { run } = useAction();
  const [confirm, setConfirm] = useState<null | "poweroff" | "reset">(null);
  const s = vm.state;
  const p = can("vm.power") && !vm.template;
  const off = ["shutoff", "crashed", "suspended"].includes(s);
  const on = s === "running";
  const live = on || s === "paused";
  const m = can("vm.manage");
  const uuid = vm.uuid;
  const toolsMounted = vm.hardware.cdroms.some((c: any) => (c.path || c.iso || "").includes("lsx-ve-guest-tools"));
  return (
    <div className="vm-head">
      <span className="vm-head-icon"><Icon name={vm.template ? "template" : "vm"} size={22} /></span>
      <h1>{vm.name}</h1>
      {vm.template && <span className="badge">template</span>}
      <span className="vbar" />
      <Btn icon="play" title="Power on" disabled={!p || !(off || s === "paused")} onClick={() => power(vm, s === "paused" ? "resume" : "start")} />
      <Btn icon="stop" title="Power off" disabled={!p || !(live || s === "shutting-down" || s === "crashed")} onClick={() => setConfirm("poweroff")} />
      <Btn icon="pause" title="Suspend (pause)" disabled={!p || !on} onClick={() => power(vm, "suspend")} />
      <Btn icon="console" title="Launch web console" disabled={!can("vm.console") || !live || !vm.console.available} onClick={() => openConsole(uuid)} />
      <Btn icon="snapshot" title="Take snapshot" disabled={!can("vm.snapshot") || vm.template} onClick={() => onDialog("snapshot")} />
      <Btn icon="edit" title="Edit settings" disabled={!m} onClick={onEdit} />
      <span className="vbar" />
      <Dropdown label="Actions" icon="more" items={[
        { label: "Power on", icon: "play", disabled: !p || !off, onClick: () => power(vm, "start") },
        { label: "Power off", icon: "stop", disabled: !p || !live, onClick: () => setConfirm("poweroff") },
        { label: "Suspend", icon: "pause", disabled: !p || !on, onClick: () => power(vm, "suspend") },
        { label: "Resume", icon: "play", disabled: !p || s !== "paused", onClick: () => power(vm, "resume") },
        { label: "Reset", icon: "restart", disabled: !p || !on, onClick: () => setConfirm("reset") },
        "sep",
        { label: "Shut down guest OS", icon: "power", disabled: !p || !on, onClick: () => power(vm, "shutdown") },
        { label: "Restart guest OS", icon: "restart", disabled: !p || !on, onClick: () => power(vm, "reboot") },
        "sep",
        { label: "Open web console", icon: "console", disabled: !can("vm.console") || !live || !vm.console.available, onClick: () => openConsole(uuid) },
        { label: "Take snapshot…", icon: "snapshot", disabled: !can("vm.snapshot") || vm.template, onClick: () => onDialog("snapshot") },
        { label: "Edit settings…", icon: "edit", disabled: !m, onClick: onEdit },
        { label: "Edit notes…", icon: "log", disabled: !m, onClick: () => onDialog("notes") },
        "sep",
        { label: toolsMounted ? "Unmount LSX-VE Guest Tools" : "Install LSX-VE Guest Tools…", icon: "iso", disabled: !m || vm.template,
          onClick: () => toolsMounted
            ? run(() => api.del(`/api/v1/vms/${uuid}/guest-tools`), "Guest Tools unmounted").then(onChanged)
            : run(() => api.post(`/api/v1/vms/${uuid}/guest-tools`), "LSX-VE Guest Tools connected to the VM's CD/DVD drive — open the disc in the guest and run the installer").then(onChanged) },
        { label: "Export to OVA…", icon: "upload", disabled: !m || s !== "shutoff", onClick: () => onDialog("export") },
        { label: vm.autostart ? "Disable autostart" : "Enable autostart", icon: "power", disabled: !m || vm.template,
          onClick: () => run(() => api.put(`/api/v1/vms/${uuid}/autostart`, { enabled: !vm.autostart }), "Autostart updated").then(onChanged) },
        "sep",
        ...(vm.template ? [
          { label: "Deploy VM from template…", icon: "template", disabled: !m, onClick: () => onDialog("deploy") },
          { label: "Convert to virtual machine", icon: "vm", disabled: !m, onClick: () => run(() => api.put(`/api/v1/vms/${uuid}/template`, { template: false }), "Converted").then(onChanged) },
        ] : [
          { label: "Clone…", icon: "clone", disabled: !m || s !== "shutoff", onClick: () => onDialog("clone") },
          { label: "Clone to template…", icon: "template", disabled: !m || s !== "shutoff", onClick: () => onDialog("template") },
          { label: "Convert to template", icon: "template", disabled: !m || s !== "shutoff", onClick: () => run(() => api.put(`/api/v1/vms/${uuid}/template`, { template: true }), "Converted to template").then(onChanged) },
        ]),
        "sep",
        { label: "Delete from disk…", icon: "trash", danger: true, disabled: !m || s !== "shutoff", onClick: () => onDialog("delete") },
      ]} />
      <span className="grow" />
      <Btn icon="refresh" title="Refresh" onClick={onChanged} />
      {confirm && (
        <Confirm danger title={confirm === "poweroff" ? `Power off ${vm.name}` : `Reset ${vm.name}`}
          message={confirm === "poweroff" ? "This immediately cuts power, like pulling the power cord. Unsaved guest data may be lost. Use Shut down guest OS for a graceful shutdown." : "This immediately resets the virtual machine without shutting down the guest OS."}
          confirmLabel={confirm === "poweroff" ? "Power off" : "Reset"} onClose={() => setConfirm(null)} onConfirm={() => power(vm, confirm)} />
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ summary tiles */
function Tile({ title, children, footer, className, right }: { title: string; children: ReactNode; footer?: ReactNode; className?: string; right?: ReactNode }) {
  return (
    <section className={`tile ${className ?? ""}`}>
      <div className="tile-h"><h3>{title}</h3>{right}</div>
      <div className="tile-b">{children}</div>
      {footer && <div className="tile-f">{footer}</div>}
    </section>
  );
}

function TileLink({ children, onClick, disabled }: { children: ReactNode; onClick: () => void; disabled?: boolean }) {
  return <button type="button" className="tile-link" disabled={disabled} onClick={onClick}>{children}</button>;
}

const gb = (n: number | null | undefined) => (n == null ? "—" : bytes(n));
const mhz = (n: number) => (n >= 10000 ? `${(n / 1000).toFixed(2)} GHz` : `${Math.round(n)} MHz`);

function agentLabel(g: any): [string, string] {
  if (!g || g.agent == null) return ["Not configured", "shutoff"];
  if (g.agent === "connected") return ["Running", "ok"];
  if (g.agent === "configured") return ["Not running (VM powered off)", "shutoff"];
  return ["Not running", "warning"];
}

function Summary({ vm, st, onTab, onEdit, onNotes }: { vm: any; st: any; onTab: (t: string) => void; onEdit: () => void; onNotes: () => void }) {
  const { can } = useSession();
  const hw = vm.hardware;
  const live = vm.state === "running" || vm.state === "paused";
  const [updated, setUpdated] = useState(new Date());
  useEffect(() => setUpdated(new Date()), [st]);
  const cpuMhz = st && vm.host?.cpu_mhz ? (st.cpu_pct / 100) * vm.vcpus * vm.host.cpu_mhz : null;
  const used = hw.disks.reduce((a: number, d: any) => a + (d.allocation ?? 0), 0);
  const prov = hw.disks.reduce((a: number, d: any) => a + (d.capacity ?? 0), 0);
  const [agent, agentCls] = agentLabel(vm.guest);
  const ips: any[] = vm.guest_ips ?? [];
  const datastores = Array.from(new Set(hw.disks.map((d: any) => d.datastore).filter(Boolean))) as string[];
  const networks = Array.from(new Set(hw.nics.map((n: any) => n.source).filter(Boolean))) as string[];
  const curSnap = vm.snapshots.find((s: any) => s.current);
  const lastSnap = [...vm.snapshots].sort((a: any, b: any) => b.created - a.created)[0];
  return (
    <div className="tiles">
      <Tile title="Guest OS" className="t-console" footer={can("vm.console") && <>
        <Btn kind="primary" icon="console" disabled={!live || !vm.console.available} onClick={() => openConsole(vm.uuid)}>Launch web console</Btn>
      </>}>
        {live ? <ScreenThumb uuid={vm.uuid} onOpen={() => can("vm.console") && vm.console.available && openConsole(vm.uuid)} />
          : <div className="thumb off"><Icon name="power" size={22} /><span>Powered off</span></div>}
      </Tile>

      <Tile title="Virtual Machine Details" className="span2">
        <div className="details">
          <div className="details-icon"><Icon name={vm.template ? "template" : "vm"} size={54} /></div>
          <div className="kv">
            <div>Power status</div><div><VmState state={vm.state} /></div>
            <div>Guest OS</div><div>{vm.os_variant || OS_LABEL[vm.os_type]}{vm.guest?.os_name && vm.guest.os_name !== vm.os_variant && <div className="small muted">guest reports: {vm.guest.os_name}{vm.guest.kernel ? ` (kernel ${vm.guest.kernel})` : ""}</div>}</div>
            <div>QEMU guest agent</div><div><span className={`status ${agentCls}`}>{agent}</span>{vm.guest?.agent && vm.guest.agent !== "connected" && vm.guest.agent !== "configured" && <div className="small muted">Install LSX-VE Guest Tools (Actions menu) for VirtIO drivers, hostname, IPs and clean shutdown</div>}</div>
            <div>DNS name</div><div className="mono">{vm.guest?.hostname || <span className="muted">—</span>}</div>
            <div>IP addresses{ips.length > 0 ? ` (${ips.length})` : ""}</div>
            <div className="mono">
              {ips.length ? ips.slice(0, 6).map((a, i) => <div key={i} className={a.link_local ? "muted" : ""}>{a.address}</div>) : <span className="muted">{live ? "Not reported yet" : "—"}</span>}
              {ips.length > 6 && <div className="muted small">+{ips.length - 6} more (Networks tab)</div>}
              {vm.guest_ip_source === "arp" && <div className="small muted" style={{ fontFamily: "var(--sans)" }}>from the host ARP table — install the guest agent for exact data</div>}
            </div>
            <div>Autostart</div><div>{vm.template ? "—" : vm.autostart ? `Enabled${vm.autostart_cfg?.order ? ` (start order ${vm.autostart_cfg.order})` : " (powers on with the host)"}` : "Disabled"}</div>
          </div>
        </div>
      </Tile>

      <Tile title="Usage" right={<span className="small muted">{live ? `Last updated: ${updated.toLocaleTimeString()}` : ""}</span>}
        footer={<TileLink onClick={() => onTab("monitor")}>View stats</TileLink>}>
        <div className="usage">
          <div className="u-label">CPU</div>
          <div className="u-big"><Icon name="cpu" size={20} />{cpuMhz != null ? mhz(cpuMhz) : "0 MHz"}<small>used</small></div>
          <div className="u-label">Memory</div>
          <div className="u-big"><Icon name="memory" size={20} />{st?.mem_guest_used ? bytes(st.mem_guest_used) : live ? mib(vm.memory_mib) : "0 B"}<small>{st?.mem_guest_used ? "used by guest" : live ? "assigned" : "used"}</small></div>
          <div className="u-label">Storage</div>
          <div className="u-big"><Icon name="disk" size={20} />{bytes(used)}<small>used of {bytes(prov)}</small></div>
        </div>
      </Tile>

      <Tile title="VM Hardware" className="span2" footer={can("vm.manage") && <TileLink onClick={onEdit}>Edit</TileLink>}>
        <div className="kv">
          <div>CPU</div><div>{vm.vcpus} CPU(s){cpuMhz != null ? `, ${mhz(cpuMhz)} used` : ""}</div>
          <div>Memory</div><div>{mib(vm.memory_mib)}{st?.mem_guest_used ? `, ${bytes(st.mem_guest_used)} memory active` : ""}</div>
          {hw.disks.map((d: any, i: number) => <HwRow key={d.target} label={`Hard disk ${i + 1}`}>
            {gb(d.capacity)} | {d.format || "raw"} · {d.bus} · {gb(d.allocation)} allocated{" "}
            {d.datastore ? <Link to="/storage">{d.datastore}</Link> : <span className="muted">external</span>}
          </HwRow>)}
          {hw.nics.map((n: any, i: number) => <HwRow key={n.mac} label={`Network adapter ${i + 1}`}>
            <Link to="/networking">{n.source}</Link> ({n.link === "up" ? "connected" : "disconnected"}) | <span className="mono">{n.mac}</span> · {n.model}
          </HwRow>)}
          {hw.cdroms.map((c: any, i: number) => <HwRow key={c.target} label={`CD/DVD drive ${i + 1}`}>{(c.path || "").includes("lsx-ve-guest-tools") ? "LSX-VE Guest Tools (connected)" : c.host_drive ? `Host CD/DVD drive /dev/${c.host_drive} (connected)` : c.iso ? `${c.iso} (connected)` : <span className="muted">empty</span>}{vm.install_media && c.path === vm.install_media && <div className="small muted">ejected automatically once the guest OS is installed; the VM then boots from its hard disk</div>}</HwRow>)}
          {(vm.hostdevs ?? []).map((h: any, i: number) => <HwRow key={h.id} label={h.gpu ? "GPU (passthrough)" : `${h.type === "pci" ? "PCI" : "USB"} device ${i + 1}`}>
            {h.name && <>{h.name} · </>}<span className="mono">{h.type === "pci" ? h.address : `${h.vendor}:${h.product}`}</span>{h.present === false ? <span className="muted"> (not present on the host)</span> : " (passthrough)"}{h.rom && <span className="muted"> · VBIOS {h.rom}</span>}
          </HwRow>)}
          {(vm.hardware.usb_controllers ?? []).filter((u: string) => u !== "none").map((u: string, i: number) => <HwRow key={`usb${i}`} label="USB controller">{u === "qemu-xhci" || u === "nec-xhci" ? "USB 3.1 (xHCI)" : u.includes("ehci") ? "USB 2.0 (EHCI)" : u}</HwRow>)}
          {(vm.hardware.serials ?? []).filter((x: any) => !x.console).map((x: any) => <HwRow key={`com${x.port}`} label={`Serial port ${x.port + 1}`}><span className="mono">{x.type === "tcp" ? `${x.protocol}://${x.host}:${x.service}` : x.path ?? x.type}</span></HwRow>)}
          <div>Sound card</div><div>{vm.sound?.enabled ? <>Intel HD Audio <span className="muted">(played in the web console)</span></> : <span className="muted">none</span>}</div>
          <div>Video card</div><div>{vm.resources?.video?.model === "virtio" || !vm.resources?.video?.model ? "VirtIO GPU" : `${vm.resources.video.model.toUpperCase()}${vm.resources.video.vram_mib ? `, ${vm.resources.video.vram_mib} MiB` : ""}`}</div>
          {(vm.resources?.cpu_quota_us > 0 || vm.resources?.mem_locked || vm.resources?.cpu_hotadd || vm.resources?.mem_hotadd) && <><div>Resources</div><div>
            {[vm.resources.cpu_quota_us > 0 && vm.host?.cpu_mhz ? `CPU limit ${mhz(vm.resources.cpu_quota_us / 100000 * vm.host.cpu_mhz)}` : null,
              vm.resources.mem_locked ? "all memory reserved" : null, vm.resources.cpu_hotadd ? `CPU hot add (max ${vm.resources.vcpus_max})` : null,
              vm.resources.mem_hotadd ? `memory hot add (max ${mib(vm.resources.mem_max_mib)})` : null].filter(Boolean).join(" · ")}
          </div></>}
          <div>Firmware</div><div>{hw.firmware.toUpperCase()}{hw.secure_boot ? " · Secure Boot" : ""}{hw.tpm ? " · vTPM 2.0" : ""}</div>
          <div>Compatibility</div><div>{hw.machine} ({hw.domain_type === "kvm" ? "KVM accelerated" : "software emulation (TCG)"})</div>
        </div>
      </Tile>

      <Tile title="Related Objects">
        <div className="related">
          <h4>Host</h4>
          <Link to="/"><Icon name="host" size={14} />{vm.host?.hostname ?? "this host"}</Link>
          <h4>Networks</h4>
          {networks.length ? networks.map((n) => <Link key={n} to="/networking"><Icon name="network" size={14} />{n}</Link>) : <span className="muted">none</span>}
          <h4>Storage</h4>
          {datastores.length ? datastores.map((d) => <Link key={d} to="/storage"><Icon name="storage" size={14} />{d}</Link>) : <span className="muted">none</span>}
        </div>
      </Tile>

      <Tile title="Notes" footer={can("vm.manage") && <TileLink onClick={onNotes}>Edit</TileLink>}>
        {vm.description ? <div className="notes">{vm.description}</div> : <div className="tile-empty"><Icon name="edit" size={30} /><span>No notes assigned</span></div>}
      </Tile>

      <Tile title="Snapshots" footer={<TileLink onClick={() => onTab("snapshots")}>Manage</TileLink>}>
        {vm.snapshots.length === 0 ? <div className="tile-empty"><Icon name="snapshot" size={30} /><span>No snapshot taken</span></div> : (
          <div className="kv">
            <div>Snapshots</div><div>{vm.snapshots.length}</div>
            <div>Current</div><div>{curSnap?.name ?? "—"}</div>
            <div>Latest</div><div>{lastSnap.name}<div className="small muted">{ts(lastSnap.created)}</div></div>
          </div>
        )}
      </Tile>

      <Tile title="General">
        <div className="kv">
          <div>UUID</div><div className="mono small">{vm.uuid}</div>
          <div>Boot order</div><div>{hw.boot_order.join(" → ") || "default"}</div>
          <div>Created by</div><div>{vm.created_by || <span className="muted">—</span>}</div>
          {vm.guest?.timezone && <><div>Guest time zone</div><div>{vm.guest.timezone}</div></>}
        </div>
      </Tile>
    </div>
  );
}

function HwRow({ label, children }: { label: string; children: ReactNode }) {
  return <><div>{label}</div><div>{children}</div></>;
}

function ScreenThumb({ uuid, onOpen }: { uuid: string; onOpen?: () => void }) {
  const [n, setN] = useState(0);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const t = setInterval(() => setN((x) => x + 1), 10000);
    return () => clearInterval(t);
  }, []);
  if (failed) return <div className="thumb off"><span>Preview unavailable</span></div>;
  return <img className="thumb clickable" title="Open web console" alt="Console preview" src={`/api/v1/vms/${uuid}/screenshot?n=${n}`} onClick={onOpen} onError={() => setFailed(true)} />;
}

/* ------------------------------------------------------------------ monitor */
function Monitor({ vm, hist, st }: { vm: any; hist: Hist[]; st: any }) {
  const t = hist.map((h) => h.t);
  const live = vm.state === "running" || vm.state === "paused";
  return (
    <div className="grid">
      {!live && <div className="alert info"><Icon name="info" /><div>The virtual machine is powered off; live performance charts appear while it runs.</div></div>}
      <div className="grid c2">
        <Panel title="CPU" icon="cpu" right={st ? <span className="mono">{pct(st.cpu_pct, 1)} of {vm.vcpus} vCPU</span> : null}>
          <TimeChart times={t} series={[{ label: "CPU", color: "var(--chart-1)", values: hist.map((h) => h.cpu) }]} max={100} fmt={(n) => `${n.toFixed(0)}%`} height={150} />
        </Panel>
        <Panel title="Memory (guest used)" icon="memory" right={st?.mem_guest_used ? <span className="mono">{bytes(st.mem_guest_used)} / {mib(vm.memory_mib)}</span> : <span className="small muted">needs the virtio balloon driver in the guest</span>}>
          <TimeChart times={t} series={[{ label: "Used", color: "var(--chart-4)", values: hist.map((h) => h.mem ?? 0) }]} max={vm.memory_mib * 1048576} fmt={(n) => bytes(n, 0)} height={150} />
        </Panel>
        <Panel title="Network" icon="nic" right={st ? <span className="mono">↓{bps(st.net_rx)} ↑{bps(st.net_tx)}</span> : null}>
          <TimeChart times={t} series={[{ label: "Rx", color: "var(--chart-2)", values: hist.map((h) => h.rx) }, { label: "Tx", color: "var(--chart-3)", values: hist.map((h) => h.tx) }]} fmt={(n) => bytes(n, 0) + "/s"} height={150} />
        </Panel>
        <Panel title="Disk I/O" icon="disk" right={st ? <span className="mono">R {bps(st.disk_read)} W {bps(st.disk_write)}</span> : null}>
          <TimeChart times={t} series={[{ label: "Read", color: "var(--chart-2)", values: hist.map((h) => h.rd) }, { label: "Write", color: "var(--chart-3)", values: hist.map((h) => h.wr) }]} fmt={(n) => bytes(n, 0) + "/s"} height={150} />
        </Panel>
      </div>
      <VmEvents uuid={vm.uuid} />
    </div>
  );
}

/* ------------------------------------------------------------------ configure / datastores / networks */
function Configure({ vm, onEdit }: { vm: any; onEdit: () => void }) {
  const { can } = useSession();
  const hw = vm.hardware;
  return (
    <div className="grid">
      <div className="toolbar"><Btn icon="edit" disabled={!can("vm.manage")} onClick={onEdit}>Edit settings</Btn></div>
      <div className="grid c2">
        <Panel title="VM options" icon="manage">
          <div className="kv">
            <div>Name</div><div>{vm.name}</div>
            <div>Guest OS</div><div>{vm.os_variant || OS_LABEL[vm.os_type]} <span className="muted">({OS_LABEL[vm.os_type] ?? vm.os_type})</span></div>
            <div>Firmware</div><div>{hw.firmware.toUpperCase()}{hw.secure_boot ? " · Secure Boot" : ""}</div>
            <div>vTPM</div><div>{hw.tpm ? "TPM 2.0 (emulated)" : "None"}</div>
            <div>Boot order</div><div>{hw.boot_order.join(" → ") || "default"}</div>
            <div>Autostart</div><div>{vm.autostart ? "Enabled" : "Disabled"}</div>
            <div>QEMU guest agent channel</div><div>{vm.guest?.agent == null ? "Not present" : "Present"}</div>
            <div>Machine type</div><div className="mono">{hw.machine}</div>
            <div>Execution</div><div>{hw.domain_type === "kvm" ? "KVM (hardware assisted)" : "QEMU TCG (software emulation)"}</div>
            <div>UUID</div><div className="mono small">{vm.uuid}</div>
          </div>
        </Panel>
        <Panel title="CPU and memory" icon="cpu">
          <div className="kv">
            <div>vCPUs</div><div>{vm.vcpus}{vm.config.vcpus !== vm.vcpus ? ` (${vm.config.vcpus} after restart)` : ""}</div>
            <div>CPU model</div><div>{hw.domain_type === "kvm" ? `host-passthrough (${vm.host?.cpu_model ?? "host CPU"})` : "emulated"}</div>
            <div>Memory</div><div>{mib(vm.memory_mib)}{vm.config.memory_mib !== vm.memory_mib ? ` (${mib(vm.config.memory_mib)} after restart)` : ""}</div>
            <div>Console</div><div>{(vm.console.type ?? "none").toUpperCase()} via web console</div>
          </div>
        </Panel>
      </div>
      <Panel title="Hard disks" icon="disk" flush>
        <DataTable rowKey={(r: any) => r.target} rows={hw.disks} empty="No hard disks." cols={[
          { key: "target", label: "Device", render: (r: any) => <span className="mono">{r.target}</span> },
          { key: "bus", label: "Controller" },
          { key: "capacity", label: "Capacity", num: true, render: (r: any) => bytes(r.capacity) },
          { key: "allocation", label: "Allocated", num: true, render: (r: any) => bytes(r.allocation) },
          { key: "format", label: "Format" },
          { key: "datastore", label: "Datastore", render: (r: any) => r.datastore ?? <span className="muted">external</span> },
          { key: "path", label: "Path", render: (r: any) => <span className="mono small">{r.path}</span> },
        ]} />
      </Panel>
      <div className="grid c2">
        <Panel title="CD/DVD drives" icon="iso" flush>
          <DataTable rowKey={(r: any) => r.target} rows={hw.cdroms} empty="No CD/DVD drive." cols={[
            { key: "target", label: "Device", render: (r: any) => <span className="mono">{r.target}</span> },
            { key: "iso", label: "Media", render: (r: any) => r.host_drive ? `Host drive /dev/${r.host_drive}` : r.iso ?? <span className="muted">empty</span> },
          ]} />
        </Panel>
        <Panel title="Network adapters" icon="nic" flush><NicTable vm={vm} /></Panel>
      </div>
    </div>
  );
}

function NicTable({ vm }: { vm: any }) {
  return (
    <DataTable rowKey={(r: any) => r.mac} rows={vm.hardware.nics} empty="No network adapters." cols={[
      { key: "mac", label: "MAC", render: (r: any) => <span className="mono">{r.mac}</span> },
      { key: "source", label: "Connected to", render: (r: any) => `${r.source} (${r.type === "network" ? "virtual network" : "bridge"})` },
      { key: "model", label: "Type" },
      { key: "link", label: "Link", render: (r: any) => <span className={`status ${r.link === "up" ? "ok" : "shutoff"}`}>{r.link === "up" ? "connected" : "disconnected"}</span> },
      { key: "ips", label: "Guest IP addresses", render: (r: any) => <span className="mono small">{(vm.guest_ips ?? []).filter((a: any) => a.mac && r.mac && a.mac.toLowerCase() === r.mac.toLowerCase()).map((a: any) => a.address).join(", ") || "—"}</span> },
      { key: "device", label: "Host device", render: (r: any) => <span className="mono">{r.device ?? "—"}</span> },
    ]} />
  );
}

function VmDatastores({ vm }: { vm: any }) {
  const rows = Object.values(vm.hardware.disks.reduce((acc: Record<string, any>, d: any) => {
    const k = d.datastore ?? "(external)";
    acc[k] = acc[k] ?? { name: k, disks: [], capacity: 0, allocation: 0 };
    acc[k].disks.push(d.target); acc[k].capacity += d.capacity ?? 0; acc[k].allocation += d.allocation ?? 0;
    return acc;
  }, {}));
  return (
    <Panel flush>
      <DataTable rowKey={(r: any) => r.name} rows={rows} empty="This virtual machine uses no datastore." cols={[
        { key: "name", label: "Datastore", render: (r: any) => r.name === "(external)" ? <span className="muted">external path</span> : <Link to="/storage"><Icon name="storage" size={13} /> {r.name}</Link> },
        { key: "disks", label: "Virtual disks", render: (r: any) => <span className="mono">{r.disks.join(", ")}</span> },
        { key: "capacity", label: "Provisioned", num: true, render: (r: any) => bytes(r.capacity) },
        { key: "allocation", label: "Used", num: true, render: (r: any) => bytes(r.allocation) },
      ]} />
    </Panel>
  );
}

function VmNetworks({ vm }: { vm: any }) {
  const ips: any[] = vm.guest_ips ?? [];
  return (
    <div className="grid">
      <Panel title="Network adapters" icon="nic" flush><NicTable vm={vm} /></Panel>
      <Panel title="Guest IP addresses" icon="network" right={vm.guest_ip_source ? <span className="small muted">source: {{ agent: "QEMU guest agent", lease: "DHCP lease", arp: "host ARP table" }[vm.guest_ip_source as string]}</span> : null} flush>
        <DataTable rowKey={(r: any) => `${r.interface}-${r.address}`} rows={ips} empty={vm.state === "running" ? "No addresses reported. Install qemu-guest-agent in the guest, or wait until the guest has sent traffic (ARP)." : "The virtual machine is not running."} cols={[
          { key: "interface", label: "Interface", render: (r: any) => <span className="mono">{r.interface}</span> },
          { key: "address", label: "Address", render: (r: any) => <span className="mono">{r.address}{r.prefix != null ? `/${r.prefix}` : ""}</span> },
          { key: "mac", label: "MAC", render: (r: any) => <span className="mono">{r.mac ?? "—"}</span> },
        ]} />
      </Panel>
    </div>
  );
}

function NotesDialog({ vm, onClose }: { vm: any; onClose: () => void }) {
  const [text, setText] = useState(vm.description ?? "");
  const { run, busy } = useAction();
  return (
    <Modal title={`Edit notes — ${vm.name}`} icon="edit" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || text === (vm.description ?? "")}
        onClick={() => run(() => api.patch(`/api/v1/vms/${vm.uuid}`, { description: text }), "Notes saved").then((r) => r && onClose())}>Save</Btn></>}>
      <Field label="Notes" help={`Any text: spaces, diacritics and new lines are fine · ${text.length} / 1000 characters`}><textarea autoFocus maxLength={1000} rows={8} value={text} onChange={(e) => setText(e.target.value)} style={{ fontFamily: "var(--sans)" }} /></Field>
    </Modal>
  );
}

function SnapshotDialog({ vm, onClose }: { vm: any; onClose: () => void }) {
  const [name, setName] = useState(`snap-${new Date().toISOString().slice(0, 16).replace(/[-:T]/g, "")}`);
  const [desc, setDesc] = useState("");
  const { run, busy } = useAction();
  const nonQcow = vm.hardware.disks.filter((d: any) => d.format !== "qcow2");
  return (
    <Modal title={`Take snapshot of ${vm.name}`} icon="snapshot" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || !name || nonQcow.length > 0}
        onClick={() => run(() => api.post(`/api/v1/vms/${vm.uuid}/snapshots`, { name, description: desc }), "Snapshot task submitted").then((r) => r && onClose())}>Take snapshot</Btn></>}>
      <div className="form">
        {nonQcow.length > 0 && <div className="alert err"><Icon name="error" /><div>Snapshots need qcow2 disks. Not supported for: {nonQcow.map((d: any) => d.target).join(", ")}.</div></div>}
        {vm.hardware.firmware === "uefi" && <div className="alert info"><Icon name="info" /><div>For UEFI virtual machines the hypervisor may only accept snapshots while the VM is powered off; if it refuses, the task reports the reason.</div></div>}
        <div className="small muted">{vm.state === "running" ? "The snapshot includes the memory state of the running VM (internal qcow2 snapshot). The VM is briefly paused." : "Disk state snapshot (internal qcow2 snapshot)."}</div>
        <NameField label="Name" value={name} onChange={setName} />
        <Field label="Description" help="Any text: spaces and diacritics are fine."><textarea value={desc} onChange={(e) => setDesc(e.target.value)} style={{ fontFamily: "var(--sans)" }} /></Field>
      </div>
    </Modal>
  );
}

function Snapshots({ vm, onChanged, onTake }: { vm: any; onChanged: () => void; onTake: () => void }) {
  const { can } = useSession();
  const [sel, setSel] = useState<string[]>([]);
  const [confirm, setConfirm] = useState<null | "revert" | "delete">(null);
  const { run } = useAction();
  const cur = vm.snapshots.find((s: any) => s.name === sel[0]);
  return (
    <>
      <div className="toolbar">
        <Btn icon="snapshot" disabled={!can("vm.snapshot") || vm.template} onClick={onTake}>Take snapshot</Btn>
        <Btn icon="restart" disabled={!can("vm.snapshot") || !cur} onClick={() => setConfirm("revert")}>Restore snapshot</Btn>
        <Btn icon="trash" kind="danger" disabled={!can("vm.snapshot") || !cur} onClick={() => setConfirm("delete")}>Delete snapshot</Btn>
      </div>
      <Panel flush>
        <DataTable rowKey={(r: any) => r.name} rows={vm.snapshots} selected={sel} onSelect={setSel} empty="This virtual machine has no snapshots."
          cols={[
            { key: "name", label: "Snapshot", render: (r: any) => <><b>{r.name}</b> {r.current && <span className="badge blue">you are here</span>}</> },
            { key: "created", label: "Created", sort: (r: any) => r.created, render: (r: any) => ts(r.created) },
            { key: "state", label: "VM state at snapshot", render: (r: any) => <VmState state={r.state === "running" ? "running" : "shutoff"} /> },
            { key: "parent", label: "Parent", render: (r: any) => r.parent ?? "—" },
            { key: "description", label: "Description" },
          ]} />
      </Panel>
      {confirm === "revert" && cur && <Confirm danger title={`Restore ${cur.name}`} confirmLabel="Restore" onClose={() => setConfirm(null)}
        message={<>The current state of <b>{vm.name}</b> is discarded and replaced by snapshot <b>{cur.name}</b>. Changes since the snapshot are lost unless you take a new snapshot first.</>}
        onConfirm={() => run(() => api.post(`/api/v1/vms/${vm.uuid}/snapshots/${enc(cur.name)}/revert`), "Restore task submitted").then(onChanged)} />}
      {confirm === "delete" && cur && <Confirm danger title={`Delete snapshot ${cur.name}`} confirmLabel="Delete" onClose={() => setConfirm(null)}
        message="The snapshot is removed and its data merged; the current VM state is not changed."
        onConfirm={() => run(() => api.del(`/api/v1/vms/${vm.uuid}/snapshots/${enc(cur.name)}`), "Delete task submitted").then(() => { setSel([]); onChanged(); })} />}
    </>
  );
}

function VmEvents({ uuid }: { uuid: string }) {
  const { data } = useAsync(() => api.get<EventRec[]>(`/api/v1/events?target=${enc(uuid)}&limit=300`), [uuid]);
  return (
    <Panel title="Events" icon="event" flush>
      <DataTable rowKey={(r: EventRec) => String(r.id)} rows={data ?? []} cols={[
        { key: "ts", label: "Time", render: (r) => ts(r.ts) },
        { key: "severity", label: "Severity", render: (r) => <span className={`status ${r.severity === "info" ? "ok" : r.severity}`}>{r.severity}</span> },
        { key: "message", label: "Description" },
        { key: "username", label: "User" },
      ]} />
    </Panel>
  );
}

/* ------------------------------------------------------------------ edit settings */
function EditVM({ vm, onClose }: { vm: any; onClose: () => void }) {
  const ctx = useAsync(() => Promise.all([
    api.get("/api/v1/hypervisor"), api.get<any[]>("/api/v1/storage/datastores"), api.get<any[]>("/api/v1/storage/isos").catch(() => []),
    api.get<any[]>("/api/v1/network/virtual").catch(() => []), api.get("/api/v1/network/host").catch(() => ({ nics: [] })),
  ]));
  const running = vm.state !== "shutoff";
  const [name, setName] = useState(vm.name);
  const [desc, setDesc] = useState(vm.description ?? "");
  const [osType, setOsType] = useState(vm.os_type);
  const [osVariant, setOsVariant] = useState<string>(vm.os_variant ?? "");
  const [vcpus, setVcpus] = useState(vm.config.vcpus);
  const [mem, setMem] = useState(vm.config.memory_mib);
  const [cdrom, setCdrom] = useState(vm.hardware.cdroms[0]?.iso ?? "");
  const [boot, setBoot] = useState<string[]>(vm.config.boot_order.length ? Array.from(new Set([...vm.config.boot_order, "cdrom", "disk", "network"])) : ["disk", "cdrom", "network"]);
  const [removeDisks, setRemoveDisks] = useState<string[]>([]);
  const [deleteRemoved, setDeleteRemoved] = useState(false);
  const [addDisks, setAddDisks] = useState<any[]>([]);
  const [removeNics, setRemoveNics] = useState<string[]>([]);
  const [nicEdits, setNicEdits] = useState<Record<string, any>>({});
  const [addNics, setAddNics] = useState<any[]>([]);
  const res = vm.resources ?? {};
  const [hotadd, setHotadd] = useState<boolean>(!!res.cpu_hotadd);
  const [shares, setShares] = useState<number>(res.cpu_shares || 1000 * vm.config.vcpus);
  const [limitMhz, setLimitMhz] = useState<number>(0);
  const [memLock, setMemLock] = useState<boolean>(!!res.mem_locked);
  const [memHot, setMemHot] = useState<boolean>(!!res.mem_hotadd);
  const [addSer, setAddSer] = useState<{ type: "file" | "network"; datastore: string; file: string; host: string; port: number; protocol: string }[]>([]);
  const [rmSer, setRmSer] = useState<number[]>([]);
  const serials: any[] = vm.hardware.serials ?? [];
  const [video, setVideo] = useState<string>(res.video?.model || "virtio");
  const [sound, setSound] = useState<boolean>(!!vm.sound?.enabled);
  const usbModels: string[] = vm.hardware.usb_controllers ?? [];
  const usbKind0 = !usbModels.length || usbModels.every((m) => m === "none") ? "none" : usbModels.some((m) => m.includes("xhci")) ? "usb3" : "usb2";
  const [usbKind, setUsbKind] = useState<string>(usbKind0);
  const [vram, setVram] = useState<number>(res.video?.vram_mib || 16);
  const [sizes, setSizes] = useState<Record<string, number>>({});
  const [limits, setLimits] = useState<Record<string, { iops: number; mbps: number }>>({});
  const [addDevs, setAddDevs] = useState<any[]>([]);
  const [rmDevs, setRmDevs] = useState<string[]>([]);
  const ac = vm.autostart_cfg ?? {};
  const [aus, setAus] = useState<any>({ enabled: !!ac.enabled, order: ac.order || 0, start_delay: ac.start_delay ?? -1, stop_delay: ac.stop_delay ?? -1, stop_action: ac.stop_action || "", wait_heartbeat: !!ac.wait_heartbeat });
  const devs = useAsync(() => api.get("/api/v1/host-devices").catch(() => ({ pci: [], usb: [], iommu: false })));
  const [hideHv, setHideHv] = useState(!!vm.hide_hypervisor);
  const roms = useAsync<any[]>(() => api.get<any[]>("/api/v1/vbios").catch(() => []));
  const [romEdits, setRomEdits] = useState<Record<string, string>>({});
  const romOf = (h: any) => romEdits[h.address] ?? h.rom ?? "";
  const uploadRom = async (file: File, onDone: (name: string) => void) => {
    if (file.size > 2 * 1024 * 1024) { await run(async () => { throw new Error(`${file.name} is larger than 2 MiB; a video BIOS is usually 64 KiB - 1 MiB`); }); return; }
    const bytes = new Uint8Array(await file.arrayBuffer());
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    const name = (file.name.replace(/\.[^.]*$/, "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^[^A-Za-z0-9]+/, "").slice(0, 56).replace(/[-_.]+$/, "") || "vbios") + ".rom";
    const r = await run(() => api.post<any>("/api/v1/vbios", { name, data: btoa(bin) }));
    if (!r) return;
    setRomInfo(`${r.name}: PCI ${r.vendor}:${r.device}, ${r.types.join(" + ")}, ${Math.round(r.size / 1024)} KiB${r.stripped ? ` (a ${r.stripped}-byte header in front of the ROM was removed)` : ""}`);
    roms.reload();
    onDone(r.name);
  };
  const [romInfo, setRomInfo] = useState("");
  const romPicker = (current: string, ids: string | undefined, onChange: (v: string) => void) => {
    const sel = (roms.data ?? []).find((x: any) => x.name === current);
    const mismatch = sel && ids && sel.vendor && `${sel.vendor}:${sel.device}` !== ids;
    return (
      <span className="row" style={{ gap: 6 }}>
        <select value={current} disabled={running} style={{ width: 210 }} title={running ? "Power off the VM to change the video BIOS" : "Video BIOS (option ROM) the VM gets for this card"}
          onChange={(e) => {
            if (e.target.value !== "__upload") { onChange(e.target.value); return; }
            const inp = document.createElement("input");
            inp.type = "file"; inp.accept = ".rom,.bin,application/octet-stream";
            inp.onchange = () => inp.files?.[0] && uploadRom(inp.files[0], onChange);
            inp.click();
          }}>
          <option value="">VBIOS: the card's own ROM</option>
          {(roms.data ?? []).map((x: any) => <option key={x.name} value={x.name} disabled={x.invalid}>VBIOS: {x.name}{x.vendor ? ` (${x.vendor}:${x.device})` : " (invalid)"}</option>)}
          <option value="__upload">Upload VBIOS file…</option>
        </select>
        {mismatch && <span className="badge amber" title={`The ROM is for PCI ${sel.vendor}:${sel.device}, the card is ${ids}`}>other card</span>}
      </span>
    );
  };
  const pciList: any[] = (devs.data?.pci ?? []).filter((d: any) => !String(d.class).toLowerCase().startsWith("0x06"));
  const pciName = (addr?: string) => { const d = pciList.find((x: any) => x.address === addr); return d ? `${d.vendor} ${d.product}`.trim() : undefined; };
  const onVm = (addr: string) => (vm.hostdevs ?? []).some((h: any) => h.address === addr && !rmDevs.includes(h.id)) || addDevs.some((x) => x.address === addr);
  const groupPeers = (d: any) => d.iommu_group == null ? [] : pciList.filter((x: any) => x.iommu_group === d.iommu_group && x.address !== d.address && !onVm(x.address));
  const pciProblem = (d: any): string | undefined => onVm(d.address) ? "already added" : d.blocked ? d.blocked
    : d.used_by.filter((n: string) => n !== vm.name).length ? `used by ${d.used_by.filter((n: string) => n !== vm.name).join(", ")}` : undefined;
  const addPci = (list: any[], gpu: boolean) => setAddDevs([...addDevs, ...list.map((d: any, i: number) => ({ type: "pci", address: d.address, gpu: gpu && i === 0, label: `${d.vendor} ${d.product}`.trim(), ids: d.vendor_id ? `${d.vendor_id}:${d.product_id}` : undefined }))]);
  const hasGpu = (vm.hostdevs ?? []).some((h: any) => h.gpu && !rmDevs.includes(h.id)) || addDevs.some((x) => x.gpu) || !!vm.hide_hypervisor;
  const [tab, setTab] = useState("hw");
  const [openRows, setOpenRows] = useState<Record<string, boolean>>({});
  const [pick, setPick] = useState<"" | "gpu" | "pci" | "usb">("");
  const { run, busy } = useAction();
  useEffect(() => {
    const hmhz = ctx.data?.[0]?.host_mhz;
    if (hmhz && res.cpu_quota_us) setLimitMhz(Math.round(res.cpu_quota_us / 100000 * hmhz));
  }, [ctx.data]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!ctx.data) return <Modal title={`Edit ${vm.name}`} onClose={onClose}>{ctx.error ? <ErrorBox error={ctx.error} /> : <Loading />}</Modal>;
  const [hv, pools, isos, vnets, hostnet] = ctx.data;
  const dsList = pools.filter((p: any) => p.active && !p.is_iso_library);
  const bridges = (hostnet.nics ?? []).filter((n: any) => n.kind === "bridge" && !n.name.startsWith("virbr"));
  const save = async () => {
    const b: any = {};
    if (name !== vm.name) b.name = name;
    if (desc !== (vm.description ?? "")) b.description = desc;
    if (osType !== vm.os_type) b.os_type = osType;
    if (osVariant !== (vm.os_variant ?? "")) b.os_variant = osVariant;
    if (vcpus !== vm.config.vcpus) b.vcpus = vcpus;
    if (mem !== vm.config.memory_mib) b.memory_mib = mem;
    if (cdrom !== (vm.hardware.cdroms[0]?.iso ?? "")) b.cdrom = cdrom || null;
    if (JSON.stringify(boot) !== JSON.stringify(vm.config.boot_order)) b.boot_order = boot;
    if (removeDisks.length) { b.remove_disks = removeDisks; b.delete_removed_disks = deleteRemoved; }
    if (addDisks.length) b.add_disks = addDisks;
    if (removeNics.length) b.remove_nics = removeNics;
    const upd = Object.values(nicEdits).filter((n: any) => !removeNics.includes(n.mac)).map((n: any) => {
      const orig = vm.hardware.nics.find((x: any) => x.mac === n.mac);
      const { model, ...rest } = n;
      return orig && model !== orig.model ? { ...rest, model } : rest;   // model only when it is changed
    });
    if (upd.length) b.update_nics = upd;
    if (addNics.length) b.add_nics = addNics;
    if (hotadd !== !!res.cpu_hotadd) b.cpu_hotadd = hotadd;
    if (shares !== (res.cpu_shares || 1000 * vm.config.vcpus)) b.cpu_shares = shares;
    const oldLimit = res.cpu_quota_us && hv.host_mhz ? Math.round(res.cpu_quota_us / 100000 * hv.host_mhz) : 0;
    if (limitMhz !== oldLimit) b.cpu_limit_mhz = limitMhz;
    if (memLock !== !!res.mem_locked) b.mem_lock = memLock;
    if (memHot !== !!res.mem_hotadd) b.mem_hotadd = memHot;
    if (addSer.length) b.add_serials = addSer.map((x) => x.type === "network" ? { type: "network", host: x.host, port: x.port, protocol: x.protocol } : { type: "file", datastore: x.datastore, file: x.file });
    if (rmSer.length) b.remove_serials = rmSer;
    if (video !== (res.video?.model || "virtio")) b.video_model = video;
    if (sound !== !!vm.sound?.enabled) b.sound = sound;
    if (usbKind !== usbKind0) b.usb_controller = usbKind;
    if (video !== "virtio" && vram !== (res.video?.vram_mib || 16)) b.video_vram_mib = vram;
    const rz = Object.entries(sizes).filter(([t, g]) => { const d = vm.hardware.disks.find((x: any) => x.target === t); return d && g > Math.ceil(d.capacity / 1073741824); });
    if (rz.length) b.resize_disks = rz.map(([target, size_gib]) => ({ target, size_gib }));
    const lm = Object.entries(limits);
    if (lm.length) b.disk_limits = lm.map(([target, l]) => ({ target, iops: l.iops || 0, mbps: l.mbps || 0 }));
    if (addDevs.length) b.add_hostdevs = addDevs.map(({ type, address, vendor, product, rom }) => (type === "pci" ? { type, address, ...(rom ? { rom } : {}) } : { type, vendor, product }));
    if (hideHv !== !!vm.hide_hypervisor) b.hide_hypervisor = hideHv;
    const romCh = (vm.hostdevs ?? []).filter((h: any) => h.type === "pci" && !rmDevs.includes(h.id) && h.address in romEdits && romEdits[h.address] !== (h.rom ?? ""));
    if (romCh.length) b.hostdev_roms = romCh.map((h: any) => ({ address: h.address, rom: romEdits[h.address] || null }));
    if (rmDevs.length) b.remove_hostdevs = rmDevs;
    const asChanged = JSON.stringify(aus) !== JSON.stringify({ enabled: !!ac.enabled, order: ac.order || 0, start_delay: ac.start_delay ?? -1, stop_delay: ac.stop_delay ?? -1, stop_action: ac.stop_action || "", wait_heartbeat: !!ac.wait_heartbeat });
    if (asChanged && !vm.template) {
      const ok = await run(() => api.put(`/api/v1/vms/${vm.uuid}/autostart`, aus));
      if (ok === undefined) return;
    }
    if (Object.keys(b).length === 0) return onClose();
    const r = await run(() => api.patch(`/api/v1/vms/${vm.uuid}`, b), "Reconfigure task submitted");
    if (r) onClose();
  };
  const mv = (i: number, d: number) => { const x = [...boot]; const j = i + d; if (j < 0 || j >= x.length) return; [x[i], x[j]] = [x[j], x[i]]; setBoot(x); };
  const isOpen = (id: string) => !!openRows[id];
  const tgl = (id: string) => setOpenRows({ ...openRows, [id]: !openRows[id] });
  const sel = { width: "100%" } as const;
  const gb = (d: any) => Math.ceil(d.capacity / 1073741824);
  const newDevTitle = pick === "gpu" ? "New GPU" : pick === "pci" ? "New PCI device" : "New USB device";
  return (
    <Modal title={<>Edit Settings<span className="es-sep" />{vm.name}</>} size="wide" onClose={onClose}
      footer={<><span className="left">{running && "VM is running: CPU, memory, boot order and SATA changes apply at the next power on; VirtIO/SCSI disks, CD media and the network and cable of adapters are changed live (adapter type: power off)."}</span>
        <Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy} onClick={save}>OK</Btn></>}>
      <div className="es">
        <div className="es-tabs">
          <Tabs tabs={[["hw", "Virtual Hardware"], ["opts", "VM Options"]]} value={tab} onChange={setTab} />
          {tab === "hw" && <Dropdown label="ADD NEW DEVICE" align="right" items={[
            { label: "Hard Disk", icon: "disk", onClick: () => { setAddDisks([...addDisks, { datastore: dsList[0]?.name ?? "default", size_gib: 16, bus: "virtio", provisioning: "thin" }]); setOpenRows({ ...openRows, [`nd:${addDisks.length}`]: true }); } },
            { label: "Network Adapter", icon: "nic", disabled: vnets.length + bridges.length === 0, onClick: () => setAddNics([...addNics, { type: vnets.length ? "network" : "bridge", source: vnets[0]?.name ?? bridges[0]?.name, model: "virtio" }]) },
            { label: "Serial Port", icon: "console", disabled: running || serials.length + addSer.length >= 4 || dsList.length === 0,
              onClick: () => setAddSer([...addSer, { type: "file", datastore: dsList.find((p: any) => !p.type || p.type === "dir" || p.type === "netfs")?.name ?? dsList[0].name, file: `${vm.name}-com${serials.length + addSer.length + 1}.log`, host: "", port: 7001, protocol: "telnet" }]) },
            "sep",
            { label: "GPU", icon: "vm", disabled: running || !devs.data?.iommu, onClick: () => setPick("gpu") },
            { label: "PCI Device", icon: "cpu", disabled: running || !devs.data?.iommu, onClick: () => setPick("pci") },
            { label: "USB Device", icon: "plus", onClick: () => setPick("usb") },
          ]} />}
        </div>

        {tab === "hw" && <div className="hwl">
          <EsRow id="cpu" open={isOpen("cpu")} onToggle={tgl} label="CPU" icon="cpu"
            main={<input type="number" min={1} max={hv.host_threads} value={vcpus} style={{ width: 90 }} onChange={(e) => setVcpus(Number(e.target.value))} />}
            right={running && res.cpu_hotadd ? <span className="small muted">hot add up to {res.vcpus_max}</span> : undefined}>
            <div className="form">
              <label className="check"><input type="checkbox" checked={hotadd} onChange={(e) => setHotadd(e.target.checked)} /> Enable CPU hot add <span className="small muted">(add vCPUs while the VM runs; takes effect at the next power on)</span></label>
              <div className="row">
                <Field label="Shares" help="Relative priority when the host CPU is contended">
                  <select value={[500, 1000, 2000].map((x) => x * vcpus).includes(shares) ? String(shares) : "custom"}
                    onChange={(e) => e.target.value !== "custom" && setShares(Number(e.target.value))}>
                    <option value={500 * vcpus}>Low ({500 * vcpus})</option>
                    <option value={1000 * vcpus}>Normal ({1000 * vcpus})</option>
                    <option value={2000 * vcpus}>High ({2000 * vcpus})</option>
                    <option value="custom">Custom</option>
                  </select>
                </Field>
                <Field label="Shares value"><input type="number" min={2} max={262144} value={shares} onChange={(e) => setShares(Number(e.target.value))} /></Field>
                <Field label="Limit" help={`0 = unlimited. Host CPU: ${hv.host_mhz || "?"} MHz per thread, VM maximum ${(hv.host_mhz || 0) * vcpus} MHz.`}>
                  <div className="unit-input"><input type="number" min={0} step={100} value={limitMhz} onChange={(e) => setLimitMhz(Number(e.target.value))} /><span>MHz</span></div>
                </Field>
              </div>
            </div>
          </EsRow>

          <EsRow id="mem" open={isOpen("mem")} onToggle={tgl} label="Memory" icon="memory"
            main={<div className="unit-input" style={{ width: 170 }}><input type="number" min={128} step={running && res.mem_hotadd ? 128 : 256} value={mem} onChange={(e) => setMem(Number(e.target.value))} /><span>MiB</span></div>}
            right={running && res.mem_hotadd ? <span className="small muted">hot add up to {mib(res.mem_max_mib)}</span> : undefined}>
            <div className="form">
              <label className="check"><input type="checkbox" checked={memHot} onChange={(e) => setMemHot(e.target.checked)} /> Enable memory hot add <span className="small muted">(add memory while the VM runs, up to the host RAM; Linux and Windows Server guests; takes effect at the next power on)</span></label>
              <label className="check"><input type="checkbox" checked={memLock} onChange={(e) => setMemLock(e.target.checked)} /> Reserve all guest memory <span className="small muted">(locked in host RAM, never swapped; at the next power on)</span></label>
              {running && res.mem_hotadd && <div className="small muted">Memory hot add: +128 MiB steps live, {(res.mem_slots ?? 16) - (res.mem_dimms ?? 0)} of {res.mem_slots ?? 16} slots free.</div>}
            </div>
          </EsRow>

          {vm.hardware.disks.map((d: any, i: number) => {
            const rm = removeDisks.includes(d.target);
            return (
              <EsRow key={d.target} id={`disk:${d.target}`} open={isOpen(`disk:${d.target}`)} onToggle={tgl} label={`Hard disk ${i + 1}`} icon="disk" removed={rm}
                main={<div className="unit-input" style={{ width: 170 }} title={vm.snapshots.length ? "Disks of a VM with snapshots cannot be extended" : "Extend the disk (cannot shrink)"}>
                  <input type="number" min={gb(d)} disabled={vm.snapshots.length > 0 || rm} value={sizes[d.target] ?? gb(d)} onChange={(e) => setSizes({ ...sizes, [d.target]: Number(e.target.value) })} /><span>GiB</span></div>}
                right={<label className="check"><input type="checkbox" checked={rm} onChange={(e) => setRemoveDisks(e.target.checked ? [...removeDisks, d.target] : removeDisks.filter((x) => x !== d.target))} /> Remove</label>}>
                <div className="kv small"><div>Location</div><div>{d.datastore ?? "external"}</div><div>Controller</div><div>{d.bus} <span className="mono muted">({d.target})</span></div><div>Format</div><div>{d.format || "raw"}</div></div>
                <div className="row small" style={{ marginTop: 8 }}>
                  <span className="muted">Limit</span>
                  <div className="unit-input" style={{ width: 130 }}><input type="number" min={0} value={limits[d.target]?.iops ?? d.iops_limit ?? 0}
                    onChange={(e) => setLimits({ ...limits, [d.target]: { iops: Number(e.target.value), mbps: limits[d.target]?.mbps ?? Math.round((d.bps_limit ?? 0) / 1048576) } })} /><span>IOPS</span></div>
                  <div className="unit-input" style={{ width: 130 }}><input type="number" min={0} value={limits[d.target]?.mbps ?? Math.round((d.bps_limit ?? 0) / 1048576)}
                    onChange={(e) => setLimits({ ...limits, [d.target]: { iops: limits[d.target]?.iops ?? d.iops_limit ?? 0, mbps: Number(e.target.value) } })} /><span>MB/s</span></div>
                  <span className="muted">0 = unlimited</span>
                </div>
              </EsRow>
            );
          })}
          {addDisks.map((d, i) => (
            <EsRow key={`nd${i}`} id={`nd:${i}`} open={isOpen(`nd:${i}`)} onToggle={tgl} label="New Hard disk" icon="disk" isNew
              main={<div className="unit-input" style={{ width: 170 }}><input type="number" min={1} value={d.size_gib} onChange={(e) => setAddDisks(addDisks.map((x, j) => j === i ? { ...x, size_gib: Number(e.target.value) } : x))} /><span>GiB</span></div>}
              right={<Btn icon="trash" kind="danger" onClick={() => setAddDisks(addDisks.filter((_, j) => j !== i))} />}>
              <div className="row">
                <Field label="Location"><select value={d.datastore} onChange={(e) => setAddDisks(addDisks.map((x, j) => j === i ? { ...x, datastore: e.target.value } : x))}>{dsList.map((p: any) => <option key={p.name}>{p.name}</option>)}</select></Field>
                <Field label="Controller"><select value={d.bus} onChange={(e) => setAddDisks(addDisks.map((x, j) => j === i ? { ...x, bus: e.target.value } : x))}>{hv.disk_buses.map((b: string) => <option key={b}>{b}</option>)}</select></Field>
                <Field label="Disk provisioning"><select value={d.provisioning} onChange={(e) => setAddDisks(addDisks.map((x, j) => j === i ? { ...x, provisioning: e.target.value } : x))}><option value="thin">Thin provision</option><option value="thick">Thick provision</option></select></Field>
              </div>
            </EsRow>
          ))}
          {removeDisks.length > 0 && <div className="hwr-note"><label className="check" style={{ color: "#ffb4ae" }}><input type="checkbox" checked={deleteRemoved} onChange={(e) => setDeleteRemoved(e.target.checked)} /> Delete removed disk files from the datastore (irreversible)</label></div>}
          {Object.keys(sizes).length > 0 && <div className="hwr-note small muted">Extending a disk does not grow the partition or file system inside the guest — extend them in the guest OS afterwards.</div>}

          <EsRow id="ctl" open={false} onToggle={tgl} label="Disk controller" icon="storage" plain
            main={<span>{Array.from(new Set(vm.hardware.disks.map((d: any) => String(d.bus)))).join(", ") || "—"}</span>} />

          {vm.hardware.nics.map((n: any, i: number) => {
            const e = nicEdits[n.mac] ?? { mac: n.mac, type: n.type, source: n.source, model: n.model, connected: n.link === "up" };
            const set = (p: any) => setNicEdits({ ...nicEdits, [n.mac]: { ...e, ...p } });
            const rm = removeNics.includes(n.mac);
            return (
              <EsRow key={n.mac} id={`nic:${n.mac}`} open={isOpen(`nic:${n.mac}`)} onToggle={tgl} label={`Network adapter ${i + 1}`} icon="nic" removed={rm}
                main={<select value={`${e.type}:${e.source}`} style={sel} onChange={(ev) => { const [t, ...s] = ev.target.value.split(":"); set({ type: t, source: s.join(":") }); }}>
                  {vnets.map((v: any) => <option key={v.name} value={`network:${v.name}`}>{v.name} (virtual network)</option>)}
                  {bridges.map((b: any) => <option key={b.name} value={`bridge:${b.name}`}>{b.name} (bridge)</option>)}
                  {!vnets.find((v: any) => v.name === n.source) && !bridges.find((b: any) => b.name === n.source) && <option value={`${n.type}:${n.source}`}>{n.source}</option>}
                </select>}
                right={<><label className="check"><input type="checkbox" checked={e.connected} onChange={(ev) => set({ connected: ev.target.checked })} /> Connected</label>
                  <label className="check"><input type="checkbox" checked={rm} onChange={(ev) => setRemoveNics(ev.target.checked ? [...removeNics, n.mac] : removeNics.filter((x) => x !== n.mac))} /> Remove</label></>}>
                <div className="row">
                  <Field label="Adapter type" help={running ? "Power off the VM to change the adapter type" : "The guest sees a new network card"}>
                    <select value={e.model} disabled={running} onChange={(ev) => set({ model: ev.target.value })}>
                      {Array.from(new Set([...(hv.nic_models ?? []), n.model])).map((m: string) => <option key={m} value={m}>{m}</option>)}
                    </select>
                  </Field>
                  <Field label="MAC address"><input type="text" value={n.mac} readOnly className="mono" /></Field>
                </div>
              </EsRow>
            );
          })}
          {addNics.map((n, i) => (
            <EsRow key={`nn${i}`} id={`nn:${i}`} open={isOpen(`nn:${i}`)} onToggle={tgl} label="New Network" icon="nic" isNew
              main={<select value={`${n.type}:${n.source}`} style={sel} onChange={(ev) => { const [t, ...s] = ev.target.value.split(":"); setAddNics(addNics.map((x, j) => j === i ? { ...x, type: t, source: s.join(":") } : x)); }}>
                {vnets.map((v: any) => <option key={v.name} value={`network:${v.name}`}>{v.name} (virtual network)</option>)}
                {bridges.map((b: any) => <option key={b.name} value={`bridge:${b.name}`}>{b.name} (bridge)</option>)}
              </select>}
              right={<Btn icon="trash" kind="danger" onClick={() => setAddNics(addNics.filter((_, j) => j !== i))} />}>
              <Field label="Adapter type"><select value={n.model} onChange={(ev) => setAddNics(addNics.map((x, j) => j === i ? { ...x, model: ev.target.value } : x))}>{hv.nic_models.map((m: string) => <option key={m}>{m}</option>)}</select></Field>
            </EsRow>
          ))}

          <EsRow id="cd" open={isOpen("cd")} onToggle={tgl} label="CD/DVD drive 1" icon="iso"
            main={<select value={cdrom} style={sel} onChange={(e) => setCdrom(e.target.value)} disabled={vm.hardware.cdroms.length === 0}>
              <option value="">Empty (eject)</option>
              <optgroup label="Datastore ISO File">
                {isos.map((x: any) => <option key={x.name} value={x.name}>{x.name}</option>)}
              </optgroup>
              {(devs.data?.optical ?? []).length > 0 && <optgroup label="Host CD/DVD drive">
                {devs.data.optical.map((d: any) => { const other = d.used_by.filter((n: string) => n !== vm.name);
                  return <option key={d.id} value={d.id} disabled={other.length > 0 && cdrom !== d.id}>
                    /dev/{d.name} {[d.vendor, d.model].filter(Boolean).join(" ")}{d.media ? "" : " (no disc)"}{other.length ? ` — used by ${other.join(", ")}` : ""}</option>; })}
              </optgroup>}
            </select>}
            right={<label className="check"><input type="checkbox" checked={!!cdrom} disabled={vm.hardware.cdroms.length === 0 || (!cdrom && isos.length === 0)}
              onChange={(e) => setCdrom(e.target.checked ? (isos[0]?.name ?? "") : "")} /> Connected</label>}>
            <div className="small muted">{cdrom.startsWith("host:") ? "Physical drive of the host: the VM reads the disc that is in it. The tray stays locked while the VM uses the disc: set the drive to Empty to change it." : "Pick an ISO file from the ISO library, or a CD/DVD drive of the host. Empty ejects the disc."}</div>
          </EsRow>

          <EsRow id="video" open={isOpen("video")} onToggle={tgl} label="Video card" icon="monitor"
            main={<select value={video} style={sel} onChange={(e) => setVideo(e.target.value)}>{(hv.video_models ?? ["virtio", "vga", "bochs"]).map((m: string) => <option key={m} value={m}>{m === "virtio" ? "VirtIO GPU" : m === "vga" ? "Standard VGA" : "Bochs display"}</option>)}</select>}>
            <div className="row">
              <Field label="Video memory" help="virtio: best for Linux / guest tools; VGA / Bochs: widest compatibility"><div className="unit-input"><input type="number" min={4} max={256} disabled={video === "virtio"} value={vram} onChange={(e) => setVram(Number(e.target.value))} /><span>MiB</span></div></Field>
            </div>
            {running && <div className="small muted">Video changes apply at the next power on.</div>}
          </EsRow>

          <EsRow id="sound" open={isOpen("sound")} onToggle={tgl} label="Sound card" icon="sound"
            main={<label className="check"><input type="checkbox" checked={sound} onChange={(e) => setSound(e.target.checked)} /> Intel HD Audio</label>}>
            <div className="small muted">The web console plays the VM's sound in your browser (Sound button in the console bar). Windows and Linux have the driver built in. Nothing is played on the host itself.{running && " The change takes effect at the next power on."}</div>
          </EsRow>

          <EsRow id="usbc" open={isOpen("usbc")} onToggle={tgl} label="USB controller" icon="plus"
            main={<select value={usbKind} style={sel} onChange={(e) => setUsbKind(e.target.value)}>
              <option value="usb3">USB 3.1 (xHCI)</option><option value="usb2">USB 2.0 (EHCI)</option><option value="none">None</option></select>}>
            <div className="small muted">USB 3.1 suits current guests; USB 2.0 is for old guests without an xHCI driver. Without a USB controller the console mouse is a PS/2 mouse (relative pointer) and USB devices cannot be passed through.{running && " The change takes effect at the next power on."}</div>
          </EsRow>

          {(vm.hostdevs ?? []).map((h: any) => {
            const rm = rmDevs.includes(h.id);
            return (
              <EsRow key={h.id} id={`hd:${h.id}`} open={isOpen(`hd:${h.id}`)} onToggle={tgl} label={h.gpu ? "GPU" : h.type === "pci" ? "PCI device" : "USB device"} icon="cpu" removed={rm}
                main={<span>{h.name ?? pciName(h.address) ?? ""} <span className="mono small muted">{h.type === "pci" ? h.address : `${h.vendor}:${h.product}`}</span></span>}
                right={<label className="check" title={running && h.type === "pci" ? "Power off the VM to remove a PCI device" : undefined}>
                  <input type="checkbox" disabled={running && h.type === "pci"} checked={rm} onChange={(e) => setRmDevs(e.target.checked ? [...rmDevs, h.id] : rmDevs.filter((x) => x !== h.id))} /> Remove</label>}>
                {h.type === "pci" && (h.gpu || h.rom) && !rm ? <Field label="Video BIOS (VBIOS)">{romPicker(romOf(h), h.ids, (r) => setRomEdits({ ...romEdits, [h.address]: r }))}</Field> : <div className="small muted">Used exclusively by this VM and detached from the host while the VM runs.</div>}
              </EsRow>
            );
          })}
          {addDevs.map((h, i) => (
            <EsRow key={`ad${i}`} id={`ad:${i}`} open={isOpen(`ad:${i}`)} onToggle={tgl} label={`New ${h.gpu ? "GPU" : h.type === "pci" ? "PCI device" : "USB device"}`} icon="cpu" isNew
              main={<span>{h.label} <span className="mono small muted">{h.type === "pci" ? h.address : `${h.vendor}:${h.product}`}</span></span>}
              right={<Btn icon="trash" kind="danger" onClick={() => setAddDevs(addDevs.filter((_, j) => j !== i))} />}>
              {h.gpu ? <Field label="Video BIOS (VBIOS)">{romPicker(h.rom ?? "", h.ids, (r) => setAddDevs(addDevs.map((x, j) => j === i ? { ...x, rom: r } : x)))}</Field> : <div className="small muted">Used exclusively by this VM.</div>}
            </EsRow>
          ))}
          {pick && <EsRow id="pick" open onToggle={() => setPick("")} label={newDevTitle} icon="cpu" isNew
            main={pick === "usb" ? (
              <select value="" style={sel} onChange={(e) => {
                const d = (devs.data?.usb ?? []).find((x: any) => x.id === e.target.value);
                if (d) { setAddDevs([...addDevs, { type: "usb", vendor: d.vendor, product: d.product, label: `${d.vendor_name} ${d.product_name}`.trim() }]); setPick(""); }
              }}>
                <option value="">Select a USB device…</option>
                {(devs.data?.usb ?? []).filter((d: any, i: number, all: any[]) => all.findIndex((x: any) => x.id === d.id) === i).map((d: any) => {
                  const taken = (vm.hostdevs ?? []).some((h: any) => h.id === d.id) || addDevs.some((x) => x.vendor === d.vendor && x.product === d.product);
                  const other = d.used_by.filter((n: string) => n !== vm.name);
                  return <option key={d.id} value={d.id} disabled={taken || other.length > 0}>{d.vendor_name} {d.product_name} ({d.vendor}:{d.product}){d.duplicates ? ` — ${d.duplicates + 1} identical devices, the first one is used` : ""}{other.length ? ` — used by ${other.join(", ")}` : ""}</option>;
                })}
              </select>
            ) : pick === "gpu" ? (
              <select value="" style={sel} onChange={(e) => { const g = pciList.find((d: any) => d.address === e.target.value); if (g) { addPci([g, ...groupPeers(g)], true); setPick(""); } }}>
                <option value="">Select a graphics card…</option>
                {pciList.filter((d: any) => d.gpu).map((d: any) => { const why = pciProblem(d) ?? groupPeers(d).map(pciProblem).find(Boolean);
                  return <option key={d.id} value={d.address} disabled={!!why}>{d.vendor} {d.product} ({d.address}){groupPeers(d).length ? ` + ${groupPeers(d).length} function(s)` : ""}{why ? ` — ${why}` : ""}</option>; })}
              </select>
            ) : (
              <select value="" style={sel} onChange={(e) => { const d = pciList.find((x: any) => x.address === e.target.value); if (d) { addPci([d, ...groupPeers(d)], false); setPick(""); } }}>
                <option value="">Select a PCI device…</option>
                {pciList.filter((d: any) => !d.gpu).map((d: any) => { const why = pciProblem(d);
                  return <option key={d.id} value={d.address} disabled={!!why}>{d.address} {d.vendor} {d.product}{why ? ` — ${why}` : ""}</option>; })}
              </select>
            )}
            right={<Btn onClick={() => setPick("")}>Cancel</Btn>}>
            <div className="small muted">A passed-through device is used exclusively by this VM and is detached from the host while the VM runs. GPU and PCI devices: while the VM is powered off; USB devices also live. Devices the host needs (management NIC, boot disk controller, primary display) are blocked.{devs.data && !devs.data.iommu ? " IOMMU (VT-d / AMD-Vi) is not active: GPU and PCI passthrough are unavailable." : ""}</div>
          </EsRow>}

          {serials.map((sp: any) => (
            <EsRow key={sp.port} id={`sp:${sp.port}`} open={false} onToggle={tgl} label={`Serial port ${sp.port + 1}`} icon="console" plain removed={rmSer.includes(sp.port)}
              main={<span className={sp.console ? "" : "mono small"}>{sp.console ? "Console (text console of the VM)" : sp.type === "file" ? `file: ${sp.path}` : sp.type === "tcp" ? `network: ${sp.protocol}://${sp.host}:${sp.service}` : sp.type}</span>}
              right={(sp.type === "file" || sp.type === "tcp") ? <label className="check"><input type="checkbox" checked={rmSer.includes(sp.port)} disabled={running}
                onChange={(e) => setRmSer(e.target.checked ? [...rmSer, sp.port] : rmSer.filter((x) => x !== sp.port))} /> Remove</label> : undefined} />
          ))}
          {addSer.map((x, i) => (
            <EsRow key={`ns${i}`} id={`ns:${i}`} open onToggle={tgl} label="New Serial port" icon="console" isNew
              main={<select value={x.type} style={sel} onChange={(e) => setAddSer(addSer.map((y, j) => j === i ? { ...y, type: e.target.value as any } : y))}>
                <option value="file">Use file</option><option value="network">Use network</option></select>}
              right={<Btn icon="trash" kind="danger" onClick={() => setAddSer(addSer.filter((_, j) => j !== i))} />}>
              <div className="row">
                {x.type === "file" ? <>
                  <Field label="Datastore"><select value={x.datastore} onChange={(e) => setAddSer(addSer.map((y, j) => j === i ? { ...y, datastore: e.target.value } : y))}>
                    {dsList.filter((p: any) => !p.type || p.type === "dir" || p.type === "netfs").map((p: any) => <option key={p.name}>{p.name}</option>)}</select></Field>
                  <Field label="File name"><input type="text" value={x.file} onChange={(e) => setAddSer(addSer.map((y, j) => j === i ? { ...y, file: e.target.value } : y))} /></Field>
                </> : <>
                  <Field label="Protocol"><select value={x.protocol} onChange={(e) => setAddSer(addSer.map((y, j) => j === i ? { ...y, protocol: e.target.value } : y))}><option value="telnet">telnet</option><option value="raw">raw TCP</option></select></Field>
                  <Field label="Concentrator host"><input type="text" value={x.host} onChange={(e) => setAddSer(addSer.map((y, j) => j === i ? { ...y, host: e.target.value } : y))} /></Field>
                  <Field label="Port"><input type="number" value={x.port} min={1} max={65535} onChange={(e) => setAddSer(addSer.map((y, j) => j === i ? { ...y, port: Number(e.target.value) } : y))} /></Field>
                </>}
              </div>
              <div className="small muted" style={{ marginTop: 6 }}><b>Use file</b> writes the guest's COM port output to a file on a directory or NFS datastore. <b>Use network</b> connects the COM port to a serial concentrator or terminal server (the VM is the client and reconnects every 10 s).</div>
            </EsRow>
          ))}
        </div>}

        {tab === "opts" && <div className="hwl">
          <EsRow id="o-gen" open={isOpen("o-gen")} onToggle={tgl} label="General Options" icon="vm" wide
            main={<span className="muted">{vm.name}</span>}>
            <div className="form">
              <NameField label="VM Name" kind="vmname" value={name} onChange={setName} disabled={running || vm.snapshots.length > 0}
                help={running ? "Power off the VM to rename it." : vm.snapshots.length ? "VMs with snapshots cannot be renamed." : undefined} />
              <Field label="Guest OS" help="Changing the family switches device models for new disks and adapters; existing devices are kept.">
                <select value={(hv.os_catalog ?? []).some((c: any) => c.label === osVariant) ? osVariant : "__custom"}
                  onChange={(e) => {
                    if (e.target.value === "__custom") return;
                    const c = (hv.os_catalog ?? []).find((x: any) => x.label === e.target.value);
                    if (c) { setOsVariant(c.label); setOsType(c.family); }
                  }}>
                  {Object.entries(hv.os_types).map(([fam, famLabel]) => (
                    <optgroup key={fam} label={String(famLabel)}>
                      {(hv.os_catalog ?? []).filter((c: any) => c.family === fam).map((c: any) => <option key={c.id} value={c.label}>{c.label}</option>)}
                    </optgroup>
                  ))}
                  <option value="__custom">{osVariant && !(hv.os_catalog ?? []).some((c: any) => c.label === osVariant) ? `Other: ${osVariant}` : "Other (custom)"}</option>
                </select>
              </Field>
              <Field label="Notes"><textarea value={desc} onChange={(e) => setDesc(e.target.value)} style={{ fontFamily: "var(--sans)" }} /></Field>
            </div>
          </EsRow>

          <EsRow id="o-boot" open={isOpen("o-boot")} onToggle={tgl} label="Boot Options" icon="power" wide
            main={<span className="muted">{vm.hardware.firmware.toUpperCase()}{vm.hardware.secure_boot ? " + Secure Boot" : ""} · {boot.join(" → ")}</span>}>
            <div className="form">
              <div className="kv small"><div>Firmware</div><div>{vm.hardware.firmware.toUpperCase()}{vm.hardware.secure_boot ? " + Secure Boot" : ""} <span className="muted">(fixed at creation)</span></div></div>
              <Field label="Boot order">
                <ul className="list-reset order-list">{boot.map((b, i) => <li key={b}><span className="badge">{i + 1}</span>{b}<span style={{ flex: 1 }} /><Btn size="sm" disabled={i === 0} onClick={() => mv(i, -1)}>▲</Btn><Btn size="sm" disabled={i === boot.length - 1} onClick={() => mv(i, 1)}>▼</Btn></li>)}</ul>
              </Field>
            </div>
          </EsRow>

          {!vm.template && <EsRow id="o-auto" open={isOpen("o-auto")} onToggle={tgl} label="Autostart" icon="clock" wide
            main={<span className="muted">{aus.enabled ? "Power on with the host" : "Disabled"}</span>}>
            <div className="form">
              <label className="check"><input type="checkbox" checked={aus.enabled} onChange={(e) => setAus({ ...aus, enabled: e.target.checked })} /> Power on this VM with the host</label>
              <div className="row">
                <Field label="Start order" help="0 = any order (after ordered VMs)"><input type="number" min={0} max={999} value={aus.order} disabled={!aus.enabled} onChange={(e) => setAus({ ...aus, order: Number(e.target.value) })} /></Field>
                <Field label="Start delay" help="-1 = host default"><div className="unit-input"><input type="number" min={-1} max={3600} value={aus.start_delay} disabled={!aus.enabled} onChange={(e) => setAus({ ...aus, start_delay: Number(e.target.value) })} /><span>s</span></div></Field>
              </div>
              <div className="row">
                <Field label="Stop action">
                  <select value={aus.stop_action} disabled={!aus.enabled} onChange={(e) => setAus({ ...aus, stop_action: e.target.value })}>
                    <option value="">Host default</option><option value="shutdown">Shut down guest</option><option value="poweroff">Power off</option><option value="suspend">Suspend</option>
                  </select>
                </Field>
                <Field label="Stop delay" help="-1 = host default"><div className="unit-input"><input type="number" min={-1} max={3600} value={aus.stop_delay} disabled={!aus.enabled} onChange={(e) => setAus({ ...aus, stop_delay: Number(e.target.value) })} /><span>s</span></div></Field>
              </div>
              <label className="check"><input type="checkbox" checked={aus.wait_heartbeat} disabled={!aus.enabled} onChange={(e) => setAus({ ...aus, wait_heartbeat: e.target.checked })} /> Continue with the next VM as soon as the guest agent is running</label>
            </div>
          </EsRow>}

          {hasGpu && <EsRow id="o-adv" open={isOpen("o-adv")} onToggle={tgl} label="Advanced (GPU passthrough)" icon="cpu" wide
            main={<span className="muted">{hideHv ? "Hypervisor hidden from the guest" : ""}</span>}>
            <div className="form">
              <label className="check"><input type="checkbox" checked={hideHv} onChange={(e) => setHideHv(e.target.checked)} /> Hide the hypervisor from the guest <span className="small muted">(older NVIDIA GeForce drivers stop with code 43 in a VM; at the next power on)</span></label>
              {romInfo && <div className="alert info"><Icon name="info" /><div>VBIOS uploaded — {romInfo}</div></div>}
              <div className="small muted">VBIOS: if the guest shows no picture or the driver fails with the card's own ROM, upload a ROM dumped from the same card model (e.g. from TechPowerUp or with GPU-Z / nvflash); a header in front of the ROM is removed automatically. Applies at the next power on.</div>
              <div className="small muted">GPU passthrough: the card and its other functions (HDMI audio, USB-C) go to this VM together. UEFI firmware is recommended. The guest shows its desktop on the monitor connected to the card; the virtual display stays for the console. Install the GPU driver in the guest.</div>
            </div>
          </EsRow>}
        </div>}
      </div>
    </Modal>
  );
}

/** One row of the vSphere-style Edit Settings list: chevron, label, the main control and a right-hand column. */
function EsRow({ id, open, onToggle, label, icon, main, right, children, removed, isNew, plain, wide }: {
  id: string; open: boolean; onToggle: (id: string) => void; label: string; icon?: string; main?: ReactNode; right?: ReactNode;
  children?: ReactNode; removed?: boolean; isNew?: boolean; plain?: boolean; wide?: boolean;
}) {
  const expandable = !!children && !plain;
  return (
    <div className={`hwr${removed ? " removed" : ""}${isNew ? " new" : ""}${open && expandable ? " open" : ""}${wide ? " wide" : ""}`}>
      <div className="hwr-h">
        <button type="button" className="hwr-chev" disabled={!expandable} aria-expanded={open} aria-label={`${open ? "Collapse" : "Expand"} ${label}`} onClick={() => onToggle(id)}>
          {expandable && <Icon name={open ? "down" : "right"} size={12} />}
        </button>
        <span className="hwr-label" onClick={() => expandable && onToggle(id)}>{icon && <Icon name={icon} size={14} />}{label}{isNew && <span className="badge blue">new</span>}</span>
        <div className="hwr-main">{main}</div>
        <div className="hwr-right">{right}</div>
      </div>
      {open && expandable && <div className="hwr-body">{children}</div>}
    </div>
  );
}

function ExportDialog({ vm, onClose }: { vm: any; onClose: () => void }) {
  const pools = useAsync(() => api.get<any[]>("/api/v1/storage/datastores"));
  const [ds, setDs] = useState("");
  const { run, busy } = useAction();
  const list = (pools.data ?? []).filter((p: any) => p.active && !p.is_iso_library);
  useEffect(() => { if (!ds && list.length) setDs(vm.hardware.disks[0]?.datastore && list.some((p: any) => p.name === vm.hardware.disks[0].datastore) ? vm.hardware.disks[0].datastore : list[0].name); }, [pools.data]); // eslint-disable-line react-hooks/exhaustive-deps
  const used = vm.hardware.disks.reduce((a: number, d: any) => a + (d.allocation ?? 0), 0);
  return (
    <Modal title={`Export ${vm.name} to OVA`} icon="upload" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || !ds || vm.state !== "shutoff"}
        onClick={() => run(() => api.post(`/api/v1/vms/${vm.uuid}/export`, { datastore: ds }), "Export started — see Recent tasks").then((r) => r && onClose())}>Export</Btn></>}>
      <div className="form">
        <div className="small muted">Creates <span className="mono">{vm.name}.ova</span> (OVF 1.0 with stream-optimized VMDK disks) that VMware ESXi / Workstation, VirtualBox and other hypervisors can import.
          Download it afterwards from <i>Storage &gt; Datastore browser</i>. Snapshots, TPM state and passthrough devices are not exported.</div>
        {vm.state !== "shutoff" && <div className="alert warn"><Icon name="warn" /><div>Power off the virtual machine first.</div></div>}
        <Field label="Write the OVA to datastore" help={`Needs roughly ${bytes(used)} of free space (compressed disks are usually smaller).`}>
          <select value={ds} onChange={(e) => setDs(e.target.value)}>{list.map((p: any) => <option key={p.name} value={p.name}>{p.name} ({bytes(p.available)} free)</option>)}</select>
        </Field>
      </div>
    </Modal>
  );
}
