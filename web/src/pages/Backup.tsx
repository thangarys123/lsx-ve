// SPDX-License-Identifier: GPL-2.0-only
// Backups to LSX-BS backup servers (LBTP): servers, backups of a guest, restore, backup jobs.
import { ReactNode, useState } from "react";
import { api, enc } from "../api";
import { Icon } from "../icons";
import { useLive } from "../live";
import { useSession } from "../session";
import { Btn, Confirm, DataTable, ErrorBox, Field, Loading, Modal, Panel, Pill, useAction, useAsync } from "../ui";
import { ago, bytes, duration, mib, pct, ts } from "../util";

type Kind = "vm" | "ct";
type Ref = { type: Kind; id: string; time: string };
type Schedule = { every: "never" | "hour" | "day" | "week" | "month"; at?: string; minute?: number; days?: number[]; day?: number };
type Keep = Record<string, number>;

const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const KEEP_RULES: [string, string][] = [["last", "Last"], ["hourly", "Hourly"], ["daily", "Daily"], ["weekly", "Weekly"], ["monthly", "Monthly"], ["yearly", "Yearly"]];
const epoch = (t: string) => Date.UTC(+t.slice(0, 4), +t.slice(4, 6) - 1, +t.slice(6, 8), +t.slice(9, 11), +t.slice(11, 13), +t.slice(13, 15)) / 1000;
const keepText = (k: Keep) => KEEP_RULES.filter(([r]) => k?.[r]).map(([r, l]) => `${k[r]} ${l.toLowerCase()}`).join(", ") || "everything";
const useServers = () => {
  const { backupVersion } = useLive();
  return useAsync(() => api.get<any[]>("/api/v1/backup/servers"), [backupVersion]);
};

/* ------------------------------------------------------------------ servers (Storage > Datastores) */
export function BackupServers({ version, onOpen }: { version: number; onOpen: (id: number) => void }) {
  const { can } = useSession();
  const { data, error, reload } = useAsync(() => api.get<any[]>("/api/v1/backup/servers"), [version]);
  const [sel, setSel] = useState<string[]>([]);
  const [dlg, setDlg] = useState<"" | "edit" | "remove">("");
  const { run } = useAction();
  const cur = data?.find((s) => String(s.id) === sel[0]);
  const m = can("storage.manage");
  if (error) return <ErrorBox error={error} onRetry={reload} />;
  if (!data?.length) return null;
  return (
    <div style={{ marginTop: 14 }}>
      <Panel flush title="Backup servers" icon="shield" right={<span className="row" style={{ gap: 6 }}>
        <Btn size="sm" icon="folder" disabled={!cur?.online} onClick={() => cur && onOpen(cur.id)}>Backups</Btn>
        <Btn size="sm" icon="edit" disabled={!m || !cur} onClick={() => setDlg("edit")}>Edit</Btn>
        <Btn size="sm" icon="trash" kind="danger" disabled={!m || !cur} onClick={() => setDlg("remove")}>Remove</Btn>
      </span>}>
        <DataTable rowKey={(r: any) => String(r.id)} rows={data} selected={sel} onSelect={setSel} onOpen={(r: any) => r.online && onOpen(r.id)}
          cols={[
            { key: "name", label: "Name", sort: (r: any) => r.name, render: (r: any) => <><Icon name="shield" size={14} style={{ verticalAlign: -2, marginRight: 6 }} /><b>{r.name}</b></> },
            { key: "state", label: "State", render: (r: any) => r.online ? <span className="status active">connected</span> : <span className="status error" title={r.error}>not reachable</span> },
            { key: "type", label: "Type", render: () => "LSX-BS (LBTP)" },
            { key: "capacity", label: "Capacity", num: true, render: (r: any) => (r.capacity ? bytes(r.capacity) : "—") },
            { key: "free", label: "Free", num: true, render: (r: any) => (r.capacity ? bytes(r.free) : "—") },
            { key: "usage", label: "Used", render: (r: any) => {
              if (!r.capacity) return "—";
              const p = (1 - r.free / r.capacity) * 100;
              return <span className="row" style={{ gap: 8 }}><span className={`bar ${p > 90 ? "err" : p > 75 ? "warn" : ""}`} style={{ width: 90, marginTop: 0 }}><i style={{ width: `${p}%` }} /></span>{pct(p)}</span>;
            } },
            { key: "dedup", label: "Deduplication", num: true, render: (r: any) => r.dedup ? `${Number(r.dedup).toFixed(1)} : 1` : "—" },
            { key: "location", label: "Location", render: (r: any) => <span className="mono small">{r.address}:{r.port}/{r.datastore}</span> },
            { key: "token", label: "Access token", render: (r: any) => <>{r.token}{r.rights && <span className="small muted"> ({r.rights})</span>}</> },
          ]} />
      </Panel>
      {cur && !cur.online && <div className="alert warn"><Icon name="warn" /><div className="grow">{cur.name}: {cur.error}</div></div>}
      {dlg === "edit" && cur && <EditServer s={cur} onClose={() => { setDlg(""); reload(); }} />}
      {dlg === "remove" && cur && <Confirm danger title={`Remove backup server ${cur.name}`} confirmLabel="Remove" onClose={() => setDlg("")}
        message="This host forgets the server. The backups on it are not deleted and can be used again when the server is added again."
        onConfirm={() => run(() => api.del(`/api/v1/backup/servers/${cur.id}`), "Backup server removed").then(() => { setSel([]); reload(); })} />}
    </div>
  );
}

