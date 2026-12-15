"""
TaskSprint changes a PM asks the agent to make in the Agent chat (the agent account does them through the
TaskSprint API; see services/tasksprint_api.py):

  approve      - the PM replies "add" (or "add Sachin", "go ahead", "create") to the agent's request to put
                 someone on a project or task: the agent adds them / creates the task and tells the person.
  new project  - the PM writes "new project <name>"; the agent asks for the details, matches them with
                 TaskSprint (client, PM, members, project type), shows a summary and creates the project and
                 its tasks after the PM replies yes.

This module holds the wording, the matching and the texts; agents/chat_allocation_agent.py does the calls.
"""

import difflib
import html
import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Sequence, Tuple

from services.allocation_matching import normalize

# ------------------------------------------------------------ approve ("add", "add Sachin", "go ahead")

APPROVE_KEYS = {
    "add", "add him", "add her", "add them", "add it", "add both", "add all", "please add", "pls add", "plz add",
    "yes add", "ok add", "okay add", "yes please add", "yes add him", "yes add her", "yes add them", "ok add him",
    "ok add her", "ok add them", "approve", "approved", "i approve", "yes approve", "go ahead", "yes go ahead",
    "ok go ahead", "create", "create it", "create task", "create the task", "create them", "yes create",
    "ok create", "yes create it", "add and create", "do it", "yes do it", "please do it", "you can add",
    "you can add him", "you can add her", "you can add them", "add him please", "add her please", "add them please",
}
APPROVE_PREFIXES = ("yes please add ", "yes add ", "ok add ", "okay add ", "please add ", "pls add ", "you can add ",
                    "add ", "approve ")
NOT_NAMES = {"him", "her", "them", "it", "both", "all", "please", "pls", "the", "task", "project", "to", "and", "also"}


def approve_intent(text: str) -> Optional[List[str]]:
    """The names a PM's "add ..." reply is about ([] = every open request), or None when it is not one.
    "add me to X" is someone asking for themselves, not an approval."""
    key = normalize(text)
    if not key:
        return None
    if key in APPROVE_KEYS:
        return []
    for prefix in APPROVE_PREFIXES:
        if key.startswith(prefix):
            rest = key[len(prefix):]
            words = rest.split()
            if not words or {"me", "myself", "my"} & set(words) or len(words) > 8:
                return None
            rest = re.split(r"\b(?:to|in|on|into)\b", rest)[0]          # "add sachin to testing" -> sachin
            names = [n.strip() for n in re.split(r",|\band\b|&", rest)]
            names = [" ".join(w for w in n.split() if w not in NOT_NAMES) for n in names]
            return [n for n in names if n]
    return None


def task_from_what(what: str) -> str:
    """The task name in a request's text: "add task 'SOC 2' in X for you" -> "SOC 2"."""
    m = re.search(r"task '(.+?)' in ", what or "")
    return m.group(1) if m else ""


ACCESS_NOTE = ("TaskSprint did not let the agent account change it (its role can only edit projects where it is "
               "the PM). Please do it in TaskSprint yourself and reply <b>done</b>.")


def is_access_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return " 403" in text or " 401" in text or "do not have access" in text or "don't have access" in text


def approve_html(changed: Sequence[tuple], already: Sequence[tuple], failed: Sequence[tuple],
                 dry_run: bool = False) -> str:
    """changed / already: [(person, what)]; failed: [(person, what, reason)]."""
    e = lambda s: html.escape(str(s), quote=False)
    if not changed and not already and not failed:
        return ("<p>There is no open request from me to you that I can do. If you meant someone else, "
                "add them in TaskSprint yourself.</p>")
    text = ""
    if changed:
        head = "(dry run) I would do this in TaskSprint:" if dry_run else \
            "Done in TaskSprint, and I have told them they can send that part of their plan again:"
        text += f"<p>{head}</p><ul>" + "".join(f"<li>{e(p)}: {e(w)}</li>" for p, w in changed) + "</ul>"
    if already:
        text += ("<p>Already done in TaskSprint (I have told them):</p><ul>"
                 + "".join(f"<li>{e(p)}: {e(w)}</li>" for p, w in already) + "</ul>")
    if failed:
        text += ("<p>Not done:</p><ul>"
                 + "".join(f"<li>{e(p)}: {e(w)}. {r}</li>" for p, w, r in failed) + "</ul>")
    return text


def person_added_html(first_name: str, pm_name: str, what: str) -> str:
    e = lambda s: html.escape(str(s), quote=False)
    return (f"<p>Hi {e(first_name)},</p><p>{e(pm_name)} approved your request and I have updated TaskSprint "
            f"({e(what)}). You can now send that part of your plan again.</p>")


# ------------------------------------------------------------ new project

NEW_PROJECT_PREFIXES = ("create a new project", "create new project", "create project", "create a project",
                        "add a new project", "add new project", "add project", "new project", "make a new project",
                        "make new project", "set up a new project", "setup new project", "set up new project",
                        "open a new project", "please create a new project", "please create project",
                        "please create new project", "pls create project", "pls create new project")
