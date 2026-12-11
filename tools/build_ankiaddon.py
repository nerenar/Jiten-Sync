#!/usr/bin/env python3
"""Builds dist/jiten_sync-<version>.ankiaddon, ready to install with Tools → Add-ons → Install from file.

Ships only the add-on's own files: the .py, .json and .md files at the top of jiten_sync/, never a
subfolder. Anki writes the user's settings (meta.json, which holds the API key) and sync state
(user_files/) into the add-on folder, so the build refuses to package them and checks that the
default config carries no key.

    python3 anki-addon/tools/build_ankiaddon.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = os.path.join(ROOT, "jiten_sync")
DIST = os.path.join(ROOT, "dist")

SHIP = {".py", ".json", ".md"}
NEVER = {"meta.json"}


def version() -> str:
    text = open(os.path.join(PACKAGE, "__init__.py"), encoding="utf-8").read()
    match = re.search(r'^__version__ = "([^"]+)"', text, re.M)
    if not match:
        sys.exit("No __version__ in jiten_sync/__init__.py")
    return match.group(1)


def files() -> list[str]:
    # Top level only: the add-on has no subpackages, and folders in there (user_files/, caches,
    # editor or tool folders) are never part of it.
    picked = []
    for name in os.listdir(PACKAGE):
        if not os.path.isfile(os.path.join(PACKAGE, name)) or name.startswith("."):
            continue
        if name in NEVER or os.path.splitext(name)[1] not in SHIP:
            continue
        picked.append(name)
    return sorted(picked)


def check(paths: list[str]) -> None:
    for required in ("__init__.py", "manifest.json", "config.json"):
        if required not in paths:
            sys.exit(f"Missing {required}")
    config = json.load(open(os.path.join(PACKAGE, "config.json"), encoding="utf-8"))
    if config.get("api_key"):
        sys.exit("config.json contains an API key; the shipped default must be empty")
    for entry in (config.get("profiles") or {}).values():
        if isinstance(entry, dict) and entry.get("api_key"):
            sys.exit("config.json contains an API key under profiles; the shipped default must be empty")
    manifest = json.load(open(os.path.join(PACKAGE, "manifest.json"), encoding="utf-8"))
    if manifest.get("package") != "jiten_sync":
        sys.exit("manifest.json package must be jiten_sync")
    for path in paths:
        text = open(os.path.join(PACKAGE, path), encoding="utf-8").read()
        if re.search(r"ak_[A-Za-z0-9_-]{30,}", text):
            sys.exit(f"{path} looks like it contains an API key")


def main() -> None:
    paths = files()
    check(paths)
    os.makedirs(DIST, exist_ok=True)
    out = os.path.join(DIST, f"jiten_sync-{version()}.ankiaddon")
    manifest = json.load(open(os.path.join(PACKAGE, "manifest.json"), encoding="utf-8"))
    manifest["human_version"] = version()  # shown in Anki's add-on list
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in paths:
            # Files go at the root of the archive, which is the .ankiaddon layout Anki expects.
            if path == "manifest.json":
                zf.writestr(path, json.dumps(manifest, indent=4) + "\n")
            else:
                zf.write(os.path.join(PACKAGE, path), path)
    print(f"Built {os.path.relpath(out, ROOT)} ({os.path.getsize(out) // 1024} KB, {len(paths)} files)")
    for path in paths:
        print(f"  {path}")


if __name__ == "__main__":
    main()
