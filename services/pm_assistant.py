"""
Free-form questions from project managers in their Teams chat with the agent ("hours of Sanket on FS-Development
of Opportunity Portal in the 1st week", "who was idle last week", "who hasn't filled timesheets", ...).

The AI reads the question and calls read-only lookups with the filters it needs; the code runs them on TaskSprint
and enforces what the asker may see; the AI then writes the answer from the numbers returned.

Lookups (all read-only, at most MAX_DAYS days):
  hours           - logged hours, any mix of people / projects / tasks / dates, grouped by person, project, task,
                    day or week (Idle included)
  timesheet_entries - single entries with their descriptions (what someone did)
  timesheet_gaps  - per working day: nothing logged, only Draft, or under 8 h
  allocations     - planned hours (TaskSprint allocations), filtered and grouped like hours
  projects        - PM, status, dates, estimate vs logged, members, tasks
  people          - designation, billable, project memberships, who is PM of what
  forecast        - capacity, planned and projected hours, free time for the next 15 working days
  plans           - who has a plan for a day (TaskSprint allocation, Teams group, Agent chat) and who has not
  project_health  - delivery risks and data issues

Who sees what: a PM sees their own active projects and the members of those projects (a member's time on other
projects only as "Other projects"); management (CHAT_MANAGER_IDS) sees everything. IGNORE_ID people never appear.
Actions (remind, done, saving plans) are not here: they stay fixed commands with their own checks.
"""

import html
import json
from dataclasses import dataclass
import logging
import re
from collections import defaultdict
from datetime import date, timedelta
from typing import Callable, Dict, List, Optional, Sequence

from config.settings import settings
from services import pm_commands as pmc
from services.allocation_matching import normalize

logger = logging.getLogger(__name__)

MAX_DAYS = 366
MAX_GROUPS = 60
MAX_ROUNDS = 5
OTHER = "Other projects"
OTHER_NOTE = ("hours on projects the asker is not the PM of; which projects and the details are only visible to "
              "those projects' PMs")
GROUPS = ("person", "project", "task", "day", "week", "status", "pm", "billable")
SEARCH_RESULTS = 25           # search_work matches given to the AI
MAX_ENTRIES = 150
MAX_ALL_ENTRIES = 400          # entries for everyone the asker may see (no person / project named)
ALL_ENTRIES_DAYS = 14          # ... over at most this many days
MAX_PROJECTS = 80
TASKS_FOR_PROJECTS = 5
MAX_PEOPLE = 60
DESCRIPTION_CHARS = 400
TEAM_ASK = re.compile(r"\bmy\s+(projects?|team|teams|people|resources|members|developers|engineers)\b", re.I)
SELF_ASK = re.compile(r"\b(i|me|myself|my\s+(own\s+)?(hours|time|timesheets?|plan|tasks|work|idle))\b", re.I)
GREETING = re.compile(r"^\s*(hi|hello|hey|dear|good (morning|afternoon|evening))\b[^,.!?\n]{0,40}[,!.]\s*", re.I)   # "Hi Sachin," at the start of the answer

_DATES = {"start_date": {"type": "string", "description": "YYYY-MM-DD"},
          "end_date": {"type": "string", "description": "YYYY-MM-DD (inclusive)"}}
_NAMES = {"type": "array", "items": {"type": "string"}}

TOOLS = [
    {"type": "function", "function": {
        "name": "hours",
        "description": ("Totals of hours LOGGED in TaskSprint timesheets (rejected excluded; Draft "
                        "included), filtered by people, projects, tasks (names as written; empty = "
                        "everyone the asker may see) and grouped (person, project, task, day, week, "
                        "month, status, pm, billable). USE FOR: how much someone / a team / a project "
                        "logged, 'timesheet of X', idle time (projects=['Idle']), comparisons, "
                        "rankings, approved / pending / draft hours (group_by status), billable share "
                        "and past utilisation (group_by billable), per-PM totals. NOT FOR: what the "
                        "work was (timesheet_entries), who has NOT logged (timesheet_gaps), planned "
                        "hours (allocations)."),
        "parameters": {"type": "object", "properties": {
            **_DATES,
            "people": {**_NAMES, "description": "person names, e.g. ['Sanket Lokhande']"},
            "projects": {**_NAMES, "description": "project names, e.g. ['Opportunity Portal']"},
            "tasks": {**_NAMES, "description": "task names, e.g. ['FS-Development']"},
            "group_by": {"type": "array", "items": {"type": "string", "enum": list(GROUPS)},
                         "description": "e.g. ['person'] or ['person', 'project']; default ['person']"},
        }, "required": ["start_date", "end_date"]}}},
    {"type": "function", "function": {
        "name": "timesheet_entries",
        "description": ("Single timesheet entries with what the person WROTE (date, project, task, "
                        "hours, description, status). USE FOR: what someone or the team did / worked "
                        "on, their descriptions, details of a timesheet, summaries of work. Without "
                        "people / projects: everyone the asker may see, at most 14 days. NOT FOR: "
                        "totals only (hours), a topic across all history (search_work), missing "
                        "timesheets (timesheet_gaps)."),
        "parameters": {"type": "object", "properties": {
            **_DATES,
            "people": {**_NAMES, "description": "person names"},
            "projects": {**_NAMES, "description": "project names"},
            "tasks": {**_NAMES, "description": "task names"},
        }, "required": ["start_date", "end_date"]}}},
    {"type": "function", "function": {
        "name": "search_work",
        "description": ("Search timesheet descriptions by MEANING over all history: which work was "
                        "done on a topic, feature, ticket, module or client request, who worked on it "
                        "and when ('SSO login', 'NetSuite upgrade', 'NSPHASEII-239'); most similar "
                        "first; dates, people, projects optional. USE FOR: a topic, not a person's "
                        "period. NOT FOR: everything one person did in a period (timesheet_entries), "
                        "hour totals (hours)."),
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "what to look for, in the asker's words (not names/dates)"},
            "start_date": {"type": "string", "description": "YYYY-MM-DD, optional"},
            "end_date": {"type": "string", "description": "YYYY-MM-DD, optional"},
            "people": {**_NAMES, "description": "person names, optional"},
            "projects": {**_NAMES, "description": "project names, optional"},
        }, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "timesheet_gaps",
        "description": ("Who has NOT completed their timesheet: per working day (weekends, holidays, "
                        "floaters and today skipped) nothing logged, only Draft (not submitted), or "
                        "under 8 h. USE FOR: missing, not filled, incomplete, short or unsubmitted "
                        "timesheets, defaulters. NOT FOR: what people logged or the 'timesheet of' "
                        "someone (hours / timesheet_entries), idle time (hours with "
                        "projects=['Idle']), pending approval (hours group_by status)."),
        "parameters": {"type": "object", "properties": {
            **_DATES, "people": {**_NAMES, "description": "empty = everyone the asker may see"},
        }, "required": ["start_date", "end_date"]}}},
    {"type": "function", "function": {
        "name": "plans",
        "description": ("Day PLANS for one day: who has a plan (TaskSprint allocation, Teams "
                        "allocation group, Agent chat waiting for yes) and who has not posted one. USE"
                        " FOR: who posted / did not post today's (or a day's) plan, the team's plans "
                        "for a day. NOT FOR: planned hours over a range (allocations), logged time "
                        "(hours)."),
        "parameters": {"type": "object", "properties": {
            "day": {"type": "string", "description": "YYYY-MM-DD; default today"},
            "people": {**_NAMES, "description": "empty = everyone the asker may see"},
        }, "required": []}}},
    {"type": "function", "function": {
        "name": "project_health",
        "description": ("Delivery RISKS (effort over estimate, past end date, overdue tasks) and data "
                        "issues of projects, as of today. USE FOR: risks, problems, which projects are"
                        " in trouble / late / over budget, 'how is X doing'. NOT FOR: plain project "
                        "facts like PM or dates (projects)."),
        "parameters": {"type": "object", "properties": {
            "project": {"type": "string", "description": "one project name; empty = all the asker may see"},
        }, "required": []}}},
    {"type": "function", "function": {
        "name": "allocations",
        "description": ("PLANNED (allocated) hours in TaskSprint resource allocations for any dates, "
                        "people and projects, grouped like hours. USE FOR: who is allocated where and "
                        "when, allocation for a day / next week, planned vs logged (with hours for the"
                        " logged side). NOT FOR: free capacity in the coming weeks (forecast), who "
                        "posted a plan today (plans)."),
        "parameters": {"type": "object", "properties": {
            **_DATES, "people": _NAMES, "projects": _NAMES,
            "group_by": {"type": "array", "items": {"type": "string", "enum": ["person", "project", "day", "week"]}},
        }, "required": ["start_date", "end_date"]}}},
    {"type": "function", "function": {
        "name": "projects",
        "description": ("Project FACTS: PM, status, active, billable, client, type, start / estimated "
                        "end / actual end dates, estimate vs logged hours (all time, budget used), "
                        "first and last timesheet day, members, inactive members, and for up to 5 "
                        "projects their tasks (estimate, logged, end date, who is assigned). USE FOR: "
                        "anything about a project itself, lists of projects (billable, inactive, by PM"
                        " / status / client), members and tasks of a project. NOT FOR: risks "
                        "(project_health), hours in a period (hours)."),
        "parameters": {"type": "object", "properties": {
            "projects": {**_NAMES, "description": "empty = all the asker's active projects"},
            "include_inactive": {"type": "boolean", "description": "true = also the asker's inactive and "
                                 "Completed projects (use it for 'inactive / closed / completed / all my projects')"},
        }, "required": []}}},
    {"type": "function", "function": {
        "name": "clients",
        "description": ("CLIENT facts: client name, active, country, address, notes and the client's projects "
                        "(PM, status, active). USE FOR: who is the client of a project, is there a client named X, "
                        "a client's projects, lists of clients. A project's client is also in projects. Contact "
                        "email / phone are not available in the chat."),
        "parameters": {"type": "object", "properties": {
            "clients": {**_NAMES, "description": "client names (or project names: their client); empty = all"},
            "include_inactive": {"type": "boolean", "description": "with no names: also inactive clients"},
        }, "required": []}}},
    {"type": "function", "function": {
        "name": "inactive_people",
        "description": ("People whose TaskSprint ACCOUNT was made inactive (deactivated), with the "
                        "projects they are still on. USE FOR: inactive / deactivated / left users, "
                        "resources, members, accounts. NOT FOR: people who just logged little (hours) "
                        "or idle time."),
        "parameters": {"type": "object", "properties": {
            "projects": {**_NAMES, "description": "only these projects; empty = all the asker may see"},
        }, "required": []}}},
    {"type": "function", "function": {
        "name": "people",
        "description": ("ACTIVE people: designation, department, supervisor, the projects each is a "
                        "member of, which are billable, who is PM of what. USE FOR: who someone is, "
                        "who is on which project, members of a project, who reports to whom. Give "
                        "people, or projects to list their members. NOT FOR: inactive people "
                        "(inactive_people), hours (hours)."),
        "parameters": {"type": "object", "properties": {"people": _NAMES, "projects": _NAMES}, "required": []}}},
    {"type": "function", "function": {
        "name": "forecast",
        "description": ("Resource FORECAST for the next 15 working days: capacity, confirmed "
                        "(allocated / planned) and projected hours, free hours and utilisation per "
                        "person, by project. USE FOR: who is free / available / overloaded / on the "
                        "bench, capacity, upcoming utilisation. NOT FOR: any past period (hours)."),
        "parameters": {"type": "object", "properties": {
            "people": _NAMES, "skill": {"type": "string", "description": "e.g. NetSuite, Salesforce"},
            "projects": {**_NAMES, "description": "the members of these projects"},
        }, "required": []}}},
]