CANCEL_WORDS = {"cancel", "cancel it", "stop", "forget it", "drop it", "cancel project", "cancel the project",
                "no cancel", "dont create", "don t create", "do not create"}
REQUIRED = ("name", "client", "pm", "billable", "project_type", "start_date", "members", "tasks")
LABELS = {"name": "Project name", "client": "Client", "pm": "Project manager", "billable": "Billable (yes / no)",
          "project_type": "Project type", "start_date": "Start date", "end_date": "Estimated end date",
          "estimate_hours": "Estimate (hours)", "members": "Members", "tasks": "Tasks",
          "description": "Description"}


def new_project_name(text: str) -> Optional[str]:
    """The project name in "new project Acme Portal" ("" when no name is given), None when it is not one."""
    key = normalize(text)
    raw = (text or "").strip()
    for prefix in sorted(NEW_PROJECT_PREFIXES, key=len, reverse=True):
        if key == prefix or key.startswith(prefix + " "):
            # keep the name as written: drop as many words from the original text as the prefix has
            words = raw.split()
            name = " ".join(words[len(prefix.split()):]).strip(" :-\"'")
            name = re.sub(r"^(?:(?:with\s+(?:the\s+)?)?name(?:d)?|called|as|for|titled)\s*[:\-]?\s+", "", name,
                          flags=re.I).strip(" :-\"'")
            return name
    return None


_REMOVE = re.compile(r"^\s*(?:(?:please|pls|plz|kindly|can\s+you|could\s+you|would\s+you|will\s+you|i\s+want\s+you\s+to|i\s+need\s+you\s+to|i\s+would\s+like\s+you\s+to|you\s+can|go\s+ahead\s+and|just|now|also|ok|okay)\s+)*(?:remove|unassign|take\s+off|drop)\s+(?P<people>.+?)\s+from\s+"
                     r"(?:the\s+)?(?P<target>.+?)\s*[.!?]*\s*$", re.IGNORECASE)


# "remove the inactive users present in Presales", "remove inactive members of LST Training project"
_REMOVE_IN = re.compile(r"^\s*(?:(?:please|pls|plz|kindly|can\s+you|could\s+you|would\s+you|will\s+you|i\s+want\s+you\s+to|i\s+need\s+you\s+to|i\s+would\s+like\s+you\s+to|you\s+can|go\s+ahead\s+and|just|now|also|ok|okay)\s+)*(?:remove|unassign|drop|clean\s*up)\s+(?P<people>.+?)\s+"
                        r"(?:(?:who\s+are|that\s+are|which\s+are|present|still)\s+)?(?:in|on|of|inside)\s+"
                        r"(?:the\s+)?(?P<target>.+?)\s*[.!?]*\s*$", re.IGNORECASE)


def _drop_project_word(target: str) -> str:
    """'Presales project', 'LST NetSuite ... proojject' (typo), 'project Presales' -> the name alone."""
    words = target.split()
    if len(words) > 1 and difflib.SequenceMatcher(None, words[-1].lower(), "project").ratio() >= 0.75:
        words = words[:-1]
    if len(words) > 1 and words[0].lower() == "project":
        words = words[1:]
    return " ".join(words)


_TAKE_OFF = re.compile(r"^\s*(?:(?:please|pls|plz|kindly|can\s+you|could\s+you|would\s+you|will\s+you|i\s+want\s+you\s+to|i\s+need\s+you\s+to|i\s+would\s+like\s+you\s+to|you\s+can|go\s+ahead\s+and|just|now|also|ok|okay)\s+)*take\s+(?P<people>.+?)\s+off\s+(?:from\s+)?(?:the\s+)?(?P<target>.+?)"
                       r"\s*[.!]*\s*$", re.IGNORECASE)


def is_inactive_group(name: str) -> bool:
    """'inactive', 'all the inactive resources', 'inactive members' ... in a remove command."""
    words = [w for w in normalize(name).split() if w not in {"all", "the", "of", "those"}]
    return bool(words) and words[0] == "inactive" and all(
        w in {"inactive", "resources", "resource", "members", "member", "people", "users", "accounts", "employees"}
        for w in words)


def remove_intent(text: str) -> Optional[Tuple[List[str], str, str]]:
    """'remove Mayur from Protecta', 'remove Mayur and Poonam from Protecta - Testing', 'remove Mayur from task
    Testing in Protecta' -> (people, project, task or ""). None when the message is not one."""
    clean = strip_greeting(re.sub(r"<[^>]+>", " ", text or ""))
    m = _REMOVE.match(clean) or _TAKE_OFF.match(clean)
    if not m:
        m = _REMOVE_IN.match(clean)
        if not m or not is_inactive_group(m.group("people")):     # "in" only for the inactive people
            return None
    people = [p.strip(" ,") for p in re.split(r",|\band\b|&", m.group("people")) if p.strip(" ,")]
    target = m.group("target").strip(" \"'")
    task = ""
    t = re.match(r"^task\s+(?P<task>.+?)\s+(?:in|of|on)\s+(?:the\s+)?(?:project\s+)?(?P<project>.+)$", target, re.I)
    if t:
        task, target = t.group("task"), t.group("project")
    elif " - " in target:
        target, task = [x.strip() for x in target.split(" - ", 1)]
    target = re.sub(r"^project\s+|\s+project$", "", target, flags=re.I).strip(" \"'")  # a typo: see _drop_project_word
    return (people, target, task.strip(" \"'")) if people and target else None


