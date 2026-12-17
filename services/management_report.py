"""
Weekly Management Intelligence Report: the week's portfolio for management, from TaskSprint (read-only).

Exception-based and short (readable in 5 minutes): 1 executive summary, 2 KPI dashboard (this week vs last, RAG),
3 management attention (top 5: issue, impact, action, owner, target), 4 projects needing attention (not On Track,
or budget nearly used; the on-track rest is only counted), 5 people needing attention (no timesheet, over 100%,
under 60%; no timesheet is in 6), 6 timesheets, approvals & data gaps, 7 coming up in the next 7 days.

Numbers, statuses, RAG, utilisation, milestones and exceptions are computed by fixed rules (exact and repeatable);
the AI only writes the summary and the attention list from those facts and the blockers / client waits it reads in
the week's timesheet descriptions.

Rules:
- Projects: client projects active or with hours in the week, plus data/weekly_status.json include / exclude
  (the same set as weekly-status).
- Status: On Hold (TaskSprint status Hold / Halted), Completed, At Risk (a high delivery-risk flag: over estimate,
  past end date), Watch (a medium flag: near estimate, overdue tasks), else On Track. The reason is shown.
- Hours booked: every timesheet entry except the Leave project and IGNORE_ID people (rejected excluded). Idle is
  part of it and shown separately. Approved billable: Approved entries on billable projects.
- Utilisation: (hours booked - Idle) / available, available = 8 h per working day (no weekends, holidays,
  the person's floaters) minus their Leave hours.
- Previous week: the snapshot saved when that week's report was made (agent-db), so "previous week" always
  matches what was reported; hours are recomputed from TaskSprint when there is no snapshot.
"""

import html
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Sequence

from services.allocation_matching import normalize

logger = logging.getLogger(__name__)

DAY_HOURS = 8
TREND_WEEKS = 4
MILESTONE_DAYS = 7
SHORT_DESCRIPTION = 10
MAX_DESCRIPTIONS = 60            # per project, for the AI
LOW_UTILISATION, HIGH_UTILISATION = 0.5, 1.0
SPARE_UTILISATION = 60        # % : below this (with a timesheet) a person is listed as spare capacity
STATUS_ORDER = {"At Risk": 0, "Watch": 1, "On Hold": 2, "On Track": 3, "Completed": 4}
STATUS_ICON = {"On Track": "\U0001F7E2", "Watch": "\U0001F7E1", "At Risk": "\U0001F7E0", "On Hold": "\U0001F534",
               "Completed": "✅"}
HEALTH_ICON = {"Healthy": "\U0001F7E2", "Needs Attention": "\U0001F7E0", "Critical": "\U0001F534"}
GREEN, AMBER, RED = "\U0001F7E2", "\U0001F7E1", "\U0001F534"
BUDGET_WARN = 90                 # % of the estimate used: an on-track project is listed anyway
ATTENTION_MAX = 5


def _day(value) -> Optional[date]:
    if value is None:
        return None
    return value.date() if hasattr(value, "date") and callable(value.date) else value


def is_leave(name) -> bool:
    from services.project_health_service import is_leave_project
    return is_leave_project(name or "")


def is_idle(name) -> bool:
    return normalize(name or "") == "idle"


def hours(seconds) -> float:
    return round(int(seconds or 0) / 3600, 1)


def fmt(h) -> str:
    return "–" if h is None else f"{h:,.1f}".rstrip("0").rstrip(".")


def change(now, before) -> str:
    if now is None or before is None:
        return "–"
    d = round(now - before, 1)
    if not d:
        return "→ 0"
    pct = f" ({d / before * 100:+.0f}%)" if before else ""
    return f"{'↑' if d > 0 else '↓'} {'+' if d > 0 else '-'}{fmt(abs(d))}{pct}"


# ------------------------------------------------------------------ facts (fixed rules)

@dataclass
class ProjectLine:
    id: int
    name: str
    pm: str
    status: str
    reason: str
    hours: float
    prev_hours: float
    trend: str
    billable: bool
    approved_billable: float
    budget_pct: Optional[int]
    project_type: str = ""
    blockers: str = ""               # AI, from the week's descriptions


@dataclass
class PersonLine:
    name: str
    available: float
    booked: float
    idle: float
    leave: float
    utilisation: Optional[int]
    observation: str


@dataclass
class Milestone:
    project: str
    item: str
    owner: str
    due: date
    status: str


@dataclass
class Report:
    monday: date
    friday: date
    snapshot: Dict
    previous: Dict
    trend: List[tuple]                       # (label, hours) oldest first
    projects: List[ProjectLine]
    people: List[PersonLine]
    milestones: List[Milestone]
    exceptions: List[str]
    narrative: Dict = field(default_factory=dict)
    ai_used: bool = False


def week_of(monday: date, offset: int) -> tuple:
    m = monday + timedelta(weeks=offset)
    return m, m + timedelta(days=4)


def _short(text: str, limit: int = 160) -> str:
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def project_status(status_name: str, health) -> tuple:
    """(status, reason) by the fixed rules; health is a ProjectHealth or None."""
    s = normalize(status_name or "")
    if "hold" in s or "halt" in s:
        return "On Hold", status_name or "On hold in TaskSprint"
    if any(w in s for w in ("complet", "closed", "deliver")):
        return "Completed", ""
    risks = list(getattr(health, "risk_flags", []) or [])
    high = [f for f in risks if f.severity == "high"]
    medium = [f for f in risks if f.severity == "medium"]
    if high:
        return "At Risk", _short("; ".join(f"{f.title}: {f.evidence}" for f in high[:2]))
    if medium:
        return "Watch", _short("; ".join(f"{f.title}: {f.evidence}" for f in medium[:2]))
    return "On Track", ""


