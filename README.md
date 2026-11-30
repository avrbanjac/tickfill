# tickfill

Fills Tickspot from your Jira ticket activity. It shows a preview first and writes nothing until you run it with `--apply`.

One Python file, no dependencies. Needs Python 3.9+ and macOS (secrets are kept in the Keychain).

## What it does

For every working day that has 0 hours in Tick:

- **Meetings** from your Outlook calendar go to the meetings task. Without an Outlook calendar link, no meeting hours are booked.
- **The rest of the day** is split over the tickets that were assigned to you and In Progress (or, with less weight, In Review) that day.
- **Ticket → Tick task:**
  1. a sub-task follows its parent story;
  2. a bug, or a ticket without a parent, goes to the maintenance task;
  3. a ticket whose parent key appears in a Tick task name (`EPIC-12 …`) goes to that task;
  4. any other parent goes to the roadmap task, or to whatever you pick for it.
- **Other work** (support, writing tickets, docs): a day without any active ticket is split over the tasks in `other_work.split`, by default half maintenance and half roadmap. You can also reserve a fixed number of hours for it every day.
- **Bank holidays and your leave** are read from the Confluence team calendars and booked as 8 h on the absence task.

Each day adds up to exactly 8 hours, in quarter hours. The one exception is a day with more than 8 hours of meetings: it is booked with the real meeting hours and nothing else. Days that already have time in Tick are never touched.

## Setup

```
python3 tickfill.py --check
```

It asks once for:

| What | Where to find it |
|---|---|
| Jira site URL and your Atlassian email | |
| Jira API token | https://id.atlassian.com/manage-profile/security/api-tokens → "Create API token" (the classic one, not "with scopes") |
| Whose tickets to use | pick from the list |
| Confluence space key with the team calendars | the `XYZ` in `/wiki/spaces/XYZ/calendars`; `-` to skip |
| Bank holiday calendar and leave calendar | pick from the list |
| Outlook calendar link (optional) | see "Meetings from Outlook" below |
| Tick subscription ID and API token | your profile page in Tick |
| Tick project and the four general tasks (meetings, maintenance, roadmap, absence) | pick from the list |

Tokens are stored in the macOS Keychain. Everything else is saved in `~/.config/tickfill/config.json`; edit that file or run `--reconfigure` to change it.

The Jira token expires (often after 30 days). When it does, the script opens the token page, asks for the new token and carries on.

## Meetings from Outlook

Each day gets the hours of the meetings that are really in your calendar, and their titles go into the Tick notes. Without a calendar link the whole day goes to tickets.

1. Open https://outlook.office.com/calendar in the browser (the Mac app does not have this setting).
2. Settings (gear icon) → Calendar → Shared calendars → **Publish a calendar**.
3. Choose your calendar and "Can view titles and locations", then Publish.
4. Copy the **ICS** link (it ends in `.ics`) and paste it when setup asks for it, or run `--reconfigure`.

Anyone who has the link can read your calendar, so the script keeps it in the Keychain and never in the config file. To revoke it, press "Unpublish" in the same Outlook screen.

What counts as a meeting:

- Timed events shown as Busy or Tentative. Tentative is included because invitations you never answered (often the daily standup) are stored that way. Set `outlook.count_shown_as` to `["busy"]` to leave them out, and name the ones you do attend in `outlook.always_count_titles`, for example `["daily scrum"]`.
- Not counted: all-day events, events shown as Free or Out of office, cancelled ones, and titles containing a word from `outlook.ignore_titles` (default `lunch`, `focus time`).
- Overlapping meetings are counted once. The day's total is rounded to a quarter hour. It is not capped: 9 hours of meetings are booked as 9 hours.

## Use

```
python3 tickfill.py                      # preview every empty working day since the last filled one
python3 tickfill.py --from 2026-09-14 --to 2026-09-18
python3 tickfill.py --absent 2026-10-29,2026-11-02..2026-11-04   # extra days off
python3 tickfill.py --remap EPIC-12      # pick another Tick task for a parent or a single ticket
python3 tickfill.py --apply              # preview, ask for "yes", then create the entries
python3 tickfill.py --undo ~/.config/tickfill/applied-<timestamp>.json
```

Try one day first (`--from D --to D --apply`) and look at it in the Tick timecard.

## Config

The config is one JSON file: `~/.config/tickfill/config.json`. Setup writes it; after that you can change it in two ways.

- **Ask again:** `python3 tickfill.py --reconfigure` goes through every setup question with your current answer preselected. `--remap KEY` asks again for one parent or ticket.
- **Edit the file:** open it in any editor, change a value and save. The next run uses it; there is nothing to restart.

