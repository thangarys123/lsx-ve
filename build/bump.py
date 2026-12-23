#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Raise the LSX-VE version and build stamp in src/lsxve/__init__.py.

    python build/bump.py            a beta:    patch + 1, build = now   (1.0.1 -> 1.0.2, 20261129-1405)
    python build/bump.py --minor    a release: minor + 1, patch = 0      (1.0.7 -> 1.1.0)
    python build/bump.py --major    major + 1                 (1.4.2 -> 2.0.0)
    python build/bump.py --show     print the current version and build only
    python build/bump.py --set 1.1.8   exactly this version (must be higher), build = now

build.py calls bump() at the start of every ISO build (unless --no-bump), and every change to the
product bumps it as well, so each build and each change has its own version and build stamp.
"""
from __future__ import annotations

import argparse
import re
import time
from pathlib import Path
from typing import Optional, Tuple

INIT = Path(__file__).resolve().parent.parent / "src" / "lsxve" / "__init__.py"
RE_VER = re.compile(r'^__version__\s*=\s*"(\d+)\.(\d+)\.(\d+)"\s*$', re.M)
RE_BUILD = re.compile(r'^__build__\s*=\s*"([0-9]{8}-[0-9]{4})"\s*$', re.M)


def current(text: Optional[str] = None) -> Tuple[str, str]:
    text = INIT.read_text(encoding="utf-8") if text is None else text
    v, b = RE_VER.search(text), RE_BUILD.search(text)
    if not v or not b:
        raise SystemExit(f"{INIT}: __version__ or __build__ line not found")
    return ".".join(v.groups()), b.group(1)


def bumped(text: str, part: str = "patch", now: Optional[float] = None) -> str:
    """The file content with the next version and a new build stamp."""
    major, minor, patch = (int(x) for x in current(text)[0].split("."))
    if part == "major":
        major, minor, patch = major + 1, 0, 0
    elif part == "minor":
        minor, patch = minor + 1, 0
    else:
        patch += 1
    stamp = time.strftime("%Y%m%d-%H%M", time.localtime(now))
    text = RE_VER.sub(f'__version__ = "{major}.{minor}.{patch}"', text, count=1)
    return RE_BUILD.sub(f'__build__ = "{stamp}"', text, count=1)


def bump(part: str = "patch") -> Tuple[str, str]:
    text = bumped(INIT.read_text(encoding="utf-8"), part)
    INIT.write_text(text, encoding="utf-8", newline="\n")
    return current(text)


def with_version(text: str, version: str, now: Optional[float] = None) -> str:
    """The file content with exactly `version` (higher than the current one, so hosts see it as newer)."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit(f"{version!r} is not a version like 1.1.8")
    cur = current(text)[0]
    if tuple(int(x) for x in version.split(".")) <= tuple(int(x) for x in cur.split(".")):
        raise SystemExit(f"{version} is not higher than the current {cur}: installed hosts would not update")
    stamp = time.strftime("%Y%m%d-%H%M", time.localtime(now))
    text = RE_VER.sub(f'__version__ = "{version}"', text, count=1)
    return RE_BUILD.sub(f'__build__ = "{stamp}"', text, count=1)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--minor", action="store_true")
    g.add_argument("--major", action="store_true")
    g.add_argument("--show", action="store_true")
    g.add_argument("--set", metavar="X.Y.Z", help="set exactly this version")
    a = ap.parse_args()
    if a.show:
        ver, build = current()
    elif a.set:
        text = with_version(INIT.read_text(encoding="utf-8"), a.set)
        INIT.write_text(text, encoding="utf-8", newline="\n")
        ver, build = current(text)
    else:
        ver, build = bump("major" if a.major else "minor" if a.minor else "patch")
    print(f"LSX-VE {ver} build {build}")


if __name__ == "__main__":
    main()
