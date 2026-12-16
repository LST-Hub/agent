"""
Teams nudges from the agent account (teams-signin), used by:

  approval-reminders     PMs: timesheet hours on their projects still waiting for approval (Mondays)
  description-reminders  people: today's TaskSprint entries with no or a very short description (evenings)

Same rules as the `daily` timesheet reminder:
- Teams 1:1 message from the signed-in account; email only when Teams cannot deliver (login problem, no chat).
- At most one message of each kind per person per day (notification_log).
- IGNORE_ID people are never messaged and their hours are not counted.
- Test mode: TEAMS_DM_TEST_RECIPIENT (or --dm-to) gets the messages instead, at most TEST_MESSAGE_LIMIT, each marked
  with who it was meant for.
Reads TaskSprint only.
"""

import html
import json
import logging
import os
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, Iterable, List, Optional, Sequence

logger = logging.getLogger(__name__)

TEST_MESSAGE_LIMIT = 3
MIN_DESCRIPTION_LENGTH = 10          # same as daily-ops "short descriptions"
APPROVAL_DAYS = 90                   # look back this far for waiting approvals
APPROVAL_GRACE_DAYS = 2              # entries newer than this are normal, not nagged about
MAX_LINES = 15
ACTIVE_EMP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "active_emp.json")


@dataclass
class Nudge:
    user_id: int
    name: str
    email: str
    html: str
    subject: str = ""                # email fallback subject
    summary: str = ""                # one line for logs and the summary email
    status: str = ""


def office_email(user_id: int, fallback: str, mapping: Optional[Dict[int, str]] = None) -> str:
    """active_emp.json (user id -> office email) first, then the TaskSprint email."""
    if mapping is None:
        mapping = load_active_emp()
    return mapping.get(user_id) or fallback or ""


def load_active_emp(path: str = ACTIVE_EMP) -> Dict[int, str]:
    try:
        with open(path, encoding="utf-8") as f:
            return {int(k): v for k, v in json.load(f).items()}
    except Exception as exc:             # the TaskSprint email still works
        logger.warning(f"active_emp.json not loaded: {exc}")
        return {}


def first_name(name: str) -> str:
    return (name or "").strip().split(" ")[0] or "there"


def hours(seconds) -> str:
    return f"{round(int(seconds or 0) / 3600, 1):g} h"


# ------------------------------------------------------------------ approval reminders (PMs)

@dataclass
class PmBacklog:
    pm_id: int
    pm_name: str
    pm_email: str
    seconds: int = 0
    oldest: Optional[date] = None
    projects: Dict[str, Dict] = field(default_factory=dict)   # name -> {seconds, oldest, people: {name: seconds}}
    skipped: str = ""                # why this PM gets no message (shown in the summary)


def _day(v):
    return v.date() if hasattr(v, "date") and callable(v.date) else v


def pm_backlogs(rows: Iterable[Dict], ignore_ids: Sequence[int], skip_pm_ids: Dict[int, str]) -> List[PmBacklog]:
    """Group waiting-approval rows by the project's PM; largest backlog first. Rows of IGNORE_ID people, the PM's
    own hours (someone else approves those) and projects without an active PM are left out. PMs in skip_pm_ids
    ({id: reason}) are kept with .skipped set, so the summary still shows their backlog."""
    ignored = set(ignore_ids)
    out: Dict[int, PmBacklog] = {}
    for r in rows:
        pm_id = r.get("pmId")
        if r["userId"] in ignored or not pm_id or r["userId"] == pm_id or not r.get("pmActive", 1):
            continue
        b = out.setdefault(pm_id, PmBacklog(pm_id, r.get("pmName") or "", r.get("pmEmail") or "",
                                            skipped=skip_pm_ids.get(pm_id, "")))
        seconds, oldest = int(r["seconds"] or 0), _day(r["oldest"])
        p = b.projects.setdefault(r["projectName"], {"seconds": 0, "oldest": oldest, "people": defaultdict(int)})
        p["seconds"] += seconds
        p["oldest"] = min(p["oldest"], oldest)
        p["people"][r.get("userName") or str(r["userId"])] += seconds
        b.seconds += seconds
        b.oldest = oldest if b.oldest is None else min(b.oldest, oldest)
    return sorted((b for b in out.values() if b.seconds), key=lambda b: -b.seconds)


