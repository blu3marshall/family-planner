/* The Family Daily: front end.
 *
 * The reader switch only changes what is REQUESTED. The server decides what a
 * child is allowed to see; nothing private is filtered here.
 *
 * Everything renders in the family's timezone (from /api/config), never the
 * device's: reading "2:00 p.m." for the 8:00 a.m. school bus because a tablet
 * is set to UTC would make the whole page untrustworthy.
 */

// Both are replaced from /api/config at boot.
let TZ = "America/Denver";
let LOCALE = "en-US";
const FIRST_ISSUE = Date.UTC(2026, 8, 1); // the day this press started

const state = {
  profile: localStorage.getItem("profile") || "Parents",
  cfg: null,
  tab: "today",
};

const TABS = [
  { id: "today",    label: "Today" },
  { id: "calendar", label: "Calendar" },
  { id: "school",   label: "School" },
  { id: "grades",   label: "Grades" },
  { id: "home",     label: "Home" },
];

/* ---------- time, all of it pinned to TZ ---------- */

const fmtTime = (iso, allDay) => {
  if (allDay) return "all day";
  return new Date(iso)
    .toLocaleTimeString(LOCALE, { hour: "numeric", minute: "2-digit", hour12: true, timeZone: TZ })
    .replace(/\s?([ap])\.?m\.?/i, (_, m) => m.toLowerCase() + "m");
};
// "en-CA" here is a formatting trick, not a place: it is the locale whose
// short date is ISO YYYY-MM-DD, which makes a stable day key.
const dayKeyOf = (date) => date.toLocaleDateString("en-CA", { timeZone: TZ });
const dayKey = (iso) => (!iso ? "" : iso.length <= 10 ? iso : dayKeyOf(new Date(iso)));
const todayKey = () => dayKeyOf(new Date());
const tomorrowKey = () => dayKeyOf(new Date(Date.now() + 864e5));
/* "Tue, Sep 08, 2026 : B" -> "Sep 08". The column is 5rem wide by design. */
const shortDate = (raw) => {
  const match = /([A-Z][a-z]{2})\s+(\d{1,2})/.exec(raw || "");
  return match ? `${match[1]} ${match[2]}` : (raw || "").split(":")[0].trim();
};
const fmtDay = (key) => {
  if (key === todayKey()) return "Today";
  if (key === tomorrowKey()) return "Tomorrow";
  return new Date(key + "T12:00:00Z").toLocaleDateString(LOCALE,
    { weekday: "long", month: "long", day: "numeric", timeZone: "UTC" });
};

/* "Sunday the 13th" -- the masthead dateline already carries the full date, so
   the lead wants the human form, not a second copy of it. */
const ordinal = (n) => {
  const tens = n % 100;
  if (tens >= 11 && tens <= 13) return `${n}th`;
  return n + (["th", "st", "nd", "rd"][n % 10] || "th");
};
const longDate = (d = new Date()) => {
  const weekday = d.toLocaleDateString(LOCALE, { weekday: "long", timeZone: TZ });
  const day = Number(d.toLocaleDateString("en-US", { day: "numeric", timeZone: TZ }));
  return `${weekday} the ${ordinal(day)}`;
};

/* ---------- tiny DOM helpers ---------- */

const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
};
const frag = () => document.createDocumentFragment();
const clear = (node) => { node.replaceChildren(); return node; };
const byId = (id) => document.getElementById(id);
async function getJSON(url) { return (await fetch(url)).json(); }

function tags(who) {
  const out = frag();
  (who || []).forEach((w) => out.appendChild(el("span", `tag tag--${w}`, w)));
  return out;
}

/* One line of the paper: time in the margin, the thing, whose it is. */
function entry(time, title, who, meta) {
  const row = el("div", "entry");
  row.appendChild(el("span", "entry__time", time));
  const body = el("div", "entry__body");
  const line = el("div", "entry__title");
  line.append(title, " ", tags(who));
  body.appendChild(line);
  if (meta) body.appendChild(el("p", "entry__meta", meta));
  row.appendChild(body);
  return row;
}

