# SPDX-License-Identifier: GPL-2.0-only
"""Custom video BIOS (VBIOS / option ROM) files for GPU passthrough.

Some graphics cards give a passed-through VM a broken or no ROM (cards that were the boot display,
some NVIDIA cards, cards whose ROM is too old for UEFI). A ROM file dumped from the same card model then
goes to QEMU instead (libvirt <hostdev><rom file=.../>). Files live in VBIOS_DIR, written by the agent
(root) with the SELinux type virt_content_t so the confined QEMU process may read them; the API only
reads them. A file must be a PCI option ROM (0x55AA signature with a valid "PCIR" structure); dumps
with a header in front of the ROM (NVIDIA nvflash / GPU-Z) are cut to the ROM itself.
"""
from __future__ import annotations

import base64
import os
import re
import struct
from pathlib import Path
from typing import List, Optional

from ..common import config, proc
from ..common.validate import ValidationError

VBIOS_DIR = config.STATE_DIR / "vbios"
RE_ROM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}\.rom$")
MAX_ROM = 2 * 1024 * 1024
CODE_TYPES = {0: "x86 BIOS", 1: "Open Firmware", 2: "PA-RISC", 3: "UEFI"}


def check_name(name: str) -> str:
    if not isinstance(name, str) or not RE_ROM.match(name):
        raise ValidationError("name", "must be a file name ending in .rom (letters, digits, . _ -)")
    return name


def inspect(data: bytes) -> dict:
    """Find the option ROM in data. Returns offset, PCI vendor/device ids of the first image, the image
    types (x86 BIOS, UEFI) and the ROM size; ValidationError when there is no valid ROM."""
    if len(data) > MAX_ROM:
        raise ValidationError("file", f"is larger than {MAX_ROM // 1024 // 1024} MiB; a video BIOS is usually 64 KiB - 1 MiB")

    def images_at(off: int) -> Optional[List[dict]]:
        out, pos = [], off
        for _ in range(8):
            if data[pos:pos + 2] != b"\x55\xaa" or pos + 0x1a > len(data):
                return out or None
            ptr = struct.unpack_from("<H", data, pos + 0x18)[0]
            p = pos + ptr
            if ptr < 0x1a or p + 0x18 > len(data) or data[p:p + 4] != b"PCIR":
                return out or None
            vendor, device = struct.unpack_from("<HH", data, p + 4)
            length = struct.unpack_from("<H", data, p + 0x10)[0] * 512
            code, last = data[p + 0x14], data[p + 0x15] & 0x80
            out.append({"vendor": "%04x" % vendor, "device": "%04x" % device, "type": CODE_TYPES.get(code, f"type {code}"),
                        "length": length})
            if last or not length:
                return out
            pos += length
        return out

    start = 0
    imgs = images_at(0)
    if imgs is None:
        i = data.find(b"\x55\xaa", 1)
        while i != -1 and imgs is None and i < len(data) - 0x1a:
            imgs = images_at(i)
            start = i if imgs else start
            i = data.find(b"\x55\xaa", i + 1) if imgs is None else i
    if not imgs:
        raise ValidationError("file", "is not a video BIOS: no PCI option ROM (55 AA ... PCIR) found")
    size = sum(x["length"] for x in imgs) or (len(data) - start)
    return {"offset": start, "vendor": imgs[0]["vendor"], "device": imgs[0]["device"],
            "types": sorted({x["type"] for x in imgs}), "size": min(size, len(data) - start)}


def _label(path: Path) -> None:
    if proc.which("/usr/bin/chcon"):
        proc.run(["/usr/bin/chcon", "-t", "virt_content_t", str(path)], check=False, timeout=30)


def _persist_label() -> None:
    """A file-context rule, so a relabel (restorecon, autorelabel) keeps virt_content_t on the folder."""
    marker = VBIOS_DIR / ".fcontext"
    if marker.exists() or not proc.which("/usr/sbin/semanage"):
        return
    proc.run(["/usr/sbin/semanage", "fcontext", "-a", "-t", "virt_content_t", f"{VBIOS_DIR}(/.*)?"], check=False, timeout=120)
    marker.write_text("virt_content_t\n")


def store(name: str, data_b64: str) -> dict:
    """Agent (root): validate and save a ROM file; a header before the ROM is cut off."""
    check_name(name)
    try:
        data = base64.b64decode(data_b64, validate=True)
    except (ValueError, TypeError):
        raise ValidationError("data", "is not valid base64")
    info = inspect(data)
    rom = data[info["offset"]:info["offset"] + info["size"]]
    VBIOS_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    _label(VBIOS_DIR)
    _persist_label()
    dest = VBIOS_DIR / name
    tmp = VBIOS_DIR / f".{name}.tmp"
    with open(tmp, "wb") as fh:
        fh.write(rom)
    os.chmod(tmp, 0o644)
    os.replace(tmp, dest)
    _label(dest)
    return {"name": name, "stripped": info["offset"], **{k: info[k] for k in ("vendor", "device", "types", "size")}}


def delete(name: str) -> dict:
    """Agent (root): remove a ROM file."""
    p = VBIOS_DIR / check_name(name)
    if not p.is_file():
        raise ValidationError("name", f"VBIOS file {name} does not exist")
    p.unlink()
    return {"message": f"VBIOS file {name} deleted"}


def list_roms() -> List[dict]:
    """The stored ROM files (read-only, unprivileged)."""
    out = []
    try:
        files = sorted(VBIOS_DIR.iterdir())
    except OSError:
        return out
    for f in files:
        if not f.is_file() or not RE_ROM.match(f.name):
            continue
        try:
            info = inspect(f.read_bytes())
            out.append({"name": f.name, "size": f.stat().st_size, "vendor": info["vendor"], "device": info["device"],
                        "types": info["types"]})
        except (OSError, ValidationError):
            out.append({"name": f.name, "size": f.stat().st_size, "vendor": None, "device": None, "types": [], "invalid": True})
    return out


def rom_path(name: str) -> str:
    p = VBIOS_DIR / check_name(name)
    if not p.is_file():
        raise ValidationError("rom", f"VBIOS file {name} does not exist (upload it in Edit settings > Passthrough devices)")
    return str(p)
