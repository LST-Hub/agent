"""
Commands project managers (and management) can give in their Teams chat with the agent.

Who: a PM is the PM of at least one active TaskSprint project; management (CHAT_MANAGER_IDS) sees
every project. A PM only sees the members of their own projects (ProjectUser).

Commands (any wording; the AI classifies, see chat_intent):
  team today        - today's plans of their project members (TaskSprint, Teams group, Agent chat)
  who hasn't posted - members with no plan for today
  remind <names>    - the 11:00 plan reminder to those people ("remind everyone who hasn't posted" works)
  done              - recheck the requests the agent sent them; tell each person who was added
  project health    - delivery risks and data issues of their projects
  hours on <project> [this week / last month ...] - logged hours by person

Everything here only reads TaskSprint; answers are fixed text built from the data.
"""

import html
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from services.allocation_matching import normalize

MAX_LINES = 25
PERIODS = ("today", "yesterday", "this_week", "last_week", "this_month", "last_month")


def _esc(text) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def _h(hours: float) -> str:
    return f"{hours:g} h"


def period_dates(period: Optional[str], today: date) -> Tuple[date, date, str]:
    """(first day, last day, label) for a period name; default this week."""
    p = period if period in PERIODS else "this_week"
    monday = today - timedelta(days=today.weekday())
    if p == "today":
        return today, today, "today"
    if p == "yesterday":
        d = today - timedelta(days=1)
        return d, d, "yesterday"
    if p == "last_week":
        return monday - timedelta(days=7), monday - timedelta(days=1), "last week"
    if p == "this_month":
        return today.replace(day=1), today, "this month"
    if p == "last_month":
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last, "last month"
    return monday, today, "this week"


@dataclass
class TeamDay:
    planned: List[Tuple[str, List[str]]] = field(default_factory=list)   # (person, ["Protecta 4 h (TaskSprint)"])
    missing: List[str] = field(default_factory=list)                     # people with no plan


def team_day(members: Dict[int, str], plans: Dict[int, List[str]]) -> TeamDay:
    """members: user id -> name (people expected to post). plans: user id -> plan lines today."""
    day = TeamDay()
    for uid, name in sorted(members.items(), key=lambda kv: kv[1].lower()):
        if plans.get(uid):
            day.planned.append((name, plans[uid]))
        else:
            day.missing.append(name)
    return day


def team_today_html(day: TeamDay, today: date) -> str:
    e = _esc
    if not day.planned and not day.missing:
        return "<p>You have no project members who are expected to post a plan.</p>"
    text = f"<p>Plans of your project members for {today:%a %d-%m-%Y}:</p>"
    if day.planned:
        text += "<ul>" + "".join(f"<li><b>{e(n)}</b>: {e('; '.join(lines))}</li>"
                                 for n, lines in day.planned[:MAX_LINES]) + "</ul>"
    if day.missing:
        text += f"<p>No plan yet ({len(day.missing)}): {e(', '.join(day.missing))}</p>"
    return text


def not_posted_html(day: TeamDay, today: date) -> str:
    e = _esc
    if not day.missing:
        return f"<p>Everyone on your projects has a plan for {today:%a %d-%m-%Y}.</p>"
    return (f"<p>No plan yet for {today:%a %d-%m-%Y} ({len(day.missing)}):</p><ul>"
            + "".join(f"<li>{e(n)}</li>" for n in day.missing[:MAX_LINES]) + "</ul>"
            "<p>Send <b>remind everyone who hasn't posted</b>, or <b>remind</b> and the names.</p>")


def remind_html(result: Dict) -> str:
    e = _esc
    rows = result.get("results") or []
    if not rows:
        return "<p>Nobody to remind.</p>"
    test = " (test mode: the messages went to the test recipient)" if result.get("test_mode") else ""
    return (f"<p>Plan reminders{test}:</p><ul>"
            + "".join(f"<li>{e(r['person'])}: {e(r['status'])}</li>" for r in rows) + "</ul>")


def request_fixed(request_key: str, member_project_ids: Iterable[int], tasks: Sequence[Dict]) -> bool:
    """Is a request the agent sent to a PM done in TaskSprint now?
    request_key: kind:project id:normalized task (see PmRequest.key). tasks: the person's view of the
    project's active tasks, with `assigned`."""
    kind, _, rest = request_key.partition(":")
    pid_text, _, task = rest.partition(":")
    try:
        pid = int(pid_text)
    except ValueError:
        return False
    if pid not in set(member_project_ids):
        return False
    mine = [t for t in tasks if t["assigned"] and t["projectId"] == pid]
    if kind == "project" or kind == "any":
        return kind == "project" or bool(mine)
    return any(normalize(t["name"]) == task for t in mine)       # assign / create: on that task now