def budget_pct(detail: Dict, unit_seconds: int) -> Optional[int]:
    est = detail.get("estimatedTime")
    if not est:
        return None
    est_s = float(est) * unit_seconds
    return round(int(detail.get("loggedSeconds") or 0) / est_s * 100) if est_s else None


def working_days(monday: date, friday: date, is_off) -> List[date]:
    return [monday + timedelta(days=i) for i in range((friday - monday).days + 1)
            if not is_off(monday + timedelta(days=i))]


def build_facts(monday: date, friday: date, entries: Sequence[Dict], projects: Sequence[Dict],
                health_by_id: Dict[int, object], tasks: Sequence[Dict], users: Dict[int, str],
                day_totals: Sequence[Dict], ignored: Iterable[int], is_off, is_floater, unit_seconds: int = 1,
                previous: Optional[Dict] = None, summaries: Optional[Dict[int, Dict]] = None) -> Report:
    """Everything with numbers. entries: the last TREND_WEEKS weeks (get_entries); projects: the picked projects'
    details; users: active people to check (IGNORE_ID already left out); day_totals: seconds / draftSeconds per
    user and day of the week (get_user_day_submitted_totals)."""
    ignored = set(ignored)
    summaries = summaries or {}
    users = {uid: " ".join((n or "").split()) for uid, n in users.items()}
    entries = [e for e in entries if e["userId"] not in ignored]
    this = [e for e in entries if monday <= _day(e["date"]) <= friday]
    prev_m, prev_f = week_of(monday, -1)
    last = [e for e in entries if prev_m <= _day(e["date"]) <= prev_f]
    picked = {p["id"]: p for p in projects}

    def booked(rows):
        return sum(int(e["seconds"] or 0) for e in rows if not is_leave(e.get("projectName")))

    # projects
    by_project, by_project_prev = {}, {}
    for e in this:
        by_project.setdefault(e["projectId"], []).append(e)
    for e in last:
        by_project_prev[e["projectId"]] = by_project_prev.get(e["projectId"], 0) + int(e["seconds"] or 0)
    lines = []
    for pid, p in picked.items():
        rows = by_project.get(pid, [])
        status, reason = project_status(p.get("statusName"), health_by_id.get(pid))
        h, ph = hours(sum(int(e["seconds"] or 0) for e in rows)), hours(by_project_prev.get(pid, 0))
        trend = "→" if abs(h - ph) < 0.5 else ("↑" if h > ph else "↓")
        approved = hours(sum(int(e["seconds"] or 0) for e in rows if e.get("status") == "Approved")) \
            if p.get("billable") else 0.0
        s = summaries.get(pid) or {}
        lines.append(ProjectLine(pid, p["name"], " ".join((p.get("pmName") or "").split()), status, reason, h, ph, trend,
                                 bool(p.get("billable")), approved, budget_pct(p, unit_seconds),
                                 p.get("projectType") or "", s.get("blockers", "")))
    lines.sort(key=lambda l: (STATUS_ORDER.get(l.status, 9), -l.hours, l.name.lower()))

    # snapshot
    counts = {k: sum(1 for l in lines if l.status == k) for k in STATUS_ORDER}
    completed_in_week = sum(1 for p in projects if monday <= (_day(p.get("actualEndDate")) or date.min) <= friday)
    billable_ids = {pid for pid, p in picked.items() if p.get("billable")}
    snapshot = {
        "active_projects": sum(1 for l in lines if l.status != "Completed"),
        "on_track": counts["On Track"], "watch": counts["Watch"], "at_risk": counts["At Risk"],
        "on_hold": counts["On Hold"], "completed": max(counts["Completed"], completed_in_week),
        "hours_booked": hours(booked(this)),
        "billable_hours": hours(sum(int(e["seconds"] or 0) for e in this if e["projectId"] in billable_ids)),
        "approved_billable_hours": round(sum(l.approved_billable for l in lines), 1),
        "idle_hours": hours(sum(int(e["seconds"] or 0) for e in this if is_idle(e.get("projectName")))),
        "leave_hours": hours(sum(int(e["seconds"] or 0) for e in this if is_leave(e.get("projectName")))),
    }
    prev = dict(previous or {})
    prev.setdefault("hours_booked", hours(booked(last)))
    prev.setdefault("idle_hours", hours(sum(int(e["seconds"] or 0) for e in last if is_idle(e.get("projectName")))))

    trend = []
    for back in range(TREND_WEEKS - 1, -1, -1):
        m, f = week_of(monday, -back)
        trend.append((f"{m:%d %b}", hours(booked([e for e in entries if m <= _day(e["date"]) <= f]))))

    # people
    days = working_days(monday, friday, is_off)
    per_user: Dict[int, Dict[str, int]] = {}
    for e in this:
        u = per_user.setdefault(e["userId"], {"all": 0, "idle": 0, "leave": 0})
        sec = int(e["seconds"] or 0)
        u["all"] += sec
        if is_leave(e.get("projectName")):
            u["leave"] += sec
        elif is_idle(e.get("projectName")):
            u["idle"] += sec
    people = []
    for uid, name in users.items():
        u = per_user.get(uid, {"all": 0, "idle": 0, "leave": 0})
        mine = [d for d in days if not is_floater(d, uid)]
        leave = hours(u["leave"])
        available = max(round(len(mine) * DAY_HOURS - leave, 1), 0.0)
        booked_h = hours(u["all"] - u["leave"])
        idle = hours(u["idle"])
        util = round((booked_h - idle) / available * 100) if available else None
        if not u["all"]:
            obs = "No timesheet this week"
        elif util is not None and util > HIGH_UTILISATION * 100:
            obs = "Over 100%: check workload"
        elif idle >= DAY_HOURS:
            obs = f"{fmt(idle)} h idle: spare capacity"
        elif util is not None and util < LOW_UTILISATION * 100:
            obs = "Low utilisation: spare capacity"
        else:
            obs = ""
        people.append(PersonLine(name, available, booked_h, idle, leave, util, obs))
    people.sort(key=lambda p: (p.utilisation is None, -(p.utilisation or 0), p.name.lower()))
    capacity = sum(x.available for x in people)
    snapshot["utilisation_pct"] = round(sum(x.booked - x.idle for x in people) / capacity * 100) if capacity else None

    # milestones in the next week
    until = friday + timedelta(days=MILESTONE_DAYS + 2)       # to the next Sunday + the following weekdays
    soon = []
    for t in tasks:
        due = _day(t.get("estimatedEndDate"))
        if not due or t.get("actualEndDate") or not (friday < due <= until) or t["projectId"] not in picked:
            continue
        p = picked[t["projectId"]]
        est = float(t.get("estimatedTime") or 0) * unit_seconds
        state = "Over estimate" if est and int(t.get("loggedSeconds") or 0) > est else "Open"
        soon.append(Milestone(p["name"], t["name"], t.get("assignees") or p.get("pmName") or "", due, state))
    for p in projects:
        due = _day(p.get("estimatedEndDate"))
        if due and not p.get("actualEndDate") and friday < due <= until:
            soon.append(Milestone(p["name"], "Project end date", p.get("pmName") or "", due, "Open"))
    soon.sort(key=lambda m: (m.due, m.project.lower()))

    # exceptions
    exceptions = []
    from services.pm_commands import timesheet_gaps
    gaps = timesheet_gaps(day_totals, users, {uid: [d for d in days if not is_floater(d, uid)] for uid in users})
    expected = {name: len([d for d in days if not is_floater(d, uid)]) for uid, name in users.items()}
    nothing = [g.person for g in gaps if g.missing and not g.draft and not g.short
               and len(g.missing) == expected.get(g.person)]
    partial = [g for g in gaps if g.person not in nothing]
    if nothing:
        exceptions.append(f"No timesheet at all this week: {', '.join(nothing)}.")
    if partial:
        def gap(g):
            parts = [f"{len(x)} {label}" for x, label in ((g.missing, "day(s) missing"), (g.draft, "in draft"),
                                                          (g.short, "short")) if x]
            return f"{g.person} ({', '.join(parts)})"
        exceptions.append("Incomplete timesheets: " + ", ".join(gap(g) for g in partial[:12])
                          + ("…" if len(partial) > 12 else "") + ".")
    unapproved: Dict[str, float] = {}
    for e in this:
        if e.get("status") in ("Pending", "Draft") and e["projectId"] in picked:
            unapproved[picked[e["projectId"]]["name"]] = unapproved.get(picked[e["projectId"]]["name"], 0) \
                + int(e["seconds"] or 0) / 3600
    if unapproved:
        exceptions.append("Hours not approved yet: " + ", ".join(
            f"{n} {fmt(round(h, 1))} h" for n, h in sorted(unapproved.items(), key=lambda kv: -kv[1])) + ".")
    short = sum(1 for e in this if not is_leave(e.get("projectName")) and not is_idle(e.get("projectName"))
                and len((e.get("description") or "").strip()) < SHORT_DESCRIPTION)
    if short:
        exceptions.append(f"{short} timesheet entries have no or a very short description.")
    no_est = [l.name for l in lines if l.status != "Completed" and l.budget_pct is None]
    if no_est:
        exceptions.append(f"No estimate in TaskSprint: {', '.join(no_est[:10])}" + ("…" if len(no_est) > 10 else "") + ".")
    no_end = [p["name"] for p in projects if not p.get("estimatedEndDate") and p["id"] in picked
              and project_status(p.get("statusName"), None)[0] not in ("Completed", "On Hold")]
    if no_end:
        exceptions.append(f"No end date in TaskSprint: {', '.join(no_end[:10])}" + ("…" if len(no_end) > 10 else "") + ".")
    quiet = [l.name for l in lines if l.status in ("On Track", "Watch", "At Risk") and not l.hours]
    if quiet:
        exceptions.append(f"Active but no hours booked this week: {', '.join(quiet[:10])}" + ("…" if len(quiet) > 10 else "") + ".")

    return Report(monday, friday, snapshot, prev, trend, lines, people, soon, exceptions)


