# SPDX-License-Identifier: GPL-2.0-only
"""Host CD/DVD drives as VM media.

libvirt opens a real CD-ROM device (/dev/srN) with QEMU's ``host_cdrom`` driver, which the QEMU of
Enterprise Linux 9 is built without ("Driver 'host_cdrom' is not whitelisted"). The VM therefore gets a
read-only loop device on top of the drive: a plain block device (``host_device``) with the same content.

The number is fixed (/dev/srN <-> /dev/loop(240+N)), so the saved VM configuration stays valid across
restarts of the host. The loop device exists only while it is needed: it is attached right before a VM
opens it and detached right after. The kernel defers that detach until the VM closes the device, so the
drive's tray is free again as soon as the VM is powered off or its disc is ejected.

attach() and detach() need root: lsxve-agent (for the API) and lsxve-vm-autostart run them.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

from ..common import proc
from ..common.validate import ValidationError

LOSETUP = "/usr/sbin/losetup"
LOOP_BASE = 240
MAX_DRIVES = 16
RE_DRIVE = re.compile(r"/dev/sr(\d{1,2})")
RE_LOOP = re.compile(r"/dev/loop(\d{3})")
SYS_BLOCK = Path("/sys/block")


def loop_for(path: Optional[str]) -> Optional[str]:
    """The loop device of a host drive; any other path is returned as it is."""
    m = RE_DRIVE.fullmatch(path or "")
    return f"/dev/loop{LOOP_BASE + int(m.group(1))}" if m and int(m.group(1)) < MAX_DRIVES else path


def drive_for(path: Optional[str]) -> Optional[str]:
    """The host drive behind one of our loop devices; any other path is returned as it is."""
    m = RE_LOOP.fullmatch(path or "")
    n = int(m.group(1)) - LOOP_BASE if m else -1
    return f"/dev/sr{n}" if 0 <= n < MAX_DRIVES else path


def _checked(drive: str) -> str:
    if not isinstance(drive, str) or loop_for(drive) == drive:
        raise ValidationError("drive", "must be a CD/DVD drive of the host (/dev/srN)")
    return drive


def _backing(loop: str) -> str:
    try:
        return (SYS_BLOCK / os.path.basename(loop) / "loop" / "backing_file").read_text().strip()
    except OSError:
        return ""


def attach(drive: str) -> dict:
    """Make the disc in the drive available as its loop device (already attached: another VM reads it)."""
    loop = loop_for(_checked(drive))
    if not (SYS_BLOCK / os.path.basename(drive)).exists():
        raise RuntimeError(f"The host has no CD/DVD drive {drive}. Choose other media for the VM's CD/DVD drive, "
                           "or set it to Empty")
    if _backing(loop) == drive:
        return {"device": loop}
    r = proc.run([LOSETUP, "--read-only", loop, drive], timeout=60, check=False)    # spinning up takes a while
    if r.returncode != 0:
        why = (r.stderr or "").strip()
        if "medium" in why.lower():
            raise RuntimeError(f"There is no disc in the host's CD/DVD drive {drive}. Insert a disc, or set the "
                               "VM's CD/DVD drive to Empty")
        raise RuntimeError(f"The host's CD/DVD drive {drive} could not be opened: {why[:300]}")
    return {"device": loop}


def detach(drive: str) -> dict:
    """Release the drive; while a VM still reads it, the kernel does so when the VM closes it."""
    loop = loop_for(_checked(drive))
    if _backing(loop) == drive:
        proc.run([LOSETUP, "--detach", loop], timeout=30, check=False)
    return {"device": loop}
