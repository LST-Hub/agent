"""
What a chat message to the agent is about (anything but a plain "yes" / "no" / "my tasks", which are
matched without AI), so plans go to the plan reader and every other message gets an answer. This AI call
only classifies; answers are fixed text (chat_allocations, pm_commands) or written from facts (chat_reply).

Everyone:
  plan      - states work for today (project / task / hours), or answers the agent's question about it ("2hr")
  request   - wants to be added to a project or task ("add this new task to me", "add me to Archival - X")
  my_tasks  - wants to see their projects / tasks ("which tasks do I have?")
  question  - asks how the agent works or what to do
  greeting  - hello, good morning
  thanks    - thank you, ok thanks
  other     - anything else
Project managers (see pm_commands):
  team_today, not_posted, remind, done, approve, new_project, new_user, remove, project_health, logged_hours, idle_hours,
  missing_timesheet
"""

import json
from dataclasses import dataclass, field
from datetime import date
from typing import List, Optional, Sequence

PM_INTENTS = ("team_today", "not_posted", "remind", "done", "approve", "add_people", "new_project", "new_user", "remove", "project_status",
              "project_health",
              "logged_hours", "idle_hours", "missing_timesheet")
PERIOD_INTENTS = ("logged_hours", "idle_hours", "missing_timesheet")
INTENTS = ("plan", "request", "my_tasks", "question", "greeting", "thanks", "other") + PM_INTENTS
PERIODS = ("today", "yesterday", "this_week", "last_week", "this_month", "last_month")

SYSTEM_PROMPT = """You classify the LAST message an employee sent in a Microsoft Teams chat with the company's operations
agent. The agent saves the employee's work plan for today (project, task, hours) in the project tool TaskSprint after the
employee confirms it, and asks project managers to add people to projects or tasks. Project managers (PMs) can also give
the agent commands about their team. Earlier messages of the chat are given for context only.

intent:
- "plan": the message states the sender's own work for today (a project, task and/or hours, e.g.
  "Archival - Data Validation - 3 h", "Protecta full day"), or answers the agent's question about the plan (the agent
  asked "how many hours?" and the employee wrote "2hr"; the agent asked "which task?" and the employee named one).
- "request": the employee asks to be added to a project or a task, or wants a new task created for them
  (e.g. "add this new task to me", "add me to archival data validation test", "I need access to Protecta").
  This is not a plan, even when it names a project and task. Only when the sender wants THEMSELVES added; asking
  about someone else's tasks, hours or descriptions is logged_hours.
- "my_tasks": wants to see the projects or tasks they WORK ON themselves ("which tasks do I have?", "show my
  tasks"). Projects they MANAGE as PM ("projects where I am PM", "projects I manage", "list my projects as PM") and
  any question about projects, people or hours are NOT my_tasks: use "other".
- "team_today": a PM wants today's plans of their team ("team today", "what is my team working on", "team plans").
- "not_posted": who has not posted today's work PLAN ("who hasn't posted", "pending plans", "who is missing").
  Not about timesheets.
- "missing_timesheet": who has not filled / submitted their TIMESHEET for a period ("who hasn't filled timesheets
  last week", "pending timesheets", "incomplete timesheets this month").
- "idle_hours": idle hours logged by people ("who was idle last week", "idle hours per person", "how many hours was
  Sachin idle last week").
- "remind": remind people to post today's plan ("remind Mayur and Poonam", "remind everyone who hasn't posted",
  "send reminder to pending people").
- "done": a PM says they have made the change the agent asked for ("done", "added him", "I have assigned the task").
- "approve": a PM tells the agent to make the change it asked for ITSELF ("add him", "yes add Sachin", "go ahead",
  "create the task", "approve"). people = the names written, if any. Not "done" (the PM made it).
- "add_people": a PM wants named people put ON a project or a task in TaskSprint ("add Sakshi and Shubham to
  Plaid", "assign Poonam to Testing in Protecta", "put Ravi on the Acme project"), in any wording, without the agent
  having asked. people = the names, project = the project (several: comma separated), task = the task if one is
  named. Not the sender asking for themselves (that is request), not "add him" / "go ahead" (that is approve).
- "new_project": a PM wants a new project created in TaskSprint ("create a new project Acme Portal", "new project
  for client X"). project = the new project's name as written (null if not given).
- "new_user": a PM / manager wants a NEW person (account) created in TaskSprint: a new joiner, employee or user
  ("add a new user", "create an account for our new developer Rohan", "onboard a new employee"). Not putting an
  existing person on a project or task (that is "request" / "approve").
- "remove": a PM wants people taken OFF a project or a task in TaskSprint ("remove Mayur from Protecta", "take
  Poonam off Testing in Protecta", "please clean up the inactive users in Presales"), in any wording. people = the
  names; for inactive / deactivated accounts people = ["inactive"]; for every member people = ["everyone"]. project =
  the project (several projects: their names comma separated), task = the task if one is named.
- "project_status": a PM wants whole PROJECTS deleted, made inactive (deactivate, archive, close) or made active
  again ("delete projects Drew and Daniel", "make Strikenow inactive", "archive the projects listed above",
  "reactivate Drew"), in any wording. task = "delete", "deactivate" or "activate"; project = the project names as
  written, comma separated ("above listed" etc. as written). Not "remove <person> from <project>" (that is remove).
- "project_health": delivery risks / status of projects ("project health", "how is Protecta doing", "any risks").
- "logged_hours": hours logged in timesheets ("hours on Protecta this week", "how many hours did Mayur log last month"),
  and what people did: timesheet descriptions, "what did Rohan do in LST-Training", "summarise his work".
  A short follow-up to an earlier hours / idle / timesheet question ("for sachin", "and Vasanth?") keeps that
  earlier question's intent.
- "question": asks how to post a plan, what the agent does, why something was not saved.
- "greeting": hello, hi, good morning.
- "thanks": thank you, thanks, ok thanks.
- "other": anything else.
Fields (null / empty when not written):
- project, task: the project and task exactly as written (request, project_health, logged_hours).
- people: names written in the message (remind, logged_hours, idle_hours, missing_timesheet), e.g. ["Mayur", "Poonam"].
- everyone_not_posted: true for "remind everyone who hasn't posted" and similar.
- period: for logged_hours, idle_hours and missing_timesheet, one of today, yesterday, this_week, last_week,
  this_month, last_month. For a follow-up that names no period, use the period of the earlier question.
- start_date, end_date (YYYY-MM-DD): only when the message names other dates than those periods, using TODAY:
  "1st week of this month" = the 1st to the 7th of this month; "2nd week of November" = 8th to 14th;
  "1 to 15 Nov" / "between 3 and 10 Nov" = those days; "on 12 Nov" = start and end the same day;
  "first half of the month" = 1st to 15th. Then period is null. Otherwise both null.
  A follow-up that names no dates keeps the dates of the earlier question.
Messages may mix English with Hindi or Marathi."""

SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": list(INTENTS)},
        "project": {"type": ["string", "null"]},
        "task": {"type": ["string", "null"]},
        "people": {"type": "array", "items": {"type": "string"}},
        "everyone_not_posted": {"type": "boolean"},
        "period": {"anyOf": [{"type": "string", "enum": list(PERIODS)}, {"type": "null"}]},
        "start_date": {"type": ["string", "null"]},
        "end_date": {"type": ["string", "null"]},
    },
    "required": ["intent", "project", "task", "people", "everyone_not_posted", "period", "start_date", "end_date"],
    "additionalProperties": False,
}


@dataclass
class Intent:
    intent: str
    project: Optional[str] = None
    task: Optional[str] = None
    people: List[str] = field(default_factory=list)
    everyone_not_posted: bool = False
    period: Optional[str] = None
    start_date: Optional[date] = None      # dates named in the message (instead of a period)
    end_date: Optional[date] = None


def _iso(value) -> Optional[date]:
    try:
        return date.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def build_prompt(text: str, context: Sequence = (), role: str = "employee", today: Optional[date] = None) -> str:
    from services.chat_context import day_context
    lines = [f"{m.sender}: {text}" for m, text in day_context(context, per_message=500)]
    earlier = ("EARLIER MESSAGES (context only):\n" + "\n".join(lines) + "\n\n") if lines else ""
    who = ("SENDER: a project manager (team commands are likely).\n\n" if role in ("pm", "manager")
           else "SENDER: an employee (not a project manager).\n\n")
    when = f"TODAY: {today.isoformat()} ({today:%A})\n" if today else ""
    return f"{when}{who}{earlier}LAST MESSAGE (classify this one):\n{text[:2000]}"


def parse_intent(data: dict) -> Intent:
    intent = data.get("intent") if data.get("intent") in INTENTS else "other"
    first, last = _iso(data.get("start_date")), _iso(data.get("end_date"))
    if first and not last:
        last = first
    if not first or last < first:
        first = last = None
    return Intent(intent,
                  (data.get("project") or "").strip() or None,
                  (data.get("task") or "").strip() or None,
                  [p.strip() for p in (data.get("people") or []) if p and p.strip()],
                  bool(data.get("everyone_not_posted")),
                  None if first else (data.get("period") if data.get("period") in PERIODS else None),
                  first, last)


class OpenAIIntentClassifier:
    def __init__(self, api_key: str, model: str, client=None):
        if client is None:
            if not api_key:
                raise ValueError("OPENAI_API_KEY must be set to read chat messages")
            from openai import OpenAI
            from services.observability import tracked
            client = tracked(OpenAI(api_key=api_key), "intent")
        self.client, self.model = client, model

    def classify(self, text: str, context: Sequence = (), role: str = "employee", today: Optional[date] = None) -> Intent:
        response = self.client.chat.completions.create(
            model=self.model,
            temperature=0,
            messages=[{"role": "system", "content": SYSTEM_PROMPT},
                      {"role": "user", "content": build_prompt(text, context, role, today)}],
            response_format={"type": "json_schema",
                             "json_schema": {"name": "intent", "strict": True, "schema": SCHEMA}},
        )
        return parse_intent(json.loads(response.choices[0].message.content or "{}"))
