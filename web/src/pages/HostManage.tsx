// SPDX-License-Identifier: GPL-2.0-only
import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, enc } from "../api";
import { Icon } from "../icons";
import { useSession } from "../session";
import { useLive } from "../live";
import type { Task } from "../live";
import { AutostartTab, LockdownPanels, LoggingTab, ManagementPanel, SupportTab } from "./HostAdmin";
import { Btn, Confirm, DataTable, ErrorBox, Field, Loading, Modal, Panel, Pill, Tabs, useAction, useAsync } from "../ui";
import { ago, bytes, cls, ts } from "../util";
import type { UpdateStatus } from "../App";

export function HostManage() {
  const [params, setParams] = useSearchParams();
  const tab = params.get("tab") ?? "system";
  const { can } = useSession();
  const tabs: [string, string][] = [["system", "System"], ["autostart", "Autostart"], ["logging", "Syslog, SNMP & power"], ["services", "Services"], ["security", "Security & SSH"], ["firewall", "Firewall"], ["certificate", "Certificate"], ["update", "Update"], ["support", "Support"]];
  if (can("security.manage")) tabs.push(["users", "Users"], ["roles", "Roles"]);
  return (
    <div className="page">
      <div className="page-head"><h1><Icon name="manage" size={20} /> Manage host</h1></div>
      <Tabs tabs={tabs} value={tab} onChange={(t) => setParams({ tab: t })} />
      {tab === "system" && <System />}
      {tab === "autostart" && <AutostartTab />}
      {tab === "logging" && <LoggingTab />}
      {tab === "support" && <SupportTab />}
      {tab === "services" && <Services />}
      {tab === "security" && <Security />}
      {tab === "firewall" && <Firewall />}
      {tab === "certificate" && <Certificate />}
      {tab === "update" && <UpdateTab />}
      {tab === "users" && <Users />}
      {tab === "roles" && <Roles />}
    </div>
  );
}

/* Update: styled like a desktop OS update page. The installed release, the result of the last check
   against the releases branch of the GitHub repository (every day at 17:00, or "Check for updates"),
   and "Download and install": a host task that downloads the update package, verifies it and lets
   lsxve-agent install it. The management services restart afterwards; VMs and containers keep running. */
type Badge = "ok" | "new" | "off" | "err" | "warn" | "fail";
function SyncGlyph({ badge, spinning }: { badge?: Badge; spinning?: boolean }) {
  return (
    <div className={cls("wu-glyph", spinning && "spin")}>
      <svg viewBox="0 0 64 64" width="72" height="72" aria-hidden="true">
        <defs>
          <linearGradient id="wuGrad" gradientUnits="userSpaceOnUse" x1="8" y1="8" x2="56" y2="56">
            <stop offset="0" stopColor="#5cb3ff" /><stop offset="1" stopColor="#1f6fd1" />
          </linearGradient>
        </defs>
        {/* two clockwise arcs on one circle (centre 32,32, r 21), 140° each; every arrowhead sits on the
            end of its arc, its base across the arc and its tip along the tangent */}
        <g className="arrows">
          <path d="M11.08 33.83 A21 21 0 0 1 46.85 17.15" fill="none" stroke="url(#wuGrad)" strokeWidth="6" strokeLinecap="round" />
          <path d="M52.51 22.81 L51.45 12.55 L42.25 21.75 Z" fill="url(#wuGrad)" stroke="url(#wuGrad)" strokeWidth="1.5" strokeLinejoin="round" />
          <path d="M52.92 30.17 A21 21 0 0 1 17.15 46.85" fill="none" stroke="url(#wuGrad)" strokeWidth="6" strokeLinecap="round" />
          <path d="M11.49 41.19 L12.55 51.45 L21.75 42.25 Z" fill="url(#wuGrad)" stroke="url(#wuGrad)" strokeWidth="1.5" strokeLinejoin="round" />
        </g>
      </svg>
      {badge === "fail" && !spinning && (
        <span className="wu-badge fail"><svg viewBox="0 0 16 16" aria-hidden="true"><rect x="6.6" y="2.2" width="2.8" height="7.6" rx="1.2" fill="currentColor" /><circle cx="8" cy="12.9" r="1.6" fill="currentColor" /></svg></span>
      )}
      {badge && badge !== "fail" && !spinning && (
        <span className={cls("wu-badge", badge)}>
          <Icon name={badge === "ok" ? "check" : badge === "new" ? "down" : badge === "err" ? "error" : badge === "warn" ? "warn" : "info"} size={14} />
        </span>
      )}
    </div>
  );
}

/* Phase of an update task, shown like a desktop OS update ("Downloading - 37%", "Installing - 45%").
   The task's overall progress is set by update_install in api/routes_host.py: 0-35 downloading LSX-VE,
   35-94 installing (verify 37, Rocky Linux packages with dnf 40, LSX-VE 75), 94-100 restarting. */
function updatePhase(t: Task | null, restarting: boolean): { label: string; pct: number | null } {
  if (restarting) return { label: "Restarting services", pct: null };
  if (!t || t.state === "queued") return { label: "Pending download", pct: null };
  const p = Math.max(0, Math.min(100, t.progress));
  if (p < 35) return { label: "Downloading", pct: Math.round((p / 35) * 100) };
  if (p >= 94) return { label: p >= 100 ? "Installed" : "Restarting services", pct: null };
  return { label: "Installing", pct: Math.round(((p - 35) / 59) * 100) };
}

