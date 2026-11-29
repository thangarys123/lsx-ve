# SPDX-License-Identifier: GPL-2.0-only
"""Install a downloaded LSX-VE update package (runs in lsxve-agent, as root).

lsxve-api downloads and verifies the package (host/update.py). The agent trusts nothing but the
file name and checksum it is given: the file must be a plain file in /var/lib/lsxve/update, its
SHA-256 is checked again, the archive may only hold regular files and directories below lsxve/,
and the payload must carry exactly the expected version. Then:

  1. the running release (/usr/lib/lsxve/python/lsxve, /usr/share/lsxve/web) is copied aside,
  2. install-lsxve.sh of the new release runs with LSXVE_UPDATE=1,
  3. on failure the copy is put back; on success lsxve-agent, lsxve-api and lsxve-dcui are restarted
     a few seconds later by a transient systemd timer, after this call has answered.

Virtual machines and containers are not touched.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tarfile
import time
from pathlib import Path

from .. import __build__, __version__
from ..common import log, proc
from ..common.validate import ValidationError
from . import update

LOG = log.setup("lsxve.updater")

PYTHON_DIR = Path("/usr/lib/lsxve/python/lsxve")
WEB_DIR = Path("/usr/share/lsxve/web")
# root-only work area: /var/lib/lsxve/update belongs to the lsxve account, so nothing is unpacked there
WORK_DIR = Path("/var/lib/lsxve-updater")
RESTART_UNITS = ("lsxve-agent.service", "lsxve-api.service", "lsxve-dcui.service")
MAX_MEMBERS = 20000
MAX_UNPACKED = 1024 * 1024 * 1024


def _package(file: str, sha256: str, work: Path) -> Path:
    """Copy the downloaded package into the root-only work area and verify the copy."""
    if not isinstance(file, str) or not update.RE_PACKAGE.match(file):
        raise ValidationError("file", "invalid update package name")
    if not isinstance(sha256, str) or not update.RE_SHA256.match(sha256):
        raise ValidationError("sha256", "invalid SHA-256 checksum")
    src = update.UPDATE_DIR / file
    try:
        fd = os.open(src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise ValidationError("file", f"{file} has not been downloaded") from None
    dest = work / file
    h = hashlib.sha256()
    with os.fdopen(fd, "rb") as f, open(dest, "wb") as out:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValidationError("file", f"{file} is not a regular file")
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            if out.tell() + len(chunk) > update.MAX_PACKAGE:
                raise ValidationError("file", f"{file} is too large")
            h.update(chunk)
            out.write(chunk)
    if h.hexdigest() != sha256:
        raise ValidationError("sha256", f"{file} does not match its SHA-256 checksum")
    return dest


def safe_members(tf: tarfile.TarFile) -> list:
    """The archive's members, refusing anything but regular files and directories below lsxve/."""
    members, total = [], 0
    for m in tf:
        if len(members) >= MAX_MEMBERS:
            raise ValidationError("file", "the update package has too many files")
        name = m.name
        parts = name.split("/")
        if (name.startswith("/") or "\\" in name or ".." in parts or parts[0] != "lsxve"
                or not (m.isfile() or m.isdir())):
            raise ValidationError("file", f"the update package holds an unsafe entry: {name[:120]}")
        total += m.size
        if total > MAX_UNPACKED:
            raise ValidationError("file", "the update package unpacks too large")
        m.mode = (m.mode & 0o755) | (0o644 if m.isfile() else 0o755)
        m.uid = m.gid = 0
        m.uname = m.gname = "root"
        members.append(m)
    return members


def _unpack(pkg: Path, dest: Path) -> Path:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(mode=0o700, parents=True)
    with tarfile.open(pkg, "r:gz") as tf:
        members = safe_members(tf)
        kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}   # members are checked above as well
        tf.extractall(dest, members=members, **kw)  # noqa: S202
    root = dest / "lsxve"
    for need in ("python/lsxve/__init__.py", "web/index.html", "packaging", "install-lsxve.sh", "VERSION"):
        if not (root / need).exists():
            raise ValidationError("file", f"the update package is incomplete ({need} is missing)")
    return root


def _payload_version(root: Path) -> tuple:
    text = (root / "python" / "lsxve" / "__init__.py").read_text(encoding="utf-8")
    v = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.M)
    b = re.search(r'^__build__\s*=\s*"([^"]+)"', text, re.M)
    return (v.group(1) if v else ""), (b.group(1) if b else "")


