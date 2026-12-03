// SPDX-License-Identifier: GPL-2.0-only
import { useState } from "react";
import { api, setCsrf } from "../api";
import { Icon, Logo } from "../icons";

const DOCS_URL = "https://lsxve.foghost-liberec.eu/docs/";

/* Decorative facets in the top-left corner: a few overlapping translucent triangles. */
function Facets() {
  return (
    <svg className="hl-facets" viewBox="0 0 520 360" preserveAspectRatio="xMinYMin meet" aria-hidden="true">
      <polygon points="230,0 330,0 280,60" fill="#3d8bfd" fillOpacity=".10" />
      <polygon points="300,0 460,0 430,44 290,44" fill="#3d8bfd" fillOpacity=".38" />
      <polygon points="0,0 230,0 280,60 230,130 0,130" fill="#0a111d" fillOpacity=".16" />
      <polygon points="280,60 360,130 280,250 230,130" fill="#56b4f9" fillOpacity=".07" />
      <polygon points="230,130 280,250 360,130 470,330" fill="#56b4f9" fillOpacity=".05" />
      <polygon points="230,0 280,60 230,130 150,40" fill="#56b4f9" fillOpacity=".06" />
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