/** Reads the parts of an LBTP connection key that the user should compare before connecting. */
function parseKey(key: string): { host: string; token: string; datastore: string; fp: string } | null {
  const m = /^lbtp:\/\/([^:@/\s]+):[^@/\s]+@([^/\s]+)\/([^#\s]+)#([0-9a-f:]{64,95})$/i.exec(key.trim());
  return m && { token: decodeURIComponent(m[1]), host: m[2], datastore: decodeURIComponent(m[3]), fp: (m[4].replace(/:/g, "").toUpperCase().match(/../g) ?? []).join(":") };
}

export function KeyField({ value, onChange, optional }: { value: string; onChange: (v: string) => void; optional?: boolean }) {
  const k = parseKey(value);
  return (
    <>
      <Field label={optional ? "New connection key (optional)" : "Connection key"}
        help="In the LSX-BS web console: Access & Remotes > Access tokens > Add token. The key is shown there once."
        error={value.trim() && !k ? "Not a connection key. It begins with lbtp:// and ends with #fingerprint." : null}>
        <textarea rows={4} className="mono" value={value} spellCheck={false} autoComplete="off" placeholder="lbtp://token:secret@address:8471/datastore#fingerprint" onChange={(e) => onChange(e.target.value)} />
      </Field>
      {k && <div className="kv">
        <div>Server</div><div className="mono">{k.host}</div>
        <div>Datastore</div><div>{k.datastore}</div>
        <div>Access token</div><div>{k.token}</div>
        <div>Fingerprint</div><div className="mono small" style={{ wordBreak: "break-all" }}>{k.fp}</div>
      </div>}
    </>
  );
}
export const keyOk = (v: string) => !!parseKey(v);

function EditServer({ s, onClose }: { s: any; onClose: () => void }) {
  const [name, setName] = useState(s.name);
  const [key, setKey] = useState("");
  const { run, busy } = useAction();
  return (
    <Modal title={`Edit ${s.name}`} icon="shield" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || !name || (!!key.trim() && !keyOk(key))}
        onClick={() => run(() => api.patch(`/api/v1/backup/servers/${s.id}`, { name, ...(key.trim() ? { key: key.trim() } : {}) }), "Backup server saved").then((r) => r && onClose())}>Save</Btn></>}>
      <div className="form">
        <Field label="Name"><input type="text" value={name} onChange={(e) => setName(e.target.value)} /></Field>
        <KeyField value={key} onChange={setKey} optional />
      </div>
    </Modal>
  );
}

/* ------------------------------------------------------------------ list of backups */
function VerifyState({ v }: { v: any }) {
  if (!v) return <span className="muted">not yet</span>;
  return v.state === "ok" ? <span className="status ok" title={ts(v.time)}>OK</span> : <span className="status error" title={(v.errors ?? []).join("\n")}>Damaged</span>;
}

