# SPDX-License-Identifier: GPL-2.0-only
"""Rocky Linux / EPEL package updates that an LSX-VE release asks for (runs in lsxve-agent, as root).

The release manifest (build/rpmupdates.py) names the newest version of each RPM the LSX-VE ISO ships
that has an update in the Rocky Linux 9 BaseOS / AppStream / extras or EPEL repositories:

    "rpms": [{"name": "kernel-core", "arch": "x86_64", "evr": "5.14.0-741.28.1.el9_9"}, ...]

status() compares that list with what is installed (packages the host does not have are skipped).
upgrade() runs ``dnf upgrade`` for exactly the outdated names from the host's own Rocky / EPEL
repositories: dnf checks the GPG signatures, the transaction is all-or-nothing, and the result must
reach at least the versions of the manifest. A new kernel only runs after a restart, which the host
never does on its own (Manage > Update shows "Restart required").
"""
from __future__ import annotations

import os
import re
import threading
from typing import Dict, List, Optional, Tuple

from ..common import proc
from ..common.validate import ValidationError

RE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,99}$")
RE_EVR = re.compile(r"^(\d{1,10}:)?[A-Za-z0-9._+~^]{1,80}-[A-Za-z0-9._+~^]{1,80}$")
ARCHES = ("x86_64", "noarch")
MAX = 3000
KERNEL = "kernel-core"


# -- rpm version comparison (rpmvercmp, as rpm/dnf do it) --------------------------------------------
def _vercmp(a: str, b: str) -> int:
    if a == b:
        return 0
    seg = re.compile(r"(~|\^|[0-9]+|[A-Za-z]+)")
    xa, xb = seg.findall(a), seg.findall(b)
    i = 0
    while True:
        ca = xa[i] if i < len(xa) else None
        cb = xb[i] if i < len(xb) else None
        if ca == "~" or cb == "~":
            if ca != "~":
                return 1
            if cb != "~":
                return -1
        elif ca == "^" or cb == "^":
            if ca is None:
                return -1
            if cb is None:
                return 1
            if ca != "^":
                return 1
            if cb != "^":
                return -1
        elif ca is None or cb is None:
            if ca is None and cb is None:
                return 0
            return -1 if ca is None else 1
        elif ca.isdigit() and cb.isdigit():
            if int(ca) != int(cb):
                return 1 if int(ca) > int(cb) else -1
        elif ca.isdigit():
            return 1
        elif cb.isdigit():
            return -1
        elif ca != cb:
            return 1 if ca > cb else -1
        i += 1


def split_evr(evr: str) -> Tuple[int, str, str]:
    epoch, _, vr = evr.rpartition(":") if ":" in evr else ("0", "", evr)
    version, _, release = vr.rpartition("-")
    return int(epoch or 0), version, release


def evr_cmp(a: str, b: str) -> int:
    ea, va, ra = split_evr(a)
    eb, vb, rb = split_evr(b)
    if ea != eb:
        return 1 if ea > eb else -1
    return _vercmp(va, vb) or _vercmp(ra, rb)


# -- manifest list -------------------------------------------------------------------------------------
def parse(rpms: object) -> List[Dict[str, str]]:
    """Validate the manifest's rpms list (it reaches dnf as argv, one name per element)."""
    if rpms is None:
        return []
    if not isinstance(rpms, list) or len(rpms) > MAX:
        raise ValidationError("rpms", "invalid package list")
    out = []
    for r in rpms:
        if not isinstance(r, dict):
            raise ValidationError("rpms", "invalid package entry")
        name, arch, evr = r.get("name"), r.get("arch"), r.get("evr")
        if not (isinstance(name, str) and RE_NAME.match(name) and arch in ARCHES
                and isinstance(evr, str) and RE_EVR.match(evr)):
            raise ValidationError("rpms", f"invalid package entry {str(name)[:60]!r}")
        out.append({"name": name, "arch": arch, "evr": evr})
    return out


def _installed(names: List[str]) -> Dict[Tuple[str, str], str]:
    """name, arch -> newest installed epoch:version-release (only installed packages appear)."""
    if not names:
        return {}
    cp = proc.run(["/usr/bin/rpm", "-q", "--qf", "%{NAME} %{ARCH} %{EPOCHNUM}:%{VERSION}-%{RELEASE}\\n", *names],
                  timeout=120, check=False)
    out: Dict[Tuple[str, str], str] = {}
    for line in cp.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3 or not RE_EVR.match(parts[2]):
            continue                       # "package x is not installed"
        k = (parts[0], parts[1])
        if k not in out or evr_cmp(parts[2], out[k]) > 0:
            out[k] = parts[2]
    return out


def kernel_state() -> dict:
    """Running kernel vs the newest installed one: a newer one runs after the next restart."""
    running = os.uname().release
    inst = _installed([KERNEL]).get((KERNEL, "x86_64"))
    newest = None
    if inst:
        _, v, r = split_evr(inst)
        newest = f"{v}-{r}.x86_64"
    pending = bool(newest) and newest != running and (
        not running.endswith(".x86_64") or evr_cmp(newest[:-len(".x86_64")], running[:-len(".x86_64")]) > 0)
    return {"running": running, "newest": newest, "restart_needed": pending}