PROJECT_GROUP_KEYS = {"above", "listed", "abovelisted", "these", "those", "all", "every", "each", "them",
                      "mentioned", "said", "same"}
PROJECT_GROUP_WORDS = PROJECT_GROUP_KEYS | {"the", "my", "of", "projects", "project", "from", "in", "on", "your",
                                           "his", "her", "their", "our"}


def is_project_group(target: str) -> bool:
    """'the above listed projects', 'all my projects', 'these projects', 'them', 'every project' (not a name)."""
    words = normalize(target).replace("-", " ").split()
    return bool(words) and all(w in PROJECT_GROUP_WORDS for w in words) and any(w in PROJECT_GROUP_KEYS
                                                                               for w in words)


def remove_intents(text: str) -> List[Tuple[List[str], str, str]]:
    """Every remove command in a message: one per line (or per ';'), e.g. a pasted list of
    'remove A, B from Project' lines. Empty when no line is one."""
    clean = re.sub(r"<br\s*/?>|</p>|</div>", "\n", text or "", flags=re.I)
    clean = re.sub(r"<[^>]+>", " ", clean)
    out = []
    for line in re.split(r"[\r\n;]+", clean):
        line = line.strip(" ,.-\t")
        if line:
            got = remove_intent(line)
            if got is not None:
                out.append(got)
    return out


EVERYONE_WORDS = {"everyone", "everybody", "all", "the", "of", "them", "members", "member", "users", "user", "people",
                  "resources", "resource", "employees", "team", "whole", "entire", "its", "their", "current",
                  "existing", "assigned", "accounts"}


def is_everyone_group(name: str) -> bool:
    """'everyone', 'all members', 'all the users', 'the whole team' in a remove command (every member but the PM)."""
    words = normalize(name).split()
    return bool(words) and all(w in EVERYONE_WORDS for w in words) and any(
        w in {"everyone", "everybody", "all", "whole", "entire"} for w in words)


_POLITE = (r"(?:(?:please|pls|plz|kindly|can\s+you|could\s+you|would\s+you|will\s+you|i\s+want\s+you\s+to|"
           r"i\s+need\s+you\s+to|i\s+would\s+like\s+you\s+to|you\s+can|go\s+ahead\s+and|just|now|also|ok|okay)\s+)*")
_PROJECT_VERB = re.compile(
    r"^\s*" + _POLITE + r"(?P<verb>permanently\s+delete|delete|deactivate|inactivate|in-activate|archive|"
    r"reactivate|re-activate|activate|restore|remove|drop)\s+(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)
_PROJECT_STATE = re.compile(
    r"^\s*" + _POLITE + r"(?:make|mark|set|turn|change)\s+(?P<rest>.+?)\s+(?:as\s+|to\s+)?"
    r"(?P<state>inactive|in-active|in\s+active|active)\s*[.!?]*\s*$", re.IGNORECASE | re.DOTALL)
PROJECT_ACTIONS = {"permanently delete": "delete", "delete": "delete", "remove": "delete", "drop": "delete",
                   "deactivate": "deactivate", "inactivate": "deactivate", "in-activate": "deactivate",
                   "archive": "deactivate", "reactivate": "activate", "re-activate": "activate",
                   "activate": "activate", "restore": "activate"}


def _project_targets(rest: str) -> List[str]:
    """'projects A, B and C' / 'the following projects:\nA\nB' -> ['A', 'B and C'] (', ' / ';' / lines; ' and '
    is split later only when every part is a project, as names may contain 'and')."""
    rest = re.sub(r"^(?:the\s+)?(?:following\s+)?(?:projects?\b\s*(?:named|called)?\s*:?)", "", rest.strip(),
                  flags=re.I)
    rest = re.sub(r"\s+projects?\s*[.!?]*\s*$", "", rest, flags=re.I)
    out = []
    for part in re.split(r"[\r\n;,]+", rest):
        part = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", part).strip(" .!?\t\"'")
        if part:
            out.append(part)
    return out


def project_action_intent(text: str) -> Optional[Tuple[str, List[str]]]:
    """A PM changing whole projects: 'delete projects A, B', 'deactivate A', 'make A and B inactive', 'archive the
    above listed projects', 'reactivate A' -> (delete | deactivate | activate, [targets as written]).
    None when it is not one; 'remove Mayur from A' (people) is never one."""
    clean = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", text or "", flags=re.I)
    clean = re.sub(r"<[^>]+>", " ", clean).strip()
    if not clean or re.search(r"\s(?:from|off)\s", clean, re.I):
        return None
    m = _PROJECT_STATE.match(clean)
    if m:
        state = re.sub(r"\s+", "", m.group("state").lower()).replace("-", "")
        targets = _project_targets(m.group("rest"))
        return ("activate" if state == "active" else "deactivate", targets) if targets else None
    m = _PROJECT_VERB.match(clean)
    if not m:
        return None
    verb = re.sub(r"\s+", " ", m.group("verb").lower())
    rest = m.group("rest")
    # "remove / drop / restore ..." are about projects only when the word "project" follows
    if verb in ("remove", "drop", "restore") and not re.match(r"^(?:the\s+)?(?:following\s+)?projects?\b", rest, re.I):
        return None
    if verb in ("delete", "permanently delete") and re.match(r"^(?:the\s+)?(?:draft|form|message|it|this)\b", rest, re.I):
        return None
    targets = _project_targets(rest)
    return (PROJECT_ACTIONS[verb], targets) if targets else None


