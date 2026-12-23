# SPDX-License-Identifier: GPL-2.0-only
"""LSX-VE updates from the GitHub repository.

Every ISO build (build/build.py) also writes an update package (lsx-ve-update-<version>.tar.gz: the
backend, the web console, systemd units and install-lsxve.sh) and the release manifest latest.json.
build/publish.py pushes both to the ``releases`` branch (--release) of https://github.com/thangarys123/lsx-ve,
so hosts read them from raw.githubusercontent.com:

    {"product": "LSX-VE", "version": "1.0.8", "build": "20261129-1530", "released": "2026-11-29",
     "url": "https://github.com/thangarys123/lsx-ve", "notes": "https://.../CHANGELOG.md",
     "package": {"url": "https://raw.githubusercontent.com/.../lsx-ve-update-1.0.8.tar.gz",
                 "sha256": "<64 hex>", "size": 4194304}}

Checking: lsxve-api checks every day at 17:00 host time (update_loop in api/app.py; a host that was
off at 17:00 checks once it is up again) and *Check for updates* checks at once.
The update channel (Manage > Update) is "release" or "beta". Betas are on the ``beta`` branch
(build/publish.py; releases: --release). A host on the beta channel reads both branches and takes the newer one, so it
gets every final release too; without a published beta it sees the releases only. Nothing is downgraded:
back on the release channel, a beta stays until a newer release comes out.

"update_url" in
/etc/lsxve/lsxve.conf points somewhere else, "off" switches checking (and installing) off.

Installing (*Download and install*, a task): lsxve-api downloads the package over HTTPS (certificate
verified, https-only redirects, size limit) into /var/lib/lsxve/update and checks its SHA-256 against
the manifest; lsxve-agent (host/updater.py) checks it again, unpacks it safely, keeps a copy of the
running release, runs install-lsxve.sh and restarts the LSX-VE services. Virtual machines and
containers keep running. Only the LSX-VE software is updated, not the Rocky Linux packages.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from typing import Callable, Optional, Tuple

from .. import PRODUCT, __build__, __version__
from ..common import config

REPO = "https://github.com/thangarys123/lsx-ve"
# Default manifest address: the releases branch of the GitHub repository ("update_url" overrides, "off" disables)
UPDATE_URL = "https://raw.githubusercontent.com/thangarys123/lsx-ve/releases/latest.json"
BETA_URL = "https://raw.githubusercontent.com/thangarys123/lsx-ve/beta/latest.json"
CHANNELS = ("release", "beta")
CHANNEL_FILE = config.STATE_DIR / "update-channel.json"
UPDATE_DIR = config.STATE_DIR / "update"
CACHE_FILE = config.STATE_DIR / "update-check.json"
INSTALL_FILE = UPDATE_DIR / "install.json"          # written by lsxve-agent after an install
HISTORY_FILE = UPDATE_DIR / "history.json"          # every install, kept (tasks are pruned after 90 days)
HISTORY_MAX = 500
TIMEOUT = 10
MAX_BYTES = 64 * 1024                               # manifest
MAX_PACKAGE = 256 * 1024 * 1024                     # update package
CHECK_HOUR = 17                                     # daily automatic check, host time

RE_VERSION = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,6}$")
RE_BUILD = re.compile(r"^\d{8}-\d{4}$")
RE_HTTPS = re.compile(r"^https://[A-Za-z0-9.-]{1,253}(:\d{1,5})?(/[A-Za-z0-9._~%/?=&+#-]*)?$")
RE_SHA256 = re.compile(r"^[0-9a-f]{64}$")
RE_PACKAGE = re.compile(r"^lsx-ve-update-\d{1,4}\.\d{1,4}\.\d{1,6}\.tar\.gz$")


class UpdateError(Exception):
    pass


def url() -> str:
    u = config.load().get("update_url") or UPDATE_URL
    if u == "off":
        return ""
    return u if isinstance(u, str) and RE_HTTPS.match(u) else ""


def enabled() -> bool:
    return bool(url())


def channel_selectable() -> bool:
    """The channels are branches of the GitHub repository: an own "update_url" has none."""
    return url() == UPDATE_URL


def channel() -> str:
    c = _read_json(CHANNEL_FILE).get("channel")
    return "beta" if c == "beta" and channel_selectable() else "release"


def set_channel(name: str) -> None:
    if name not in CHANNELS:
        raise UpdateError("unknown update channel")
    if not channel_selectable():
        raise UpdateError('This host uses its own update source ("update_url"), which has no channels.')
    tmp = CHANNEL_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps({"channel": name}))
        os.replace(tmp, CHANNEL_FILE)
    except OSError as e:
        raise UpdateError(f"the update channel could not be saved: {e}") from None


def _key(version: str, build: str) -> Tuple[Tuple[int, ...], str]:
    return tuple(int(x) for x in version.split(".")), build


def is_newer(version: str, build: str, than_version: str = __version__, than_build: str = __build__) -> bool:
    """True when version/build is a later release than than_version/than_build."""
    return _key(version, build) > _key(than_version, than_build)


def package_name(version: str) -> str:
    return f"lsx-ve-update-{version}.tar.gz"


def parse_changes(data: object) -> list:
    """Release notes of the manifest (build/manifest.py changes()): plain text per version, newest first."""
    out = []
    if not isinstance(data, list):
        return out
    for c in data[:100]:
        if (isinstance(c, dict) and isinstance(c.get("version"), str) and RE_VERSION.match(c["version"])
                and isinstance(c.get("text"), str)):
            b = c.get("build")
            out.append({"version": c["version"], "build": b if isinstance(b, str) and RE_BUILD.match(b) else None,
                        "text": c["text"][:2000]})
    return out


def notes_between(changes: list, after: str, upto: str) -> list:
    """The notes of every release newer than `after` up to and including `upto` (newest first)."""
    v = lambda s: tuple(int(x) for x in s.split("."))
    return [c for c in changes if v(after) < v(c["version"]) <= v(upto)]


def new_notes(latest: dict) -> list:
    """What a release newer than the running one brings. A beta and its final release can have the same version
    (told apart by the build): then the notes of that version."""
    notes = latest.get("changes") or []
    return notes_between(notes, __version__, latest["version"]) or \
        [c for c in notes if c["version"] == latest["version"]]


def parse_manifest(data: object) -> dict:
    """Validate the manifest; only plain values that the UI may show or the updater needs are kept."""
    if not isinstance(data, dict) or data.get("product") != PRODUCT:
        raise UpdateError("the manifest is not an LSX-VE release manifest")
    ver, build = data.get("version"), data.get("build")
    if not isinstance(ver, str) or not RE_VERSION.match(ver):
        raise UpdateError("the manifest has no valid version")
    if not isinstance(build, str) or not RE_BUILD.match(build):
        raise UpdateError("the manifest has no valid build")
    out = {"version": ver, "build": build}
    for k in ("url", "notes"):
        val = data.get(k)
        out[k] = val if isinstance(val, str) and RE_HTTPS.match(val) else None
    out["reboot"] = data.get("reboot") is True          # the release needs a restart of the host
    out["changes"] = parse_changes(data.get("changes"))
    from . import rpms as _rpms
    try:                                                 # Rocky Linux / EPEL updates (host/rpms.py)
        out["rpms"] = _rpms.parse(data.get("rpms"))
        out["install"] = _rpms.parse_names(data.get("install"))
    except Exception as e:   # noqa: BLE001 - ValidationError: keep the release, drop the broken list
        out["rpms"], out["install"] = [], []
        out["rpms_error"] = str(e)[:200]
    rel = data.get("released")
    out["released"] = rel if isinstance(rel, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", rel) else None
    pkg = data.get("package")
    out["package"] = None
    if isinstance(pkg, dict):
        purl, sha, size = pkg.get("url"), pkg.get("sha256"), pkg.get("size")
        if (isinstance(purl, str) and RE_HTTPS.match(purl) and purl.rsplit("/", 1)[-1] == package_name(ver)
                and isinstance(sha, str) and RE_SHA256.match(sha)
                and isinstance(size, int) and not isinstance(size, bool) and 0 < size <= MAX_PACKAGE):
            out["package"] = {"url": purl, "sha256": sha, "size": size, "file": package_name(ver)}
    return out


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    """GitHub answers some downloads with a redirect: follow it, but never to plain http."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not RE_HTTPS.match(newurl):
            raise UpdateError(f"refusing a redirect to a non-https address ({newurl[:80]})")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(u: str, accept: str, timeout: float = TIMEOUT):
    if not RE_HTTPS.match(u):
        raise UpdateError("the update address must be an https:// URL")
    req = urllib.request.Request(u, headers={"User-Agent": f"{PRODUCT}/{__version__}", "Accept": accept,
                                             "Cache-Control": "no-cache"})
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context()),
                                         _HttpsOnly())   # certificate and host name are verified
    return opener.open(req, timeout=timeout)