def parse_names(names: object) -> List[str]:
    """Package names a release wants on every host (manifest "install"; reach dnf as argv elements)."""
    if names is None:
        return []
    if not isinstance(names, list) or len(names) > 200:
        raise ValidationError("install", "invalid package list")
    out = []
    for n in names:
        if not (isinstance(n, str) and RE_NAME.match(n)):
            raise ValidationError("install", f"invalid package name {str(n)[:60]!r}")
        if n not in out:
            out.append(n)
    return out


def status(rpms: object = None, install: object = None) -> dict:
    """Which of the manifest's packages are installed in an older version, and which of the packages
    every host should have ("install") are missing."""
    want = parse(rpms)
    need = parse_names(install)
    inst = _installed(sorted({r["name"] for r in want} | set(need)))
    pending = []
    for r in want:
        have = inst.get((r["name"], r["arch"]))
        if have and evr_cmp(have, r["evr"]) < 0:
            pending.append({**r, "installed": have})
    have_names = {k[0] for k in inst}
    missing = [n for n in need if n not in have_names]
    kernel = next((p for p in pending if p["name"] == KERNEL), None)
    return {"pending": pending, "count": len(pending), "missing": missing,
            "kernel": kernel["evr"] if kernel else None, "kernel_state": kernel_state()}


# -- progress of a running upgrade (read by the API with host.rpm_progress while host.rpm_upgrade runs) ----
# Within one dnf run: 0-5 repository metadata, 5-45 downloading ("(3/52): name.rpm ..."), 45-90 the
# transaction ("  Upgrading : name  7/104", scriptlets and cleanup included), 90-100 verifying.
RE_DL = re.compile(r"^\((\d+)/(\d+)\): ")
RE_STEP = re.compile(r"^\s+([A-Z][A-Za-z ]*?)\s*: .*?(\d+)/(\d+)\s*$")
_progress_lock = threading.Lock()
_progress: dict = {"running": False, "percent": 0, "phase": "", "done": 0, "total": 0}


class _Tracker:
    """Turns dnf's output lines into a percentage over all dnf runs of one upgrade."""

    def __init__(self, runs: int):
        self.runs = max(1, runs)
        self.run = 0
        self.best = 0

    def set(self, within: float, phase: str, done: int = 0, total: int = 0) -> None:
        pct = int((self.run + max(0.0, min(1.0, within))) * 100 / self.runs)
        with _progress_lock:
            self.best = max(self.best, min(pct, 99))          # never goes back
            _progress.update(running=True, percent=self.best, phase=phase, done=done, total=total)

    def line(self, line: str) -> None:
        m = RE_DL.match(line)
        if m:
            i, n = int(m.group(1)), int(m.group(2))
            self.set(0.05 + 0.40 * i / max(1, n), "downloading", i, n)
            return
        m = RE_STEP.match(line)
        if m:
            word, i, n = m.group(1).strip(), int(m.group(2)), int(m.group(3))
            if word == "Preparing":                          # "Preparing : 1/1" counts its own single step
                return
            if word == "Verifying":
                self.set(0.90 + 0.10 * i / max(1, n), "verifying", i, n)
            elif n > 0:
                self.set(0.45 + 0.45 * i / n, "installing", i, n)


def progress() -> dict:
    """Progress of the running package upgrade: {"running", "percent" 0-100, "phase", "done", "total"}."""
    with _progress_lock:
        return dict(_progress)


def _dnf(args: List[str], tracker: _Tracker) -> None:
    tracker.set(0.0, "metadata")
    # not -q: the download and transaction lines are what the progress is read from
    proc.stream(["/usr/bin/dnf", "-y", "--refresh", *args], tracker.line, timeout=3600, unbuffered_python=True)
    tracker.run += 1


def upgrade(rpms: object = None, install: object = None) -> dict:
    """dnf install of the missing packages, then dnf upgrade of the outdated ones. Every missing package must
    then be installed. A package still older than the manifest after dnf is one the host's mirror has not
    synced yet (the manifest is made from dl.rockylinux.org at build time; mirrors follow within hours): it is
    reported as "waiting" and stays listed as an available update, instead of failing the whole update."""
    before = status(rpms, install)
    names = sorted({f"{p['name']}.{p['arch']}" for p in before["pending"]})
    tracker = _Tracker(bool(before["missing"]) + bool(names))
    try:
        if before["missing"]:
            # from the host's own Rocky Linux / EPEL repositories (signed); dnf is all-or-nothing
            _dnf(["install", *before["missing"]], tracker)
        if names:
            _dnf(["upgrade", *names], tracker)
    finally:
        with _progress_lock:
            _progress.update(running=False, percent=100, phase="done")
    if not names and not before["missing"]:
        return {"upgraded": 0, "installed": [], "kernel": None,
                "reboot_required": before["kernel_state"]["restart_needed"], "kernel_state": before["kernel_state"]}
    after = status(rpms, install)
    if after["missing"]:
        raise ValidationError("install", "the Rocky Linux / EPEL repositories did not provide: " + ", ".join(after["missing"]))
    waiting = [{"name": p["name"], "arch": p["arch"], "evr": p["evr"], "installed": p["installed"]}
               for p in after["pending"]]
    ks = after["kernel_state"]
    return {"upgraded": len(names) - len(waiting), "installed": before["missing"],
            "kernel": before["kernel"] if not after["kernel"] else None, "waiting": waiting,
            "reboot_required": ks["restart_needed"], "kernel_state": ks}
