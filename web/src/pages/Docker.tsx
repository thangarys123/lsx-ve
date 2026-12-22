// SPDX-License-Identifier: GPL-2.0-only
// Docker containers (run by Podman on the host): containers, images, volumes; create, detail (summary, log, configuration).
import { useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { api, enc } from "../api";
import { Icon } from "../icons";
import { useLive } from "../live";
import { useSession } from "../session";
import { Btn, Confirm, DataTable, Dropdown, ErrorBox, Field, Loading, Modal, NameField, Panel, Pill, Tabs, useAction, useAsync } from "../ui";
import { bytes, cls, mib, nameProblem, ts } from "../util";

const BASE = "/api/v1/docker";
const url = (name: string, what = "") => `${BASE}/containers/${enc(name)}${what}`;

type Port = { host_port: number; container_port: number; protocol: string };
type Mount = { source: string; target: string; readonly: boolean };
type Volume = { volume: string; target: string; readonly: boolean };
type Spec = {
  image: string; command: string; env: Record<string, string>; network: string; ports: Port[]; volumes: Volume[]; mounts: Mount[];
  memory_mib: number; cpus: number; restart: string; tty: boolean; description: string;
};
type Dc = {
  name: string; id: string; image: string; state: string; status: string; created: number; ports: Port[]; ips: string[];
  managed: boolean; restart: string; memory_mib: number; memory_used: number | null; cpus: number; description: string;
};
type Img = { id: string; tags: string[]; size: number; created: number; used_by: string[] };
type Vol = { name: string; path: string; created: string; unnamed: boolean; used_by: string[] };

const STATE: Record<string, string> = {
  running: "Running", stopped: "Stopped", created: "Not started", paused: "Paused", stopping: "Stopping", removing: "Removing", unknown: "Unknown",
};
const RESTART: [string, string][] = [
  ["unless-stopped", "Always, unless stopped by a user"], ["always", "Always"], ["on-failure", "Only after an error"], ["no", "Never"],
];
const NETWORK: Record<string, string> = { nat: "NAT (published ports)", host: "Host network", none: "No network" };

export function DockerState({ state }: { state: string }) {
  return <span className={cls("status", state === "created" ? "stopped" : state)}>{STATE[state] ?? state}</span>;
}

/** docker.io/library/nginx:latest -> nginx:latest */
const shortImage = (ref: string) => ref.replace(/^docker\.io\/(library\/)?/, "");
const portText = (p: Port) => `${p.host_port} → ${p.container_port}/${p.protocol}`;
const when = (iso: string | null | undefined) => {
  const t = iso ? Date.parse(iso) : NaN;
  return Number.isFinite(t) && t > 0 ? ts(t / 1000) : "—";
};

export function openDockerConsole(name: string) {
  window.open(`/docker-console/${enc(name)}`, `lsxve-docker-console-${name}`, "width=1000,height=700,noopener");
}

/* ------------------------------------------------------------------ power buttons */
function PowerButtons({ ct, onChanged }: { ct: { name: string; state: string } | null; onChanged: () => void }) {
  const { can } = useSession();
  const { run } = useAction();
  const [kill, setKill] = useState(false);
  const st = ct?.state ?? "";
  const power = (a: string) => run(() => api.post(url(ct!.name, `/power/${a}`))).then(onChanged);
  return (
    <>
      {can("ct.power") && <>
        <Btn icon="play" disabled={st !== "stopped" && st !== "created"} onClick={() => power("start")}>Start</Btn>
        <Btn icon="power" disabled={st !== "running"} onClick={() => power("stop")}>Stop</Btn>
        <Btn icon="restart" disabled={st !== "running"} onClick={() => power("restart")}>Restart</Btn>
        <Dropdown label="Power" icon="more" disabled={!(st === "running" || st === "paused")} items={[
          { label: "Pause", icon: "pause", disabled: st !== "running", onClick: () => power("pause") },
          { label: "Resume", icon: "play", disabled: st !== "paused", onClick: () => power("unpause") },
          "sep",
          { label: "Kill (stop immediately)", icon: "stop", danger: true, onClick: () => setKill(true) },
        ]} />
      </>}
      {can("ct.console") && <Btn icon="console" disabled={st !== "running"} onClick={() => openDockerConsole(ct!.name)}>Console</Btn>}
      {kill && ct && <Confirm title={`Kill ${ct.name}`} danger confirmLabel="Kill"
        message="All processes in the container are killed immediately. Unsaved data may be lost."
        onConfirm={() => power("kill")} onClose={() => setKill(false)} />}
    </>
  );
}

/* ------------------------------------------------------------------ lists */
export function DockerPage() {
  const { can } = useSession();
  const status = useAsync(() => api.get(`${BASE}/status`));
  const st = status.data;
  const [tab, setTab] = useState(new URLSearchParams(location.search).get("tab") ?? "containers");
  return (
    <div className="page">
      <div className="page-head">
        <h1><Icon name="docker" size={20} /> Docker Containers</h1>
        <span className="meta">{st?.version ? `Podman ${st.version}` : ""}</span>
      </div>
      {st && !st.available && <div className="alert err"><Icon name="error" /><div>Podman, which runs Docker containers on this host, is not installed.
        {can("host.config") && <> Install it on <b>Manage &gt; Update</b>.</>}</div></div>}
      {st?.error && <div className="alert err"><Icon name="error" /><div>Podman does not work on this host: {st.error}</div></div>}
      <ErrorBox error={status.error} onRetry={status.reload} />
      <Tabs tabs={[["containers", "Containers"], ["images", "Images"], ["volumes", "Volumes"]]} value={tab} onChange={setTab} />
      {tab === "containers" && <ContainersTab ready={!!st?.available} />}
      {tab === "images" && <ImagesTab ready={!!st?.available} />}
      {tab === "volumes" && <VolumesTab />}
    </div>
  );
}

function ContainersTab({ ready }: { ready: boolean }) {
  const { can } = useSession();
  const { ctVersion } = useLive();
  const nav = useNavigate();
  const { data, error, reload } = useAsync(() => api.get<Dc[]>(`${BASE}/containers`), [ctVersion]);
  const [sel, setSel] = useState<string[]>([]);
  const [filter, setFilter] = useState("");
  const [dlg, setDlg] = useState<null | "create" | "delete" | "pull">(null);
  useEffect(() => {
    const t = setInterval(reload, 10000);
    return () => clearInterval(t);
  }, [reload]);
  const rows = data ?? [];
  const one = rows.find((r) => sel.length === 1 && r.name === sel[0]) ?? null;
  return (
    <>
      <div className="toolbar">
        {can("ct.manage") && <Btn icon="plus" disabled={!ready} onClick={() => setDlg("create")}>Create container</Btn>}
        <PowerButtons ct={one} onChanged={reload} />
        <div className="sep" />
        {can("ct.manage") && <Dropdown label="Actions" icon="more" disabled={!one} items={[
          { label: "Edit settings", icon: "edit", disabled: !one?.managed, onClick: () => nav(`/docker/${enc(one!.name)}?tab=config`) },
          { label: "Update image", icon: "refresh", disabled: !one?.managed, onClick: () => setDlg("pull") },
          "sep",
          { label: "Delete", icon: "trash", danger: true, onClick: () => setDlg("delete") },
        ]} />}
        <div className="grow" />
        <input type="search" placeholder="Search" value={filter} onChange={(e) => setFilter(e.target.value)} style={{ width: 200 }} />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      <Panel flush>
        <DataTable rowKey={(r: Dc) => r.name} rows={rows} selected={sel} onSelect={setSel} filter={filter}
          onOpen={(r: Dc) => nav(`/docker/${enc(r.name)}`)}
          empty={<div className="empty-state"><h3>No Docker containers</h3>
            {can("ct.manage") && ready && <Btn kind="primary" icon="plus" onClick={() => setDlg("create")}>Create a container</Btn>}</div>}
          cols={[
            { key: "name", label: "Name", sort: (r: Dc) => r.name.toLowerCase(), render: (r: Dc) => (
              <a onClick={(e) => { e.stopPropagation(); nav(`/docker/${enc(r.name)}`); }} style={{ cursor: "pointer", display: "inline-flex", alignItems: "center", gap: 6 }}>
                <Icon name="docker" size={14} />{r.name}
                {!r.managed && <span className="badge" title="Not created with LSX-VE: it can be started, stopped and deleted here, but not edited">external</span>}</a>) },
            { key: "state", label: "Status", sort: (r: Dc) => r.state, render: (r: Dc) => <span title={r.status}><DockerState state={r.state} /></span> },
            { key: "image", label: "Image", sort: (r: Dc) => r.image, render: (r: Dc) => <span className="mono" title={r.image}>{shortImage(r.image)}</span> },
            { key: "ports", label: "Published ports", render: (r: Dc) => <span className="mono">{r.ports.map(portText).join(", ") || "—"}</span> },
            { key: "ips", label: "IP address", render: (r: Dc) => <span className="mono">{r.ips.join(", ") || "—"}</span> },
            { key: "cpus", label: "CPU limit", num: true, sort: (r: Dc) => r.cpus, render: (r: Dc) => !r.managed ? "—" : r.cpus || "host" },
            { key: "memory", label: "Memory", num: true, sort: (r: Dc) => r.memory_used ?? 0, render: (r: Dc) => (
              <span className="nowrap">{r.memory_used != null ? `${bytes(r.memory_used)}${r.managed ? " / " : ""}` : ""}{r.memory_mib ? mib(r.memory_mib) : r.managed ? "no limit" : ""}</span>) },
          ]} />
      </Panel>
      {dlg === "create" && <CreateDocker onClose={() => { setDlg(null); reload(); }} />}
      {dlg === "delete" && one && <DeleteDocker name={one.name} running={one.state === "running"} onClose={() => { setDlg(null); setSel([]); }} />}
      {dlg === "pull" && one && <UpdateImage name={one.name} image={one.image} onClose={() => setDlg(null)} />}
    </>
  );
}

function ImagesTab({ ready }: { ready: boolean }) {
  const { can } = useSession();
  const { ctVersion } = useLive();
  const { run } = useAction();
  const { data, error, reload } = useAsync(() => api.get<Img[]>(`${BASE}/images`), [ctVersion]);
  const [dlg, setDlg] = useState<null | "pull" | "prune" | Img>(null);
  const rows = data ?? [];
  const unused = rows.filter((i) => i.used_by.length === 0);
  const title = (i: Img) => i.tags[0] ? shortImage(i.tags[0]) : i.id.slice(7, 19);
  return (
    <>
      <div className="toolbar">
        {can("ct.manage") && <>
          <Btn icon="plus" disabled={!ready} onClick={() => setDlg("pull")}>Download image</Btn>
          <Btn icon="trash" disabled={unused.length === 0} onClick={() => setDlg("prune")}>Delete unused ({unused.length})</Btn>
        </>}
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      <Panel flush>
        <DataTable rowKey={(r: Img) => r.id} rows={rows} empty={<div className="empty-state"><h3>No images</h3><div className="small muted">An image is downloaded when the first container needs it.</div></div>}
          cols={[
            { key: "tags", label: "Image", sort: (r: Img) => title(r), render: (r: Img) => r.tags.length
              ? <span className="mono">{r.tags.map((t) => <div key={t} title={t}>{shortImage(t)}</div>)}</span>
              : <span className="muted">replaced by a newer version</span> },
            { key: "id", label: "ID", render: (r: Img) => <span className="mono small">{r.id.slice(7, 19)}</span> },
            { key: "size", label: "Size", num: true, sort: (r: Img) => r.size, render: (r: Img) => bytes(r.size) },
            { key: "created", label: "Built", sort: (r: Img) => r.created, render: (r: Img) => ts(r.created) },
            { key: "used_by", label: "Used by", render: (r: Img) => r.used_by.join(", ") || <span className="muted">not used</span> },
            { key: "act", label: "", render: (r: Img) => can("ct.manage") ? <span className="row" style={{ justifyContent: "flex-end" }}>
              <Btn size="sm" icon="trash" kind="danger" disabled={r.used_by.length > 0} title={r.used_by.length ? "The image is used by a container" : undefined} onClick={() => setDlg(r)}>Delete</Btn></span> : null },
          ]} />
      </Panel>
      {dlg === "pull" && <PullImage onClose={() => setDlg(null)} />}
      {dlg === "prune" && <Confirm title="Delete unused images" danger confirmLabel="Delete"
        message={<>{unused.length} image(s) that no container uses are deleted. They can be downloaded again when they are needed.</>}
        onConfirm={() => run(() => api.post(`${BASE}/images/prune`, {}), "Deleting unused images")} onClose={() => setDlg(null)} />}
      {dlg && typeof dlg === "object" && <Confirm title={`Delete image ${title(dlg)}`} danger confirmLabel="Delete"
        message="The image is removed from the host. It can be downloaded again when it is needed."
        onConfirm={() => run(() => api.del(`${BASE}/images/${dlg.id}`), "Image deleted").then(reload)} onClose={() => setDlg(null)} />}
    </>
  );
}

function VolumesTab() {
  const { can } = useSession();
  const { ctVersion } = useLive();
  const { run } = useAction();
  const { data, error, reload } = useAsync(() => api.get<Vol[]>(`${BASE}/volumes`), [ctVersion]);
  const [del, setDel] = useState<Vol | null>(null);
  return (
    <>
      <div className="toolbar">
        <span className="small muted">A volume keeps data of a container when the container is replaced or deleted. It is created together with the container that uses it.</span>
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      <Panel flush>
        <DataTable rowKey={(r: Vol) => r.name} rows={data ?? []} empty={<div className="empty-state"><h3>No volumes</h3></div>}
          cols={[
            { key: "name", label: "Volume", sort: (r: Vol) => r.name, render: (r: Vol) => r.unnamed
              ? <span title={r.name}><span className="mono">{r.name.slice(0, 12)}…</span> <span className="badge">unnamed</span></span> : <span className="mono">{r.name}</span> },
            { key: "used_by", label: "Used by", render: (r: Vol) => r.used_by.join(", ") || <span className="muted">not used</span> },
            { key: "created", label: "Created", render: (r: Vol) => when(r.created) },
            { key: "path", label: "Directory on the host", render: (r: Vol) => <span className="mono small" style={{ wordBreak: "break-all" }}>{r.path}</span> },
            { key: "act", label: "", render: (r: Vol) => can("ct.manage") ? <span className="row" style={{ justifyContent: "flex-end" }}>
              <Btn size="sm" icon="trash" kind="danger" disabled={r.used_by.length > 0} title={r.used_by.length ? "The volume is used by a container" : undefined} onClick={() => setDel(r)}>Delete</Btn></span> : null },
          ]} />
      </Panel>
      {del && <Confirm title="Delete volume" danger confirmLabel="Delete" typed={del.unnamed ? undefined : del.name}
        message={<>All data in the volume <b className="mono">{del.unnamed ? `${del.name.slice(0, 12)}…` : del.name}</b> is deleted permanently.</>}
        onConfirm={() => run(() => api.del(`${BASE}/volumes/${enc(del.name)}`), "Volume deleted").then(reload)} onClose={() => setDel(null)} />}
    </>
  );
}

/* ------------------------------------------------------------------ settings of a container */
type Bind = { kind: "volume" | "dir"; source: string; target: string; readonly: boolean };
type Form = {
  image: string; command: string; env: string; network: string; ports: { host: string; container: string; protocol: string }[]; binds: Bind[];
  memory: number; cpus: string; restart: string; tty: boolean; description: string;
};
const EMPTY: Form = {
  image: "", command: "", env: "", network: "nat", ports: [], binds: [], memory: 0, cpus: "0", restart: "unless-stopped", tty: false, description: "",
};

const toForm = (s: Spec): Form => ({
  image: shortImage(s.image), command: s.command, env: Object.entries(s.env).map(([k, x]) => `${k}=${x}`).join("\n"), network: s.network,
  ports: s.ports.map((p) => ({ host: String(p.host_port), container: String(p.container_port), protocol: p.protocol })),
  binds: [...s.volumes.map((x) => ({ kind: "volume" as const, source: x.volume, target: x.target, readonly: x.readonly })),
    ...s.mounts.map((x) => ({ kind: "dir" as const, source: x.source, target: x.target, readonly: x.readonly }))],
  memory: s.memory_mib, cpus: String(s.cpus), restart: s.restart, tty: s.tty, description: s.description,
});

/** The request body, or what is wrong with the form. The host checks everything again (lsxve.ct.docker). */
function toSpec(f: Form): { spec?: Spec; error?: string } {
  if (!f.image.trim()) return { error: "Enter an image, for example nginx:latest." };
  if (/[\sA-Z]/.test(f.image.trim().split(":")[0])) return { error: "Image names contain no spaces and no capital letters." };
  const env: Record<string, string> = {};
  for (const line of f.env.split("\n")) {
    if (!line.trim()) continue;
    const i = line.indexOf("=");
    const k = (i < 0 ? line : line.slice(0, i)).trim();
    if (i < 0 || !/^[A-Za-z_][A-Za-z0-9_.-]*$/.test(k)) return { error: `Environment: "${line.slice(0, 40)}" is not NAME=value.` };
    env[k] = line.slice(i + 1).replace(/\r$/, "");
  }
  const ports: Port[] = [];
  if (f.network === "nat") for (const p of f.ports) {
    const h = Number(p.host), c = Number(p.container);
    if (![h, c].every((n) => Number.isInteger(n) && n >= 1 && n <= 65535)) return { error: "Ports are numbers from 1 to 65535." };
    if (ports.some((x) => x.host_port === h && x.protocol === p.protocol)) return { error: `Host port ${h}/${p.protocol} is listed twice.` };
    ports.push({ host_port: h, container_port: c, protocol: p.protocol });
  }
  for (const b of f.binds) {
    if (b.kind === "volume" && !/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(b.source)) return { error: "Volume name: letters, digits, '-', '_' and '.'." };
    if (b.kind === "dir" && !b.source.startsWith("/")) return { error: "Host directory: enter the full path, for example /lsxve/datastores/datastore1/www." };
    if (!/^\/./.test(b.target)) return { error: "Path in the container: enter a full path such as /data." };
  }
  const cpus = Number(f.cpus.replace(",", "."));
  if (!Number.isFinite(cpus) || cpus < 0) return { error: "CPU limit: a number such as 0.5 or 2; 0 = no limit." };
  if (f.memory > 0 && f.memory < 16) return { error: "Memory limit: at least 16 MiB, or 0 for no limit." };
  return { spec: {
    image: f.image.trim(), command: f.command.trim(), env, network: f.network, ports,
    volumes: f.binds.filter((b) => b.kind === "volume").map((b) => ({ volume: b.source, target: b.target, readonly: b.readonly })),
    mounts: f.binds.filter((b) => b.kind === "dir").map((b) => ({ source: b.source, target: b.target, readonly: b.readonly })),
    memory_mib: f.memory, cpus, restart: f.restart, tty: f.tty, description: f.description,
  } };
}

function RegistryLogin({ value, onChange }: { value: { username: string; password: string } | null; onChange: (v: { username: string; password: string } | null) => void }) {
  return (
    <>
      <label className="check"><input type="checkbox" checked={!!value} onChange={(e) => onChange(e.target.checked ? { username: "", password: "" } : null)} /> The registry needs a login</label>
      {value && <div className="row">
        <Field label="Registry user"><input type="text" autoComplete="off" value={value.username} onChange={(e) => onChange({ ...value, username: e.target.value })} /></Field>
        <Field label="Password or token" help="Used for this download only, not saved."><input type="password" autoComplete="new-password" value={value.password} onChange={(e) => onChange({ ...value, password: e.target.value })} /></Field>
      </div>}
    </>
  );
}

function GeneralFields({ f, set, children }: { f: Form; set: (x: Partial<Form>) => void; children?: React.ReactNode }) {
  return (
    <>
      <Field label="Image *" help="A short name comes from Docker Hub (nginx:1.27, grafana/grafana); others with their registry (ghcr.io/owner/name:tag). Without a tag: latest.">
        <input type="text" className="mono" placeholder="nginx:latest" spellCheck={false} value={f.image} onChange={(e) => set({ image: e.target.value })} />
      </Field>
      {children}
      <Field label="Command" help="Leave empty to run what the image is made for.">
        <input type="text" className="mono" spellCheck={false} value={f.command} onChange={(e) => set({ command: e.target.value })} />
      </Field>
      <Field label="Environment variables" help="One NAME=value per line.">
        <textarea className="mono" rows={5} spellCheck={false} placeholder={"TZ=Europe/Prague"} value={f.env} onChange={(e) => set({ env: e.target.value })} />
      </Field>
      <div className="row">
        <Field label="CPU limit" help="0 = no limit; 0.5 = half a CPU."><input type="text" inputMode="decimal" value={f.cpus} onChange={(e) => set({ cpus: e.target.value })} /></Field>
        <Field label="Memory limit" help="0 = no limit."><div className="unit-input"><input type="number" min={0} step={128} value={f.memory} onChange={(e) => set({ memory: Math.max(0, Number(e.target.value) | 0) })} /><span>MiB</span></div></Field>
      </div>
      <Field label="Start again" help="After the container ends by itself, and when the host starts (the first two).">
        <select value={f.restart} onChange={(e) => set({ restart: e.target.value })}>{RESTART.map(([k, l]) => <option key={k} value={k}>{l}</option>)}</select>
      </Field>
      <label className="check"><input type="checkbox" checked={f.tty} onChange={(e) => set({ tty: e.target.checked })} /> Keep a terminal open (for images that only run a shell, such as debian or alpine)</label>
      <Field label="Notes"><textarea value={f.description} maxLength={1000} onChange={(e) => set({ description: e.target.value })} style={{ fontFamily: "var(--sans)" }} /></Field>
    </>
  );
}

function NetworkFields({ f, set }: { f: Form; set: (x: Partial<Form>) => void }) {
  const port = (i: number, x: Partial<Form["ports"][0]>) => set({ ports: f.ports.map((p, j) => j === i ? { ...p, ...x } : p) });
  const bind = (i: number, x: Partial<Bind>) => set({ binds: f.binds.map((b, j) => j === i ? { ...b, ...x } : b) });
  return (
    <>
      <Field label="Network" help={f.network === "nat" ? "The container gets a private address. Containers on this network reach each other by name."
        : f.network === "host" ? "The container uses the host's own addresses and ports directly." : "The container has no network at all."}>
        <Pill options={[["nat", "NAT"], ["host", "Host"], ["none", "None"]]} value={f.network} onChange={(network) => set({ network })} />
      </Field>
      {f.network === "host" && <div className="alert warn"><Icon name="warn" /><div>On the host network the container can reach every service of the host, also those that only listen locally. Use it only for trusted images.</div></div>}
      {f.network === "nat" && <Field label="Published ports" help="Reachable on every address of the host. The host firewall (Manage > Firewall) does not filter published ports.">
        <div className="form" style={{ gap: 6, alignContent: "start" }}>
          {f.ports.map((p, i) => (
            <div key={i} className="row" style={{ gap: 6, alignItems: "center" }}>
              <input type="number" min={1} max={65535} aria-label="Port on the host" placeholder="Host, e.g. 8080" value={p.host} style={{ flex: 1 }} onChange={(e) => port(i, { host: e.target.value })} />
              <span className="muted">→</span>
              <input type="number" min={1} max={65535} aria-label="Port in the container" placeholder="Container, e.g. 80" value={p.container} style={{ flex: 1 }} onChange={(e) => port(i, { container: e.target.value })} />
              <select aria-label="Protocol" value={p.protocol} style={{ width: 76 }} onChange={(e) => port(i, { protocol: e.target.value })}><option value="tcp">TCP</option><option value="udp">UDP</option></select>
              <Btn icon="trash" title="Remove" onClick={() => set({ ports: f.ports.filter((_, j) => j !== i) })} />
            </div>
          ))}
          <div><Btn icon="plus" size="sm" kind="outline" disabled={f.ports.length >= 64} onClick={() => set({ ports: [...f.ports, { host: "", container: "", protocol: "tcp" }] })}>Add port</Btn></div>
        </div>
      </Field>}
      <Field label="Storage" help="Data outside of these paths is lost when the container is edited, updated or deleted. A volume is created when it does not exist; a host directory must exist inside a datastore.">
        <div className="form" style={{ gap: 6, alignContent: "start" }}>
          {f.binds.map((b, i) => (
            <div key={i} className="form" style={{ gap: 6, paddingBottom: 8, borderBottom: "1px solid var(--border)" }}>
              <div className="row" style={{ gap: 6 }}>
                <select aria-label="Kind of storage" value={b.kind} style={{ width: 130 }} onChange={(e) => bind(i, { kind: e.target.value as Bind["kind"], source: "" })}>
                  <option value="volume">Volume</option><option value="dir">Host directory</option></select>
                <input type="text" className="mono" aria-label={b.kind === "volume" ? "Volume name" : "Directory on the host"} spellCheck={false} style={{ flex: 1 }}
                  placeholder={b.kind === "volume" ? "web-data" : "/lsxve/datastores/datastore1/www"} value={b.source} onChange={(e) => bind(i, { source: e.target.value })} />
                <Btn icon="trash" title="Remove" onClick={() => set({ binds: f.binds.filter((_, j) => j !== i) })} />
              </div>
              <div className="row" style={{ gap: 6, alignItems: "center" }}>
                <span className="small muted" style={{ width: 130 }}>Path in the container</span>
                <input type="text" className="mono" aria-label="Path in the container" spellCheck={false} placeholder="/data" value={b.target} style={{ flex: 1 }} onChange={(e) => bind(i, { target: e.target.value })} />
                <label className="check nowrap"><input type="checkbox" checked={b.readonly} onChange={(e) => bind(i, { readonly: e.target.checked })} /> Read-only</label>
              </div>
            </div>
          ))}
          <div><Btn icon="plus" size="sm" kind="outline" disabled={f.binds.length >= 16} onClick={() => set({ binds: [...f.binds, { kind: "volume", source: "", target: "", readonly: false }] })}>Add storage</Btn></div>
        </div>
      </Field>
    </>
  );
}

function CreateDocker({ onClose }: { onClose: () => void }) {
  const { run, busy } = useAction();
  const [name, setName] = useState("");
  const [f, setF] = useState<Form>(EMPTY);
  const [login, setLogin] = useState<{ username: string; password: string } | null>(null);
  const [start, setStart] = useState(true);
  const set = (x: Partial<Form>) => setF((o) => ({ ...o, ...x }));
  const { spec, error } = toSpec(f);
  const err = !name ? "Enter a name." : nameProblem(name, "vm") ?? error ?? (login && !(login.username && login.password) ? "Enter the registry login." : null);
  const submit = async () => {
    const r = await run(() => api.post(`${BASE}/containers`, { name, ...spec, start, ...(login ? { registry: login } : {}) }), `Creating container ${name}`);
    if (r) onClose();
  };
  return (
    <Modal title="Create Docker container" icon="docker" size="wide" onClose={onClose}
      footer={<>
        {err && <span className="small muted grow">{err}</span>}
        <Btn onClick={onClose}>Cancel</Btn>
        <Btn kind="primary" disabled={busy || !!err} onClick={submit}>Create</Btn>
      </>}>
      <div className="grid c2">
        <div className="form" style={{ alignContent: "start" }}>
          <h3>Container</h3>
          <NameField label="Container name *" autoFocus value={name} onChange={setName} help="Other containers on the NAT network reach it by this name." />
          <GeneralFields f={f} set={set}><RegistryLogin value={login} onChange={setLogin} /></GeneralFields>
        </div>
        <div className="form" style={{ alignContent: "start" }}>
          <h3>Network and storage</h3>
          <NetworkFields f={f} set={set} />
          <label className="check"><input type="checkbox" checked={start} onChange={(e) => setStart(e.target.checked)} /> Start after creation</label>
        </div>
      </div>
    </Modal>
  );
}

/* ------------------------------------------------------------------ dialogs */
function PullImage({ onClose }: { onClose: () => void }) {
  const { run, busy } = useAction();
  const [image, setImage] = useState("");
  const [login, setLogin] = useState<{ username: string; password: string } | null>(null);
  return (
    <Modal title="Download image" icon="docker" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={!image.trim() || busy || (!!login && !(login.username && login.password))}
        onClick={() => run(() => api.post(`${BASE}/images`, { image: image.trim(), ...(login ? { registry: login } : {}) }), "Download started").then((r) => r && onClose())}>Download</Btn></>}>
      <div className="form">
        <Field label="Image" help="For example nginx:1.27 (Docker Hub) or ghcr.io/owner/name:tag. An image already on the host is updated.">
          <input type="text" className="mono" autoFocus spellCheck={false} value={image} onChange={(e) => setImage(e.target.value)} /></Field>
        <RegistryLogin value={login} onChange={setLogin} />
      </div>
    </Modal>
  );
}