RE_RAW = re.compile(r"^https://raw\.githubusercontent\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_./-]+)$")


def api_url(u: str) -> Optional[str]:
    """raw.githubusercontent.com is a CDN that keeps a file for up to 5 minutes (max-age=300, a query
    string does not bypass it), so a release published a minute ago would not be seen. The GitHub
    contents API answers from the repository at once; the raw address stays the fallback."""
    m = RE_RAW.match(u)
    if not m:
        return None
    owner, repo, ref, path = m.groups()
    return f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={ref}"


def _fetch(u: str) -> dict:
    api = api_url(u)
    if api:
        try:
            return _fetch_one(api, "application/vnd.github.raw+json")
        except (UpdateError, OSError, ValueError):
            pass   # rate limit (60/h without a token) or API trouble: read the raw file instead
    return _fetch_one(u, "application/json")


def _newest() -> dict:
    """The newest release of this host's channel; "channel" says where it comes from."""
    rel = dict(parse_manifest(_fetch(url())), channel="release")
    if channel() != "beta":
        return rel
    try:
        beta = dict(parse_manifest(_fetch(BETA_URL)), channel="beta")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        return rel                                       # no beta has been published
    return beta if is_newer(beta["version"], beta["build"], rel["version"], rel["build"]) else rel


def _fetch_one(u: str, accept: str) -> dict:
    with _open(u, accept) as r:
        body = r.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise UpdateError("the manifest is too large")
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError as e:
        raise UpdateError(f"the manifest is not valid JSON: {e}") from None


