"""
Adaptive Cards for the LST Ops Teams app: forms and buttons instead of typed replies.

Only the app (bot) can show cards and receive their buttons; the chat through the signed-in account keeps the
text replies. A card always comes with the text it stands for (the fallback), which is kept as the chat history
the AI reads and is sent instead wherever cards are not possible.

A pressed button or a submitted form reaches the bot as a message with a `value` and no text. The bot stores it
as a marked message (PREFIX + JSON, see value_text) so the chat agent acts on it directly, without the AI:
    plan_yes / plan_no            save / drop the plan waiting for yes
    timesheet_submit              the timesheet form: hours_N, desc_N, ticket_N per line -> saved when complete
    timesheet_cancel              drop today's timesheet
    pm_add / pm_done              a PM request: the agent makes the change / the PM did it (request id)
    project_submit                the new-project form (draft id and its fields)
    project_create / project_edit / project_cancel   create it after the summary / back to the form / drop it
"""

import json
from datetime import date
from typing import Dict, List, Optional, Sequence

CONTENT_TYPE = "application/vnd.microsoft.card.adaptive"
PREFIX = "[[card]]"                      # marks a card submit stored as a chat message
VERSION = "1.4"                          # what Teams supports everywhere (desktop, web, mobile)


def card(body: List[Dict], actions: List[Dict] = ()) -> Dict:
    c = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
         "version": VERSION, "body": body, "msteams": {"width": "Full"}}
    if actions:
        c["actions"] = list(actions)
    return c


def attachment(c: Dict) -> Dict:
    return {"contentType": CONTENT_TYPE, "content": c}


def text(value: str, **kw) -> Dict:
    return {"type": "TextBlock", "text": value, "wrap": True, **kw}


def submit(title: str, data: Dict, style: Optional[str] = None) -> Dict:
    a = {"type": "Action.Submit", "title": title, "data": data}
    if style:
        a["style"] = style                    # positive / destructive
    return a


# ------------------------------------------------------------------ incoming: a pressed button or submitted form

def value_text(value: Dict) -> str:
    """The chat message a card submit is stored as."""
    return PREFIX + json.dumps(value or {}, ensure_ascii=False, sort_keys=True)


def parse(message_text: str) -> Optional[Dict]:
    """The card value of a stored message, or None for a normal message."""
    raw = (message_text or "").strip()
    if not raw.startswith(PREFIX):
        return None
    try:
        value = json.loads(raw[len(PREFIX):])
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def describe(value: Dict) -> str:
    """How a card submit reads in the chat history the AI sees."""
    return {"plan_yes": "(pressed Save on the plan)", "plan_no": "(pressed Cancel on the plan)",
            "timesheet_submit": "(submitted the timesheet form)",
            "timesheet_cancel": "(cancelled the timesheet)",
            "pm_add": "(pressed Add them on a PM request)", "pm_done": "(pressed I've done it on a PM request)",
            "project_submit": "(sent the new project form)", "project_create": "(pressed Create project)", "project_edit": "(pressed Change on the new project)",
            "project_cancel": "(cancelled the new project)"}.get((value or {}).get("action"), "(pressed a card button)")


# ------------------------------------------------------------------ the day plan waiting for yes

def plan_card(day: date, rows: Sequence) -> Dict:
    """Save / Cancel for a plan (rows: AllocationRow with project_name, task_name, seconds)."""
    total = sum(r.seconds for r in rows)
    facts = [{"title": r.project_name, "value": f"{r.task_name} – {r.seconds / 3600:g} h"} for r in rows]
    body = [text(f"Your plan for {day:%a %d-%m-%Y}", weight="Bolder", size="Medium"),
            {"type": "FactSet", "facts": facts},
            text(f"Total {total / 3600:g} h. Save it in TaskSprint?", isSubtle=True)]
    return card(body, [submit("Save", {"action": "plan_yes"}, "positive"),
                       submit("Cancel", {"action": "plan_no"}, "destructive")])


# ------------------------------------------------------------------ the day's timesheet form

