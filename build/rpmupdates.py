#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Rocky Linux / EPEL updates for the RPMs on the LSX-VE ISO (the "rpms" list of latest.json).

    python build/rpmupdates.py          print the packages with a newer upstream version

The baseline is what the ISO carries: the Rocky Minimal repository plus the Hypervisor repository
(build/work/tree, from the last ISO build). For every package of it the newest version in the
upstream repositories of build/packages.json is looked up; the newer ones go into the release
manifest, and installed hosts upgrade to at least those versions with dnf (Manage > Update,
host/rpms.py). A newer kernel there makes the host ask for a restart, never restart by itself.
"""
from __future__ import annotations

import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import repotool  # noqa: E402

ROOT = HERE.parent
TREE = HERE / "work" / "tree"


def _primary(repo_dir: Path) -> bytes:
    rd = ET.fromstring((repo_dir / "repodata" / "repomd.xml").read_bytes())
    for d in rd.findall("r:data", repotool.NS):
        if d.get("type") == "primary":
            href = d.find("r:location", repotool.NS).get("href")
            return repotool.decompress(href, (repo_dir / href).read_bytes())
    raise SystemExit(f"{repo_dir}: no primary metadata")


def _evr(p) -> str:
    e, v, r = p.evr
    return (f"{e}:" if e and e != "0" else "") + f"{v}-{r}"


def compute(tree: Path = TREE, cfg: dict = None, cache: Path = HERE / "cache" / "meta") -> List[Dict[str, str]]:
    cfg = cfg or json.loads((HERE / "packages.json").read_text())
    if not (tree / "Minimal" / "repodata").is_dir():
        raise SystemExit(f"{tree} has no ISO tree: run build/build.py once (it unpacks the source ISO there)")
    excl = [re.compile(x) for x in cfg.get("exclude", [])]
    iso: Dict[Tuple[str, str], object] = {}
    for name in ("Minimal", "Hypervisor"):
        d = tree / name
        if not (d / "repodata").is_dir():
            continue
        for p in repotool.parse_primary(_primary(d), name):
            if p.arch not in ("x86_64", "noarch") or any(x.search(p.name) for x in excl):
                continue
            k = (p.name, p.arch)
            if k not in iso or repotool.evr_cmp(p.evr, iso[k].evr) > 0:
                iso[k] = p
    newest: Dict[Tuple[str, str], object] = {}
    for repo, spec in cfg["upstream"].items():
        url = spec if isinstance(spec, str) else spec["url"]
        for p in repotool.load_remote_repo(url, repo, cache):
            k = (p.name, p.arch)
            if k in iso and (k not in newest or repotool.evr_cmp(p.evr, newest[k].evr) > 0):
                newest[k] = p
    out = []
    for k in sorted(iso):
        n = newest.get(k)
        if n is not None and repotool.evr_cmp(n.evr, iso[k].evr) > 0:
            out.append({"name": k[0], "arch": k[1], "evr": _evr(n), "iso": _evr(iso[k]), "repo": n.repo})
    return out


def for_manifest(rows: List[Dict[str, str]]) -> List[Dict[str, str]]:
    return [{"name": r["name"], "arch": r["arch"], "evr": r["evr"]} for r in rows]


def main() -> None:
    rows = compute()
    kern = next((r for r in rows if r["name"] == "kernel-core"), None)
    print(f"{len(rows)} package(s) with a newer upstream version"
          + (f"; kernel {kern['iso']} -> {kern['evr']}" if kern else "; kernel is current"))
    for r in rows:
        print(f"  {r['name']:<38} {r['arch']:<7} {r['iso']:<30} -> {r['evr']:<30} [{r['repo']}]")


if __name__ == "__main__":
    main()