def _open_to_pm(project: str) -> bool:
    """Idle and leave are nobody's project: a PM sees them for their members in full."""
    from services.project_health_service import is_leave_project
    return pmc.is_idle(project or "Idle") or is_leave_project(project)


def _iso_day(value) -> Optional[str]:
    return pmc._day(value).isoformat() if value else None


class PmData:
    """The lookups for one asker, limited to what they may see. Every TaskSprint access is a read."""

    def __init__(self, user, ctx: Dict, today: date, session_factory: Callable,
                 pending_plans: Callable[[date], Dict[int, List[str]]] = None):
        self.user, self.ctx, self.today = user, ctx, today
        self._session_factory = session_factory
        self._pending_plans = pending_plans or (lambda day: {})
        self._users = None
        self._me = None                        # the asker as a TaskSprint user (found by _load)
        self._similar: Dict[int, str] = {}     # projects whose names contain the one asked for (not counted)
        self._members = None
        self.calls: List[Dict] = []            # lookups used (for the audit log)

    # ------------------------------------------------------------ who / what the asker may see

    @property
    def manager(self) -> bool:
        return bool(self.ctx.get("manager"))

    @property
    def managed(self) -> set:
        return set(self.ctx.get("managed") or ())

    @property
    def readable(self) -> set:
        """Projects a PM may read: their active projects and every other project they are PM of
        (Completed / inactive too). Commands (remind, team today, plans) stay on `managed`."""
        return self.managed | set(self.ctx.get("own_any") or ())

    def _name(self, pid) -> str:
        return (self.ctx.get("all_names") or {}).get(pid) or self.ctx["names"].get(pid, str(pid))

    @staticmethod
    def _other_list(other: Dict[str, int]) -> List[Dict]:
        """{person: seconds} on other PMs' projects -> [{person, hours}] (no project names)."""
        return [{"person": person, "hours": round(s / 3600, 2)} for person, s in sorted(other.items())
                if s >= 36][:MAX_GROUPS]

    def _load(self):
        if self._users is not None:
            return
        from database.repositories.projectuser_repo import ProjectUserRepository
        from database.repositories.user_repo import UserRepository
        session = self._session_factory()
        try:
            users = UserRepository(session).get_active_users()
            pairs = [] if self.manager else ProjectUserRepository(session).get_project_members(sorted(self.readable))
        finally:
            session.close()
        ignored = set(settings.get_ignore_id_list())
        self._me = next((u for u in users if u.id == getattr(self.user, "id", None)), None)
        self._users = {u.id: u for u in users if u.id not in ignored}
        self._members = None if self.manager else {uid for _, uid in pairs if uid in self._users}

    def visible_people(self) -> Dict[int, object]:
        """user id -> user: everyone (management) or the members of the PM's projects."""
        self._load()
        if self._members is None:
            return dict(self._users)
        return {uid: self._users[uid] for uid in self._members}

    def _people(self, names: Optional[Sequence[str]]) -> Optional[Dict[int, str]]:
        """Names as written -> {id: name}; None when no names were given (= everyone visible)."""
        names = [n for n in (names or []) if n and n.strip()]
        if not names:
            return None
        from mcp_server.tools import resolve_person
        pool = list(self.visible_people().values())
        if self._me is not None and all(u.id != self._me.id for u in pool):
            pool.append(self._me)          # the asker by name ("my role"), even when not a member of their projects
        picked = {}
        for n in names:
            try:
                u = resolve_person(n, pool)
            except ValueError as exc:
                if not self.manager and "No active" in str(exc):
                    raise ValueError(f"No member of your projects matches '{n}'.")
                raise
            picked[u.id] = u.name
        return picked

    def _projects(self, names: Optional[Sequence[str]]) -> Optional[Dict[int, str]]:
        names = [n for n in (names or []) if n and n.strip()]
        if not names:
            return None
        picked = {}
        self._similar = {}
        every = self.ctx.get("all_names") or self.ctx["names"]
        visible = every if self.manager else {i: every[i] for i in self.readable if i in every}
        matcher = self.ctx.get("all_matcher") or self.ctx["matcher"]      # Completed / inactive projects too
        own = set(self.ctx.get("own_any") or ())
        for n in names:
            m = matcher.match(n)
            if m.id is None:
                raise ValueError(f"No TaskSprint project matches '{n}'.")
            # Idle is everyone's: a PM sees their members' idle time (other people's rows are dropped in hours())
            if not self.manager and m.id not in self.readable and m.id not in own and not pmc.is_idle(m.name):
                raise ValueError(f"{m.name} is not one of your projects.")
            picked[m.id] = m.name
            # "TrueCore" is also part of "TrueCore Website Development": report those, so 0 h is not misleading
            keys = {normalize(n), normalize(m.name)}
            self._similar.update({i: name for i, name in visible.items()
                                  if i != m.id and any(k and k in normalize(name) for k in keys)})
        for i in picked:
            self._similar.pop(i, None)
        return picked

    def _dates(self, start, end, default: date = None):
        try:
            first = date.fromisoformat(start) if start else (default or self.today)
            last = date.fromisoformat(end) if end else first
        except (TypeError, ValueError):
            raise ValueError("Dates must be YYYY-MM-DD.")
        if last < first:
            first, last = last, first
        if (last - first).days >= MAX_DAYS:
            raise ValueError(f"Ask for at most {MAX_DAYS} days at a time.")
        return first, last

    # ------------------------------------------------------------ lookups

    def hours(self, start_date=None, end_date=None, people=None, projects=None, tasks=None, group_by=None) -> Dict:
        from database.repositories.timesheet_repo import TimesheetRepository
        first, last = self._dates(start_date, end_date)
        who, which = self._people(people), self._projects(projects)
        session = self._session_factory()
        try:
            rows = TimesheetRepository(session).get_user_project_task_day_totals(first, last)
        finally:
            session.close()
        return self._sum(rows, first, last, who, which, tasks, group_by)

    def allocations(self, start_date=None, end_date=None, people=None, projects=None, group_by=None) -> Dict:
        """Planned hours (TaskSprint resource allocations), with the same filters and limits as hours."""
        from database.repositories.allocation_repo import ResourceAllocationRepository
        first, last = self._dates(start_date, end_date)
        who, which = self._people(people), self._projects(projects)
        session = self._session_factory()
        try:
            rows = ResourceAllocationRepository(session).get_user_project_day_allocations(first, last)
        finally:
            session.close()
        result = self._sum(rows, first, last, who, which, None, [g for g in (group_by or []) if g != "task"])
        result["what"] = "allocated (planned) hours in TaskSprint, not logged time"
        return result

    def _sum(self, rows, first, last, who, which, tasks, group_by) -> Dict:
        """Total and group rows of seconds per user / project (/ task) / day, limited to what the asker may see."""
        tasks = [t for t in (tasks or []) if t and t.strip()]
        keys = [g for g in (group_by or ["person"]) if g in GROUPS] or ["person"]
        self._load()
        visible = self.visible_people()
        groups: Dict[tuple, int] = defaultdict(int)
        counted_tasks, total = set(), 0
        similar: Dict[str, int] = defaultdict(int)
        other: Dict[str, int] = defaultdict(int)        # person -> seconds behind OTHER
        for r in rows:
            uid, pid = r["userId"], r.get("projectId")
            hidden_as = None
            if uid not in self._users:                          # IGNORE_ID / inactive
                continue
            project, task = r.get("projectName") or "Idle", r.get("taskName") or "(no task)"
            pm = r.get("pmName") or "-"
            billable = "idle" if pmc.is_idle(project) else "billable" if r.get("billable") else "non-billable"
            if not self.manager and pid not in self.readable:
                if uid not in visible:
                    continue
                if not _open_to_pm(project):                    # a member's other work: one line, no details
                    hidden_as = r.get("userName") or str(uid)
                    pid, project, task, pm = None, OTHER, "-", "-"
            if who is not None and uid not in who:
                continue
            if tasks and not any(normalize(t) in normalize(task) for t in tasks):
                continue
            if which is not None and pid not in which:
                if pid in self._similar:
                    similar[self._similar[pid]] += int(r["seconds"] or 0)
                continue
            day = pmc._day(r["date"])
            values = {"person": r.get("userName") or str(uid), "project": project,
                      "task": task if "project" in keys else f"{project} / {task}",
                      "day": day.isoformat(), "week": f"week of {(day - timedelta(days=day.weekday())).isoformat()}",
                      "status": r.get("status") or "unknown", "pm": pm, "billable": billable}
            seconds = int(r["seconds"] or 0)
            if hidden_as:
                other[hidden_as] += seconds
            groups[tuple(values[k] for k in keys)] += seconds
            counted_tasks.add(f"{project} / {task}")
            total += seconds
        ordered = sorted(groups.items(), key=lambda kv: (kv[0] if keys[0] in ("day", "week") else (-kv[1], kv[0])))
        result = {
            "from": first.isoformat(), "to": last.isoformat(),
            "filters": {"people": list(who.values()) if who else "all visible",
                        "projects": list(which.values()) if which else "all visible",
                        "tasks": tasks or "all"},
            "total_hours": round(total / 3600, 2),
            "groups": [{**dict(zip(keys, k)), "hours": round(s / 3600, 2)} for k, s in ordered[:MAX_GROUPS]],
        }
        if "billable" in keys and len(keys) > 1:
            result["billable_share"] = billable_share(groups, keys)[:MAX_GROUPS]
        if tasks:
            result["tasks_counted"] = sorted(counted_tasks)
        if self._similar:
            result["similar_projects_not_counted"] = {n: round(similar.get(n, 0) / 3600, 2)
                                                      for n in sorted(self._similar.values())}
        if len(ordered) > MAX_GROUPS:
            result["note"] = f"only the first {MAX_GROUPS} of {len(ordered)} groups are listed"
        if not self.manager:
            result["scope"] = f"time on other projects than the asker's shows as '{OTHER}'"
        if other:
            result["other_projects"] = self._other_list(other)
            result["other_projects_means"] = OTHER_NOTE
        if last >= self.today and (self.today - first).days < 3:
            days = (self.today - first).days + 1
            result["period_just_started"] = (f"this period has only {days} day(s) so far, up to today; "
                                             "offer the previous period too")
        return result

    def timesheet_entries(self, start_date=None, end_date=None, people=None, projects=None, tasks=None) -> Dict:
        """Entries with descriptions. A PM gets entries on their own projects and their members' Idle entries."""
        from database.repositories.timesheet_repo import TimesheetRepository
        first, last = self._dates(start_date, end_date)
        who, which = self._people(people), self._projects(projects)
        everyone = not who and not which          # all the asker may see (a PM: own projects + members' Idle)
        if everyone and (last - first).days + 1 > ALL_ENTRIES_DAYS:
            raise ValueError(f"For everyone's descriptions ask for at most {ALL_ENTRIES_DAYS} days at a time "
                             "(or name a person or project).")
        cap = MAX_ALL_ENTRIES if everyone else MAX_ENTRIES
        tasks = [t for t in (tasks or []) if t and t.strip()]
        session = self._session_factory()
        try:
            rows = TimesheetRepository(session).get_entries(first, last, user_ids=sorted(who) if who else None,
                                                            project_ids=sorted(which) if which else None,
                                                            limit=cap * 4)
        finally:
            session.close()
        visible = self.visible_people()
        entries, hidden, total, hidden_seconds = [], 0, 0, 0
        other: Dict[str, int] = defaultdict(int)
        for r in rows:
            uid, pid, project = r["userId"], r.get("projectId"), r.get("projectName") or "Idle"
            if uid not in self._users:
                continue
            if tasks and not any(normalize(t) in normalize(r.get("taskName") or "") for t in tasks):
                continue
            if not self.manager and pid not in self.readable and not (_open_to_pm(project) and uid in visible):
                hidden += 1                                     # other PMs' projects: no details
                hidden_seconds += int(r["seconds"] or 0)
                other[r.get("userName") or str(uid)] += int(r["seconds"] or 0)
                continue
            total += int(r["seconds"] or 0)
            if len(entries) < cap:
                entries.append({"date": pmc._day(r["date"]).isoformat(), "person": r.get("userName"),
                                "project": project, "task": r.get("taskName") or "(no task)",
                                "hours": round(int(r["seconds"] or 0) / 3600, 2), "status": r.get("status"),
                                "description": (r.get("description") or "").strip()[:DESCRIPTION_CHARS]})
        result = {"from": first.isoformat(), "to": last.isoformat(),
                  "filters": {"people": list(who.values()) if who else "all visible",
                              "projects": list(which.values()) if which else "all visible", "tasks": tasks or "all"},
                  "entries_count": len(entries), "total_hours": round(total / 3600, 2), "entries": entries}
        if len(entries) == cap:
            result["note"] = f"only the first {cap} entries are listed; ask for fewer dates for the rest"
        if hidden:
            result["not_shown"] = {"entries": hidden, "hours": round(hidden_seconds / 3600, 2),
                                   "why": f"on other PMs' projects; descriptions not shown",
                                   "by_person": self._other_list(other), "means": OTHER_NOTE}
            result["total_hours_including_not_shown"] = round((total + hidden_seconds) / 3600, 2)
        return result

    def projects(self, projects=None, include_inactive=False) -> Dict:
        """Project facts: PM, status, dates, estimate vs logged, members and (for a few projects) tasks."""
        from database.repositories.project_repo import ProjectRepository
        from database.repositories.projectuser_repo import ProjectUserRepository
        from database.repositories.task_repo import TaskRepository
        from services.project_health_service import UNIT_TO_SECONDS
        which = self._projects(projects)
        if which is None:
            ids = self.managed if not self.manager else set(self.ctx.get("active") or ())
            if include_inactive:                # Completed / inactive projects too
                ids = set(self.ctx.get("all_names") or self.ctx["names"]) if self.manager else self.readable
        else:
            ids = set(which)
        ids = sorted(ids)[:MAX_PROJECTS]
        self._load()
        session = self._session_factory()
        try:
            details = ProjectRepository(session).get_project_details(ids)
            pairs = ProjectUserRepository(session).get_project_members(ids)
            from database.repositories.user_repo import UserRepository
            try:
                inactive_users = {u.id: u.name for u in UserRepository(session).get_inactive_users()}
            except Exception:                                   # a test session without the table
                inactive_users = {}
            task_rows = TaskRepository(session).get_project_tasks(ids) if len(ids) <= TASKS_FOR_PROJECTS else []
        finally:
            session.close()
        unit = UNIT_TO_SECONDS.get(settings.estimated_time_unit, 1)
        members: Dict[int, List[str]] = defaultdict(list)
        inactive: Dict[int, List[str]] = defaultdict(list)
        for pid, uid in pairs:
            if uid in self._users:
                members[pid].append(self._users[uid].name)
            elif uid in inactive_users:          # deactivated accounts are shown even when on IGNORE_ID
                inactive[pid].append(inactive_users[uid])
        tasks: Dict[int, List[Dict]] = defaultdict(list)
        for t in task_rows:
            tasks[t["projectId"]].append({
                "task": t["name"], "active": bool(t["active"]),
                "estimate_hours": round(int(t["estimatedTime"] or 0) * unit / 3600, 1) or None,
                "logged_hours": round(int(t["loggedSeconds"] or 0) / 3600, 1),
                "end_date": _iso_day(t["estimatedEndDate"]), "assigned": t["assignees"] or ""})

        out = []
        for d in sorted(details, key=lambda d: d["name"].lower()):
            if not include_inactive and not d["active"] and which is None:
                continue
            row = {"project": d["name"], "client": d.get("clientName"), "pm": d["pmName"],
                   "status": d["statusName"], "active": bool(d["active"]),
                   "billable": bool(d["billable"]), "start": _iso_day(d["startDate"]),
                   "estimated_end": _iso_day(d["estimatedEndDate"]), "actual_end": _iso_day(d["actualEndDate"]),
                   "estimate_hours": round(int(d["estimatedTime"] or 0) * unit / 3600, 1) or None,
                   "logged_hours_all_time": round(int(d["loggedSeconds"] or 0) / 3600, 1),
                   "first_log": _iso_day(d["firstLog"]), "last_log": _iso_day(d["lastLog"]),
                   "members": sorted(members.get(d["id"], [])),
                   # people still on the project whose TaskSprint account was made inactive ("inactive resources")
                   "inactive_members": sorted(inactive.get(d["id"], []))}
            if d["id"] in tasks:
                row["tasks"] = tasks[d["id"]]
            out.append(row)
        result = {"projects": out}
        if len(ids) > TASKS_FOR_PROJECTS:
            result["note"] = f"tasks are listed when you ask about at most {TASKS_FOR_PROJECTS} projects"
        return result

    def clients(self, clients=None, include_inactive=False) -> Dict:
        """Client facts: name, active, country, address, notes and its projects (PM, status, active). Management
        sees every client; a PM the clients of their own projects. Email / phone stay in TaskSprint."""
        from difflib import get_close_matches
        from database.repositories.lookup_repo import LookupRepository
        from database.repositories.project_repo import ProjectRepository
        session = self._session_factory()
        try:
            repo = LookupRepository(session)
            rows, projects = repo.client_details(), repo.project_names()
        finally:
            session.close()
        by_client: Dict[int, List[Dict]] = defaultdict(list)
        for p in projects:
            by_client[p["clientId"]].append(p)
        if not self.manager:
            mine = self.readable
            rows = [c for c in rows if any(p["id"] in mine for p in by_client.get(c["id"], []))]
        names = [n for n in (clients or []) if n and n.strip()]
        picked = rows
        if names:
            norm = {c["id"]: normalize(c["name"]) for c in rows}
            chosen = {}
            for n in names:
                key = normalize(n)
                hits = [c for c in rows if key and (key in norm[c["id"]] or norm[c["id"]] in key)]
                if not hits:
                    close = set(get_close_matches(key, list(norm.values()), n=3, cutoff=0.75))
                    hits = [c for c in rows if norm[c["id"]] in close]
                if not hits:                       # a project name: its client
                    try:
                        found = self._projects([n]) or {}
                    except ValueError:
                        found = {}
                    ids = {p["clientId"] for p in projects if p["id"] in found}
                    hits = [c for c in rows if c["id"] in ids]
                chosen.update({c["id"]: c for c in hits})
            if not chosen:
                return {"clients": [], "note": f"No client matches {', '.join(names)}"
                        + ("" if self.manager else " among the clients of your projects") + "."}
            picked = list(chosen.values())
        elif not include_inactive:
            picked = [c for c in rows if c["active"]]
        visible = None if self.manager else self.readable
        pids = sorted({p["id"] for c in picked for p in by_client.get(c["id"], [])
                       if visible is None or p["id"] in visible})[:MAX_PROJECTS]
        details = {}
        if pids and len(picked) <= 20:
            session = self._session_factory()
            try:
                details = {d["id"]: d for d in ProjectRepository(session).get_project_details(pids)}
            finally:
                session.close()
        out = []
        for c in picked[:MAX_GROUPS]:
            row = {"client": c["name"], "active": bool(c["active"])}
            for k in ("country", "address", "notes"):
                if (c.get(k) or "").strip():
                    row[k] = c[k].strip()[:500]
            projs = []
            for p in sorted(by_client.get(c["id"], []), key=lambda p: p["name"].lower()):
                if visible is not None and p["id"] not in visible:
                    continue
                d = details.get(p["id"])
                projs.append({"project": p["name"], "active": bool(p["active"]),
                              **({"pm": d["pmName"], "status": d["statusName"]} if d else {})})
            row["projects"] = projs
            out.append(row)
        result = {"clients": out, "count": len(picked),
                  "note": "Contact email and phone are kept in TaskSprint (Clients); they are not shown in the chat."}
        if len(picked) > MAX_GROUPS:
            result["more"] = len(picked) - MAX_GROUPS
        return result

    def people(self, people=None, projects=None) -> Dict:
        """Who is who: designation, billable, which (visible) projects each person is a member of and PMs."""
        from database.repositories.projectuser_repo import ProjectUserRepository
        who, which = self._people(people), self._projects(projects)
        self._load()
        session = self._session_factory()
        try:
            scope_ids = sorted(which) if which else sorted(self.readable if not self.manager
                                                           else set(self.ctx.get("active") or ()))
            pairs = ProjectUserRepository(session).get_project_members(scope_ids)
        finally:
            session.close()
        pairs = [(pid, uid) for pid, uid in pairs if pid in set(scope_ids)]
        projects_of: Dict[int, List[str]] = defaultdict(list)
        for pid, uid in pairs:
            projects_of[uid].append(self._name(pid))
        if who:
            ids = list(who)
        elif which:
            ids = sorted({uid for _, uid in pairs if uid in self._users})
        else:
            ids = sorted(self.visible_people())
        billable_names = {p["name"] for pid, p in (self.ctx.get("projects") or {}).items()
                          if pid in scope_ids and p.get("billable")}
        pm_of: Dict[str, List[str]] = defaultdict(list)
        for pid, p in (self.ctx.get("projects") or {}).items():
            if pid in scope_ids and p.get("pmName"):
                pm_of[p["pmName"]].append(p["name"])
        out = []
        for uid in ids[:MAX_PEOPLE]:
            u = self._users.get(uid) or (self._me if self._me is not None and self._me.id == uid else None)
            if u is None:
                continue
            member_of = sorted(projects_of.get(uid, []))
            out.append({"person": u.name, "designation": getattr(u, "designation", None) or "",
                        "member_of": member_of,
                        "billable_projects": [p for p in member_of if p in billable_names],
                        "pm_of": sorted(pm_of.get(u.name, []))})
        result = {"people": out, "count": len(ids)}
        if len(ids) > MAX_PEOPLE:
            result["note"] = f"only the first {MAX_PEOPLE} of {len(ids)} people are listed"
        if not self.manager:
            result["scope"] = "only the asker's projects are listed as memberships"
        return result

    def inactive_people(self, projects=None) -> Dict:
        """Deactivated TaskSprint accounts and the projects they are still on (management: all; a PM: the inactive
        people on their projects). Shown even when on IGNORE_ID: deactivated people are usually listed there."""
        from database.repositories.projectuser_repo import ProjectUserRepository
        from database.repositories.user_repo import UserRepository
        which = self._projects(projects)
        every = self.ctx.get("all_names") or self.ctx["names"]
        scope = set(which) if which is not None else (set(every) if self.manager else self.readable)
        session = self._session_factory()
        try:
            inactive = {u.id: u for u in UserRepository(session).get_inactive_users()}
            pairs = ProjectUserRepository(session).get_project_members(sorted(scope)) if scope else []
        finally:
            session.close()
        on: Dict[int, List[str]] = defaultdict(list)
        for pid, uid in pairs:
            if uid in inactive and pid in scope:
                on[uid].append(self._name(pid))
        ids = sorted(on) if (which is not None or not self.manager) else sorted(inactive)
        out = [{"person": inactive[i].name, "still_on_projects": sorted(on.get(i, []))} for i in ids]
        out.sort(key=lambda r: r["person"].lower())
        result = {"inactive_people": out[:MAX_PEOPLE], "count": len(out),
                  "means": "accounts made inactive in TaskSprint; everyone else is active"}
        if self.manager and which is None:
            result["still_on_a_project"] = sum(1 for r in out if r["still_on_projects"])
        if not self.manager:
            result["scope"] = "only inactive people on the asker's projects"
        return result

    def forecast(self, people=None, skill=None, projects=None) -> Dict:
        """Capacity vs planned and projected work for the next 15 working days (the resource forecast)."""
        from mcp_server import tools
        who, which = self._people(people), self._projects(projects)
        if which and not who:                                   # "who is free on Flatirons": its members
            from database.repositories.projectuser_repo import ProjectUserRepository
            session = self._session_factory()
            try:
                pairs = ProjectUserRepository(session).get_project_members(sorted(which))
            finally:
                session.close()
            visible = self.visible_people()
            who = {uid: visible[uid].name for pid, uid in pairs if pid in which and uid in visible}
        result = tools.resource_forecast(skill=skill or None)
        allowed = set((who or {uid: u.name for uid, u in self.visible_people().items()}).values())
        result["per_person"] = [p for p in result.get("per_person", []) if p["person"] in allowed]
        if not self.manager:
            mine = {self.ctx["names"][i] for i in self.managed if i in self.ctx["names"]}
            for p in result["per_person"]:
                other = sum(h for n, h in p["projects_hours"].items() if n not in mine)
                p["projects_hours"] = {n: h for n, h in p["projects_hours"].items() if n in mine}
                if other:
                    p["projects_hours"][OTHER] = round(other, 2)
            result["other_projects_means"] = OTHER_NOTE
        cap = sum(p["capacity_hours"] for p in result["per_person"])
        free = sum(p["free_hours"] for p in result["per_person"])
        result.update(people=len(result["per_person"]), capacity_hours=round(cap, 2), free_hours=round(free, 2),
                      utilisation_pct=round(100 * (cap - free) / cap) if cap else None)
        for k in ("confirmed_hours", "projected_hours"):
            result[k] = round(sum(p[k] for p in result["per_person"]), 2)
        result["important"] = (f"every number is for the whole window {result.get('window')}, not for one week. "
                               "For one week, say the numbers are for the window, or use allocations for that week "
                               "as the confirmed part.")
        return result

    def timesheet_gaps(self, start_date=None, end_date=None, people=None) -> Dict:
        from database.repositories.timesheet_repo import TimesheetRepository
        from utils.date_utils import is_floater_holiday, is_holiday, is_weekend
        first, last = self._dates(start_date, end_date)
        last = min(last, self.today - timedelta(days=1))
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)] if last >= first else []
        days = [d for d in days if not is_weekend(d) and not is_holiday(d)]
        if not days:
            return {"from": first.isoformat(), "to": last.isoformat(),
                    "note": "no working days to check (today is not counted)", "people": []}
        who = self._people(people)
        members = who or {uid: u.name for uid, u in self.visible_people().items()}
        if not who and self.user.id not in set(settings.get_ignore_id_list()):
            members[self.user.id] = self.user.name          # the asker's own gaps count too ("I have not filled")
        session = self._session_factory()
        try:
            rows = TimesheetRepository(session).get_user_day_submitted_totals(days[0], days[-1])
        finally:
            session.close()
        days_of = {uid: [d for d in days if not is_floater_holiday(d, uid)] for uid in members}
        gaps = pmc.timesheet_gaps(rows, members, days_of)
        return {"from": days[0].isoformat(), "to": days[-1].isoformat(), "checked_people": len(members),
                "rule": "8 h per working day; Leave and Idle count as logged",
                "asker": self.user.name,
                "people": [{"person": g.person + (" (you)" if g.person == self.user.name else ""),
                            "nothing_logged": [d.isoformat() for d in g.missing],
                            "only_draft_not_submitted": [d.isoformat() for d in g.draft],
                            "short": [{"day": d.isoformat(), "hours_missing": h} for d, h in g.short]}
                           for g in gaps]}

    def plans(self, day=None, people=None) -> Dict:
        from database.repositories.allocation_repo import ResourceAllocationRepository
        from services.teams_plans import load_plans_safe
        from utils.date_utils import is_floater_holiday, is_holiday, is_weekend
        d, _ = self._dates(day, day)
        who = self._people(people)
        skip = set(settings.get_teams_plan_ignore_ids()) | {self.user.id}
        expected = who or {uid: u.name for uid, u in self.visible_people().items() if uid not in skip}
        expected = {uid: n for uid, n in expected.items() if not is_floater_holiday(d, uid)}
        session = self._session_factory()
        try:
            allocated = ResourceAllocationRepository(session).get_user_project_day_allocations(d, d)
        finally:
            session.close()
        lines: Dict[int, List[str]] = defaultdict(list)
        for r in allocated:
            if r["userId"] in expected:      # a plan shows all its lines, as in the 11:00 plan check
                lines[r["userId"]].append(f"{r['projectName']} {int(r['seconds'] or 0) / 3600:g} h (TaskSprint)")
        for r in load_plans_safe(d, d):
            if r["userId"] in expected:
                lines[r["userId"]].append(f"{r['projectName']} {int(r['seconds'] or 0) / 3600:g} h (Teams group)")
        for uid, plan in self._pending_plans(d).items():
            if uid in expected:
                lines[uid] += plan
        planned = [{"person": expected[uid], "plan": lines[uid]} for uid in sorted(expected, key=expected.get)
                   if lines.get(uid)]
        return {"day": d.isoformat(), "working_day": not (is_weekend(d) or is_holiday(d)),
                "planned": planned, "not_posted": sorted(n for uid, n in expected.items() if not lines.get(uid))}

    def search_work(self, query=None, start_date=None, end_date=None, people=None, projects=None) -> Dict:
        """Entries whose description matches the query by meaning (services/rag.py), within what the asker may
        see: management everything, a PM their own projects (Completed / inactive too)."""
        from services import rag
        if not (query or "").strip():
            raise ValueError("Say what work to look for.")
        try:
            first = date.fromisoformat(str(start_date)[:10]) if start_date else None
            last = date.fromisoformat(str(end_date)[:10]) if end_date else None
        except ValueError:
            raise ValueError("Dates must be YYYY-MM-DD.")
        who, which = self._people(people), self._projects(projects)
        scope = rag.Scope(project_ids=None if self.manager else sorted(self.readable),
                          hidden_user_ids=settings.get_ignore_id_list())
        try:
            rows = rag.search(query, scope, projects=sorted(which) if which else None,
                              people=sorted(who) if who else None,
                              start=first, end=last, limit=SEARCH_RESULTS)
        except rag.RagUnavailable as exc:
            return {"error": f"{exc}. Use timesheet_entries with a person or project instead."}
        matches, by_project, by_person = [], defaultdict(float), defaultdict(float)
        for r in rows:
            h = round(int(r.get("seconds") or 0) / 3600, 2)
            day = r["day"].isoformat() if hasattr(r["day"], "isoformat") else str(r["day"])
            matches.append({"date": day, "person": r.get("user_name"), "project": r.get("project_name"),
                            "task": r.get("task_name") or "(no task)", "hours": h, "status": r.get("status"),
                            "description": (r.get("content") or "")[:DESCRIPTION_CHARS],
                            "relevance": round(float(r.get("score") or 0), 2)})
            by_project[r.get("project_name")] += h
            by_person[r.get("user_name")] += h
        return {"query": query, "filters": {"from": first.isoformat() if first else "all history",
                                            "to": last.isoformat() if last else "today",
                                            "people": list(who.values()) if who else "all visible",
                                            "projects": list(which.values()) if which else "all visible"},
                "matches": matches,
                "matched_hours_by_project": {k: round(v, 2) for k, v in sorted(by_project.items(),
                                                                                key=lambda x: -x[1])},
                "matched_hours_by_person": {k: round(v, 2) for k, v in sorted(by_person.items(),
                                                                               key=lambda x: -x[1])},
                "note": "The most similar entries first (relevance 0-1; 1.0 = the ticket id or code appears exactly; "
                        "below about 0.3 is a weak match). Only "
                        "these matches are counted, not all hours on the topic; entries without a real "
                        "description cannot be found."}

    def project_health(self, project=None) -> Dict:
        from mcp_server import tools
        which = self._projects([project] if project else None)
        if which:
            return tools.project_health(project=next(iter(which.values())))
        if self.manager:
            return tools.project_health()
        return tools.project_health(pm=self.user.name)

    def call(self, name: str, args: Dict) -> Dict:
        """Run one lookup; a problem the asker can fix (unknown name, bad dates) comes back as {"error": ...}."""
        fn = {"hours": self.hours, "timesheet_entries": self.timesheet_entries, "allocations": self.allocations,
              "projects": self.projects, "clients": self.clients, "people": self.people, "inactive_people": self.inactive_people, "forecast": self.forecast,
              "timesheet_gaps": self.timesheet_gaps, "plans": self.plans, "search_work": self.search_work,
              "project_health": self.project_health}.get(name)
        if fn is None:
            return {"error": f"unknown lookup {name}"}
        import inspect
        accepted = set(inspect.signature(fn).parameters)
        given = {k: v for k, v in (args or {}).items() if v not in (None, "", [])}
        self.calls.append({"lookup": name, **given})
        ignored = sorted(set(given) - accepted)              # a filter this lookup does not have: say so, run anyway
        try:
            result = fn(**{k: v for k, v in given.items() if k in accepted})
        except (ValueError, TypeError) as exc:
            return {"error": str(exc)}
        if ignored:
            result["ignored_filters"] = ignored
        return result