/** Backups with their actions. rows: snapshots with server, type, id and name. */
function BackupTable({ rows, showServer, extra, empty, onChanged }: { rows: any[]; showServer?: boolean; extra?: ReactNode; empty: string; onChanged: () => void }) {
  const { can } = useSession();
  const [sel, setSel] = useState<string[]>([]);
  const [dlg, setDlg] = useState<"" | "restore" | "delete" | "notes">("");
  const [notes, setNotes] = useState("");
  const { run, busy } = useAction();
  const key = (r: any) => `${r.server}/${r.type}/${r.id}/${r.time}`;
  const cur = rows.find((r) => key(r) === sel[0]);
  const m = can("storage.manage");
  const ref = cur && { type: cur.type, id: cur.id, time: cur.time };
  const post = (what: string, body: object, msg?: string) => run(() => api.post(`/api/v1/backup/servers/${cur.server}/${what}`, { ...ref, ...body }), msg).then((r) => { if (r) onChanged(); return r; });
  return (
    <>
      <div className="toolbar">
        {extra}
        <Btn icon="restart" disabled={!cur || !can(cur.type === "ct" ? "ct.manage" : "vm.manage")} onClick={() => setDlg("restore")}>Restore</Btn>
        <div className="sep" />
        <Btn icon="shield" disabled={!m || !cur || busy} onClick={() => post("protect", { protected: !cur.protected })}>{cur?.protected ? "Remove protection" : "Protect"}</Btn>
        <Btn icon="edit" disabled={!m || !cur} onClick={() => { setNotes(cur.notes); setDlg("notes"); }}>Notes</Btn>
        <Btn icon="trash" kind="danger" disabled={!m || !cur || cur.protected} onClick={() => setDlg("delete")}>Delete</Btn>
        <div className="grow" />
        <Btn icon="refresh" onClick={onChanged}>Refresh</Btn>
      </div>
      <Panel flush>
        <DataTable rowKey={key} rows={rows} selected={sel} onSelect={setSel} empty={empty}
          cols={[
            { key: "time", label: "Backup", sort: (r: any) => r.time, render: (r: any) => <><b className="nowrap">{ts(epoch(r.time))}</b> {r.protected && <span className="badge amber">protected</span>}{r.notes && <div className="small muted">{r.notes}</div>}</> },
            ...(showServer ? [{ key: "server", label: "Backup server", sort: (r: any) => r.server_name, render: (r: any) => r.server_name }] : []),
            { key: "size", label: "Size", num: true, sort: (r: any) => r.size, render: (r: any) => bytes(r.size) },
            { key: "sent", label: "Transferred", num: true, render: (r: any) => bytes(r.stats?.sent) },
            { key: "duration", label: "Duration", num: true, render: (r: any) => r.stats?.duration === undefined ? "—" : r.stats.duration < 60 ? `${Math.round(r.stats.duration)} s` : duration(r.stats.duration) },
            { key: "mode", label: "Mode", render: (r: any) => r.meta?.mode ?? "—" },
            { key: "host", label: "Host", render: (r: any) => r.meta?.host ?? "—" },
            { key: "verify", label: "Verified", render: (r: any) => <VerifyState v={r.verify} /> },
          ]} />
      </Panel>
      {dlg === "restore" && cur && <RestoreDialog server={cur.server} r={ref as Ref} onClose={() => setDlg("")} />}
      {dlg === "notes" && cur && <Modal title={`Notes: ${ts(epoch(cur.time))}`} icon="edit" onClose={() => setDlg("")}
        footer={<><Btn onClick={() => setDlg("")}>Cancel</Btn><Btn kind="primary" disabled={busy} onClick={() => post("notes", { notes }).then((r) => r && setDlg(""))}>Save</Btn></>}>
        <div className="form"><textarea rows={4} value={notes} maxLength={1000} aria-label="Notes" onChange={(e) => setNotes(e.target.value)} /></div>
      </Modal>}
      {dlg === "delete" && cur && <Confirm danger title="Delete backup" confirmLabel="Delete" onClose={() => setDlg("")}
        message={`The backup of ${ts(epoch(cur.time))} is deleted from the backup server. This cannot be undone.`}
        onConfirm={() => post("delete", {}, "Backup deleted").then(() => setSel([]))} />}
    </>
  );
}

/** Running backups and restores of this guest, with a cancel button. */
function Running({ type, id }: { type: Kind; id?: string }) {
  const { tasks, backupVersion } = useLive();
  const { data } = useAsync(() => api.get<any[]>("/api/v1/backup/active"), [backupVersion]);
  const { can } = useSession();
  const { run, busy } = useAction();
  const mine = (data ?? []).filter((a) => a.type === type && (!id || a.id === id || a.name === id));
  return <>{mine.map((a) => {
    const t = tasks.find((x) => x.id === a.task);
    if (!t || !["queued", "running"].includes(t.state)) return null;
    return (
      <div key={a.task} className="alert info"><Icon name="task" /><div className="grow">{t.description}: {t.message || "starting"} ({t.progress}%)
        <div className="bar"><i style={{ width: `${t.progress}%` }} /></div></div>
        <Btn size="sm" disabled={busy || !can(type === "vm" ? "vm.snapshot" : "ct.snapshot")} onClick={() => run(() => api.post(`/api/v1/backup/cancel/${type}/${a.task}`), "Cancelling")}>Cancel</Btn>
      </div>
    );
  })}</>;
}

/** The Backups tab of a VM or container. */
export function GuestBackups({ type, id, name }: { type: Kind; id: string; name: string }) {
  const { can } = useSession();
  const { backupVersion } = useLive();
  const base = type === "vm" ? `/api/v1/vms/${id}/backups` : `/api/v1/containers/${enc(id)}/backups`;
  const { data, error, reload } = useAsync(() => api.get<any[]>(base), [base, backupVersion]);
  const [now, setNow] = useState(false);
  if (error) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return <Loading />;
  if (!data.length) return (
    <Panel title="Backups" icon="shield"><div className="muted">
      No backup server yet. Add one under Storage &gt; Datastores &gt; New datastore, type "Backup server".
    </div></Panel>
  );
  const rows = data.flatMap((s) => s.snapshots.map((x: any) => ({ ...x, type: x.type ?? type, id: x.id, server: s.server, server_name: s.server_name }))).sort((a, b) => (a.time < b.time ? 1 : -1));
  return (
    <>
      <Running type={type} id={id} />
      {data.filter((s) => s.error).map((s) => <div key={s.server} className="alert warn"><Icon name="warn" /><div className="grow">{s.server_name}: {s.error}</div></div>)}
      <BackupTable rows={rows} showServer={data.length > 1} onChanged={reload} empty="No backups yet."
        extra={<Btn icon="shield" kind="primary" disabled={!can(type === "vm" ? "vm.snapshot" : "ct.snapshot")} onClick={() => setNow(true)}>Back up now</Btn>} />
      {now && <BackupNow type={type} base={base} name={name} servers={data} onClose={() => setNow(false)} />}
    </>
  );
}