function UpdateTab() {
  const { can } = useSession();
  const { tasks } = useLive();
  const { data, error, reload } = useAsync(() => api.get<UpdateStatus>("/api/v1/host/update"));
  const { run, busy } = useAction();
  const [taskId, setTaskId] = useState<string | null>(null);
  const [polled, setPolled] = useState<Task | null>(null);
  const [restarting, setRestarting] = useState<string | null>(null);
  const [askReboot, setAskReboot] = useState(false);
  const [askBeta, setAskBeta] = useState(false);
  const [rebooting, setRebooting] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  // what the running install covers (the status changes while it runs)
  const [plan, setPlan] = useState<{ lsx: boolean; rpm: number; kernel: string | null } | null>(null);

  // an install started earlier (or from another browser) is picked up when the page opens
  useEffect(() => {
    api.get<Task[]>("/api/v1/tasks?state=active").then((ts) => {
      const t = (ts ?? []).find((x) => x.kind === "host.update");
      if (t) setTaskId((cur) => cur ?? t.id);
    }).catch(() => {});
  }, []);
  // progress over plain HTTP once a second: it also works where the live WebSocket does not get through
  useEffect(() => {
    if (!taskId) return;
    let done = false;
    const tick = () => {
      if (done) return;
      api.get<Task>(`/api/v1/tasks/${taskId}`).then((t) => {
        setPolled(t);
        if (t.state === "success" || t.state === "error") done = true;
      }).catch(() => {});
    };
    tick();
    const iv = window.setInterval(tick, 1000);
    return () => { done = true; window.clearInterval(iv); };
  }, [taskId]);
  const live = taskId ? tasks.find((t) => t.id === taskId) : undefined;
  const task: Task | null = (live && (!polled || live.progress >= polled.progress || live.state !== "running") ? live : polled) ?? null;

  // after a successful install the API restarts: wait for the new release to answer, then reload the console
  useEffect(() => {
    if (task?.state !== "success" || restarting !== null) return;
    if (task.result?.services_restart === false) { setTaskId(null); setPolled(null); setPlan(null); reload(); return; }
    setRestarting(task.result?.version ?? data?.latest?.version ?? "");
  }, [task?.state]);
  useEffect(() => {
    if (restarting === null) return;
    const t = window.setInterval(() => {
      api.get<UpdateStatus>("/api/v1/host/update").then((st) => {
        if (!restarting || (st.version === restarting && (!task?.result?.build || st.build === task.result.build))) window.location.reload();
      }).catch(() => {});
    }, 3000);
    return () => window.clearInterval(t);
  }, [restarting]);
  // host restart (only ever started by the user): wait until the host went away and answers again
  useEffect(() => {
    if (!rebooting) return;
    let down = false;
    const t = window.setInterval(() => {
      api.get("/api/v1/public/info").then(() => { if (down) window.location.reload(); }).catch(() => { down = true; });
    }, 4000);
    return () => window.clearInterval(t);
  }, [rebooting]);

  if (error) return <ErrorBox error={error} />;
  if (!data) return <Loading />;
  const allowed = can("host.config");
  const installing = !!task && (task.state === "running" || task.state === "queued");
  const failed = task?.state === "error";
  const check = () => run(() => api.post("/api/v1/host/update/check"), "Update check finished").then(reload);
  // the host looks for the newest update of the chosen channel right away and answers with the new status
  const setChannel = (channel: "release" | "beta") => run(() => api.put("/api/v1/host/update/channel", { channel }),
    channel === "beta" ? "Beta updates are on" : "Release updates only").then(reload);
  // no confirmation: the button itself is the decision (the host keeps a copy and VMs keep running)
  const install = async () => {
    setPlan({ lsx: !!data.lsxve_available && !!data.latest?.package, rpm: data.rpm_updates?.count ?? 0, kernel: data.rpm_updates?.kernel ?? null });
    const t = await run(() => api.post<Task>("/api/v1/host/update/install"));
    if (t?.id) { setPolled(t); setTaskId(t.id); }
  };
  const last = data.checked ? `Last checked: ${ts(data.checked)} (${ago(data.checked)})` : "Not checked yet";
  const next = data.next_check ? ` · next check ${ts(data.next_check)}` : "";
  const target = restarting || data.latest?.version || "";
  const phase = updatePhase(task, restarting !== null);
  const phaseText = phase.pct === null ? phase.label : `${phase.label} - ${phase.pct}%`;
  const showLsx = plan ? plan.lsx : !!data.lsxve_available;
  const rpmCount = plan ? plan.rpm : data.rpm_updates?.count ?? 0;
  const kernel = plan ? plan.kernel : data.rpm_updates?.kernel ?? null;
  const rockyActive = !!task?.message?.startsWith("Installing Rocky");
  // updates of installed packages and packages the release adds to every host (manifest "install")
  const rpmNew = data.rpm_updates?.missing ?? [];
  const rpmUpd = data.rpm_updates?.updates ?? Math.max(0, rpmCount - rpmNew.length);
  const rpmSummary = plan ? `${rpmCount} package${rpmCount === 1 ? "" : "s"}`
    : [rpmUpd ? `${rpmUpd} update${rpmUpd === 1 ? "" : "s"}` : null, rpmNew.length ? `${rpmNew.length} new package${rpmNew.length === 1 ? "" : "s"}` : null].filter(Boolean).join(", ");
  const upd = (data.rpm_updates?.pending ?? []).map((p) => p.name);
  const rpmNames = [rpmNew.length ? `new: ${rpmNew.join(", ")}` : null,
    upd.length ? upd.slice(0, 8).join(", ") + (upd.length > 8 ? `, +${upd.length - 8} more` : "") : null].filter(Boolean).join(" · ");
  const what = [showLsx ? `LSX-VE ${target}` : null, rpmCount ? `${rpmCount} Rocky Linux update${rpmCount === 1 ? "" : "s"}` : null].filter(Boolean).join(" and ");

  let badge: Badge = "off";
  let title = "Updates switched off";
  let sub = "This host does not look for new LSX-VE releases.";
  if (data.enabled) {
    if (data.available && data.latest) { badge = "new"; title = "Updates available"; sub = last + next; }
    else if (data.error) { badge = "err"; title = "The last update check failed"; sub = `${last} — ${data.error}`; }
    else if (data.checked) { badge = "ok"; title = "You're up to date"; sub = last + next; }
    else { badge = "off"; title = "Not checked for updates yet"; sub = `Next check ${data.next_check ? ts(data.next_check) : "today at 17:00"}`; }
  }
  // like Windows Update: a failed install turns the badge into a red exclamation mark until an install succeeds
  if ((failed || data.last_failed) && data.enabled) {
    badge = "fail"; title = "Updates failed";
    sub = data.last_failed ? `Failed on ${ts(data.last_failed.time)}${data.last_failed.error ? ` — ${data.last_failed.error}` : ""}` : (task?.message ?? "");
    if (data.available && data.latest) sub += " · the update is still available, install it again";
  }
  const pending = !!data.reboot_pending && !rebooting;
  if (pending && !installing && restarting === null) {
    badge = "warn"; title = "Restart required";
    sub = "The host restarts only when you choose: restart it to finish the update. Running virtual machines are shut down and started again by their autostart settings.";
  }
  const updating = installing || restarting !== null;
  const working = busy || updating || rebooting;
  const canPower = can("host.power");
  const reboot = async () => {
    setAskReboot(false);
    const r = await run(() => api.post("/api/v1/host/power", { action: "reboot", confirm: data.hostname, reason: `Finish the LSX-VE ${data.version} update` }), "The host is restarting");
    if (r !== undefined) setRebooting(true);
  };

  return (
    <div className="wu">
      <div className="wu-hero">
        <SyncGlyph badge={badge} spinning={working} />
        <div className="wu-state">
          {rebooting ? (
            <><h2>Restarting the host…</h2>
              <div className="wu-sub">The console reloads when the host is back. This takes a few minutes; virtual machines start again by their autostart settings.</div></>
          ) : updating ? (
            <><h2>{restarting !== null ? "Restarting to finish the update" : "Updates are being installed"}</h2>
              <div className="wu-sub">{restarting !== null
                ? `LSX-VE ${target} is installed. The console reloads when the host answers again; virtual machines and containers keep running.`
                : `${what} · ${phaseText} · keep this page open or come back later, the host finishes on its own`}</div></>
          ) : busy ? (
            <div className="wu-checking"><h2>Checking for updates…</h2><div className="wu-bar"><i /></div></div>
          ) : (
            <><h2>{title}</h2><div className="wu-sub">{sub}</div></>
          )}
        </div>
        {pending && !updating && (
          <button className="wu-btn" disabled={working || !canPower || !data.hostname} onClick={() => setAskReboot(true)}
            title={!canPower ? "Requires the host power permission" : undefined}>
            Restart now
          </button>
        )}
        {!updating && !pending && !rebooting && (
          <button className="wu-btn" disabled={!data.enabled || working || !allowed} onClick={check}
            title={!data.enabled ? "Updates are switched off on this host" : !allowed ? "Requires the host configuration permission" : undefined}>
            Check for updates
          </button>
        )}
      </div>

      {failed && !working && (
        <div className="wu-card wu-row wu-fail">
          <Icon name="error" size={20} />
          <div className="wu-text"><b>The update was not installed</b><div className="wu-sub">{task!.message}. The running release was kept.</div></div>
        </div>
      )}

      {pending && !updating && (
        <div className="wu-card wu-avail">
          <div className="wu-avail-row">
            <span className="wu-item">
              <Icon name="refresh" size={18} />
              <span>LSX-VE {data.version} (build <span className="mono">{data.build}</span>)
                {data.reboot_reasons?.length ? <div className="wu-sub">Takes effect after a restart: {data.reboot_reasons.join(", ")}</div> : null}</span>
            </span>
            <span className="wu-pending">Pending restart</span>
          </div>
        </div>
      )}

      {data.enabled && ((data.available && data.latest) || updating) && !busy && !rebooting && (
        <div className="wu-card wu-avail">
          <div className="wu-avail-h wu-avail-hb">
            <div><b>{updating ? "Installing updates" : "Available updates"}</b>
              <div className="wu-sub">{data.installable || updating ? "LSX-VE comes from GitHub, Rocky Linux packages from the Rocky Linux and EPEL repositories (signed); both are verified before they are installed. Virtual machines and containers keep running."
                : "This release has no update package; install it from the ISO."}</div></div>
            {!updating && data.installable && (
              <button className="wu-btn" disabled={working || !allowed} onClick={install}
                title={!allowed ? "Requires the host configuration permission" : undefined}>
                Download and install
              </button>
            )}
          </div>
          {showLsx && (
            <div className="wu-avail-row">
              <span className="wu-item">
                <Icon name="refresh" size={18} />
                <span>LSX-VE {target} (build <span className="mono">{data.latest?.build ?? task?.result?.build ?? ""}</span>)
                  {data.latest?.channel === "beta" && <> <span className="badge">Beta</span></>}
                  {data.latest?.released ? ` — released ${data.latest.released}` : ""}
                  {data.latest?.package ? <span className="muted nowrap"> · {bytes(data.latest.package.size)}</span> : null}
                  {updating && !rockyActive && task?.message && <div className="wu-sub">{task.message}</div>}
                  {!updating && data.changes && data.changes.length > 0 && <ReleaseNotes notes={data.changes} title="What's new" open />}
                  {!updating && (data.latest?.notes || data.latest?.url) && <span className="wu-links wu-sub">
                    {data.latest?.notes && <a href={data.latest.notes} target="_blank" rel="noreferrer noopener">Release notes</a>}
                    {data.latest?.url && <a href={data.latest.url} target="_blank" rel="noreferrer noopener">GitHub</a>}
                  </span>}</span>
              </span>
              {updating && (rockyActive ? <span className="wu-pending">Pending install</span> : <span className="wu-progress" role="status" aria-live="polite">
                <span className="wu-progress-label">{phaseText}</span>
                <span className={cls("wu-bar", phase.pct !== null && "determinate")}>
                  <i style={phase.pct !== null ? { width: `${Math.max(2, phase.pct)}%` } : undefined} />
                </span>
              </span>)}
            </div>
          )}
          {rpmCount > 0 && (
            <div className="wu-avail-row">
              <span className="wu-item">
                <Icon name="storage" size={18} />
                <span>Rocky Linux updates: {rpmSummary}{kernel ? <> · Linux kernel <span className="mono">{kernel}</span></> : null}
                  <div className="wu-sub">{updating && rockyActive && task?.message ? task.message : rpmNames}
                    {kernel && !updating ? " · the new kernel runs after a restart, which you start" : ""}</div></span>
              </span>
              {updating && (rockyActive ? <span className="wu-progress" role="status" aria-live="polite">
                <span className="wu-progress-label">{phaseText}</span>
                <span className={cls("wu-bar", phase.pct !== null && "determinate")}>
                  <i style={phase.pct !== null ? { width: `${Math.max(2, phase.pct)}%` } : undefined} />
                </span>
              </span> : <span className="wu-pending">{(task?.progress ?? 0) >= 75 || restarting !== null ? "Installed" : "Pending install"}</span>)}
            </div>
          )}
        </div>
      )}

      {askReboot && (
        <Confirm title={`Restart ${data.hostname}?`} confirmLabel="Yes" cancelLabel="Cancel"
          message="The host restarts now to finish the LSX-VE update. Running virtual machines are shut down (stop action and order from Autostart) and containers are stopped; those with autostart start again. The web console is unavailable for a few minutes."
          onConfirm={reboot} onClose={() => setAskReboot(false)} />
      )}

      {data.enabled && data.channel && (
        <div className="wu-card wu-row">
          <Icon name="refresh" size={20} />
          <div className="wu-text"><b>Update channel</b>
            <div className="wu-sub">{!data.channel_selectable ? "This host uses its own update source, which has no channels."
              : data.channel === "beta" ? "Beta: new versions as soon as they are ready for testing, and every release."
              : data.beta_installed ? "Release: finished versions only. The installed beta stays until a newer release comes out."
              : "Release: finished versions only."}</div></div>
          <Pill label="Update channel" options={[["release", "Release"], ["beta", "Beta"]]} value={data.channel}
            disabled={!allowed || working || !data.channel_selectable}
            onChange={(c) => { if (c !== data.channel) c === "beta" ? setAskBeta(true) : setChannel(c); }} />
        </div>
      )}
      {askBeta && (
        <Confirm title="Get beta updates?" confirmLabel="Use beta" cancelLabel="Cancel"
          message={<>Beta versions are published for testing and can contain errors. Do not use them on a host you depend on.
            You can go back to Release at any time, but an installed beta stays until a newer release comes out.</>}
          onConfirm={() => setChannel("beta")} onClose={() => setAskBeta(false)} />
      )}

      <div className="wu-section">More information</div>
      <div className="wu-info">
      <div className="wu-card wu-row">
        <Icon name="info" size={20} />
        <div className="wu-text"><b>Installed release</b><div className="wu-sub">LSX-VE {data.version}, build <span className="mono">{data.build}</span>
          {data.beta_installed && <> <span className="badge">Beta</span></>}
          {data.last_install?.installed ? <> · updated {ts(data.last_install.installed)} from {data.last_install.previous}</> : null}</div>
          {data.current_notes && <ReleaseNotes notes={[data.current_notes]} title="What changed in this release" />}</div>
      </div>
      <div className="wu-card wu-row">
        <Icon name="globe" size={20} />
        <div className="wu-text"><b>Update source</b>
          <div className="wu-sub">{data.enabled ? <>GitHub, checked {data.schedule ?? "daily at 17:00"} (HTTPS, certificate verified): <span className="mono">{data.source}</span>{data.channel === "beta" ? <>, and its <span className="mono">beta</span> branch</> : null}</> :
            <>Switched off (<span className="mono">"update_url": "off"</span> in <span className="mono">/etc/lsxve/lsxve.conf</span>). Remove that line and restart lsxve-api to check GitHub every day at 17:00 again.</>}</div></div>
        <span className={cls("badge", data.enabled ? "green" : "")}>{data.enabled ? "On" : "Off"}</span>
      </div>
      <div className="wu-card wu-row">
        <Icon name="shield" size={20} />
        <div className="wu-text"><b>You decide when to install</b>
          <div className="wu-sub">The daily check only reports new updates. Installing them updates the LSX-VE software (backend, web console, services) and the Rocky Linux packages of LSX-VE, and restarts the management services; a new kernel waits for a restart you start.</div></div>
      </div>
      <button type="button" className="wu-card wu-row wu-link" onClick={() => setShowHistory(true)}>
        <Icon name="log" size={20} />
        <div className="wu-text"><b>View update history</b>
          <div className="wu-sub">LSX-VE releases and Rocky Linux updates installed on this host</div></div>
        <Icon name="right" size={16} />
      </button>
      </div>
      {showHistory && <UpdateHistory onClose={() => setShowHistory(false)} />}
    </div>
  );
}

