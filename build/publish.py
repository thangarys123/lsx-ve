#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Publish the last build as an update for LSX-VE hosts.

    python build/publish.py                                publish to the beta channel (the default)
    python build/publish.py --release                      publish as a release
    python build/publish.py --release --web ../lsx-ve-web  ... and write the web site's update/latest.json
    python build/publish.py --dry-run                      only show what would be pushed

dist/latest.json and dist/lsx-ve-update-<v>.tar.gz go to a branch of the repository's ``origin`` remote: ``beta``,
or ``releases`` with --release. Each branch holds nothing but its latest update (a single commit, replaced on
every publish so the repository does not grow by a package per build). Hosts read
https://raw.githubusercontent.com/<repo>/<branch>/latest.json. Publish after the build's version commit is
pushed, so the package matches main.

Every host sees the releases. Hosts whose update channel is Beta (Manage > Update) also read the beta branch and
take the newer of the two. dist/latest.json always describes the release; the beta copy differs only in the
package address and "channel".

Versions: a release raises the second number (build/bump.py --minor: 1.6.0 -> 1.7.0), a beta the third
(build/bump.py: 1.7.0 -> 1.7.1). Anything else is refused. To release a tested beta: bump --minor, build, --release.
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
BETA = "beta"
README = """# LSX-VE releases

This branch is written by `build/publish.py --release` and holds only the latest LSX-VE update:

* `latest.json` - the release manifest LSX-VE hosts check every day at 17:00 (Manage > Update)
* `lsx-ve-update-{version}.tar.gz` - the update package (backend, web console, units), SHA-256 in the manifest

Sources, ISO build and changelog: the `main` branch.
"""

BETA_README = """# LSX-VE beta

This branch is written by `build/publish.py` and holds only the latest LSX-VE beta, for testing:
hosts get it when their update channel is Beta (Manage > Update).

* `latest.json` - the manifest of the beta
* `lsx-ve-update-{version}.tar.gz` - the update package, SHA-256 in the manifest

Releases: the `releases` branch. Sources and changelog: the `main` branch.
"""


def check_number(version: str, release: bool) -> None:
    """A release is x.y.0, a beta x.y.z with z > 0."""
    if (version.rsplit(".", 1)[-1] == "0") != release:
        sys.exit(f"{version} is not a release number: raise the second number (build/bump.py --minor)" if release else
                 f"{version} is a release number: a beta raises the third number (build/bump.py), a release needs --release")


def beta_manifest(m: dict) -> dict:
    """The same build on the beta branch: the package address points there, "channel" marks it."""
    name = m["package"]["url"].rsplit("/", 1)[-1]
    raw = manifest.RAW.rsplit("/", 1)[0] + "/" + BETA
    return dict(m, channel=BETA, package=dict(m["package"], url=f"{raw}/{name}"))


def git(*args: str, cwd: Path = ROOT, capture: bool = True) -> str:
    cp = subprocess.run(["git", *args], cwd=cwd, check=True, text=True,
                        stdout=subprocess.PIPE if capture else None)
    return (cp.stdout or "").strip()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dist", default=str(ROOT / "dist"))
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--web", help="also write <folder>/update/latest.json (the web site copy)")
    ap.add_argument("--release", action="store_true", help="publish as a release (default: to the beta channel)")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    beta = not a.release
    if beta and a.web:
        sys.exit("--web is for releases: the web site shows the current release, not a beta")
    branch = BETA if beta else BRANCH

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
    check_number(version, a.release)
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
    print(f"publishing LSX-VE {version}{' beta' if beta else ''} build {build}: {pkg.name} ({pkg.stat().st_size // 1024} KiB) "
          f"-> {url} branch {branch}")
    if a.dry_run:
        return
    with tempfile.TemporaryDirectory(prefix="lsxve-publish-") as tmp:
        t = Path(tmp)
        git("init", "-q", "-b", branch, cwd=t)
        shutil.copy2(pkg, t / pkg.name)
        if beta:
            (t / "latest.json").write_text(json.dumps(beta_manifest(m), indent=2) + "\n", encoding="utf-8", newline="\n")
        else:
            shutil.copy2(latest, t / "latest.json")
        (t / "README.md").write_text((BETA_README if beta else README).format(version=version), encoding="utf-8", newline="\n")
        git("add", "-A", cwd=t)
        git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-q", "-m",
            f"LSX-VE {version} (build {build}): {'beta ' if beta else ''}update package", cwd=t)
        git("push", "--force", url, f"HEAD:refs/heads/{branch}", cwd=t, capture=False)
    print(f"published: {manifest.RAW.rsplit('/', 1)[0]}/{branch}/latest.json")
    if a.web:
        dest = Path(a.web) / "update" / "latest.json"     # the same file, byte for byte (iso entry included)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(latest, dest)
        print(f"web site copy: {dest}")


if __name__ == "__main__":
    main()