def overall_health(r: Report) -> str:
    """Rule-based portfolio health (the AI may explain it, not change it)."""
    active = max(r.snapshot["active_projects"], 1)
    risk_share = r.snapshot["at_risk"] / active
    if r.snapshot["at_risk"] >= 3 and risk_share >= 0.25:
        return "Critical"
    if r.snapshot["at_risk"] or r.snapshot["watch"] >= 3:
        return "Needs Attention"
    return "Healthy"


# ------------------------------------------------------------------ AI: per-project notes and the narrative

PROJECT_PROMPT = """You read the timesheet descriptions people wrote for ONE project this week and note facts for a
management report. Use only what the descriptions say; never invent work, dates, people or client decisions.
Return JSON:
- blockers: blockers the descriptions mention (waiting for client, approval, access, environment), "; "-separated.
  Empty if none.
- client_waiting: items where the team waits for the CLIENT (approval, sign-off, data, access, feedback, decision),
  each {item, since}: since = the first date (YYYY-MM-DD) it is mentioned in the lines, else "". Empty list if none.
Plain text, no markdown."""

PROJECT_SCHEMA = {
    "type": "object",
    "properties": {
        "blockers": {"type": "string"},
        "client_waiting": {"type": "array", "items": {
            "type": "object", "properties": {"item": {"type": "string"}, "since": {"type": "string"}},
            "required": ["item", "since"], "additionalProperties": False}},
    },
    "required": ["blockers", "client_waiting"],
    "additionalProperties": False,
}