def approval_html(b: PmBacklog, approvals_url: str) -> str:
    e = lambda v: html.escape(str(v), quote=False)  # noqa: E731
    lines = [f"<i>Automated reminder:</i> Hi {e(first_name(b.pm_name))}, <b>{hours(b.seconds)}</b> of timesheets on your "
             f"projects are waiting for your approval in TaskSprint (oldest from {b.oldest:%d-%m-%Y}):<br>"]
    projects = sorted(b.projects.items(), key=lambda kv: -kv[1]["seconds"])
    for name, p in projects[:MAX_LINES]:
        people = sorted(p["people"].items(), key=lambda kv: -kv[1])
        who = ", ".join(f"{e(first_name(n))} {hours(s)}" for n, s in people[:4])
        more = f" +{len(people) - 4} more" if len(people) > 4 else ""
        lines.append(f"&bull; {e(name)}: <b>{hours(p['seconds'])}</b> since {p['oldest']:%d-%m} ({who}{more})<br>")
    if len(projects) > MAX_LINES:
        lines.append(f"&bull; and {len(projects) - MAX_LINES} more projects<br>")
    link = f' <a href="{html.escape(approvals_url)}">Open approvals</a>' if approvals_url else ""
    lines.append(f"Please approve or reject them in TaskSprint.{link} Thanks!")
    return "".join(lines)


def approval_nudges(backlogs: Sequence[PmBacklog], approvals_url: str, emails: Dict[int, str]) -> List[Nudge]:
    return [Nudge(b.pm_id, b.pm_name, office_email(b.pm_id, b.pm_email, emails), approval_html(b, approvals_url),
                  subject="Timesheets waiting for your approval",
                  summary=f"{hours(b.seconds)} waiting, oldest {b.oldest:%d-%m-%Y}, {len(b.projects)} project(s)")
            for b in backlogs if not b.skipped]


def approval_summary_html(backlogs: Sequence[PmBacklog], nudges: Sequence[Nudge], start: date, end: date) -> str:
    """Email for PM_EMAIL: every PM's backlog and whether the reminder went out."""
    e = lambda v: html.escape(str(v), quote=False)  # noqa: E731
    status = {n.user_id: n.status for n in nudges}
    rows = "".join(f"<tr><td>{e(b.pm_name)}</td><td align='right'>{hours(b.seconds)[:-2]}</td>"
                   f"<td>{b.oldest:%d-%m-%Y}</td><td>{len(b.projects)}</td>"
                   f"<td>{e(('not sent: ' + b.skipped) if b.skipped else status.get(b.pm_id, ''))}</td></tr>"
                   for b in backlogs)
    total = round(sum(b.seconds for b in backlogs) / 3600, 1)
    return (f"<p>Timesheet hours waiting for approval ({start:%d-%m-%Y} to {end:%d-%m-%Y}): <b>{total:g} h</b> "
            f"across {len(backlogs)} PM(s).</p>"
            "<table border='1' cellpadding='4' cellspacing='0'><tr><th>PM</th><th>Hours waiting</th><th>Oldest</th>"
            f"<th>Projects</th><th>Reminder</th></tr>{rows}</table>"
            "<p>Not counted: hours of people on IGNORE_ID and a PM's own hours (someone else approves those). "
            "PMs on IGNORE_ID get no reminder unless they are in CHAT_PM_IDS. "
            "This is an automated summary from the operations agent.</p>")


# ------------------------------------------------------------------ description reminders (people)

def short_entries(entries: Iterable[Dict], ignore_ids: Sequence[int], min_length: int = MIN_DESCRIPTION_LENGTH,
                  include_idle: bool = False):
    """{userId: [entry]} for work entries whose description is missing or shorter than min_length. Leave is left
    out, and Idle too unless include_idle ("idle" is a fair description of bench time)."""
    from services.pm_commands import is_idle
    from services.project_health_service import is_leave_project
    ignored = set(ignore_ids)
    out: Dict[int, List[Dict]] = defaultdict(list)
    for e in entries:
        project = e.get("projectName")
        if e["userId"] in ignored or is_leave_project(project) or (not include_idle and is_idle(project or "Idle")):
            continue
        if len((e.get("description") or "").strip()) < min_length:
            out[e["userId"]].append(e)
    return dict(out)


