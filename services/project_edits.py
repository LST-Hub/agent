"""Editing a project's fields from the Agent chat (PMs: own projects; management: any), after a clear yes.

The AI's edit_project action gives the fields as written ("status": "in progress", "project_type": "T&M",
"pm": "Varad", "estimated_end_date": "2027-01-31", "estimate_hours": 120, "billable": true); resolve() turns them into
TaskSprint's PUT /project body keys and the "old -> new" lines shown to the PM. The client of a project cannot be
changed (TaskSprint keeps it); active / inactive is change_projects.
"""
import difflib
import re
from datetime import date
from typing import Dict, List, Optional, Tuple

# field as the AI names it -> (TaskSprint body key, label)
FIELDS = {
    "name": ("projectName", "Name"),
    "status": ("statusId", "Status"),
    "priority": ("priorityId", "Priority"),
    "pm": ("pmId", "Project manager"),
    "project_type": ("projectTypeId", "Project type"),
    "start_date": ("startDate", "Start date"),
    "estimated_end_date": ("estimatedEndDate", "Estimated end date"),
    "actual_end_date": ("actualEndDate", "Actual end date"),
    "estimate_hours": ("estimatedTime", "Estimated time"),
    "billable": ("billable", "Billable"),
    "ticket": ("ticket", "Ticket"),
    "description": ("description", "Description"),
    "supervisor_can_approve": ("canSupervisorApproveTime", "Supervisor can approve time"),
}
# ways people say a status / priority / type -> the TaskSprint name (compared without spaces and case)
SYNONYMS = {
    "inprogress": "Inprogress", "ongoing": "Inprogress", "running": "Inprogress", "wip": "Inprogress",
    "started": "Inprogress", "inprocess": "Inprogress",
    "onhold": "Halted", "hold": "Halted", "paused": "Halted", "halt": "Halted", "halted": "Halted",
    "stopped": "Halted",
    "done": "Completed", "complete": "Completed", "finished": "Completed", "delivered": "Completed",
    "canceled": "Cancelled", "cancel": "Cancelled", "dropped": "Cancelled",
    "notstarted": "Not Started", "yettostart": "Not Started", "new": "Open",
    "tm": "Time and Material", "t&m": "Time and Material", "timeandmaterials": "Time and Material",
    "timematerial": "Time and Material", "fixed": "Fixed billing", "fixedprice": "Fixed billing",
    "fixedcost": "Fixed billing", "retainer": "Retainer/Dedicated Support",
    "dedicatedsupport": "Retainer/Dedicated Support", "support": "Retainer/Dedicated Support",
    "ai": "AI ML", "aiml": "AI ML", "ai/ml": "AI ML", "ml": "AI ML",
    "internalnetsuite": "Internal NS Product", "internalns": "Internal NS Product",
    "internalsalesforce": "Internal SF Product", "internalsf": "Internal SF Product",
    "critical": "Urgent", "asap": "Urgent",
}
# a task's fields (edit_tasks); the people on a task are add_people / remove_people
TASK_FIELDS = {
    "name": ("taskName", "Name"),
    "status": ("statusId", "Status"),
    "priority": ("priorityId", "Priority"),
    "task_type": ("taskTypeId", "Task type"),
    "start_date": ("startDate", "Start date"),
    "estimated_end_date": ("estimatedEndDate", "Estimated end date"),
    "actual_end_date": ("actualEndDate", "Actual end date"),
    "estimate_hours": ("estimatedTime", "Estimated time"),
    "billable": ("billable", "Billable"),
    "active": ("active", "Active"),
    "description": ("description", "Description"),
}
CLEAR = {"", "none", "null", "clear", "remove", "no date", "empty", "-"}
HIDDEN_STATUSES = {"completed"}           # TaskSprint's timesheet form leaves these projects out


def _squash(text) -> str:
    return re.sub(r"[\s_\-]+", "", str(text or "").lower())


