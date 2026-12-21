"""
Timesheets filled in through the Agent chat (chat-timesheets, TIMESHEET_CHAT_USERS only).

In the evening the agent sends each person their day's plan (TaskSprint allocations, else the plan they posted in
the Teams allocation chat) as Project - Task - hours, and asks for a
description of each line, written as "Project, Task, description" (the project matters: two projects can have a
task with the same name). The person can also change hours, drop a line or add other work they are on. The agent
shows what it will save; on "yes" the entries are saved in the person's own TaskSprint timesheet through the
TaskSprint API (POST /agent/timesheet, agent account): submitted for approval (TIMESHEET_CHAT_MODE=submit, the
default) or as Draft. A person can also start it themselves by sending "timesheet".
"""

import html
import json
import os
import re
from dataclasses import asdict, dataclass
from datetime import date
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from services.allocation_matching import normalize
from services.chat_context import day_context, plain

MIN_DESCRIPTION = 10          # like the description reminders: shorter is "too short"


@dataclass
class Line:
    project_id: int
    project_name: str
    task_id: int
    task_name: str
    seconds: int = 0                       # 0: hours not given yet (a line the person added)
    description: str = ""
    ticket: str = ""
    needs_ticket: bool = False
    allocation_id: Optional[int] = None


def lines_to_json(lines: Sequence[Line]) -> str:
    return json.dumps([asdict(l) for l in lines])


def lines_from_json(text: str) -> List[Line]:
    return [Line(**l) for l in json.loads(text or "[]")]


def plan_lines(plan: Sequence[Dict], done_task_ids: Sequence[int]) -> Tuple[List[Line], List[str]]:
    """The day's allocations as timesheet lines, leaving out tasks already in the timesheet.
    Returns (lines, "Project - Task" already in the timesheet)."""
    done, lines, skipped, seen = set(done_task_ids), [], [], set()
    for a in plan:
        name = f"{a['projectName']} - {a['taskName']}"
        if a["taskId"] in done:
            if name not in skipped:
                skipped.append(name)
            continue
        if a["taskId"] in seen:             # two allocations on one task: one line, hours added
            line = next(l for l in lines if l.task_id == a["taskId"])
            line.seconds += int(a["seconds"] or 0)
            continue
        seen.add(a["taskId"])
        lines.append(Line(int(a["projectId"]), a["projectName"], int(a["taskId"]), a["taskName"],
                          int(a["seconds"] or 0), needs_ticket=bool(a.get("needsTicket")),
                          allocation_id=a.get("allocationId")))
    return lines, skipped


_REQUEST = re.compile(r"^(please\s+)?((fill|submit|log|do|start|enter|add|update)\s+)?(in\s+)?(my\s+)?(today'?s\s+)?"
                      r"time\s?sheets?(\s+(for\s+)?today)?(\s+please)?[\s.!]*$", re.IGNORECASE)


DEFAULT_DAYS_BACK = 7


def days_back() -> int:
    """How many days back the chat may fill a timesheet (TIMESHEET_CHAT_DAYS_BACK, default 7). Keep it the same as
    TaskSprint's AGENT_TIMESHEET_DAYS_BACK: TaskSprint refuses older days."""
    try:
        return max(0, int(os.getenv("TIMESHEET_CHAT_DAYS_BACK") or DEFAULT_DAYS_BACK))
    except ValueError:
        return DEFAULT_DAYS_BACK


_FILL = re.compile(r"^(please |pls )?((fill|submit|log|do|start|enter|add|update|complete|send)( in| up)? )?"
                   r"(my )?(?P<pre>.*?)time ?sheets?(?P<post>.*?)( please| pls)?$")