interface ReleaseNote { version: string; build?: string | null; text: string }
interface HistoryEntry { id: string; kind: "lsxve" | "rpm" | "task"; title: string; time: number; ok: boolean;
  detail?: string; kernel?: string | null; error?: string | null; changes?: ReleaseNote[] }

/* Release notes (from CHANGELOG.md, carried in latest.json): one line per LSX-VE version. */
function ReleaseNotes({ notes, title, open }: { notes: ReleaseNote[]; title: string; open?: boolean }) {
  return (
    <details className="wu-notes" open={open}>
      <summary>{title}</summary>
      <ul>
        {notes.map((n) => (
          <li key={n.version}><b className="mono">{n.version}</b><span>{n.text}</span></li>
        ))}
      </ul>
    </details>
  );
}

function UpdateHistory({ onClose }: { onClose: () => void }) {
  const { data, error } = useAsync(() => api.get<HistoryEntry[]>("/api/v1/host/update/history"));
  const groups: [string, string, (e: HistoryEntry) => boolean][] = [
    ["LSX-VE updates", "refresh", (e) => e.kind === "lsxve"],
    ["Rocky Linux updates", "storage", (e) => e.kind === "rpm"],
    ["Earlier updates", "log", (e) => e.kind === "task"],
  ];
  return (
    <Modal title="Update history" icon="log" size="mid" onClose={onClose} footer={<Btn onClick={onClose}>Close</Btn>}>
      {error ? <ErrorBox error={error} /> : !data ? <Loading /> : data.length === 0 ? (
        <div className="empty-state small">No updates have been installed on this host yet.</div>
      ) : (
        <div className="wu-hist">
          {groups.map(([label, icon, match]) => {
            const rows = data.filter(match);
            if (!rows.length) return null;
            return (
              <section key={label}>
                <h4><Icon name={icon} size={16} /> {label} <span className="muted">({rows.length})</span></h4>
                <ul>
                  {rows.map((e) => (
                    <li key={`${e.id}-${e.kind}`}>
                      <div><b>{e.title}</b>{e.kernel ? <span className="muted"> · Linux kernel <span className="mono">{e.kernel}</span></span> : null}</div>
                      <div className={cls("small", e.ok ? "muted" : "wu-hist-fail")}>
                        {e.ok ? `Successfully installed on ${ts(e.time)}` : `Failed to install on ${ts(e.time)}${e.error ? ` — ${e.error}` : ""}`}
                      </div>
                      {e.detail && <div className="small muted wu-hist-detail">{e.detail}</div>}
                      {e.changes && e.changes.length > 0 && <ReleaseNotes notes={e.changes} title={e.changes.length === 1 ? "What changed" : `What changed (${e.changes.length} releases)`} />}
                    </li>
                  ))}
                </ul>
              </section>
            );
          })}
        </div>
      )}
    </Modal>
  );
}