function quietEntry(text) {
  const row = el("div", "entry entry--quiet");
  row.appendChild(el("span", "entry__time", "-"));
  const body = el("div", "entry__body");
  body.appendChild(el("div", "entry__title", text));
  row.appendChild(body);
  return row;
}

function story(kind, slug) {
  const node = el("article", `story story--${kind}`);
  if (slug) node.appendChild(el("h3", "slug", slug));
  return node;
}

/* ---------- masthead ---------- */

function renderMasthead() {
  byId("dateline").textContent = new Date().toLocaleDateString(LOCALE, {
    weekday: "long", year: "numeric", month: "long", day: "numeric", timeZone: TZ,
  });
  const issue = Math.max(1, Math.round((Date.parse(todayKey()) - FIRST_ISSUE) / 864e5) + 1);
  byId("issue").textContent = issue;
}

function renderProfiles() {
  const host = clear(byId("profiles"));
  state.cfg.profiles.forEach((name) => {
    const button = el("button", null, name);
    button.type = "button";
    button.setAttribute("aria-pressed", String(name === state.profile));
    button.onclick = () => {
      state.profile = name;
      localStorage.setItem("profile", name);
      document.body.dataset.reader = name;
      renderProfiles();
      renderTabs();
      loadAll();
    };
    host.appendChild(button);
  });
  document.body.dataset.reader = state.profile;
}

function renderTabs() {
  const host = clear(byId("tabs"));
  const visible = TABS.filter((t) => !(t.hideFor || []).includes(state.profile));
  if (!visible.some((t) => t.id === state.tab)) state.tab = "today";
  visible.forEach((tab) => {
    const button = el("button", null, tab.label);
    button.type = "button";
    button.setAttribute("aria-current", String(tab.id === state.tab));
    button.onclick = () => { state.tab = tab.id; renderTabs(); showTab(); };
    host.appendChild(button);
  });
  showTab();
}

function showTab() {
  TABS.forEach((tab) => {
    const node = byId(`tab-${tab.id}`);
    if (node) node.classList.toggle("hidden", tab.id !== state.tab);
  });
}

/* ---------- front page ---------- */

function renderToday(feed, grades, home) {
  const host = clear(byId("today-lead"));

  const todays = feed.events.filter((e) => dayKey(e.start) === todayKey());
  const lead = story("lead", "Today");
  lead.appendChild(el("h2", "headline",
    todays.length ? longDate() : "A clear day"));
  if (!todays.length) {
    lead.appendChild(quietEntry("Nothing on the schedule."));
  } else {
    todays.forEach((e) => lead.appendChild(
      entry(fmtTime(e.start, e.all_day), e.title, e.who, e.location || "")));
  }
  host.appendChild(lead);

  const laters = feed.events.filter((e) => dayKey(e.start) === tomorrowKey());
  const side = story("side", "Tomorrow");
  if (!laters.length) side.appendChild(quietEntry("Nothing yet."));
  laters.forEach((e) => side.appendChild(
    entry(fmtTime(e.start, e.all_day), e.title, e.who)));
  host.appendChild(side);

  if (grades && grades.available) {
    const band = story("band", "Schoolwork");
    const missing = (grades.data.assignments || [])
      .filter((a) => (a.flags || []).includes("missing"));
    if (missing.length) {
      const box = el("div", "stoppress");
      box.appendChild(el("span", "stoppress__label", "Stop press"));
      box.appendChild(el("p", null,
        `${missing.length} assignment${missing.length > 1 ? "s" : ""} marked missing.`));
      missing.forEach((a) => box.appendChild(
        el("p", null, `${a.course}: ${a.assignment}${a.due_date ? ` (due ${a.due_date})` : ""}`)));
      band.appendChild(box);
    } else {
      const box = el("div", "stoppress stoppress--calm");
      box.appendChild(el("span", "stoppress__label", "All filed"));
      box.appendChild(el("p", null, "Nothing marked missing."));
      band.appendChild(box);
    }
    const att = grades.data.attendance && grades.data.attendance.by_class;
    if (att && att.totals) {
      band.appendChild(el("p", "entry__meta",
        `Attendance to date: ${att.totals.absences} absences, ${att.totals.lates} lates.`));
    }
    host.appendChild(band);
  }

  if (home && (home.items || []).length) {
    const band = story("band", "Household");
    const due = home.items.filter((i) => i.status !== "ok");
    if (due.length) {
      due.forEach((i) => {
        const box = el("div", `stoppress ${i.status === "overdue" ? "" : "stoppress--warn"}`);
        box.appendChild(el("span", "stoppress__label",
          i.status === "overdue" ? "Overdue" : "Due soon"));
        box.appendChild(el("p", null, i.status === "overdue"
          ? `${i.name}: overdue by ${-i.days_remaining} days.`
          : `${i.name}: due in ${i.days_remaining} days (${i.due}).`));
        band.appendChild(box);
      });
    } else {
      const next = home.items[0];
      band.appendChild(entry(next.due, `${next.name}: next change`, [],
        `${next.days_remaining} days away · every ${next.interval_months} months`));
    }
    host.appendChild(band);
  }
}