def fill_request(text: str, today: date) -> Optional[date]:
    """The day a fill request is for: 'timesheet' / 'fill my timesheet' = today; 'timesheet yesterday',
    'fill Monday's timesheet', 'timesheet for 16 Dec', 'log my timesheet of 16-12' = that day.
    None when it is not a fill request (or the day is not understood)."""
    from services.my_timesheet import period_for
    key = " ".join(re.sub(r"[^a-z0-9/' -]+", " ", (text or "").lower()).replace("-", " - ").split())
    key = key.replace(" - ", "-")
    m = _FILL.match(key)
    if not m:
        return None
    pre = re.sub(r"(\b'?s|'s)$", "", (m.group("pre") or "").strip()).strip()
    post = re.sub(r"^(for|of|on|dated)\b", "", (m.group("post") or "").strip()).strip()
    words = " ".join(w for w in (pre, post) if w).strip()
    if not words or words in ("today", "todays", "for today"):
        return today
    if len(words) > 30:
        return None
    period = period_for(words, today)
    if period is None or period.first != period.last:
        return None
    return period.first


def day_problem(day: date, today: date) -> Optional[str]:
    """Why the chat cannot fill that day (None when it can)."""
    if day > today:
        return "<p>I can only fill days up to today, not future days.</p>"
    limit = days_back()
    if (today - day).days > limit:
        return (f"<p>I can fill your timesheet for up to {limit} days back. For {day:%a %d-%m-%Y}, please fill it "
                "in TaskSprint.</p>")
    return None


def timesheet_request(text: str) -> bool:
    """'timesheet', 'fill my timesheet', 'submit today's timesheet': start (or restart) today's timesheet."""
    return bool(_REQUEST.match(plain(text)))


def _esc(text) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def _hours(seconds: int) -> str:
    return f"{seconds / 3600:g} h" if seconds else "hours?"


def time_off(line: Line) -> str:
    """'leave' (the Leave project: full / half day, early leave), 'idle' (the Idle project or an Idle task) or "".
    Those lines need no description: the person may give one, else the task name is saved."""
    from utils.constants import LEAVE_PROJECT_KEYWORDS
    project = (line.project_name or "").strip().lower()
    if any(kw in project for kw in LEAVE_PROJECT_KEYWORDS):
        return "leave"
    if normalize(line.project_name or "") == "idle" or normalize(line.task_name or "") == "idle":
        return "idle"
    return ""


def description_for(line: Line) -> str:
    """What is saved as the description: the person's words, or for leave / idle the task name."""
    return line.description.strip() or (line.task_name.strip() if time_off(line) else "")


def problems(lines: Sequence[Line]) -> List[str]:
    """What is still needed before the timesheet can be saved."""
    out = []
    for i, l in enumerate(lines, 1):
        name = f"{i}. {l.project_name} - {l.task_name}"
        if not l.seconds:
            out.append(f"{name}: how many hours?")
        if time_off(l):
            pass                                    # leave / idle: any description, or none
        elif not l.description.strip():
            out.append(f"{name}: what did you do? (a short description)")
        elif len(l.description.strip()) < MIN_DESCRIPTION:
            out.append(f"{name}: please write a little more than '{l.description.strip()}'")
        if l.needs_ticket and not l.ticket.strip():
            out.append(f"{name}: this project needs a ticket number")
    return out


def ready(lines: Sequence[Line]) -> bool:
    return bool(lines) and not problems(lines)


def _list_html(lines: Sequence[Line]) -> str:
    items = []
    for l in lines:
        desc = (f" - {_esc(l.description)}" if l.description.strip()
                else " - <i>no description needed</i>" if time_off(l) else " - <i>description needed</i>")
        ticket = f" (ticket {_esc(l.ticket)})" if l.ticket.strip() else ""
        items.append(f"<li><b>{_esc(l.project_name)}</b> - {_esc(l.task_name)} - {_hours(l.seconds)}{ticket}{desc}</li>")
    return "<ol>" + "".join(items) + "</ol>"


def _what(mode: str) -> str:
    return ("submit these to TaskSprint for approval (your PM gets the usual email)" if mode == "submit"
            else "save these as Draft in your TaskSprint timesheet")


