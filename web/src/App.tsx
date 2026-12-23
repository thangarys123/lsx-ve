// SPDX-License-Identifier: GPL-2.0-only
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { NavLink, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { AlarmBadge, MaintenanceBanner, ManagedBanner, useHostState } from "./pages/HostAdmin";
import { api, setCsrf, setUnauthorizedHandler } from "./api";
import { Icon, Logo } from "./icons";
import { live, useLive, useLiveEvent } from "./live";
import { Session, SessionCtx, User, useSession } from "./session";
import { Btn, Dropdown, Field, Modal, TaskState, useToast } from "./ui";
import { cls, ts } from "./util";
import { Login } from "./pages/Login";
import { HostSummary } from "./pages/HostSummary";
import { HostMonitor } from "./pages/HostMonitor";
import { HostManage } from "./pages/HostManage";
import { VMList } from "./pages/VMList";
import { VMDetail } from "./pages/VMDetail";
import { StoragePage } from "./pages/Storage";
import { NetworkingPage } from "./pages/Networking";
import { ConsolePage } from "./pages/Console";
import { CTConsolePage } from "./pages/CTConsole";
import { ContainerDetail, ContainerList } from "./pages/Containers";
import { DockerDetail, DockerPage } from "./pages/Docker";

export function App() {
  const [state, setState] = useState<"loading" | "anon" | "auth">("loading");
  const [sess, setSess] = useState<{ user: User; csrf: string; version: string; build: string; idle_timeout: number } | null>(null);
  const [hostname, setHostname] = useState("");
  const nav = useNavigate();

  const loadSession = useCallback(async () => {
    try {
      const s = await api.get("/api/v1/auth/session");
      setCsrf(s.csrf);
      setSess(s);
      setState("auth");
    } catch {
      setState("anon");
    }
  }, []);

  useEffect(() => {
    api.get("/api/v1/public/info").then((i) => setHostname(i.hostname)).catch(() => {});
    setUnauthorizedHandler(() => {
      live.stop();
      setSess(null);
      setState("anon");
    });
    loadSession();
  }, [loadSession]);

  const logout = useCallback(async () => {
    try {
      await api.post("/api/v1/auth/logout");
    } catch {
      /* already gone */
    }
    live.stop();
    setSess(null);
    setState("anon");
    nav("/");
  }, [nav]);

  const session: Session | null = useMemo(() => sess && {
    ...sess,
    hostname,
    logout,
    can: (p: string) => sess.user.permissions.includes(p),
  }, [sess, hostname, logout]);

  if (state === "loading") return <div className="login-bg" />;
  if (state === "anon" || !session) return <Login hostname={hostname} onLogin={loadSession} />;
  if (session.user.must_change_password)
    return <SessionCtx.Provider value={session}><ForcedPassword onDone={loadSession} /></SessionCtx.Provider>;
  return (
    <SessionCtx.Provider value={session}>
      <Routes>
        <Route path="/console/:uuid" element={<ConsolePage />} />
        <Route path="/ct-console/:name" element={<CTConsolePage />} />
        <Route path="/docker-console/:name" element={<CTConsolePage docker />} />
        <Route path="*" element={<Shell />} />
      </Routes>
    </SessionCtx.Provider>
  );
}

function useIdleLogout(seconds: number, logout: () => void) {
  useEffect(() => {
    let last = Date.now();
    const bump = () => (last = Date.now());
    const evs = ["mousemove", "keydown", "mousedown", "wheel", "touchstart"];
    evs.forEach((e) => window.addEventListener(e, bump, { passive: true }));
    const t = setInterval(() => {
      if (Date.now() - last > seconds * 1000) logout();
    }, 15000);
    return () => {
      clearInterval(t);
      evs.forEach((e) => window.removeEventListener(e, bump));
    };
  }, [seconds, logout]);
}

function Shell() {
  const { user, hostname, logout, can, version, build, idle_timeout } = useSession();
  const update = useUpdateStatus(can("host.view"));
  const { connected, vmVersion, ctVersion } = useLive();
  const [vms, setVms] = useState<any[]>([]);
  const [cts, setCts] = useState<any[]>([]);
  const [ctOpen, setCtOpen] = useState(true);
  const [dockers, setDockers] = useState<any[]>([]);
  const [dockerOpen, setDockerOpen] = useState(true);
  const [pools, setPools] = useState<number | null>(null);
  const [nets, setNets] = useState<number | null>(null);
  const [vmOpen, setVmOpen] = useState(true);
  const [navW, setNavW] = useState(() => stored("lsxve.navWidth", NAV_DEFAULT, NAV_MIN, NAV_MAX));
  const startNavDrag = (e: React.PointerEvent) => dragSize(e, "x", navW, NAV_MIN, NAV_MAX, (w) => {
    setNavW(w); save("lsxve.navWidth", w);
  });
  const [pw, setPw] = useState(false);
  const toast = useToast();
  const loc = useLocation();
  const navigate = useNavigate();
  const { alarms, maint } = useHostState();
  useIdleLogout(idle_timeout, logout);

  useEffect(() => {
    live.start();
    Promise.all([
      can("host.view") ? api.get("/api/v1/host/metrics") : Promise.resolve({ samples: [] }),
      can("host.view") ? api.get("/api/v1/tasks?limit=50") : Promise.resolve([]),
    ]).then(([m, t]) => live.seed(m.samples, t)).catch(() => {});
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (can("vm.view")) api.get("/api/v1/vms").then(setVms).catch(() => setVms([]));
  }, [vmVersion]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!can("ct.view")) return;
    api.get("/api/v1/containers").then(setCts).catch(() => setCts([]));
    api.get("/api/v1/docker/containers").then(setDockers).catch(() => setDockers([]));
  }, [ctVersion]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (can("storage.view")) api.get("/api/v1/storage/datastores").then((p) => setPools(p.length)).catch(() => setPools(null));
    if (can("network.view")) api.get("/api/v1/network/virtual").then((n) => setNets(n.length)).catch(() => setNets(null));
  }, [loc.pathname]); // eslint-disable-line react-hooks/exhaustive-deps

  useLiveEvent((type, data) => {
    if (type === "task" && (data.state === "success" || data.state === "error") && data.username === user.username) {
      toast({ kind: data.state === "success" ? "success" : "error", title: data.description, detail: data.message });
    }
  }, [user.username]);

  return (
    <div className="shell" style={{ "--nav-w": `${navW}px` } as React.CSSProperties}>
      <header className="topbar">
        <div className="brand">
          <Logo />
          <span className="name">LSX-VE</span>
          <span className="sub">Host Client</span>
        </div>
        <div className="host-chip tb-host" title={hostname}>
          <Icon name="host" size={14} />
          <span className="mono tb-ellipsis">{hostname}</span>
        </div>
        {maint && <div className="host-chip" title="The host is in maintenance mode"><Icon name="manage" size={14} style={{ color: "var(--warn)" }} /> <span className="tb-word">Maintenance mode</span></div>}
        <div className="spacer" />
        <AlarmBadge alarms={alarms} onClick={() => navigate("/host/monitor?tab=alarms")} />
        {!connected && <div className="host-chip" title="Live updates disconnected — reconnecting">
          <span className="conn-dot off" /> <span className="tb-word">Reconnecting</span>
        </div>}
        <div className="host-chip edition-chip" title="This is a public development test build, not a stable release">Public Development Test Build</div>
        <div className="host-chip version-chip" title={`LSX-VE ${version}, build ${build}`}>
          <span>LSX-VE <b>{version}</b></span>
          <span className="muted mono tb-build">build {build}</span>
        </div>
        {update?.available && update.latest && (
          <button className="update-chip" title={`LSX-VE ${update.latest.version} (build ${update.latest.build}) is available`}
            onClick={() => navigate("/host/manage?tab=update")}>
            <Icon name="refresh" size={13} /> <span className="tb-word">Update {update.latest.version}</span>
          </button>
        )}
        <Dropdown align="right" label={<><Icon name="user" size={14} /> <span className="tb-ellipsis tb-user">{user.username}</span> <span className="muted small tb-role">({user.role})</span></>}
          items={[
            { label: "Change password", icon: "key", onClick: () => setPw(true) },
            "sep",
            { label: `${user.username} (${user.role})`, icon: "user", onClick: () => {}, disabled: true },
            { label: `LSX-VE ${version} (build ${build})`, icon: "info", onClick: () => {}, disabled: true },
            { label: "Log out", icon: "logout", onClick: logout },
          ]} />
      </header>
      <nav className="nav" aria-label="Navigator">
        <div className="section">Navigator</div>
        <NavLink end to="/" className={({ isActive }) => cls("item", isActive && "active")}>
          <Icon name="host" /> <span className="label">Host</span>
        </NavLink>
        {can("host.view") && <NavLink to="/host/monitor" className={({ isActive }) => cls("item sub", isActive && "active")}>
          <Icon name="monitor" size={14} /> <span className="label">Monitor</span>
        </NavLink>}
        {can("host.view") && <NavLink to="/host/manage" className={({ isActive }) => cls("item sub", isActive && "active")}>
          <Icon name="manage" size={14} /> <span className="label">Manage</span>
        </NavLink>}
        {can("vm.view") && <>
          <NavLink end to="/vms" className={({ isActive }) => cls("item", isActive && "active")}>
            <span className="twisty" onClick={(e) => { e.preventDefault(); setVmOpen(!vmOpen); }}>
              <Icon name={vmOpen ? "down" : "right"} size={11} />
            </span>
            <Icon name="vms" /> <span className="label">Virtual Machines</span>
            <span className="count">{vms.length}</span>
          </NavLink>
          {vmOpen && vms.map((v) => (
            <NavLink key={v.uuid} to={`/vms/${v.uuid}`} className={({ isActive }) => cls("item sub2", isActive && "active")} title={v.name}>
              <Icon name={v.template ? "template" : "vm"} size={13}
                style={{ color: v.state === "running" ? "var(--ok)" : v.state === "paused" ? "var(--paused)" : "var(--muted)" }} />
              <span className="label" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{v.name}</span>
            </NavLink>
          ))}
        </>}
        {can("ct.view") && <>
          <NavLink end to="/containers" className={({ isActive }) => cls("item", isActive && "active")}>
            <span className="twisty" onClick={(e) => { e.preventDefault(); setCtOpen(!ctOpen); }}>
              <Icon name={ctOpen ? "down" : "right"} size={11} />
            </span>
            <Icon name="containers" /> <span className="label">LXC Containers</span>
            <span className="count">{cts.length}</span>
          </NavLink>
          {ctOpen && cts.map((c) => (
            <NavLink key={c.name} to={`/containers/${encodeURIComponent(c.name)}`} className={({ isActive }) => cls("item sub2", isActive && "active")} title={c.name}>
              <Icon name="container" size={13}
                style={{ color: c.state === "running" ? "var(--ok)" : c.state === "frozen" ? "var(--paused)" : "var(--muted)" }} />
              <span className="label" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{c.name}</span>
            </NavLink>
          ))}
          <NavLink end to="/docker" className={({ isActive }) => cls("item", isActive && "active")}>
            <span className="twisty" onClick={(e) => { e.preventDefault(); setDockerOpen(!dockerOpen); }}>
              <Icon name={dockerOpen ? "down" : "right"} size={11} />
            </span>
            <Icon name="docker" /> <span className="label">Docker Containers</span>
            <span className="count">{dockers.length}</span>
          </NavLink>
          {dockerOpen && dockers.map((c) => (
            <NavLink key={c.name} to={`/docker/${encodeURIComponent(c.name)}`} className={({ isActive }) => cls("item sub2", isActive && "active")} title={c.name}>
              <Icon name="docker" size={13}
                style={{ color: c.state === "running" ? "var(--ok)" : c.state === "paused" ? "var(--paused)" : "var(--muted)" }} />
              <span className="label" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{c.name}</span>
            </NavLink>
          ))}
        </>}
        {can("storage.view") && <NavLink to="/storage" className={({ isActive }) => cls("item", isActive && "active")}>
          <Icon name="storage" /> <span className="label">Storage</span>
          {pools !== null && <span className="count">{pools}</span>}
        </NavLink>}
        {can("network.view") && <NavLink to="/networking" className={({ isActive }) => cls("item", isActive && "active")}>
          <Icon name="network" /> <span className="label">Networking</span>
          {nets !== null && <span className="count">{nets}</span>}
        </NavLink>}
      </nav>
      <div className="splitter-v" role="separator" aria-orientation="vertical" aria-label="Resize the Navigator"
        title="Drag to resize the Navigator, double-click to reset" onPointerDown={startNavDrag}
        onDoubleClick={() => { setNavW(NAV_DEFAULT); save("lsxve.navWidth", NAV_DEFAULT); }} />
      <main className="main">
        <MaintenanceBanner on={maint} />
        <ManagedBanner />
        <Routes>
          <Route path="/" element={<HostSummary />} />
          <Route path="/host/monitor" element={<HostMonitor />} />
          <Route path="/host/manage" element={<HostManage />} />
          <Route path="/vms" element={<VMList />} />
          <Route path="/vms/:uuid" element={<VMDetail />} />
          <Route path="/containers" element={<ContainerList />} />
          <Route path="/containers/:name" element={<ContainerDetail />} />
          <Route path="/docker" element={<DockerPage />} />
          <Route path="/docker/:name" element={<DockerDetail />} />
          <Route path="/storage" element={<StoragePage />} />
          <Route path="/networking" element={<NetworkingPage />} />
          <Route path="*" element={<div className="page"><div className="empty-state"><h3>Page not found</h3></div></div>} />
        </Routes>
      </main>
      {can("host.view") && <TasksPane />}
      {pw && <ChangePassword onClose={() => setPw(false)} />}
    </div>
  );
}