def match_name(value, options: List[Dict]) -> Optional[Dict]:
    """One of options ({id, name}) for a name as written: exact, a known synonym, contained, or close."""
    want = _squash(value)
    if not want:
        return None
    by = {_squash(o["name"]): o for o in options}
    if want in by:
        return by[want]
    syn = SYNONYMS.get(want) or SYNONYMS.get(re.sub(r"[^a-z&/]", "", str(value).lower()))
    if syn and _squash(syn) in by:
        return by[_squash(syn)]
    inside = [o for k, o in by.items() if want in k or (len(k) > 3 and k in want)]
    if len(inside) == 1:
        return inside[0]
    close = difflib.get_close_matches(want, list(by), n=1, cutoff=0.75)
    return by[close[0]] if close else None


def _date_text(value) -> str:
    return str(value)[:10] if value else "none"


def _hours(seconds) -> str:
    try:
        return f"{float(seconds or 0) / 3600:g} h"
    except (TypeError, ValueError):
        return "0 h"


def _yes_no(value) -> str:
    return "yes" if value else "no"


def _bool(value) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("yes", "true", "y", "1", "on", "billable"):
        return True
    if text in ("no", "false", "n", "0", "off", "non billable", "non-billable", "not billable"):
        return False
    return None


def resolve(changes: Dict, body: Dict, statuses: List[Dict], priorities: List[Dict], types: List[Dict],
            users: List, resolve_person, fields: Dict = None) -> Tuple[Dict, List[Tuple[str, str, str]], List[str]]:
    """(new values by body key, [(label, old, new)], notes). body: the project's (or, with fields=TASK_FIELDS,
    the task's) current PUT body; types: project types (task types for a task)."""
    fields = fields or FIELDS
    name_of = lambda options, i: next((o["name"] for o in options if o["id"] == i), "none" if i is None else str(i))
    user_name = lambda i: next((u.name for u in users if u.id == i), "none" if i is None else f"user {i}")
    new, lines, notes = {}, [], []
    for field, raw in (changes or {}).items():
        if field not in fields or raw is None:
            continue
        key, label = fields[field]
        old = body.get(key)
        value, old_text, new_text = None, "", ""
        if field == "name":
            value = str(raw).strip()
            if not value:
                continue
            old_text, new_text = old or "none", value
        elif field in ("status", "priority", "project_type", "task_type"):
            options = {"status": statuses, "priority": priorities, "project_type": types, "task_type": types}[field]
            hit = match_name(raw, options)
            if hit is None:
                notes.append(f"{label} '{raw}' is not one of: {', '.join(o['name'] for o in options)}.")
                continue
            value, old_text, new_text = hit["id"], name_of(options, old), hit["name"]
            if field == "status" and hit["name"].lower() in HIDDEN_STATUSES and fields is FIELDS:
                notes.append(f"A {hit['name']} project is not shown in the TaskSprint timesheet, so nobody can "
                             "log time on it.")
        elif field == "pm":
            try:
                person = resolve_person(str(raw), users)
            except ValueError as exc:
                notes.append(str(exc))
                continue
            value, old_text, new_text = person.id, user_name(old), person.name
        elif field in ("start_date", "estimated_end_date", "actual_end_date"):
            text = str(raw).strip()
            if text.lower() in CLEAR:
                value = None
            else:
                try:
                    value = date.fromisoformat(text[:10]).isoformat()
                except ValueError:
                    notes.append(f"{label}: '{raw}' is not a date (YYYY-MM-DD).")
                    continue
            old_text, new_text = _date_text(old), _date_text(value)
        elif field == "estimate_hours":
            try:
                hours = float(str(raw).lower().replace("hours", "").replace("hrs", "").replace("h", "").strip())
            except ValueError:
                notes.append(f"{label}: '{raw}' is not a number of hours.")
                continue
            if hours < 0 or hours > 100000:
                notes.append(f"{label}: {hours:g} h is not possible.")
                continue
            value, old_text, new_text = int(round(hours * 3600)), _hours(old), f"{hours:g} h"
        elif field in ("billable", "ticket", "supervisor_can_approve", "active"):
            value = _bool(raw)
            if value is None:
                notes.append(f"{label}: say yes or no.")
                continue
            old_text, new_text = _yes_no(old), _yes_no(value)
        elif field == "description":
            value = str(raw).strip()[:2000] or None
            old_text, new_text = (old or "none")[:80], (value or "none")[:80]
        same = (old_text == new_text) if field != "description" else (old == value)
        if same:
            notes.append(f"{label} is already {new_text}.")
            continue
        new[key] = value
        lines.append((label, old_text, new_text))
    return new, lines, notes