/* ---------- sections ---------- */

function groupByDay(events) {
  const groups = new Map();
  events.forEach((e) => {
    const key = dayKey(e.start);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(e);
  });
  return [...groups.entries()].sort();
}

function renderCalendar(feed) {
  const host = clear(byId("calendar-list"));
  byId("cal-meta").textContent = `${feed.events.length} entries` +
    (feed.withheld_count ? ` · ${feed.withheld_count} private items withheld` : "");
  if (feed.error) {
    const box = el("div", "stoppress");
    box.appendChild(el("span", "stoppress__label", "Wire down"));
    box.appendChild(el("p", null, feed.error));
    host.appendChild(box);
    return;
  }
  groupByDay(feed.events).forEach(([key, events]) => {
    const block = el("section");
    block.appendChild(el("h3", "daybreak", fmtDay(key)));
    events.forEach((e) => block.appendChild(
      entry(fmtTime(e.start, e.all_day), e.title, e.who, e.location || "")));
    host.appendChild(block);
  });
  if (!feed.events.length) host.appendChild(quietEntry("Nothing scheduled in the fortnight."));
}

function renderSchool(payload) {
  const host = clear(byId("school-list"));
  const meta = byId("school-meta");
  if (!payload.available) {
    meta.textContent = "";
    const box = el("div", "stoppress stoppress--warn");
    box.appendChild(el("span", "stoppress__label", "No edition yet"));
    box.appendChild(el("p", null, `${payload.reason}. The digest is written each evening at seven.`));
    host.appendChild(box);
    return;
  }
  meta.textContent = `filed ${payload.updated_at.slice(0, 16).replace("T", " ")}` +
    (payload.stale ? " · stale" : "");

  const data = payload.data;
  let first = true;
  Object.entries(data.per_child || {}).forEach(([child, updates]) => {
    if (state.profile !== "Parents" && state.cfg.children.includes(state.profile)
        && child !== state.profile) return;
    const block = el("section");
    block.appendChild(el("h3", "daybreak", child));
    (updates || []).forEach((u) => {
      const item = el("article");
      item.appendChild(el("h4", "headline", u.headline || ""));
      const summary = el("p", first ? "dropcap" : null, u.plain_summary || "");
      first = false;
      item.appendChild(summary);
      const meta2 = el("p", "entry__meta");
      meta2.append(`${u.date || ""} · ${u.source || ""}`);
      item.appendChild(meta2);
      if (u.action_needed) {
        const todo = el("div", "stoppress stoppress--warn");
        todo.appendChild(el("span", "stoppress__label", "To do"));
        todo.appendChild(el("p", null, u.action_needed));
        item.appendChild(todo);
      }
      block.appendChild(item);
    });
    if (!(updates || []).length) block.appendChild(quietEntry("No word this week."));
    host.appendChild(block);
  });

  if ((data.parents_only || []).length) {
    const block = el("section");
    block.appendChild(el("h3", "daybreak", "For the parents"));
    data.parents_only.forEach((item) => block.appendChild(
      entry(item.date || "", item.headline || "", [], item.action_needed || "")));
    host.appendChild(block);
  }
}

