# SPDX-License-Identifier: GPL-2.0-only
"""Firmware state of a virtual machine that moves to another host, for lsxve-agent (root).

The UEFI variable store (NVRAM, /var/lib/libvirt/qemu/nvram/<name>_VARS.fd) and the state of the virtual TPM
(/var/lib/libvirt/swtpm/<uuid>/) live outside the datastores and belong to root / the swtpm user, so the API
reads and writes them through these operations. Only those two places are touched: an NVRAM file is a plain
file name in the NVRAM directory, a TPM state is a small tar of regular files below the VM's swtpm directory.
"""
from __future__ import annotations

import base64
import io
import os
import pwd
import re
import shutil
import tarfile
from pathlib import Path
from typing import Optional

from ..common import log, proc, validate as v

LOG = log.get("lsxve.migstate")
NVRAM_DIR = Path("/var/lib/libvirt/qemu/nvram")
SWTPM_DIR = Path("/var/lib/libvirt/swtpm")
RE_NVRAM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,120}\.fd$")
MAX_NVRAM = 8 * 1024 * 1024      # base64 of both must fit in one agent request (24 MiB)
MAX_TPM = 8 * 1024 * 1024


def _nvram_path(path: str) -> Path:
    if not isinstance(path, str) or os.path.dirname(path) != str(NVRAM_DIR) or not RE_NVRAM.match(os.path.basename(path)):
        raise v.ValidationError("nvram_path", f"{path!r} is not an NVRAM file of {NVRAM_DIR}")
    return NVRAM_DIR / os.path.basename(path)


def _tpm_dir(uuid: str) -> Path:
    return SWTPM_DIR / v.uuid(uuid).lower()


def _relabel(p: Path) -> None:
    if proc.which("/usr/sbin/restorecon"):
        proc.run(["/usr/sbin/restorecon", "-R", str(p)], check=False)


def read_state(uuid: str, nvram_path: Optional[str] = None, tpm: bool = False) -> dict:
    """NVRAM file and TPM state of a VM, base64 encoded (None where there is none)."""
    out = {"nvram": None, "tpm": None}
    if nvram_path:
        p = _nvram_path(nvram_path)
        if p.is_file() and not p.is_symlink():
            if p.stat().st_size > MAX_NVRAM:
                raise v.ValidationError("nvram_path", "NVRAM file too large")
            out["nvram"] = base64.b64encode(p.read_bytes()).decode()
    if tpm:
        d = _tpm_dir(uuid)
        if d.is_dir() and not d.is_symlink():
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for f in sorted(d.rglob("*")):
                    if f.is_file() and not f.is_symlink():
                        tf.add(str(f), arcname=str(f.relative_to(d)), recursive=False)
            if buf.tell() > MAX_TPM:
                raise v.ValidationError("tpm", "TPM state too large")
            out["tpm"] = base64.b64encode(buf.getvalue()).decode()
    return out


def _owner(path: Path, fallback: str) -> tuple:
    try:
        st = path.stat()
        return st.st_uid, st.st_gid
    except OSError:
        try:
            pw = pwd.getpwnam(fallback)
            return pw.pw_uid, pw.pw_gid
        except KeyError:
            return 0, 0


def write_state(uuid: str, nvram_path: Optional[str] = None, nvram: Optional[str] = None,
                tpm: Optional[str] = None) -> dict:
    """Write the NVRAM file and/or TPM state of a VM that arrives from another host (replaces what is there:
    the caller has checked that no VM uses them)."""
    written = []
    if nvram_path and nvram:
        p = _nvram_path(nvram_path)
        data = base64.b64decode(nvram, validate=True)
        if not data or len(data) > MAX_NVRAM:
            raise v.ValidationError("nvram", "invalid NVRAM content")
        NVRAM_DIR.mkdir(parents=True, exist_ok=True)
        uid, gid = _owner(NVRAM_DIR, "qemu")
        tmp = p.with_name(p.name + ".migrating")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chown(tmp, uid, gid)
        os.replace(tmp, p)
        _relabel(p)
        written.append(str(p))
    if tpm:
        data = base64.b64decode(tpm, validate=True)
        if len(data) > MAX_TPM:
            raise v.ValidationError("tpm", "TPM state too large")
        d = _tpm_dir(uuid)
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True, mode=0o711)
        uid, gid = _owner(SWTPM_DIR, "tss")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            for m in tf.getmembers():
                parts = Path(m.name).parts
                if not m.isfile() or m.name.startswith("/") or ".." in parts or len(parts) > 4 or m.size > MAX_TPM:
                    raise v.ValidationError("tpm", f"unexpected entry in the TPM state: {m.name!r}")
                target = d.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as fh, tf.extractfile(m) as src:
                    fh.write(src.read())
        for root, dirs, files in os.walk(d):
            for n in dirs + files:
                os.chown(os.path.join(root, n), uid, gid)
        os.chown(d, uid, gid)
        _relabel(d)
        written.append(str(d))
    LOG.info("migration state written for %s: %s", uuid, ", ".join(written) or "nothing")
    return {"written": written}


def remove_state(uuid: str, nvram_path: Optional[str] = None, tpm: bool = False) -> dict:
    """Remove the NVRAM file / TPM state a VM left behind (after it moved away, or after a failed arrival)."""
    removed = []
    if nvram_path:
        p = _nvram_path(nvram_path)
        for f in (p, p.with_name(p.name + ".migrating")):
            if f.is_file() and not f.is_symlink():
                f.unlink()
                removed.append(str(f))
    if tpm:
        d = _tpm_dir(uuid)
        if d.is_dir() and not d.is_symlink():
            shutil.rmtree(d)
            removed.append(str(d))
    return {"removed": removed}
