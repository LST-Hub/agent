"""
Weekly Project Status Report (the sheet PMs send to management), drafted from TaskSprint.

Same columns as the manual report, plus "Agent checks":
  Project Name, PM, Pro. Type, Current Status, No of hours booked in TS, All Hours Approved/Rejected in TaskSprint?,
  Approved Billable hours        - TaskSprint (read-only)
  Weekly Report, Deliverables completed, Blockers
                                 - AI draft from the week's timesheet descriptions only (marked "Draft:")
  next milestone dates           - open tasks with an estimated end date in the next 30 days
  Comments, Rahul Remarks, Technical Architect
                                 - left empty for people
Projects: client projects (billable or a client project type) active or with hours in the week, plus
data/weekly_status.json "include" (internal ones such as Archival), minus its "exclude".
"""

import io
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Sequence

from services.allocation_matching import normalize

logger = logging.getLogger(__name__)

CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "weekly_status.json")
CLIENT_TYPES = {"time and material", "fixed billing", "retainer", "t&m", "fixed cost"}
MILESTONE_DAYS = 30
MAX_DESCRIPTIONS = 80
DRAFT = "Draft: "

COLUMNS = ["Project Name", "Weekly Report", "Comments", "Rahul Remarks", "Pro. Type", "PM", "Technical Architect",
           "All Hours Approved/Rejected in TaskSprint?", "Current Status", "Approved Billable hours",
           "No of hours booked in TS", "Deliverables completed", "Blockers", "next milestone dates", "Agent checks"]


WIDTHS = {"Project Name": 28, "Weekly Report": 50, "Deliverables completed": 50, "Blockers": 35,
          "next milestone dates": 30, "Agent checks": 40, "PM": 18, "Current Status": 12,
          "All Hours Approved/Rejected in TaskSprint?": 22}


def week_tab(monday: date, friday: date) -> str:
    """Tab name in the PM's style, e.g. '16Nov - 20Nov'."""
    return f"{monday.day}{monday:%b} - {friday.day}{friday:%b}"


def report_week(today: date, week_start: Optional[date] = None):
    """Monday and Friday of the week to report: this week from Friday on, otherwise last week."""
    if week_start is None:
        monday = today - timedelta(days=today.weekday())
        week_start = monday if today.weekday() >= 4 else monday - timedelta(days=7)
    week_start = week_start - timedelta(days=week_start.weekday())
    return week_start, week_start + timedelta(days=4)


def load_config(path: str = CONFIG_PATH) -> Dict[str, List[str]]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    return {"include": [n for n in data.get("include", []) if n], "exclude": [n for n in data.get("exclude", []) if n]}


def is_client(project: Dict) -> bool:
    return bool(project.get("billable")) or normalize(project.get("projectType") or "") in {normalize(t) for t in CLIENT_TYPES}


def pick_projects(details: Sequence[Dict], booked: Dict[int, float], config: Dict[str, List[str]]) -> List[Dict]:
    """Client projects that are active or had hours this week, plus the internal ones in config, minus excludes."""
    include = {normalize(n) for n in config.get("include", [])}
    exclude = {normalize(n) for n in config.get("exclude", [])}
    out = []
    for p in details:
        key = normalize(p["name"])
        if key in exclude:
            continue
        if key in include:
            out.append(p)
            continue
        if not is_client(p):
            continue
        hours = booked.get(p["id"])
        done = current_status(p.get("statusName"), None) == "Completed"
        if hours or (p.get("active") and not done):   # completed and quiet: left out (add it to "include" to keep)
            out.append(p)
    return sorted(out, key=lambda p: ((p.get("pmName") or "~").lower(), p["name"].lower()))


def approval_text(entries: Sequence[Dict]) -> str:
    if not entries:
        return "no hours"
    pending = sum(1 for e in entries if (e.get("status") or "") == "Pending")
    draft = sum(1 for e in entries if (e.get("status") or "") == "Draft")
    if not pending and not draft:
        return "yes"
    bits = [f"{pending} pending" if pending else "", f"{draft} in draft" if draft else ""]
    return "no (" + ", ".join(b for b in bits if b) + ")"


def current_status(status_name: Optional[str], health: Optional[Dict]) -> str:
    s = normalize(status_name or "")
    if "hold" in s:
        return "On Hold"
    if any(w in s for w in ("complet", "closed", "done", "deliver")):
        return "Completed"
    if health and health.get("worst_risk") == "high":
        return "At Risk"
    return "On Track"


def milestones(tasks: Iterable[Dict], week_end: date, days: int = MILESTONE_DAYS) -> str:
    """Open tasks due after the week, within `days` days: 'Task (DD-MM-YYYY)'."""
    upcoming = []
    for t in tasks:
        due = t.get("estimatedEndDate")
        due = due.date() if hasattr(due, "date") and callable(due.date) else due
        if due and not t.get("actualEndDate") and week_end < due <= week_end + timedelta(days=days):
            upcoming.append((due, t["name"]))
    return "; ".join(f"{n} ({d:%d-%m-%Y})" for d, n in sorted(upcoming)[:5])