function BackupNow({ type, base, name, servers, onClose }: { type: Kind; base: string; name: string; servers: any[]; onClose: () => void }) {
  const [server, setServer] = useState<number>((servers.find((s) => !s.error) ?? servers[0]).server);
  const [mode, setMode] = useState<"suspend" | "stop">("suspend");
  const [quiesce, setQuiesce] = useState(true);
  const [limit, setLimit] = useState(0);
  const { run, busy } = useAction();
  return (
    <Modal title={`Back up ${name}`} icon="shield" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy}
        onClick={() => run(() => api.post(base, { server, ct_mode: mode, quiesce, limit_mib: limit }), "Backup started").then((r) => r && onClose())}>Back up</Btn></>}>
      <div className="form">
        <Field label="Backup server"><select value={server} onChange={(e) => setServer(Number(e.target.value))}>{servers.map((s) => <option key={s.server} value={s.server}>{s.server_name}</option>)}</select></Field>
        <GuestOptions vm={type === "vm"} ct={type === "ct"} mode={mode} setMode={setMode} quiesce={quiesce} setQuiesce={setQuiesce} limit={limit} setLimit={setLimit} />
      </div>
    </Modal>
  );
}

function GuestOptions({ vm, ct, mode, setMode, quiesce, setQuiesce, limit, setLimit }: { vm: boolean; ct: boolean; mode: "suspend" | "stop"; setMode: (m: "suspend" | "stop") => void;
  quiesce: boolean; setQuiesce: (q: boolean) => void; limit: number; setLimit: (n: number) => void }) {
  return (
    <>
      {vm && <label className="check"><input type="checkbox" checked={quiesce} onChange={(e) => setQuiesce(e.target.checked)} /> Flush the file systems of running VMs first (needs the guest agent)</label>}
      {vm && <div className="small muted">Virtual machines keep running during the backup. Their snapshots are not included.</div>}
      {ct && <Field label="Running containers" help={mode === "suspend" ? "Programs stand still while the files are read, then go on where they were." : "The container is shut down and started again after the backup: the cleanest state for databases."}>
        <Pill label="Running containers" value={mode} onChange={setMode} options={[["suspend", "Freeze"], ["stop", "Shut down and start again"]]} />
      </Field>}
      <Field label="Read limit (MiB/s)" help="0: no limit."><input type="number" min={0} value={limit} style={{ width: 120 }} onChange={(e) => setLimit(Math.max(0, Number(e.target.value) || 0))} /></Field>
    </>
  );
}

/* ------------------------------------------------------------------ restore */
function RestoreDialog({ server, r, onClose }: { server: number; r: Ref; onClose: () => void }) {
  const { data, error } = useAsync(() => api.get<any>(`/api/v1/backup/servers/${server}/describe?type=${r.type}&id=${enc(r.id)}&time=${r.time}`), []);
  return !data ? <Modal title="Restore" icon="restart" onClose={onClose} footer={<Btn onClick={onClose}>Close</Btn>}>{error ? <ErrorBox error={error} /> : <Loading />}</Modal>
    : r.type === "vm" ? <RestoreVm server={server} r={r} d={data} onClose={onClose} /> : <RestoreCt server={server} r={r} d={data} onClose={onClose} />;
}

function Target({ exists, replace, onChange, what }: { exists: string | boolean | null; replace: boolean; onChange: (r: boolean) => void; what: string }) {
  if (!exists) return null;
  return (
    <>
      <Field label="Restore as"><Pill label="Restore as" value={replace ? "replace" : "new"} onChange={(x) => onChange(x === "replace")} options={[["new", `New ${what}`], ["replace", `Replace the existing ${what}`]]} /></Field>
      {replace && <div className="alert warn"><Icon name="warn" /><div className="grow">The {what} on this host, its disks and its snapshots are deleted once the backup has arrived completely. It must be powered off.</div></div>}
    </>
  );
}

