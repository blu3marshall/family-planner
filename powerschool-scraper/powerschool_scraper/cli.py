#!/usr/bin/env python3
"""Command-line dump of a PowerSchool guardian portal as one JSON document.

Exists so non-MCP consumers (the home app) can reuse this package
instead of reimplementing the scrape. Every parser here is imported from
portal.py -- there is no second copy of the parsing logic.

    python3 -m powerschool_scraper.cli all            # grades + assignments + attendance
    python3 -m powerschool_scraper.cli grades
    python3 -m powerschool_scraper.cli attendance --student Sam

Exit status is 1 on failure, with the reason on stderr, so a caller can tell a
failed scrape from an empty term.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from powerschool_scraper.portal import (
    ATTENDANCE_BY_CLASS_PATH,
    ATTENDANCE_PATHS,
    PortalError,
    Session,
    load_config,
    parse_assignments,
    parse_attendance_by_class,
    parse_attendance_history,
    parse_attendance_legend,
    parse_grades,
)



async def collect(what: str, student: str | None) -> dict:
    cfg = load_config()
    session = Session(cfg)
    out: dict = {"fetched_at": datetime.now(ZoneInfo(cfg.timezone)).isoformat(timespec="seconds")}
    try:
        await session.ensure_auth()

        if what in {"grades", "assignments", "all"}:
            await session.goto_grades()
            out["student"] = await session.select_student(student)
            grades = parse_grades(await session.tables())
            if what in {"grades", "all"}:
                out["grades"] = grades

            if what in {"assignments", "all"}:
                # The same assignment is linked under several terms (S1 and Y1),
                # so collapse on (course, assignment) and keep the term list.
                flat: dict[tuple[str, str], dict] = {}
                for course in grades["courses"]:
                    for term, cell in course["terms"].items():
                        if not cell.get("link"):
                            continue
                        await session.goto(cell["link"])
                        # The 1-4 outcome marks are not in the DOM until each
                        # assignment's stems panel is opened. See
                        # Session.expand_standards.
                        await session.expand_standards()
                        for item in parse_assignments(
                            await session.tables(wait_for="#scoreTable")
                        ):
                            key = (course["course"], item.get("assignment") or "")
                            record = flat.setdefault(
                                key,
                                {**item, "course": course["course"], "terms": []},
                            )
                            if term not in record["terms"]:
                                record["terms"].append(term)
                out["assignments"] = sorted(
                    flat.values(),
                    key=lambda a: (a.get("due_date") or "", a["course"]),
                )

        if what in {"attendance", "all"}:
            await session.goto(ATTENDANCE_BY_CLASS_PATH)
            selected = await session.select_student(student)
            out.setdefault("student", selected)
            attendance = {"by_class": parse_attendance_by_class(await session.tables())}
            path = await session.find_nav_path(r"attendance\s*history", ATTENDANCE_PATHS)
            await session.goto(path)
            attendance["history"] = parse_attendance_history(await session.tables())
            attendance["legend"] = parse_attendance_legend(await session.page_text())
            out["attendance"] = attendance
    finally:
        await session.close()
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("what", choices=["grades", "assignments", "attendance", "all"])
    parser.add_argument("--student", default=None, help="name or partial name")
    args = parser.parse_args()
    try:
        payload = asyncio.run(collect(args.what, args.student))
    except (PortalError, Exception) as exc:  # noqa: BLE001 - reported, not swallowed
        print(f"powerschool cli failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    json.dump(payload, sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