const lines = (s: string) => s.split(/[\s,]+/).map((x) => x.trim()).filter(Boolean);

function System() {
  const { can } = useSession();
  const { data, error, reload } = useAsync(() => api.get("/api/v1/host/config"));
  const tz = useAsync(() => api.get<string[]>("/api/v1/host/timezones").catch(() => []));
  const { run, busy } = useAction();
  const [hostname, setHostname] = useState("");
  const [dns, setDns] = useState("");
  const [search, setSearch] = useState("");
  const [ntp, setNtp] = useState("");
  const [ntpOn, setNtpOn] = useState(true);
  const [zone, setZone] = useState("");
  useEffect(() => {
    if (!data) return;
    setHostname(data.hostname);
    setDns((data.dns?.servers ?? []).join(", "));
    setSearch((data.dns?.search ?? []).join(", "));
    setNtp((data.time?.ntp_servers ?? []).join(", "));
    setNtpOn(data.time?.ntp_enabled ?? true);
    setZone(data.time?.timezone ?? "");
  }, [data]);
  if (error) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return <Loading />;
  const ro = !can("host.config");
  return (
    <>
      {!data.agent && <div className="alert err"><Icon name="error" /><div>Host agent unavailable: {data.agent_error}. Configuration changes are not possible.</div></div>}
      {data.agent && Object.entries(data.errors ?? {}).map(([k, msg]) => <div key={k} className="alert warn"><Icon name="warn" /><div>Could not read {k} settings: {String(msg)}</div></div>)}
      <div className="grid c2">
        <Panel title="Identity" icon="host">
          <div className="form">
            <Field label="Host name" help="Fully qualified name recommended (e.g. lsx01.example.com). The TLS certificate is not regenerated automatically.">
              <input type="text" value={hostname} disabled={ro} onChange={(e) => setHostname(e.target.value)} />
            </Field>
            <div><Btn kind="primary" disabled={ro || busy || hostname === data.hostname} onClick={() => run(() => api.put("/api/v1/host/hostname", { hostname }), "Host name updated").then(reload)}>Save host name</Btn></div>
          </div>
        </Panel>
        <Panel title="DNS" icon="globe">
          <div className="form">
            <div className="small muted">Current resolvers: <span className="mono">{data.dns?.effective?.join(", ") || "none"}</span> ({data.dns?.mode === "static" ? "set by LSX-VE" : "from network connections / DHCP"})</div>
            <Field label="DNS servers" help="Comma separated IP addresses. Leave empty to use the servers provided by DHCP or the connection configuration.">
              <input type="text" value={dns} disabled={ro} onChange={(e) => setDns(e.target.value)} />
            </Field>
            <Field label="Search domains"><input type="text" value={search} disabled={ro} onChange={(e) => setSearch(e.target.value)} /></Field>
            <div><Btn kind="primary" disabled={ro || busy} onClick={() => run(() => api.put("/api/v1/host/dns", { servers: lines(dns), search: lines(search) }), "DNS updated").then(reload)}>Save DNS</Btn></div>
          </div>
        </Panel>
        <Panel title="Time & date" icon="clock">
          <div className="form">
            <div className="kv">
              <div>Host time</div><div>{data.time ? new Date(data.time.time * 1000).toUTCString() : "—"}</div>
              <div>Synchronized</div><div>{data.time?.ntp_synchronized ? <span className="status ok">Yes{data.time.reference ? ` (${data.time.reference})` : ""}</span> : <span className="status warning">No</span>}</div>
            </div>
            <Field label="Time zone">
              <select value={zone} disabled={ro} onChange={(e) => setZone(e.target.value)}>
                {!zone && <option value="">(unknown)</option>}
                {(tz.data && tz.data.length ? tz.data : zone ? [zone] : []).map((z) => <option key={z} value={z}>{z}</option>)}
              </select>
            </Field>
            <div><Btn kind="primary" disabled={ro || busy || !zone || zone === data.time?.timezone} onClick={() => run(() => api.put("/api/v1/host/timezone", { timezone: zone }), "Time zone updated").then(reload)}>Save time zone</Btn></div>
          </div>
        </Panel>
        <Panel title="NTP" icon="clock">
          <div className="form">
            <label className="check"><input type="checkbox" checked={ntpOn} disabled={ro} onChange={(e) => setNtpOn(e.target.checked)} /> Synchronize time with NTP servers</label>
            <Field label="NTP servers" help="Host names or IP addresses, comma separated.">
              <input type="text" value={ntp} disabled={ro} onChange={(e) => setNtp(e.target.value)} />
            </Field>
            <div><Btn kind="primary" disabled={ro || busy} onClick={() => run(() => api.put("/api/v1/host/ntp", { servers: lines(ntp), enabled: ntpOn }), "NTP configuration saved").then(reload)}>Save NTP</Btn></div>
            {(data.time?.ntp_sources ?? []).length > 0 && (
              <table className="dt">
                <thead><tr><th>Source</th><th>State</th><th>Stratum</th><th className="num">Offset</th></tr></thead>
                <tbody>{data.time.ntp_sources.map((s: any) => <tr key={s.address}><td className="mono">{s.address}</td><td>{s.state === "*" ? "selected" : s.state === "+" ? "candidate" : s.state}</td><td>{s.stratum}</td><td className="num mono">{s.offset}</td></tr>)}</tbody>
              </table>
            )}
          </div>
        </Panel>
      </div>
    </>
  );
}

