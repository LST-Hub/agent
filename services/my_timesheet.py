"""
'my timesheet' in the Agent chat: the person's own TaskSprint entries for a day or a period (read only).

Anyone in CHAT_ALLOCATION_USERS can send it: "my timesheet" (this week), "my timesheet yesterday", "show my
timesheet last week", "my hours this month", "what did I log on Monday", "my timesheet 16 Dec". Only the
sender's own entries are read. The answer: every entry (day, project - task, hours, status, description) or,
for long periods, one line per day; totals per status; working days with nothing logged.
Filling in the timesheet stays "timesheet" / "fill my timesheet" (services/chat_timesheets.py).
"""
import html
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Sequence, Tuple


MAX_DAYS = 62                      # longest period answered (about two months)
CARD_BUDGET = 24000                # bytes: above this the card shows one row per day instead of every entry
DESCRIPTION_CHARS = 70             # description shown in the card (TaskSprint has the full text)
HTML_ENTRIES = 40                  # text answer: entries listed one by one up to this many, else per day

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

_VIEW = re.compile(
    r"^(please |pls |hi |hello )*"
    r"((show|view|see|check|get|send|give|share|list|display)( me)? |(what|whats|what s|how many|how much)"
    r"( is| are| were| was)? )?"
    r"(all )?my (own )?"
    r"(?P<pre>((last|this|previous|past) )?(yesterday|today|week|month|monday|tuesday|wednesday|thursday|friday"
    r"|saturday|sunday|mon|tue|wed|thu|fri)(s| s)? )?"
    r"(time ?sheets?|time ?sheet entries|entries|logged hours|hours logged|hours|logs?|log)"
    r"(?P<rest>( .*)?)$")
_LOGGED = re.compile(
    r"^(please |pls )?(what|how much|how many hours|how many hrs)( time)? (did|have|has) i "
    r"(log|logged|fill|filled|book|booked|submit|submitted|enter|entered)(?P<rest>( .*)?)$")
_FILLER = {"for", "from", "of", "on", "in", "please", "pls", "tasksprint", "the", "so", "far", "till", "until",
           "now", "date", "day", "entries", "details", "detail", "with", "descriptions", "description", "status",
           "is", "was", "what", "did", "i", "log", "logged", "plz", "kindly"}


@dataclass
class Period:
    first: date
    last: date
    label: str                       # "this week", "yesterday", "on Wed 16 Dec"


@dataclass
class Entry:
    day: date
    project: str
    task: str
    seconds: int
    description: str
    status: str                      # Draft / Pending / Approved / Rejected


@dataclass
class MyTimesheet:
    period: Period
    entries: List[Entry] = field(default_factory=list)
    missing: List[date] = field(default_factory=list)    # working days before today with nothing logged


def _key(text: str) -> str:
    """Lower case, markup and punctuation gone; '-' and '/' kept for dates (16-12, 16/12/2026)."""
    plain = html.unescape(re.sub(r"<[^>]+>", " ", text or "")).lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9/\-]+", " ", plain)).strip(" -/")