function UpdateImage({ name, image, onClose }: { name: string; image: string; onClose: () => void }) {
  const { run, busy } = useAction();
  const [login, setLogin] = useState<{ username: string; password: string } | null>(null);
  return (
    <Modal title={`Update the image of ${name}`} icon="refresh" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || (!!login && !(login.username && login.password))}
        onClick={() => run(() => api.post(url(name, "/pull"), login ? { registry: login } : {}), "Update started").then((r) => r && onClose())}>Update</Btn></>}>
      <div className="form">
        <div>The newest version of <b className="mono">{shortImage(image)}</b> is downloaded and the container is replaced by a new one with the same settings. It is stopped for a moment.</div>
        <div className="alert warn"><Icon name="warn" /><div>Volumes and host directories are kept. Files changed anywhere else in the container are lost.</div></div>
        <RegistryLogin value={login} onChange={setLogin} />
      </div>
    </Modal>
  );
}

function DeleteDocker({ name, running, onClose, after }: { name: string; running: boolean; onClose: () => void; after?: () => void }) {
  const { run } = useAction();
  const [vols, setVols] = useState(false);
  return (
    <Confirm title={`Delete ${name}`} danger confirmLabel="Yes, delete" cancelLabel="No"
      message={<>{running ? "Stop and delete" : "Delete"} the container <b>{name}</b>? Files inside it are deleted permanently. Named volumes and host directories are kept.</>}
      onConfirm={() => run(() => api.del(url(name, vols ? "?volumes=1" : "")), "Delete started").then((r) => { if (r) after?.(); })} onClose={onClose}>
      <label className="check"><input type="checkbox" checked={vols} onChange={(e) => setVols(e.target.checked)} /> Also delete its unnamed volumes</label>
    </Confirm>
  );
}

