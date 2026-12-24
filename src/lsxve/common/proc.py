# SPDX-License-Identifier: GPL-2.0-only
"""Safe subprocess execution.

All system commands in LSX-VE are executed through ``run``:
  * argv lists only - never a shell, so no shell metacharacter interpretation;
  * the executable must be an absolute path from a fixed allow-list;
  * a minimal, fixed environment;
  * mandatory timeout.
User input may only appear as individual, pre-validated argv elements.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import threading
from typing import Callable, List, Optional, Sequence

ALLOWED = {
    "/usr/bin/nmcli", "/usr/bin/hostnamectl", "/usr/bin/timedatectl", "/usr/bin/systemctl",
    "/usr/bin/firewall-cmd", "/usr/bin/lsblk", "/usr/bin/findmnt", "/usr/sbin/smartctl",
    "/usr/sbin/wipefs", "/usr/sbin/parted", "/usr/sbin/mkfs.xfs", "/usr/sbin/mkfs.ext4",
    "/usr/sbin/pvcreate", "/usr/sbin/vgcreate", "/usr/sbin/vgs", "/usr/sbin/pvs", "/usr/sbin/lvs",
    "/usr/bin/mount", "/usr/bin/umount", "/usr/sbin/losetup", "/usr/sbin/blkid", "/usr/bin/journalctl",
    "/usr/sbin/chpasswd", "/usr/bin/udevadm", "/usr/sbin/partprobe", "/usr/bin/chronyc",
    "/usr/sbin/ip", "/usr/bin/ip", "/usr/sbin/dmidecode", "/usr/bin/openssl", "/usr/bin/virt-host-validate",
    "/usr/sbin/restorecon", "/usr/sbin/semanage", "/usr/bin/sync", "/usr/sbin/modprobe",
    "/usr/bin/chown", "/usr/sbin/tuned-adm", "/usr/bin/tuned-adm", "/usr/bin/ping",
    # LXC containers (lsxve.ct.lxc)
    "/usr/bin/lxc-create", "/usr/bin/lxc-destroy", "/usr/bin/lxc-info", "/usr/bin/lxc-stop",
    "/usr/bin/lxc-freeze", "/usr/bin/lxc-unfreeze", "/usr/bin/lxc-copy", "/usr/bin/lxc-snapshot",
    "/usr/bin/tar", "/usr/bin/setsid", "/usr/bin/lxc-ls",
    # VM import / export, support bundles
    "/usr/bin/qemu-img", "/usr/bin/rpm", "/usr/sbin/sestatus",
    # LSX-VE update (lsxve.host.updater): the release's own install-lsxve.sh, restart of the services
    "/usr/bin/bash", "/usr/bin/systemd-run",
    # Rocky Linux / EPEL package updates of a release (lsxve.host.rpms): only "dnf upgrade <names>"
    "/usr/bin/dnf",
}
# commands that may be started on a terminal (interactive container console)
TTY_ALLOWED = {("/usr/bin/setsid", "--ctty", "--wait", "/usr/bin/lxc-console")}

_ENV = {"PATH": "/usr/sbin:/usr/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}


class CommandError(RuntimeError):
    def __init__(self, argv: Sequence[str], code: int, stderr: str):
        self.argv = list(argv)
        self.code = code
        self.stderr = stderr.strip()
        super().__init__(f"{os.path.basename(argv[0])} failed ({code}): {self.stderr[:400]}")


def run(argv: Sequence[str], timeout: float = 30, input_text: Optional[str] = None,
        check: bool = True, ok_codes: Sequence[int] = (0,),
        extra_env: Optional[dict] = None) -> subprocess.CompletedProcess:
    if not argv or argv[0] not in ALLOWED:
        raise PermissionError(f"command not allowed: {argv[0] if argv else '<empty>'}")
    for a in argv:
        if not isinstance(a, str) or "\x00" in a:
            raise ValueError("invalid argument")
    cp = subprocess.run(list(argv), input=input_text, capture_output=True, text=True,
                        timeout=timeout, env=_env(extra_env), shell=False, close_fds=True)
    if check and cp.returncode not in ok_codes:
        raise CommandError(argv, cp.returncode, cp.stderr or cp.stdout)
    return cp


def stream(argv: Sequence[str], on_line: Callable[[str], None], timeout: float = 30,
           unbuffered_python: bool = False) -> int:
    """Like run(), but hands every stdout line to on_line while the command runs (for progress).

    stderr is collected and reported in CommandError. A command still running after ``timeout`` seconds
    is killed. ``unbuffered_python`` sets PYTHONUNBUFFERED, so a Python program such as dnf writes its
    lines as it goes instead of in 8 KiB blocks to a pipe. An exception from on_line is ignored: progress
    must never break the command."""
    if not argv or argv[0] not in ALLOWED:
        raise PermissionError(f"command not allowed: {argv[0] if argv else '<empty>'}")
    for a in argv:
        if not isinstance(a, str) or "\x00" in a:
            raise ValueError("invalid argument")
    env = _env(None)
    if unbuffered_python:
        env["PYTHONUNBUFFERED"] = "1"
    with tempfile.TemporaryFile() as err:
        p = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, env=env,
                             shell=False, close_fds=True, text=True, errors="replace", bufsize=1)
        timed_out = threading.Event()

        def kill() -> None:
            timed_out.set()
            p.kill()

        killer = threading.Timer(timeout, kill)
        killer.daemon = True
        killer.start()
        tail: List[str] = []
        try:
            assert p.stdout is not None
            for line in p.stdout:
                line = line.rstrip("\r\n")
                tail = (tail + [line])[-20:]
                try:
                    on_line(line)
                except Exception:  # noqa: BLE001
                    pass
            code = p.wait()
        finally:
            killer.cancel()
            if p.poll() is None:
                p.kill()
                p.wait()
        err.seek(0)
        stderr = err.read().decode("utf-8", "replace")
    if timed_out.is_set():
        stderr = (stderr + f"\nkilled after {int(timeout)} s").strip()
    if code != 0:
        raise CommandError(argv, code, stderr or "\n".join(tail))
    return code


def _env(extra: Optional[dict]) -> dict:
    """The fixed environment plus a few named LSXVE_* flags (never PATH or loader variables)."""
    env = dict(_ENV)
    for k, v in (extra or {}).items():
        if not (isinstance(k, str) and k.startswith("LSXVE_") and k.isupper() and isinstance(v, str)) or "\x00" in v:
            raise ValueError("invalid environment variable")
        env[k] = v
    return env


def spawn_on_tty(argv: Sequence[str], tty_fd: int) -> subprocess.Popen:
    """Start an allow-listed interactive command with stdin/stdout/stderr on a pty slave."""
    if tuple(argv[:4]) not in TTY_ALLOWED:
        raise PermissionError(f"command not allowed on a terminal: {argv[:4]}")
    for a in argv:
        if not isinstance(a, str) or "\x00" in a:
            raise ValueError("invalid argument")
    env = dict(_ENV, TERM="xterm-256color")
    return subprocess.Popen(list(argv), stdin=tty_fd, stdout=tty_fd, stderr=tty_fd, env=env, shell=False,
                            close_fds=True)


def which(path: str) -> bool:
    return os.path.exists(path) and os.access(path, os.X_OK)