/* The Score column of an outcome-graded assignment is always "--" on the
 * portal; the real mark is the 1-4 score on each outcome, which the scraper
 * now returns as `standards`. An unmarked assignment must still read as
 * unmarked -- an empty score is never a zero. */
function scoreCell(a) {
  const marks = (a.standards || []).filter((s) => s.score);
  if (a.score == null && !marks.length) {
    return el("td", "pending", "not marked yet");
  }
  const cell = el("td");
  if (a.score != null) {
    cell.appendChild(el("span", "mark", a.score));
  }
  marks.forEach((s) => {
    const chip = el("span", "mark mark--outcome");
    chip.appendChild(el("span", "mark__score", s.score));
    chip.appendChild(el("span", "mark__code", s.code));
    if (s.description) chip.title = `${s.code}: ${s.description}`;
    cell.appendChild(chip);
  });
  return cell;
}

function renderGrades(payload) {
  const host = clear(byId("grades-body"));
  const meta = byId("grades-meta");
  if (!payload.available) {
    meta.textContent = "";
    const box = el("div", "stoppress stoppress--warn");
    box.appendChild(el("span", "stoppress__label", "Nothing on the wire"));
    box.appendChild(el("p", null, `${payload.reason}. Re-run the wire to fetch it.`));
    host.appendChild(box);
    return;
  }
  meta.textContent = `filed ${payload.updated_at.slice(0, 16).replace("T", " ")}` +
    (payload.stale ? " · stale" : "") + (payload.refreshing ? " · running" : "");

  if (payload.last_refresh_error) {
    const box = el("div", "stoppress");
    box.appendChild(el("span", "stoppress__label", "Wire failed"));
    box.appendChild(el("p", null, payload.last_refresh_error));
    host.appendChild(box);
  }

  const data = payload.data;
  const assignments = data.assignments || [];
  const missing = assignments.filter((a) => (a.flags || []).includes("missing"));
  if (missing.length) {
    const box = el("div", "stoppress");
    box.appendChild(el("span", "stoppress__label", "Missing work"));
    missing.forEach((a) => box.appendChild(el("p", null, `${a.course}: ${a.assignment}`)));
    host.appendChild(box);
  }

  if (assignments.length) {
    const table = el("table", "ledger");
    table.appendChild(el("caption", null, "Assignments"));
    const head = el("thead");
    head.innerHTML = "<tr><th>Due</th><th>Course</th><th>Assignment</th><th>Score</th><th>Flags</th></tr>";
    table.appendChild(head);
    const body = el("tbody");
    assignments.forEach((a) => {
      const tr = el("tr");
      tr.appendChild(el("td", "num", a.due_date || ""));
      tr.appendChild(el("td", null, a.course || ""));
      tr.appendChild(el("td", null, a.assignment || ""));
      tr.appendChild(scoreCell(a));
      const flags = el("td");
      (a.flags || []).forEach((f) => flags.appendChild(el("span", `flag flag--${f}`, f)));
      tr.appendChild(flags);
      body.appendChild(tr);
    });
    table.appendChild(body);
    host.appendChild(table);
  }

  const courses = (data.grades && data.grades.courses) || [];
  if (courses.length) {
    const table = el("table", "ledger");
    table.appendChild(el("caption", null, "Courses"));
    const head = el("thead");
    head.innerHTML = "<tr><th>Course</th><th>Teacher</th><th>Room</th><th>Grade</th></tr>";
    table.appendChild(head);
    const body = el("tbody");
    courses.forEach((c) => {
      const tr = el("tr");
      tr.appendChild(el("td", null, c.course));
      tr.appendChild(el("td", null, c.teacher || ""));
      tr.appendChild(el("td", "num", c.room || ""));
      const posted = Object.entries(c.terms || {})
        .filter(([, cell]) => cell.grade)
        .map(([term, cell]) => `${term}: ${cell.grade}`);
      // No grade posted is not a zero, and must never look like one.
      tr.appendChild(el("td", posted.length ? null : "pending",
        posted.length ? posted.join(", ") : "not posted yet"));
      body.appendChild(tr);
    });
    table.appendChild(body);
    host.appendChild(table);
  }

  const att = data.attendance && data.attendance.by_class;
  if (att) {
    const totals = att.totals || { absences: 0, lates: 0 };
    const clean = !totals.absences && !totals.lates;
    const box = el("div", `stoppress ${clean ? "stoppress--calm" : "stoppress--warn"}`);
    box.appendChild(el("span", "stoppress__label", "Attendance"));
    box.appendChild(el("p", null, `${totals.absences} absences · ${totals.lates} lates`));
    host.appendChild(box);

    const legend = data.attendance.legend || {};
    const marks = [];
    ((data.attendance.history || {}).records || []).forEach((r) =>
      (r.marks || []).forEach((m) => marks.push({ ...m, course: r.course })));
    if (marks.length) {
      const block = el("section");
      marks.forEach((m) => block.appendChild(entry(
        shortDate(m.date), `${m.course}: ${m.code}`, [],
        legend[m.code] ? `${legend[m.code]}${m.period ? ` · period ${m.period}` : ""}` : "")));
      host.appendChild(block);
    } else {
      host.appendChild(el("p", "footnote",
        "No attendance codes recorded. A blank day means present."));
    }
  }
}

