"""Google Calendar reads for the home app.

READ-ONLY BY DISCIPLINE. Only `events().list()` is ever called; there is no
insert, update or delete path in this module. Use a token minted with the
`calendar.readonly` scope so the token itself enforces that, not just this code.

The filter is the important part. A parent's personal or work calendar is not a
family calendar: it can hold work deadlines, medical appointments and other
private items. So events reach a kid's feed only by matching an allowlist
(`children` and `family_patterns` in config) or by living on a calendar marked
`always_include`. Never by default.

Demo mode reads fake events from sample-data/demo-calendar.json and runs them
through exactly the same classify, dedupe and filter steps.
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
SAMPLE_DIR = BASE_DIR.parent / "sample-data"

_cache: dict[str, Any] = {"at": 0.0, "events": []}
_lock = threading.Lock()


def _service(account: str, cfg: dict):
    # Imported here so demo mode runs without the Google client libraries.
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    token_dir = Path(cfg["google_token_dir"]).expanduser()
    token_file = token_dir / cfg["google_tokens"][account]
    creds = Credentials.from_authorized_user_file(str(token_file))
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _classify(title: str, location: str, cfg: dict) -> list[str]:
    """Who an event belongs to. Empty list means 'not a family event'."""
    text = f"{title} {location}"
    who = [name for name, pattern in cfg["children"].items() if re.search(pattern, text)]
    if not who and any(re.search(p, text) for p in cfg["family_patterns"]):
        who = ["family"]
    return who


def _tag(item: dict, entry: dict, cfg: dict) -> dict:
    """Turn one raw Google-shaped event into a feed entry with visibility set."""
    title = item.get("summary") or "(no title)"
    location = item.get("location") or ""
    who = _classify(title, location, cfg)
    return {
        "title": title,
        "start": item["start"].get("dateTime") or item["start"].get("date"),
        "end": item.get("end", {}).get("dateTime") or item.get("end", {}).get("date"),
        "all_day": "date" in item.get("start", {}),
        "location": location,
        "source": entry["label"],
        "who": who or (["family"] if entry["always_include"] else []),
        # A calendar marked always_include is a family calendar in its
        # entirety; anything else has to earn its place by matching.
        "kid_visible": bool(entry["always_include"] or who),
    }


def _demo_items(entry: dict, tz: ZoneInfo, start: datetime) -> list[dict]:
    """Fake events for one calendar, placed relative to today so the demo stays fresh."""
    path = SAMPLE_DIR / "demo-calendar.json"
    raw = json.loads(path.read_text())
    items = []
    for ev in raw.get("events", []):
        if ev.get("calendar") != entry["label"]:
            continue
        day = start + timedelta(days=int(ev.get("day_offset", 0)))
        if ev.get("all_day"):
            items.append({
                "summary": ev["title"], "location": ev.get("location", ""),
                "start": {"date": day.date().isoformat()},
                "end": {"date": (day + timedelta(days=1)).date().isoformat()},
            })
            continue
        h, m = (int(x) for x in ev.get("start_time", "09:00").split(":"))
        begins = day.replace(hour=h, minute=m)
        ends = begins + timedelta(minutes=int(ev.get("minutes", 60)))
        items.append({
            "summary": ev["title"], "location": ev.get("location", ""),
            "start": {"dateTime": begins.isoformat()},
            "end": {"dateTime": ends.isoformat()},
        })
    return items


def fetch(cfg: dict, demo: bool = False) -> list[dict]:
    """Every event in the horizon, each tagged and marked kid-visible or not."""
    tz = ZoneInfo(cfg["timezone"])
    now = datetime.now(tz)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=cfg["horizon_days"])

    out: list[dict] = []
    for entry in cfg["calendars"]:
        try:
            if demo:
                items = _demo_items(entry, tz, start)
            else:
                items = _service(entry["account"], cfg).events().list(
                    calendarId=entry["id"],
                    timeMin=start.isoformat(),
                    timeMax=end.isoformat(),
                    singleEvents=True,
                    orderBy="startTime",
                    maxResults=250,
                ).execute().get("items", [])
        except Exception as exc:  # noqa: BLE001 - one bad calendar must not blank the page
            out.append({
                "error": f"{entry['label']}: {type(exc).__name__}: {exc}",
                "source": entry["label"], "kid_visible": False, "who": [],
                "title": f"({entry['label']} unavailable)", "start": start.isoformat(),
                "all_day": True, "end": None, "location": "",
            })
            continue
        out.extend(_tag(item, entry, cfg) for item in items)

    out.sort(key=lambda e: (e["start"] or "", e["title"]))
    return _dedupe(out)


def _dedupe(events: list[dict]) -> list[dict]:
    """Collapse mirrored events.

    If family events are copied between calendars (say work and personal), a
    raw merge shows every bus run twice. Same title at the same start is the
    same event; the sources are merged so it is still clear where it came from.
    """
    merged: dict[tuple[str, str], dict] = {}
    for event in events:
        key = (event["title"], event["start"] or "")
        if key in merged:
            existing = merged[key]
            if event["source"] not in existing["sources"]:
                existing["sources"].append(event["source"])
            # Visibility and tags are the union: if either copy qualifies, show it.
            existing["kid_visible"] = existing["kid_visible"] or event["kid_visible"]
            for who in event["who"]:
                if who not in existing["who"]:
                    existing["who"].append(who)
            continue
        merged[key] = {**event, "sources": [event["source"]]}
    return list(merged.values())


def events(profile: str, cfg: dict, demo: bool = False) -> dict:
    """Cached, profile-filtered feed. `Parents` sees everything, kids do not."""
    with _lock:
        age = time.time() - _cache["at"]
        if age > cfg["calendar_cache_seconds"] or not _cache["events"]:
            _cache["events"] = fetch(cfg, demo)
            _cache["at"] = time.time()
        everything = list(_cache["events"])
        cached_age = int(time.time() - _cache["at"])

    if profile == "Parents":
        visible = everything
    else:
        visible = [e for e in everything if e["kid_visible"]]
        if profile in cfg["children"]:
            # A child sees their own events plus whole-family ones, not a
            # sibling's dentist appointment.
            visible = [e for e in visible
                       if profile in e["who"] or "family" in e["who"] or not e["who"]]

    return {
        "profile": profile,
        "generated_at": datetime.now(ZoneInfo(cfg["timezone"])).isoformat(timespec="seconds"),
        "cache_age_seconds": cached_age,
        "withheld_count": len(everything) - len(visible),
        "events": visible,
    }
