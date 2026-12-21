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


TABLE_VERSION = "1.5"                    # Table needs 1.5 (Teams desktop, web and mobile show it)


def card(body: List[Dict], actions: List[Dict] = (), version: str = VERSION) -> Dict:
    c = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
         "version": version, "body": body, "msteams": {"width": "Full"}}
    if actions:
        c["actions"] = list(actions)
    return c


def attachment(c: Dict) -> Dict:
    return {"contentType": CONTENT_TYPE, "content": c}


def text(value: str, **kw) -> Dict:
    return {"type": "TextBlock", "text": value, "wrap": True, **kw}


def submit(title: str, data: Dict, style: Optional[str] = None, inputs: bool = True) -> Dict:
    """inputs=False: the button sends no form fields and skips their checks (Cancel on a half-empty form)."""
    a = {"type": "Action.Submit", "title": title, "data": data}
    if not inputs:
        a["associatedInputs"] = "none"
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
            "project_cancel": "(cancelled the new project)",
            "user_submit": "(sent the new user form)", "user_create": "(pressed Create user)",
            "user_edit": "(pressed Change on the new user)", "user_cancel": "(cancelled the new user)",
            "change_yes": "(pressed Yes, do it on a change)", "change_no": "(pressed No on a change)"}.get((value or {}).get("action"), "(pressed a card button)")


# ------------------------------------------------------------------ the day plan waiting for yes

def plan_card(day: date, rows: Sequence) -> Dict:
    """Save / Cancel for a plan (rows: AllocationRow with project_name, task_name, seconds)."""
    total = sum(r.seconds for r in rows)
    facts = [{"title": r.project_name, "value": f"{r.task_name} – {r.seconds / 3600:g} h"} for r in rows]
    body = [text(f"Your plan for {day:%a %d-%m-%Y}", weight="Bolder", size="Medium"),
            {"type": "FactSet", "facts": facts},
            text(f"Total {total / 3600:g} h. Save it in TaskSprint?", isSubtle=True)]
    return card(body, [submit("Save", {"action": "plan_yes"}, "positive", inputs=False),
                       submit("Cancel", {"action": "plan_no"}, "destructive", inputs=False)])


# ------------------------------------------------------------------ any TaskSprint change waiting for yes

def _card_markup(fragment: str) -> str:
    """An HTML fragment as card text: <b> -> **bold**, tags gone, entities read."""
    import html as _html
    import re as _re
    t = _re.sub(r"</?b>|</?strong>", "**", fragment or "", flags=_re.I)
    t = _re.sub(r"<br\s*/?>", "\n", t, flags=_re.I)
    t = _re.sub(r"<[^>]+>", "", t)
    return _html.unescape(t).replace("****", "").strip()


def change_card(summary_html: str, change_id: int) -> Dict:
    """The agent's summary of a change (add / remove / edit / allocate / approve / offboard ...) with Yes / No:
    the same as replying yes or no."""
    import re as _re
    body = []
    for kind, inner in _re.findall(r"<(p|li)>(.*?)</\1>", summary_html or "", flags=_re.S | _re.I):
        line = _card_markup(inner)
        line = _re.sub(r"Reply \*\*yes\*\*[^.]*\.\s*", "", line).strip()   # the buttons say it
        if not line:
            continue
        body.append(text(("\u2022 " if kind.lower() == "li" else "") + line,
                         **({"spacing": "None"} if kind.lower() == "li" else {})))
    if body:
        body[0]["weight"] = "Bolder"
    return card(body or [text("Make this change in TaskSprint?")],
                [submit("Yes, do it", {"action": "change_yes", "change": change_id}, "positive", inputs=False),
                 submit("No", {"action": "change_no", "change": change_id}, "destructive", inputs=False)])


# ------------------------------------------------------------------ the day's timesheet form

CARD_BUDGET = 22000                      # bytes; Teams refuses cards over about 28 KB