# ------------------------------------------------------------ add people to a project / task (PM, after yes)

_GREETING = re.compile(r"^\s*(?:(?:hi|hii+|hello|hey|dear|good\s+(?:morning|afternoon|evening))\b[\s,!.]*"
                       r"(?:agent|team|there|ops)?[\s,!.:-]*)+", re.IGNORECASE)
_ADD = re.compile(r"^\s*" + _POLITE + r"(?:add|assign|put|include|allocate)\s+(?P<people>.+?)\s+"
                  r"(?:to|into|in|on|onto|as\s+(?:a\s+)?members?\s+(?:of|in|on))\s+(?:the\s+)?(?P<target>.+?)"
                  r"\s*[.!?]*\s*$", re.IGNORECASE)
_TASKSPRINT_TAIL = re.compile(r"\s+(?:in|on|at)\s+(?:the\s+)?(?:task\s*sprint|ts|pm\s+tool)\s*$", re.IGNORECASE)
NOT_PEOPLE_START = ("task", "a task", "new task", "the task", "tasks", "new", "a new", "this", "these", "that", "it",
                    "him", "her", "them", "both", "all", "everyone", "hours", "a description", "description")


def strip_greeting(text: str) -> str:
    """'Hi please add ...', 'Hello Agent, remove ...' -> the command alone."""
    return _GREETING.sub("", text or "", count=1).strip()


def add_intent(text: str) -> Optional[Tuple[List[str], str, str]]:
    """'add Sakshi and Shubham to Plaid Project', 'please add Mayur to Protecta - Testing', 'assign Poonam to task
    Testing in Protecta', 'put Ravi on Protecta in TaskSprint' -> (people, project, task or ""). None when it is
    not one: 'add me to X' (asking for themselves), 'add task X to Y', 'add him' (a reply to the agent)."""
    clean = strip_greeting(re.sub(r"<[^>]+>", " ", text or ""))
    m = _ADD.match(clean)
    if not m:
        return None
    raw = m.group("people").strip(" ,")
    low = normalize(raw)
    if not low or any(low == w or low.startswith(w + " ") for w in NOT_PEOPLE_START):
        return None
    words = low.split()
    if {"me", "myself", "my", "i"} & set(words) or len(words) > 16 or re.search(r"\d", raw):
        return None
    people = [p.strip(" ,") for p in re.split(r",|\band\b|&", raw) if p.strip(" ,")]
    target = _TASKSPRINT_TAIL.sub("", m.group("target").strip(" \"'")).strip(" \"'.")
    if not target or normalize(target) in {"it", "them", "this", "that", "task sprint", "tasksprint"}:
        return None
    task = ""
    t = re.match(r"^task\s+(?P<task>.+?)\s+(?:in|of|on)\s+(?:the\s+)?(?:project\s+)?(?P<project>.+)$", target, re.I)
    if t:
        task, target = t.group("task"), t.group("project")
    elif " - " in target:
        target, task = [x.strip() for x in target.split(" - ", 1)]
    target = re.sub(r"^project\s+", "", target, flags=re.I).strip(" \"'")
    return (people, target, task.strip(" \"'")) if people and target else None


def add_intents(text: str) -> List[Tuple[List[str], str, str]]:
    """Every add command in a message, one per line (or ';')."""
    clean = re.sub(r"<br\s*/?>|</p>|</div>", "\n", text or "", flags=re.I)
    clean = re.sub(r"<[^>]+>", " ", clean)
    out = []
    for line in re.split(r"[\r\n;]+", clean):
        line = line.strip(" ,.-\t")
        if line:
            got = add_intent(line)
            if got is not None:
                out.append(got)
    return out


# ------------------------------------------------------------ the AI's action -> the exact command text

def _one_line(value) -> str:
    return re.sub(r"[\r\n;]+", " ", str(value or "")).strip()


def _names(people) -> str:
    out = []
    for n in people or []:
        n = _one_line(n)
        if not n:
            continue
        low = normalize(n)
        out.append("all inactive" if low in ("inactive", "inactive users", "inactive people", "deactivated")
                   else "everyone" if low in ("everyone", "all", "all members") else n)
    return ", ".join(out)


def command_lines(verb: str, items) -> str:
    """The AI's add_people / remove_people items as the command lines add_intents / remove_intents read:
    'add A, B to Project - Task' / 'remove A from Project'."""
    joiner = " to " if verb == "add" else " from "
    lines = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        people, project, task = _names(it.get("people")), _one_line(it.get("project")), _one_line(it.get("task"))
        if people and project:
            lines.append(f"{verb} {people}{joiner}{project}" + (f" - {task}" if task else ""))
    return "\n".join(lines)