def prompt_html(day: date, lines: Sequence[Line], skipped: Sequence[str] = (), unclear: Sequence[str] = ()) -> str:
    """The evening message (or the answer to 'timesheet'). unclear: planned work whose TaskSprint task is not clear."""
    done = (f"<p>Already in your timesheet (left out): {_esc(', '.join(skipped))}.</p>" if skipped else "")
    if unclear:
        done += (f"<p>Also in your plan, but I could not tell the TaskSprint task: {_esc('; '.join(unclear))}. "
                 "Write those as <b>Project, Task, hours, description</b>.</p>")
    if not lines and unclear:
        return (f"<p>Let's fill your timesheet for {day:%a %d-%m-%Y}.</p>" + done +
                "<p>I will show you everything before saving; <b>cancel</b> stops.</p>")
    if not lines:
        return (f"<p>Let's fill your timesheet for {day:%a %d-%m-%Y}. I don't see a plan for that day "
                "that is not in your timesheet yet.</p>" + done +
                "<p>Send your work as <b>Project, Task, hours, description</b> (one line per task), e.g. "
                "<i>Protecta, Testing, 4h, regression of the login module</i>.</p>")
    return (f"<p>Let's fill your timesheet for {day:%a %d-%m-%Y}. Your plan:</p>{_list_html(lines)}{done}"
            "<p>Reply with what you did on each, as <b>Project, Task, description</b> (one line each; or by number: "
            "<i>1. what you did</i>). You can change hours (<i>Testing 4h</i>), drop work you did not do "
            "(<i>remove 2</i>) or add other work the same way (leave: <i>Leave, Full - Day Leave</i>; idle: "
            "<i>Idle, 2h</i>; these need no description). I will show you everything before saving; "
            "<b>cancel</b> stops.</p>")


def summary_html(day: date, lines: Sequence[Line], notes: Sequence[str] = (), mode: str = "submit") -> str:
    head = f"<p>Your timesheet for {day:%a %d-%m-%Y}:</p>" + (_list_html(lines) if lines else "<p>(no lines)</p>")
    note = "".join(f"<p>{_esc(n)}</p>" for n in notes)
    todo = problems(lines)
    if not lines:
        return head + note + "<p>Send your work as <b>Project, Task, hours, description</b>.</p>"
    if todo:
        return head + note + "<p>Still needed:</p><ul>" + "".join(f"<li>{_esc(t)}</li>" for t in todo) + "</ul>"
    return head + note + f"<p>Reply <b>yes</b> to {_what(mode)}, or send changes. <b>cancel</b> drops it.</p>"


def saved_html(day: date, lines: Sequence[Line], mode: str, url: str = "") -> str:
    total = sum(l.seconds for l in lines)
    link = f' <a href="{html.escape(url.rstrip("/") + "/ws/timesheet")}">Open your timesheet</a>' if url else ""
    did = "Submitted for approval" if mode == "submit" else "Saved as Draft (open TaskSprint and press Submit)"
    return (f"<p>✅ {did}: {len(lines)} entr{'y' if len(lines) == 1 else 'ies'}, {_hours(total)} "
            f"on {day:%a %d-%m-%Y}.{link}</p>")


CANCELLED_HTML = "<p>OK, your timesheet was not saved. Send <b>timesheet</b> to start again.</p>"


def refused_html(error: str) -> str:
    reason = str(error).split("Nothing saved:", 1)[-1].strip() if "Nothing saved:" in str(error) else str(error)
    return (f"<p>TaskSprint did not save it: {_esc(reason)}. Nothing was saved. Send the change and reply "
            "<b>yes</b> again, or <b>cancel</b>.</p>")


# ------------------------------------------------------------------ reading the person's reply (AI)