/* ---- resizable Navigator and Recent tasks (sizes are kept per browser) ---- */
const NAV_DEFAULT = 248, NAV_MIN = 160, NAV_MAX = 560;
const TASKS_DEFAULT = 190, TASKS_MIN = 60, TASKS_COLLAPSE = 36;

function stored(key: string, def: number, min: number, max: number): number {
  try {
    const n = Number(localStorage.getItem(key));
    return Number.isFinite(n) && n > 0 ? Math.min(max, Math.max(min, n)) : def;
  } catch { return def; }
}
function save(key: string, v: number | string) {
  try { localStorage.setItem(key, String(v)); } catch { /* private mode: not kept */ }
}

/** Drag the edge of a panel. axis "x": size grows to the right; "y": size grows upwards. */
function dragSize(e: React.PointerEvent, axis: "x" | "y", start: number, min: number, max: number,
                  onSize: (n: number) => void, onBelowMin?: () => void) {
  if (e.button !== 0) return;
  e.preventDefault();
  const el = e.currentTarget as HTMLElement;
  el.setPointerCapture(e.pointerId);
  const origin = axis === "x" ? e.clientX : e.clientY;
  document.body.classList.add(axis === "x" ? "resizing-x" : "resizing-y");
  const move = (ev: PointerEvent) => {
    const d = axis === "x" ? ev.clientX - origin : origin - ev.clientY;
    const raw = start + d;
    if (onBelowMin && raw < TASKS_COLLAPSE) { onBelowMin(); return; }
    onSize(Math.round(Math.min(max, Math.max(min, raw))));
  };
  const up = () => {
    el.removeEventListener("pointermove", move);
    el.removeEventListener("pointerup", up);
    el.removeEventListener("pointercancel", up);
    document.body.classList.remove("resizing-x", "resizing-y");
  };
  el.addEventListener("pointermove", move);
  el.addEventListener("pointerup", up);
  el.addEventListener("pointercancel", up);
}