/* ------------------------------------------------------------------ detail */
export function DockerDetail() {
  const { name = "" } = useParams();
  const { can } = useSession();
  const { ctVersion } = useLive();
  const nav = useNavigate();
  const { data: ct, error, reload } = useAsync(() => api.get(url(name)), [name, ctVersion]);
  const [tab, setTab] = useState(new URLSearchParams(location.search).get("tab") ?? "summary");
  const [dlg, setDlg] = useState<null | "delete" | "pull">(null);
  useEffect(() => {
    const t = setInterval(reload, 10000);
    return () => clearInterval(t);
  }, [reload]);
  if (error) return <div className="page"><ErrorBox error={error} onRetry={reload} /></div>;
  if (!ct || ct.name !== name) return <Loading />;
  const failed = ct.state === "stopped" && ct.exit_code !== 0 && ct.exit_code !== 143 && ct.exit_code !== 137;
  return (
    <div className="page">
      <div className="toolbar">
        <PowerButtons ct={ct} onChanged={reload} />
        <div className="sep" />
        {can("ct.manage") && <Dropdown label="Actions" icon="more" items={[
          { label: "Update image", icon: "refresh", disabled: !ct.managed, onClick: () => setDlg("pull") },
          "sep",
          { label: "Delete", icon: "trash", danger: true, onClick: () => setDlg("delete") },
        ]} />}
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      {ct.oom_killed && <div className="alert err"><Icon name="error" /><div>The container was ended because it needed more memory than its limit.</div></div>}
      {failed && !ct.oom_killed && <div className="alert warn"><Icon name="warn" /><div>The container ended with exit code {ct.exit_code}{ct.error ? `: ${ct.error}` : ""}. {can("ct.console") && <button type="button" className="linkbtn" onClick={() => setTab("log")}>Show its log</button>}</div></div>}
      <div className="hero">
        <div className="big-icon"><Icon name="docker" size={26} /></div>
        <div>
          <h2>{ct.name}</h2>
          <div className="facts">
            <span><b>State</b><DockerState state={ct.state} />{ct.health && ct.state === "running" ? ` (${ct.health})` : ""}</span>
            <span><b>Image</b><span className="mono">{shortImage(ct.image)}</span></span>
            <span><b>Published ports</b><span className="mono">{ct.ports.map(portText).join(", ") || "—"}</span></span>
          </div>
        </div>
        <div className="right" style={{ alignItems: "center" }}>
          <div className="stat"><div className="label">Memory</div><div className="value" style={{ fontSize: 18 }}>{ct.memory_used != null ? bytes(ct.memory_used) : "—"}</div><div className="hint">{ct.memory_mib ? `limit ${mib(ct.memory_mib)}` : "no limit"}</div></div>
          <div className="stat"><div className="label">CPU</div><div className="value" style={{ fontSize: 18 }}>{ct.cpus || "host"}</div><div className="hint">{ct.cpus ? "CPU limit" : "no limit"}</div></div>
        </div>
      </div>
      <Tabs value={tab} onChange={setTab} tabs={[["summary", "Summary"], ...(can("ct.console") ? [["log", "Log"] as [string, string]] : []),
        ...(can("ct.manage") ? [["config", "Configuration"] as [string, string]] : [])]} />
      {tab === "summary" && <Summary ct={ct} />}
      {tab === "log" && can("ct.console") && <LogView name={ct.name} />}
      {tab === "config" && can("ct.manage") && (ct.managed ? <Config key={ct.id} ct={ct} />
        : <div className="alert info"><Icon name="info" /><div>This container was not created with LSX-VE. It can be started, stopped and deleted here; change its settings with the tool that created it.</div></div>)}
      {dlg === "delete" && <DeleteDocker name={ct.name} running={ct.state === "running"} onClose={() => setDlg(null)} after={() => nav("/docker")} />}
      {dlg === "pull" && <UpdateImage name={ct.name} image={ct.image} onClose={() => setDlg(null)} />}
    </div>
  );
}