def done_html(fixed: Sequence[Tuple[str, str]], still_open: Sequence[Tuple[str, str]]) -> str:
    """fixed / still_open: [(person, what)]."""
    e = _esc
    if not fixed and not still_open:
        return "<p>There are no open requests from me to you this week.</p>"
    text = ""
    if fixed:
        text += ("<p>Thanks! Done, and I have told them they can send that part of their plan again:</p><ul>"
                 + "".join(f"<li>{e(p)}: {e(w)}</li>" for p, w in fixed) + "</ul>")
    if still_open:
        text += ("<p>Not done in TaskSprint yet:</p><ul>"
                 + "".join(f"<li>{e(p)}: {e(w)}</li>" for p, w in still_open) + "</ul>")
    return text


def person_done_html(first_name: str, pm_name: str, what: str) -> str:
    """Message to the person when their PM has made the change in TaskSprint."""
    e = _esc
    return (f"<p>Hi {e(first_name)},</p><p>Good news: {e(pm_name)} has updated TaskSprint for your request "
            f"({e(what)}). You can now send that part of your plan again.</p>")


def health_html(result: Dict, scope: str) -> str:
    e = _esc
    projects = result.get("projects") or []
    if not projects:
        return f"<p>No delivery risks or data issues found for {e(scope)}.</p>"
    text = (f"<p>Project health for {e(scope)}: {result.get('with_delivery_risk', 0)} with delivery risk, "
            f"{result.get('with_data_quality_issues', 0)} with data issues.</p><ul>")
    for p in projects[:10]:
        issues = "; ".join(f"{f['issue']} ({f['severity']})" for f in p["flags"][:3])
        more = f" and {len(p['flags']) - 3} more" if len(p["flags"]) > 3 else ""
        text += f"<li><b>{e(p['project'])}</b> ({e(p['worst_risk'])}): {e(issues)}{e(more)}</li>"
    return text + "</ul>"


def hours_html(result: Dict, what: str, label: str) -> str:
    e = _esc
    groups = result.get("groups") or []
    span = f"{result.get('from')} to {result.get('to')}"
    if not groups:
        return f"<p>No hours logged on {e(what)} {e(label)} ({e(span)}).</p>"
    return (f"<p>Hours on {e(what)} {e(label)} ({e(span)}): <b>{_h(result.get('total_hours', 0))}</b></p><ul>"
            + "".join(f"<li>{e(g.get('person') or g.get('project') or g.get('day'))}: {_h(g['hours'])}</li>"
                      for g in groups[:MAX_LINES]) + "</ul>")


PM_HELP_HTML = ("<p>As a PM you can send me, in your own words:</p><ul>"
                "<li><b>team today</b>: your project members' plans for today</li>"
                "<li><b>who hasn't posted</b>: who has no plan yet</li>"
                "<li><b>remind</b> Mayur, Poonam (or <b>remind everyone who hasn't posted</b>)</li>"
                "<li><b>done</b>: after you added someone in TaskSprint, I check it and tell them</li>"
                "<li><b>project health</b> (optionally a project name)</li>"
                "<li><b>hours on</b> Protecta this week / last month</li></ul>"
                "<p>Your own plan works as usual: Project - Task - Hours, then yes.</p>")
NOT_A_PM_HTML = "<p>That command is for project managers. Send <b>my tasks</b> or post today's plan.</p>"


# Common wordings matched without AI (fast and certain); anything else goes to the AI classifier
NOT_POSTED_WORDS = ("hasn t posted", "hasnt posted", "haven t posted", "havent posted", "not posted", "has not posted",
                    "pending plan", "who is missing", "missing plan", "no plan yet", "who didn t post", "who didnt post")
TEAM_TODAY_WORDS = ("team today", "team plan", "my team", "team s plan", "teams plan today")
REMIND_ALL_WORDS = ("everyone", "all", "pending", "missing", "everybody", "who haven t", "who hasn t", "who havent")
DONE_WORDS = {"done", "its done", "it s done", "added", "assigned", "done added", "added him", "added her",
              "added them", "i have added", "i added", "done thanks"}


def keyword_intent(text: str, is_pm: bool):
    """A PM command recognised from its usual wording, or None (then the AI classifies the message)."""
    from services.chat_intent import Intent
    key = normalize(text)
    if not key:
        return None
    if key.startswith("remind"):
        words = key.split()
        # whole words only ("all", not the "all" inside a name like Ballal); phrases as phrases
        if any((w in f" {key} ") if " " in w else (w in words) for w in REMIND_ALL_WORDS):
            return Intent("remind", everyone_not_posted=True)
        return None                      # names: the AI picks them out
    if any(w in key for w in NOT_POSTED_WORDS):
        return Intent("not_posted")
    if any(w in key for w in TEAM_TODAY_WORDS):
        return Intent("team_today")
    if key in ("project health", "health", "project status", "health check"):
        return Intent("project_health")
    if is_pm and key in DONE_WORDS:      # an employee saying "done" is not a PM command
        return Intent("done")
    return None
