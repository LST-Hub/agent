"""
The LST Ops app's menu: role-based buttons for the commands people use most, and an Open TaskSprint button.

- The welcome card (on install) and the **menu** card (send "menu", "help", "commands"; Teams app only) show the
  person's own commands: management, PM (PM of an open project) or team member. A button "types" the command for
  the person (Teams imBack), so it runs exactly as if they had written it.
- Every reply of the app carries three quick-reply buttons for the person's role (Teams shows at most three, above
  the message box; the last one is always Menu, so the full list is one tap away). BOT_SUGGESTIONS=off turns the
  quick replies off. They are not added to reminders sent by the scheduled jobs.
Teams' own "View prompts" list (manifest commandLists) is the same for everyone and is shown when there are no
quick replies.
"""

import html
import os
import re
from typing import Dict, List, Optional, Sequence, Tuple

ROLES = ("employee", "pm", "manager")
MAX_SUGGESTIONS = 3                    # Teams shows only the first three

# (button title, the command it sends)
OWN_WORK = [("My tasks", "my tasks"), ("Fill today's timesheet", "timesheet"),
            ("Fill yesterday's timesheet", "timesheet yesterday"),
            ("My timesheet this week", "my timesheet"), ("My timesheet last week", "my timesheet last week")]
TEAM = [("Team plans today", "team today"), ("Who hasn't posted a plan", "who hasn't posted"),
        ("Pending approvals", "pending approvals on my projects"),
        ("Timesheet gaps last week", "who hasn't filled timesheets last week"),
        ("Idle hours last week", "idle hours last week"), ("Project health", "project health")]
CHANGES = [("New project", "new project"), ("New user", "new user")]
MANAGEMENT = [("Management report", "management report"), ("Portfolio health", "project health"),
              ("Timesheet gaps last week", "who hasn't filled timesheets last week"),
              ("Pending approvals", "pending approvals on all projects"),
              ("Idle hours last week", "idle hours last week"), ("Team plans today", "team today")]

SUGGESTIONS = {"employee": [("My tasks", "my tasks"), ("My timesheet", "my timesheet")],
               "pm": [("Team today", "team today"), ("Pending approvals", "pending approvals on my projects")],
               "manager": [("Management report", "management report"), ("Team today", "team today")]}
MENU_BUTTON = ("Menu", "menu")

PLAN_HINT = "To post today's plan, type one line per task: **Project - Task - Hours** (e.g. Protecta - Testing - 4h)."

_MENU = re.compile(r"^(show (me )?(the )?)?(menu|help|commands|options|what can (you|i) do( here)?|"
                   r"what can i ask|show commands|show menu|start|hi|hii+|hello|hey|hi there|hello there|"
                   r"good (morning|afternoon|evening))( lst( ops)?)?$")


def is_menu_request(text: str) -> bool:
    key = re.sub(r"[^a-z' ]+", " ", (text or "").lower())
    return bool(_MENU.match(" ".join(key.split())))


def suggestions_on() -> bool:
    return (os.getenv("BOT_SUGGESTIONS") or "on").strip().lower() not in ("off", "0", "false", "no")


def sections(role: str, timesheet_on: bool, can_change: bool, can_new_user: bool) -> List[Tuple[str, List]]:
    """[(heading, [(title, command), ...]), ...] for this person."""
    own = [b for b in OWN_WORK if timesheet_on or not b[1].startswith("timesheet")]
    changes = [b for b in CHANGES if (b[1] == "new project" and can_change) or (b[1] == "new user" and can_new_user)]
    if role == "manager":
        out = [("Management", MANAGEMENT), ("Your own work", own)]
    elif role == "pm":
        out = [("Your team and projects", TEAM), ("Your own work", own)]
    else:
        out = [("Your work", own)]
    if changes:
        out.append(("Changes in TaskSprint", changes))
    return out


def suggestions(role: str) -> List[Dict]:
    """The quick-reply buttons for every reply (Teams suggestedActions, imBack)."""
    picks = (SUGGESTIONS.get(role) or SUGGESTIONS["employee"])[:MAX_SUGGESTIONS - 1] + [MENU_BUTTON]
    return [{"type": "imBack", "title": t, "value": v} for t, v in picks]


def _button(title: str, command: str) -> Dict:
    """A card button that sends the command as the person's own message."""
    return {"type": "Action.Submit", "title": title, "data": {"msteams": {"type": "imBack", "value": command}}}


def menu_card(first_name: str, role: str, groups: Sequence[Tuple[str, List]], tasksprint_url: str = "",
              welcome: bool = False) -> Dict:
    from services import teams_cards as tc
    who = {"manager": "management", "pm": "a project manager", "employee": "the team"}.get(role, "the team")
    intro = (f"Hi {first_name}, I am **LST Ops**, the operations agent of LST. Reminders about your day plan, "
             "timesheets and approvals come to this chat. Tap a button or write in your own words."
             if welcome else f"Here is what you can do, {first_name} (as {who}). Tap a button or write in your own words.")
    body = [tc.text(intro), tc.text(PLAN_HINT, isSubtle=True, size="Small")]
    for heading, buttons in groups:
        body.append(tc.text(heading, weight="Bolder", spacing="Medium"))
        body.append({"type": "ActionSet", "actions": [_button(t, c) for t, c in buttons]})
    actions = [{"type": "Action.OpenUrl", "title": "Open TaskSprint", "url": tasksprint_url}] if tasksprint_url else []
    return tc.card(body, actions)


def menu_html(first_name: str, groups: Sequence[Tuple[str, List]], tasksprint_url: str = "",
              welcome: bool = False) -> str:
    """The same as text (chat history, notifications, chats without cards)."""
    lines = [f"<p>Hi {html.escape(first_name)}, I am <b>LST Ops</b>, the operations agent of LST. Reminders about your "
             "day plan, timesheets and approvals come to this chat.</p>" if welcome else
             "<p>Here is what you can send me (or write it in your own words):</p>"]
    for heading, buttons in groups:
        lines.append(f"<p><b>{html.escape(heading)}</b>: " + ", ".join(f"<i>{html.escape(c)}</i>" for _, c in buttons)
                     + "</p>")
    lines.append("<p>To post today's plan, type one line per task: <b>Project - Task - Hours</b>.</p>")
    if tasksprint_url:
        lines.append(f'<p><a href="{html.escape(tasksprint_url)}">Open TaskSprint</a></p>')
    return "".join(lines)


def tasksprint_link() -> str:
    from config.settings import settings
    return (settings.tasksprint_url or "").strip()


def first_name(name: str) -> str:
    return (name or "").split(" ")[0] or "there"


def for_person(name: str, role: str, timesheet_on: bool, can_change: bool, can_new_user: bool,
               welcome: bool = False) -> Tuple[Dict, str]:
    """(card, fallback html) for one person."""
    groups = sections(role, timesheet_on, can_change, can_new_user)
    url = tasksprint_link()
    return (menu_card(first_name(name), role, groups, url, welcome),
            menu_html(first_name(name), groups, url, welcome))