def _add_rows(picks: Sequence[tuple], wanted: int) -> List[Dict]:
    """The "Add work" rows: a searchable Project – Task list, hours, description, ticket. Fewer rows when the
    list is long, so the card stays under Teams' size limit."""
    import json as _json
    choices, size = [], 2
    for v, t in picks:                         # a very long list is cut (the rest can be typed in the chat)
        c = {"title": t, "value": v}
        size += len(_json.dumps(c)) + 2
        if size > CARD_BUDGET:
            break
        choices.append(c)
    rows = max(1, min(wanted, CARD_BUDGET // size))
    out = []
    for j in range(1, rows + 1):
        out.append({"type": "Container", "separator": True, "spacing": "Medium", "items": [
            {"type": "Input.ChoiceSet", "id": f"pick_{j}", "label": f"Add work {j}: project and task",
             "style": "filtered", "placeholder": "Type to search, e.g. Protecta", "choices": choices},
            {"type": "Input.Number", "id": f"newhours_{j}", "label": "Hours", "min": 0, "max": 24},
            {"type": "Input.Text", "id": f"newdesc_{j}", "label": "What did you do?", "isMultiline": True,
             "maxLength": 2000, "placeholder": "At least 10 characters (optional for leave / idle)"},
            {"type": "Input.Text", "id": f"newticket_{j}", "label": "Ticket (only if the project needs one)"}]})
    return out


def timesheet_card(day: date, lines: Sequence, sheet_id: Optional[int], mode: str = "submit",
                   notes: Sequence[str] = (), todo: Sequence[str] = (), skipped: Sequence[str] = (),
                   unclear: Sequence[str] = (), picks: Sequence[tuple] = ()) -> Dict:
    """One block per line: hours and what they did (and the ticket where the project needs one); with picks
    ((value, "Project – Task")), "Add work" rows to choose more work (all of it when there is no plan)."""
    from services.chat_timesheets import MAX_NEW_ROWS, time_off
    body = [text(f"Timesheet for {day:%a %d-%m-%Y}", weight="Bolder", size="Medium")]
    for n in notes:
        body.append(text(n, color="Attention"))
    if todo:
        body.append(text("Still needed: " + "; ".join(todo), color="Attention"))
    if not lines:
        body.append(text("No plan for this day that is not in your timesheet yet. " +
                         ("Choose your work below, or type it in the chat as Project, Task, hours, description."
                          if picks else "Type your work in the chat as Project, Task, hours, description.")))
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
    if picks:
        body.append(text("Other work" if lines else "Your work today", weight="Bolder"))
        body.extend(_add_rows(picks, 2 if lines else MAX_NEW_ROWS))
    body.append(text("Other work? " + ("Pick it above or type" if picks else "Type") +
                     " it in the chat as Project, Task, hours, description.", isSubtle=True, size="Small"))
    data = {"action": "timesheet_submit", "date": day.isoformat(), "n": len(lines)}
    if sheet_id is not None:
        data["sheet"] = sheet_id
    title = "Submit timesheet" if mode == "submit" else "Save as Draft"
    actions = [submit(title, data, "positive")] if lines or picks else []
    if picks:                                  # keep what is filled in and show empty rows for more work
        actions.append(submit("Add more work", dict(data, action="timesheet_more")))
    actions.append(submit("Cancel", {"action": "timesheet_cancel"}, "destructive", inputs=False))
    return card(body, actions)


# ------------------------------------------------------------------ a PM request (person not on the project / task)

def pm_request_card(intro: str, facts: Sequence[tuple], request_id: int, add_title: str = "") -> Dict:
    """intro: the request in words; facts: (title, value); add_title: the button that lets the agent make the
    change ("Add them", "Create task and add"), empty when the agent cannot (then only "I've done it")."""
    body = [text("Request from the operations agent", weight="Bolder", size="Medium"), text(intro),
            {"type": "FactSet", "facts": [{"title": t, "value": v} for t, v in facts if v]}]
    actions = []
    if add_title:
        actions.append(submit(add_title, {"action": "pm_add", "request": request_id}, "positive", inputs=False))
    actions.append(submit("I've done it", {"action": "pm_done", "request": request_id}, inputs=False))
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
                       submit("Cancel", {"action": "project_cancel", "draft": draft_id}, "destructive",
                              inputs=False)])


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
    return card(body, [submit("Create project", {"action": "project_create", "draft": draft_id}, "positive",
                              inputs=False),
                       submit("Change", {"action": "project_edit", "draft": draft_id}, inputs=False),
                       submit("Cancel", {"action": "project_cancel", "draft": draft_id}, "destructive",
                              inputs=False)])


