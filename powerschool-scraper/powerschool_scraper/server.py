#!/usr/bin/env python3
"""Optional MCP server for a PowerSchool guardian portal.

Read-only. Chromium runs headless inside this container, signs in with the
mounted credentials, and returns parsed grades and assignments.

Tools
  check_login        -- verify credentials, list students. Leaks no grades.
  list_students      -- names on the guardian account.
  get_grades         -- Grades and Attendance: courses, teachers, term grades.
  get_assignments    -- per-assignment detail behind each term grade.
  get_attendance     -- absences and tardies, plus the daily history grid.
  list_nav           -- the portal's own nav links, for path discovery.
  get_page           -- escape hatch: text (or HTML) of any portal page.
  clear_auth_lock    -- re-arm sign-in after fixing a rejected password.

The auth lock is deliberate. PowerSchool locks a guardian account after a few
bad passwords, so a rejected sign-in disables further attempts in-process
instead of retrying and locking the user out of the real portal.
"""

from __future__ import annotations

import asyncio
import functools
import json
from typing import Any

from mcp.server.fastmcp import FastMCP

from powerschool_scraper.portal import (
    ATTENDANCE_BY_CLASS_PATH,
    ATTENDANCE_PATHS,
    AuthError,
    PortalError,
    Session,
    load_config,
    parse_assignments,
    parse_attendance_by_class,
    parse_attendance_history,
    parse_attendance_legend,
    parse_grades,
)

mcp = FastMCP("powerschool")

_session: Session | None = None
_session_guard = asyncio.Lock()


async def get_session() -> Session:
    global _session
    async with _session_guard:
        if _session is None:
            _session = Session(load_config())
        return _session


def tool(fn):
    """Return errors as text instead of raising.

    mcp 2.x re-wraps a raised exception as a bare 'Error executing tool <name>'
    and loses the message; returning the string keeps the actionable part even
    if this image is ever rebuilt against 2.x.
    """

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except (PortalError, AuthError) as exc:
            return f"Error: {exc}"
        except Exception as exc:  # noqa: BLE001 - surfaced to the model as text
            return f"Error: unexpected {type(exc).__name__}: {exc}"

    return wrapper


def _dump(payload: Any) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False)


@mcp.tool()
@tool
async def check_login() -> str:
    """Verify the stored credentials sign in, and list the students found.

    Returns no grade data -- use this as the cheap smoke test.
    """
    session = await get_session()
    async with session.lock:
        await session.ensure_auth()
        await session.goto_grades()
        roster = await session.students()
        return _dump(
            {
                "ok": True,
                "signed_in_as": session.cfg.username,
                "landed_on": session.url,
                "students": [s["name"] for s in roster],
                "default_student": session.cfg.default_student,
            }
        )


@mcp.tool()
@tool
async def list_students() -> str:
    """List the students visible on the guardian account."""
    session = await get_session()
    async with session.lock:
        await session.goto_grades()
        return _dump({"students": await session.students()})


@mcp.tool()
@tool
async def get_grades(student: str | None = None) -> str:
    """Current grades and attendance for one student.

    Args:
        student: name or partial name. Defaults to default_student in
            credentials.json, else the student already selected in the portal.
    """
    session = await get_session()
    async with session.lock:
        await session.goto_grades()
        selected = await session.select_student(student)
        result = parse_grades(await session.tables())
        result["student"] = selected
        result["source"] = session.url
        return _dump(result)


@mcp.tool()
@tool
async def get_assignments(
    course: str | None = None,
    term: str | None = None,
    student: str | None = None,
) -> str:
    """Assignment-level detail: due date, category, score, and missing/late flags.

    Args:
        course: substring of the course name. Omit for every course.
        term: reporting term such as Q1 or T2. Omit for every term that has a
            linked grade.
        student: name or partial name; defaults as in get_grades.
    """
    session = await get_session()
    async with session.lock:
        await session.goto_grades()
        selected = await session.select_student(student)
        grades = parse_grades(await session.tables())

        targets = []
        for record in grades["courses"]:
            if course and course.lower() not in record["course"].lower():
                continue
            for term_label, cell in record["terms"].items():
                if term and term.lower() != term_label.lower():
                    continue
                if cell.get("link"):
                    targets.append((record["course"], term_label, cell))

        if not targets:
            return _dump(
                {
                    "student": selected,
                    "results": [],
                    "note": (
                        "no linked term grades matched. Filters: "
                        f"course={course!r} term={term!r}. Terms present: "
                        f"{grades['terms_reported']}. A term with no posted "
                        "grade has no assignment link."
                    ),
                }
            )

        results = []
        for course_name, term_label, cell in targets:
            await session.goto(cell["link"])
            # Outcome marks are behind a per-row toggle; without this the Score
            # column reads '--' for every outcome-graded assignment.
            await session.expand_standards()
            tables = await session.tables(wait_for="#scoreTable")
            results.append(
                {
                    "course": course_name,
                    "term": term_label,
                    "term_grade": cell.get("grade"),
                    "term_percent": cell.get("percent"),
                    "assignments": parse_assignments(tables),
                    "source": session.url,
                }
            )
        return _dump({"student": selected, "results": results})


@mcp.tool()
@tool
async def get_attendance(student: str | None = None, history: bool = False) -> str:
    """Attendance: absences and lates per course, or the full daily history.

    Args:
        student: name or partial name; defaults as in get_grades.
        history: False (default) reads Attendance By Class -- the two-week grid
            with per-course Absences and Lates totals. True also opens
            Attendance History for every dated code so far this year, with the
            attendance code legend.

    Some districts call the column 'Lates', others 'Tardies'. Only real codes are returned:
    a blank day means present, so blanks, '.' and '-' are omitted.
    """
    session = await get_session()
    async with session.lock:
        await session.goto(ATTENDANCE_BY_CLASS_PATH)
        selected = await session.select_student(student)
        payload: dict[str, Any] = {
            "student": selected,
            "by_class": parse_attendance_by_class(await session.tables()),
            "by_class_source": session.url,
        }
        if history:
            path = await session.find_nav_path(r"attendance\s*history", ATTENDANCE_PATHS)
            await session.goto(path)
            payload["history"] = parse_attendance_history(await session.tables())
            payload["legend"] = parse_attendance_legend(await session.page_text())
            payload["history_source"] = session.url
        return _dump(payload)


@mcp.tool()
@tool
async def get_page(path: str, as_html: bool = False, student: str | None = None) -> str:
    """Fetch any page on the portal as text. Escape hatch for pages with no parser.

    Use this when a parser returns nothing -- it shows what the portal actually
    served, which is also how the parsers get fixed after a layout change.

    Args:
        path: portal path, e.g. /guardian/attendance.html. Off-host URLs are
            refused.
        as_html: return raw HTML instead of visible text.
        student: name or partial name to select first.
    """
    session = await get_session()
    async with session.lock:
        if student:
            await session.goto_grades()
            await session.select_student(student)
        await session.goto(path)
        body = await session.page_html() if as_html else await session.page_text()
        return _dump({"url": session.url, "as_html": as_html, "content": body})


@mcp.tool()
@tool
async def clear_auth_lock() -> str:
    """Re-arm sign-in after a rejected password, once credentials.json is fixed.

    Also drops the browser so the corrected file is re-read.
    """
    session = await get_session()
    async with session.lock:
        was = session.auth_locked
        session.auth_locked = None
        await session.close()
    global _session
    async with _session_guard:
        _session = None
    return _dump({"cleared": bool(was), "previous_lock": was})


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