NARRATIVE_PROMPT = f"""You write two parts of LST Consultancy's Weekly Management Intelligence Report for senior
management, who read it in 5 minutes to decide what to act on. You get FACTS as JSON: computed numbers (exact, from
the project tool TaskSprint), the KPI dashboard with RAG, each project's rule-based status and reason, blockers and
client waits read from timesheet descriptions, people needing attention, upcoming dates and timesheet exceptions.

Rules:
- Use only the FACTS. Never invent projects, people, dates, numbers, clients, money or decisions. Names exactly as
  given. No profit or revenue claims: there is no rate, cost or invoice data.
- Do not change any number, status or RAG; you may explain them. The overall health is given; do not change it.
- Hours booked are not progress: never say a project is X% complete from hours.
- Exceptions only: no routine activity, no praise, nothing that needs no decision.
- Owners are the project's PM from the FACTS (or a named person in the facts); a Team issue (approvals, timesheets,
  idle time across projects) is owned by "PMs" unless one person is clearly responsible. Targets: only dates in the
  FACTS or "This week" / "Next week".
- British English. Plain text, no markdown. Short.

Return JSON:
- executive_summary: at most 4 short sentences: overall health and why, the biggest risk, hours / utilisation /
  billable approval vs last week, the one thing management should do this week.
- attention: at most {ATTENTION_MAX} issues that need a management decision or push, most business impact first (at
  risk / overdue projects, budget nearly used, client waits holding up delivery, large unapproved billable hours,
  people with no timesheet or large idle time). Each {{priority: Critical|High|Medium, project (or "Team"), issue (the
  fact, with its number), impact (what it costs or delays), action (the concrete next step), owner, target}}.
  Empty if nothing needs management."""

NARRATIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "executive_summary": {"type": "string"},
        "attention": {"type": "array", "items": {
            "type": "object",
            "properties": {k: {"type": "string"} for k in ("priority", "project", "issue", "impact", "action",
                                                            "owner", "target")},
            "required": ["priority", "project", "issue", "impact", "action", "owner", "target"],
            "additionalProperties": False}},
    },
    "required": ["executive_summary", "attention"],
    "additionalProperties": False,
}


class OpenAIWriter:
    """project(name, entries) -> notes; narrative(facts) -> the narrative JSON. Failures return None."""

    def __init__(self, api_key: str, project_model: str, narrative_model: str, client=None):
        if client is None:
            from openai import OpenAI
            from services.observability import tracked
            client = tracked(OpenAI(api_key=api_key), "management_report")
        self.client, self.project_model, self.narrative_model = client, project_model, narrative_model

    def _json(self, model, system, user, name, schema):
        r = self.client.chat.completions.create(
            model=model, temperature=0.2,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}})
        return json.loads(r.choices[0].message.content or "{}")

    def project(self, name: str, entries: Sequence[Dict]) -> Optional[Dict]:
        lines = [f"{_day(e['date'])} | {e.get('userName')} | {e.get('taskName') or ''} | {fmt(hours(e['seconds']))} h"
                 f" | {(e.get('description') or '').strip()[:300]}"
                 for e in entries if (e.get("description") or "").strip()][-MAX_DESCRIPTIONS:]
        if not lines:
            return None
        try:
            return self._json(self.project_model, PROJECT_PROMPT, f"PROJECT: {name}\nLINES:\n" + "\n".join(lines),
                              "project_notes", PROJECT_SCHEMA)
        except Exception as exc:
            logger.warning(f"Management report notes for {name} failed: {exc}")
            return None

    def narrative(self, facts: Dict) -> Optional[Dict]:
        try:
            return self._json(self.narrative_model, NARRATIVE_PROMPT,
                              "FACTS:\n" + json.dumps(facts, ensure_ascii=False, default=str),
                              "management_report", NARRATIVE_SCHEMA)
        except Exception as exc:
            logger.warning(f"Management report narrative failed: {exc}")
            return None


# ------------------------------------------------------------------ what is shown (exceptions only)

def _pct(part, whole) -> Optional[int]:
    return round(part / whole * 100) if part is not None and whole else None


def _rag(value, green, amber, higher_is_better=True) -> str:
    """Green / amber / red by two thresholds; '' without a value."""
    if value is None:
        return ""
    if higher_is_better:
        return GREEN if value >= green else AMBER if value >= amber else RED
    return GREEN if value <= green else AMBER if value <= amber else RED


def kpis(r: Report) -> List[tuple]:
    """(KPI, this week, previous, unit, RAG) for the dashboard. Units: '' count, 'h' hours, '%' share."""
    s, p = r.snapshot, r.previous
    util, prev_util = s.get("utilisation_pct"), p.get("utilisation_pct")
    if util is None:
        util_rag = ""
    elif util > HIGH_UTILISATION * 100:
        util_rag = AMBER
    else:
        util_rag = _rag(util, 75, 60)
    share = _pct(s["billable_hours"], s["hours_booked"])
    approved = _pct(s["approved_billable_hours"], s["billable_hours"])
    idle = _pct(s["idle_hours"], s["hours_booked"])
    prev_share = _pct(p.get("billable_hours"), p.get("hours_booked"))
    prev_approved = _pct(p.get("approved_billable_hours"), p.get("billable_hours"))
    return [
        ("Active projects", s["active_projects"], p.get("active_projects"), "", ""),
        ("Projects at risk", s["at_risk"], p.get("at_risk"), "", _rag(s["at_risk"], 0, 2, higher_is_better=False)),
        ("Projects to watch", s["watch"], p.get("watch"), "", _rag(s["watch"], 2, 5, higher_is_better=False)),
        ("Projects on hold", s["on_hold"], p.get("on_hold"), "", ""),
        ("Hours booked", s["hours_booked"], p.get("hours_booked"), "h", ""),
        ("Team utilisation", util, prev_util, "%", util_rag),
        ("Billable share of hours", share, prev_share, "%", _rag(share, 70, 50)),
        ("Billable hours approved", approved, prev_approved, "%", _rag(approved, 80, 50)),
        ("Idle hours", s["idle_hours"], p.get("idle_hours"), "h", _rag(idle, 5, 15, higher_is_better=False)),
    ]