def description_html(name: str, day: date, entries: Sequence[Dict]) -> str:
    e = lambda v: html.escape(str(v), quote=False)  # noqa: E731
    lines = [f"<i>Automated reminder:</i> Hi {e(first_name(name))}, these TaskSprint entries for "
             f"{day:%a %d-%m-%Y} have no or a very short description:<br>"]
    for x in list(entries)[:MAX_LINES]:
        text = (x.get("description") or "").strip()
        desc = f'only "{e(text)}"' if text else "no description"
        lines.append(f"&bull; {e(x.get('projectName') or 'Idle')} / {e(x.get('taskName') or '-')}, "
                     f"{hours(x['seconds'])}: {desc}<br>")
    if len(entries) > MAX_LINES:
        lines.append(f"&bull; and {len(entries) - MAX_LINES} more<br>")
    lines.append("Please add a line on what you did to each one in TaskSprint (ticket number, feature or fix, result), "
                 "so your PM can report it. Thanks!")
    return "".join(lines)


def description_nudges(by_user: Dict[int, List[Dict]], day: date, emails: Dict[int, str],
                       db_emails: Dict[int, str]) -> List[Nudge]:
    out = []
    for uid, entries in sorted(by_user.items(), key=lambda kv: kv[1][0].get("userName") or ""):
        name = entries[0].get("userName") or str(uid)
        out.append(Nudge(uid, name, office_email(uid, db_emails.get(uid, ""), emails),
                         description_html(name, day, entries),
                         subject=f"Please add descriptions to your TaskSprint entries ({day:%d-%m-%Y})",
                         summary=f"{len(entries)} entr{'y' if len(entries) == 1 else 'ies'}, "
                                 f"{hours(sum(int(x['seconds'] or 0) for x in entries))}"))
    return out


# ------------------------------------------------------------------ sending

def send(nudges: List[Nudge], today: date, kind: str, test_recipient: str = "", email_service=None,
         store_factory=None, sender_factory=None) -> str:
    """Send each nudge on Teams (once per person per day for `kind`); email only if Teams fails. Sets each status.
    In test mode the message goes to test_recipient, marked with who it was meant for."""
    if not nudges:
        return "Nothing to send."
    if store_factory is None:
        from database.agent_store import get_agent_session as store_factory
    if sender_factory is None:
        from services.teams_bot import make_sender as sender_factory
    from database.agent_store import NotificationLog
    from services.teams_sender import TeamsSignInError

    from services.teams_bot import email_fallback

    def by_email(n: Nudge, why: str) -> None:
        if not email_fallback():
            n.status = f"{why}; not sent (EMAIL_FALLBACK off)"
            return
        ok = bool(email_service and n.email and email_service.send_alert(
            to_email=n.email, subject=n.subject, body=n.html, is_html=True))
        n.status = f"{why}; " + ("email sent" if ok else "email not sent")

    store = store_factory()
    try:
        try:
            sender = sender_factory(store)
        except TeamsSignInError as exc:
            logger.error(f"{kind}: Teams login problem ({exc}).")
            for n in nudges:
                if test_recipient:
                    n.status = "Teams login problem; test mode, nothing sent"
                else:
                    by_email(n, "Teams login problem")
            return f"Teams login problem ({exc})."

        test_sent = 0
        for n in nudges:
            subject = f"{today.isoformat()} user {n.user_id}"
            if test_recipient:
                if test_sent >= TEST_MESSAGE_LIMIT:
                    n.status = f"test mode: not sent (limit {TEST_MESSAGE_LIMIT})"
                    continue
                marked = f"<b>[TEST, meant for {html.escape(n.name)} &lt;{html.escape(n.email)}&gt;]</b><br>" + n.html
                outcome = sender.send(test_recipient, marked)
                test_sent += 1
                store.add(NotificationLog(kind=kind + "_test", recipients=test_recipient, subject=subject,
                                          success=outcome.ok))
                store.commit()
                n.status = f"Teams test to {test_recipient}" if outcome.ok else f"Teams test failed: {outcome.error}"
                continue
            if store.query(NotificationLog).filter_by(kind=kind, subject=subject, success=True).first():
                n.status = "already sent today"
                continue
            if not n.email:
                n.status = "no email address"
                continue
            outcome = sender.send(n.email, n.html)
            store.add(NotificationLog(kind=kind, recipients=n.email, subject=subject, success=outcome.ok))
            store.commit()
            if outcome.ok:
                n.status = "Teams sent"
            else:
                logger.warning(f"{kind} for {n.name} failed on Teams: {outcome.error}")
                by_email(n, f"Teams failed ({outcome.error})")
        mode = f" (TEST MODE: only to {test_recipient}, at most {TEST_MESSAGE_LIMIT})" if test_recipient else ""
        return f"Sent from {sender.sender_name}{mode}."
    finally:
        store.close()