EXTRACT_PROMPT = """You read a person's chat reply about TODAY'S TIMESHEET. You get the numbered TIMESHEET LINES
(project - task - hours - description so far) and their LAST MESSAGE. Return updates:

- For each line the message describes: line = its number. Match by number ("1. ..."), by project and task names, or
  by order when the person writes one description per line in the same order without names.
- description: what the person did, in their own words. Leave out the project, task and hours; do not add, guess or
  improve anything. null when the message gives no description for that line.
- hours: only when the person gives or changes the hours ("4h", "2.5 hours", "30 min" = 0.5); else null.
- ticket: a ticket / issue number they give for that line; else null.
- remove: true when they say they did not work on that line ("remove 2", "didn't do testing").
- Work on a task that is not in the lines: line = 0, project and task as written, with hours and description.
- Leave and idle time are lines too: leave is project "Leave" with task "Full - Day Leave", "Half - Day Leave" or
  "Early Leave / Late Coming"; idle / bench time is project "Idle", task "Idle". They need no description (null
  unless the person gives one).
- project / task: as written for line 0; for numbered lines repeat the line's names.
- about_timesheet: false when the message is not about the timesheet (a question, greetings, a plan for tomorrow,
  something else); then updates = []."""

EXTRACT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["about_timesheet", "updates"],
    "properties": {
        "about_timesheet": {"type": "boolean"},
        "updates": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["line", "project", "task", "hours", "description", "ticket", "remove"],
            "properties": {
                "line": {"type": "integer"}, "project": {"type": "string"}, "task": {"type": "string"},
                "hours": {"type": ["number", "null"]}, "description": {"type": ["string", "null"]},
                "ticket": {"type": ["string", "null"]}, "remove": {"type": "boolean"},
            }}},
    },
}


class OpenAITimesheetExtractor:
    def __init__(self, api_key: str, model: str, client=None):
        if client is None:
            if not api_key:
                raise ValueError("OPENAI_API_KEY must be set to read chat messages")
            from openai import OpenAI
            from services.observability import tracked
            client = tracked(OpenAI(api_key=api_key), "timesheet_reading")
        self.client, self.model = client, model

    def extract(self, text: str, lines: Sequence[Line], context=()) -> Dict:
        numbered = "\n".join(f"{i}. {l.project_name} - {l.task_name} - {_hours(l.seconds)} - "
                             f"{l.description or '(no description yet)'}" for i, l in enumerate(lines, 1))
        earlier = "\n".join(f"{m.sender}: {t}" for m, t in day_context(context, per_message=600, budget=8000))
        prompt = (f"TIMESHEET LINES:\n{numbered or '(none)'}\n\nEARLIER IN THE CHAT TODAY:\n{earlier or '(nothing)'}"
                  f"\n\nLAST MESSAGE:\n{plain(text)[:3000]}")
        response = self.client.chat.completions.create(
            model=self.model, temperature=0,
            messages=[{"role": "system", "content": EXTRACT_PROMPT}, {"role": "user", "content": prompt}],
            response_format={"type": "json_schema",
                             "json_schema": {"name": "timesheet", "strict": True, "schema": EXTRACT_SCHEMA}},
        )
        return json.loads(response.choices[0].message.content or "{}")


def _line_for(lines: Sequence[Line], project: str, task: str) -> Tuple[Optional[int], str]:
    """Index of the line named by project / task, or (None, problem)."""
    t, p = normalize(task or ""), normalize(project or "")
    if not t:
        return None, ""
    same = [i for i, l in enumerate(lines) if normalize(l.task_name) == t]
    if p:
        same = [i for i in same if p in normalize(lines[i].project_name) or normalize(lines[i].project_name) in p]
    if len(same) == 1:
        return same[0], ""
    if len(same) > 1:
        return None, f"'{task}' is in more than one project; write it as Project, Task, description."
    return None, ""