def _kpi_cells(row) -> List[str]:
    label, now, before, unit, rag = row
    shown = {"": fmt, "h": lambda v: f"{fmt(v)} h" if v is not None else "–",
             "%": lambda v: f"{v}%" if v is not None else "–"}[unit]
    if unit == "%":
        moved = "–" if now is None or before is None else (
            "→ 0" if now == before else f"{'↑' if now > before else '↓'} {now - before:+d} pts")
    else:
        moved = change(now, before)
    return [label, shown(now), shown(before), moved, rag or "–"]


def projects_needing_attention(r: Report) -> List[ProjectLine]:
    """Not On Track (and not Completed), or on track with the estimate nearly used."""
    return [l for l in r.projects if l.status in ("At Risk", "Watch", "On Hold")
            or (l.status == "On Track" and l.budget_pct is not None and l.budget_pct >= BUDGET_WARN)]


def _why(l: ProjectLine) -> str:
    parts = [l.reason or (f"{l.budget_pct}% of the estimate used" if l.status == "On Track" else "")]
    if l.blockers:
        parts.append(f"Blocker: {l.blockers}")
    return _short(" · ".join(p for p in parts if p), 220)


def _no_timesheet(x: PersonLine) -> bool:
    return not x.booked and not x.leave


def people_needing_attention(r: Report) -> List[PersonLine]:
    """Over 100%, or under SPARE_UTILISATION with hours booked (no timesheet at all is in section 6)."""
    return [x for x in r.people if x.utilisation is not None and not _no_timesheet(x)
            and (x.utilisation > HIGH_UTILISATION * 100 or x.utilisation < SPARE_UTILISATION)]


def _people_note(r: Report) -> str:
    missing = sum(1 for x in r.people if _no_timesheet(x))
    rest = len(r.people) - len(people_needing_attention(r)) - missing
    parts = [f"{rest} other people are between {SPARE_UTILISATION}% and {HIGH_UTILISATION * 100:.0f}% and are not "
             f"listed" if rest else "", f"{missing} with no timesheet are in section 6" if missing else ""]
    return "; ".join(p for p in parts if p) + "." if any(parts) else ""


def _projects_note(r: Report) -> str:
    rest = sum(1 for l in r.projects if l.status == "On Track") - sum(
        1 for l in projects_needing_attention(r) if l.status == "On Track")
    return f"{rest} other active projects are on track and are not listed." if rest else ""


def facts_for_ai(r: Report, client_waiting: Dict[str, List[Dict]]) -> Dict:
    return {
        "week": f"{r.monday:%d %b %Y} to {r.friday:%d %b %Y}",
        "overall_health": overall_health(r),
        "kpi_dashboard": [dict(zip(("kpi", "this_week", "previous_week", "change", "rag"), _kpi_cells(k)))
                          for k in kpis(r)],
        "weekly_hours_trend": [{"week_of": w, "hours": h} for w, h in r.trend],
        "projects_needing_attention": [
            {"project": l.name, "pm": l.pm, "status": l.status, "status_reason": l.reason, "hours": l.hours,
             "previous_week_hours": l.prev_hours, "budget_used_pct": l.budget_pct, "billable": l.billable,
             "project_type": l.project_type, "blockers": l.blockers, "client_waiting": client_waiting.get(l.name, [])}
            for l in projects_needing_attention(r)],
        "client_waits_on_other_projects": {l.name: client_waiting[l.name] for l in r.projects
                                           if l.name in client_waiting and l not in projects_needing_attention(r)},
        "pms": {l.name: l.pm for l in r.projects},
        "people_needing_attention": [{"person": p.name, "available_h": p.available, "booked_h": p.booked,
                                      "idle_h": p.idle, "utilisation_pct": p.utilisation, "note": p.observation}
                                     for p in people_needing_attention(r)],
        "coming_up_next_7_days": [{"project": m.project, "item": m.item, "owner": m.owner,
                                   "due": m.due.isoformat(), "state": m.status} for m in r.milestones],
        "timesheet_exceptions": r.exceptions,
    }


def fallback_narrative(r: Report) -> Dict:
    """Without AI: a plain summary from the numbers and the at-risk projects as the attention list."""
    s, p = r.snapshot, r.previous
    util = s.get("utilisation_pct")
    text = (f"{s['active_projects']} active projects: {s['on_track']} on track, {s['watch']} to watch, "
            f"{s['at_risk']} at risk and {s['on_hold']} on hold. {fmt(s['hours_booked'])} hours were booked "
            f"({change(s['hours_booked'], p.get('hours_booked'))} vs last week), of which {fmt(s['idle_hours'])} "
            f"idle" + (f"; team utilisation {util}%" if util is not None else "")
            + f"; {fmt(s['approved_billable_hours'])} of {fmt(s['billable_hours'])} billable hours are approved.")
    return {"executive_summary": text, "attention": [
        {"priority": "High", "project": l.name, "issue": l.reason, "impact": "", "action": "Agree a recovery plan",
         "owner": l.pm, "target": "This week"}
        for l in r.projects if l.status == "At Risk"][:ATTENTION_MAX]}


def _attention_rows(n: Dict) -> List[list]:
    return [[PRIORITY_ICON.get((a.get("priority") or "").lower(), a.get("priority")), a.get("project"),
             a.get("issue"), a.get("impact"), a.get("action"), a.get("owner"), a.get("target")]
            for a in (n.get("attention") or [])[:ATTENTION_MAX]]