function RestoreVm({ server, r, d, onClose }: { server: number; r: Ref; d: any; onClose: () => void }) {
  const pools = useAsync(() => api.get<any[]>("/api/v1/storage/datastores"));
  const nets = useAsync(() => api.get<any[]>("/api/v1/network/virtual"));
  const [replace, setReplace] = useState(false);
  const [name, setName] = useState<string>(d.exists ? `${d.name}-restored` : d.name);
  const [ds, setDs] = useState("");
  const [nics, setNics] = useState<string[]>(d.nics.map((n: any) => (n.type === "network" ? n.source : "")));
  const [on, setOn] = useState(false);
  const { run, busy } = useAction();
  const stores = (pools.data ?? []).filter((p) => p.active && !p.is_iso_library && p.type !== "iscsi");
  const was = d.disks[0]?.datastore;
  const store = ds || (stores.find((p) => p.name === was) ?? stores[0])?.name || "";
  const names = (nets.data ?? []).filter((n) => n.active).map((n) => n.name);
  const pick = (i: number) => (names.includes(nics[i]) ? nics[i] : names[0] ?? "");
  const size = d.disks.reduce((a: number, x: any) => a + (x.capacity ?? 0), 0);
  const go = () => run(() => api.post("/api/v1/backup/restore/vm", { server, ...r, datastore: store, replace, power_on: on, name: replace ? d.exists : name,
    networks: d.nics.map((n: any, i: number) => (n.type === "bridge" && !nics[i] ? { type: "bridge", source: n.source } : { type: "network", source: pick(i) })) }), "Restore started").then((x) => x && onClose());
  return (
    <Modal title={`Restore ${d.name}`} icon="restart" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind={replace ? "danger solid" : "primary"} disabled={busy || !store || !name} onClick={go}>{replace ? "Replace and restore" : "Restore"}</Btn></>}>
      <div className="form">
        <div className="small muted">Backup of {ts(epoch(r.time))} · {d.vcpus} vCPU · {mib(d.memory_mib ?? 0)} memory · {d.disks.length} disk(s), {bytes(size)}</div>
        <Target exists={d.exists} replace={replace} onChange={setReplace} what="virtual machine" />
        {!replace && <Field label="Name" help={d.exists ? "The copy gets a new UUID and new MAC addresses." : undefined}><input type="text" value={name} maxLength={80} onChange={(e) => setName(e.target.value)} /></Field>}
        <Field label="Datastore"><select value={store} onChange={(e) => setDs(e.target.value)}>{stores.map((p) => <option key={p.name} value={p.name}>{p.name} ({bytes(p.available)} free)</option>)}</select></Field>
        {d.nics.map((n: any, i: number) => <Field key={i} label={`Network adapter ${i + 1}`} help={n.type === "network" && !names.includes(n.source) && names.length ? `The backup used ${n.source}, which is not on this host.` : undefined}>
          <select value={n.type === "bridge" && !nics[i] ? "" : pick(i)} onChange={(e) => setNics(nics.map((x, k) => (k === i ? e.target.value : x)))}>
            {n.type === "bridge" && <option value="">Bridge {n.source}</option>}
            {names.map((x) => <option key={x}>{x}</option>)}
          </select>
        </Field>)}
        <label className="check"><input type="checkbox" checked={on} onChange={(e) => setOn(e.target.checked)} /> Power on after the restore</label>
      </div>
    </Modal>
  );
}

function RestoreCt({ server, r, d, onClose }: { server: number; r: Ref; d: any; onClose: () => void }) {
  const st = useAsync(() => api.get<any>("/api/v1/containers/status"));
  const [replace, setReplace] = useState(false);
  const [name, setName] = useState<string>(d.exists ? `${d.name}-restored` : d.name);
  const [bridge, setBridge] = useState("");
  const [on, setOn] = useState(false);
  const { run, busy } = useAction();
  const bridges: any[] = st.data?.bridges ?? [];
  const br = bridge || (bridges.find((b) => b.name === d.bridge) ?? bridges[0])?.name || "";
  const go = () => run(() => api.post("/api/v1/backup/restore/ct", { server, ...r, name: replace ? d.name : name, bridge: br, replace, power_on: on }), "Restore started").then((x) => x && onClose());
  return (
    <Modal title={`Restore container ${d.name}`} icon="restart" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind={replace ? "danger solid" : "primary"} disabled={busy || !br || !name} onClick={go}>{replace ? "Replace and restore" : "Restore"}</Btn></>}>
      <div className="form">
        <div className="small muted">Backup of {ts(epoch(r.time))} · {d.os || "container"} · {bytes(d.size)} of files{d.disk_gib ? ` · disk ${d.disk_gib} GiB` : ""}</div>
        <Target exists={d.exists} replace={replace} onChange={setReplace} what="container" />
        {!replace && <Field label="Name" help={name !== d.name ? "The copy gets a new MAC address and uses DHCP." : undefined}><input type="text" value={name} maxLength={63} onChange={(e) => setName(e.target.value)} /></Field>}
        <Field label="Network bridge"><select value={br} onChange={(e) => setBridge(e.target.value)}>{bridges.map((b) => <option key={b.name} value={b.name}>{b.name}{b.network ? ` (${b.network})` : ""}</option>)}</select></Field>
        {!!d.mounts?.length && <div className="alert warn"><Icon name="warn" /><div className="grow">The container had bind mounts of host directories. They are not part of the backup; add them again under Configuration.</div></div>}
        <label className="check"><input type="checkbox" checked={on} onChange={(e) => setOn(e.target.checked)} /> Start after the restore</label>
      </div>
    </Modal>
  );
}

