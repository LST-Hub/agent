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
            "timesheet_cancel": "(cancelled the timesheet)"}.get((value or {}).get("action"), "(pressed a card button)")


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
