# Family planner (home app)

By Blue Marshall. Written up at
[bluemarshall.dev](https://bluemarshall.dev/posts/home-app-family-planner-powerschool/).

A small web page for the family, served on the home network. It puts four things in one place:

- **Calendar.** Family events for the next two weeks, from Google Calendar. Each child sees only their own events and whole-family ones.
- **School.** A digest of school emails, split into what kids can read and what only parents should see.
- **Grades.** Grades, assignments and attendance, scraped from a PowerSchool parent portal. One portal per school.
- **Home.** Recurring household jobs (filters, batteries) with a countdown to the next one.

The example family is the Riveras: Sam (grade 7, Northbridge School District) and Maya (grade 4, Northbridge Academy). Profiles are "Sam", "Maya" and "Parents". All names and data are made up.

License: MIT. See [LICENSE](LICENSE). A personal project, shared as it is, with no support promise.
PowerSchool is a product of PowerSchool Group LLC; this app is not affiliated with or endorsed by it.

## Layout

```
app/                  Flask app (server.py) and the web page (static/)
  calendar_feed.py    Google Calendar reads plus the privacy filter
  school_refresh.py   runs the scraper for one school source and saves the JSON
  home_maintenance.py due dates for household jobs
  config.example.json every setting, with fake values
powerschool-scraper/  Playwright scraper for PowerSchool, with a Dockerfile
sample-data/          fake JSON used by demo mode
kids-agent/           a companion app, shown by screenshots only (see below)
```

## Screenshots

Demo mode with the sample data. Everything shown is made up.

| | |
|---|---|
| ![Parents: Today](docs/screenshots/parents-today.png) | ![Parents: Calendar](docs/screenshots/parents-calendar.png) |
| Today, as Parents | Calendar, as Parents |
| ![Parents: School](docs/screenshots/parents-school.png) | ![Parents: Grades](docs/screenshots/parents-grades.png) |
| School digest, with the parents-only column | Grades and missing work |
| ![Parents: Home](docs/screenshots/parents-home.png) | ![Sam: Today](docs/screenshots/sam-today.png) |
| Household jobs | Today, as Sam: the parents' items are gone |
| ![Sam: Grades](docs/screenshots/sam-grades.png) | ![Maya: Grades](docs/screenshots/maya-grades.png) |
| Sam's grades (district portal) | Maya's grades (academy portal) |
| ![Phone: Parents, Today](docs/screenshots/mobile-parents-today.png) | ![Phone: Sam, Grades](docs/screenshots/mobile-sam-grades.png) |
| On a phone | On a phone |

## Companion: the kids agent

A chat agent for children that sits beside the planner on the home network: PIN sign-in, per-child
limits and time windows, a safety layer, and a separate desk for parents. It is a separate
application with its own code and data; nothing in this repository depends on it.

**Screenshots only: the kids agent's code is not published yet.** See
[kids-agent/README.md](kids-agent/README.md) for what it does and how it looks. The kids agent also
has its own repository, [github.com/blu3marshall/local-kids-agent](https://github.com/blu3marshall/local-kids-agent),
with the same screenshots.

## Try it in demo mode

Demo mode serves the files in `sample-data/`. It does not scrape anything and does not call Google. You only need Python 3.10 or newer and Flask.

```bash
python3 -m venv /tmp/home-app-venv
/tmp/home-app-venv/bin/pip install flask
cd app
HOME_APP_DEMO=1 /tmp/home-app-venv/bin/python server.py
```

Open http://127.0.0.1:7100 and switch between Sam, Maya and Parents. Watch the Calendar tab: the parent's work and personal items only show up under Parents. That is the privacy filter at work.

You can also set `"demo": true` in `config.json`. `HOME_APP_PORT` and `HOME_APP_BIND` override the port and address.

## Run it for real

1. Copy the config and edit it.

   ```bash
   cd app
   cp config.example.json config.json
   ```

   Set `family_name`, `timezone`, your children and their match patterns, your calendars and your schools.

2. **Calendar.** Create a Google OAuth token with the `calendar.readonly` scope. Put it in `google_token_dir`. List each calendar in `calendars`. Mark a calendar `always_include: true` only if everything on it is fine for the kids to see. Install the extra packages with `pip install -r requirements.txt`.

3. **School digest.** The app reads `data/school-digest.json`. Write it with any job you like, for example a nightly script that summarises school emails. Copy the shape from `sample-data/school-digest.json`. Put fees, forms and anything private under `parents_only`.

4. **Grades.** See the next section.

5. **Home jobs.** Create `data/home-maintenance.json` using the sample as a template. After you do a job, update its `last_done` date.

6. Start the app: `python3 server.py`. Keep it on `127.0.0.1` or your LAN address. Do not expose it to the internet.

## Configure a PowerSchool portal

The scraper signs in with a real browser (Playwright and Chromium in Docker). PowerSchool hashes the password in the page's own JavaScript, so a plain HTTP client cannot sign in.

Build the image once:

```bash
cd powerschool-scraper
docker build -t powerschool-scraper:latest .
```

Make one credentials file per portal, outside the repo, readable only by you:

```bash
mkdir -p ~/.config/home-app
cp credentials.example.json ~/.config/home-app/district-credentials.json
chmod 600 ~/.config/home-app/district-credentials.json
```

Settings in the credentials file (environment variables override them):

| Key | Env variable | Meaning |
|---|---|---|
| `base_url` | `POWERSCHOOL_BASE_URL` | your portal, for example `https://yourdistrict.powerschool.com` |
| `login_path` | `POWERSCHOOL_LOGIN_PATH` | sign-in page, usually `/public/home.html` |
| `student_selectors` | `POWERSCHOOL_STUDENT_SELECTORS` | CSS selectors for the student picker, separated by `;` |
| `grades_table_class` | `POWERSCHOOL_GRADES_TABLE_CLASS` | optional class of the grades table; leave empty to auto-detect |
| `timezone`, `locale` | `POWERSCHOOL_TIMEZONE`, `POWERSCHOOL_LOCALE` | used by the headless browser |
| `username`, `password` | none | your parent login |
| `default_student` | none | which child to pick on a shared account |

Then add the school under `schools` in `config.json` (see the example). Test one scrape:

```bash
python3 app/school_refresh.py district
```

It writes `app/data/district.json`. The Grades tab also has a refresh button. Run the command on a timer (cron or a systemd timer) a few times a school day.

A few things the scraper handles that are easy to get wrong:

- An empty grade means "not posted yet". It is never shown as zero.
- Outcome-graded work keeps the real mark on hidden per-outcome rows. The scraper opens those rows before reading.
- Attendance lists only real codes. A blank day means present.
- A rejected password stops all further sign-in attempts, so the scraper cannot lock your account.

The package also includes an optional MCP server (`powerschool_scraper.server`, the image's default entrypoint).

## Privacy and security

- **LAN only, no login.** Anyone on your home network can open the page and pick the Parents profile. The profile switch is a convenience, not a lock. Do not put this on the internet.
- **Filtering happens on the server.** Kid profiles never receive private calendar events or parents-only school items. Nothing private is just hidden in the browser.
- **Allowlist, not blocklist.** An event reaches a child only if it matches that child's pattern, a family pattern, or sits on an `always_include` calendar.
- **Credentials stay local.** Portal passwords live in your own credentials files, mounted read-only into the container. They are never sent to the browser. `/api/config` returns no credentials and no calendar ids.
- **Read-only.** The app never writes to Google. The scraper only submits the sign-in form.
- **Be a good guest.** The portal belongs to the school. Check its terms of use before scraping. The app allows one refresh per school every 15 minutes by default (`min_refresh_interval_seconds`). Keep timers to a few runs a day.

## Timezone

Times are shown in the `timezone` from config, not the device's own timezone. A tablet set to UTC would otherwise show the morning bus at the wrong hour.