function Summary({ ct }: { ct: any }) {
  return (
    <div className="grid c2">
      <Panel title="General" icon="info">
        <div className="kv">
          <div>Image</div><div className="mono small">{ct.image}</div>
          {ct.command !== undefined && <><div>Command</div><div className="mono small" style={{ wordBreak: "break-word" }}>{ct.command || "—"}</div></>}
          <div>Created</div><div>{when(ct.created)}{ct.created_by ? ` by ${ct.created_by}` : ""}</div>
          <div>{ct.state === "running" ? "Running since" : "Last started"}</div><div>{when(ct.started)}</div>
          {ct.state === "stopped" && <><div>Ended</div><div>{when(ct.finished)}, exit code {ct.exit_code}</div></>}
          <div>Start again</div><div>{RESTART.find(([k]) => k === ct.restart)?.[1] ?? ct.restart}{ct.restarts ? ` (${ct.restarts}× so far)` : ""}</div>
          <div>Container ID</div><div className="mono small">{ct.id}</div>
          <div>Notes</div><div style={{ whiteSpace: "pre-wrap" }}>{ct.description || <span className="muted">—</span>}</div>
        </div>
      </Panel>
      <Panel title="Network" icon="network">
        <div className="kv">
          <div>Network</div><div>{NETWORK[ct.network] ?? ct.network}</div>
          <div>IP address</div><div className="mono">{ct.ips.join(", ") || "—"}</div>
          <div>Published ports</div><div className="mono">{ct.ports.length ? ct.ports.map((p: Port) => <div key={portText(p)}>{portText(p)}</div>) : "—"}</div>
        </div>
      </Panel>
      <div style={{ gridColumn: "1 / -1" }}>
        <Panel title="Storage" icon="storage" flush>
          <DataTable rowKey={(m: any) => m.target} rows={ct.mounts} empty={<div className="empty-state"><h3>No volumes or host directories</h3>
            <div className="small muted">Everything the container writes is lost when it is edited, updated or deleted.</div></div>}
            cols={[
              { key: "target", label: "Path in the container", render: (m: any) => <span className="mono">{m.target}</span> },
              { key: "type", label: "Kind", render: (m: any) => m.type === "volume" ? m.unnamed ? "Unnamed volume" : "Volume" : m.type === "bind" ? "Host directory" : m.type },
              { key: "source", label: "Volume or directory", render: (m: any) => <span className="mono">{m.type === "volume" ? (m.unnamed ? `${m.name.slice(0, 12)}…` : m.name) : m.source || "—"}</span> },
              { key: "readonly", label: "Access", render: (m: any) => m.readonly ? "Read-only" : "Read and write" },
            ]} />
        </Panel>
      </div>
    </div>
  );
}