def user_form_card(data: Dict, draft_id: int, roles: Sequence[str], departments: Sequence[str],
                   supervisors: Sequence[tuple], todo: Sequence[str] = ()) -> Dict:
    """A new TaskSprint user as a form. supervisors: (user id, name). What the draft has so far is filled in."""
    by_name = {n.lower(): str(i) for i, n in supervisors}
    sup = by_name.get((data.get("supervisor") or "").lower(), "")
    billable = {True: "yes", False: "no"}.get(data.get("billable"), "no")

    def field(item: Dict) -> Dict:
        return {k: v for k, v in item.items() if v not in (None, "")}

    def cols(*items) -> Dict:
        return {"type": "ColumnSet", "columns": [{"type": "Column", "width": "stretch", "items": [field(i)]}
                                                 for i in items]}

    body = [text("New TaskSprint user", weight="Bolder", size="Medium")]
    if todo:
        body.append(text("Please fix: " + " ".join(todo), color="Attention"))
    body += [
        cols({"type": "Input.Text", "id": "first_name", "label": "First name", "isRequired": True,
              "errorMessage": "Needed", "value": data.get("first_name") or ""},
             {"type": "Input.Text", "id": "last_name", "label": "Last name", "isRequired": True,
              "errorMessage": "Needed", "value": data.get("last_name") or ""}),
        field({"type": "Input.Text", "id": "email", "label": "Office email", "style": "Email", "isRequired": True,
               "errorMessage": "Needed", "placeholder": "name@lstconsultancy.com", "value": data.get("email") or ""}),
        field({"type": "Input.Text", "id": "designation", "label": "Designation", "isRequired": True,
               "errorMessage": "Needed", "placeholder": "e.g. Software Developer",
               "value": data.get("designation") or ""}),
        cols({"type": "Input.ChoiceSet", "id": "role", "label": "TaskSprint role",
              "value": data.get("role") or "Employee", "choices": _choices([(r, r) for r in roles])},
             {"type": "Input.ChoiceSet", "id": "department", "label": "Department (optional)",
              "placeholder": "Choose", "value": data.get("department") or "",
              "choices": _choices([(d, d) for d in departments])}),
        field({"type": "Input.ChoiceSet", "id": "supervisor", "label": "Supervisor (optional)", "style": "filtered",
               "placeholder": "Choose", "value": sup, "choices": _choices([(n, i) for i, n in supervisors])}),
        cols({"type": "Input.ChoiceSet", "id": "type", "label": "Type", "value": data.get("type") or "Employee",
              "choices": _choices([("Employee", "Employee"), ("Contractor", "Contractor")])},
             {"type": "Input.Date", "id": "hiring_date", "label": "Hiring date (optional)",
              "value": data.get("hiring_date") or None},
             {"type": "Input.ChoiceSet", "id": "billable", "label": "Billable", "value": billable,
              "choices": _choices([("No", "no"), ("Yes", "yes")])}),
        field({"type": "Input.Text", "id": "phone", "label": "Phone (optional)", "style": "Tel",
               "value": data.get("phone") or ""}),
    ]
    return card(body, [submit("Check details", {"action": "user_submit", "draft": draft_id}, "positive"),
                       submit("Cancel", {"action": "user_cancel", "draft": draft_id}, "destructive", inputs=False)])