/* ------------------------------------------------------------------ Storage > Backups */
export function BackupsTab({ initial, onServer }: { initial?: string; onServer: (id: string) => void }) {
  const servers = useServers();
  const { backupVersion } = useLive();
  const list = servers.data ?? [];
  const cur = list.find((s) => String(s.id) === initial) ?? list[0];
  const { data, error, reload } = useAsync(() => (cur ? api.get<any[]>(`/api/v1/backup/servers/${cur.id}/backups`) : Promise.resolve([] as any[])), [cur?.id, backupVersion]);
  const [group, setGroup] = useState<string | null>(null);
  const [sel, setSel] = useState<string[]>([]);
  const [filter, setFilter] = useState("");
  if (servers.error) return <ErrorBox error={servers.error} onRetry={servers.reload} />;
  if (!servers.data) return <Loading />;
  if (!cur) return <Panel title="Backups" icon="shield"><div className="muted">No backup server yet. Add one under Datastores &gt; New datastore, type "Backup server".</div></Panel>;
  const g = data?.find((x) => `${x.type}/${x.id}` === group);
  return (
    <>
      <Running type="vm" /><Running type="ct" />
      {g ? <>
        <h2 className="row" style={{ gap: 8, marginBottom: 10 }}><Icon name={g.type === "ct" ? "container" : "vm"} /> {g.name}</h2>
        <BackupTable rows={g.snapshots.map((x: any) => ({ ...x, type: g.type, id: g.id, server: cur.id })).reverse()} onChanged={reload} empty="No backups"
          extra={<><Btn onClick={() => setGroup(null)}>← All machines</Btn><div className="sep" /></>} />
      </> : <>
        <div className="toolbar">
          <select value={cur.id} aria-label="Backup server" style={{ width: 220 }} onChange={(e) => { onServer(e.target.value); setSel([]); }}>{list.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}</select>
          <Btn icon="folder" disabled={!sel[0]} onClick={() => setGroup(sel[0])}>Show backups</Btn>
          <div className="grow" />
          <input type="search" placeholder="Filter" style={{ width: 170 }} value={filter} onChange={(e) => setFilter(e.target.value)} />
          <Btn icon="refresh" onClick={reload}>Refresh</Btn>
        </div>
        <ErrorBox error={error} onRetry={reload} />
        <Panel flush>
          <DataTable rowKey={(r: any) => `${r.type}/${r.id}`} rows={data ?? []} filter={filter} selected={sel} onSelect={setSel} onOpen={(r: any) => setGroup(`${r.type}/${r.id}`)}
            empty="No backups that this host may see."
            cols={[
              { key: "name", label: "Machine", sort: (r: any) => String(r.name).toLowerCase(), render: (r: any) => <><Icon name={r.type === "ct" ? "container" : "vm"} size={14} style={{ verticalAlign: -2, marginRight: 6 }} /><b>{r.name}</b></> },
              { key: "type", label: "Type", sort: (r: any) => r.type, render: (r: any) => (r.type === "ct" ? "Container" : "Virtual machine") },
              { key: "count", label: "Backups", num: true, sort: (r: any) => r.count },
              { key: "last", label: "Last backup", sort: (r: any) => r.last, render: (r: any) => <span title={ts(epoch(r.last))}>{ago(epoch(r.last))}</span> },
              { key: "size", label: "Size", num: true, render: (r: any) => bytes(r.snapshots[r.snapshots.length - 1]?.size) },
              { key: "id", label: "ID", render: (r: any) => <span className="mono small">{r.id}</span> },
            ]} />
        </Panel>
      </>}
    </>
  );
}

/* ------------------------------------------------------------------ Storage > Backup jobs */
const JOB_STATE: Record<string, [string, string]> = { success: ["ok", "OK"], error: ["error", "Failed"], running: ["active", "Running"], "": ["inactive", "Never run"] };

