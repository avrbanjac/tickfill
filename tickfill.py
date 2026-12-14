#!/usr/bin/env python3
"""Fill Tickspot from Jira ticket activity.

Preview by default. Nothing is written to Tickspot without --apply.
Saved choices: ~/.config/tickfill/config.json   Secrets: macOS Keychain.
"""
import argparse
import base64
import collections
import datetime as dt
import getpass
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo

CONFIG_DIR = os.path.expanduser("~/.config/tickfill")
CONFIG = os.path.join(CONFIG_DIR, "config.json")
DAY = dt.timedelta(days=1)

DEFAULTS = {
    "jira": {"base_url": None, "email": None,
             "account_id": None, "display_name": None,
             "token_saved": None, "token_valid_days": 30},
    "tick": {"subscription_id": None, "contact_email": None, "user_id": None,
             "project_id": None, "project_name": None},
    "role_tasks": {"meetings": None, "maintenance": None, "roadmap": None, "absence": None},
    "task_map": {},
    "hours_per_day": 8,
    "status_weights": {"in progress": 1.0, "in review": 0.3},
    "stale_after_working_days": 10,
    "absent_days": [],
    "other_work": {"split": {"maintenance": 0.5, "roadmap": 0.5},
                   "empty_days": True, "hours_per_day": 0, "notes": "Support, tickets, docs"},
    "outlook": {"configured": False, "enabled": False, "count_shown_as": ["busy", "tentative"], "always_count_titles": [],
                "ignore_titles": ["lunch", "focus time"]},
    "calendars": {"configured": False, "space_key": None,
                  "holidays": None, "leave": None},
}
ROLE_HINTS = {"meetings": "Meetings", "maintenance": "Maintenance",
              "roadmap": "Epics Roadmap", "absence": "Absence"}
ROLE_LABELS = {"meetings": "meetings from your Outlook calendar",
               "maintenance": "bugs and tickets without a parent",
               "roadmap": "tickets whose parent has no Tick task",
               "absence": "absent days"}


# ---------- config, secrets, prompts ----------

def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    if os.path.exists(CONFIG):
        with open(CONFIG) as f:
            saved = json.load(f)
        for k, v in saved.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict) and k != "task_map":
                cfg[k].update(v)
            else:
                cfg[k] = v
    if cfg["outlook"].pop("count_tentative", True) is False:
        cfg["outlook"]["count_shown_as"] = ["busy"]
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")


class ApiError(SystemExit):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def get_secret(service, account, env):
    if env and os.environ.get(env):
        return os.environ[env]
    r = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def store_secret(service, account, label):
    step.break_line()
    print(f"\n{label}")
    while True:
        value = getpass.getpass("Paste it here (hidden), then Enter: ").strip()
        if value and not re.search(r'[\s"\\]', value):
            break
        print("  Empty or contains spaces/quotes; try again.")
    command = f'add-generic-password -U -s "{service}" -a "{account}" -w "{value}"\n'
    r = subprocess.run(["security", "-i"], input=command, capture_output=True, text=True)
    if r.returncode != 0 or get_secret(service, account, "") != value:
        raise SystemExit(f"Could not save to the Keychain: {r.stderr.strip()}")
    print(f"  Saved ({len(value)} characters).")


def interactive():
    return sys.stdin.isatty() and sys.stdout.isatty()


