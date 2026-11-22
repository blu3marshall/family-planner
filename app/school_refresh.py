#!/usr/bin/env python3
"""Refresh data/<source>.json from a PowerSchool portal via the scraper container.

    python3 school_refresh.py district          # everything for the district student
    python3 school_refresh.py academy grades    # just grades for the academy student

<source> is a key under "schools" in config.json (for example "district" or
"academy"). Each source points at its own portal, credentials file and student.

Run by a timer and by the app's refresh button. Never run inside a web request:
a full scrape is 40-60 seconds of Playwright.

Writes atomically (temp file + os.replace) so the app never reads a half-written
file, and leaves the previous good copy in place if the scrape fails.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent


def load_config() -> dict:
    for name in ("config.json", "config.example.json"):
        path = BASE_DIR / name
        if path.exists():
            return json.loads(path.read_text())
    raise SystemExit("no config.json found; copy config.example.json first")


def refresh(source: str, what: str = "all") -> tuple[dict, Path]:
    full = load_config()
    if source not in full.get("schools", {}):
        raise ValueError(f"unknown source {source!r}; known: {', '.join(full.get('schools', {}))}")
    cfg = full["schools"][source]
    data_dir = BASE_DIR / full.get("data_dir", "data")
    target = data_dir / f"{source}.json"

    cmd = ["docker", "run", "--rm", "--entrypoint", "python3",
           "-v", f"{Path(cfg['credentials']).expanduser()}:/app/credentials.json:ro"]
    # Portal settings (base URL, login path, selectors) can live in the
    # credentials file or be passed here, so one image serves several portals.
    for key, value in (cfg.get("env") or {}).items():
        cmd += ["-e", f"{key}={value}"]
    cmd += [cfg["image"], "-m", cfg.get("cli_module", "powerschool_scraper.cli"), what]
    if cfg.get("student_label"):
        cmd += ["--student", cfg["student_label"]]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=420)
    if proc.returncode != 0:
        raise RuntimeError(
            f"scrape failed (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()[:500]}"
        )
    payload = json.loads(proc.stdout)
    payload["refreshed_at"] = datetime.now(ZoneInfo(full["timezone"])).isoformat(
        timespec="seconds"
    )

    data_dir.mkdir(exist_ok=True)
    handle, tmp = tempfile.mkstemp(dir=data_dir, suffix=".tmp")
    with os.fdopen(handle, "w") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, target)
    return payload, target


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: school_refresh.py <source> [all|grades|assignments|attendance]",
              file=sys.stderr)
        raise SystemExit(2)
    name = sys.argv[1]
    try:
        data, written = refresh(name, sys.argv[2] if len(sys.argv) > 2 else "all")
    except Exception as exc:  # noqa: BLE001 - a timer needs the reason in the journal
        print(f"{name} refresh failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
    courses = len(data.get("grades", {}).get("courses", []))
    missing = [
        a["assignment"] for a in data.get("assignments", [])
        if "missing" in (a.get("flags") or [])
    ]
    print(
        f"ok: {courses} courses, {len(data.get('assignments', []))} assignments, "
        f"{len(missing)} missing -> {written}"
    )