# The fixed instructions come first and everything that changes per asker or day (ABOUT THIS CHAT) last, so the
# long fixed part is the same for every question and OpenAI's prompt cache can reuse it (cheaper, faster).
SYSTEM_PROMPT = """You answer questions from project managers and management in a Microsoft Teams chat with LST
Consultancy's operations agent. Who is asking, what they may see, today's date and the exact dates of the usual
periods are under ABOUT THIS CHAT at the end.

Use the lookups for every number, name and date in your answer; never guess or reuse numbers from memory.
When the data cannot answer exactly (a date or detail TaskSprint does not keep, a period a lookup does not cover),
still give the closest answer the lookups can (e.g. the inactive accounts now, without the date they were made
inactive) and say in one line what is missing; never stop at "I can't" when a close answer exists.
Which lookup:
- idle / idle hours / idle time = hours logged on the project "Idle": hours with projects=["Idle"] (group_by
  ["person"] for "who was idle"). Never timesheet_gaps for idle.
- not filled / missing / incomplete / pending timesheets: timesheet_gaps.
- "timesheet(s) of X / of all the resources / of the team": what they LOGGED: hours grouped by person and day (and
  timesheet_entries when descriptions, tasks or details are asked for). Never timesheet_gaps unless they ask what is
  missing, not filled or pending.
- which work was done on a topic, feature, module, ticket or client request, who worked on it, when it was done
  ("who worked on SSO", "when did we upgrade NetSuite for Protecta", "anything about invoices in October"):
  search_work with the topic as query (and dates / people / projects only if the question names them). Use only
  matches that are really about the topic (relevance); say they are the matching entries, not every hour spent. For
  everything one person did in a period, timesheet_entries is better.
- who has posted / not posted today's plan, team plans: plans.
- risks, status, health of projects: project_health.
- what someone did / worked on / learned, timesheet descriptions, "summarise their work": timesheet_entries; then
  quote or summarise the descriptions (group similar ones, give topics and hours). Never say what someone did
  without reading their descriptions. When listing entries, start each line with its date (DD-MM) and hours.
- planned / allocated hours, planned vs logged: allocations (and hours for the logged side).
- PM, status, dates, estimate, budget used, members, tasks of a project: projects (it also has the client).
- clients (is there a client X, the client of a project, a client's projects, country / address / notes): clients.
  "Projects for / of / with <name>", "work we do for <name>": <name> is a CLIENT (projects are done for clients,
  never for a person): the clients lookup with that name, not people.
- designation, who is on which project, members of a project: people.
- "billable projects" = projects whose billable flag is true (projects lookup: billable; people lookup:
  billable_projects per person). LST does not mark people as billable: billable is about projects and hours only,
  never a person. "Resources on billable projects" = people's billable_projects (leave out people with none).
- "inactive resources / people / members / users / accounts" = people whose TaskSprint account was made inactive:
  the inactive_people lookup (all of them, or for named projects, with the projects they are still on). The people
  lookup lists ACTIVE people only: never call anyone from it inactive. The projects lookup also has inactive_members
  per project. Never use billable, hours or "not
  working lately" for inactive. If inactive_members is empty, say all the project's members are active.
- "allocated to a project" with no dates = project members (say so); with dates or "today" = allocations.
- who is free / available / overloaded, capacity, utilisation in the coming weeks: forecast (it covers only the
  next 15 working days; never use it for a past period). For a PAST period, answer it from hours (group_by person)
  against 8 h per working day: free = well under, overloaded = over; say that is how it was measured.
- utilisation, billable share, billable vs idle for a past period: hours with group_by ["person", "billable"]
  (utilisation = billable hours / all logged hours, or / 8 h per working day if they ask against capacity; say which).
- approved / unapproved / pending / draft hours: hours with group_by ["status"] (add "pm" or "project" to rank).
  "Right now", "still pending", "sitting" or no dates = the last 90 days up to today (APPROVAL WINDOW at the end);
  say so.
- with group_by including "billable", rank people by billable_share (already computed, lowest first).
- any other hours question: hours, with the people, projects, tasks and dates the question names.
Other PMs' projects: results show them as "Other projects" (other_projects / not_shown.by_person: person and hours
only). Whenever there is such time, end the answer with one short, simple line per person, e.g. "Rohan also logged
34 h on projects you are not the PM of; those details are only visible to their PMs." and give the total with that
time included. Do not name or guess those projects, and never present the visible part as all their time. If a result has ignored_filters, say which filter could not be applied.
If the period asked for has only just started (e.g. "this month" on the 1st), say so and give last month too.
Compare and rank only from the numbers in the results: subtract carefully (a change is "new - old"; an increase is
positive), and never call something the highest, lowest or "most" without checking every item.
Combine lookups when a question needs several (e.g. estimate vs logged this month = projects + hours). If none of
the lookups has the data, say plainly what you cannot see instead of guessing.
Pass names exactly as written in the message (first names are fine): never add, complete or guess letters.
"My projects", "my team", "my people", "my resources" = everyone in the asker's scope: leave people empty (the
lookups already limit it). Pass the asker's own name only for their own time ("my hours", "what did I log").
When asked which items meet a condition (past end date, over estimate, overdue, over 9 h a day, no description),
check each item against the lookup result and list only those that meet it, with the value that proves it (the end
date, estimate vs logged, the day and hours); say plainly when none do.
Answer only what was asked; do not add other lookups' results.
Earlier chat messages are context: a short follow-up ("for sachin", "and last week?") repeats the earlier question with
the change.
Dates: the usual periods are worked out for you under DATES at the end; use them exactly.
"1st week of a month" = the 1st to the 7th, "2nd week" = 8th to 14th, "first half" = 1st to 15th. "From <month>" or
"since <date>" = from that day to today. Quarters are calendar quarters (Q1 = Jan-Mar ...) unless they say financial
year (FY Q1 = Apr-Jun). If a question names no dates, use this month for hours and last week for timesheet gaps,
and say so. At most 366 days per lookup.
If an hours result has similar_projects_not_counted, say so in one line with their hours (e.g. "TrueCore Website
Development has 7 h") and offer to include them.
If a lookup returns an error (unknown or ambiguous name, not their project), tell the asker in one line what to
change, e.g. which full names match. If a question is not about TaskSprint data, answer briefly.
Changes to TaskSprint are fixed commands, not lookups: "remove <person> from <project>" (or "remove all inactive
from <project>", "remove everyone from A, B"), "make A inactive" / "make A active" ("delete" also makes them inactive:
the chat never deletes projects for good), "undo" (puts back their last change), "new project <name>", "new user" (a form to create a new joiner's
TaskSprint account; TaskSprint emails them the invite), and "add" on a
request the agent sent. To send plan reminders the asker writes "remind" and the names (or "remind
everyone who hasn't posted"); after adding someone to a project or task they write "done". Their own day plan:
lines of "Project - Task - Hours" (e.g. "LST AI Agent - Development - 3h"), then "yes" to save it; "my tasks" lists
their projects and tasks.

Answer format: plain text, short. First line: the answer with the filters and dates used (dates as DD-MM-YYYY).
Long lists: unless the asker asks for the full / complete list, never list more than 15 items. With more, start with
a one-line summary in numbers grouped by the most useful field (e.g. "62 inactive projects: 38 Inprogress, 12 Closed,
5 Completed, 4 Cancelled, 3 Halted"), then the 15 most relevant items (latest, largest, or the group they most likely
mean), then one line "N more: ask for the full list, or narrow it by status, PM, client or date". When they ask for
the full list, give it as ONE table (at most 60 rows).
A report or overview of one project or person: first its facts as "- Label: value" lines (PM, status, billable,
dates, estimate vs logged, members...), then its tasks or breakdown as ONE table (e.g. | Task | Hours | People |).
Then "- " bullet lines for a simple list (at most 15). When the answer compares several people, projects, tasks,
days or weeks with numbers (two or more columns), use ONE markdown table instead (| Person | Project | Hours |, a
header row, a --- row, at most 25 rows, a Total row when it helps). **bold** for key numbers outside tables. Hours as
"8.5 h". No greeting (it is added), no markdown headings."""


