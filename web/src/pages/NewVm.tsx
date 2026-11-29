// SPDX-License-Identifier: GPL-2.0-only
// "Create VM": first the creation type (like ESXi), then either the new-VM wizard or an import from an
// OVA / OVF package (picked on a datastore or uploaded from this computer, then the import form).
import { useEffect, useMemo, useRef, useState } from "react";
import { api, enc, uploadFile } from "../api";
import { Icon } from "../icons";
import { useSession } from "../session";
import { Btn, ErrorBox, Loading, Modal, useAsync, useToast } from "../ui";
import { bytes, cls } from "../util";
import { ImportVm } from "./Storage";
import { VMWizard } from "./VMWizard";

type Mode = "create" | "import";

const TYPES: { id: Mode; icon: string; title: string; text: string }[] = [
  { id: "create", icon: "vm", title: "Create a new virtual machine",
    text: "Choose the guest operating system, CPU, memory, disks, network and firmware step by step." },
  { id: "import", icon: "upload", title: "Deploy a virtual machine from an OVF or OVA file",
    text: "Import an appliance exported from VMware, VirtualBox or LSX-VE. Its disks are converted to qcow2; the package itself is not changed." },
];

const PACKAGE = /\.(ova|ovf)$/i;
const UPLOADABLE = /\.(ova|ovf|vmdk|mf|nvram)$/i;
const SAFE_NAME = /^[A-Za-z0-9][A-Za-z0-9 _.()+-]{0,200}$/;

export function CreateVm({ onClose }: { onClose: () => void }) {
  const [mode, setMode] = useState<Mode>("create");
  const [go, setGo] = useState<Mode | null>(null);
  if (go === "create") return <VMWizard onClose={onClose} />;
  if (go === "import") return <ImportSource onBack={() => setGo(null)} onClose={onClose} />;
  return (
    <Modal title="New virtual machine" icon="vm" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" onClick={() => setGo(mode)}>Next</Btn></>}>
      <div className="form">
        <div className="small muted">Select a creation type</div>
        <div className="ctype" role="radiogroup" aria-label="Creation type">
          {TYPES.map((t) => (
            <button key={t.id} type="button" role="radio" aria-checked={mode === t.id} className={cls("ctype-opt", mode === t.id && "sel")}
              onClick={() => setMode(t.id)} onDoubleClick={() => setGo(t.id)}>
              <Icon name={t.icon} size={22} />
              <span><b>{t.title}</b><span className="small muted">{t.text}</span></span>
            </button>
          ))}
        </div>
      </div>
    </Modal>
  );
}