def user_summary_card(facts: Sequence[tuple], notes: Sequence[str], email: str, draft_id: int) -> Dict:
    """The checked new user with Create user / Change / Cancel."""
    body = [text(f"Create {dict(facts).get('Name', 'this user')} in TaskSprint?", weight="Bolder", size="Medium"),
            {"type": "FactSet", "facts": [{"title": t, "value": v} for t, v in facts]}]
    for n in notes:
        body.append(text(n, color="Warning"))
    body.append(text(f"TaskSprint will email an invitation to {email} and put them on Idle and Leave.",
                     isSubtle=True))
    return card(body, [submit("Create user", {"action": "user_create", "draft": draft_id}, "positive", inputs=False),
                       submit("Change", {"action": "user_edit", "draft": draft_id}, inputs=False),
                       submit("Cancel", {"action": "user_cancel", "draft": draft_id}, "destructive", inputs=False)])


# ------------------------------------------------------------------ tables

def table(header: Sequence[str], rows: Sequence[Sequence], numeric: Sequence[int] = ()) -> Dict:
    """An Adaptive Card Table; columns in `numeric` are right-aligned."""
    def cell(value, i, bold=False):
        return {"type": "TableCell", "items": [text(str(value), weight="Bolder" if bold else "Default",
                                                     horizontalAlignment="Right" if i in numeric else "Left")]}
    return {"type": "Table", "gridStyle": "accent", "firstRowAsHeader": True, "showGridLines": True,
            "columns": [{"width": 1} for _ in header],
            "rows": [{"type": "TableRow", "cells": [cell(h, i, True) for i, h in enumerate(header)]}] +
                    [{"type": "TableRow", "cells": [cell(v, i) for i, v in enumerate(r)]} for r in rows]}


def my_tasks_card(projects: Sequence[tuple]) -> Optional[Dict]:
    """'my tasks': Project | Task, one row per task (names exactly as in TaskSprint)."""
    rows = [(p, t) for p, tasks in projects for t in (tasks or ["(no task yet: ask your PM)"])]
    if not rows:
        return None
    body = [text("Your projects and tasks", weight="Bolder", size="Medium"),
            table(["Project", "Task"], rows),
            text("Post your plan as Project - Task - Hours, one line per task, e.g. "
                 f"{rows[0][0]} - {rows[0][1]} - 3h", isSubtle=True, size="Small")]
    return card(body, version=TABLE_VERSION)


_TABLE_LINE = __import__("re").compile(r"^\s*\|.*\|\s*$")
_RULE_LINE = __import__("re").compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def split_table_row(line: str) -> List[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def answer_blocks(answer: str) -> List[tuple]:
    """The AI's text answer as ("text", line) / ("table", header, rows) blocks (markdown tables found)."""
    out, lines, i = [], (answer or "").strip().splitlines(), 0
    while i < len(lines):
        if _TABLE_LINE.match(lines[i]) and i + 1 < len(lines) and _RULE_LINE.match(lines[i + 1]):
            header, rows, i = split_table_row(lines[i]), [], i + 2
            while i < len(lines) and _TABLE_LINE.match(lines[i]):
                rows.append(split_table_row(lines[i]))
                i += 1
            out.append(("table", header, rows))
            continue
        if lines[i].strip():
            out.append(("text", lines[i].strip()))
        i += 1
    return out


def _numeric(header: Sequence[str], rows: Sequence[Sequence[str]]) -> List[int]:
    num = __import__("re").compile(r"^-?[\d.,]+\s*(h|%|hrs?)?$", 2)
    return [i for i in range(len(header)) if rows and all(num.match((r[i] if i < len(r) else "").strip("* "))
                                                        for r in rows)]


SHOW_ROWS = 10                          # a longer table or list shows this many; the rest behind "Show all"
_BULLET = __import__("re").compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*)")