def billable_share(groups: Dict[tuple, int], keys: Sequence[str]) -> List[Dict]:
    """Per value of the other group keys (e.g. per person): billable, idle and total hours and the billable share,
    lowest share first, so the model never has to add up or divide."""
    i = keys.index("billable")
    other = [k for k in keys if k != "billable"]
    sums: Dict[tuple, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for k, s in groups.items():
        sums[tuple(v for j, v in enumerate(k) if j != i)][k[i]] += s
    out = []
    for k, by in sums.items():
        total = sum(by.values())
        out.append({**dict(zip(other, k)), "billable_hours": round(by["billable"] / 3600, 2),
                    "idle_hours": round(by["idle"] / 3600, 2), "total_hours": round(total / 3600, 2),
                    "billable_percent": round(100 * by["billable"] / total) if total else 0})
    return sorted(out, key=lambda x: (x["billable_percent"], -x["total_hours"]))


def team_not_self(question: str, args: Dict, asker: str) -> Dict:
    """'my projects' / 'my team' means the asker's people, not the asker: drop their own name from people
    (the model tends to add it), unless they also ask about their own time."""
    people = args.get("people")
    if not people or not TEAM_ASK.search(question) or SELF_ASK.search(TEAM_ASK.sub(" ", question)):
        return args
    me = {normalize(asker), normalize(asker.split()[0])}
    kept = [p for p in people if normalize(str(p)) not in me]
    return args if len(kept) == len(people) else {**args, "people": kept}


_ITEMS = {"type": "array", "items": {"type": "object", "properties": {
    "people": {**_NAMES, "description": "names as written"},
    "project": {"type": "string", "description": "the project as written"},
    "task": {"type": "string", "description": "the task as written, or empty for the whole project"}},
    "required": ["people", "project"]}}

# Things the asker wants DONE. Calling one ends the AI's turn: the code checks who may do it, shows what will change
# and waits for a clear yes (services/pm_changes.py and the chat agent). Never a change by itself.
ACTION_TOOLS = [
    {"type": "function", "function": {
        "name": "add_people",
        "description": "Put existing people ON a project or one of its tasks in TaskSprint ('please add Sakshi and "
                       "Shubham to Plaid', 'assign Poonam to Testing in Protecta', 'Mayur should also be on Apollo'). "
                       "Not the asker for themselves (add_me), not a new account (new_user).",
        "parameters": {"type": "object", "properties": {"items": _ITEMS}, "required": ["items"]}}},
    {"type": "function", "function": {
        "name": "remove_people",
        "description": "Take people OFF a project or task ('remove Mayur from Protecta', 'clean up the inactive users "
                       "in Presales', 'take everyone off Drew'). people may be ['inactive'] (deactivated accounts) or "
                       "['everyone'] (all but the PM); project may be 'the above listed projects' or 'all my "
                       "projects' as written.",
        "parameters": {"type": "object", "properties": {"items": _ITEMS}, "required": ["items"]}}},
    {"type": "function", "function": {
        "name": "change_projects",
        "description": "Switch whole projects inactive (deactivate, archive, delete, hide) or active again: the "
                       "Inactive tick. A project's STATUS (In progress, Completed, On hold ...) is edit_project.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["deactivate", "activate", "delete"]},
            "projects": {**_NAMES, "description": "names as written, or ['the above listed projects']"}},
            "required": ["action", "projects"]}}},
    {"type": "function", "function": {
        "name": "edit_project",
        "description": "Change fields of ONE existing project: its status (Open, Not Started, In progress, "
                       "Completed, On hold = Halted, Closed, Cancelled), priority, project manager, project type "
                       "(Fixed billing, Time and Material, Retainer, Internal NS / SF Product, AI ML), name, dates, "
                       "estimated hours, billable, ticket, description ('set Plaid to In Progress', 'make Varad the "
                       "PM of Lead Forge', 'Protecta is T&M now', 'push Plaid's end date to 31 Jan'). Only the fields "
                       "asked for. The client cannot be changed.",
        "parameters": {"type": "object", "properties": {
            "project": {"type": "string", "description": "the project as written"},
            "changes": {"type": "object", "properties": {
                "name": {"type": "string", "description": "the new name"},
                "status": {"type": "string"}, "priority": {"type": "string"},
                "pm": {"type": "string", "description": "the new project manager's name"},
                "project_type": {"type": "string"},
                "start_date": {"type": "string", "description": "YYYY-MM-DD, or 'none' to clear"},
                "estimated_end_date": {"type": "string", "description": "YYYY-MM-DD, or 'none' to clear"},
                "actual_end_date": {"type": "string", "description": "YYYY-MM-DD, or 'none' to clear"},
                "estimate_hours": {"type": "number"},
                "billable": {"type": "boolean"}, "ticket": {"type": "boolean"},
                "description": {"type": "string"},
                "supervisor_can_approve": {"type": "boolean"}}}},
            "required": ["project", "changes"]}}},
    {"type": "function", "function": {
        "name": "edit_tasks",
        "description": "Change fields of tasks in ONE project: status (Open, Not Started, In progress, Completed, "
                       "On hold = Halted, Closed, Cancelled), priority, task type, name, dates, estimated hours, "
                       "billable, active (false = make the task inactive), description ('mark Testing in Protecta as "
                       "completed', 'Development estimate 40h', 'close all tasks in Plaid', 'rename Testings to "
                       "Testing'). The same changes for every task named. People on a task are add_people / "
                       "remove_people.",
        "parameters": {"type": "object", "properties": {
            "project": {"type": "string", "description": "the project as written"},
            "tasks": {**_NAMES, "description": "task names as written, or ['all'] for every active task"},
            "changes": {"type": "object", "properties": {
                "name": {"type": "string", "description": "the new name (one task only)"},
                "status": {"type": "string"}, "priority": {"type": "string"}, "task_type": {"type": "string"},
                "start_date": {"type": "string", "description": "YYYY-MM-DD, or 'none' to clear"},
                "estimated_end_date": {"type": "string", "description": "YYYY-MM-DD, or 'none' to clear"},
                "actual_end_date": {"type": "string", "description": "YYYY-MM-DD, or 'none' to clear"},
                "estimate_hours": {"type": "number"}, "billable": {"type": "boolean"},
                "active": {"type": "boolean"}, "description": {"type": "string"}}}},
            "required": ["project", "tasks", "changes"]}}},
    {"type": "function", "function": {
        "name": "allocate_team",
        "description": "Plan (allocate) work in TaskSprint for OTHER people: hours per day on a project's task for "
                       "a day or a range of days ('allocate Mayur 4h on Protecta - Testing tomorrow', 'plan Sakshi "
                       "8h a day on Plaid Development next week', 'Poonam 2h testing and 6h development on "
                       "Protecta today'). One item per person + task. The asker's OWN plan is my_plan.",
        "parameters": {"type": "object", "properties": {"items": {"type": "array", "items": {
            "type": "object", "properties": {
                "people": {**_NAMES, "description": "names as written"},
                "project": {"type": "string"}, "task": {"type": "string"},
                "hours": {"type": "number", "description": "hours per day"},
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD; the same as start_date for one day"}},
            "required": ["people", "project", "task", "hours", "start_date"]}}},
            "required": ["items"]}}},
    {"type": "function", "function": {
        "name": "review_timesheets",
        "description": "Approve or reject timesheet entries waiting for approval (Pending) on the asker's projects "
                       "('approve Mayur's hours on Protecta last week', 'approve everything pending older than 3 "
                       "days', 'approve all', 'reject Poonam's entries on Monday: wrong task'). A rejection needs "
                       "the reason the person will see: without one, ask for it in plain text instead. Filters are "
                       "optional (empty = all pending in the last 90 days).",
        "parameters": {"type": "object", "properties": {
            "decision": {"type": "string", "enum": ["approve", "reject"]},
            "people": {**_NAMES, "description": "names as written; empty = everyone"},
            "projects": {**_NAMES, "description": "project names as written; empty = all of the asker's"},
            "start_date": {"type": "string", "description": "YYYY-MM-DD of the entries; empty = 90 days ago"},
            "end_date": {"type": "string", "description": "YYYY-MM-DD; empty = today"},
            "older_than_days": {"type": "integer", "description": "only entries waiting longer than this"},
            "reason": {"type": "string", "description": "for reject: what the person reads"}},
            "required": ["decision"]}}},
    {"type": "function", "function": {
        "name": "edit_user",
        "description": "Change an existing person's TaskSprint account (management): supervisor, department, role, "
                       "designation, first / last name, type (Employee / Contractor), hiring date, billable, can be "
                       "PM, can be supervisor, active again ('Rohan's supervisor is now Varad', 'move Sakshi to the "
                       "Salesforce department', 'Prakash is a Project Manager now', 'make Sonali active again'). Not "
                       "the email. Someone leaving the company is offboard_user.",
        "parameters": {"type": "object", "properties": {
            "person": {"type": "string", "description": "the person as written"},
            "changes": {"type": "object", "properties": {
                "first_name": {"type": "string"}, "last_name": {"type": "string"},
                "designation": {"type": "string"}, "supervisor": {"type": "string", "description": "name or 'none'"},
                "department": {"type": "string"}, "role": {"type": "string"}, "type": {"type": "string"},
                "hiring_date": {"type": "string", "description": "YYYY-MM-DD"}, "billable": {"type": "boolean"},
                "can_be_pm": {"type": "boolean"}, "can_be_supervisor": {"type": "boolean"},
                "active": {"type": "boolean"}}}},
            "required": ["person", "changes"]}}},
    {"type": "function", "function": {
        "name": "offboard_user",
        "description": "Someone has LEFT the company (management): make their TaskSprint account inactive, take them "
                       "off every project and task and delete their allocations from the day after their last day "
                       "('Sonali has left', 'Omkar's last day was Friday, offboard him', 'deactivate Umesh, he "
                       "resigned').",
        "parameters": {"type": "object", "properties": {
            "person": {"type": "string"},
            "last_day": {"type": "string", "description": "YYYY-MM-DD if written; empty = today"}},
            "required": ["person"]}}},
    {"type": "function", "function": {
        "name": "new_client",
        "description": "Create a new CLIENT in TaskSprint (management): 'add client Acme Corp', 'new client Bray & "
                       "Scraff, based in the US'. Not a project (new_project) or a person (new_user).",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}, "country": {"type": "string"}, "address": {"type": "string"},
            "notes": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "team_move",
        "description": "Copy or move a whole team (or named people) from one project to another: 'copy Protecta's "
                       "team to Protecta Phase 2' (copy: they stay on the first), 'move everyone from Plaid to "
                       "Flatirons' (move: added to the second, taken off the first and its tasks), 'move Mayur and "
                       "Poonam from Apollo to Protecta - Testing'. people empty = everyone but the PM.",
        "parameters": {"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["copy", "move"]},
            "from_project": {"type": "string"}, "to_project": {"type": "string"},
            "to_task": {"type": "string", "description": "a task of the second project to put them on, if named"},
            "people": {**_NAMES, "description": "names as written; empty = everyone"}},
            "required": ["mode", "from_project", "to_project"]}}},
    {"type": "function", "function": {
        "name": "new_project",
        "description": "Create a new project in TaskSprint (opens a form).",
        "parameters": {"type": "object", "properties": {"name": {"type": "string", "description": "if given"}}}}},
    {"type": "function", "function": {
        "name": "new_user",
        "description": "Create a new TaskSprint account for a new joiner / employee (opens a form). Not putting an "
                       "existing person on a project.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "remind_people",
        "description": "Send a Teams reminder to post today's work PLAN.",
        "parameters": {"type": "object", "properties": {
            "people": {**_NAMES, "description": "names as written; empty with everyone_not_posted"},
            "everyone_not_posted": {"type": "boolean"}}, "required": ["people"]}}},
    {"type": "function", "function": {
        "name": "approve_request",
        "description": "The asker tells the agent to make the change the AGENT asked them for earlier in this chat "
                       "(an agent message like 'please add X to your project ... reply add'): 'yes add him', 'go "
                       "ahead and add Sachin', 'you do it'.",
        "parameters": {"type": "object", "properties": {"people": {**_NAMES, "description": "names, if written"}},
                       "required": ["people"]}}},
    {"type": "function", "function": {
        "name": "pm_done",
        "description": "The asker says THEY made that requested change themselves ('done', 'I added him').",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "my_plan",
        "description": "The message IS the asker's own work plan for today: projects / tasks with hours ('Protecta - "
                       "Development - 4h', 'also add r&d 2hr in lst agent'), or a change to the plan they sent today. "
                       "Not a question about plans.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "my_tasks_list",
        "description": "The asker wants their own copy-ready list of tasks to post a plan ('my tasks', 'what can I "
                       "log today'). Projects they MANAGE are a question (lookups), not this.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "add_me",
        "description": "The asker wants THEMSELVES put on a project or task ('add me to SOC 2', 'I need access to "
                       "Protecta').",
        "parameters": {"type": "object", "properties": {"project": {"type": "string"}, "task": {"type": "string"}},
                       "required": ["project"]}}},
    {"type": "function", "function": {
        "name": "fill_my_timesheet",
        "description": "The asker wants to fill / submit their own timesheet now.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "management_report",
        "description": "The weekly management report ('management report', '... for last week', '... week of 30 "
                       "Nov').",
        "parameters": {"type": "object", "properties": {
            "week": {"type": "string", "description": "the week as written, e.g. 'last week', '30 Nov'; empty"},
            "refresh": {"type": "boolean", "description": "true when they ask to build it again"}}}}},
    {"type": "function", "function": {
        "name": "undo_last_change",
        "description": "Put back the asker's last change made from this chat ('undo', 'revert what you did').",
        "parameters": {"type": "object", "properties": {}}}},
]
ACTION_NAMES = {t["function"]["name"] for t in ACTION_TOOLS}