/* ---- update check: shows "Update x.y.z" next to the version when the host reports a newer release ---- */
export interface UpdateStatus {
  version: string; build: string; enabled: boolean; checked: number | null; available: boolean;
  /** "beta" also offers the versions published for testing; unset: a release without update channels */
  channel?: "release" | "beta"; channel_selectable?: boolean; beta_installed?: boolean;
  latest: { version: string; build: string; channel?: "release" | "beta"; released?: string | null; url?: string | null; notes?: string | null;
            package?: { url: string; sha256: string; size: number; file: string } | null } | null;
  error: string | null; message?: string; source?: string | null; installable?: boolean; repo?: string;
  schedule?: string; next_check?: number | null; reboot_pending?: boolean; reboot_reasons?: string[]; hostname?: string;
  lsxve_available?: boolean;
  changes?: { version: string; build?: string | null; text: string }[];
  current_notes?: { version: string; build?: string | null; text: string } | null;
  rpm_updates?: { count: number; updates?: number; missing?: string[]; kernel: string | null; error?: string | null;
                  pending: { name: string; arch: string; evr: string; installed: string }[] };
  last_install?: { version: string; build: string; previous: string; previous_build: string; installed: number;
                  reboot_required?: boolean; reboot_reasons?: string[] } | null;
  last_failed?: { time: number; error: string; title: string } | null;
}
function useUpdateStatus(allowed: boolean): UpdateStatus | null {
  const [st, setSt] = useState<UpdateStatus | null>(null);
  useEffect(() => {
    if (!allowed) return;
    const load = () => api.get<UpdateStatus>("/api/v1/host/update").then(setSt).catch(() => {});
    load();
    const t = window.setInterval(load, 30 * 60 * 1000);
    return () => window.clearInterval(t);
  }, [allowed]);
  return st;
}