function Services() {
  const { can } = useSession();
  const { data, error, reload } = useAsync(() => api.get<any[]>("/api/v1/host/services"));
  const { run, busy } = useAction();
  const [sel, setSel] = useState<string[]>([]);
  const cur = data?.find((s) => s.name === sel[0]);
  const act = (a: string) => cur && run(() => api.post(`/api/v1/host/services/${enc(cur.name)}/${a}`), `${cur.name}: ${a}`).then(reload);
  const allowed = (a: string) => !!cur && can("host.config") && cur.actions.includes(a) && !busy;
  return (
    <>
      <div className="toolbar">
        <Btn icon="play" disabled={!allowed("start") || cur?.active === "active"} onClick={() => act("start")}>Start</Btn>
        <Btn icon="stop" disabled={!allowed("stop") || cur?.active !== "active"} onClick={() => act("stop")}>Stop</Btn>
        <Btn icon="restart" disabled={!allowed("restart")} onClick={() => act("restart")}>Restart</Btn>
        <div className="sep" />
        <Btn icon="check" disabled={!allowed("enable") || cur?.enabled === "enabled"} onClick={() => act("enable")}>Start with host</Btn>
        <Btn icon="close" disabled={!allowed("disable") || cur?.enabled !== "enabled"} onClick={() => act("disable")}>Do not start with host</Btn>
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      <Panel flush>
        <DataTable rowKey={(r: any) => r.name} rows={(data ?? []).filter((s) => s.installed)} selected={sel} onSelect={setSel}
          cols={[
            { key: "name", label: "Service", sort: (r: any) => r.name, render: (r: any) => <span className="mono">{r.name}</span> },
            { key: "description", label: "Description" },
            { key: "active", label: "Status", render: (r: any) => <span className={`status ${r.active === "active" ? "running" : r.active === "failed" ? "error" : "shutoff"}`}>{r.active} ({r.sub})</span> },
            { key: "enabled", label: "Startup policy", render: (r: any) => r.enabled === "enabled" ? "Start with host" : r.enabled === "static" ? "Static / on demand" : r.enabled },
            { key: "actions", label: "Permitted actions", render: (r: any) => <span className="small muted">{r.actions.join(", ")}</span> },
          ]} />
      </Panel>
    </>
  );
}