def timesheet_card(day: date, lines: Sequence, sheet_id: Optional[int], mode: str = "submit",
                   notes: Sequence[str] = (), todo: Sequence[str] = (), skipped: Sequence[str] = (),
                   unclear: Sequence[str] = ()) -> Dict:
    """One block per line: hours and what they did (and the ticket where the project needs one)."""
    from services.chat_timesheets import time_off
    body = [text(f"Timesheet for {day:%a %d-%m-%Y}", weight="Bolder", size="Medium")]
    for n in notes:
        body.append(text(n, color="Attention"))
    if todo:
        body.append(text("Still needed: " + "; ".join(todo), color="Attention"))
    if not lines:
        body.append(text("No plan for today that is not in your timesheet yet. Type your work in the chat as "
                         "Project, Task, hours, description."))
    for i, l in enumerate(lines, 1):
        off = time_off(l)
        block = [text(f"{i}. **{l.project_name}** – {l.task_name}", weight="Bolder"),
                 {"type": "Input.Number", "id": f"hours_{i}", "label": "Hours (0 removes it)",
                  "min": 0, "max": 24, "value": round(l.seconds / 3600, 2) if l.seconds else None},
                 {"type": "Input.Text", "id": f"desc_{i}", "label": "What did you do?", "isMultiline": True,
                  "maxLength": 2000, "value": l.description or "",
                  "placeholder": "Optional for leave / idle" if off else "At least 10 characters"}]
        if l.needs_ticket:
            block.append({"type": "Input.Text", "id": f"ticket_{i}", "label": "Ticket number",
                          "value": l.ticket or ""})
        block[1] = {k: v for k, v in block[1].items() if v is not None}
        body.append({"type": "Container", "separator": True, "spacing": "Medium", "items": block})
    if skipped:
        body.append(text("Already in your timesheet: " + ", ".join(skipped), isSubtle=True))
    if unclear:
        body.append(text("Also in your plan, task not clear: " + "; ".join(unclear) +
                         ". Type those in the chat as Project, Task, hours, description.", isSubtle=True))
    body.append(text("Other work? Type it in the chat as Project, Task, hours, description.", isSubtle=True,
                     size="Small"))
    data = {"action": "timesheet_submit", "date": day.isoformat(), "n": len(lines)}
    if sheet_id is not None:
        data["sheet"] = sheet_id
    title = "Submit timesheet" if mode == "submit" else "Save as Draft"
    actions = [submit(title, data, "positive")] if lines else []
    actions.append(submit("Cancel", {"action": "timesheet_cancel"}, "destructive"))
    return card(body, actions)


# ------------------------------------------------------------------ a PM request (person not on the project / task)

def pm_request_card(intro: str, facts: Sequence[tuple], request_id: int, add_title: str = "") -> Dict:
    """intro: the request in words; facts: (title, value); add_title: the button that lets the agent make the
    change ("Add them", "Create task and add"), empty when the agent cannot (then only "I've done it")."""
    body = [text("Request from the operations agent", weight="Bolder", size="Medium"), text(intro),
            {"type": "FactSet", "facts": [{"title": t, "value": v} for t, v in facts if v]}]
    actions = []
    if add_title:
        actions.append(submit(add_title, {"action": "pm_add", "request": request_id}, "positive"))
    actions.append(submit("I've done it", {"action": "pm_done", "request": request_id}))
    body.append(text("Do it in TaskSprint yourself and press I've done it, and I will tell them."
                     if not add_title else
                     f"Press {add_title} and I will do it in TaskSprint, or do it yourself and press I've done it.",
                     isSubtle=True, size="Small"))
    return card(body, actions)


# ------------------------------------------------------------------ the new-project form and its summary

def _choices(options: Sequence[tuple]) -> List[Dict]:
    return [{"title": str(t), "value": str(v)} for t, v in options]