def count_of(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


class step:
    """Progress on stderr: 'text… ' when the block starts, the result when it ends."""
    open_line = False

    def __init__(self, text):
        self.text, self.result, self.live = text, "done", sys.stderr.isatty()

    def __enter__(self):
        sys.stdout.flush()
        sys.stderr.write(f"{self.text}… ")
        sys.stderr.flush()
        step.open_line = True
        return self

    def update(self, note):
        if self.live and step.open_line:
            sys.stderr.write(f"\r\033[K{self.text}… {note}")
            sys.stderr.flush()

    def __exit__(self, failed, *_):
        if failed:
            step.break_line()
            return
        if not step.open_line:
            sys.stderr.write(f"{self.text}… {self.result}\n")
        elif self.live:
            sys.stderr.write(f"\r\033[K{self.text}… {self.result}\n")
        else:
            sys.stderr.write(f"{self.result}\n")
        sys.stderr.flush()
        step.open_line = False

    @staticmethod
    def break_line():
        """Call before printing anything else while a step may be running."""
        if step.open_line:
            sys.stderr.write("\n")
            sys.stderr.flush()
            step.open_line = False


def ask(prompt, default=None):
    suffix = f" [{default}]" if default else ""
    step.break_line()
    while True:
        ans = input(f"{prompt}{suffix}: ").strip()
        if ans or default:
            return ans or default


def pick(title, items, default=None):
    """items: list of (value, label). Returns the chosen value."""
    shown = items
    step.break_line()
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    bold, green, dim, reset = ("\033[1m", "\033[1;32m", "\033[2m", "\033[0m") if color else ("", "", "", "")
    current = next((label for value, label in items if value == default), None) if default is not None else None
    while True:
        print(f"\n{bold}{title}{reset}")
        for n, (value, label) in enumerate(shown, 1):
            if current is not None and value == default:
                print(f"{green}▶ {n:>3}. {label}   ● CURRENT{reset}")
            else:
                print(f"  {dim}{n:>3}.{reset} {label}")
        if current is not None:
            print(f"\nCurrent: {green}{current}{reset}")
        hint = "Number, or text to filter" + (", or Enter to keep current" if current is not None else "")
        ans = input(f"{hint}: ").strip()
        if not ans and default is not None:
            return default
        if ans.isdigit() and 1 <= int(ans) <= len(shown):
            return shown[int(ans) - 1][0]
        if ans:
            filtered = [x for x in items if ans.lower() in x[1].lower()]
            shown = filtered or items
            if not filtered:
                print("  (no match)")


# ---------- HTTP ----------

def http(method, url, headers, body=None, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    h = {"Accept": "application/json", **headers}
    if data:
        h["Content-Type"] = "application/json"
    for attempt in range(4):
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:
                time.sleep(int(e.headers.get("Retry-After") or 5))
                continue
            detail = e.read()[:300].decode(errors="replace")
            raise ApiError(f"{method} {url.split('?')[0]} failed: HTTP {e.code} {detail}", e.code)
        except urllib.error.URLError as e:
            raise SystemExit(f"{method} {url.split('?')[0]} failed: {e.reason}")


class Tick:
    def __init__(self, cfg):
        t = cfg["tick"]
        token = get_secret("tickfill-tick", str(t["subscription_id"]), "TICK_API_TOKEN")
        if not token:
            raise SystemExit("No Tick API token saved. Run: tickfill.py --reconfigure")
        self.base = f"https://secure.tickspot.com/{t['subscription_id']}/api/v2"
        self.headers = {"Authorization": f"Token token={token}",
                        "User-Agent": f"tickfill ({t['contact_email']})"}

    def get(self, path, **params):
        return http("GET", self.base + path, self.headers, params=params)

    def paged(self, path, **params):
        out, page = [], 1
        while True:
            chunk = self.get(path, page=page, **params) or []
            out += chunk
            if len(chunk) < 100:
                return out
            page += 1

    def users(self):
        return self.get("/users.json") or []

    def projects(self):
        return self.paged("/projects.json")

    def tasks(self, project_id):
        return self.paged(f"/projects/{project_id}/tasks.json")

    def entries(self, start, end, user_id):
        return self.paged("/entries.json", start_date=start.isoformat(),
                          end_date=end.isoformat(), user_id=user_id)

    def create_entry(self, date, hours, notes, task_id):
        return http("POST", self.base + "/entries.json", self.headers,
                    body={"date": date.isoformat(), "hours": hours, "notes": notes, "task_id": task_id})

    def delete_entry(self, entry_id):
        return http("DELETE", f"{self.base}/entries/{entry_id}.json", self.headers)


class Jira:
    FIELDS = ["summary", "issuetype", "parent", "status", "assignee", "created"]

    def __init__(self, cfg):
        j = cfg["jira"]
        token = get_secret("tickfill-jira", j["email"], "JIRA_API_TOKEN")
        if not token:
            raise SystemExit("No Jira API token saved. Run: tickfill.py --reconfigure")
        self.base = j["base_url"].rstrip("/")
        basic = base64.b64encode(f"{j['email']}:{token}".encode()).decode()
        self.headers = {"Authorization": f"Basic {basic}"}

    def get(self, path, **params):
        return http("GET", self.base + path, self.headers, params=params)

    def myself(self):
        return self.get("/rest/api/3/myself")

    def find_users(self, query):
        return self.get("/rest/api/3/user/search", query=query, maxResults=20) or []

    def issue(self, key):
        return self.get(f"/rest/api/3/issue/{key}", fields=",".join(self.FIELDS))

    def changelog(self, key):
        out, start = [], 0
        while True:
            r = self.get(f"/rest/api/3/issue/{key}/changelog", startAt=start, maxResults=100)
            out += r.get("values", [])
            if r.get("isLast", True) or not r.get("values"):
                return out
            start += len(r["values"])

    def search(self, jql, progress=lambda note: None):
        issues, token = [], None
        while True:
            body = {"jql": jql, "fields": self.FIELDS, "expand": "changelog", "maxResults": 50}
            if token:
                body["nextPageToken"] = token
            r = http("POST", self.base + "/rest/api/3/search/jql", self.headers, body=body)
            issues += r.get("issues", [])
            progress(f"{len(issues)} tickets")
            token = r.get("nextPageToken")
            if not token:
                break
        long = [i for i in issues if (i.get("changelog") or {}).get("total", 0) > len(i["changelog"].get("histories", []))]
        for n, i in enumerate(long, 1):
            progress(f"{len(issues)} tickets, full history of {i['key']} ({n}/{len(long)})")
            i["changelog"] = {"histories": self.changelog(i["key"])}
        return issues


class Calendars:
    """Confluence Team Calendars: bank holidays and personal leave."""

    def __init__(self, jira):
        self.base = jira.base + "/wiki/rest/calendar-services/1.0/calendar"
        self.headers = jira.headers

    def list(self, space_key):
        """[(calendar name, {event type: [sub-calendar ids]})]"""
        r = http("GET", self.base + "/subcalendars.json", self.headers,
                 params={"calendarContext": "spaceCalendars", "viewingSpaceKey": space_key})
        out = []
        for p in (r or {}).get("payload", []):
            children = collections.defaultdict(list)
            for c in p.get("childSubCalendars", []):
                children[c["subCalendar"].get("type")].append(c["subCalendar"]["id"])
            out.append((p["subCalendar"]["name"], dict(children)))
        return out

    def days(self, ids, start, end, person=None):
        """{date: title} for all-day events in [start, end]; with person, only their events."""
        out = {}
        for cid in ids:
            r = http("GET", self.base + "/events.json", self.headers,
                     params={"subCalendarId": cid, "userTimeZoneId": "UTC",
                             "start": f"{start - DAY}T00:00:00Z", "end": f"{end + DAY}T23:59:59Z"})
            for e in (r or {}).get("events", []):
                if not e.get("allDay"):
                    continue
                names = [i.get("displayName", "").lower() for i in e.get("invitees") or []]
                if person and person.lower() not in names:
                    continue
                day, last = dt.date.fromisoformat(e["start"][:10]), dt.date.fromisoformat(e["end"][:10])
                while day <= last:
                    if start <= day <= end:
                        out[day] = "Leave" if person else e.get("title", "Bank holiday")
                    day += DAY
        return out


def calendar_absences(cfg, jira, start, end):
    cal, out = cfg["calendars"], {}
    if not cal.get("space_key") or not (cal.get("holidays") or cal.get("leave")):
        return out
    calendars = Calendars(jira)
    found = dict(calendars.list(cal["space_key"]))
    for kind, event_type in (("leave", "leaves"), ("holidays", "other")):
        name = cal.get(kind)
        if not name:
            continue
        if name not in found:
            raise SystemExit(f'Calendar "{name}" (calendars.{kind} in {CONFIG}) does not exist in space '
                             f'{cal["space_key"]}. Available: {", ".join(sorted(found))}')
        person = cfg["jira"]["display_name"] if kind == "leave" else None
        out.update(calendars.days(found[name].get(event_type, []), start, end, person=person))
    return out


# ---------- Outlook (published ICS calendar) ----------

WINDOWS_TZ = {
    "Romance Standard Time": "Europe/Paris", "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest", "Central European Standard Time": "Europe/Warsaw",
    "GMT Standard Time": "Europe/London", "Greenwich Standard Time": "Atlantic/Reykjavik",
    "FLE Standard Time": "Europe/Helsinki", "GTB Standard Time": "Europe/Bucharest",
    "E. Europe Standard Time": "Europe/Chisinau", "Turkey Standard Time": "Europe/Istanbul",
    "Israel Standard Time": "Asia/Jerusalem", "India Standard Time": "Asia/Kolkata",
    "Singapore Standard Time": "Asia/Singapore", "China Standard Time": "Asia/Shanghai",
    "Tokyo Standard Time": "Asia/Tokyo", "AUS Eastern Standard Time": "Australia/Sydney",
    "Eastern Standard Time": "America/New_York", "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver", "Pacific Standard Time": "America/Los_Angeles",
    "SA Eastern Standard Time": "America/Cayenne", "E. South America Standard Time": "America/Sao_Paulo",
    "Argentina Standard Time": "America/Argentina/Buenos_Aires", "UTC": "UTC",
}
WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def ics_time(params, value):
    """-> (wall-clock datetime, zone or None, is_all_day)"""
    if params.get("VALUE") == "DATE" or len(value) == 8:
        return dt.datetime.strptime(value[:8], "%Y%m%d"), None, True
    wall = dt.datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    if value.endswith("Z"):
        return wall, dt.timezone.utc, False
    tzid = params.get("TZID", "").strip('"')
    try:
        return wall, zoneinfo.ZoneInfo(WINDOWS_TZ.get(tzid, tzid)), False
    except Exception:
        return wall, None, False


def to_local(wall, zone):
    return wall.replace(tzinfo=zone).astimezone().replace(tzinfo=None) if zone else wall


def ics_events(text):
    text = re.sub(r"\n[ \t]", "", text.replace("\r\n", "\n"))
    for block in text.split("BEGIN:VEVENT")[1:]:
        props = collections.defaultdict(list)
        for line in block.split("END:VEVENT")[0].strip().split("\n"):
            m = re.match(r'((?:[^":]|"[^"]*")*):(.*)$', line)
            if m:
                name, *params = m.group(1).split(";")
                props[name.upper()].append((dict(x.split("=", 1) for x in params if "=" in x), m.group(2)))
        if props["DTSTART"] and props["DTEND"]:
            yield props


def nth_weekday(year, month, weekday, n):
    days = [dt.date(year, month, d) for d in range(1, 32)
            if d <= 28 or (dt.date(year, month, 28) + DAY * (d - 28)).month == month]
    matching = [d for d in days if d.weekday() == weekday]
    return matching[n - 1 if n > 0 else n] if abs(n) <= len(matching) else None


def recurrences(start, rule, limit):
    """Wall-clock starts of a recurring event, from the first one up to limit."""
    freq, interval = rule.get("FREQ"), int(rule.get("INTERVAL", 1))
    count = int(rule["COUNT"]) if "COUNT" in rule else None
    byday = [d for d in rule.get("BYDAY", "").split(",") if d]

    def candidates():
        if freq == "DAILY":
            day = start
            while True:
                if not byday or day.weekday() in [WEEKDAYS[d[-2:]] for d in byday]:
                    yield day
                day += DAY * interval
        elif freq == "WEEKLY":
            wkst = WEEKDAYS.get(rule.get("WKST", "MO"), 0)
            offsets = sorted((WEEKDAYS[d[-2:]] - wkst) % 7 for d in byday) or [(start.weekday() - wkst) % 7]
            week = start - DAY * ((start.weekday() - wkst) % 7)
            while True:
                for offset in offsets:
                    yield week + DAY * offset
                week += DAY * 7 * interval
        elif freq in ("MONTHLY", "YEARLY"):
            year, month, step = start.year, start.month, interval * (12 if freq == "YEARLY" else 1)
            while True:
                if byday and (byday[0][:-2] or rule.get("BYSETPOS")):
                    n = int(byday[0][:-2] or rule["BYSETPOS"])
                    day = nth_weekday(year, month, WEEKDAYS[byday[0][-2:]], n)
                else:
                    try:
                        day = dt.date(year, month, int(rule.get("BYMONTHDAY", start.day)))
                    except ValueError:
                        day = None
                if day:
                    yield dt.datetime.combine(day, start.time())
                month += step
                year, month = year + (month - 1) // 12, (month - 1) % 12 + 1

    made = 0
    for when in candidates():
        if when < start:
            continue
        if when > limit or (count is not None and made >= count):
            return
        made += 1
        yield when


def outlook_meetings(text, start, end, cfg):
    """-> (first day the feed covers, {date: [(local start, local end, title)]})"""
    o = cfg["outlook"]
    ignore = [x.lower() for x in o["ignore_titles"]]
    counted = {x.upper().replace(" ", "") for x in o["count_shown_as"]}
    always = [x.lower() for x in o["always_count_titles"]]
    events = list(ics_events(text))
    moved = set()
    for e in events:
        for params, value in e["RECURRENCE-ID"]:
            wall, zone, _ = ics_time(params, value)
            moved.add((e["UID"][0][1] if e["UID"] else "", to_local(wall, zone)))
    by_day, first = collections.defaultdict(list), None
    window_end = dt.datetime.combine(end + DAY * 2, dt.time())
    for e in events:
        wall, zone, all_day = ics_time(*e["DTSTART"][0])
        end_wall, end_zone, _ = ics_time(*e["DTEND"][0])
        first = min(first or wall.date(), wall.date())
        title = (e["SUMMARY"][0][1] if e["SUMMARY"] else "").replace(chr(92), "").strip()
        busy = e["X-MICROSOFT-CDO-BUSYSTATUS"][0][1].upper() if e["X-MICROSOFT-CDO-BUSYSTATUS"] else "BUSY"
        low = title.lower()
        if (all_day or (busy not in counted and (busy in ("FREE", "OOF") or not any(x in low for x in always)))
                or (e["STATUS"] and e["STATUS"][0][1].upper() == "CANCELLED")
                or low.startswith(("canceled", "cancelled")) or any(x in low for x in ignore)):
            continue
        duration = to_local(end_wall, end_zone) - to_local(wall, zone)
        if duration <= dt.timedelta(0) or duration > dt.timedelta(hours=12):
            continue
        uid = e["UID"][0][1] if e["UID"] else ""
        if e["RRULE"]:
            rule = dict(x.split("=", 1) for x in e["RRULE"][0][1].split(";") if "=" in x)
            until = to_local(*ics_time({}, rule["UNTIL"])[:2]) if "UNTIL" in rule else None
            if until and len(rule["UNTIL"]) == 8:
                until += DAY
            skipped = {to_local(*ics_time(params, v)[:2]) for params, value in e["EXDATE"] for v in value.split(",")}
            starts = []
            for when in recurrences(wall, rule, window_end):
                local = to_local(when, zone)
                if until and local > until + dt.timedelta(minutes=1):
                    break
                if local not in skipped and (uid, local) not in moved:
                    starts.append(local)
        else:
            starts = [to_local(wall, zone)]
        for local in starts:
            if start <= local.date() <= end:
                by_day[local.date()].append((local, local + duration, title))
    return first, by_day


def outlook_day(meetings):
    """Merge overlapping meetings -> (hours rounded to quarters, notes)."""
    total, busy_until, titles = dt.timedelta(0), None, []
    for begin, finish, title in sorted(meetings):
        if title and title not in titles:
            titles.append(title)
        if busy_until is None or begin >= busy_until:
            total += finish - begin
            busy_until = finish
        elif finish > busy_until:
            total += finish - busy_until
            busy_until = finish
    hours = round(total.total_seconds() / 900) / 4
    notes = ", ".join(titles)
    return hours, notes if len(notes) <= 240 else notes[:239] + "…"


def fetch_outlook(cfg, start, end):
    """-> None when Outlook is off, else (first covered day, {date: [meetings]})."""
    if not cfg["outlook"]["enabled"]:
        return None
    url = get_secret("tickfill-outlook", "ics", "TICKFILL_ICS_URL")
    if not url:
        raise SystemExit("Outlook is enabled but no calendar link is saved. Run: tickfill.py --reconfigure")
    req = urllib.request.Request(url, headers={"User-Agent": "tickfill"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            text = r.read().decode("utf-8", errors="replace")
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        raise SystemExit(f"Could not read the published Outlook calendar ({e}). "
                         "Publish it again and run: tickfill.py --reconfigure")
    if "BEGIN:VCALENDAR" not in text:
        raise SystemExit("The Outlook link did not return a calendar. Use the link that ends in .ics.")
    return outlook_meetings(text, start, end, cfg)


# ---------- setup ----------

def guess_task(tasks, hint):
    return next((t["id"] for t in tasks if hint.lower() in t["name"].lower()), None)


def task_items(tasks):
    return [(t["id"], t["name"]) for t in tasks]


JIRA_TOKEN_PAGE = "https://id.atlassian.com/manage-profile/security/api-tokens"


def login(call, service, account, hint, token_page=None, on_new_token=None):
    """Run a test call; on a rejected login ask for the token again, up to three times."""
    for attempt in range(3):
        try:
            return call()
        except ApiError as e:
            if e.status not in (401, 403) or attempt == 2 or not interactive():
                raise
            if token_page:
                subprocess.run(["open", token_page], capture_output=True)
            store_secret(service, account, hint)
            if on_new_token:
                on_new_token()


def jira_token_saved(cfg):
    cfg["jira"]["token_saved"] = dt.date.today().isoformat()
    save_config(cfg)


def jira_login(cfg):
    """Check the Jira token; when it has expired, open the token page and ask for a new one."""
    me = login(lambda: Jira(cfg).myself(), "tickfill-jira", cfg["jira"]["email"],
               "Jira rejected the login, most likely because the API token expired.\n"
               "The token page is opening in your browser: create a classic token "
               "('Create API token', not 'with scopes'), choose the longest expiry offered, and paste it",
               token_page=JIRA_TOKEN_PAGE, on_new_token=lambda: jira_token_saved(cfg))
    j = cfg["jira"]
    if not j["token_saved"]:
        jira_token_saved(cfg)
    left = j["token_valid_days"] - (dt.date.today() - dt.date.fromisoformat(j["token_saved"])).days
    if left <= 5:
        step.break_line()
        print(f"Note: the Jira API token expires in about {max(left, 0)} days; "
              f"when it does, this script opens the token page and asks for a new one.\n")
    return me


def setup(cfg, force=False):
    """Fill in whatever the config is missing; with force, re-ask everything with saved defaults."""
    j, t = cfg["jira"], cfg["tick"]
    need_jira_token = not (j["email"] and get_secret("tickfill-jira", j["email"], "JIRA_API_TOKEN"))
    need_tick_token = not (t["subscription_id"] and
                           get_secret("tickfill-tick", str(t["subscription_id"]), "TICK_API_TOKEN"))
    incomplete = (need_jira_token or need_tick_token or not j["account_id"] or not t["user_id"]
                  or not t["project_id"] or not all(cfg["role_tasks"].values()))
    if not incomplete and not (cfg["calendars"]["configured"] and cfg["outlook"]["configured"]) and interactive():
        incomplete = True
    if not (force or incomplete):
        return
    if not interactive():
        raise SystemExit("Setup is not finished. Run `tickfill.py --check` in a terminal first.")

    print("== Jira ==")
    if force or not j["base_url"]:
        j["base_url"] = ask("Jira site URL, like https://yourcompany.atlassian.net", j["base_url"]).rstrip("/")
    if force or not j["email"]:
        j["email"] = ask("Atlassian account email", j["email"])
    if need_jira_token or (force and ask("Replace the saved Jira API token? (y/n)", "n") == "y"):
        subprocess.run(["open", JIRA_TOKEN_PAGE], capture_output=True)
        store_secret("tickfill-jira", j["email"], f"Jira API token (create one at {JIRA_TOKEN_PAGE})")
        j["token_saved"] = dt.date.today().isoformat()
    save_config(cfg)
    me = jira_login(cfg)
    jira = Jira(cfg)
    if force or not j["account_id"]:
        people = {me["accountId"]: me["displayName"]}
        if j["account_id"] and j["display_name"]:
            people[j["account_id"]] = j["display_name"]
        while True:
            items = [(k, v + ("  (the account you logged in with)" if k == me["accountId"] else ""))
                     for k, v in people.items()] + [("", "Someone else: search by name")]
            chosen = pick("Whose Jira tickets should fill the timesheet?", items, j["account_id"])
            if chosen:
                break
            found = [u for u in jira.find_users(ask("Name to search")) if u.get("accountType") == "atlassian"]
            if not found:
                print("  No Jira user matches.")
            people.update({u["accountId"]: u["displayName"] for u in found})
        j["account_id"], j["display_name"] = chosen, people[chosen]
    save_config(cfg)

    cal = cfg["calendars"]
    if force or not cal["configured"]:
        print("\n== Vacations and bank holidays (Confluence team calendars) ==")
        space = ask("Confluence space key that holds the calendars, or - to skip", cal["space_key"] or "-")
        cal["space_key"] = None if space == "-" else space.upper()
        for kind, wanted, question in (
                ("holidays", "other", f"Bank holiday calendar for the country {j['display_name']} works in"),
                ("leave", "leaves", f"Calendar where {j['display_name']}'s vacation is entered")):
            if not cal["space_key"]:
                cal[kind] = None
                continue
            found = Calendars(jira).list(cal["space_key"])
            items = [(name, name) for name, children in found if wanted in children] + [("", "None")]
            cal[kind] = pick(question, items, cal[kind] if cal[kind] in dict(items) else None) or None
        cal["configured"] = True
    save_config(cfg)

    o = cfg["outlook"]
    if force or not o["configured"]:
        print("\n== Meetings from Outlook ==")
        print("Real meeting hours can be read from your Outlook calendar. Publish it once in Outlook on the web:\n"
              "  Settings > Calendar > Shared calendars > Publish a calendar > Can view titles and locations\n"
              "and copy the link that ends in .ics. Anyone with that link can read your calendar, so it is\n"
              "kept in the Keychain. Without it, no meeting hours are booked.")
        has_link = bool(get_secret("tickfill-outlook", "ics", "TICKFILL_ICS_URL"))
        default = "keep" if has_link else "-"
        answer = ask("Type y to paste a link" + (", keep to keep the saved one" if has_link else "") +
                     ", or - for no Outlook", default)
        if answer == "y":
            store_secret("tickfill-outlook", "ics", "Published Outlook calendar link (ends in .ics)")
        o["enabled"] = answer == "y" or (answer == "keep" and has_link)
        o["configured"] = True
    save_config(cfg)

    print("\n== Tickspot ==")
    if force or not t["subscription_id"]:
        t["subscription_id"] = ask("Tick subscription ID (shown next to the API token on your Tick profile page)",
                                   t["subscription_id"])
    if force or not t["contact_email"]:
        t["contact_email"] = ask("Contact email sent to Tick in the User-Agent header (Tick requires one)",
                                 t["contact_email"] or j["email"])
    if need_tick_token or (force and ask("Replace the saved Tick API token? (y/n)", "n") == "y"):
        store_secret("tickfill-tick", str(t["subscription_id"]), "Tick API token (from your Tick profile page)")
    save_config(cfg)
    users = login(lambda: Tick(cfg).users(), "tickfill-tick", str(t["subscription_id"]),
                  "Tick rejected the login. Check the subscription ID and paste the API token again")
    tick = Tick(cfg)
    if force or not t["user_id"]:
        match = [u for u in users if u.get("email", "").lower() in (t["contact_email"].lower(), j["email"].lower())]
        if len(match) == 1 and not force:
            t["user_id"] = match[0]["id"]
        else:
            t["user_id"] = pick("Tick user", [(u["id"], f"{u['first_name']} {u['last_name']} <{u['email']}>")
                                              for u in users], t["user_id"] or (match[0]["id"] if match else None))
    if force or not t["project_id"]:
        projects = tick.projects()
        t["project_id"] = pick("Tick project", [(p["id"], p["name"]) for p in projects], t["project_id"])
        t["project_name"] = next(p["name"] for p in projects if p["id"] == t["project_id"])
    tasks = tick.tasks(t["project_id"])
    for role, hint in ROLE_HINTS.items():
        if force or not cfg["role_tasks"][role]:
            current = cfg["role_tasks"][role] or guess_task(tasks, hint)
            cfg["role_tasks"][role] = pick(f"Tick task for {ROLE_LABELS[role]}", task_items(tasks), current)
    save_config(cfg)
    print(f"\nSaved to {CONFIG}\n")


# ---------- allocation ----------

def parse_ts(s):
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return dt.datetime.strptime(s, fmt).astimezone().replace(tzinfo=None)
        except ValueError:
            pass
    return dt.datetime.fromisoformat(s[:19])


def active_intervals(issue, account_id, weights, now):
    """Yield (start, end, weight) while the issue is assigned to account_id in a weighted status."""
    events = []
    for h in (issue.get("changelog") or {}).get("histories", []):
        for item in h.get("items", []):
            if item.get("field") in ("status", "assignee"):
                events.append((parse_ts(h["created"]), item))
    events.sort(key=lambda e: e[0])
    f = issue["fields"]
    status = next((i.get("fromString") for _, i in events if i["field"] == "status"), f["status"]["name"])
    assignee = next((i.get("from") for _, i in events if i["field"] == "assignee"),
                    (f.get("assignee") or {}).get("accountId"))
    cur = parse_ts(f["created"])
    for when, item in events + [(now, None)]:
        if when > cur:
            weight = weights.get((status or "").lower())
            if assignee == account_id and weight:
                yield cur, when, weight
            cur = when
        if item is None:
            break
        if item["field"] == "status":
            status = item.get("toString")
        else:
            assignee = item.get("to")


def daily_load(issues, cfg, start, end, now):
    """{date: {issue_key: weight}} for working days in [start, end]."""
    load = collections.defaultdict(dict)
    cap = cfg["stale_after_working_days"]
    weights = {k.lower(): v for k, v in cfg["status_weights"].items()}
    for issue in issues:
        for seg_start, seg_end, weight in active_intervals(issue, cfg["jira"]["account_id"], weights, now):
            day, counted = seg_start.date(), 0
            while day <= min(seg_end.date(), end) and counted < cap:
                if day.weekday() < 5:
                    counted += 1
                    if day >= start:
                        load[day][issue["key"]] = max(load[day].get(issue["key"], 0), weight)
                day += DAY
    return load


class Mapper:
    """Jira issue -> Tick task id, following the saved task_map and the default rules."""

    def __init__(self, cfg, tasks, issues, jira=None, may_ask=False, remap=()):
        self.cfg, self.tasks, self.jira, self.may_ask = cfg, tasks, jira, may_ask
        self.issues = {i["key"]: i for i in issues}
        self.remap = set(remap)
        self.names = {t["id"]: t["name"] for t in tasks}
        self.defaulted = {}
        self.changed = False

    def lookup(self, key):
        if key not in self.issues and self.jira:
            self.issues[key] = self.jira.issue(key)
        return self.issues.get(key)

    def match_by_name(self, key):
        pattern = re.compile(rf"(?<![\w-]){re.escape(key)}(?!\d)", re.I)
        return next((t["id"] for t in self.tasks if pattern.search(t["name"])), None)

    def choose(self, key, label, default):
        chosen = pick(f"Tick task for {label}", task_items(self.tasks), default)
        self.cfg["task_map"][key] = chosen
        self.changed = True
        self.remap.discard(key)
        return chosen

    def task_for(self, key, depth=0):
        tm, roles = self.cfg["task_map"], self.cfg["role_tasks"]
        issue = self.lookup(key)
        if key in self.remap and self.may_ask:
            return self.choose(key, key, tm.get(key))
        if key in tm:
            return tm[key]
        if issue is None:
            return roles["roadmap"]
        f = issue["fields"]
        parent = (f.get("parent") or {}).get("key")
        itype = f["issuetype"]
        if (itype.get("subtask") or itype["name"].lower() in ("sub-task", "subtask")) and parent and depth < 3:
            return self.task_for(parent, depth + 1)
        if itype["name"].lower() == "bug" or not parent:
            return roles["maintenance"]
        if parent in self.remap and self.may_ask:
            return self.choose(parent, f"tickets under {parent}", tm.get(parent))
        if parent in tm:
            return tm[parent]
        matched = self.match_by_name(parent)
        if matched:
            return matched
        if self.may_ask:
            summary = (f.get("parent") or {}).get("fields", {}).get("summary", "")
            return self.choose(parent, f"tickets under {parent} {summary} (no Tick task has that key)",
                               roles["roadmap"])
        self.defaulted[parent] = roles["roadmap"]
        return roles["roadmap"]


def split_hours(groups, hours):
    """groups: {task_id: weight}. Quarter-hour split that sums exactly to hours."""
    total = sum(groups.values())
    ordered = sorted(groups.items(), key=lambda kv: -kv[1])
    rows = [[task, round(hours * w / total * 4) / 4] for task, w in ordered]
    rows = [r for r in rows if r[1] > 0] or [[ordered[0][0], 0]]
    rows[0][1] += hours - sum(r[1] for r in rows)
    return [(task, h) for task, h in rows if h > 0]


def other_rows(cfg, hours):
    """Time that is neither tickets nor meetings, split over the tasks in other_work.split."""
    other, roles = cfg["other_work"], cfg["role_tasks"]
    groups = collections.defaultdict(float)
    for name, share in other["split"].items():
        if share > 0:
            groups[roles[name] if name in roles else int(name)] += share
    if not groups:
        groups[roles["roadmap"]] = 1
    return [(task, h, other["notes"]) for task, h in split_hours(groups, hours)]


def build_plan(days, load, mapper, cfg, absent, outlook=None):
    """Returns [(date, [(task_id, hours, notes)], other_only)]."""
    roles, per_day = cfg["role_tasks"], cfg["hours_per_day"]
    plan = []
    for day in days:
        if day in absent:
            plan.append((day, [(roles["absence"], per_day, absent[day])], False))
            continue
        meeting_hours, meeting_notes = outlook_day(outlook[1].get(day, []) if outlook else [])
        rest = max(0, per_day - meeting_hours)
        tickets = load.get(day)
        carried = not tickets
        if carried and not cfg["other_work"]["empty_days"]:
            earlier = [d for d in load if d < day and load[d]]
            tickets = load[max(earlier)] if earlier else {}
        rows = [(roles["meetings"], meeting_hours, meeting_notes)] if meeting_hours > 0 else []
        other = rest if not tickets else min(rest, round(cfg["other_work"]["hours_per_day"] * 4) / 4)
        if other > 0:
            rows += other_rows(cfg, other)
            rest -= other
        if rest > 0:
            if tickets:
                groups, keys = collections.defaultdict(float), collections.defaultdict(list)
                for key, weight in tickets.items():
                    task = mapper.task_for(key)
                    groups[task] += weight
                    keys[task].append(key)
                rows += [(task, h, ", ".join(sorted(keys[task]))) for task, h in split_hours(groups, rest)]
        merged = collections.OrderedDict()
        for task, h, notes in rows:
            if task in merged:
                merged[task] = (merged[task][0] + h, ", ".join(x for x in (merged[task][1], notes) if x))
            else:
                merged[task] = (h, notes)
        plan.append((day, [(task, h, notes) for task, (h, notes) in merged.items()], carried))
    return plan


# ---------- output ----------

def short(name, width=44):
    name = re.sub(r"\s+", " ", name)
    return name if len(name) <= width else name[:width - 1] + "…"


def print_plan(plan, names, skipped, mapper):
    totals, last_week = collections.Counter(), None
    reused = "previous day's tickets reused" if not mapper.cfg["other_work"]["empty_days"] else "booked as other work"
    for day, rows, carried in plan:
        week = day.isocalendar()[:2]
        if last_week and week != last_week:
            print()
        last_week = week
        flag = f"  * no ticket activity, {reused}" if carried else ""
        print(f"{day:%a %d %b %Y}  ({sum(h for _, h, _ in rows):.2f} h){flag}")
        for task, hours, notes in rows:
            totals[task] += hours
            print(f"   {hours:>5.2f}  {short(names.get(task, str(task))):<44}  {notes}")
    print("\nTotals")
    for task, hours in totals.most_common():
        print(f"  {hours:>7.2f}  {short(names.get(task, str(task)), 70)}")
    print(f"  {sum(totals.values()):>7.2f}  in {len(plan)} days")
    if skipped:
        print("\nSkipped (already have time in Tick): " +
              ", ".join(f"{d:%d %b} {h:g}h" for d, h in sorted(skipped.items())))
    if mapper.defaulted:
        print("\nParents without a Tick task, sent to Epics Roadmap: " + ", ".join(sorted(mapper.defaulted)) +
              "\n  (change with --remap KEY)")


def parse_days(spec):
    days = set()
    for part in filter(None, (p.strip() for p in spec.split(","))):
        a, _, b = part.partition("..")
        start = dt.date.fromisoformat(a)
        end = dt.date.fromisoformat(b) if b else start
        while start <= end:
            days.add(start)
            start += DAY
    return days


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="start", help="first day, YYYY-MM-DD (default: day after the last filled day)")
    ap.add_argument("--to", dest="end", help="last day, YYYY-MM-DD (default: today)")
    ap.add_argument("--absent", default="", help="absent days: 2026-10-29,2026-11-02..2026-11-04")
    ap.add_argument("--apply", action="store_true", help="create the entries in Tickspot after confirmation")
    ap.add_argument("--yes", action="store_true", help="with --apply: do not ask for confirmation")
    ap.add_argument("--check", action="store_true", help="test both logins and list the Tick tasks")
    ap.add_argument("--reconfigure", action="store_true", help="re-ask every saved choice")
    ap.add_argument("--remap", action="append", default=[], metavar="KEY",
                    help="choose the Tick task again for a parent (EPIC-12) or a single ticket (PROJ-345)")
    ap.add_argument("--no-calendar", action="store_true", help="ignore the Confluence holiday and leave calendars")
    ap.add_argument("--no-ask", action="store_true", help="never prompt; unknown parents go to Epics Roadmap")
    ap.add_argument("--undo", metavar="FILE", help="delete the entries recorded in an applied-*.json file")
    args = ap.parse_args()

    cfg = load_config()
    setup(cfg, force=args.reconfigure)
    tick = Tick(cfg)

    if args.undo:
        with open(args.undo) as f:
            created = json.load(f)
        if not args.yes and input(f"Delete {len(created)} Tick entries? Type yes: ").strip() != "yes":
            raise SystemExit("Nothing deleted.")
        for e in created:
            tick.delete_entry(e["id"])
            print(f"deleted {e['id']}  {e['date']}  {e['hours']}h")
        return

    with step("Reading Tick tasks") as s:
        tasks = tick.tasks(cfg["tick"]["project_id"])
        s.result = count_of(len(tasks), "task")
    names = {t["id"]: t["name"] for t in tasks}
    with step("Checking Jira login") as s:
        me = jira_login(cfg)
        s.result = me["displayName"]
    jira = Jira(cfg)

    if args.check:
        print(f"Jira: logged in as {me['displayName']}; reading tickets of {cfg['jira']['display_name']}")
        print(f"Tick: user {cfg['tick']['user_id']}, project {cfg['tick']['project_name']} ({len(tasks)} tasks)")
        for role, task in cfg["role_tasks"].items():
            print(f"  {role:<12} -> {names.get(task, task)}")
        for key, task in cfg["task_map"].items():
            print(f"  {key:<12} -> {names.get(task, task)}")
        print("\nTick tasks (id, name)")
        for task in sorted(tasks, key=lambda t: t["name"]):
            print(f"  {task['id']:>10}  {task['name']}")
        return

    today = dt.date.today()
    end = dt.date.fromisoformat(args.end) if args.end else today
    lookback = dt.date.fromisoformat(args.start) if args.start else end - DAY * 180
    booked = collections.Counter()
    with step("Reading your Tick entries") as s:
        for e in tick.entries(lookback, end, cfg["tick"]["user_id"]):
            booked[dt.date.fromisoformat(e["date"])] += float(e["hours"])
        s.result = f"last filled day {max(booked):%a %d %b}" if booked else "none"
    if args.start:
        start = dt.date.fromisoformat(args.start)
    else:
        filled = [d for d, h in booked.items() if h > 0]
        if not filled:
            raise SystemExit("No Tick entries in the last 180 days; pass --from YYYY-MM-DD.")
        start = max(filled) + DAY

    absent = {}
    if not args.no_calendar and cfg["calendars"].get("space_key"):
        with step("Reading holidays and leave") as s:
            absent = calendar_absences(cfg, jira, start, end)
            s.result = count_of(len(absent), "day") + " off"
    absent.update({d: "" for d in parse_days(args.absent) | parse_days(",".join(cfg["absent_days"]))})
    weekdays = [start + DAY * n for n in range((end - start).days + 1) if (start + DAY * n).weekday() < 5]
    days = [d for d in weekdays if booked[d] == 0]
    skipped = {d: booked[d] for d in weekdays if booked[d] > 0}
    if not days:
        print(f"Nothing to fill: no empty working day between {start} and {end}." if start <= end
              else f"Nothing to fill: Tick already has time up to {start - DAY:%a %d %b}.")
        return

    history_from = start - DAY * 30
    with step("Reading Jira tickets") as s:
        issues = jira.search(f'assignee was "{cfg["jira"]["account_id"]}" AND updated >= "{history_from}" '
                             f"ORDER BY updated DESC", progress=s.update)
        s.result = count_of(len(issues), "ticket")
    load = daily_load(issues, cfg, history_from, end, dt.datetime.now())
    outlook = None
    if cfg["outlook"]["enabled"]:
        with step("Reading Outlook calendar") as s:
            outlook = fetch_outlook(cfg, start, end)
            s.result = count_of(sum(len(v) for v in outlook[1].values()), "meeting")
    mapper = Mapper(cfg, tasks, issues, jira, may_ask=interactive() and not args.no_ask, remap=args.remap)
    with step("Planning " + count_of(len(days), "day")):
        plan = build_plan(days, load, mapper, cfg, absent, outlook)
    if mapper.changed:
        save_config(cfg)

    print(f"\nTick project {cfg['tick']['project_name']}, tickets of {cfg['jira']['display_name']}, "
          f"{len(issues)} tickets read\n")
    print_plan(plan, names, skipped, mapper)
    if not cfg["outlook"]["enabled"]:
        print("\nNo Outlook calendar is connected, so no meeting hours are booked (see README, or --reconfigure).")

    if not args.apply:
        print("\nPreview only. Add --apply to create these entries.")
        return
    count = sum(len(rows) for _, rows, _ in plan)
    if not args.yes:
        if not interactive():
            raise SystemExit("--apply needs a terminal to confirm (or --yes).")
        if input(f"\nCreate {count} entries on {len(plan)} days in Tickspot? Type yes: ").strip() != "yes":
            raise SystemExit("Nothing written.")
    log_path = os.path.join(CONFIG_DIR, f"applied-{dt.datetime.now():%Y%m%d-%H%M%S}.json")
    created = []
    print(f"\nCreating {count} entries in Tickspot")
    try:
        for day, rows, _ in plan:
            for task, hours, notes in rows:
                e = tick.create_entry(day, hours, notes, task)
                created.append({"id": e["id"], "date": day.isoformat(), "hours": hours, "task_id": task})
                time.sleep(0.15)
            print(f"{day:%a %d %b}  {len(rows)} entries created  ({len(created)} of {count})")
    finally:
        if created:
            with open(log_path, "w") as f:
                json.dump(created, f, indent=1)
            print(f"\n{len(created)} entries created. Undo with: tickfill.py --undo {log_path}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nStopped.")