function LogView({ name }: { name: string }) {
  const [tail, setTail] = useState(500);
  const [stamps, setStamps] = useState(false);
  const { data, error, reload } = useAsync(() => api.get(url(name, `/logs?tail=${tail}&timestamps=${stamps ? 1 : 0}`)), [name, tail, stamps]);
  const box = useRef<HTMLPreElement>(null);
  const follow = useRef(true);
  useEffect(() => {
    const t = setInterval(reload, 5000);
    return () => clearInterval(t);
  }, [reload]);
  useEffect(() => {       // stay at the end, unless the user scrolled up to read
    if (box.current && follow.current) box.current.scrollTop = box.current.scrollHeight;
  }, [data]);
  return (
    <Panel title="Log" icon="log" right={<span className="row" style={{ gap: 10, alignItems: "center" }}>
      <label className="check nowrap"><input type="checkbox" checked={stamps} onChange={(e) => setStamps(e.target.checked)} /> Time</label>
      <select aria-label="Number of lines" value={tail} style={{ width: 130 }} onChange={(e) => setTail(Number(e.target.value))}>
        {[100, 500, 2000, 5000].map((n) => <option key={n} value={n}>Last {n} lines</option>)}</select>
      <Btn size="sm" icon="refresh" onClick={reload}>Refresh</Btn>
    </span>}>
      <ErrorBox error={error} onRetry={reload} />
      <pre ref={box} className="mono small" style={{ whiteSpace: "pre-wrap", wordBreak: "break-word", margin: 0, height: 460, overflow: "auto" }}
        onScroll={(e) => { const el = e.currentTarget; follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 30; }}>
        {data ? data.text || <span className="muted">The container has written nothing yet.</span> : ""}</pre>
    </Panel>
  );
}