export function BackupJobs() {
  const { can } = useSession();
  const { backupVersion } = useLive();
  const servers = useServers();
  const { data, error, reload } = useAsync(() => api.get<any[]>("/api/v1/backup/jobs"), [backupVersion]);
  const [sel, setSel] = useState<string[]>([]);
  const [edit, setEdit] = useState<any | null | undefined>(undefined);
  const [del, setDel] = useState(false);
  const { run, busy } = useAction();
  const cur = data?.find((j) => String(j.id) === sel[0]);
  const m = can("storage.manage");
  const act = (what: string, msg: string) => run(() => api.post(`/api/v1/backup/jobs/${cur.id}/${what}`), msg).then(reload);
  const isOn = cur?.last_state === "running";
  return (
    <>
      <div className="toolbar">
        <Btn icon="plus" disabled={!m || !servers.data?.length} onClick={() => setEdit(null)}>New backup job</Btn>
        <Btn icon="edit" disabled={!m || !cur} onClick={() => setEdit(cur)}>Edit</Btn>
        <Btn icon={isOn ? "stop" : "play"} disabled={!m || !cur || busy} onClick={() => (isOn ? act("cancel", "Cancelling") : act("run", "Backup job started"))}>{isOn ? "Cancel" : "Run now"}</Btn>
        <Btn icon="power" disabled={!m || !cur || busy} onClick={() => run(() => api.patch(`/api/v1/backup/jobs/${cur.id}`, { enabled: !cur.enabled })).then(reload)}>{cur && !cur.enabled ? "Enable" : "Disable"}</Btn>
        <Btn icon="trash" kind="danger" disabled={!m || !cur || isOn} onClick={() => setDel(true)}>Delete</Btn>
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      {servers.data && !servers.data.length && <div className="alert info"><Icon name="info" /><div className="grow">Add a backup server first: Datastores &gt; New datastore, type "Backup server".</div></div>}
      <Panel flush>
        <DataTable rowKey={(r: any) => String(r.id)} rows={data ?? []} selected={sel} onSelect={setSel} onOpen={(r: any) => m && setEdit(r)} empty="No backup jobs"
          cols={[
            { key: "name", label: "Name", sort: (r: any) => r.name, render: (r: any) => <><b>{r.name}</b>{!r.enabled && <span className="badge" style={{ marginLeft: 6 }}>disabled</span>}</> },
            { key: "what", label: "Machines", render: (r: any) => { const n = r.selection.vms.length + r.selection.cts.length; return r.selection.mode === "all" ? `All${n ? ` except ${n}` : ""}` : `${n} selected`; } },
            { key: "server", label: "Backup server", render: (r: any) => r.server_name },
            { key: "schedule", label: "Schedule", render: (r: any) => r.schedule_text },
            { key: "keep", label: "Keep", render: (r: any) => keepText(r.options.keep) },
            { key: "last", label: "Last run", sort: (r: any) => r.last_run ?? 0, render: (r: any) => <span title={ts(r.last_run)}>{ago(r.last_run)}</span> },
            { key: "state", label: "Result", render: (r: any) => <><span className={`status ${JOB_STATE[r.last_state]?.[0]}`}>{JOB_STATE[r.last_state]?.[1]}</span>{(r.progress || r.last_message) && <div className="small muted" style={{ whiteSpace: "normal", maxWidth: 420 }}>{r.progress || r.last_message}</div>}</> },
            { key: "next", label: "Next run", render: (r: any) => (r.enabled ? ts(r.next_run) : "—") },
          ]} />
      </Panel>
      {edit !== undefined && servers.data && <JobDialog job={edit} servers={servers.data} onClose={() => { setEdit(undefined); reload(); }} />}
      {del && cur && <Confirm danger title={`Delete backup job ${cur.name}`} message="The backups made by the job are kept." confirmLabel="Delete" onClose={() => setDel(false)}
        onConfirm={() => run(() => api.del(`/api/v1/backup/jobs/${cur.id}`), "Backup job deleted").then(() => { setSel([]); reload(); })} />}
    </>
  );
}

