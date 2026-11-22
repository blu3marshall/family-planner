"""Playwright driver for a PowerSchool guardian (parent) portal.

Why a real browser and not `requests`: the sign-in form at /public/home.html
does NOT post the password. `doPCASLogin()` (loaded from
/admin/javascript/md5.js) hashes it client-side into the hidden `dbpw` field
and blanks `pw` before the POST. Replicating that hash by hand is possible but
brittle -- PowerSchool has changed the scheme before. Letting Chromium run the
page's own JavaScript means the hashing is always whatever the district is
currently serving.

Nothing district-specific is hard-coded. The portal base URL, sign-in path,
student picker selectors, timezone and locale all come from credentials.json
or environment variables (see load_config).

Everything here is READ-ONLY against the portal. There is no tool that submits
a form other than the sign-in form itself.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from playwright.async_api import Error as PWError
from playwright.async_api import TimeoutError as PWTimeout
from playwright.async_api import async_playwright

DEFAULT_LOGIN_PATH = "/public/home.html"

# Some district portals split what stock PowerSchool combines on one page. /guardian/home.html is ATTENDANCE ("Attendance By Class") and
# /guardian/grades.html is "Assignments & Grades". home.html is kept as a
# fallback only because it also carries a course list.
GRADES_PATHS = ("/guardian/grades.html", "/guardian/home.html")
ATTENDANCE_BY_CLASS_PATH = "/guardian/home.html"

# Attendance History. /guardian/attendance.html is the usual path; the others are fallbacks for a PowerSchool upgrade that moves it.
ATTENDANCE_PATHS = (
    "/guardian/attendance.html",
    "/guardian/attendancehistory.html",
    "/guardian/myattendance.html",
)

# PowerSchool idles a guardian session out server-side. Re-authenticate rather
# than trust a stale cookie; a wrong guess here shows up as a silent bounce to
# the login page mid-scrape.
SESSION_TTL_SECONDS = 600

# Cap on text returned by get_page so a surprise page cannot flood the context.
MAX_PAGE_CHARS = 20000

class PortalError(RuntimeError):
    """Anything that went wrong talking to the portal."""


class AuthError(PortalError):
    """Credentials were rejected. Never retried automatically -- see below."""


@dataclass
class Config:
    base_url: str
    username: str
    password: str
    default_student: str | None
    timeout_ms: int
    headless: bool
    login_path: str = DEFAULT_LOGIN_PATH
    student_selectors: tuple[str, ...] = ()
    grades_table_class: str = ""
    timezone: str = "America/Denver"
    locale: str = "en-US"


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    cred_path = Path(path or os.environ.get("POWERSCHOOL_CREDENTIALS", "/app/credentials.json"))
    if not cred_path.exists():
        raise PortalError(
            f"credentials file not found at {cred_path}. Copy "
            "credentials.example.json to credentials.json and fill in username "
            "and password."
        )
    if cred_path.is_dir():
        # Classic Docker trap: a -v bind mount whose host-side file is missing
        # gets created as a root-owned directory.
        raise PortalError(
            f"{cred_path} is a directory, not a file. Docker created it because "
            "the host-side path in the -v mount did not exist. Remove it, create "
            "credentials.json on the host, then restart."
        )
    try:
        raw = json.loads(cred_path.read_text())
    except json.JSONDecodeError as exc:
        raise PortalError(f"{cred_path} is not valid JSON: {exc}") from exc

    username = (raw.get("username") or "").strip()
    password = raw.get("password") or ""
    if not username or not password:
        raise PortalError(
            f"username and password are both required in {cred_path}; "
            "one or both are still empty."
        )

    def setting(key: str, env: str, default: Any = None) -> Any:
        """Environment variable wins over the file, so one image serves many portals."""
        value = os.environ.get(env)
        if value not in (None, ""):
            return value
        value = raw.get(key)
        return default if value in (None, "") else value

    base_url = str(setting("base_url", "POWERSCHOOL_BASE_URL", "")).rstrip("/")
    if not base_url.startswith(("https://", "http://")):
        raise PortalError(
            "base_url is required (credentials.json or POWERSCHOOL_BASE_URL), "
            "e.g. https://yourdistrict.powerschool.com"
        )
    login_path = str(setting("login_path", "POWERSCHOOL_LOGIN_PATH", DEFAULT_LOGIN_PATH))
    if not login_path.startswith("/"):
        login_path = "/" + login_path
    selectors = setting("student_selectors", "POWERSCHOOL_STUDENT_SELECTORS",
                        list(DEFAULT_STUDENT_SELECTORS))
    if isinstance(selectors, str):
        # Semicolon-separated, because a CSS selector may itself contain commas.
        selectors = [s.strip() for s in selectors.split(";") if s.strip()]
    default_student = (raw.get("default_student") or "").strip() or None
    try:
        timeout_ms = int(float(raw.get("timeout_seconds", 45)) * 1000)
    except (TypeError, ValueError):
        raise PortalError("timeout_seconds must be a number") from None

    global _GRADES_CLS
    _GRADES_CLS = str(setting("grades_table_class", "POWERSCHOOL_GRADES_TABLE_CLASS", ""))
    return Config(
        base_url=base_url,
        username=username,
        password=password,
        default_student=default_student,
        timeout_ms=timeout_ms,
        headless=bool(raw.get("headless", True)),
        login_path=login_path,
        student_selectors=tuple(selectors),
        grades_table_class=_GRADES_CLS,
        timezone=str(setting("timezone", "POWERSCHOOL_TIMEZONE", "America/Denver")),
        locale=str(setting("locale", "POWERSCHOOL_LOCALE", "en-US")),
    )


# JavaScript table extractor. One evaluate() call is far less brittle than
# driving locators cell by cell, and it captures what the parsers need beyond
# text:
#   * colspan/rowspan, because many PowerSchool tables have a TWO-ROW header
#   * the th `title`, which is where the real date lives ("Mon, Aug 31, 2026 : A")
#   * cell class names, which is how the Angular assignment table is read
#   * per-cell flag state: PowerSchool renders assignment flags as <div class="ps-icon">
#     that only exists when the flag is set, labelled by a sibling
#     .screen_readers_only span that is ALWAYS present. Reading the text alone
#     would report every assignment as collected+late+missing+absent.
_EXTRACT_TABLES_JS = r"""
(selector) => {
  const visible = (el) => !!(el.offsetParent || el.getClientRects().length);
  const clean = (t) => (t || '').replace(/\u00a0/g, ' ').trim();
  return Array.from(document.querySelectorAll(selector)).map((table) => ({
    className: table.className || '',
    id: table.id || '',
    caption: table.caption ? clean(table.caption.innerText) : '',
    rows: Array.from(table.rows).map((row) => Array.from(row.cells).map((cell) => {
      const icons = Array.from(cell.querySelectorAll(
        '[class*="ps-icon"], [class*="tt-"], img')).filter(visible);
      const sr = cell.querySelector('.screen_readers_only');
      return {
        text: clean(cell.innerText),
        lines: (cell.innerText || '').split('\n').map(clean).filter((l) => l),
        header: cell.tagName === 'TH',
        cls: cell.className || '',
        // Row identity, because the assignment table encodes the parent/child
        // relationship in the <tr> and not in any cell: an assignment is
        // tr#assignmentsection_<id>, its outcome marks are the following
        // tr.sub.standard#assignmentstandard_<id>_<CODE>.
        rowCls: row.className || '',
        rowId: row.id || '',
        title: cell.getAttribute('title') || '',
        colspan: cell.colSpan || 1,
        rowspan: cell.rowSpan || 1,
        srLabel: sr ? clean(sr.textContent) : '',
        iconCount: icons.length,
        links: Array.from(cell.querySelectorAll('a'))
          .map((a) => ({ text: clean(a.innerText), href: a.getAttribute('href') || '' }))
          .filter((l) => l.href),
      };
    })),
  }));
}
"""

# A common student picker is <ul id="students-list"> whose anchors are
# javascript:switchStudent(<id>) -- NOT hrefs to follow. ul.tabs#nav-secondary is
# the content tab bar (Attendance / Assignments & Grades / Stems) and must never
# be mistaken for students, which is exactly what a bare 'ul.tabs li a' did.
# Defaults only; override with student_selectors / POWERSCHOOL_STUDENT_SELECTORS.
DEFAULT_STUDENT_SELECTORS = [
    "ul#students-list li a",
    "#students-list a",
    "ul#student-tabs li a",
    "#studentTabs a",
]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _squash(text: str) -> str:
    return _norm(text).lower()


class Session:
    """One authenticated browser session, reused across tool calls.

    Uses Playwright's async API because FastMCP runs tools inside an asyncio
    loop, and the sync API refuses to start in a thread that already has one.

    Serialised by an asyncio lock: Chromium is driven from a single page, so two
    concurrent tool calls would otherwise navigate each other's page out from
    under them.
    """

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.lock = asyncio.Lock()
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._authenticated_at = 0.0
        self._current_student: str | None = None
        # Set once credentials are actively rejected. PowerSchool locks a
        # guardian account after a handful of bad attempts, so a retry loop here
        # would lock the user out of the real portal too. Fail closed and make
        # the human fix the file.
        self.auth_locked: str | None = None

    # -- lifecycle -----------------------------------------------------------

    async def _start_browser(self) -> None:
        if self._page is not None:
            return
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=self.cfg.headless,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        self._context = await self._browser.new_context(
            viewport={"width": 1400, "height": 1000},
            locale=self.cfg.locale,
            timezone_id=self.cfg.timezone,
        )
        self._context.set_default_timeout(self.cfg.timeout_ms)
        self._page = await self._context.new_page()

    async def close(self) -> None:
        for closer in (self._context, self._browser):
            try:
                if closer is not None:
                    await closer.close()
            except Exception:
                pass
        try:
            if self._pw is not None:
                await self._pw.stop()
        except Exception:
            pass
        self._pw = self._browser = self._context = self._page = None
        self._authenticated_at = 0.0
        self._current_student = None

    # -- auth ----------------------------------------------------------------

    async def _on_login_page(self) -> bool:
        try:
            return (await self._page.locator("#fieldAccount").count()) > 0
        except PWError:
            return False

    async def _login(self) -> None:
        if self.auth_locked:
            raise AuthError(self.auth_locked)

        page = self._page
        try:
            await self._navigate(self.cfg.base_url + self.cfg.login_path)
            await page.wait_for_selector("#fieldAccount", state="visible")
        except PWTimeout as exc:
            raise PortalError(
                f"sign-in page at {self.cfg.base_url + self.cfg.login_path} did not load "
                f"within {self.cfg.timeout_ms // 1000}s: {exc}"
            ) from exc

        await page.fill("#fieldAccount", self.cfg.username)
        await page.fill("#fieldPassword", self.cfg.password)
        # The button's submit handler is doPCASLogin(), which does the hashing.
        await page.click("#btn-enter-sign-in")
        try:
            await page.wait_for_load_state("domcontentloaded")
        except PWTimeout:
            pass

        if await self._on_login_page():
            message = await self._login_error_text()
            self.auth_locked = (
                f"sign-in rejected: {message}. Not retrying -- repeated bad "
                "attempts lock the guardian account. Fix credentials.json, then "
                "call clear_auth_lock (or restart the server)."
            )
            raise AuthError(self.auth_locked)

        if "/guardian/" not in page.url:
            heading = await self._first_text(["h1", "h2", ".feedback-alert", "#content"])
            raise PortalError(
                "sign-in did not land in the guardian portal. Landed on "
                f"{page.url} showing: {heading!r}. If this is a 2FA or "
                "verify-your-identity step, it has to be completed by hand once "
                "(see README: headed mode)."
            )

        self._authenticated_at = time.monotonic()
        self._current_student = None

    async def _login_error_text(self) -> str:
        candidates = [
            ".feedback-alert",
            "#login-error",
            ".error",
            "#content .box-round",
        ]
        text = await self._first_text(candidates)
        return text or "no error message shown on the page"

    async def _first_text(self, selectors: list[str]) -> str:
        for sel in selectors:
            try:
                loc = self._page.locator(sel).first
                if await loc.count() > 0:
                    text = _norm(await loc.inner_text())
                    if text:
                        return text[:400]
            except PWError:
                continue
        return ""

    def _stale(self) -> bool:
        return (
            self._authenticated_at == 0.0
            or (time.monotonic() - self._authenticated_at) > SESSION_TTL_SECONDS
        )

    async def ensure_auth(self) -> None:
        if self.auth_locked:
            raise AuthError(self.auth_locked)
        await self._start_browser()
        if self._stale():
            await self._login()

    # -- navigation ----------------------------------------------------------

    async def _navigate(self, url: str) -> None:
        """goto() that tolerates the portal redirecting mid-navigation.

        Some portals bounce the post-login landing page to /guardian/customapps.html,
        and Playwright reports that server-side redirect as
        'Navigation ... is interrupted by another navigation'. Waiting for the
        interrupting navigation to settle and asking again is the fix; if the
        portal insists on redirecting, the caller sees the final URL and decides.
        """
        target = url.split("?")[0].rstrip("/")
        last: Exception | None = None
        for attempt in range(3):
            try:
                await self._page.goto(url, wait_until="domcontentloaded")
                return
            except PWError as exc:
                last = exc
                if "interrupted by another navigation" not in str(exc):
                    raise
                try:
                    await self._page.wait_for_load_state("domcontentloaded")
                except PWTimeout:
                    pass
                current = self._page.url.split("?")[0].rstrip("/")
                if current == target:
                    # The interrupting navigation went to the page we asked for
                    # anyway -- PowerSchool reloads itself to apply the student
                    # context. Already there, so this is success, not a failure.
                    return
                if attempt:
                    # A redirect somewhere of the portal's own choosing. Settle
                    # where it put us; the caller checks what it got.
                    return
        raise PortalError(f"could not navigate to {url}: {last}")

    async def settle(self) -> None:
        """Wait for the Polymer front end to hydrate.

        Newer PowerSchool pages ship a web-components shell: at domcontentloaded the body is
        still marked `unresolved` and carries no tables at all -- the grid is
        rendered by custom elements after their AJAX calls finish. Reading the
        DOM before this returns gets an empty page that looks exactly like a
        parser failure.
        """
        for state in ("networkidle",):
            try:
                await self._page.wait_for_load_state(state, timeout=15000)
            except (PWTimeout, PWError):
                pass
        try:
            await self._page.wait_for_function(
                "() => !document.body.hasAttribute('unresolved')", timeout=15000
            )
        except (PWTimeout, PWError):
            pass

    async def goto(self, path: str) -> None:
        """Navigate to a portal path, re-authenticating if bounced to sign-in."""
        await self.ensure_auth()
        # Relative links must resolve against the CURRENT page, not the site
        # root: the grades table links to 'scores.html?frn=...', which lives at
        # /guardian/scores.html. Resolving against base_url silently produced
        # /scores.html, which loads nothing and looks like an empty parse.
        if path.startswith(("http://", "https://", "/")):
            url = urljoin(self.cfg.base_url + "/", path.lstrip("/")) \
                if not path.startswith("http") else path
        else:
            url = urljoin(self._page.url or (self.cfg.base_url + "/"), path)
        host = urlparse(url).netloc
        if host != urlparse(self.cfg.base_url).netloc:
            raise PortalError(
                f"refusing to navigate off {self.cfg.base_url} (asked for {url})"
            )
        await self._navigate(url)
        if await self._on_login_page():
            # Session expired server-side despite the TTL. One re-login, then
            # the original navigation again.
            self._authenticated_at = 0.0
            await self._login()
            await self._navigate(url)
            if await self._on_login_page():
                raise PortalError(
                    f"{url} keeps redirecting to the sign-in page even after a "
                    "fresh login. The account may lack access to this page."
                )
        await self.settle()

    async def expand_standards(self, limit: int = 200) -> int:
        """Open every 'Show Stems/Outcomes' panel on a scores.html page.

        THIS IS WHERE THE MARK LIVES. Districts that grade by outcome (common
        in the middle years) render so the assignment's Score column is rendered from
        scoretype 'COLLECTED' and reads '--' forever. The actual 1-4 mark is on
        the per-outcome rows, which Angular does not put in the DOM until the
        row's openStandard_<id> button is clicked. Scraping the table without
        this reports every graded assignment as unmarked.

        Returns the number of panels opened. Zero is normal: it means no
        assignment on the page has outcomes attached yet.
        """
        opened = 0
        while opened < limit:
            button = self._page.locator(
                '#scoreTable button[id^="openStandard_"]').first
            try:
                if await button.count() == 0:
                    break
                await button.click(timeout=5000)
            except (PWTimeout, PWError):
                # A button that will not take a click must not strand the whole
                # scrape -- the assignment rows themselves are still good.
                break
            opened += 1
            try:
                await self._page.wait_for_selector(
                    "#scoreTable tr.standard", timeout=5000)
            except (PWTimeout, PWError):
                pass
        return opened

    async def goto_grades(self) -> str:
        """Open the Grades and Attendance page, whichever path serves it."""
        errors = []
        for path in GRADES_PATHS:
            try:
                await self.goto(path)
            except PortalError as exc:
                errors.append(f"{path}: {exc}")
                continue
            if _pick_grades_table(await self.tables()) is not None:
                return path
            errors.append(f"{path}: loaded but no grades table found")
        raise PortalError(
            "could not open the Grades and Attendance page. Tried "
            + "; ".join(errors)
        )

    async def nav_links(self) -> list[dict[str, str]]:
        """Every in-portal link on the page, used to discover section paths."""
        # Deliberately NOT filtered on '/guardian/': some portals' nav uses relative
        # hrefs ('attendance.html'), so requiring the prefix returned nothing.
        # Resolve against the current document instead and drop only the
        # non-navigations.
        return await self._page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href]'))
                .map((a) => ({
                    text: (a.innerText || a.getAttribute('title') || '').replace(/\\s+/g, ' ').trim(),
                    href: a.getAttribute('href') || '',
                    path: (() => { try { return new URL(a.href, document.baseURI).pathname; }
                                   catch (e) { return ''; } })(),
                }))
                .filter((l) => l.text && l.path &&
                               !/^(javascript:|mailto:|#)/i.test(l.href))"""
        )

    async def find_nav_path(self, pattern: str, fallbacks: tuple[str, ...]) -> str:
        """Path of the nav item whose label matches `pattern`, else a fallback.

        Discovering the href from the nav means a PowerSchool upgrade that moves
        the page does not break the tool.
        """
        rx = re.compile(pattern, re.I)
        for link in await self.nav_links():
            if rx.search(link["text"]):
                return link.get("path") or link["href"]
        for path in fallbacks:
            try:
                await self.goto(path)
                return path
            except PortalError:
                continue
        raise PortalError(
            f"no nav item matching /{pattern}/i and none of these paths loaded: "
            + ", ".join(fallbacks)
        )

    async def tables(self, selector: str = "table",
                     wait_for: str | None = None) -> list[dict[str, Any]]:
        # A self-redirecting or Angular-rendered page can be mid-build when the
        # extractor runs, which reads zero tables off a half-built DOM and looks
        # exactly like a parser failure. Wait for the specific table when the
        # caller knows which one it needs.
        for target in (wait_for, selector):
            if not target:
                continue
            try:
                await self._page.wait_for_selector(target, timeout=10000)
                break
            except (PWTimeout, PWError):
                continue
        return await self._page.evaluate(_EXTRACT_TABLES_JS, selector)

    async def page_text(self) -> str:
        for sel in ("#content", "#container", "body"):
            try:
                loc = self._page.locator(sel).first
                if await loc.count() > 0:
                    return _norm_block(await loc.inner_text())
            except PWError:
                continue
        return ""

    async def page_html(self) -> str:
        return await self._page.content()

    @property
    def url(self) -> str:
        return self._page.url if self._page else ""

    # -- students ------------------------------------------------------------

    async def students(self) -> list[dict[str, Any]]:
        """Names on the account, from the student tab bar.

        A single-student account renders no tab bar at all, so fall back to the
        signed-in name in the header.
        """
        for sel in self.cfg.student_selectors or DEFAULT_STUDENT_SELECTORS:
            try:
                found = await self._page.evaluate(
                    """(sel) => Array.from(document.querySelectorAll(sel)).map((a, i) => ({
                        name: (a.innerText || '').trim(),
                        href: a.getAttribute('href') || '',
                        index: i,
                        active: !!(a.closest('li') && /select|active|current/i.test(
                            (a.closest('li').className || '') + ' ' + (a.className || '')))
                    })).filter((s) => s.name)""",
                    sel,
                )
            except PWError:
                continue
            names = [s for s in found if s["name"].lower() not in {"home", "sign out"}]
            if names:
                return names

        header = await self._first_text(["#userName", ".userName", "#user-name", "h1"])
        if header:
            return [{"name": header, "href": "", "index": 0, "active": True}]
        return []

    async def select_student(self, name: str | None) -> str | None:
        """Click the tab for `name`. Returns the name actually selected."""
        target = name or self.cfg.default_student
        roster = await self.students()
        if not target:
            active = next((s for s in roster if s.get("active")), None)
            self._current_student = (active or (roster[0] if roster else {})).get("name")
            return self._current_student

        matches = [s for s in roster if _squash(target) in _squash(s["name"])]
        if not matches:
            available = ", ".join(s["name"] for s in roster) or "none found"
            raise PortalError(
                f"no student matching {target!r} on this account. Available: {available}"
            )
        if len(matches) > 1:
            names = ", ".join(s["name"] for s in matches)
            raise PortalError(f"{target!r} matches more than one student: {names}")

        chosen = matches[0]
        if not chosen.get("active"):
            # The picker is often javascript:switchStudent(<id>), so there is no URL
            # to navigate to -- the anchor has to be clicked and the resulting
            # reload waited out.
            selectors = self.cfg.student_selectors or DEFAULT_STUDENT_SELECTORS
            await self._page.locator(
                ", ".join(selectors)
            ).filter(has_text=re.compile(
                r"^\s*" + re.escape(chosen["name"]) + r"\s*$")).first.click()
            await self.settle()
        self._current_student = chosen["name"]
        return self._current_student

    @property
    def current_student(self) -> str | None:
        return self._current_student