def _backup(dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(mode=0o700, parents=True)
    if PYTHON_DIR.is_dir():
        shutil.copytree(PYTHON_DIR, dest / "python" / "lsxve", ignore=shutil.ignore_patterns("__pycache__"))
    if WEB_DIR.is_dir():
        shutil.copytree(WEB_DIR, dest / "web")


def _restore(src: Path) -> None:
    if (src / "python" / "lsxve").is_dir():
        shutil.rmtree(PYTHON_DIR, ignore_errors=True)
        shutil.copytree(src / "python" / "lsxve", PYTHON_DIR)
    if (src / "web").is_dir():
        shutil.rmtree(WEB_DIR, ignore_errors=True)
        shutil.copytree(src / "web", WEB_DIR)


def _check_version(version: str) -> None:
    if not isinstance(version, str) or not update.RE_VERSION.match(version):
        raise ValidationError("version", "invalid version")


def _staged(version: str) -> Path:
    """The unpacked payload of prepare(), checked again before anything is installed from it."""
    _check_version(version)
    root = WORK_DIR / "staging" / "lsxve"
    if WORK_DIR.is_symlink() or not root.is_dir():
        raise ValidationError("version", "no prepared update: download it again")
    got = _payload_version(root)[0]
    if got != version:
        raise ValidationError("version", f"the prepared update is LSX-VE {got or '?'}, expected {version}")
    return root


# The install runs as three agent calls, so the web console can show real progress for each step
# (Manage > Update): prepare (verify + unpack), install (backup + install-lsxve.sh), finish (restart).
def prepare(file: str, sha256: str, version: str) -> dict:
    """Copy the downloaded package into the root-only work area, verify it and unpack it."""
    _check_version(version)
    if file != update.package_name(version):
        raise ValidationError("file", "the package name does not match the version")
    if WORK_DIR.is_symlink():
        raise ValidationError("file", f"{WORK_DIR} must not be a symbolic link")
    WORK_DIR.mkdir(mode=0o700, exist_ok=True)
    os.chown(WORK_DIR, 0, 0)
    os.chmod(WORK_DIR, 0o700)
    pkg = _package(file, sha256, WORK_DIR)
    root = _unpack(pkg, WORK_DIR / "staging")
    new_version, new_build = _payload_version(root)
    if new_version != version:
        raise ValidationError("version", f"the package holds LSX-VE {new_version or '?'}, expected {version}")
    for f in (pkg, update.UPDATE_DIR / file):   # unlink never follows a symbolic link
        try:
            f.unlink()
        except OSError:
            pass
    return {"version": new_version, "build": new_build, "files": sum(1 for x in root.rglob("*") if x.is_file())}


# Files that take effect only when the host boots: when an update changes one of them it asks for a
# restart (Manage > Update shows "Restart required"). The host is never restarted by the update itself.
BOOT_FILES = {
    "packaging/etc/90-lsxve.sysctl": ("/usr/lib/sysctl.d/90-lsxve.conf", "kernel settings (sysctl)"),
    "packaging/etc/lsxve-modprobe-bluetooth.conf": ("/etc/modprobe.d/lsxve-bluetooth.conf", "kernel modules"),
    "packaging/etc/lsxve-logind.conf": ("/etc/systemd/logind.conf.d/90-lsxve.conf", "power and lid handling (logind)"),
    "packaging/etc/lsxve-sleep.conf": ("/etc/systemd/sleep.conf.d/90-lsxve.conf", "sleep settings"),
    "packaging/systemd/lsxve-init.service": ("/usr/lib/systemd/system/lsxve-init.service", "host start-up service"),
}
BOOT_CODE = "python/lsxve/core"            # lsxve-init: runs once per boot


def _differs(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() != b.read_bytes()
    except OSError:
        return a.exists() != b.exists()


def reboot_reasons(root: Path, installed_python: Path = PYTHON_DIR) -> list:
    """What in the new release (root) only takes effect after a restart of the host."""
    out = []
    for rel, (target, what) in BOOT_FILES.items():
        if (root / rel).exists() and _differs(root / rel, Path(target)):
            out.append(what)
    new_core, old_core = root / BOOT_CODE, installed_python / "core"
    if new_core.is_dir():
        names = {p.relative_to(new_core) for p in new_core.rglob("*.py")} | \
                ({p.relative_to(old_core) for p in old_core.rglob("*.py")} if old_core.is_dir() else set())
        if any(_differs(new_core / n, old_core / n) for n in names):
            out.append("host start-up (lsxve-init)")
    return out


def install(version: str) -> dict:
    """Keep a copy of the running release, then run the new release's install-lsxve.sh."""
    root = _staged(version)
    new_version, new_build = _payload_version(root)
    reasons = reboot_reasons(root)          # before the install overwrites the files it compares with
    previous = WORK_DIR / "previous"
    LOG.info("installing LSX-VE %s (build %s) over %s (build %s)", new_version, new_build, __version__, __build__)
    _backup(previous)
    try:
        proc.run(["/usr/bin/bash", str(root / "install-lsxve.sh"), str(root)], timeout=900,
                 extra_env={"LSXVE_UPDATE": "1"})
        proc.run(["/usr/bin/systemctl", "daemon-reload"], timeout=60)
    except Exception as e:
        LOG.error("update to %s failed, restoring %s: %s", new_version, __version__, e)
        _restore(previous)
        raise
    record = {"version": new_version, "build": new_build, "previous": __version__, "previous_build": __build__,
              "installed": time.time(), "reboot_required": bool(reasons), "reboot_reasons": reasons}
    shutil.rmtree(WORK_DIR / "staging", ignore_errors=True)
    # lsxve-api writes the record into its own /var/lib/lsxve/update (root writes nothing there)
    (WORK_DIR / "install.json").write_text(json.dumps(record))
    return record


def finish(version: str) -> dict:
    """Restart the management services a few seconds after this answer (the agent restarts itself too)."""
    _check_version(version)
    proc.run(["/usr/bin/systemd-run", "--collect", "--quiet", "--unit", f"lsxve-update-restart-{int(time.time())}",
              "--on-active=4", "/usr/bin/systemctl", "restart", *RESTART_UNITS], timeout=30)
    return {"message": f"LSX-VE {version} installed; the management services restart now"}


def apply(file: str, sha256: str, version: str) -> dict:
    """All three steps in one call (used by LSX-VE 1.0.7-1.0.13 consoles)."""
    prepare(file, sha256, version)
    record = install(version)
    return {**finish(version), **record}
