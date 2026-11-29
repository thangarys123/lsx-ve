#!/usr/bin/env python3
"""Write the update manifest (latest.json) for the LSX-VE web site.

    python build/manifest.py                         -> dist/latest.json
    python build/manifest.py --web ../lsx-ve-web     -> ../lsx-ve-web/update/latest.json

The manifest describes the release in src/lsxve/__init__.py (version + build). LSX-VE hosts read it
from https://<web site>/update/latest.json ("update_url" in /etc/lsxve/lsxve.conf) and show
"Update x.y.z" when it names a newer release. build.py writes dist/latest.json with every ISO build;
publish it on the web site together with the new release.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import bump

ROOT = Path(__file__).resolve().parent.parent
REPO = "https://github.com/thangarys123/lsx-ve"
DOWNLOAD = REPO                                     # the ISO is built from the sources (docs/BUILDING.md)
NOTES = REPO + "/blob/main/CHANGELOG.md"


def manifest() -> dict:
    version, build = bump.current()
    return {"product": "LSX-VE", "version": version, "build": build,
            "released": f"{build[0:4]}-{build[4:6]}-{build[6:8]}", "url": DOWNLOAD, "notes": NOTES}


def write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest(), indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--web", help="the web site folder: writes <folder>/update/latest.json")
    ap.add_argument("--out", default=str(ROOT / "dist" / "latest.json"))
    a = ap.parse_args()
    p = write(Path(a.web) / "update" / "latest.json" if a.web else Path(a.out))
    print(f"{p}: LSX-VE {manifest()['version']} build {manifest()['build']}")


if __name__ == "__main__":
    main()