def _norm_block(text: str) -> str:
    lines = [_norm(line) for line in (text or "").splitlines()]
    out = "\n".join(line for line in lines if line)
    return out[:MAX_PAGE_CHARS]


# -- parsers ---------------------------------------------------------------
#
# Written against real district PowerSchool markup, not a demo instance. Three things
# drove the design:
#
#  1. Every table has a TWO-ROW header with colspan/rowspan, so a flat
#     "row[0] is the header" read mis-aligns every column. _expand() builds a
#     real rectangular grid first.
#  2. The grades table's term labels come from the assignment link's own `fg=`
#     query parameter, not from the header. That is index-free and survives
#     a district inserting hidden placeholder columns ([LastWeekThisWeekDays]).
#  3. Attendance dates live in the th `title` ("Mon, Aug 31, 2026 : A"), which is
#     the only place the year appears -- the visible label is just "M".


def _expand(rows: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    """Expand colspan/rowspan into a rectangular grid of cell references."""
    grid: list[list[dict[str, Any] | None]] = []
    for r, row in enumerate(rows):
        while len(grid) <= r:
            grid.append([])
        col = 0
        for cell in row:
            while col < len(grid[r]) and grid[r][col] is not None:
                col += 1
            for dr in range(cell.get("rowspan", 1) or 1):
                while len(grid) <= r + dr:
                    grid.append([])
                target = grid[r + dr]
                for dc in range(cell.get("colspan", 1) or 1):
                    while len(target) <= col + dc:
                        target.append(None)
                    target[col + dc] = cell
            col += cell.get("colspan", 1) or 1
    width = max((len(row) for row in grid), default=0)
    blank = {"text": "", "lines": [], "cls": "", "title": "", "links": [],
             "srLabel": "", "iconCount": 0, "header": False,
             "rowCls": "", "rowId": ""}
    return [[cell or blank for cell in row] + [blank] * (width - len(row))
            for row in grid]


def _is_header_row(row: list[dict[str, Any]]) -> bool:
    if not row:
        return False
    seen = []
    for cell in row:
        if cell not in seen:
            seen.append(cell)
    headers = sum(1 for c in seen if c.get("header"))
    return headers >= max(1, len(seen) // 2) and any(c.get("text") or c.get("title")
                                                     for c in seen)


def _labels_from(block: list[list[dict[str, Any]]]) -> list[str]:
    """One label per column: the deepest non-empty title/text in a header block."""
    width = max((len(row) for row in block), default=0)
    labels = []
    for col in range(width):
        label = ""
        for row in block:
            if col < len(row):
                cell = row[col]
                candidate = cell.get("title") or cell.get("text") or ""
                if candidate:
                    label = _norm(candidate)
        labels.append(label)
    return labels


def _sections(grid: list[list[dict[str, Any]]]) -> list[tuple[list[str], list[list[dict[str, Any]]]]]:
    """Split a grid into (labels, data rows) per stacked header block.

    The Attendance History grid is not one table with one header: it stacks a
    fresh header block every six weeks, each with its OWN dates. Treating the
    first header as authoritative silently labels October marks with August
    dates, so each section carries its own labels.
    """
    out: list[tuple[list[str], list[list[dict[str, Any]]]]] = []
    i, n = 0, len(grid)
    while i < n:
        block = []
        while i < n and _is_header_row(grid[i]):
            block.append(grid[i])
            i += 1
        rows = []
        while i < n and not _is_header_row(grid[i]):
            rows.append(grid[i])
            i += 1
        if not block and not rows:
            break
        labels = _labels_from(block) if block else (out[-1][0] if out else [])
        out.append((labels, rows))
    return out


def _header_labels(grid: list[list[dict[str, Any]]], header_rows: int) -> list[str]:
    """One label per column, preferring the deepest header row's title.

    The day columns carry their date only in the title attribute of the second
    header row, while grouped columns (Course, Absences) only exist in the first.
    """
    labels = []
    for col in range(len(grid[0]) if grid else 0):
        label = ""
        for r in range(min(header_rows, len(grid))):
            cell = grid[r][col]
            candidate = cell.get("title") or cell.get("text") or ""
            if candidate:
                label = _norm(candidate)
        labels.append(label)
    return labels


def _count_header_rows(grid: list[list[dict[str, Any]]]) -> int:
    count = 0
    for row in grid:
        if row and sum(1 for c in row if c.get("header")) >= max(1, len(row) // 2):
            count += 1
        else:
            break
    return count or 1


_ROOM_RE = re.compile(r"Rm:\s*([^\s,]+)", re.I)
_ENROLL_RE = re.compile(r"E:\s*(?P<start>[\d/]+)\s*L:\s*(?P<end>[\d/]+)")
# Cells that mean "nothing happened here": present-with-no-code, not scheduled,
# not in session. Kept out of the output so a real code stands out.
_EMPTY_MARKS = {"", ".", "-", "--", "Not available", "Not in Session"}


def _course_cell(cell: dict[str, Any]) -> dict[str, Any]:
    """Course name, teacher, room out of the combined course cell."""
    lines = [l for l in cell.get("lines", []) if l]
    name = lines[0] if lines else _norm(cell.get("text", ""))
    name = re.sub(r"\s*-\s*Rm:.*$", "", name).strip()
    teacher = ""
    for link in cell.get("links", []):
        if link["href"].lower().startswith("mailto:"):
            teacher = re.sub(r"^email\s+", "", _norm(link["text"]), flags=re.I)
            break
    if not teacher:
        for line in lines[1:]:
            candidate = re.sub(r"^(details about|email)\s+", "", line, flags=re.I)
            candidate = re.sub(r"\s*-?\s*Rm:.*$", "", candidate).strip()
            if candidate and not candidate.startswith("E:") and candidate != name:
                teacher = candidate
                break
    room = ""
    match = _ROOM_RE.search(cell.get("text", ""))
    if match:
        room = match.group(1)
    elif teacher:
        # 'Teacher, Pat  M112' on the attendance history page: room trails the name.
        tail = re.search(r"\s{1,}([A-Z]\d{2,4})$", teacher)
        if tail:
            room = tail.group(1)
            teacher = teacher[: tail.start()].strip()
    out = {"course": name, "teacher": teacher or None, "room": room or None}
    enrolled = _ENROLL_RE.search(cell.get("text", ""))
    if enrolled:
        out["enrolled"] = {"start": enrolled.group("start"), "end": enrolled.group("end")}
    return out


def _pick_table(tables: list[dict[str, Any]], *, cls: str = "", table_id: str = "",
                needs_link: str = "") -> dict[str, Any] | None:
    for table in tables:
        if table_id and table.get("id") == table_id:
            return table
    for table in tables:
        if cls and cls.lower() in (table.get("className") or "").lower():
            return table
    if needs_link:
        best, score = None, 0
        for table in tables:
            hits = sum(1 for row in table["rows"] for cell in row
                       for link in cell["links"] if needs_link in link["href"].lower())
            if hits > score:
                best, score = table, hits
        return best
    return None


# Optional class name of the grades table on your portal. Empty means "find
# the table by its scores.html links", which works on every portal tried so far.
_GRADES_CLS = os.environ.get("POWERSCHOOL_GRADES_TABLE_CLASS", "")


def _pick_grades_table(tables: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Kept for goto_grades: is this page the Assignments & Grades page?"""
    table = _pick_table(tables, cls=_GRADES_CLS, needs_link="scores.html")
    if table is not None:
        return table
    for candidate in tables:
        grid = _expand(candidate["rows"])
        labels = [_squash(l) for l in _header_labels(grid, _count_header_rows(grid))]
        if any(l in {"course", "courses"} for l in labels) and any(
            re.fullmatch(r"(t|q|s|y|f)\d", l) for l in labels
        ):
            return candidate
    return None


_FG_RE = re.compile(r"[?&]fg=([^&]+)", re.I)


def parse_grades(tables: list[dict[str, Any]]) -> dict[str, Any]:
    """Assignments & Grades page (/guardian/grades.html).

    Term labels are taken from each link's `fg=` parameter rather than by column
    position, because some districts inject a hidden [LastWeekThisWeekDays] placeholder
    column that shifts the data cells one place right of the header.
    """
    table = _pick_table(tables, cls=_GRADES_CLS, needs_link="scores.html")
    if table is None:
        table = _pick_grades_table(tables)
    if table is None:
        raise PortalError(
            "could not find the Assignments & Grades table. Use "
            "get_page('/guardian/grades.html') to see what was served."
        )

    grid = _expand(table["rows"])
    header_rows = _count_header_rows(grid)
    labels = [_squash(l) for l in _header_labels(grid, header_rows)]
    tail_labels = labels[-2:]

    courses: list[dict[str, Any]] = []
    for row in grid[header_rows:]:
        cells: list[dict[str, Any]] = []
        for cell in row:
            if cell not in cells:  # collapse cells spanned across columns
                cells.append(cell)
        course_cell = next(
            (c for c in cells
             if any(l["href"].lower().startswith("mailto:") for l in c["links"])),
            None,
        )
        if course_cell is None:
            continue
        record = _course_cell(course_cell)
        if not record["course"]:
            continue

        exp = next((c["text"] for c in cells if c is not course_cell and c["text"]
                    and re.match(r"^\d+\(", c["text"])), None)
        record["period"] = exp

        terms: dict[str, Any] = {}
        for cell in cells:
            for link in cell["links"]:
                if "scores.html" not in link["href"].lower():
                    continue
                match = _FG_RE.search(link["href"])
                label = (match.group(1) if match else "?").upper()
                text = _norm(cell["text"])
                # "No grade posted yet" renders as the word "info" on some portals
                # and as an info button "[ i ]" on others. Either means not posted,
                # which is NOT a zero and must never be shown as a grade.
                not_posted = (text.lower() in {"info", "not available"}
                              or re.fullmatch(r"\[?\s*i\s*\]?", text, re.I) is not None)
                posted = None if (not text or not_posted) else text
                terms[label] = {
                    "grade": posted,
                    "percent": (float(m.group(1))
                                if posted and (m := re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", posted))
                                else None),
                    "link": link["href"],
                }
        record["terms"] = terms

        # Absences / Lates are the trailing columns; read them from the end so the
        # placeholder column earlier in the row cannot shift them.
        for offset, label in enumerate(tail_labels):
            if label in {"absences", "lates", "tardies"} and len(cells) >= 2 - offset:
                value = _norm(cells[offset - 2]["text"])
                if re.fullmatch(r"\d+(\.\d+)?", value):
                    record[label] = value
        courses.append(record)

    return {
        "terms_reported": sorted({t for c in courses for t in c["terms"]}),
        "courses": courses,
        "note": (
            "A term cell links to assignments even when no grade is posted yet; "
            "grade=null means nothing posted, not zero."
        ),
    }


def parse_attendance_by_class(tables: list[dict[str, Any]]) -> dict[str, Any]:
    """Attendance By Class (/guardian/home.html).

    Two-week grid: Exp | Last Week M-F | This Week M-F | Course | Absences |
    Lates. Some districts label the column 'Lates', others the default 'Tardies'.
    """
    table = None
    for candidate in tables:
        if "attendance" in (candidate.get("caption") or "").lower():
            table = candidate
            break
    if table is None:
        table = _pick_table(tables, cls="linkDescList grid")
    if table is None:
        raise PortalError(
            "could not find the Attendance By Class table. Use "
            "get_page('/guardian/home.html') to see what was served."
        )

    grid = _expand(table["rows"])
    header_rows = _count_header_rows(grid)
    labels = _header_labels(grid, header_rows)

    courses: list[dict[str, Any]] = []
    totals = {"absences": 0.0, "lates": 0.0}
    for row in grid[header_rows:]:
        course_cell = next(
            (c for c in row
             if any(l["href"].lower().startswith("mailto:") for l in c["links"])),
            None,
        )
        if course_cell is None:
            continue
        record = _course_cell(course_cell)
        marks: dict[str, str] = {}
        for col, cell in enumerate(row):
            label = labels[col] if col < len(labels) else ""
            key = _squash(label)
            text = _norm(cell["text"])
            if cell is course_cell:
                continue
            if key in {"absences", "lates", "tardies"}:
                if re.fullmatch(r"\d+(\.\d+)?", text):
                    record[key] = text
                    bucket = "lates" if key in {"lates", "tardies"} else "absences"
                    totals[bucket] += float(text)
            elif key in {"exp", "expression"}:
                record.setdefault("period", text or None)
            elif "," in label and text not in _EMPTY_MARKS:
                # A dated day column carrying a real attendance code.
                marks[label] = text
        record["marks"] = marks
        courses.append(record)

    return {
        "courses": courses,
        "totals": {k: round(v, 2) for k, v in totals.items()},
        "courses_with_absences_or_lates": [
            c["course"] for c in courses
            if (c.get("absences") not in (None, "0", "0.0"))
            or (c.get("lates") not in (None, "0", "0.0"))
        ],
        "window": [l for l in labels if "," in l],
        "note": "marks lists only real codes; blank/'.'/'-' days are omitted.",
    }


_LEGEND_RE = re.compile(r"([A-Za-z]{1,5})\s*=\s*([^|]+)")


def parse_attendance_legend(page_text: str) -> dict[str, str]:
    """Attendance code key, which many portals render as pipe-separated text.

    'Attendance Codes: Blank=Present | A=Absent | L=Late | IL=Illness | ...'
    """
    match = re.search(r"Attendance Codes:(.+)", page_text)
    if not match:
        return {}
    return {
        code.strip(): meaning.strip()
        for code, meaning in _LEGEND_RE.findall(match.group(1))
    }


def parse_attendance_history(tables: list[dict[str, Any]]) -> dict[str, Any]:
    """Attendance History (/guardian/attendance.html).

    Course | Expression | dated day columns, stacked in six-week sections each
    with its own header, so labels are taken per section. A course that meets
    several periods a day stacks one code per line in a single cell, in the same
    order as the period lines in the Expression cell, so the two are zipped to
    attribute each code to a period.
    """
    table = None
    best = -1
    for candidate in tables:
        if candidate.get("id") == "pluginLinkDrawerTable":
            continue
        dated = sum(1 for row in candidate["rows"] for cell in row
                    if "," in (cell.get("title") or ""))
        if dated > best:
            table, best = candidate, dated
    if table is None or best <= 0:
        raise PortalError(
            "could not find the Attendance History grid. Use "
            "get_page('/guardian/attendance.html') to see what was served."
        )

    grid = _expand(table["rows"])
    merged: dict[str, dict[str, Any]] = {}
    all_dates: list[str] = []

    for labels, rows in _sections(grid):
        for label in labels:
            if "," in label and label not in all_dates:
                all_dates.append(label)
        for row in rows:
            first = row[0] if row else None
            if first is None or not _norm(first.get("text", "")):
                continue
            parsed = _course_cell(first)
            name = parsed["course"]
            if not name or _squash(name) in {"course", "courses"}:
                continue

            record = merged.setdefault(name, {**parsed, "marks": []})
            periods: list[str] = record.get("periods") or []
            for col, cell in enumerate(row):
                label = labels[col] if col < len(labels) else ""
                key = _squash(label)
                if cell is first:
                    continue
                if key in {"expression", "exp"}:
                    found = [l for l in cell.get("lines", []) if l]
                    if found:
                        periods = found
                        record["periods"] = periods
                    continue
                if "," not in label:
                    continue
                lines = cell.get("lines", []) or [cell.get("text", "")]
                for i, mark in enumerate(lines):
                    value = _norm(mark)
                    if value in _EMPTY_MARKS:
                        continue
                    entry = {"date": label, "code": value}
                    if i < len(periods):
                        entry["period"] = periods[i]
                    record["marks"].append(entry)

    records = list(merged.values())
    for record in records:
        record["mark_count"] = len(record["marks"])

    return {
        "dates_covered": all_dates,
        "records": records,
        "total_marks": sum(r["mark_count"] for r in records),
        "note": (
            "Only real codes are listed. Per the legend a blank day means "
            "present; '.' means scheduled with no code and '-' means not in "
            "session, and both are omitted. Codes map via the legend field."
        ),
    }


def _is_standard_row(cells: list[dict[str, Any]]) -> bool:
    """True for an outcome row belonging to the assignment above it.

    Identified by the <tr>, not the cells: an outcome row reuses the same
    codeCol classes as its parent, so a cell-only test cannot tell them apart.
    """
    for cell in cells:
        if (cell.get("rowId") or "").startswith("assignmentstandard_"):
            return True
        if "standard" in (cell.get("rowCls") or "").lower().split():
            return True
    return False


def _parse_standard_row(cells: list[dict[str, Any]]) -> dict[str, Any] | None:
    """One outcome: its code, the stem text, and the 1-4 mark if awarded.

    The mark is in the cell whose .screen_readers_only label is 'Score'. There
    is no td.score class on these rows, so the label is the only stable handle;
    an unscored outcome renders the label with nothing after it.
    """
    code = description = None
    score = None
    for cell in cells:
        lines = [_norm(line) for line in (cell.get("lines") or []) if _norm(line)]
        if not lines:
            continue
        if (cell.get("srLabel") or "").strip().lower() == "score":
            values = [line for line in lines if line.lower() != "score"]
            if values:
                score = values[0]
            continue
        if code is None and len(_norm(cell.get("text") or "")) > 8:
            # '<strong>NUMBER</strong> - Number - Develops number sense ...'
            # renders as two lines because the strong is display-flex; fall
            # back to splitting on the separator when it renders as one.
            if len(lines) > 1:
                code, description = lines[0], " ".join(lines[1:]).lstrip("- ").strip()
            else:
                head, _, tail = lines[0].partition(" - ")
                code, description = head.strip(), tail.strip() or None
    if not code:
        return None
    return {"code": code, "description": description or None, "score": score}


def parse_assignments(tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assignment list on scores.html (AngularJS table#scoreTable).

    Columns are identified by the Angular cell classes (categorycol,
    assignmentcol, codeCol, ...) rather than by position, because the standards
    column appears only for some sections.

    Flags are NOT read from text: each of the eight codeCol cells always
    contains a .screen_readers_only label ('collected', 'late', 'missing', ...)
    and only renders its icon when the flag is actually set. Reading text would
    mark every assignment with every flag.

    Outcome rows (tr.sub.standard) are folded into the assignment above them as
    'standards'. They are only in the DOM if Session.expand_standards() ran
    first; without it this page reports every mark as unscored, because the
    Score column of an outcome-graded assignment is always '--'.
    """
    table = _pick_table(tables, table_id="scoreTable", cls="zebra grid")
    if table is None:
        return []

    grid = _expand(table["rows"])
    header_rows = _count_header_rows(grid)

    out: list[dict[str, Any]] = []
    for row in grid[header_rows:]:
        cells: list[dict[str, Any]] = []
        for cell in row:
            if cell not in cells:
                cells.append(cell)
        if _is_standard_row(cells):
            # Belongs to the assignment above it, not to a row of its own.
            if out:
                standard = _parse_standard_row(cells)
                if standard:
                    out[-1].setdefault("standards", []).append(standard)
            continue
        record: dict[str, Any] = {}
        flags: list[str] = []
        leftovers: list[str] = []
        for cell in cells:
            cls = (cell.get("cls") or "").lower()
            text = _norm(cell["text"])
            if "codecol" in cls:
                if cell.get("iconCount"):
                    label = cell.get("srLabel") or text
                    if label:
                        flags.append(label)
                continue
            if "stdcol" in cls:
                continue
            if "categorycol" in cls:
                record["category"] = text or None
            elif "assignmentcol" in cls:
                record["assignment"] = text or None
            elif "score" in cls.split():
                # The score lives in td.score. Taking "the last cell with text"
                # instead picked up the trailing comments column, reporting a
                # score of "View".
                record["raw_score_cell"] = text
                record["score"] = None if text in {"--", "-", ""} else text
            elif re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2,4}", text):
                record.setdefault("due_date", text)
            elif text:
                leftovers.append(text)
        if not record.get("assignment"):
            continue
        if "score" not in record and leftovers:
            # No td.score on this layout: fall back to the last plain cell, but
            # never the comments column.
            usable = [t for t in leftovers
                      if not re.search(r"view|comment|description", t, re.I)]
            if usable:
                record["raw_score_cell"] = usable[-1]
                record["score"] = None if usable[-1] in {"--", "-"} else usable[-1]
        if flags:
            record["flags"] = flags
        out.append(record)

    for record in out:
        record["score_display"] = _score_display(record)
    return out


def _score_display(record: dict[str, Any]) -> str | None:
    """What to show for this assignment, or None when it is truly unmarked.

    The Score column wins when it holds a real value. Otherwise the outcome
    marks are the grade. Nothing is averaged or invented: an outcome with no
    mark contributes nothing, and an assignment with no marks at all stays
    None so the caller can say 'not marked yet' rather than imply a zero.
    """
    if record.get("score") is not None:
        return str(record["score"])
    marks = [f"{s['code']} {s['score']}" for s in record.get("standards") or []
             if s.get("score")]
    return ", ".join(marks) or None