def _folded(first: List[Dict], rest: List[Dict], n: int, key: str) -> List[Dict]:
    """The first items, then the rest hidden behind a Show all / Show less button."""
    if not rest:
        return first
    target = f"more_{key}"
    return first + [
        {"type": "Container", "id": target, "isVisible": False, "items": rest},
        {"type": "ActionSet", "actions": [{"type": "Action.ToggleVisibility", "title": f"Show all {n}",
                                           "targetElements": [target]}]}]


_FACT = __import__("re").compile(r"^([^:|]{1,32}):\s+(\S.*)$")


def _facts(items: List[str]) -> bool:
    """Bullet items that are mostly 'Label: value' (a report's facts)."""
    hits = sum(1 for i in items if _FACT.match(i))
    return len(items) >= 3 and hits >= 0.75 * len(items)


def answer_card(answer: str) -> Optional[Dict]:
    """A PM answer with a table or a long list, as a card: long ones show the first rows and fold the rest away.
    None when a short text is enough."""
    blocks = answer_blocks(answer)
    bullets_run, longest = 0, 0
    for b in blocks:
        bullets_run = bullets_run + 1 if b[0] == "text" and _BULLET.match(b[1]) else 0
        longest = max(longest, bullets_run)
    bullet_items = [_BULLET.match(b[1]).group(1) for b in blocks if b[0] == "text" and _BULLET.match(b[1])]
    has_facts = sum(1 for i in bullet_items if _FACT.match(i)) >= 4
    if (not any(b[0] == "table" for b in blocks) and not has_facts and longest <= SHOW_ROWS + 2
            and len(blocks) <= SHOW_ROWS + 6):
        return None
    body, items, n = [], [], 0

    def flush_items():
        nonlocal items
        if items and _facts(items):                      # "PM: Rutuja", "Status: Inprogress" -> a fact list
            facts, extra = [], []
            for i in items:
                m = _FACT.match(i)
                (facts.append({"title": m.group(1).strip(), "value": m.group(2).strip()}) if m
                 else extra.append(text("• " + i)))
            body.append({"type": "FactSet", "facts": facts})
            body.extend(extra)
            items = []
        if items:
            shown = [text("• " + i) for i in items[:SHOW_ROWS]]
            rest = [text("• " + i) for i in items[SHOW_ROWS:]]
            body.extend(_folded(shown, rest, len(items), f"list{len(body)}"))
            items = []

    plain_lines = []
    for b in blocks:
        if b[0] == "text":
            m = _BULLET.match(b[1])
            if m:
                items.append(m.group(1).replace("**", ""))
                continue
            flush_items()
            plain_lines.append(b[1])
            body.append(text(b[1]))
        else:
            flush_items()
            n += 1
            header, rows = b[1], [r + [""] * (len(b[1]) - len(r)) for r in b[2]][:60]
            rows = [[c.replace("**", "") for c in r[:len(header)]] for r in rows]
            num = _numeric(header, rows)
            if len(rows) <= SHOW_ROWS + 2:
                body.append(table(header, rows, num))
            else:
                body.extend(_folded([table(header, rows[:SHOW_ROWS], num)],
                                    [table(header, rows[SHOW_ROWS:], num)], len(rows), f"table{n}"))
    flush_items()
    # many plain "Name: value" lines (no bullets, no table): show the first ones, fold the rest
    if not any(x.get("type") in ("Table", "Container") for x in body) and len(body) > SHOW_ROWS + 4:
        head, middle, tail = body[:1], body[1:-1], body[-1:]
        body = head + _folded(middle[:SHOW_ROWS], middle[SHOW_ROWS:], len(middle), "lines") + tail
    return card(body, version=TABLE_VERSION)