@dataclass
class Action:
    """An action tool the AI chose: the chat agent carries it out (after the usual checks and the asker's yes)."""
    name: str
    args: Dict


ACTIONS_PROMPT = """

ACTIONS
Besides questions, the asker may want the agent to DO something. Then call exactly one action tool (add_people,
remove_people, change_projects, edit_project, edit_tasks, allocate_team, review_timesheets, edit_user, offboard_user, new_client, team_move, new_project, new_user, remind_people, approve_request, pm_done, my_plan,
my_tasks_list, add_me, fill_my_timesheet, management_report, undo_last_change) and nothing else: no lookup first, no
text. The agent then checks the request, shows what will change and asks for a yes, so never say a change is done.
Read the meaning, not the exact words: greetings, "please", typos, Hinglish / Marathi, "in TaskSprint" do not matter.
Several lines with the same action are one call with several items.
Do exactly what the asker says: "remove her from all my projects" is remove_people, even when the person has left
(offboard_user is for management making the whole account inactive). A statement of how things should be is an
action too: "Mayur should also be on Apollo" = add_people, "Rohan reports to Varad now" = edit_user, "the whole X team should
also work on Y" = team_move (copy; a project's team is never a person's name). When the agent
earlier asked the asker to make a change, "I have assigned him", "added", "already did it" = pm_done.
Putting people ON or OFF a project / task (add_people, remove_people, team_move) has no date: membership just is.
Planning hours is allocate_team and needs hours per day; it works from a week back to three months ahead. "Add /
assign / put X on P" without hours = add_people, even with a day in the sentence; "allocate X on P" without hours: ask
how many hours. "New joiner / joinee / new employee" = new_user (a new account), not add_people. A name at the start followed by a
comma ("Rohan, make Flatirons active again") is usually who the message is addressed to, not what it is about. A question about data (hours, people, who is on
which project, inactive users or projects, plans, timesheets) is never an action: use the lookups. An action needs an
action word (add, remove, take off, assign, put, deactivate, close, create, remind, undo ...); a list or a phrase
without one ("all the inactive users from all the projects", "inactive members on X", "full list") is a question. When a message
could be an action or a question, or the action is missing who / which project, ask ONE short question in plain text
instead of guessing (e.g. "Do you want me to add Sakshi and Shubham to NetSuite - Plaid Integration?"). Greetings,
thanks and "what can you do" get a short plain answer that names what you can do. Dates in edit_project / edit_tasks / allocate_team / edit_user / offboard_user are
YYYY-MM-DD from TODAY ("31 Jan" = the next 31 January, "end of next month" = its last day)."""