def project_command(action: str, projects) -> str:
    """'deactivate projects A, B' for project_action_intent."""
    verb = {"deactivate": "deactivate", "activate": "activate", "delete": "delete"}.get(action or "", "deactivate")
    names = [_one_line(p) for p in projects or [] if _one_line(p)]
    return f"{verb} projects {', '.join(names)}" if names else ""


def fixed_reply_intent(text: str):
    """A PM's exact short reply that needs no AI: 'add', 'add him', 'add Poonam' (to the agent's request) or 'done'.
    None for anything else, e.g. 'add Sakshi to Plaid'."""
    from services.chat_intent import Intent
    from services import pm_commands as pmc
    key = normalize(text)
    if key in pmc.DONE_WORDS:
        return Intent("done")
    words = set(key.split())
    if key.startswith("approve") and key not in APPROVE_KEYS:
        return None                      # "approve all pending", "approve Mayur's hours": timesheets, for the AI
    if words & {"timesheet", "timesheets", "hours", "pending", "entries", "entry", "week", "today", "yesterday",
                "client", "clients", "project", "projects", "task", "tasks", "user", "users", "employee", "account",
                "new", "team", "everyone", "from"} or "@" in (text or ""):
        return None
    if add_intent(text) is None:
        names = approve_intent(text)
        if names is not None:
            return Intent("approve", people=names)
    return None


CHANGE_YES_WORDS = {"yes", "y", "yes please", "yes do it", "do it", "confirm", "confirmed", "yes confirm", "go ahead",
                    "yes go ahead", "yes remove", "yes remove them", "yes deactivate", "yes make inactive",
                    "yes make them inactive", "yes make active", "yes add", "yes add them", "haan", "han", "ho"}


def is_change_yes(text: str) -> bool:
    """A clear yes to a TaskSprint change (not 'ok', 'correct' or a thumbs-up, which also mean 'got it')."""
    return normalize(text) in CHANGE_YES_WORDS


_UNDO = re.compile(r"^\s*(?:please\s+|pls\s+|plz\s+|kindly\s+|can\s+you\s+|oops\s*,?\s*)*(?:undo|revert|roll\s*back|"
                   r"reverse)(?:\s+(?:it|that|this|the\s+last\s+change|last\s+change|my\s+last\s+change|the\s+change|"
                   r"the\s+changes|changes|the\s+removal|that\s+removal|what\s+you\s+did|what\s+you\s+just\s+did|"
                   r"the\s+last\s+one|last\s+one))?\s*[.!]*\s*$", re.IGNORECASE)


def is_undo(text: str) -> bool:
    """'undo', 'please undo that', 'revert the last change', 'rollback'."""
    clean = re.sub(r"<[^>]+>", " ", text or "")
    return bool(_UNDO.match(clean))


def is_cancel(text: str) -> bool:
    return normalize(text) in CANCEL_WORDS


def form_html(name: str, pm_name: str, types: Sequence[str]) -> str:
    """Ask the PM for the details of a new project."""
    e = lambda s: html.escape(str(s), quote=False)
    title = f" <b>{e(name)}</b>" if name else ""
    return (f"<p>OK, let's create the new project{title} in TaskSprint. Copy this, fill it in and send it back "
            "(in your own words is fine too):</p>"
            f"<p>Project name: {e(name)}<br>Client: <br>Project manager: {e(pm_name)}<br>Billable: yes / no<br>"
            f"Project type: ({e(', '.join(types))})<br>Start date: <br>Estimated end date: <br>"
            "Estimate (hours): <br>Members: (names, comma separated)<br>"
            "Tasks, one per line with who works on it:<br>&nbsp;&nbsp;Development - Mayur, Poonam<br>"
            "&nbsp;&nbsp;Testing - Poonam<br>&nbsp;&nbsp;Meetings - all<br>"
            "Description: </p><p>Send <b>cancel</b> to stop.</p>")


EXTRACT_PROMPT = """A project manager is describing a NEW project to create in the project tool TaskSprint, in a chat
with the company's operations agent. You get the details collected so far and the PM's LAST message. Return the fields
the LAST message gives (as written; null / empty when it does not give them). The message may be a filled-in form
("Client: Acme"), free text, or a change ("make it billable", "add Rohan too", "end date 31 March").
- name, client, pm, project_type, description: text as written.
- billable: true / false, null when not said.
- start_date, end_date: YYYY-MM-DD, using TODAY for words like "today", "next Monday", "end of March".
- estimate_hours: number of hours (convert days at 8 h a day), null when not given.
- members: people's names as written. members_mode: "replace" when the message gives the list, "add" when it adds
  ("add Rohan too"), "remove" when it removes names, "none" otherwise.
- tasks: each task with the people who work on it, as written ("Development - Mayur, Poonam" -> name Development,
  people [Mayur, Poonam]; "all" / "everyone" -> people ["all"]; no people named -> people []).
  tasks_mode: "replace" when the message gives the task list, "add" when it adds tasks or adds people to a task
  ("put Rohan on Testing too"), "update" when it sets who is on named tasks ("only Mayur on Development"),
  "remove" when it removes tasks, "none" otherwise.
- about_project: false when the message is not about this new project at all (another question or command).
  Questions about EXISTING projects, people, hours or allocations ("how is everyone working on X", "all the resources
  on Y", "hours of Z this week", "who is on X") are NOT details of the new project: about_project false.
Messages may mix English with Hindi or Marathi."""