function JobDialog({ job, servers, onClose }: { job: any | null; servers: any[]; onClose: () => void }) {
  const vms = useAsync(() => api.get<any[]>("/api/v1/vms"));
  const cts = useAsync(() => api.get<any[]>("/api/v1/containers").catch(() => [] as any[]));
  const [name, setName] = useState<string>(job?.name ?? "");
  const [server, setServer] = useState<number>(job?.server_id ?? servers[0]?.id);
  const [sched, setSched] = useState<Schedule>(job?.schedule ?? { every: "day", at: "01:00" });
  const [mode, setMode] = useState<"all" | "selected">(job?.selection.mode ?? "all");
  const [pv, setPv] = useState<string[]>(job?.selection.vms ?? []);
  const [pc, setPc] = useState<string[]>(job?.selection.cts ?? []);
  const [keep, setKeep] = useState<Keep>(job?.options.keep ?? { daily: 7, weekly: 4, monthly: 6 });
  const [ctMode, setCtMode] = useState<"suspend" | "stop">(job?.options.ct_mode ?? "suspend");
  const [quiesce, setQuiesce] = useState<boolean>(job?.options.quiesce ?? true);
  const [limit, setLimit] = useState<number>(job?.options.limit_mib ?? 0);
  const { run, busy } = useAction();
  const flip = (list: string[], set: (x: string[]) => void, k: string) => set(list.includes(k) ? list.filter((x) => x !== k) : [...list, k]);
  const every = (e: Schedule["every"]) => {
    const at = sched.at ?? "01:00";
    setSched(e === "never" ? { every: e } : e === "hour" ? { every: e, minute: sched.minute ?? 0 } : e === "week" ? { every: e, at, days: sched.days ?? [5] } : e === "month" ? { every: e, at, day: sched.day ?? 1 } : { every: e, at });
  };
  const rights = servers.find((s) => s.id === server)?.rights;
  const anyKeep = Object.values(keep).some(Boolean);
  const save = () => {
    const body = { name, server_id: server, schedule: sched, selection: { mode, vms: pv, cts: pc }, options: { keep, ct_mode: ctMode, quiesce, limit_mib: limit } };
    run(() => (job ? api.patch(`/api/v1/backup/jobs/${job.id}`, body) : api.post("/api/v1/backup/jobs", body)), "Backup job saved").then((r) => r && onClose());
  };
  return (
    <Modal title={job ? `Edit backup job ${job.name}` : "New backup job"} icon="clock" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || !name || !server || (mode === "selected" && !pv.length && !pc.length)} onClick={save}>Save</Btn></>}>
      <div className="form">
        <div className="grid c2">
          <Field label="Name"><input type="text" value={name} placeholder="nightly" onChange={(e) => setName(e.target.value)} /></Field>
          <Field label="Backup server"><select value={server} onChange={(e) => setServer(Number(e.target.value))}>{servers.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}</select></Field>
        </div>
        <div className="row" style={{ gap: 12, alignItems: "flex-end" }}>
          <Field label="Run"><select value={sched.every} onChange={(e) => every(e.target.value as Schedule["every"])}>
            <option value="hour">Every hour</option><option value="day">Every day</option><option value="week">On days of the week</option><option value="month">Every month</option><option value="never">Only by hand</option>
          </select></Field>
          {sched.every === "hour" && <Field label="At minute"><input type="number" min={0} max={59} value={sched.minute ?? 0} onChange={(e) => setSched({ ...sched, minute: Number(e.target.value) })} /></Field>}
          {sched.every === "month" && <Field label="Day"><input type="number" min={1} max={31} value={sched.day ?? 1} onChange={(e) => setSched({ ...sched, day: Number(e.target.value) })} /></Field>}
          {["day", "week", "month"].includes(sched.every) && <Field label="At"><input type="time" value={sched.at} onChange={(e) => setSched({ ...sched, at: e.target.value })} /></Field>}
        </div>
        {sched.every === "week" && <div className="row" style={{ gap: 12, flexWrap: "wrap" }}>{DAYS.map((x, i) => <label key={x} className="check"><input type="checkbox" checked={(sched.days ?? []).includes(i)}
          onChange={() => setSched({ ...sched, days: (sched.days ?? []).includes(i) ? (sched.days ?? []).filter((y) => y !== i) : [...(sched.days ?? []), i].sort() })} /> {x}</label>)}</div>}
        <Field label="Machines"><Pill label="Machines" value={mode} onChange={(x) => { setMode(x); setPv([]); setPc([]); }} options={[["all", "All, also future ones"], ["selected", "Only the selected"]]} /></Field>
        <div className="small muted">{mode === "all" ? "Tick machines that should be left out." : "Tick the machines to back up."} Docker containers are not included.</div>
        <div className="picklist">
          {(vms.data ?? []).map((x) => <label key={x.uuid} className="check"><input type="checkbox" checked={pv.includes(x.uuid)} onChange={() => flip(pv, setPv, x.uuid)} /> <Icon name="vm" size={13} /> {x.name}</label>)}
          {(cts.data ?? []).map((x) => <label key={x.name} className="check"><input type="checkbox" checked={pc.includes(x.name)} onChange={() => flip(pc, setPc, x.name)} /> <Icon name="container" size={13} /> {x.name}</label>)}
          {vms.data && !vms.data.length && !cts.data?.length && <span className="muted">No machines yet</span>}
        </div>
        <div className="grid c3">{KEEP_RULES.map(([k, l]) => <Field key={k} label={`Keep ${l.toLowerCase()}`}><input type="number" min={0} max={10000} value={keep[k] || ""} placeholder="0" onChange={(e) => setKeep({ ...keep, [k]: Number(e.target.value) || 0 })} /></Field>)}</div>
        <div className="small muted">{!anyKeep ? "Without rules every backup is kept on the server." : rights === "backup" ? "The access token of this server may not delete backups, so these rules have no effect. Set up a prune job on the LSX-BS instead." : "Each rule keeps the newest backup of each of its last periods; older backups are deleted after a successful run."}</div>
        <GuestOptions vm ct mode={ctMode} setMode={setCtMode} quiesce={quiesce} setQuiesce={setQuiesce} limit={limit} setLimit={setLimit} />
      </div>
    </Modal>
  );
}