def _read_json(path) -> dict:
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_cache() -> dict:
    return _read_json(CACHE_FILE)


# -- schedule: every day at CHECK_HOUR:00 host time ------------------------------------------------
def _last_slot(now: float) -> float:
    """The most recent CHECK_HOUR:00 at or before now."""
    t = _dt.datetime.fromtimestamp(now)
    slot = t.replace(hour=CHECK_HOUR, minute=0, second=0, microsecond=0)
    if slot > t:
        slot -= _dt.timedelta(days=1)
    return slot.timestamp()


def next_check(now: Optional[float] = None) -> float:
    now = time.time() if now is None else now
    t = _dt.datetime.fromtimestamp(_last_slot(now)) + _dt.timedelta(days=1)
    return t.timestamp()


def due(now: Optional[float] = None) -> bool:
    """True when the automatic check should run: no check since the last CHECK_HOUR:00."""
    if not enabled():
        return False
    now = time.time() if now is None else now
    last = _read_cache().get("checked")
    if not isinstance(last, (int, float)) or last > now:
        return True
    return last < _last_slot(now)


# -- update history (Manage > Update > View update history) -----------------------------------------
def history() -> list:
    h = _read_json(HISTORY_FILE).get("entries")
    return [e for e in h if isinstance(e, dict)] if isinstance(h, list) else []


def add_history(entries: list) -> None:
    """Record installed (or failed) updates, newest first; one entry per task and kind."""
    keep = {(e.get("id"), e.get("kind")) for e in entries}
    rows = entries + [e for e in history() if (e.get("id"), e.get("kind")) not in keep]
    rows.sort(key=lambda e: e.get("time") or 0, reverse=True)
    try:
        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = HISTORY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"entries": rows[:HISTORY_MAX]}))
        os.replace(tmp, HISTORY_FILE)
    except OSError:
        pass


# -- status / check ----------------------------------------------------------------------------------
def status() -> dict:
    """What the web UI shows: the running version and the result of the last check."""
    st = {"product": PRODUCT, "version": __version__, "build": __build__, "enabled": enabled(),
          "checked": None, "latest": None, "available": False, "installable": False, "error": None,
          "source": url() or None, "repo": REPO, "schedule": f"daily at {CHECK_HOUR:02d}:00", "next_check": None,
          "last_install": _read_json(INSTALL_FILE) or None, "reboot_pending": False, "reboot_reasons": [],
          "rpm_updates": {"count": 0, "kernel": None, "pending": []}, "lsxve_available": False,
          "changes": [], "current_notes": None, "channel": channel(), "channel_selectable": channel_selectable(),
          "beta_installed": False}
    # a restart is pending when the last install asked for one and the host has not booted since;
    # LSX-VE never restarts the host itself, the administrator does (Manage > Update > Restart now)
    # the newest install attempt failed (one task writes all its entries with one time): Manage > Update shows
    # the red exclamation badge until an install succeeds
    h = history()
    newest = [e for e in h if e.get("time") == h[0].get("time")] if h else []
    bad = [e for e in newest if e.get("ok") is False]
    st["last_failed"] = {"time": bad[0].get("time"), "error": bad[0].get("error") or "",
                         "title": bad[0].get("title") or ""} if bad else None
    li = st["last_install"] or {}
    if li.get("reboot_required") and isinstance(li.get("installed"), (int, float)):
        from . import hardware
        try:
            booted = hardware.boot_time()
        except Exception:   # noqa: BLE001 - no /proc/uptime (development mode)
            booted = 0.0
        st["reboot_pending"] = booted < li["installed"]
        st["reboot_reasons"] = [r for r in (li.get("reboot_reasons") or []) if isinstance(r, str)][:10]
        st["hostname"] = hardware.hostname()
    c = _read_cache()
    # the running release came from the beta channel - unless the same build was released since
    lt = c.get("latest") if isinstance(c.get("latest"), dict) else {}
    st["beta_installed"] = li.get("channel") == "beta" and (li.get("version"), li.get("build")) == (__version__, __build__) \
        and not (lt.get("channel") == "release" and (lt.get("version"), lt.get("build")) == (__version__, __build__))
    # a newer installed kernel than the running one (from the last package check): it runs after a restart
    ks = (c.get("rpm_state") or {}).get("kernel_state") or {}
    running = os.uname().release if hasattr(os, "uname") else ""     # no uname: development mode on Windows
    if ks.get("restart_needed") and ks.get("newest") and running and ks["newest"] != running:
        from . import hardware
        st["reboot_pending"] = True
        st["reboot_reasons"] = list(dict.fromkeys(st["reboot_reasons"] + [f"Linux kernel {ks['newest']}"]))
        st["hostname"] = hardware.hostname()
    if not enabled():
        st["message"] = 'Updates are switched off on this host ("update_url": "off").'
        return st
    st["next_check"] = next_check()
    latest = c.get("latest") if isinstance(c.get("latest"), dict) else None
    st.update({"checked": c.get("checked"), "latest": latest, "error": c.get("error")})
    if latest:
        newer = is_newer(latest["version"], latest["build"])
        rs = c.get("rpm_state") if isinstance(c.get("rpm_state"), dict) else {}
        pend = [r for r in (rs.get("pending") or []) if isinstance(r, dict)]
        miss = [n for n in (rs.get("missing") or []) if isinstance(n, str)]
        st["rpm_updates"] = {"count": len(pend) + len(miss), "updates": len(pend), "missing": miss[:200],
                             "kernel": rs.get("kernel"), "pending": pend[:200],
                             "error": rs.get("error")}
        st["lsxve_available"] = newer
        notes = latest.get("changes") or []
        st["changes"] = new_notes(latest) if newer else []   # what's new
        st["current_notes"] = next((c for c in notes if c["version"] == __version__), None)  # this release
        st["available"] = newer or bool(pend)
        st["installable"] = (newer and bool(latest.get("package"))) or bool(pend)
    return st