ATTENTION_HEADER = ["Priority", "Project", "Issue", "Impact", "Action", "Owner", "Target"]
FOOTNOTE = ("Numbers, statuses, RAG and exceptions follow fixed rules from TaskSprint (read-only). The summary and "
            "the attention list are written by AI from those facts and the week's timesheet descriptions{ai}. "
            "Hours are not progress; there is no rate, cost or invoice data, so no money figures are shown. "
            "RAG: utilisation green 75-100%; billable share green 70%+; billable approved green 80%+; idle green "
            "up to 5% of hours. People: listed when over 100% or under 60% utilised.")


# ------------------------------------------------------------------ HTML (inline styles: Outlook-safe)

BLUE, GREY, LINE = "#1F3864", "#6B7280", "#E5E7EB"
TD = f"padding:6px 8px;border-bottom:1px solid {LINE};vertical-align:top;font-size:13px;"
TH = f"padding:6px 8px;background:{BLUE};color:#fff;text-align:left;font-size:12px;"


def _e(v) -> str:
    return html.escape("" if v is None else str(v), quote=False)


def _table(header: Sequence[str], rows: Sequence[Sequence], right: Sequence[int] = ()) -> str:
    head = "".join(f'<th style="{TH}{"text-align:right;" if i in right else ""}">{_e(h)}</th>'
                   for i, h in enumerate(header))
    body = "".join("<tr>" + "".join(f'<td style="{TD}{"text-align:right;white-space:nowrap;" if i in right else ""}">'
                                    f"{c if isinstance(c, Raw) else _e(c)}</td>" for i, c in enumerate(row)) + "</tr>"
                   for row in rows)
    return (f'<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;width:100%;margin:6px 0 12px">'
            f"<tr>{head}</tr>{body}</table>")


class Raw(str):
    """Already HTML."""


def _bars(items: Sequence[tuple], unit: str = "h", max_value: Optional[float] = None, color: str = "#2F5597") -> str:
    """A horizontal bar chart from table cells (works in Outlook, Gmail and the PDF print)."""
    top = max_value or max([v for _, v in items if v is not None] + [1])
    rows = []
    for label, v in items:
        width = int(round((v or 0) / top * 100)) if top else 0
        bar = (f'<table cellspacing="0" cellpadding="0" style="width:100%"><tr><td style="background:{color};'
               f'height:14px;width:{max(width, 1)}%"></td><td style="width:{100 - max(width, 1)}%"></td></tr></table>')
        rows.append(f'<tr><td style="padding:3px 8px;font-size:12px;white-space:nowrap;width:28%">{_e(label)}</td>'
                    f'<td style="padding:3px 0;width:57%">{bar}</td>'
                    f'<td style="padding:3px 8px;font-size:12px;text-align:right;width:15%">{fmt(v)} {unit}</td></tr>')
    return f'<table cellspacing="0" cellpadding="0" style="width:100%;margin:6px 0 12px">{"".join(rows)}</table>'


def _h2(n: int, title: str) -> str:
    return (f'<h2 style="font-size:16px;color:{BLUE};border-bottom:2px solid {BLUE};padding-bottom:4px;'
            f'margin:22px 0 8px">{n}. {_e(title)}</h2>')


def _note(text: str) -> str:
    return f'<p style="font-size:12px;color:{GREY};margin:2px 0 10px">{_e(text)}</p>' if text else ""


def _list(items: Sequence[str], empty: str = "") -> str:
    items = [i for i in items if i]
    if not items:
        return f'<p style="font-size:13px;color:{GREY}">{_e(empty)}</p>' if empty else ""
    return '<ul style="margin:4px 0 10px;padding-left:20px;font-size:13px">' + "".join(
        f"<li>{_e(i)}</li>" for i in items) + "</ul>"


PRIORITY_ICON = {"critical": "\U0001F534 Critical", "high": "\U0001F7E0 High", "medium": "\U0001F7E1 Medium"}


def _project_cells(l: ProjectLine) -> list:
    return [l.name, l.pm, f"{STATUS_ICON.get(l.status, '')} {l.status}", fmt(l.hours),
            f"{l.trend} from {fmt(l.prev_hours)}", f"{l.budget_pct}%" if l.budget_pct is not None else "–"]


def _person_cells(x: PersonLine) -> list:
    return [x.name, fmt(x.available), fmt(x.booked), fmt(x.idle),
            f"{x.utilisation}%" if x.utilisation is not None else "–", x.observation]