def checks(project: Dict, entries: Sequence[Dict], health: Optional[Dict]) -> str:
    """Data problems the PM should know about before sending the report."""
    out = []
    unapproved = sum(1 for e in entries if (e.get("status") or "") in ("Pending", "Draft"))
    if unapproved:
        out.append(f"{unapproved} timesheet entries not approved yet")
    if not project.get("projectType"):
        out.append("no project type in TaskSprint")
    for f in (health or {}).get("flags", [])[:4]:
        out.append(f["issue"])
    return "; ".join(dict.fromkeys(out))


@dataclass
class StatusRow:
    values: Dict[str, object] = field(default_factory=dict)


def build_rows(projects: Sequence[Dict], entries_by_project: Dict[int, List[Dict]], tasks_by_project: Dict[int, List[Dict]],
               health_by_name: Dict[str, Dict], week_end: date, summarise=None) -> List[StatusRow]:
    """One row per project. summarise(project name, entries) -> {weekly_report, deliverables, blockers} or None."""
    rows = []
    for p in projects:
        entries = entries_by_project.get(p["id"], [])
        health = health_by_name.get(p["name"])
        booked = round(sum(int(e["seconds"] or 0) for e in entries) / 3600, 2)
        approved = round(sum(int(e["seconds"] or 0) for e in entries if e.get("status") == "Approved") / 3600, 2)
        draft = (summarise(p["name"], entries) if summarise and entries else None) or {}
        rows.append(StatusRow({
            "Project Name": p["name"], "PM": p.get("pmName") or "", "Pro. Type": p.get("projectType") or "",
            "Technical Architect": "", "Comments": "", "Rahul Remarks": "",
            "All Hours Approved/Rejected in TaskSprint?": approval_text(entries),
            "Current Status": current_status(p.get("statusName"), health),
            "Approved Billable hours": approved if p.get("billable") else "",
            "No of hours booked in TS": booked,
            "Weekly Report": (DRAFT + draft["weekly_report"]) if draft.get("weekly_report") else "",
            "Deliverables completed": (DRAFT + draft["deliverables"]) if draft.get("deliverables") else "",
            "Blockers": (DRAFT + draft["blockers"]) if draft.get("blockers") else "",
            "next milestone dates": milestones(tasks_by_project.get(p["id"], []), week_end),
            "Agent checks": checks(p, entries, health),
        }))
    return rows


SUMMARY_PROMPT = """You draft one row of a weekly project status report from the timesheet descriptions people wrote
for the project this week. Use only what the descriptions say; never invent work, dates or clients' decisions.
Return JSON:
- weekly_report: 1-2 short sentences on what the team worked on this week.
- deliverables: things completed / delivered / moved to production / released this week, as "; "-separated items
  (ticket numbers if written). Empty when nothing was clearly completed.
- blockers: only blockers the descriptions mention (waiting for client, approval pending, access missing, ...).
  Empty when none are mentioned.
Plain text, no markdown."""

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {"weekly_report": {"type": "string"}, "deliverables": {"type": "string"},
                   "blockers": {"type": "string"}},
    "required": ["weekly_report", "deliverables", "blockers"], "additionalProperties": False,
}


class OpenAISummariser:
    def __init__(self, api_key: str, model: str, client=None):
        if client is None:
            from openai import OpenAI
            from services.observability import tracked
            client = tracked(OpenAI(api_key=api_key), "weekly_status")
        self.client, self.model = client, model

    def __call__(self, project: str, entries: Sequence[Dict]) -> Optional[Dict]:
        lines = [f"{e['date']:%d-%m} {e.get('userName') or ''} | {e.get('taskName') or ''} | "
                 f"{int(e['seconds'] or 0) / 3600:g} h | {(e.get('description') or '').strip()[:300]}"
                 for e in entries if (e.get("description") or "").strip()][:MAX_DESCRIPTIONS]
        if not lines:
            return None
        try:
            r = self.client.chat.completions.create(
                model=self.model, temperature=0.2,
                messages=[{"role": "system", "content": SUMMARY_PROMPT},
                          {"role": "user", "content": f"PROJECT: {project}\nDESCRIPTIONS:\n" + "\n".join(lines)}],
                response_format={"type": "json_schema",
                                 "json_schema": {"name": "status_row", "strict": True, "schema": SUMMARY_SCHEMA}})
            return json.loads(r.choices[0].message.content or "{}")
        except Exception as exc:          # one project's summary failing must not stop the report
            logger.warning(f"Weekly status summary for {project} failed: {exc}")
            return None


def to_excel(rows: Sequence[StatusRow], title: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "Weekly Status"
    ws.append(COLUMNS)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4CAF50")
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    for row in rows:
        ws.append([row.values.get(c, "") for c in COLUMNS])
    for i, c in enumerate(COLUMNS, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = WIDTHS.get(c, 14)
    for r in ws.iter_rows(min_row=2):
        for cell in r:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "B2"
    wb.properties.title = title
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
