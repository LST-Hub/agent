"""Editing a TaskSprint user from the Agent chat (management only), after a clear yes.

The AI's edit_user action gives the fields as written ("supervisor": "Varad", "department": "Salesforce",
"role": "project manager", "designation": "Senior Developer", "active": true); resolve() turns them into TaskSprint's
PUT /users body keys and the "old -> new" lines. The email never changes (TaskSprint keeps it). Leaving the company
is offboard_user (inactive + off every project / task + future allocations deleted).
"""
from datetime import date
from typing import Dict, List, Tuple

from services.project_edits import _bool, _yes_no, match_name

# field as the AI names it -> (TaskSprint body key, label)
FIELDS = {
    "first_name": ("firstName", "First name"),
    "last_name": ("lastName", "Last name"),
    "designation": ("designation", "Designation"),
    "supervisor": ("supervisorId", "Supervisor"),
    "department": ("departmentId", "Department"),
    "role": ("roleId", "Role"),
    "type": ("type", "Type"),
    "hiring_date": ("hiringDate", "Hiring date"),
    "billable": ("billable", "Billable"),
    "can_be_pm": ("canBePM", "Can be PM"),
    "can_be_supervisor": ("canBeSupervisor", "Can be supervisor"),
    "active": ("active", "Active"),
}
TYPES = ("Employee", "Contractor")
NONE_WORDS = {"none", "no one", "nobody", "remove", "clear", "-", ""}


def resolve(changes: Dict, body: Dict, roles: List[Dict], departments: List[Dict], supervisors: List,
            resolve_person, user_id: int) -> Tuple[Dict, List[Tuple[str, str, str]], List[str]]:
    """(new values by body key, [(label, old, new)], notes). body: the user's current PUT body."""
    name_of = lambda options, i: next((o["name"] for o in options if o["id"] == i), "none" if i is None else str(i))
    sup_name = lambda i: next((u.name for u in supervisors if u.id == i), "none" if i is None else f"user {i}")
    new, lines, notes = {}, [], []
    for field, raw in (changes or {}).items():
        if field not in FIELDS or raw is None:
            continue
        key, label = FIELDS[field]
        old = body.get(key)
        if field in ("first_name", "last_name", "designation"):
            value = str(raw).strip()
            if not value:
                continue
            old_text, new_text = old or "none", value
        elif field == "supervisor":
            if str(raw).strip().lower() in NONE_WORDS:
                value, new_text = None, "none"
            else:
                try:
                    person = resolve_person(str(raw), supervisors)
                except ValueError as exc:
                    notes.append(f"{exc} (only people TaskSprint allows as supervisors).")
                    continue
                if person.id == user_id:
                    notes.append("Nobody can be their own supervisor.")
                    continue
                value, new_text = person.id, person.name
            old_text = sup_name(old)
        elif field in ("department", "role"):
            options = departments if field == "department" else roles
            hit = match_name(raw, options)
            if hit is None:
                notes.append(f"{label} '{raw}' is not one of: {', '.join(o['name'] for o in options)}.")
                continue
            value, old_text, new_text = hit["id"], name_of(options, old), hit["name"]
        elif field == "type":
            hit = next((t for t in TYPES if t.lower() == str(raw).strip().lower()), None)
            if hit is None:
                notes.append(f"Type '{raw}' is not one of: {', '.join(TYPES)}.")
                continue
            value, old_text, new_text = hit, old or "none", hit
        elif field == "hiring_date":
            try:
                value = date.fromisoformat(str(raw)[:10]).isoformat()
            except ValueError:
                notes.append(f"Hiring date: '{raw}' is not a date (YYYY-MM-DD).")
                continue
            old_text, new_text = str(old)[:10] if old else "none", value
        else:                                       # billable, can_be_pm, can_be_supervisor, active
            value = _bool(raw)
            if value is None:
                notes.append(f"{label}: say yes or no.")
                continue
            old_text, new_text = _yes_no(old), _yes_no(value)
        if old_text == new_text:
            notes.append(f"{label} is already {new_text}.")
            continue
        new[key] = value
        lines.append((label, old_text, new_text))
    return new, lines, notes