/** Mouse wheel in a short table scrolls by whole rows: the browser's ~100 px per notch would jump
 *  4-6 task rows in a small Recent tasks pane. One notch moves 1 row when only a few rows are visible,
 *  up to 3 in a tall pane. Touchpads (small pixel deltas) keep their native smooth scrolling. */
function useRowWheel(enabled: boolean) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el || !enabled) return;
    const onWheel = (e: WheelEvent) => {
      if (e.ctrlKey || e.shiftKey || el.scrollHeight <= el.clientHeight) return;
      const notches = e.deltaMode === 1 ? e.deltaY / 3 : e.deltaMode === 2 ? e.deltaY * 3 : Math.abs(e.deltaY) >= 50 ? e.deltaY / 100 : 0;
      if (!notches) return;                       // touchpad: leave it to the browser
      const row = el.querySelector("tbody tr") as HTMLElement | null;
      const rowH = row?.offsetHeight || 28;
      const headH = (el.querySelector("thead") as HTMLElement | null)?.offsetHeight ?? 0;
      const perNotch = Math.max(1, Math.min(3, Math.floor((el.clientHeight - headH) / rowH / 3)));
      e.preventDefault();
      const steps = Math.sign(notches) * Math.max(1, Math.round(Math.abs(notches)));
      const cur = Math.round(el.scrollTop / rowH);
      el.scrollTop = (cur + steps * perNotch) * rowH;
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [enabled]);
  return ref;
}