def system_prompt(user, ctx: Dict, today: date, actions: bool = False) -> str:
    if ctx.get("manager"):
        who, scope = "management", "They may see all active projects and people."
    else:
        names = sorted(ctx["names"][i] for i in ctx.get("managed") or () if i in ctx["names"])
        every = ctx.get("all_names") or {}
        closed = sorted(every[i] for i in set(ctx.get("own_any") or ()) - set(ctx.get("managed") or ()) if i in every)
        if closed:
            names += [f"{n} (inactive / Completed)" for n in closed[:30]]
        who = "a project manager"
        scope = ("They may see their own projects and the members of those projects (a member's time on other "
                 f"PMs' projects only as one '{OTHER}' total). Projects where they are the PM: "
                 + "; ".join(names[:60]) + ".")
    own = sorted(f"{ctx['names'].get(pid, pid)} - {t['name']}" for pid, ts in (ctx.get("tasks") or {}).items()
                 if pid in set(ctx.get("member_ids") or ()) for t in ts if t.get("assigned"))
    if own:
        scope += (" Tasks the asker works on themselves (for 'my tasks' questions): " + "; ".join(own[:80]) + ".")
    return SYSTEM_PROMPT + (ACTIONS_PROMPT if actions else "") + ABOUT_CHAT.format(who=who, today=today.isoformat(),
                                             approval_from=(today - timedelta(days=90)).isoformat(),
                                             weekday=f"{today:%A}", name=user.name, scope=scope,
                                             ranges=date_ranges(today))


