#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Publish the last build as an update for LSX-VE hosts.

    python build/publish.py                      push dist/latest.json + dist/lsx-ve-update-<v>.tar.gz
    python build/publish.py --web ../lsx-ve-web  ... and write the web site's update/latest.json
    python build/publish.py --dry-run            only show what would be pushed

Both files go to the ``releases`` branch of the repository's ``origin`` remote, which holds nothing
but the latest release (a single commit, replaced on every publish so the repository does not grow
by a package per build). Hosts read https://raw.githubusercontent.com/<repo>/releases/latest.json.
Publish after the build's version commit is pushed, so the package matches main.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import bump
import manifest

ROOT = Path(__file__).resolve().parent.parent
BRANCH = "releases"
README = """# LSX-VE releases

This branch is written by `build/publish.py` and holds only the latest LSX-VE update:

* `latest.json` - the release manifest LSX-VE hosts check every day at 17:00 (Manage > Update)
* `lsx-ve-update-{version}.tar.gz` - the update package (backend, web console, units), SHA-256 in the manifest

Sources, ISO build and changelog: the `main` branch.
"""


def git(*args: str, cwd: Path = ROOT, capture: bool = True) -> str:
    cp = subprocess.run(["git", *args], cwd=cwd, check=True, text=True,
                        stdout=subprocess.PIPE if capture else None)
    return (cp.stdout or "").strip()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dist", default=str(ROOT / "dist"))
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--web", help="also write <folder>/update/latest.json (the web site copy)")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    version, build = bump.current()
    dist = Path(a.dist)
    pkg = dist / manifest.package_name(version)
    latest = dist / "latest.json"
    if not pkg.is_file() or not latest.is_file():
        sys.exit(f"{pkg.name} or latest.json missing in {dist}: run build/build.py first")
    m = json.loads(latest.read_text(encoding="utf-8"))
    if (m.get("version"), m.get("build")) != (version, build) or not m.get("package"):
        sys.exit(f"{latest} describes {m.get('version')} build {m.get('build')}, not {version} build {build}")
    if m["package"]["sha256"] != manifest.manifest(pkg)["package"]["sha256"]:
        sys.exit(f"{pkg.name} does not match the checksum in {latest}")
    # release notes from CHANGELOG.md (its line for this release is written after the build)
    m["changes"] = manifest.changes()
    if not any(c["version"] == version for c in m["changes"]):
        print(f"warning: CHANGELOG.md has no 'Update **{version}**' line - hosts show no notes for it", file=sys.stderr)
    latest.write_text(json.dumps(m, indent=2) + "\n", encoding="utf-8", newline="\n")
    if git("status", "--porcelain", "--", "src", "web/src", "packaging"):
        print("warning: uncommitted changes in src/, web/src/ or packaging/ - the package was built from them",
              file=sys.stderr)

    url = git("remote", "get-url", a.remote)
    # the releases commit carries the author of the last commit on this branch
    name = git("log", "-1", "--format=%an") or "LSX-VE build"
    email = git("log", "-1", "--format=%ae") or "build@lsx-ve.invalid"
    print(f"publishing LSX-VE {version} build {build}: {pkg.name} ({pkg.stat().st_size // 1024} KiB) "
          f"-> {url} branch {BRANCH}")
    if a.dry_run:
        return
    with tempfile.TemporaryDirectory(prefix="lsxve-publish-") as tmp:
        t = Path(tmp)
        git("init", "-q", "-b", BRANCH, cwd=t)
        shutil.copy2(pkg, t / pkg.name)
        shutil.copy2(latest, t / "latest.json")
        (t / "README.md").write_text(README.format(version=version), encoding="utf-8", newline="\n")
        git("add", "-A", cwd=t)
        git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-q", "-m",
            f"LSX-VE {version} (build {build}): update package", cwd=t)
        git("push", "--force", url, f"HEAD:refs/heads/{BRANCH}", cwd=t, capture=False)
    print(f"published: {manifest.RAW}/latest.json")
    if a.web:
        dest = Path(a.web) / "update" / "latest.json"     # the same file, byte for byte (iso entry included)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(latest, dest)
        print(f"web site copy: {dest}")


if __name__ == "__main__":
    main()
