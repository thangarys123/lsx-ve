"""Update check against the LSX-VE web site.

The check reads a small JSON manifest over HTTPS (certificate verified) and compares it with the
running version and build. It only *reports* a newer release; it never downloads or installs
anything. The address is UPDATE_URL (the LSX-VE web site); "update_url" in /etc/lsxve/lsxve.conf
overrides it, and "update_url": "off" switches the check off. While it is off the check is switched off: status() says so and check() makes no network request,
so the web UI shows the update card as switched off. When it is on, lsxve-api checks once a
day (update_loop in api/app.py) and *Check for updates* checks at once.

The manifest is written by build/manifest.py (every ISO build puts one into dist/) and published
by the LSX-VE web site as update/latest.json:

    {"product": "LSX-VE", "version": "1.0.4", "build": "20261205-0930",
     "released": "2026-12-05", "url": "https://<site>/download", "notes": "https://<site>/changelog"}
"""
from __future__ import annotations

import json
import re
import ssl
import time
import urllib.request
from typing import Optional, Tuple

from .. import PRODUCT, __build__, __version__
from ..common import config

# Default address of the manifest on the LSX-VE web site ("update_url" in lsxve.conf overrides it; "off" disables)
UPDATE_URL = "https://lsxve.foghost-liberec.eu/update/latest.json"
CACHE_FILE = config.STATE_DIR / "update-check.json"
TIMEOUT = 10
MAX_BYTES = 64 * 1024

RE_VERSION = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,6}$")
RE_BUILD = re.compile(r"^\d{8}-\d{4}$")
RE_HTTPS = re.compile(r"^https://[A-Za-z0-9.-]{1,253}(:\d{1,5})?(/[A-Za-z0-9._~%/?=&+#-]*)?$")
CHECK_EVERY = 24 * 3600


class UpdateError(Exception):
    pass


def url() -> str:
    u = config.load().get("update_url") or UPDATE_URL
    if u == "off":
        return ""
    return u if isinstance(u, str) and RE_HTTPS.match(u) else ""


def enabled() -> bool:
    return bool(url())


def _key(version: str, build: str) -> Tuple[Tuple[int, ...], str]:
    return tuple(int(x) for x in version.split(".")), build


def is_newer(version: str, build: str, than_version: str = __version__, than_build: str = __build__) -> bool:
    """True when version/build is a later release than than_version/than_build."""
    return _key(version, build) > _key(than_version, than_build)


def parse_manifest(data: object) -> dict:
    """Validate the manifest; only plain values that the UI may show are kept."""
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
    rel = data.get("released")
    out["released"] = rel if isinstance(rel, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", rel) else None
    return out


def _fetch(url: str) -> dict:
    if not RE_HTTPS.match(url):
        raise UpdateError("the update address must be an https:// URL")
    req = urllib.request.Request(url, headers={"User-Agent": f"{PRODUCT}/{__version__}", "Accept": "application/json"})
    ctx = ssl.create_default_context()   # certificate and host name are verified
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as r:   # noqa: S310 (https only, checked above)
        body = r.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise UpdateError("the manifest is too large")
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError as e:
        raise UpdateError(f"the manifest is not valid JSON: {e}") from None


def _read_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def status() -> dict:
    """What the web UI shows: the running version and the result of the last check."""
    st = {"product": PRODUCT, "version": __version__, "build": __build__, "enabled": enabled(),
          "checked": None, "latest": None, "available": False, "error": None, "source": url() or None}
    if not enabled():
        st["message"] = 'The automatic update check is switched off on this host ("update_url": "off").'
        return st
    c = _read_cache()
    latest = c.get("latest") if isinstance(c.get("latest"), dict) else None
    st.update({"checked": c.get("checked"), "latest": latest, "error": c.get("error")})
    if latest:
        st["available"] = is_newer(latest["version"], latest["build"])
    return st


def check(now: Optional[float] = None) -> dict:
    """Ask the web site for the latest release (only when enabled) and remember the answer."""
    if not enabled():
        raise UpdateError('The automatic update check is switched off on this host ("update_url": "off").')
    entry: dict = {"checked": now or time.time(), "latest": None, "error": None}
    try:
        entry["latest"] = parse_manifest(_fetch(url()))
    except (UpdateError, OSError, ValueError) as e:
        entry["error"] = str(e)[:300]
    try:
        CACHE_FILE.write_text(json.dumps(entry))
    except OSError:
        pass
    return status()


def due(now: Optional[float] = None) -> bool:
    """True when the daily automatic check should run now."""
    if not enabled():
        return False
    last = _read_cache().get("checked")
    return not isinstance(last, (int, float)) or (now or time.time()) - last >= CHECK_EVERY
