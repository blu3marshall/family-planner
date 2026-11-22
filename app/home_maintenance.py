"""Recurring household maintenance, computed from last_done + interval_months.

This module is the record of when each item was last done and how long is
left, so the app can show a countdown and the next date stays correct after a
replacement. Reminders themselves can live wherever you like (a task list or a
repeating calendar event).
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def _add_months(start: date, months: int) -> date:
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    # Clamp for short months: a 31st + 6 months lands on the 30th/28th.
    day = min(start.day, [31, 29 if year % 4 == 0 and (year % 100 or year % 400 == 0)
                          else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
    return date(year, month, day)


def items(source: Path, timezone: str) -> dict:
    if not source.exists():
        return {"items": [], "note": f"{source.name} not present"}

    raw = json.loads(source.read_text())
    today = datetime.now(ZoneInfo(timezone)).date()
    out = []
    for item in raw.get("items", []):
        last = date.fromisoformat(item["last_done"])
        due = _add_months(last, int(item["interval_months"]))
        remaining = (due - today).days
        out.append({
            **item,
            "due": due.isoformat(),
            "days_remaining": remaining,
            "status": "overdue" if remaining < 0 else "due_soon" if remaining <= 30 else "ok",
        })
    out.sort(key=lambda i: i["days_remaining"])
    return {"today": today.isoformat(), "items": out}