def _day_value(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _weekday(rest: str, today: date) -> Optional[Period]:
    words = rest.split()
    for i, w in enumerate(words):
        name = next((d for d in WEEKDAYS if w in (d, d[:3])), None)
        if name is None:
            continue
        back = (today.weekday() - WEEKDAYS.index(name)) % 7
        if i > 0 and words[i - 1] in ("last", "previous") and back == 0:
            back = 7
        d = today - timedelta(days=back)
        leftover = [x for j, x in enumerate(words) if j != i and not (j == i - 1 and x in ("last", "previous", "this"))]
        if all(x in _FILLER for x in leftover):
            return Period(d, d, f"on {d:%a %d %b}")
    return None


def _a_date(rest: str, today: date) -> Optional[Period]:
    """'16 dec', '16 december 2026', '16-12', '16/12/2026', '2026-12-16'."""
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", rest)
    try:
        if m:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        else:
            m = re.search(r"\b(\d{1,2})[/\-](\d{1,2})(?:[/\-](\d{2,4}))?\b", rest)
            if m:
                year = int(m.group(3)) if m.group(3) else today.year
                year += 2000 if year < 100 else 0
                d = date(year, int(m.group(2)), int(m.group(1)))
            else:
                m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)? ([a-z]{3,9})(?: (\d{4}))?\b", rest) or \
                    re.search(r"\b([a-z]{3,9}) (\d{1,2})(?:st|nd|rd|th)?(?: (\d{4}))?\b", rest)
                if not m:
                    return None
                a, b = m.group(1), m.group(2)
                day_s, month_s = (a, b) if a.isdigit() else (b, a)
                if month_s[:3] not in MONTHS:
                    return None
                year = int(m.group(3)) if m.group(3) else today.year
                d = date(year, MONTHS.index(month_s[:3]) + 1, int(day_s))
                if not m.group(3) and d > today:
                    d = d.replace(year=d.year - 1)
    except ValueError:
        return None
    leftover = (rest[:m.start()] + " " + rest[m.end():]).split()
    if not all(x in _FILLER for x in leftover):
        return None
    return Period(d, d, f"on {d:%a %d %b %Y}" if d.year != today.year else f"on {d:%a %d %b}")


def period_for(rest: str, today: date) -> Optional[Period]:
    """The period named after 'my timesheet' (nothing = this week); None when the words are not understood."""
    from services import pm_commands as pmc
    words = [w for w in rest.split() if w not in _FILLER]
    if not words:
        first, last, label = pmc.period_dates("this_week", today)
        return Period(first, last, label)
    named = pmc.period_from_text(rest)
    if named is not None:
        known = {"last", "this", "week", "month", "previous", "past", "current", "work", "yesterday", "today"}
        if all(w in known for w in words):
            first, last, label = pmc.period_dates(named, today)
            return Period(first, last, label)
        return None
    return _weekday(" ".join(words), today) or _a_date(rest, today)


def view_request(text: str, today: date) -> Optional[Period]:
    """'my timesheet [period]' / 'what did I log [period]': the period asked for, else None."""
    key = _key(text)
    m = _VIEW.match(key) or _LOGGED.match(key)
    if not m:
        return None
    pre = (m.groupdict().get("pre") or "").strip()      # "my yesterday's timesheet": the period before the noun
    pre = re.sub(r"( s|s)$", "", pre)                     # yesterday's / yesterdays -> yesterday
    return period_for(f"{pre} {m.group('rest').strip()}".strip(), today)


def collect(rows: Sequence[Dict], period: Period, today: date, user_id: int) -> MyTimesheet:
    """rows: TimesheetRepository.get_user_entries (rejected included)."""
    from utils.date_utils import is_floater_holiday, is_holiday, is_weekend
    out = MyTimesheet(period)
    for r in rows:
        status = "Rejected" if r.get("rejected") else (r.get("status") or "Draft")
        out.entries.append(Entry(_day_value(r["date"]), r.get("projectName") or "Idle", r.get("taskName") or "",
                                 int(r.get("seconds") or 0), (r.get("description") or "").strip(), status))
    logged = {e.day for e in out.entries if e.status != "Rejected"}
    d = period.first
    while d <= min(period.last, today - timedelta(days=1)):
        if d not in logged and not is_weekend(d) and not is_holiday(d) and not is_floater_holiday(d, user_id):
            out.missing.append(d)
        d += timedelta(days=1)
    return out


def _h(seconds: int) -> str:
    return f"{seconds / 3600:g} h"


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def _range(p: Period) -> str:
    return f"{p.first:%a %d %b}" if p.first == p.last else f"{p.first:%a %d %b} - {p.last:%a %d %b}"


def totals(sheet: MyTimesheet) -> List[Tuple[str, int]]:
    """(status, seconds) in a fixed order, only statuses that occur."""
    sums: Dict[str, int] = {}
    for e in sheet.entries:
        sums[e.status] = sums.get(e.status, 0) + e.seconds
    return [(s, sums[s]) for s in ("Approved", "Pending", "Draft", "Rejected") if s in sums]


