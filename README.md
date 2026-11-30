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
- **Bank holidays and your leave** are read from the Confluence team calendars and booked as 8 h on the absence task.

Each day adds up to exactly 8 hours, in quarter hours. Days that already have time in Tick are never touched.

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

- Timed events shown as Busy or Tentative. Tentative is included because invitations you never answered (often the daily standup) are stored that way; set `outlook.count_tentative` to `false` to leave them out.
- Not counted: all-day events, events shown as Free or Out of office, cancelled ones, and titles containing a word from `outlook.ignore_titles` (default `lunch`, `focus time`).
- Overlapping meetings are counted once. The day's total is rounded to a quarter hour.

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

## Things to adjust in the config

- `outlook.count_tentative`, `outlook.ignore_titles`: which Outlook events count as meetings.
- `status_weights`: which Jira statuses count as work, and how much.
- `stale_after_working_days`: a ticket left In Progress stops counting after this many working days.
- `task_map`: your saved parent → Tick task choices.
- `absent_days`: extra days off that are not in a calendar.
- `calendars.holidays`: the name of the bank holiday calendar for your country, for example `"Bank Holidays Spain"`. `calendars.leave`: the calendar your vacation is entered in. Set either to `null` to switch it off.

## Limits

- Leave is matched by your Jira display name among the invitees of all-day events in the leave calendar. Half days are ignored.
- A day without any ticket activity reuses the previous day's tickets and is marked `*` in the preview.