QUESTION_WORDS = {"who", "whom", "whose", "what", "which", "how", "when", "where", "why", "show", "list", "give",
                  "tell", "get", "find", "check", "is", "are", "does", "do", "did", "can", "could", "will", "hours",
                  "idle", "kon", "kaun", "kya", "kitne", "kitna"}
_QUESTION_START = re.compile(r"^(all|every)\s+(the\s+)?(resources?|people|members|employees|team)\b|^everyone\b",
                             re.IGNORECASE)


def is_question(text: str) -> bool:
    """A question or a lookup ("how is everyone working on X", "all the resources on Y") rather than details
    for a new-project form ("Client: Acme", "add Rohan", "billable")."""
    raw = re.sub(r"<[^>]+>", " ", text or "").strip()
    if not raw or ":" in raw:            # "Client: Acme": form answers
        return False
    if "?" in raw or _QUESTION_START.search(raw):
        return True
    first = re.split(r"\W+", raw.lower(), maxsplit=1)[0]
    return first in QUESTION_WORDS


EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "about_project": {"type": "boolean"},
        "name": {"type": ["string", "null"]}, "client": {"type": ["string", "null"]},
        "pm": {"type": ["string", "null"]}, "billable": {"type": ["boolean", "null"]},
        "project_type": {"type": ["string", "null"]}, "start_date": {"type": ["string", "null"]},
        "end_date": {"type": ["string", "null"]}, "estimate_hours": {"type": ["number", "null"]},
        "description": {"type": ["string", "null"]},
        "members": {"type": "array", "items": {"type": "string"}},
        "members_mode": {"type": "string", "enum": ["replace", "add", "remove", "none"]},
        "tasks": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "people"],
            "properties": {"name": {"type": "string"}, "people": {"type": "array", "items": {"type": "string"}}}}},
        "tasks_mode": {"type": "string", "enum": ["replace", "add", "update", "remove", "none"]},
    },
    "required": ["about_project", "name", "client", "pm", "billable", "project_type", "start_date", "end_date",
                 "estimate_hours", "description", "members", "members_mode", "tasks", "tasks_mode"],
    "additionalProperties": False,
}


class OpenAIProjectExtractor:
    def __init__(self, api_key: str, model: str, client=None):
        if client is None:
            if not api_key:
                raise ValueError("OPENAI_API_KEY must be set to read chat messages")
            from openai import OpenAI
            from services.observability import tracked
            client = tracked(OpenAI(api_key=api_key), "new_project")
        self.client, self.model = client, model

    def extract(self, text: str, draft: Dict, today: date) -> Dict:
        prompt = (f"TODAY: {today.isoformat()} ({today:%A})\nCOLLECTED SO FAR: {json.dumps(draft)}\n\n"
                  f"LAST MESSAGE:\n{text[:3000]}")
        response = self.client.chat.completions.create(
            model=self.model, temperature=0,
            messages=[{"role": "system", "content": EXTRACT_PROMPT}, {"role": "user", "content": prompt}],
            response_format={"type": "json_schema",
                             "json_schema": {"name": "project", "strict": True, "schema": EXTRACT_SCHEMA}},
        )
        return json.loads(response.choices[0].message.content or "{}")


def _merge_list(old: List[str], new: List[str], mode: str) -> List[str]:
    new = [n.strip() for n in new or [] if n and n.strip()]
    if mode == "replace" and new:
        out = new
    elif mode == "add":
        out = list(old) + new
    elif mode == "remove":
        drop = {normalize(n) for n in new}
        out = [o for o in old if normalize(o) not in drop]
    else:
        out = list(old)
    seen, result = set(), []
    for n in out:
        if normalize(n) not in seen:
            seen.add(normalize(n))
            result.append(n)
    return result


def merge(draft: Dict, extracted: Dict) -> Dict:
    """The draft with what the last message gave (fields it did not give are kept)."""
    out = dict(draft)
    for key in ("name", "client", "pm", "project_type", "start_date", "end_date", "description"):
        value = extracted.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()
    if extracted.get("billable") is not None:
        out["billable"] = bool(extracted["billable"])
    if extracted.get("estimate_hours") is not None:
        out["estimate_hours"] = float(extracted["estimate_hours"])
    mode = extracted.get("members_mode") or ("replace" if extracted.get("members") else "none")
    out["members"] = _merge_list(out.get("members") or [], extracted.get("members") or [], mode)
    mode = extracted.get("tasks_mode") or ("replace" if extracted.get("tasks") else "none")
    out["tasks"] = merge_tasks(out.get("tasks") or [], extracted.get("tasks") or [], mode)
    return out