function Security() {
  const { can } = useSession();
  const { data, error, reload } = useAsync(() => api.get("/api/v1/host/config"));
  const { run, busy } = useAction();
  const [prl, setPrl] = useState("prohibit-password");
  const [pw1, setPw1] = useState("");
  const [pw2, setPw2] = useState("");
  useEffect(() => data?.ssh && setPrl(data.ssh.permit_root_login), [data]);
  if (error) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return <Loading />;
  const ssh = data.ssh;
  const on = ssh?.service?.active === "active";
  return (
    <>
    <div className="grid c2">
      <Panel title="SSH" icon="ssh">
        <div className="form">
          <div className="kv">
            <div>Service</div><div>{ssh?.service ? <span className={`status ${on ? "running" : "shutoff"}`}>{on ? "Running" : "Stopped"}</span> : "—"}</div>
            <div>Start with host</div><div>{ssh?.service?.enabled === "enabled" ? "Yes" : "No"}</div>
          </div>
          <Field label="Root login over SSH">
            <select value={prl} disabled={!can("host.config")} onChange={(e) => setPrl(e.target.value)}>
              <option value="prohibit-password">Key-based only</option>
              <option value="yes">Allowed (password or key)</option>
              <option value="no">Not allowed</option>
            </select>
          </Field>
          <div className="btn-group">
            <Btn kind="primary" disabled={!can("host.config") || busy} onClick={() => run(() => api.put("/api/v1/host/ssh", { enabled: true, permit_root_login: prl }), "SSH enabled").then(reload)}>{on ? "Apply" : "Enable SSH"}</Btn>
            <Btn kind="outline" disabled={!can("host.config") || busy || !on} onClick={() => run(() => api.put("/api/v1/host/ssh", { enabled: false, permit_root_login: prl }), "SSH disabled").then(reload)}>Disable SSH</Btn>
          </div>
        </div>
      </Panel>
      <Panel title="Host root password" icon="key">
        <div className="form">
          <div className="small muted">The root account is used for the local console shell and SSH. It is independent of LSX-VE web users.</div>
          <Field label="New password"><input type="password" autoComplete="new-password" value={pw1} disabled={!can("security.manage")} onChange={(e) => setPw1(e.target.value)} /></Field>
          <Field label="Confirm" error={pw2 && pw1 !== pw2 ? "Passwords do not match" : null}><input type="password" autoComplete="new-password" value={pw2} disabled={!can("security.manage")} onChange={(e) => setPw2(e.target.value)} /></Field>
          <div><Btn kind="primary" disabled={!can("security.manage") || busy || !pw1 || pw1 !== pw2} onClick={() => run(() => api.put("/api/v1/host/root-password", { password: pw1 }), "Root password changed").then(() => { setPw1(""); setPw2(""); })}>Change root password</Btn></div>
        </div>
      </Panel>
    </div>
    <LockdownPanels />
    <ManagementPanel />
    </>
  );
}

function Firewall() {
  const { can } = useSession();
  const { data, error, reload } = useAsync(() => api.get("/api/v1/host/firewall"));
  const { run, busy } = useAction();
  const [svc, setSvc] = useState("");
  const [port, setPort] = useState("");
  if (error) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return <Loading />;
  if (!data.running) return <div className="alert warn"><Icon name="warn" /><div>The firewall service is not running.</div></div>;
  const change = (op: string, kind: string, value: string) => run(() => api.post("/api/v1/host/firewall", { op, kind, value }), `Firewall rule ${op === "add" ? "added" : "removed"}`).then(reload);
  const rows = [...data.services.map((s: string) => ({ kind: "service", value: s })), ...data.ports.map((p: string) => ({ kind: "port", value: p }))];
  const ro = !can("host.config");
  return (
    <>
      <div className="alert info"><Icon name="info" /><div>Incoming rules for zone <b>{data.zone}</b>. The LSX-VE management service (HTTPS) is protected and cannot be removed.</div></div>
      <div className="grid c2">
        <Panel title="Allowed incoming traffic" icon="fire" flush>
          <DataTable rowKey={(r: any) => r.kind + r.value} rows={rows}
            cols={[
              { key: "kind", label: "Type", render: (r: any) => <span className="badge">{r.kind}</span> },
              { key: "value", label: "Rule", render: (r: any) => <span className="mono">{r.value}</span> },
              { key: "x", label: "", render: (r: any) => data.protected.includes(r.value) ? <span className="badge blue">protected</span> :
                <Btn size="sm" kind="danger" icon="trash" disabled={ro || busy} onClick={() => change("remove", r.kind, r.value)}>Remove</Btn> },
            ]} />
        </Panel>
        <Panel title="Add rule" icon="plus">
          <div className="form">
            <Field label="Predefined service">
              <div className="row">
                <select value={svc} disabled={ro} onChange={(e) => setSvc(e.target.value)} style={{ flex: 1 }}>
                  <option value="">Select a service…</option>
                  {data.available_services.filter((s: string) => !data.services.includes(s)).map((s: string) => <option key={s} value={s}>{s}</option>)}
                </select>
                <Btn kind="primary" disabled={ro || !svc || busy} onClick={() => change("add", "service", svc).then(() => setSvc(""))}>Allow</Btn>
              </div>
            </Field>
            <Field label="Port" help="Format: 8080/tcp or 5000-5010/udp">
              <div className="row">
                <input type="text" value={port} disabled={ro} onChange={(e) => setPort(e.target.value)} placeholder="8080/tcp" style={{ flex: 1 }} />
                <Btn kind="primary" disabled={ro || !/^\d{1,5}(-\d{1,5})?\/(tcp|udp|sctp)$/.test(port) || busy} onClick={() => change("add", "port", port).then(() => setPort(""))}>Allow</Btn>
              </div>
            </Field>
          </div>
        </Panel>
      </div>
    </>
  );
}

