#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Update package and release manifest (latest.json) for LSX-VE hosts.

    python build/manifest.py                         -> dist/latest.json (with dist/lsx-ve-update-<v>.tar.gz if built)
    python build/manifest.py --web ../lsx-ve-web     -> ../lsx-ve-web/update/latest.json

build.py calls package() and write() with every ISO build. The update package is the ISO's lsxve/
payload without the guest tools ISO: python/lsxve, web/, packaging/, install-lsxve.sh, VERSION, all
below one top folder "lsxve/". build/publish.py pushes package and manifest to the releases (or beta) branch of
the GitHub repository; hosts read https://raw.githubusercontent.com/<repo>/releases/latest.json
(host/update.py) and download the package the manifest names, checked by size and SHA-256.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import re
import tarfile
from pathlib import Path
from typing import Optional

import bump

ROOT = Path(__file__).resolve().parent.parent
REPO = "https://github.com/thangarys123/lsx-ve"
RAW = "https://raw.githubusercontent.com/thangarys123/lsx-ve/releases"   # the releases branch (build/publish.py)
DOWNLOAD = REPO
NOTES = REPO + "/blob/main/CHANGELOG.md"
EXCLUDE_TOP = {"guest-tools"}      # stays as installed from the ISO (836 MiB of VirtIO drivers)


def package_name(version: str) -> str:
    return f"lsx-ve-update-{version}.tar.gz"


def package(payload: Path, out_dir: Path) -> Path:
    """Write out_dir/lsx-ve-update-<version>.tar.gz from the payload folder (reproducible: sorted, mtime 0)."""
    version = bump.current()[0]
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / package_name(version)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        def add(p: Path, arc: str) -> None:
            ti = tf.gettarinfo(str(p), arc)
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mtime = 0
            if p.is_dir():
                ti.mode = 0o755
                tf.addfile(ti)
                for c in sorted(p.iterdir(), key=lambda x: x.name):
                    if not (p == payload and c.name in EXCLUDE_TOP) and c.name != "__pycache__" and c.suffix != ".pyc":
                        add(c, f"{arc}/{c.name}")
            elif p.is_file():
                ti.mode = 0o755 if (p.suffix == ".sh" or p.parent.name == "bin") else 0o644
                with open(p, "rb") as f:
                    tf.addfile(ti, f)
        add(payload, "lsxve")
    with open(dest, "wb") as f, gzip.GzipFile(filename="", mode="wb", fileobj=f, mtime=0, compresslevel=9) as gz:
        gz.write(buf.getvalue())
    return dest


def manifest(pkg: Optional[Path] = None, reboot: bool = False, iso: Optional[dict] = None,
             rpms: Optional[list] = None, install: Optional[list] = None) -> dict:
    version, build = bump.current()
    m = {"product": "LSX-VE", "version": version, "build": build,
         "released": f"{build[0:4]}-{build[4:6]}-{build[6:8]}", "url": DOWNLOAD, "notes": NOTES}
    if reboot:                 # hosts show "Restart required" after installing it (never restart on their own)
        m["reboot"] = True
    if pkg is not None:
        if pkg.name != package_name(version):
            raise SystemExit(f"{pkg.name} is not the update package of LSX-VE {version}")
        m["package"] = {"url": f"{RAW}/{pkg.name}", "sha256": hashlib.sha256(pkg.read_bytes()).hexdigest(),
                        "size": pkg.stat().st_size}
    if install:                # packages every host should have; missing ones are installed with dnf
        m["install"] = install
    if rpms:                   # Rocky Linux / EPEL updates hosts install with dnf (build/rpmupdates.py)
        m["rpms"] = rpms
    if iso:                    # the newest installer ISO (web site Download ISO); may be older than the update
        m["iso"] = iso
    return m


RE_RELEASE = re.compile(r"^(?:Update|ISO build) \*\*(\d+\.\d+\.\d+)\*\* \(build (\d{8}-\d{4})\)[:,]?\s*(.*)$")
RE_PUBLISHED = re.compile(r"[;,]?\s*(?:update package [^;]*?)?published on the `?releases`? branch[^.;]*\.?\s*$", re.I)


def changes(path: Path = ROOT / "CHANGELOG.md", limit: int = 60) -> list:
    """Release notes for the Update page and the update history: one entry per release line of
    CHANGELOG.md ("Update **1.1.15** (build ...): what changed"), newest first, plain text."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = RE_RELEASE.match(line.strip())
        if not m:
            continue
        text = RE_PUBLISHED.sub("", m.group(3)).replace("**", "").replace("`", "").strip(" ;,.")
        if line.startswith("ISO build"):                 # the build line only records the ISO check
            text = "New installer ISO (LSX-VE-%s-x86_64.iso)" % m.group(1)
        if text:
            text = text[0].upper() + text[1:] + "."
        out.append({"version": m.group(1), "build": m.group(2), "text": text[:1500]})
        if len(out) >= limit:
            break
    return out


def iso_entry(file: str, version: str) -> dict:
    return {"file": file, "version": version}


def last_iso(path: Path) -> Optional[dict]:
    """The iso entry of an existing latest.json: an update-only build keeps pointing at the last ISO."""
    try:
        iso = json.loads(path.read_text(encoding="utf-8")).get("iso")
    except (OSError, ValueError, AttributeError):
        return None
    return iso if isinstance(iso, dict) and isinstance(iso.get("file"), str) else None


def write(path: Path, pkg: Optional[Path] = None, reboot: bool = False, iso: Optional[dict] = None,
          rpms: Optional[list] = None, install: Optional[list] = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest(pkg, reboot, iso, rpms, install), indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--web", help="the web site folder: writes <folder>/update/latest.json")
    ap.add_argument("--out", default=str(ROOT / "dist" / "latest.json"))
    a = ap.parse_args()
    cand = ROOT / "dist" / package_name(bump.current()[0])
    pkg = cand if cand.is_file() else None
    p = write(Path(a.web) / "update" / "latest.json" if a.web else Path(a.out), pkg)
    m = manifest(pkg)
    print(f"{p}: LSX-VE {m['version']} build {m['build']}" + (f", package {pkg.name}" if pkg else ", no package"))


if __name__ == "__main__":
    main()