def apply(lines: Sequence[Line], got: Dict,
          find_task: Callable[[str, str], Tuple[Optional[Line], str]]) -> Tuple[List[Line], List[str]]:
    """The AI's updates applied to the lines. find_task(project, task) -> (new line, problem) for added work.
    Returns (lines, notes for the person)."""
    out = [Line(**asdict(l)) for l in lines]
    notes, drop = [], set()
    for u in got.get("updates") or []:
        idx = u.get("line") or 0
        if 1 <= idx <= len(out):
            idx -= 1
        else:
            idx, problem = _line_for(out, u.get("project"), u.get("task"))
            if problem:
                notes.append(problem)
                continue
            if idx is None:
                if u.get("remove"):
                    continue
                new, problem = find_task(u.get("project") or "", u.get("task") or "")
                if new is None:
                    if problem:
                        notes.append(problem)
                    continue
                out.append(new)
                idx = len(out) - 1
        line = out[idx]
        hours = u.get("hours")
        if u.get("remove") or (hours is not None and hours <= 0):
            drop.add(idx)
            continue
        drop.discard(idx)
        if hours is not None:
            line.seconds = int(round(min(float(hours), 24) * 3600))
        if (u.get("description") or "").strip():
            line.description = u["description"].strip()[:2000]
        if (u.get("ticket") or "").strip():
            line.ticket = u["ticket"].strip()[:200]
    return [l for i, l in enumerate(out) if i not in drop], notes


def from_form(lines: Sequence[Line], value: Dict) -> List[Line]:
    """The timesheet card's fields applied to the lines: hours_N (0 or empty removes the line when it was set
    before), desc_N, ticket_N for line N (1-based)."""
    out = []
    for i, l in enumerate(lines, 1):
        line = Line(**asdict(l))
        raw = value.get(f"hours_{i}")
        if raw not in (None, ""):
            try:
                hours = float(str(raw).replace(",", "."))
            except ValueError:
                hours = None
            if hours is not None:
                if hours <= 0:
                    continue                                   # 0 h: work not done, line removed
                line.seconds = int(round(min(hours, 24) * 3600))
        if f"desc_{i}" in value:
            line.description = str(value.get(f"desc_{i}") or "").strip()[:2000]
        if f"ticket_{i}" in value:
            line.ticket = str(value.get(f"ticket_{i}") or "").strip()[:200]
        out.append(line)
    return out


MAX_NEW_ROWS = 3                         # "Add work" rows on the timesheet card


def add_from_form(lines: Sequence[Line], value: Dict, picks: Dict[str, Line]) -> List[Line]:
    """The card's "Add work" rows: pick_N (a picks key "projectId:taskId"), newhours_N, newdesc_N, newticket_N.
    A task already in the list gets the new hours / description; others are added. Unknown picks are ignored."""
    out = [Line(**asdict(l)) for l in lines]
    for j in range(1, MAX_NEW_ROWS + 1):
        key = str(value.get(f"pick_{j}") or "").strip()
        if not key or key not in picks:
            continue
        try:
            hours = float(str(value.get(f"newhours_{j}") or "0").replace(",", "."))
        except ValueError:
            hours = 0
        desc = str(value.get(f"newdesc_{j}") or "").strip()[:2000]
        ticket = str(value.get(f"newticket_{j}") or "").strip()[:200]
        same = next((l for l in out if l.task_id == picks[key].task_id), None)
        line = same or Line(**asdict(picks[key]))
        if hours > 0:
            line.seconds = int(round(min(hours, 24) * 3600))
        if desc:
            line.description = desc
        if ticket:
            line.ticket = ticket
        if same is None:
            out.append(line)
    return out


def entries(lines: Sequence[Line]) -> List[Dict]:
    """The body lines for TaskSprint's /agent/timesheet."""
    out = []
    for l in lines:
        e = {"projectId": l.project_id, "taskId": l.task_id, "duration": int(l.seconds),
             "description": description_for(l)}
        if l.ticket.strip():
            e["ticket"] = l.ticket.strip()
        if l.allocation_id:
            e["resourceAllocationId"] = int(l.allocation_id)
        out.append(e)
    return out