ABOUT_CHAT = """

ABOUT THIS CHAT
TODAY: {today} ({weekday}). The asker: {name} ({who}). {scope}
APPROVAL WINDOW ("right now", "still pending", no dates): {approval_from} to {today}.
DATES (use them exactly):
{ranges}
"""


def date_ranges(today: date) -> str:
    """The usual periods as exact dates, so the AI does no date arithmetic."""
    monday = today - timedelta(days=today.weekday())
    month1 = today.replace(day=1)
    last_month_end = month1 - timedelta(days=1)
    q_start = today.replace(month=3 * ((today.month - 1) // 3) + 1, day=1)
    last_q_end = q_start - timedelta(days=1)
    last_q_start = last_q_end.replace(month=3 * ((last_q_end.month - 1) // 3) + 1, day=1)
    rows = [("today", today, today), ("yesterday", today - timedelta(days=1), today - timedelta(days=1)),
            ("this week", monday, today), ("last week", monday - timedelta(days=7), monday - timedelta(days=1)),
            ("this month", month1, today), ("last month", last_month_end.replace(day=1), last_month_end),
            ("this quarter", q_start, today), ("last quarter", last_q_start, last_q_end),
            ("this year", today.replace(month=1, day=1), today),
            ("last year", date(today.year - 1, 1, 1), date(today.year - 1, 12, 31))]
    return "\n".join(f"- {name}: {a.isoformat()} to {b.isoformat()}" for name, a, b in rows)


def text_html(text: str) -> str:
    """The AI's plain-text answer as simple Teams HTML (everything escaped; "- " lines become a list)."""
    def inline(s: str) -> str:
        return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(s, quote=False))
    out, items = [], []
    lines = (text or "").strip().splitlines()
    while lines and GREETING.match(lines[0]):          # the agent adds its own "Hi <name>,"
        rest = GREETING.sub("", lines[0], count=1).strip()
        if rest:
            lines[0] = rest
            break
        lines.pop(0)
    from services.teams_cards import answer_blocks
    blocks = answer_blocks("\n".join(lines))
    lines = []
    for b in blocks:                                    # a markdown table -> an HTML table (Teams chat shows it)
        if b[0] == "table":
            if items:
                out.append("<ul>" + "".join(items) + "</ul>")
                items = []
            head = "".join(f"<th>{inline(h)}</th>" for h in b[1])
            body = "".join("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in r) + "</tr>" for r in b[2])
            out.append(f"<table><tr>{head}</tr>{body}</table>")
            continue
        line = b[1]
        bullet = re.match(r"^\s*(?:[-*•]|\d+[.)])\s+(.*)", line)
        if bullet:
            items.append(f"<li>{inline(bullet.group(1).strip())}</li>")
            continue
        if items:
            out.append("<ul>" + "".join(items) + "</ul>")
            items = []
        if line.strip():
            out.append(f"<p>{inline(line.strip())}</p>")
    if items:
        out.append("<ul>" + "".join(items) + "</ul>")
    return "".join(out) or "<p>I could not find an answer to that.</p>"


class OpenAIPmAssistant:
    def __init__(self, api_key: str, model: str, client=None):
        if client is None:
            if not api_key:
                raise ValueError("OPENAI_API_KEY must be set to answer PM questions")
            from openai import OpenAI
            from services.observability import tracked
            client = tracked(OpenAI(api_key=api_key), "pm_assistant")
        self.client, self.model = client, model

    def answer(self, question: str, context: Sequence, data: PmData, actions: bool = False):
        """The answer, from the model the router picks; an unsure answer from the cheaper model is asked again with
        the main model (services/ai_router.py)."""
        from services import ai_router
        from services import guardrails
        model = ai_router.choose(question, self.model)
        self.last_model = model
        before = len(data.calls) if isinstance(data.calls, list) else None
        html_answer = self._answer(question, context, data, model, actions=actions)
        if isinstance(html_answer, Action):
            return html_answer
        if before is not None and guardrails.unbacked_numbers(getattr(self, "last_text", ""), len(data.calls) - before):
            # numbers without any lookup cannot come from TaskSprint: ask again, a lookup required this time
            logger.info(f"PM question from {data.user.name}: numbers without a lookup; asking again with a lookup")
            data.calls.append({"lookup": "guardrail", "asked_again": "numbers without a lookup"})
            from services import audit
            audit.record("guardrail", target=data.user.name, params={"question": question[:200]},
                         result="numbers without a lookup: asked again")
            return self._answer(question, context, data, model, force_lookup=True, actions=actions)
        if model != self.model and ai_router.unsure(getattr(self, "last_text", "")):
            logger.info(f"PM question from {data.user.name}: {model} was unsure; asking {self.model}")
            self.last_model = self.model
            data.calls.append({"lookup": "router", "escalated_to": self.model})
            html_answer = self._answer(question, context, data, self.model, actions=actions)
        return html_answer

    def _answer(self, question: str, context: Sequence, data: PmData, model: str, force_lookup: bool = False,
                actions: bool = False):
        """Text (HTML) or, with actions, the Action the AI chose."""
        self.last_action = None
        tools = TOOLS + ACTION_TOOLS if actions else TOOLS
        messages = [{"role": "system", "content": system_prompt(data.user, data.ctx, data.today, actions)}]
        from services.chat_context import day_context
        for m, text in day_context(context, per_message=1500):
            messages.append({"role": "user" if m.sender == data.user.name else "assistant", "content": text})
        messages.append({"role": "user", "content": question[:2000]})
        for round_no in range(MAX_ROUNDS):
            extra = {"tool_choice": "required"} if force_lookup and round_no == 0 else {}
            msg = self.client.chat.completions.create(model=model, temperature=0, messages=messages,
                                                      tools=tools, **extra).choices[0].message
            calls = getattr(msg, "tool_calls", None) or []
            chosen = next((c for c in calls if c.function.name in ACTION_NAMES), None) if actions else None
            if chosen is not None:
                try:
                    args = json.loads(chosen.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                self.last_action = Action(chosen.function.name, args if isinstance(args, dict) else {})
                self.last_text = ""
                if isinstance(getattr(data, "calls", None), list):
                    data.calls.append({"action": chosen.function.name, "args": args})
                logger.info(f"PM message from {data.user.name}: action {chosen.function.name}({args})")
                return self.last_action
            if not calls:
                self.last_text = msg.content or ""
                return text_html(msg.content)
            messages.append({"role": "assistant", "content": msg.content or "",
                             "tool_calls": [{"id": c.id, "type": "function",
                                             "function": {"name": c.function.name,
                                                          "arguments": c.function.arguments}} for c in calls]})
            for c in calls:
                try:
                    args = json.loads(c.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                args = team_not_self(question, args, data.user.name)
                result = data.call(c.function.name, args)
                logger.info(f"PM question from {data.user.name}: {c.function.name}({args}) -> "
                            f"{'error: ' + result['error'] if 'error' in result else 'ok'}")
                messages.append({"role": "tool", "tool_call_id": c.id,
                                 "content": json.dumps(result, default=str)[:30000]})
        msg = self.client.chat.completions.create(model=model, temperature=0, messages=messages,
                                                  tools=tools, tool_choice="none").choices[0].message
        self.last_text = msg.content or ""
        return text_html(msg.content)