def check(now: Optional[float] = None, rpm_probe: Optional[Callable[..., dict]] = None) -> dict:
    """Ask the update source for the latest release (only when enabled) and remember the answer.

    rpm_probe (lsxve-agent "host.rpm_status") says which of the release's Rocky Linux / EPEL packages
    this host has in an older version."""
    if not enabled():
        raise UpdateError('Updates are switched off on this host ("update_url": "off").')
    entry: dict = {"checked": now or time.time(), "latest": None, "error": None}
    try:
        entry["latest"] = _newest()
    except (UpdateError, OSError, ValueError) as e:
        entry["error"] = str(e)[:300]
    if rpm_probe is not None:
        try:
            lt = entry["latest"] or {}
            entry["rpm_state"] = rpm_probe(lt.get("rpms") or [], lt.get("install") or [])
        except Exception as e:   # noqa: BLE001 - agent unavailable: report it, keep the LSX-VE check
            entry["rpm_state"] = {"pending": [], "kernel": None, "error": str(e)[:200]}
    try:
        CACHE_FILE.write_text(json.dumps(entry))
    except OSError:
        pass
    return status()


# -- download ----------------------------------------------------------------------------------------
def download(pkg: dict, progress: Optional[Callable[[int, str], None]] = None) -> str:
    """Download the update package into UPDATE_DIR and verify size and SHA-256. Returns the file name."""
    name = pkg["file"]
    if not RE_PACKAGE.match(name):
        raise UpdateError("invalid update package name")
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    dest = UPDATE_DIR / name
    part = UPDATE_DIR / (name + ".part")
    h = hashlib.sha256()
    got = 0
    try:
        with _open(pkg["url"], "application/octet-stream", timeout=60) as r, open(part, "wb") as f:
            last = -1
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                if got > pkg["size"] or got > MAX_PACKAGE:
                    raise UpdateError("the update package is larger than the manifest says")
                h.update(chunk)
                f.write(chunk)
                pct = int(got * 100 / pkg["size"])
                if progress and pct != last:
                    last = pct
                    progress(pct, f"Downloading {name}: {got // 1048576} / {pkg['size'] // 1048576 or 1} MiB")
            f.flush()
            os.fsync(f.fileno())
        if got != pkg["size"]:
            raise UpdateError(f"the update package is incomplete ({got} of {pkg['size']} bytes)")
        if h.hexdigest() != pkg["sha256"]:
            raise UpdateError("the update package does not match the SHA-256 checksum of the manifest")
        os.chmod(part, 0o640)
        os.replace(part, dest)
    except urllib.error.HTTPError as e:
        raise UpdateError(f"download failed: HTTP {e.code} from {pkg['url']}") from None
    except (OSError, urllib.error.URLError) as e:
        raise UpdateError(f"download failed: {e}") from None
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
    return name