function renderHome(payload) {
  const host = clear(byId("home-list"));
  byId("home-meta").textContent = payload.today ? `as of ${payload.today}` : "";
  (payload.items || []).forEach((item) => {
    host.appendChild(entry(item.due, item.name, [],
      `Last changed ${item.last_done} · every ${item.interval_months} months · ` +
      (item.days_remaining < 0
        ? `overdue by ${-item.days_remaining} days`
        : `${item.days_remaining} days to go`) +
      (item.location ? ` · ${item.location}` : "")));
  });
  if (!(payload.items || []).length) host.appendChild(quietEntry("Nothing on the list."));
  host.appendChild(el("p", "footnote",
    "After a change, update last_done in data/home-maintenance.json."));
}

/* ---------- boot ---------- */

async function loadAll() {
  const profile = encodeURIComponent(state.profile);
  // Each child's grades come from their own school source (see "schools" in
  // config). Every source returns the same shape, so one renderer serves all.
  const gradesUrl = gradesEndpoints().get;
  const [feed, school, grades, home] = await Promise.all([
    getJSON(`/api/calendar?profile=${profile}`),
    getJSON(`/api/school?profile=${profile}`),
    getJSON(gradesUrl),
    getJSON("/api/home"),
  ]);
  renderToday(feed, grades, home);
  renderCalendar(feed);
  renderSchool(school);
  renderGrades(grades);
  renderHome(home);
}

/* The grades wire is per-child: each profile maps to a school source, and
   Parents (or anyone unmapped) gets the first source in config. */
function gradesEndpoints() {
  const cfg = state.cfg || {};
  const source = (cfg.grades_by_profile || {})[state.profile] || cfg.default_grades_source;
  return { get: `/api/${source}`, refresh: `/api/${source}/refresh` };
}

byId("grades-refresh").onclick = async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  button.textContent = "Running…";
  const wire = gradesEndpoints();
  const body = await (await fetch(wire.refresh, { method: "POST" })).json();
  if (!body.started) {
    button.textContent = "Re-run the wire";
    button.disabled = false;
    byId("grades-meta").textContent = body.reason;
    return;
  }
  const poll = setInterval(async () => {
    const status = await getJSON(wire.get);
    if (!status.refreshing) {
      clearInterval(poll);
      button.textContent = "Re-run the wire";
      button.disabled = false;
      renderGrades(status);
    }
  }, 5000);
};

(async function boot() {
  state.cfg = await getJSON("/api/config");
  TZ = state.cfg.timezone || TZ;
  LOCALE = state.cfg.locale || LOCALE;
  if (!state.cfg.profiles.includes(state.profile)) state.profile = "Parents";
  byId("family-name").textContent = state.cfg.family_name || "Family";
  document.title = `The ${state.cfg.family_name || "Family"} Daily`;
  byId("demo-pill").classList.toggle("hidden", !state.cfg.demo);
  renderMasthead();
  renderProfiles();
  renderTabs();
  await loadAll();
  setInterval(loadAll, 300000);
})();
