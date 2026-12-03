// SPDX-License-Identifier: GPL-2.0-only
import { useState } from "react";
import { api, setCsrf } from "../api";
import { Icon, Logo } from "../icons";

const DOCS_URL = "https://lsxve.foghost-liberec.eu/docs/";

/* Pointy-top hexagon of radius r around cx, cy. */
const hex = (cx: number, cy: number, r: number) =>
  [0, 1, 2, 3, 4, 5].map((k) => {
    const a = (Math.PI / 3) * k - Math.PI / 2;
    return `${(cx + r * Math.cos(a)).toFixed(1)},${(cy + r * Math.sin(a)).toFixed(1)}`;
  }).join(" ");

/* Decorative honeycomb in the top-left corner: translucent cells that thin out away from the corner. */
const R = 30, W = Math.sqrt(3) * R, COLORS = ["#3d8bfd", "#56b4f9", "#2a6fdb", "#0a111d"];
const CELLS = (() => {
  const out: { p: string; c: string; o: number; line: boolean }[] = [];
  for (let row = 0; row < 9; row++)
    for (let col = 0; col < 10; col++) {
      const cx = col * W + (row % 2 ? W / 2 : 0), cy = row * 1.5 * R;
      const fade = 1 - Math.hypot(cx / 520, cy / 340) * 1.15;            // 1 at the corner, <0 far out
      const h = (row * 7 + col * 13 + row * col) % 11;                       // fixed pseudo-random pick
      if (fade <= 0 || h === 3 || h === 8) continue;                         // leave some cells open
      out.push({ p: hex(cx, cy, R - 2), c: COLORS[h % 4], o: +(fade * (h % 3 === 0 ? 0.42 : 0.16)).toFixed(3), line: h === 5 || h === 10 });
    }
  return out;
})();
function Facets() {
  return (
    <svg className="hl-facets" viewBox="0 0 520 360" preserveAspectRatio="xMinYMin meet" aria-hidden="true">
      {CELLS.map((x, i) => x.line
        ? <polygon key={i} points={x.p} fill="none" stroke="#56b4f9" strokeOpacity={x.o * 2.2} strokeWidth="1.2" />
        : <polygon key={i} points={x.p} fill={x.c} fillOpacity={x.o} />)}
    </svg>
  );
}

export function Login({ hostname, onLogin }: { hostname: string; onLogin: () => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const r = await api.post("/api/v1/auth/login", { username, password });
      setCsrf(r.csrf);
      setPassword("");
      onLogin();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="hl">
      <Facets />
      <div className="hl-mark">
        <Logo size={44} />
        <span>LSX-VE</span>
      </div>
      <main className="hl-main">
        <form className="hl-form" onSubmit={submit}>
          <label htmlFor="u">User name</label>
          <input id="u" type="text" autoFocus autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} />
          <label htmlFor="p">Password</label>
          <input id="p" type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} />
          {error && <div className="hl-err" role="alert"><Icon name="error" size={13} /><span>{error}</span></div>}
          <button className="hl-btn" disabled={busy || !username || !password}>{busy ? "Signing in…" : "Log in"}</button>
        </form>
        <div className="hl-sep" />
        <div className="hl-product">
          <div className="hl-pname"><b>LSX-VE</b> Host Client</div>
          <div className="hl-ptag">Linux Server eXtended · Virtualization Environment</div>
          {hostname && <div className="hl-host"><Icon name="host" size={12} style={{ verticalAlign: -2 }} /> {hostname}</div>}
        </div>
      </main>
      <footer className="hl-foot">
        <a href={DOCS_URL} target="_blank" rel="noopener noreferrer"><Icon name="info" size={13} style={{ verticalAlign: -2 }} /> Open the LSX-VE documentation</a>
        <span>Sessions expire after inactivity. All actions are audited.</span>
      </footer>
    </div>
  );
}