function Certificate() {
  const { can } = useSession();
  const { data, error, reload } = useAsync(() => api.get("/api/v1/host/certificate"));
  const { run, busy } = useAction();
  const [imp, setImp] = useState(false);
  const [regen, setRegen] = useState(false);
  const [cert, setCert] = useState("");
  const [key, setKey] = useState("");
  if (error) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return <Loading />;
  return (
    <>
      <div className="toolbar">
        <Btn icon="upload" disabled={!can("host.config")} onClick={() => setImp(true)}>Import certificate</Btn>
        <Btn icon="refresh" disabled={!can("host.config")} onClick={() => setRegen(true)}>Regenerate self-signed</Btn>
      </div>
      <Panel title="Management interface certificate" icon="cert">
        {data.present === false ? <div className="muted">No certificate (TLS disabled on this listener).</div> : (
          <div className="kv">
            <div>Subject</div><div className="mono">{data.subject}</div>
            <div>Issuer</div><div className="mono">{data.issuer}{data.self_signed && <span className="badge amber" style={{ marginLeft: 8 }}>self-signed</span>}</div>
            <div>Valid from</div><div>{ts(data.not_before)}</div>
            <div>Valid until</div><div>{ts(data.not_after)} {data.expired && <span className="badge red">expired</span>}</div>
            <div>Subject alternative names</div><div className="mono">{(data.san ?? []).join(", ")}</div>
            <div>SHA-256 fingerprint</div><div className="mono small">{data.sha256_fingerprint}</div>
          </div>
        )}
      </Panel>
      {imp && (
        <Modal title="Import certificate" icon="cert" size="mid" onClose={() => setImp(false)}
          footer={<><Btn onClick={() => setImp(false)}>Cancel</Btn><Btn kind="primary" disabled={busy || !cert || !key}
            onClick={() => run(() => api.post("/api/v1/host/certificate", { certificate: cert, private_key: key }), "Certificate installed — reload the page to use it").then((r) => { if (r) { setImp(false); setKey(""); reload(); } })}>Import</Btn></>}>
          <div className="form">
            <div className="small muted">PEM format. Include intermediate certificates after the server certificate. The new certificate is applied to new connections immediately.</div>
            <Field label="Certificate (chain)"><textarea rows={8} value={cert} onChange={(e) => setCert(e.target.value)} placeholder="-----BEGIN CERTIFICATE-----" spellCheck={false} /></Field>
            <Field label="Private key"><textarea rows={6} value={key} onChange={(e) => setKey(e.target.value)} placeholder="-----BEGIN PRIVATE KEY-----" spellCheck={false} /></Field>
          </div>
        </Modal>
      )}
      {regen && <Confirm title="Regenerate self-signed certificate" message="A new self-signed certificate is created for the current host name and management addresses. Browsers will show a new certificate warning."
        confirmLabel="Regenerate" onClose={() => setRegen(false)} onConfirm={() => run(() => api.post("/api/v1/host/certificate/regenerate"), "Certificate regenerated").then(reload)} />}
    </>
  );
}

function Users() {
  const { user: me } = useSession();
  const { data, error, reload } = useAsync(() => api.get<any[]>("/api/v1/users"));
  const roles = useAsync(() => api.get("/api/v1/roles"));
  const { run } = useAction();
  const [sel, setSel] = useState<string[]>([]);
  const [edit, setEdit] = useState<any | null>(null);
  const [del, setDel] = useState<any | null>(null);
  const cur = data?.find((u) => String(u.id) === sel[0]);
  return (
    <>
      <div className="toolbar">
        <Btn icon="plus" onClick={() => setEdit({})}>Add user</Btn>
        <Btn icon="edit" disabled={!cur} onClick={() => setEdit(cur)}>Edit</Btn>
        <Btn icon="trash" kind="danger" disabled={!cur || cur.id === me.id} onClick={() => setDel(cur)}>Remove</Btn>
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} />
      <Panel flush>
        <DataTable rowKey={(r: any) => String(r.id)} rows={data ?? []} selected={sel} onSelect={setSel} onOpen={(r) => setEdit(r)}
          cols={[
            { key: "username", label: "User name", sort: (r: any) => r.username, render: (r: any) => <b>{r.username}</b> },
            { key: "full_name", label: "Description" },
            { key: "role", label: "Role", render: (r: any) => <span className="badge blue">{r.role}</span> },
            { key: "enabled", label: "Status", render: (r: any) => <span className={`status ${r.enabled ? "ok" : "shutoff"}`}>{r.enabled ? "Enabled" : "Disabled"}</span> },
            { key: "must_change_password", label: "Password", render: (r: any) => r.must_change_password ? <span className="badge amber">change required</span> : "OK" },
            { key: "last_login", label: "Last login", render: (r: any) => ago(r.last_login) },
          ]} />
      </Panel>
      {edit && <UserDialog user={edit} roles={roles.data?.roles ?? []} onClose={() => setEdit(null)} onSaved={reload} />}
      {del && <Confirm danger title={`Remove user ${del.username}`} message="The account and its sessions are removed. This cannot be undone." confirmLabel="Remove"
        onClose={() => setDel(null)} onConfirm={() => run(() => api.del(`/api/v1/users/${del.id}`), "User removed").then(() => { setSel([]); reload(); })} />}
    </>
  );
}

