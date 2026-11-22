#!/usr/bin/env python3
"""Home app: a LAN-only Flask page for the family.

Pulls four sources into one page the kids can use on the home wifi:
  * family calendar events, allowlist-filtered (calendar_feed.py)
  * a school-email digest written by a separate nightly job (school-digest.json)
  * grades, assignments and attendance from one or more PowerSchool portals
    (school_refresh.py -> powerschool-scraper container), one file per source
  * recurring household maintenance (home_maintenance.py)

SECURITY POSTURE, stated plainly: there is no authentication. Anyone on the home
network can open this and can select the Parents profile. The profile switch is
a UX convenience, not a boundary. What protects the private material is that the
kid endpoints never return it at all: private calendar events are filtered out
server-side in calendar_feed.py, and parents-only school items are stripped in
/api/school. Nothing is hidden only in the browser.

Nothing here writes to Google. No calendar insert, no email send.

Demo mode (HOME_APP_DEMO=1, or "demo": true in config) serves the fake files in
../sample-data and never scrapes or calls Google.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, abort, jsonify, request, send_from_directory

import calendar_feed
import home_maintenance

BASE_DIR = Path(__file__).resolve().parent
STATIC = BASE_DIR / "static"
SAMPLE_DIR = BASE_DIR.parent / "sample-data"


def _load_config() -> dict:
    for name in ("config.json", "config.example.json"):
        path = BASE_DIR / name
        if path.exists():
            return json.loads(path.read_text())
    raise SystemExit("no config.json found; copy config.example.json first")


CFG = _load_config()
DEMO = os.environ.get("HOME_APP_DEMO", "") not in ("", "0", "false") or bool(CFG.get("demo"))
DATA = SAMPLE_DIR if DEMO else BASE_DIR / CFG.get("data_dir", "data")
TZ = ZoneInfo(CFG["timezone"])
SCHOOLS: dict = CFG.get("schools", {})

app = Flask(__name__, static_folder=None)

# One refresh state per portal: a scrape of one must not block a scrape of another.
_refresh = {name: {"running": False, "last_finished": 0.0, "last_error": None}
            for name in SCHOOLS}
_refresh_lock = threading.Lock()


def _read_json_file(path: Path, stale_after_hours: float) -> dict:
    if not path.exists():
        return {"available": False, "reason": f"{path.name} has not been generated yet",
                "data": None, "stale": True}
    age_hours = (time.time() - path.stat().st_mtime) / 3600
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        return {"available": False, "reason": f"{path.name} is not valid JSON: {exc}",
                "data": None, "stale": True}
    return {
        "available": True,
        "data": data,
        "updated_at": datetime.fromtimestamp(path.stat().st_mtime, TZ).isoformat(timespec="seconds"),
        "age_hours": round(age_hours, 1),
        # Sample files never go stale; that would only confuse a first run.
        "stale": False if DEMO else age_hours > stale_after_hours,
    }


def _grades_by_profile() -> dict:
    """Which school source feeds the Grades tab for each profile."""
    out = {}
    for name, school in SCHOOLS.items():
        if school.get("student_label"):
            out[school["student_label"]] = name
    return out


@app.route("/")
def index():
    return send_from_directory(STATIC, "index.html")


@app.route("/static/<path:path>")
def static_files(path):
    return send_from_directory(STATIC, path)


@app.route("/api/config")
def api_config():
    """Only the bits the browser needs. No credentials, no calendar ids."""
    return jsonify({
        "family_name": CFG.get("family_name", "Family"),
        "children": list(CFG["children"].keys()),
        "profiles": list(CFG["children"].keys()) + ["Parents"],
        "schools": {name: {"label": s.get("label", name), "student": s.get("student_label")}
                    for name, s in SCHOOLS.items()},
        "grades_by_profile": _grades_by_profile(),
        "default_grades_source": next(iter(SCHOOLS), None),
        "timezone": CFG["timezone"],
        "locale": CFG.get("locale", "en-US"),
        "horizon_days": CFG["horizon_days"],
        "demo": DEMO,
    })


@app.route("/api/calendar")
def api_calendar():
    profile = request.args.get("profile", "Parents")
    if profile not in CFG["children"] and profile != "Parents":
        return jsonify({"error": f"unknown profile {profile!r}"}), 400
    try:
        return jsonify(calendar_feed.events(profile, CFG, demo=DEMO))
    except Exception as exc:  # noqa: BLE001 - surface the reason, keep the page alive
        return jsonify({"error": f"{type(exc).__name__}: {exc}", "events": []}), 502


@app.route("/api/school")
def api_school():
    payload = _read_json_file(DATA / "school-digest.json",
                              CFG["school_digest"]["stale_after_hours"])
    if payload["available"] and request.args.get("profile") != "Parents":
        # parents_only carries fees, forms and administrative items.
        payload["data"] = {k: v for k, v in payload["data"].items() if k != "parents_only"}
        payload["parents_only_withheld"] = True
    return jsonify(payload)


@app.route("/api/home")
def api_home():
    return jsonify(home_maintenance.items(DATA / "home-maintenance.json", CFG["timezone"]))


def _school_or_404(source: str) -> dict:
    if source not in SCHOOLS:
        abort(404)
    return SCHOOLS[source]


@app.route("/api/<source>")
def api_grades(source: str):
    """Grades for one school source, e.g. /api/district or /api/academy."""
    school = _school_or_404(source)
    payload = _read_json_file(DATA / f"{source}.json", school["stale_after_hours"])
    with _refresh_lock:
        payload["refreshing"] = _refresh[source]["running"]
        payload["last_refresh_error"] = _refresh[source]["last_error"]
    payload["label"] = school.get("label", source)
    return jsonify(payload)


@app.route("/api/<source>/refresh", methods=["POST"])
def api_grades_refresh(source: str):
    """Kick a background scrape. Rate-limited: the portal is someone else's server."""
    school = _school_or_404(source)
    if DEMO:
        return jsonify({"started": False,
                        "reason": "demo mode: scraping is turned off"}), 409
    minimum = school["min_refresh_interval_seconds"]
    state = _refresh[source]
    with _refresh_lock:
        if state["running"]:
            return jsonify({"started": False, "reason": "a refresh is already running"}), 409
        waited = time.time() - state["last_finished"]
        if waited < minimum:
            return jsonify({
                "started": False,
                "reason": f"last refresh was {int(waited)}s ago; minimum interval is {minimum}s",
            }), 429
        state["running"] = True
        state["last_error"] = None

    def worker():
        try:
            subprocess.run([sys.executable, str(BASE_DIR / "school_refresh.py"), source, "all"],
                           check=True, capture_output=True, text=True, timeout=450)
        except subprocess.CalledProcessError as exc:
            with _refresh_lock:
                state["last_error"] = (exc.stderr or exc.stdout or "").strip()[:400]
        except Exception as exc:  # noqa: BLE001
            with _refresh_lock:
                state["last_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            with _refresh_lock:
                state["running"] = False
                state["last_finished"] = time.time()

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"started": True, "note": "a full scrape takes 40-60 seconds"})


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "demo": DEMO,
                    "now": datetime.now(TZ).isoformat(timespec="seconds")})


if __name__ == "__main__":
    # TLS is optional: a "tls" block in config with cert and key paths turns it on.
    tls = CFG.get("tls") or {}
    ssl_context = (tls["cert"], tls["key"]) if tls.get("cert") and tls.get("key") else None
    host = os.environ.get("HOME_APP_BIND", CFG.get("bind", "127.0.0.1"))
    port = int(os.environ.get("HOME_APP_PORT", CFG.get("port", 7100)))
    app.run(host=host, port=port, threaded=True, ssl_context=ssl_context)