def _by_day(sheet: MyTimesheet) -> List[Tuple[date, int, str]]:
    days: Dict[date, List[Entry]] = {}
    for e in sheet.entries:
        days.setdefault(e.day, []).append(e)
    out = []
    for d in sorted(days):
        counted = [e for e in days[d] if e.status != "Rejected"]
        statuses = sorted({e.status for e in days[d]})
        out.append((d, sum(e.seconds for e in counted), ", ".join(statuses)))
    return out


def _summary_lines(sheet: MyTimesheet) -> List[str]:
    counted = sum(e.seconds for e in sheet.entries if e.status != "Rejected")
    lines = [f"Total: {_h(counted)}" + (" (" + ", ".join(f"{s} {_h(v)}" for s, v in totals(sheet)) + ")"
                                        if sheet.entries else "")]
    if sheet.missing:
        lines.append("Nothing logged on: " + ", ".join(f"{d:%a %d %b}" for d in sheet.missing))
    if any(e.status == "Rejected" for e in sheet.entries):
        lines.append("Rejected entries are not counted in the total: correct them in TaskSprint and submit again.")
    return lines


def to_html(sheet: MyTimesheet) -> str:
    p = sheet.period
    head = f"<p>Your timesheet {_esc(p.label)} ({_esc(_range(p))}):</p>"
    if not sheet.entries:
        body = "<p>No entries in TaskSprint for this period.</p>"
    elif len(sheet.entries) <= HTML_ENTRIES:
        items = "".join(
            f"<li><b>{e.day:%a %d %b}</b>: {_esc(e.project)} - {_esc(e.task)}, {_h(e.seconds)} ({_esc(e.status)})"
            + (f": {_esc(e.description)}" if e.description else "") + "</li>" for e in sheet.entries)
        body = f"<ul>{items}</ul>"
    else:
        items = "".join(f"<li><b>{d:%a %d %b}</b>: {_h(s)} ({_esc(st)})</li>" for d, s, st in _by_day(sheet))
        body = f"<ul>{items}</ul><p><i>One line per day; ask for one day (e.g. <b>my timesheet yesterday</b>) " \
               "to see every entry.</i></p>"
    tail = "".join(f"<p>{_esc(line)}</p>" for line in _summary_lines(sheet))
    return head + body + tail + ("<p><i>To change or retract an entry use TaskSprint; send <b>timesheet</b> "
                                 "to fill in today's.</i></p>")


def to_card(sheet: MyTimesheet) -> Optional[Dict]:
    from services import teams_cards as tc
    p = sheet.period
    if not sheet.entries:
        return None
    head = tc.text(f"Your timesheet {p.label}", weight="Bolder", size="Medium")
    sub = tc.text(_range(p), isSubtle=True, size="Small", spacing="None")
    tail = [tc.text(line, size="Small") for line in _summary_lines(sheet)]
    tail.append(tc.text("Change or retract entries in TaskSprint; send timesheet to fill in today's.",
                        isSubtle=True, size="Small"))

    def short(s: str) -> str:
        return s if len(s) <= DESCRIPTION_CHARS else s[:DESCRIPTION_CHARS - 1].rstrip() + "…"

    detail = tc.table(["Date", "Project - Task", "Hours", "Status", "Description"],
                      [(f"{e.day:%a %d %b}", f"{e.project} - {e.task}", f"{e.seconds / 3600:g}", e.status,
                        short(e.description) or "-") for e in sheet.entries], numeric=(2,))
    card = tc.card([head, sub, detail] + tail, version=tc.TABLE_VERSION)
    if len(json.dumps(card)) <= CARD_BUDGET:
        return card
    per_day = tc.table(["Date", "Hours", "Status"],
                       [(f"{d:%a %d %b}", f"{s / 3600:g}", st) for d, s, st in _by_day(sheet)], numeric=(1,))
    note = tc.text("One row per day; ask for one day (e.g. my timesheet yesterday) to see every entry.",
                   isSubtle=True, size="Small")
    return tc.card([head, sub, per_day, note] + tail, version=tc.TABLE_VERSION)