function UserDialog({ user, roles, onClose, onSaved }: { user: any; roles: any[]; onClose: () => void; onSaved: () => void }) {
  const isNew = !user.id;
  const [username, setUsername] = useState(user.username ?? "");
  const [full, setFull] = useState(user.full_name ?? "");
  const [role, setRole] = useState(user.role ?? "ReadOnly");
  const [enabled, setEnabled] = useState(user.enabled ?? true);
  const [pw, setPw] = useState("");
  const [mustChange, setMustChange] = useState(true);
  const { run, busy } = useAction();
  const save = async () => {
    const body: any = isNew ? { username, full_name: full, role, password: pw, must_change_password: mustChange }
      : { full_name: full, role, enabled, ...(pw ? { password: pw, must_change_password: mustChange } : {}) };
    const r = await run(() => (isNew ? api.post("/api/v1/users", body) : api.patch(`/api/v1/users/${user.id}`, body)), isNew ? "User created" : "User updated");
    if (r) { onSaved(); onClose(); }
  };
  return (
    <Modal title={isNew ? "Add user" : `Edit user ${user.username}`} icon="user" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || (isNew && (!username || !pw))} onClick={save}>{isNew ? "Add" : "Save"}</Btn></>}>
      <div className="form">
        <Field label="User name" help="Lowercase letters, digits, '.', '_' or '-'"><input type="text" value={username} disabled={!isNew} onChange={(e) => setUsername(e.target.value)} /></Field>
        <Field label="Description"><input type="text" value={full} onChange={(e) => setFull(e.target.value)} /></Field>
        <Field label="Role">
          <select value={role} onChange={(e) => setRole(e.target.value)}>{roles.map((r) => <option key={r.name} value={r.name}>{r.name} — {r.description}</option>)}</select>
        </Field>
        <Field label={isNew ? "Password" : "Reset password (optional)"} help="At least 8 characters with 3 of: lowercase, uppercase, digit, symbol.">
          <input type="password" autoComplete="new-password" value={pw} onChange={(e) => setPw(e.target.value)} />
        </Field>
        {(isNew || pw) && <label className="check"><input type="checkbox" checked={mustChange} onChange={(e) => setMustChange(e.target.checked)} /> Require password change at next login</label>}
        {!isNew && <label className="check"><input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} /> Account enabled</label>}
      </div>
    </Modal>
  );
}

function Roles() {
  const { data, error, reload } = useAsync(() => api.get("/api/v1/roles"));
  const { run } = useAction();
  const [sel, setSel] = useState<string[]>([]);
  const [edit, setEdit] = useState<any | null>(null);
  const [del, setDel] = useState<any | null>(null);
  if (error) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return <Loading />;
  const cur = data.roles.find((r: any) => r.name === sel[0]);
  return (
    <>
      <div className="toolbar">
        <Btn icon="plus" onClick={() => setEdit({ permissions: [] })}>Add role</Btn>
        <Btn icon="edit" disabled={!cur || cur.builtin} onClick={() => setEdit(cur)}>Edit</Btn>
        <Btn icon="clone" disabled={!cur} onClick={() => setEdit({ ...cur, name: `${cur.name}-copy`, builtin: false, _copy: true })}>Duplicate</Btn>
        <Btn icon="trash" kind="danger" disabled={!cur || cur.builtin || cur.users > 0} onClick={() => setDel(cur)}>Remove</Btn>
      </div>
      <Panel flush>
        <DataTable rowKey={(r: any) => r.name} rows={data.roles} selected={sel} onSelect={setSel}
          cols={[
            { key: "name", label: "Role", render: (r: any) => <><b>{r.name}</b> {r.builtin && <span className="badge">built-in</span>}</> },
            { key: "description", label: "Description" },
            { key: "users", label: "Users", num: true },
            { key: "permissions", label: "Permissions", render: (r: any) => <span className="small muted">{r.permissions.length} of {Object.keys(data.permissions).length}</span> },
          ]} />
      </Panel>
      {edit && <RoleDialog role={edit} all={data.permissions} onClose={() => setEdit(null)} onSaved={reload} />}
      {del && <Confirm danger title={`Remove role ${del.name}`} message="The role definition is deleted." confirmLabel="Remove" onClose={() => setDel(null)}
        onConfirm={() => run(() => api.del(`/api/v1/roles/${enc(del.name)}`), "Role removed").then(reload)} />}
    </>
  );
}

function RoleDialog({ role, all, onClose, onSaved }: { role: any; all: Record<string, string>; onClose: () => void; onSaved: () => void }) {
  const isNew = !role.name || role._copy;
  const [name, setName] = useState(role.name ?? "");
  const [desc, setDesc] = useState(role.description ?? "");
  const [perms, setPerms] = useState<string[]>(role.permissions ?? []);
  const { run, busy } = useAction();
  const save = async () => {
    const body = { name, description: desc, permissions: perms };
    const r = await run(() => (isNew ? api.post("/api/v1/roles", body) : api.put(`/api/v1/roles/${enc(role.name)}`, body)), "Role saved");
    if (r) { onSaved(); onClose(); }
  };
  return (
    <Modal title={isNew ? "Add role" : `Edit role ${role.name}`} icon="shield" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || !name} onClick={save}>Save</Btn></>}>
      <div className="form">
        <div className="row">
          <Field label="Name"><input type="text" value={name} disabled={!isNew} onChange={(e) => setName(e.target.value)} /></Field>
          <Field label="Description"><input type="text" value={desc} onChange={(e) => setDesc(e.target.value)} /></Field>
        </div>
        <Field label="Privileges">
          <div style={{ display: "grid", gap: 6 }}>
            {Object.entries(all).map(([p, d]) => (
              <label key={p} className="check"><input type="checkbox" checked={perms.includes(p)} onChange={(e) => setPerms(e.target.checked ? [...perms, p] : perms.filter((x) => x !== p))} />
                <span className="mono" style={{ minWidth: 130 }}>{p}</span><span className="muted small">{d}</span></label>
            ))}
          </div>
        </Field>
      </div>
    </Modal>
  );
}