function Config({ ct }: { ct: any }) {
  const { run, busy } = useAction();
  const first = useRef(toForm(ct.spec));
  const [f, setF] = useState<Form>(first.current);
  const [login, setLogin] = useState<{ username: string; password: string } | null>(null);
  const [ask, setAsk] = useState(false);
  const set = (x: Partial<Form>) => setF((o) => ({ ...o, ...x }));
  const { spec, error } = toSpec(f);
  const before = toSpec(first.current).spec as any;
  const changes = spec ? Object.fromEntries(Object.entries(spec).filter(([k, x]) => JSON.stringify(x) !== JSON.stringify(before?.[k]))) : {};
  const dirty = Object.keys(changes).length > 0;
  return (
    <>
      <div className="alert info"><Icon name="info" /><div>Saving replaces the container by a new one with these settings{ct.state === "running" ? "; it is stopped for a moment" : ""}. Volumes and host directories are kept, files changed anywhere else in the container are lost. If the new container does not start, the previous one is put back.</div></div>
      <div className="grid c2">
        <Panel title="Container" icon="edit"><div className="form"><GeneralFields f={f} set={set}>{f.image !== first.current.image && <RegistryLogin value={login} onChange={setLogin} />}</GeneralFields></div></Panel>
        <Panel title="Network and storage" icon="network"><div className="form"><NetworkFields f={f} set={set} /></div></Panel>
      </div>
      <div className="row" style={{ alignItems: "center", gap: 10 }}>
        <Btn kind="primary" disabled={busy || !!error || !dirty} onClick={() => setAsk(true)}>Save</Btn>
        <Btn disabled={!dirty && !error} onClick={() => setF(first.current)}>Discard changes</Btn>
        {error && <span className="small muted">{error}</span>}
      </div>
      {ask && <Confirm title={`Change ${ct.name}`} confirmLabel="Save"
        message={<>The container <b>{ct.name}</b> is replaced{ct.state === "running" ? " and started again" : ""}. Files outside of its volumes and host directories are lost.</>}
        onConfirm={() => run(() => api.patch(url(ct.name), { ...changes, ...(login ? { registry: login } : {}) }), "Changing the container")} onClose={() => setAsk(false)} />}
    </>
  );
}