/* Pick the OVA / OVF on a datastore, or upload it (an OVF together with its .vmdk / .mf files). */
function ImportSource({ onBack, onClose }: { onBack: () => void; onClose: () => void }) {
  const { can } = useSession();
  const toast = useToast();
  const pools = useAsync(() => api.get<any[]>("/api/v1/storage/datastores"));
  const targets = useMemo(() => (pools.data ?? []).filter((p) => p.active && !p.is_iso_library), [pools.data]);
  const [pool, setPool] = useState("");
  const [file, setFile] = useState("");
  const [go, setGo] = useState(false);
  const [up, setUp] = useState<{ name: string; loaded: number; total: number; n: number; of: number } | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  useEffect(() => { if (!pool && targets.length) setPool(targets[0].name); }, [targets, pool]);
  const vols = useAsync(() => (pool ? api.get<any[]>(`/api/v1/storage/datastores/${enc(pool)}/volumes`) : Promise.resolve([])), [pool]);
  const packages = (vols.data ?? []).filter((v) => PACKAGE.test(v.name)).sort((a, b) => a.name.localeCompare(b.name));
  useEffect(() => { if (file && !packages.some((v) => v.name === file)) setFile(""); }, [vols.data]); // eslint-disable-line

  const upload = async (list: FileList) => {
    const files = Array.from(list);
    const bad = files.find((f) => !SAFE_NAME.test(f.name) || !UPLOADABLE.test(f.name));
    if (bad) {
      toast({ kind: "error", title: "Invalid file", detail: `${bad.name}: allowed are .ova, .ovf with its .vmdk / .mf files; names with letters, digits, spaces and . _ - ( ) +` });
      return;
    }
    try {
      for (let i = 0; i < files.length; i++) {
        const f = files[i];
        setUp({ name: f.name, loaded: 0, total: f.size, n: i + 1, of: files.length });
        await uploadFile(`/api/v1/storage/datastores/${enc(pool)}/files/${enc(f.name)}`, f,
          (l, t) => setUp({ name: f.name, loaded: l, total: t, n: i + 1, of: files.length }));
      }
      toast({ kind: "success", title: "Upload complete", detail: files.map((f) => f.name).join(", ") });
      const pkg = files.find((f) => PACKAGE.test(f.name));
      vols.reload();
      if (pkg) setFile(pkg.name);
    } catch (e: any) {
      toast({ kind: "error", title: "Upload failed", detail: e.message });
    } finally {
      setUp(null);
      if (fileRef.current) fileRef.current.value = "";
    }
  };

  if (go && file) return <ImportVm pool={pool} file={file} pools={pools.data ?? []} onClose={onClose} />;
  const pct = up && up.total ? Math.round((up.loaded / up.total) * 100) : 0;
  return (
    <Modal title="Deploy a virtual machine from an OVF or OVA file" icon="upload" size="mid" onClose={up ? () => {} : onClose}
      footer={<>
        <Btn onClick={onClose} disabled={!!up}>Cancel</Btn>
        <Btn onClick={onBack} disabled={!!up}>Back</Btn>
        <Btn kind="primary" disabled={!file || !!up} onClick={() => setGo(true)}>Next</Btn>
      </>}>
      {pools.error ? <ErrorBox error={pools.error} /> : !pools.data ? <Loading /> : (
        <div className="form">
          <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
            <label className="small muted" htmlFor="imp-ds">Datastore</label>
            <select id="imp-ds" value={pool} disabled={!!up} onChange={(e) => { setPool(e.target.value); setFile(""); }}>
              {targets.map((p) => <option key={p.name} value={p.name}>{p.name} ({bytes(p.available)} free)</option>)}
            </select>
            <span className="grow" />
            <Btn icon="upload" disabled={!pool || !!up || !can("storage.manage")} onClick={() => fileRef.current?.click()}
              title={!can("storage.manage") ? "Uploading requires the storage permission" : "An .ova file, or an .ovf with its .vmdk (and .mf) files"}>
              Upload OVA / OVF…
            </Btn>
            <input ref={fileRef} type="file" multiple hidden accept=".ova,.ovf,.vmdk,.mf,.nvram"
              onChange={(e) => e.target.files?.length && upload(e.target.files)} />
          </div>
          {up && (
            <div className="alert info">
              <Icon name="upload" />
              <div className="grow">Uploading {up.name}{up.of > 1 ? ` (${up.n} of ${up.of})` : ""}: {bytes(up.loaded)} of {bytes(up.total)} ({pct}%)
                <div className="progress" style={{ marginTop: 6 }}><i style={{ width: `${pct}%` }} /></div></div>
            </div>
          )}
          <div className="small muted">OVA / OVF packages on {pool || "the datastore"}:</div>
          {vols.error ? <ErrorBox error={vols.error} /> : !vols.data ? <Loading /> : packages.length === 0 ? (
            <div className="empty-state small">No .ova or .ovf files on this datastore yet. Upload one, or pick another datastore.</div>
          ) : (
            <div className="ctype" role="radiogroup" aria-label="Package">
              {packages.map((v) => (
                <button key={v.name} type="button" role="radio" aria-checked={file === v.name} className={cls("ctype-opt", "compact", file === v.name && "sel")}
                  onClick={() => setFile(v.name)} onDoubleClick={() => { setFile(v.name); setGo(true); }}>
                  <Icon name={/\.ova$/i.test(v.name) ? "vm" : "log"} size={18} />
                  <span><b className="mono">{v.name}</b><span className="small muted">{/\.ova$/i.test(v.name) ? "OVA package" : "OVF descriptor"} · {bytes(v.capacity)}</span></span>
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}