def render_html(r: Report) -> str:
    n = r.narrative or {}
    health = overall_health(r)
    span = f"{r.monday:%d %b} – {r.friday:%d %b %Y}"
    parts = [f'<div style="font-family:Segoe UI,Arial,sans-serif;color:#111;max-width:900px">',
             f'<div style="background:{BLUE};color:#fff;padding:14px 16px;margin:10px 0">'
             f'<div style="font-size:12px;letter-spacing:1px">LST CONSULTANCY</div>'
             f'<div style="font-size:20px;font-weight:bold">Weekly Management Intelligence Report</div>'
             f'<div style="font-size:13px">Reporting period: {_e(span)}</div></div>',
             f'<p style="font-size:14px"><b>Overall portfolio health:</b> {HEALTH_ICON[health]} {health}</p>']

    parts.append(_h2(1, "Executive Summary"))
    parts.append(f'<p style="font-size:13px">{_e(n.get("executive_summary", ""))}</p>')

    parts.append(_h2(2, "KPI Dashboard"))
    parts.append(_table(["KPI", "This week", "Previous week", "Change", "RAG"], [_kpi_cells(k) for k in kpis(r)],
                        right=(1, 2, 3)))
    parts.append('<p style="font-size:13px;margin:6px 0 0"><b>Hours booked, last 4 weeks</b> (without leave)</p>')
    parts.append(_bars(r.trend))

    parts.append(_h2(3, "Management Attention Required"))
    rows = _attention_rows(n)
    parts.append(_table(ATTENTION_HEADER, rows) if rows
                 else _list([], "No management intervention required this week."))

    parts.append(_h2(4, "Projects Needing Attention"))
    picked = projects_needing_attention(r)
    parts.append(_table(["Project", "PM", "Status", "Hours", "vs last week", "Budget used", "Why"],
                        [_project_cells(l) + [_why(l)] for l in picked], right=(3, 5)) if picked
                 else _list([], "Every active project is on track."))
    parts.append(_note(_projects_note(r)))

    parts.append(_h2(5, "People Needing Attention"))
    ppl = people_needing_attention(r)
    parts.append(_table(["Employee", "Available h", "Booked h", "Idle h", "Utilisation", "Observation"],
                        [_person_cells(x) for x in ppl], right=(1, 2, 3, 4)) if ppl
                 else _list([], "No utilisation exceptions this week."))
    parts.append(_note("Utilisation = hours booked without idle / available hours. " + _people_note(r)))

    parts.append(_h2(6, "Timesheets, Approvals & Data Gaps"))
    parts.append(_list(r.exceptions, "Timesheets complete and approved."))

    parts.append(_h2(7, "Coming Up – Next 7 Days"))
    parts.append(_table(["Project", "Deliverable", "Responsible", "Due", "Status"],
                        [[m.project, m.item, m.owner, f"{m.due:%a %d %b}", m.status] for m in r.milestones])
                 if r.milestones else _list([], "No task or project end dates fall in the next 7 days."))

    parts.append(f'<p style="font-size:11px;color:{GREY};margin-top:20px">' + _e(FOOTNOTE.format(
        ai="" if r.ai_used else " (AI was not available for this run, so the summary is a plain one)")) + "</p></div>")
    return "".join(parts)


def snapshot_json(r: Report) -> str:
    return json.dumps(r.snapshot, sort_keys=True)


# ------------------------------------------------------------------ Teams: the report as Adaptive Cards

CARD_LIMIT = 26000                 # bytes of card JSON; Teams refuses a message over ~28 KB
REPORT_WORDS = ("management report", "intelligence report", "mgmt report", "management weekly report",
                "weekly management")


def is_report_request(text: str) -> bool:
    """'management report', 'send me the weekly management report', 'show the intelligence report'."""
    key = " ".join((text or "").lower().replace("-", " ").split())
    return 0 < len(key) <= 80 and any(w in key for w in REPORT_WORDS)


def _cards_for(r: Report, rows: int, cell: int, cap: int) -> List[tuple]:
    from services import teams_cards as tc
    n = r.narrative or {}
    health = overall_health(r)
    span = f"{r.monday:%d %b} – {r.friday:%d %b %Y}"

    def t(v) -> str:
        return _short(str(v if v not in (None, "") else "–"), cell)

    def more(total):
        return [tc.text(f"… and {total - cap} more", isSubtle=True, size="Small")] if total > cap else []

    def folded(header, data, key, numeric=()):
        total, data = len(data), [[t(c) for c in row] for row in data[:cap]]
        first = [tc.table(header, data[:rows], numeric)]
        rest = [tc.table(header, data[rows:], numeric)] + more(total) if len(data) > rows else []
        return tc._folded(first, rest, min(total, cap), key)

    def bullets(items, key, empty=""):
        items = [i for i in items if i]
        if not items:
            return [tc.text(empty, isSubtle=True)] if empty else []
        lines = [tc.text("• " + _short(i, cell * 2)) for i in items[:cap]]
        if len(lines) <= rows:
            return lines
        return tc._folded(lines[:rows], lines[rows:] + more(len(items)), len(lines), key)

    def head(title):
        return tc.text(title, weight="Bolder", size="Medium", separator=True, spacing="Medium")

    def note(text_):
        return [tc.text(text_, isSubtle=True, size="Small", spacing="None")] if text_ else []

    title = [tc.text("LST CONSULTANCY", size="Small", isSubtle=True, spacing="None"),
             tc.text("Weekly Management Intelligence Report", weight="Bolder", size="Large", spacing="None")]

    # 1: summary, KPIs, attention
    body = title + [
        tc.text(f"Reporting period: {span}", spacing="None"),
        tc.text(f"Overall portfolio health: {HEALTH_ICON[health]} **{health}**", size="Medium"),
        head("1. Executive summary"), tc.text(n.get("executive_summary") or "–"),
        head("2. KPI dashboard"),
        tc.table(["KPI", "This week", "Previous", "Change", "RAG"], [_kpi_cells(k) for k in kpis(r)],
                 numeric=(1, 2, 3)),
        tc.text("Hours booked, last 4 weeks: " + " · ".join(f"{w} {fmt(h)} h" for w, h in r.trend),
                isSubtle=True, size="Small"),
        head("3. Management attention required")]
    att = _attention_rows(n)
    body += (folded(ATTENTION_HEADER, att, "att") if att
             else [tc.text("No management intervention required this week.")])
    cards = [(tc.card(body, version=tc.TABLE_VERSION),
              f"<p>Weekly Management Intelligence Report ({span}): portfolio health {health}.</p>")]

    # 2: projects and people needing attention
    picked = projects_needing_attention(r)
    body = title + [tc.text(span, spacing="None"), head("4. Projects needing attention")]
    body += (folded(["Project", "PM", "Status", "Hours", "vs last week", "Budget", "Why"],
                    [_project_cells(l) + [_why(l)] for l in picked], "proj", numeric=(3, 5))
             if picked else [tc.text("Every active project is on track.")])
    body += note(_projects_note(r))
    ppl = people_needing_attention(r)
    body.append(head("5. People needing attention"))
    body += (folded(["Employee", "Available", "Booked", "Idle", "Utilisation", "Observation"],
                    [_person_cells(x) for x in ppl], "ppl", numeric=(1, 2, 3, 4))
             if ppl else [tc.text("No utilisation exceptions this week.")])
    body += note("Utilisation = hours booked without idle / available hours. " + _people_note(r))
    cards.append((tc.card(body, version=tc.TABLE_VERSION),
                  f"<p>Management report ({span}): {len(picked)} projects and {len(ppl)} people need attention.</p>"))

    # 3: timesheets, coming up
    body = title + [tc.text(span, spacing="None"), head("6. Timesheets, approvals & data gaps")]
    body += bullets(r.exceptions, "exc", "Timesheets complete and approved.")
    body.append(head("7. Coming up – next 7 days"))
    body += (folded(["Project", "Deliverable", "Responsible", "Due", "Status"],
                    [[m.project, m.item, m.owner, f"{m.due:%a %d %b}", m.status] for m in r.milestones], "ms")
             if r.milestones else [tc.text("No task or project end dates fall in the next 7 days.")])
    body.append(tc.text(FOOTNOTE.format(ai="" if r.ai_used else " (AI was not available this time)"),
                        isSubtle=True, size="Small", separator=True))
    cards.append((tc.card(body, version=tc.TABLE_VERSION),
                  f"<p>Management report ({span}): timesheets and the next 7 days.</p>"))
    return cards