def _task(t) -> Dict:
    """A task as {name, people}; plain names are tasks nobody is on yet."""
    if isinstance(t, str):
        return {"name": t.strip(), "people": []}
    return {"name": (t.get("name") or "").strip(), "people": [p.strip() for p in t.get("people") or [] if p.strip()]}


def merge_tasks(old: List, new: List, mode: str) -> List[Dict]:
    old = [_task(t) for t in old if _task(t)["name"]]
    new = [_task(t) for t in new if _task(t)["name"]]
    if mode == "replace" and new:
        out = []
    elif mode in ("add", "update", "remove"):
        out = [dict(t) for t in old]
    else:
        return old
    by = {normalize(t["name"]): t for t in out}
    for t in new:
        key = normalize(t["name"])
        if mode == "remove":
            out = [o for o in out if normalize(o["name"]) != key]
            by.pop(key, None)
        elif key in by:
            have = by[key]
            have["people"] = (_merge_list(have["people"], t["people"], "add") if mode == "add"
                              else (t["people"] or have["people"]))
        else:
            out.append(t)
            by[key] = t
    return out


def _iso(value) -> Optional[date]:
    try:
        return date.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def pick(query: str, options: Sequence[Dict], what: str):
    """One {id, name} for a name as written; ValueError with the close names otherwise."""
    q = normalize(query)
    if not q:
        raise ValueError(f"{what}: not given.")
    exact = [o for o in options if normalize(o["name"]) == q]
    if len(exact) == 1:
        return exact[0]
    part = exact or [o for o in options if q in normalize(o["name"]) or normalize(o["name"]) in q]
    if len(part) == 1:
        return part[0]
    if part:
        raise ValueError(f"{what} '{query}' could be: {', '.join(sorted(o['name'] for o in part)[:8])}.")
    close = difflib.get_close_matches(q, [normalize(o["name"]) for o in options], n=3, cutoff=0.6)
    names = [o["name"] for o in options if normalize(o["name"]) in close]
    hint = f" Closest: {', '.join(names)}." if names else ""
    raise ValueError(f"No active {what.lower()} '{query}' in TaskSprint.{hint}")


EVERYONE = {"all", "everyone", "everybody", "all members", "team", "whole team"}


@dataclass
class Resolved:
    """A draft matched with TaskSprint: ids to create it with, and what is still missing or wrong."""
    name: str = ""
    client: Optional[Dict] = None
    pm: Optional[object] = None
    billable: Optional[bool] = None
    project_type: Optional[Dict] = None
    start: Optional[date] = None
    end: Optional[date] = None
    estimate_hours: float = 0
    members: List[object] = field(default_factory=list)
    tasks: List[str] = field(default_factory=list)
    task_people: Dict[str, List[object]] = field(default_factory=dict)    # task name -> people on it
    description: str = ""
    status: Optional[Dict] = None
    missing: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return not self.missing and not self.problems


def resolve(draft: Dict, clients: Sequence[Dict], users: Sequence, types: Sequence[Dict],
            statuses: Sequence[Dict], projects: Sequence[Dict], today: date) -> Resolved:
    from mcp_server.tools import resolve_person
    tasks = [_task(t) for t in draft.get("tasks") or [] if _task(t)["name"]]
    r = Resolved(name=(draft.get("name") or "").strip(), billable=draft.get("billable"),
                 tasks=[t["name"] for t in tasks], description=draft.get("description") or "",
                 estimate_hours=float(draft.get("estimate_hours") or 0))
    for key in REQUIRED:
        value = draft.get(key)
        if value is None or value == "" or value == []:
            r.missing.append(LABELS[key])
    if r.name:
        same = [p for p in projects if normalize(p["name"]) == normalize(r.name)]
        if same:
            r.problems.append(f"A project named '{same[0]['name']}' already exists in TaskSprint"
                              f"{'' if same[0].get('active') else ' (inactive)'}; use another name.")
    for key, options, label in (("client", clients, "Client"), ("project_type", types, "Project type")):
        if draft.get(key):
            try:
                setattr(r, key, pick(draft[key], options, label))
            except ValueError as exc:
                r.problems.append(str(exc))
    if draft.get("pm"):
        try:
            r.pm = resolve_person(draft["pm"], list(users))
        except ValueError as exc:
            r.problems.append(f"Project manager: {exc}")
    for name in draft.get("members") or []:
        try:
            u = resolve_person(name, list(users))
            if u.id not in {m.id for m in r.members}:
                r.members.append(u)
        except ValueError as exc:
            r.problems.append(f"Member: {exc}")
    for t in tasks:                     # who works on each task; they become members too
        on = []
        for name in t["people"]:
            if normalize(name) in EVERYONE:
                on += [m for m in r.members if m not in on]
                continue
            try:
                u = resolve_person(name, list(users))
            except ValueError as exc:
                r.problems.append(f"Task {t['name']}: {exc}")
                continue
            if u not in on:
                on.append(u)
            if u.id not in {m.id for m in r.members}:
                r.members.append(u)
        r.task_people[t["name"]] = on
    unassigned = [t["name"] for t in tasks if not t["people"]]
    if unassigned:
        r.missing.append("who works on " + ", ".join(unassigned) + " (e.g. Development - Mayur, Poonam, or all)")
    r.start, r.end = _iso(draft.get("start_date")), _iso(draft.get("end_date"))
    if draft.get("start_date") and r.start is None:
        r.problems.append(f"Start date '{draft['start_date']}' is not a date.")
    if r.start and r.end and r.end < r.start:
        r.problems.append("The end date is before the start date.")
    wanted = "Inprogress" if (r.start is None or r.start <= today) else "Not Started"
    by_name = {normalize(s["name"]): s for s in statuses}
    r.status = by_name.get(normalize(wanted)) or (statuses[0] if statuses else None)
    if r.status is None:
        r.problems.append("TaskSprint has no active status.")
    return r