function TasksPane() {
  const { tasks } = useLive();
  const [open, setOpenRaw] = useState(() => { try { return localStorage.getItem("lsxve.tasksOpen") !== "0"; } catch { return true; } });
  const setOpen = (o: boolean) => { setOpenRaw(o); save("lsxve.tasksOpen", o ? "1" : "0"); };
  const maxH = () => Math.max(TASKS_MIN, Math.round(window.innerHeight * 0.7));
  const [h, setH] = useState(() => stored("lsxve.tasksHeight", TASKS_DEFAULT, TASKS_MIN, 2000));
  const startDrag = (e: React.PointerEvent) => {
    dragSize(e, "y", open ? h : 0, TASKS_MIN, maxH(), (n) => { if (!open) setOpen(true); setH(n); save("lsxve.tasksHeight", n); },
      () => setOpen(false));
  };
  const wheelRef = useRowWheel(open);
  const active = tasks.filter((t) => t.state === "running" || t.state === "queued").length;
  const failed = tasks.filter((t) => t.state === "error" && t.finished && Date.now() / 1000 - t.finished < 3600).length;
  return (
    <div className="tasks-pane">
      <div className="splitter-h" role="separator" aria-orientation="horizontal" aria-label="Resize Recent tasks"
        title="Drag to resize Recent tasks, drag down to hide them, double-click to reset" onPointerDown={startDrag}
        onDoubleClick={() => { setOpen(true); setH(TASKS_DEFAULT); save("lsxve.tasksHeight", TASKS_DEFAULT); }} />
      <div className="th" onClick={() => setOpen(!open)}>
        <Icon name={open ? "down" : "right"} size={12} />
        <b>Recent tasks</b>
        {active > 0 && <span className="badge blue">{active} running</span>}
        {failed > 0 && <span className="badge red">{failed} failed (last hour)</span>}
      </div>
      {open && (
        <div className="body" ref={wheelRef} style={{ height: Math.min(h, maxH()) }}>
          <table className="dt">
            <thead>
              <tr><th>Task</th><th className="tk-target">Target</th><th className="tk-opt">Initiator</th><th className="tk-opt">Queued</th><th className="tk-opt">Started</th><th>Result</th><th className="tk-done">Completed</th></tr>
            </thead>
            <tbody>
              {tasks.length === 0 && <tr><td className="empty" colSpan={7}>No recent tasks</td></tr>}
              {tasks.slice(0, 30).map((t) => (
                <tr key={t.id}>
                  <td className="tk-desc">{t.description}<div className="tk-sub small muted">{t.target_name || "—"} · {ts(t.finished ?? t.started ?? t.created)}</div></td>
                  <td className="tk-target">{t.target_name || "—"}</td>
                  <td className="tk-opt">{t.username}</td>
                  <td className="nowrap tk-opt">{ts(t.created)}</td>
                  <td className="nowrap tk-opt">{ts(t.started)}</td>
                  <td>
                    {t.state === "running" ? (
                      <span className="row" style={{ gap: 8 }}>
                        <span className="progress"><i style={{ width: `${t.progress}%` }} /></span>
                        <span className="small muted">{t.progress}% {t.message}</span>
                      </span>
                    ) : (
                      <span title={t.message}><TaskState state={t.state} /> <span className="small muted">{t.state === "error" ? t.message : ""}</span></span>
                    )}
                  </td>
                  <td className="nowrap tk-done">{ts(t.finished)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export function ChangePassword({ onClose, forced }: { onClose: () => void; forced?: boolean }) {
  const [cur, setCur] = useState("");
  const [n1, setN1] = useState("");
  const [n2, setN2] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const submit = async () => {
    if (n1 !== n2) return setErr("The new passwords do not match");
    setBusy(true);
    try {
      await api.post("/api/v1/auth/password", { current_password: cur, new_password: n1 });
      toast({ kind: "success", title: "Password changed" });
      onClose();
    } catch (e: any) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal title={forced ? "Password change required" : "Change password"} icon="key" onClose={forced ? () => {} : onClose}
      footer={<>{!forced && <Btn onClick={onClose}>Cancel</Btn>}<Btn kind="primary" disabled={busy || !cur || !n1} onClick={submit}>Change password</Btn></>}>
      <form className="form" onSubmit={(e) => { e.preventDefault(); submit(); }}>
        {forced && <div className="alert warn"><Icon name="warn" /><div>You must choose a new password before continuing.</div></div>}
        <Field label="Current password"><input type="password" autoComplete="current-password" value={cur} onChange={(e) => setCur(e.target.value)} /></Field>
        <Field label="New password" help="At least 8 characters with 3 of: lowercase, uppercase, digit, symbol.">
          <input type="password" autoComplete="new-password" value={n1} onChange={(e) => setN1(e.target.value)} />
        </Field>
        <Field label="Confirm new password" error={err}><input type="password" autoComplete="new-password" value={n2} onChange={(e) => setN2(e.target.value)} /></Field>
        <button type="submit" hidden />
      </form>
    </Modal>
  );
}

function ForcedPassword({ onDone }: { onDone: () => void }) {
  return <div className="login-bg"><ChangePassword forced onClose={onDone} /></div>;
}