def teams_cards(r: Report) -> List[tuple]:
    """The report as three Adaptive Cards (summary, KPIs, attention; projects and people; timesheets and next 7
    days), each (card, fallback_html). Long tables show the first rows and fold the rest behind "Show all"; a card
    that would be too big for Teams is made again with fewer rows and shorter cells (the email has everything)."""
    for rows, cell, cap in ((10, 160, 80), (10, 110, 50), (8, 80, 30), (6, 60, 20), (5, 50, 12), (4, 40, 8)):
        cards = _cards_for(r, rows, cell, cap)
        if all(len(json.dumps(c, ensure_ascii=False).encode("utf-8")) <= CARD_LIMIT for c, _ in cards):
            return cards
    return cards


def text_summary_html(r: Report) -> str:
    """A short text version, for a chat that cannot show cards."""
    s, p = r.snapshot, r.previous
    health = overall_health(r)
    span = f"{r.monday:%d %b} – {r.friday:%d %b %Y}"
    risk = [l.name for l in r.projects if l.status == "At Risk"]
    lines = [f"<b>Weekly Management Intelligence Report</b> ({_e(span)})",
             f"Portfolio health: {HEALTH_ICON[health]} {health}",
             f"Projects: {s['active_projects']} active, {s['on_track']} on track, {s['watch']} watch, "
             f"{s['at_risk']} at risk, {s['on_hold']} on hold",
             f"Hours booked: {fmt(s['hours_booked'])} h ({change(s['hours_booked'], p.get('hours_booked'))}), "
             f"idle {fmt(s['idle_hours'])} h, approved billable {fmt(s['approved_billable_hours'])} h"]
    if risk:
        lines.append("At risk: " + _e(", ".join(risk)))
    summary = (r.narrative or {}).get("executive_summary")
    if summary:
        lines.append(_e(summary))
    return "<p>" + "<br>".join(lines) + "</p>"


# ------------------------------------------------------------------ "management report for the week of 30 Nov"

MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                          "dec"))}
_ISO = re.compile(r"\b(20\d\d)-(\d{1,2})-(\d{1,2})\b")
_DMY = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})(?:[/.-](20\d\d|\d\d))?\b")
_D_MON = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]{3})[a-z]*\.?(?:,?\s+(20\d\d))?\b")
_MON_D = re.compile(r"\b([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(20\d\d))?\b")
EARLIEST_WEEK = date(2023, 4, 10)
REFRESH_WORDS = ("refresh", "again", "new", "latest", "rebuild", "regenerate", "fresh")


def _year(day: int, month: int, year, today: date) -> Optional[date]:
    try:
        if year:
            y = int(year)
            return date(y + 2000 if y < 100 else y, month, day)
        d = date(today.year, month, day)
        return d if d <= today else date(today.year - 1, month, day)     # "30 Nov" in January = last year
    except ValueError:
        return None


def requested_week(text: str, today: date) -> tuple:
    """(monday, why_not): the week a 'management report ...' message asks for; monday None and why_not "" when it
    names none (the usual reporting week then). A week that has not started or is too old gives why_not."""
    key = " ".join((text or "").lower().split())
    day = None
    if "last week" in key or "previous week" in key:
        day = today - timedelta(days=today.weekday() + 7)
    elif "this week" in key or "current week" in key:
        day = today
    else:
        m = _ISO.search(key)
        if m:
            day = _year(int(m.group(3)), int(m.group(2)), m.group(1), today)
        if day is None:
            for rx, order in ((_D_MON, "dm"), (_MON_D, "md")):
                m = rx.search(key)
                if m:
                    d, mon = (m.group(1), m.group(2)) if order == "dm" else (m.group(2), m.group(1))
                    if mon[:3] in MONTHS:
                        day = _year(int(d), MONTHS[mon[:3]], m.group(3), today)
                        break
        if day is None:
            m = _DMY.search(key)
            if m and int(m.group(2)) <= 12:
                day = _year(int(m.group(1)), int(m.group(2)), m.group(3), today)
    if day is None:
        return None, ""
    monday = day - timedelta(days=day.weekday())
    if monday > today:
        return None, f"The week of {monday:%d %b %Y} has not started yet."
    if monday < EARLIEST_WEEK:
        return None, f"TaskSprint has no timesheets before {EARLIEST_WEEK:%b %Y}."
    return monday, ""


def wants_refresh(text: str) -> bool:
    key = " ".join((text or "").lower().split())
    return any(re.search(rf"\b{w}\b", key) for w in REFRESH_WORDS)