def summary_html(r: Resolved) -> str:
    e = lambda s: html.escape(str(s), quote=False)
    yes_no = {True: "yes", False: "no", None: ""}
    rows = [("Project name", r.name), ("Client", r.client["name"] if r.client else ""),
            ("Project manager", r.pm.name if r.pm else ""), ("Billable", yes_no[r.billable]),
            ("Project type", r.project_type["name"] if r.project_type else ""),
            ("Start date", f"{r.start:%d-%m-%Y}" if r.start else ""),
            ("Estimated end date", f"{r.end:%d-%m-%Y}" if r.end else ""),
            ("Estimate", f"{r.estimate_hours:g} h" if r.estimate_hours else ""),
            ("Status", r.status["name"] if r.status else ""),
            ("Members", ", ".join(m.name for m in r.members)), ("Description", r.description)]
    text = "<p>New project so far:</p><ul>" + "".join(f"<li>{k}: <b>{e(v)}</b></li>" for k, v in rows if v)
    if r.tasks:
        lines = []
        for t in r.tasks:
            who = ", ".join(p.name for p in r.task_people.get(t, [])) or "nobody yet"
            lines.append(f"<li><b>{e(t)}</b>: {e(who)}</li>")
        text += "<li>Tasks:<ul>" + "".join(lines) + "</ul></li>"
    text += "</ul>"
    if r.problems:
        text += "<p>Please fix:</p><ul>" + "".join(f"<li>{e(p)}</li>" for p in r.problems) + "</ul>"
    if r.missing:
        text += f"<p>Still needed: {e(', '.join(r.missing))}.</p>"
    if r.ready:
        text += "<p><b>Reply yes to create it in TaskSprint</b>, send a change, or <b>cancel</b>.</p>"
    else:
        text += "<p>Send the rest (or <b>cancel</b>).</p>"
    return text


def parse_tasks(text: str) -> List[Dict]:
    """'Development - Mayur, Poonam' per line (also 'Development: Mayur' or just 'Development') -> tasks."""
    out = []
    for line in re.split(r"[\r\n]+", text or ""):
        line = line.strip(" \t-•*")
        if not line:
            continue
        parts = re.split(r"\s+-\s+|:\s*", line, maxsplit=1)
        name, who = parts[0], (parts[1] if len(parts) > 1 else "")
        out.append({"name": name.strip(), "people": [p.strip() for p in re.split(r",|\band\b|&", who) if p.strip()]})
    return [t for t in out if t["name"]]


def from_form(draft: Dict, value: Dict, people: Dict[int, str]) -> Dict:
    """The draft from the new-project form (Teams app). people: user id -> name (the form picks ids)."""
    out = dict(draft)

    def get(key):
        v = value.get(key)
        return v.strip() if isinstance(v, str) else v

    for key in ("name", "client", "project_type", "description"):
        out[key] = get(key) or ("" if key == "description" else None)
    pm = get("pm")
    out["pm"] = people.get(int(pm)) if pm and str(pm).isdigit() else (pm or None)
    out["billable"] = {"yes": True, "no": False}.get(str(get("billable") or "").lower())
    for key in ("start_date", "end_date"):
        out[key] = _iso(get(key)) and get(key) or None
    try:
        out["estimate_hours"] = float(get("estimate_hours")) if get("estimate_hours") not in (None, "") else None
    except (TypeError, ValueError):
        out["estimate_hours"] = None
    picked = [x for x in str(get("members") or "").split(",") if x.strip().isdigit()]
    out["members"] = [people[int(x)] for x in picked if int(x) in people]
    out["tasks"] = parse_tasks(get("tasks") or "")
    return {k: v for k, v in out.items() if v is not None}


def created_html(name: str, project_id: int, tasks_ok: Sequence[str], tasks_failed: Sequence[tuple]) -> str:
    e = lambda s: html.escape(str(s), quote=False)
    text = f"<p>Created project <b>{e(name)}</b> in TaskSprint (id {project_id})"
    text += f" with tasks: {e(', '.join(tasks_ok))}.</p>" if tasks_ok else ".</p>"
    if tasks_failed:
        text += ("<p>These tasks could not be created; add them in TaskSprint:</p><ul>"
                 + "".join(f"<li>{e(t)}: {e(why)}</li>" for t, why in tasks_failed) + "</ul>")
    text += "<p>Members can now post their plans on it.</p>"
    return text