```
open -e ~/.config/tickfill/config.json     # open in TextEdit
python3 tickfill.py                        # preview with the new values, writes nothing
```

A few rules for editing:

- It must stay valid JSON: double quotes, no comma after the last item, `true` / `false` / `null` in lower case. If the file is broken the script stops with a JSON error that names the line.
- You only need the keys you want to change. A key you leave out gets its default.
- Changing the config never changes entries that are already in Tick. It only affects days that are still empty.
- Tokens and the Outlook link are not in this file (they are in the Keychain), so the file is safe to show to a colleague.

### Settings you are likely to change

The example below shows the default values, except `calendars`, `absent_days` and `task_map`, which are filled in as samples.

```json
{
  "hours_per_day": 8,
  "status_weights": {"in progress": 1.0, "in review": 0.3},
  "stale_after_working_days": 10,
  "other_work": {
    "split": {"maintenance": 0.5, "roadmap": 0.5},
    "empty_days": true,
    "hours_per_day": 0,
    "notes": "Support, tickets, docs"
  },
  "outlook": {"count_shown_as": ["busy", "tentative"], "ignore_titles": ["lunch", "focus time"]},
  "calendars": {"holidays": "Bank Holidays Spain", "leave": "Team leave"},
  "absent_days": ["2026-12-24", "2026-12-28..2026-12-30"],
  "task_map": {"EPIC-12": 12345678}
}
```

| Key | Default | What it does |
|---|---|---|
| `hours_per_day` | `8` | Hours every day adds up to. A day with more meeting hours than this keeps the meeting hours. |
| `status_weights` | `{"in progress": 1.0, "in review": 0.3}` | Which Jira statuses count as work, and how much. `"in review": 0.3` means a ticket in review gets 30% of the share of one in progress. Status names in lower case. |
| `stale_after_working_days` | `10` | A ticket left In Progress stops counting after this many working days. |
| `other_work.split` | `{"maintenance": 0.5, "roadmap": 0.5}` | Where time that is neither tickets nor meetings goes, as shares. A key is `meetings`, `maintenance`, `roadmap` or a Tick task id. The shares do not have to add up to 1; `{"maintenance": 1, "roadmap": 3}` gives 25% / 75%. |
| `other_work.empty_days` | `true` | `true`: a day without active tickets is booked as other work. `false`: it reuses the previous day's tickets. |
| `other_work.hours_per_day` | `0` | Hours of other work on every day, also on days with tickets. `0` switches it off. |
| `other_work.notes` | `"Support, tickets, docs"` | Text for the Tick notes of other work. |
| `outlook.count_shown_as` | `["busy", "tentative"]` | Which "Show as" values in Outlook count as a meeting. Use `["busy"]` to leave out invitations you never answered. Other values are `free`, `oof` (out of office) and `workingelsewhere`. |
| `outlook.always_count_titles` | `[]` | A meeting whose title contains one of these words counts even when it is shown as Tentative (not when shown as Free or Out of office). Use it with `"count_shown_as": ["busy"]` to count only the tentative meetings you name, for example `["daily scrum"]`. Case does not matter. |
| `outlook.ignore_titles` | `["lunch", "focus time"]` | A meeting whose title contains one of these words is not counted. Case does not matter. |
| `outlook.enabled` | set by setup | `false` switches Outlook meetings off without removing the link. |
| `calendars.holidays` | set by setup | Name of the bank holiday calendar for your country. `null` switches it off. |
| `calendars.leave` | set by setup | Name of the calendar your vacation is entered in. `null` switches it off. |
| `absent_days` | `[]` | Extra days off that are in no calendar. Single dates or ranges with `..`. |
| `task_map` | `{}` | Your saved choices: Jira parent or ticket key → Tick task id. Remove a line to be asked again. |
| `role_tasks` | set by setup | Tick task ids for meetings, maintenance, roadmap and absence. Easier to change with `--reconfigure`. |

The Tick task ids are listed by `python3 tickfill.py --check`.

### Examples

Book one hour of support every day, three quarters of it on maintenance:

```json
"other_work": {"split": {"maintenance": 3, "roadmap": 1}, "hours_per_day": 1}
```

Do not count the weekly social and anything called "hold":

```json
"outlook": {"ignore_titles": ["lunch", "focus time", "social", "hold"]}
```

Count only accepted meetings, plus the daily standup you never answered:

```json
"outlook": {"count_shown_as": ["busy"], "always_count_titles": ["daily scrum"]}
```

Count tickets in testing as light work too:

```json
"status_weights": {"in progress": 1.0, "in review": 0.3, "in test": 0.1}
```

## Limits

- Leave is matched by your Jira display name among the invitees of all-day events in the leave calendar. Half days are ignored.
- A day without any ticket activity is marked `*` in the preview.