def project_form_card(data: Dict, draft_id: int, clients: Sequence[str], types: Sequence[str],
                      people: Sequence[tuple], todo: Sequence[str] = ()) -> Dict:
    """The new project as a form. people: (user id, name). Members are picked by id (names can have commas);
    tasks are typed one per line as 'Task - names' (or 'all'). What the draft has so far is filled in."""
    by_name = {n.lower(): str(i) for i, n in people}
    pm = by_name.get((data.get("pm") or "").lower(), "")
    members = ",".join(v for v in (by_name.get((n or "").lower()) for n in data.get("members") or []) if v)
    tasks = "\n".join(f"{t['name']} - {', '.join(t.get('people') or [])}".rstrip(" -")
                      for t in (data.get("tasks") or []) if isinstance(t, dict) and t.get("name"))
    billable = {True: "yes", False: "no"}.get(data.get("billable"), "")

    def field(item: Dict) -> Dict:
        return {k: v for k, v in item.items() if v not in (None, "")}

    body = [text("New project", weight="Bolder", size="Medium")]
    if todo:
        body.append(text("Please fix: " + " ".join(todo), color="Attention"))
    body += [
        field({"type": "Input.Text", "id": "name", "label": "Project name", "isRequired": True,
               "value": data.get("name") or ""}),
        field({"type": "Input.ChoiceSet", "id": "client", "label": "Client", "style": "filtered",
               "placeholder": "Choose the client", "value": data.get("client") or "",
               "choices": _choices([(c, c) for c in clients])}),
        field({"type": "Input.ChoiceSet", "id": "pm", "label": "Project manager", "style": "filtered",
               "value": pm, "choices": _choices([(n, i) for i, n in people])}),
        {"type": "ColumnSet", "columns": [
            {"type": "Column", "width": "stretch", "items": [field({
                "type": "Input.ChoiceSet", "id": "billable", "label": "Billable", "placeholder": "Choose",
                "value": billable, "choices": _choices([("Yes", "yes"), ("No", "no")])})]},
            {"type": "Column", "width": "stretch", "items": [field({
                "type": "Input.ChoiceSet", "id": "project_type", "label": "Project type", "placeholder": "Choose",
                "value": data.get("project_type") or "", "choices": _choices([(t, t) for t in types])})]}]},
        {"type": "ColumnSet", "columns": [
            {"type": "Column", "width": "stretch", "items": [field({
                "type": "Input.Date", "id": "start_date", "label": "Start date", "value": data.get("start_date")})]},
            {"type": "Column", "width": "stretch", "items": [field({
                "type": "Input.Date", "id": "end_date", "label": "Estimated end date",
                "value": data.get("end_date")})]},
            {"type": "Column", "width": "stretch", "items": [field({
                "type": "Input.Number", "id": "estimate_hours", "label": "Estimate (hours)", "min": 0,
                "value": data.get("estimate_hours")})]}]},
        field({"type": "Input.ChoiceSet", "id": "members", "label": "Members", "isMultiSelect": True,
               "style": "filtered", "placeholder": "Pick the members", "value": members,
               "choices": _choices([(n, i) for i, n in people])}),
        field({"type": "Input.Text", "id": "tasks", "label": "Tasks, one per line: Task - who works on it",
               "isMultiline": True, "placeholder": "Development - Mayur, Poonam\nTesting - Poonam\nMeetings - all",
               "value": tasks}),
        field({"type": "Input.Text", "id": "description", "label": "Description (optional)", "isMultiline": True,
               "value": data.get("description") or ""}),
    ]
    return card(body, [submit("Check details", {"action": "project_submit", "draft": draft_id}, "positive"),
                       submit("Cancel", {"action": "project_cancel", "draft": draft_id}, "destructive")])


def project_summary_card(r, draft_id: int) -> Dict:
    """The matched project (pm_changes.Resolved) with Create / Cancel, when it is ready."""
    yes_no = {True: "Yes", False: "No", None: ""}
    facts = [("Project", r.name), ("Client", r.client["name"] if r.client else ""),
             ("PM", r.pm.name if r.pm else ""), ("Billable", yes_no[r.billable]),
             ("Type", r.project_type["name"] if r.project_type else ""),
             ("Dates", " to ".join(f"{d:%d-%m-%Y}" for d in (r.start, r.end) if d)),
             ("Estimate", f"{r.estimate_hours:g} h" if r.estimate_hours else ""),
             ("Status", r.status["name"] if r.status else ""),
             ("Members", ", ".join(m.name for m in r.members))]
    body = [text(f"Create {r.name}?", weight="Bolder", size="Medium"),
            {"type": "FactSet", "facts": [{"title": t, "value": v} for t, v in facts if v]}]
    if r.tasks:
        body.append(text("Tasks", weight="Bolder"))
        body.append({"type": "FactSet", "facts": [
            {"title": t, "value": ", ".join(p.name for p in r.task_people.get(t, [])) or "nobody yet"}
            for t in r.tasks]})
    if r.description:
        body.append(text(r.description, isSubtle=True))
    return card(body, [submit("Create project", {"action": "project_create", "draft": draft_id}, "positive"),
                       submit("Change", {"action": "project_edit", "draft": draft_id}),
                       submit("Cancel", {"action": "project_cancel", "draft": draft_id}, "destructive")])
