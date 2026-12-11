"""
New TaskSprint users from the Agent chat (Teams app form, or Key: value lines in the signed-in account's chat).

A PM in CHAT_CHANGE_PM_IDS or management (CHAT_MANAGER_IDS) sends "new user" (or "add a new employee Rohan
Patil", ...). The agent shows a form (first / last name, email, designation, role, department, supervisor, type,
hiring date, billable), checks it against TaskSprint (read-only), shows a summary and only after **Create user** /
**yes** calls TaskSprint's own invite (POST /api/v1/users/invite, as the agent account). TaskSprint then emails the
person an invitation to sign up and puts them on the Idle and Leave projects, like an invite from its Users page.

PMs may only give the Employee or Project Manager role; management may give any active role.
"""

import html
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Sequence

from services.allocation_matching import normalize
from services.pm_changes import pick

COMPANY_DOMAIN = "lstconsultancy.com"
PM_ROLES = ("employee", "project manager")          # what a PM (not management) may give
DEFAULT_ROLE = "Employee"
TYPES = ("Employee", "Contractor")
REQUIRED = ("first_name", "last_name", "email", "designation", "role")
LABELS = {"first_name": "First name", "last_name": "Last name", "email": "Email", "designation": "Designation",
          "role": "Role", "department": "Department", "supervisor": "Supervisor", "type": "Type",
          "hiring_date": "Hiring date", "billable": "Billable", "phone": "Phone"}
EMAIL = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_EMAIL_IN = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

_POLITE = (r"(?:(?:please|pls|plz|kindly|can\s+you|could\s+you|would\s+you|will\s+you|i\s+want\s+(?:you\s+)?to|"
           r"i\s+need\s+(?:you\s+)?to|i\s+would\s+like\s+(?:you\s+)?to|you\s+can|go\s+ahead\s+and|just|now|also|"
           r"ok|okay|lets|let\s+s)\s+)*")
_NEW_USER = re.compile(
    r"^\s*" + _POLITE +
    r"(?:(?:add|create|invite|onboard|register|make|set\s*up)\s+(?:a\s+|an\s+|one\s+)?(?:new\s+)?"
    r"|new\s+)"
    r"(?:user|employee|resource|team\s*member|joiner|account|person|member|staff|hire)"
    r"(?:\s+account)?\b(?P<rest>.*)$", re.I | re.S)
_NOT_ACCOUNT = re.compile(r"\b(?:to|in|into|on|onto)\s+(?:the\s+)?(?!tasksprint\b|task\s*sprint\b|the\s+tool\b)"
                          r"[a-z0-9]", re.I)
_LEAD = re.compile(r"^\s*(?:[:,\-]\s*|(?:named|called|name|as|for|with\s+name|whose\s+name\s+is)\s+)+", re.I)
CANCEL_WORDS = {"cancel", "cancel it", "stop", "forget it", "drop it", "cancel user", "cancel the user",
                "no cancel", "dont create", "don t create", "do not create", "dont add", "don t add"}


def esc(value) -> str:
    return html.escape(str(value), quote=False)


def new_user_intent(text: str) -> Optional[Dict]:
    """'new user', 'add a new employee Rohan Patil rohan@lstconsultancy.com', 'create user account for Neha':
    the start of a new TaskSprint user, with what was given ({} when nothing). None when it is not that,
    e.g. 'add new user to Protecta' (putting someone on a project) or a question."""
    t = (text or "").strip()
    if not t or "?" in t or len(t) > 300:
        return None
    m = _NEW_USER.match(t)
    if not m:
        return None
    first = t[:m.start("rest")].lower()
    if not re.search(r"\bnew\b|\bcreate\b|\binvite\b|\bonboard\b|\bregister\b|\bset\s*up\b", first):
        return None                    # "add user Mayur" is about projects, not accounts
    rest = m.group("rest") or ""
    if _NOT_ACCOUNT.search(rest):
        return None
    rest = re.sub(r"\b(?:to|in|into|on)\s+(?:the\s+)?(?:tasksprint|task\s*sprint|the\s+tool)\b", " ", rest, flags=re.I)
    data: Dict = {}
    mail = _EMAIL_IN.search(rest)
    if mail:
        data["email"] = mail.group(0)
        rest = rest[:mail.start()] + " " + rest[mail.end():]
    rest = _LEAD.sub("", rest).strip(" ,.-:")
    words = [w for w in re.split(r"[\s,]+", rest) if w and w.lower() not in {"and", "with", "email", "mail", "id"}]
    if words and all(re.fullmatch(r"[A-Za-z.'-]+", w) for w in words) and len(words) <= 4:
        data["first_name"] = words[0].capitalize() if words[0].islower() else words[0]
        if len(words) > 1:
            last = " ".join(words[1:])
            data["last_name"] = last.title() if last.islower() else last
    return data


def is_cancel(text: str) -> bool:
    return normalize(text) in CANCEL_WORDS


# ------------------------------------------------------------------ Key: value lines (chat without cards)

_KEYS = {
    "first name": "first_name", "firstname": "first_name", "first": "first_name",
    "last name": "last_name", "lastname": "last_name", "surname": "last_name", "last": "last_name",
    "name": "name", "full name": "name",
    "email": "email", "e mail": "email", "mail": "email", "email id": "email", "office email": "email",
    "designation": "designation", "title": "designation", "job title": "designation", "position": "designation",
    "role": "role", "tasksprint role": "role",
    "department": "department", "dept": "department", "team": "department",
    "supervisor": "supervisor", "manager": "supervisor", "reporting manager": "supervisor", "reports to": "supervisor",
    "type": "type", "employee type": "type",
    "hiring date": "hiring_date", "joining date": "hiring_date", "date of joining": "hiring_date", "doj": "hiring_date",
    "start date": "hiring_date", "joined": "hiring_date",
    "billable": "billable", "phone": "phone", "mobile": "phone", "phone number": "phone",
}
_LINE = re.compile(r"^\s*[-*•]?\s*([A-Za-z][A-Za-z ]{0,24}?)\s*[:=\-]\s*(.*?)\s*$")


def _yes_no(value: str) -> Optional[bool]:
    v = normalize(value)
    if v in {"yes", "y", "true", "billable", "1"}:
        return True
    if v in {"no", "n", "false", "non billable", "not billable", "0"}:
        return False
    return None


def _date(value: str) -> Optional[str]:
    v = (value or "").strip()
    for pat, order in ((r"^(\d{4})-(\d{1,2})-(\d{1,2})$", "ymd"), (r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$", "dmy")):
        m = re.match(pat, v)
        if m:
            a, b, c = (int(x) for x in m.groups())
            y, mo, d = (a, b, c) if order == "ymd" else (c, b, a)
            try:
                return date(y, mo, d).isoformat()
            except ValueError:
                return None
    return None


def parse_lines(text: str) -> Dict:
    """'First name: Rohan' / 'Email - rohan@...' lines -> draft fields. {} when no line has a known key."""
    got: Dict = {}
    for line in (text or "").splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        key = _KEYS.get(normalize(m.group(1)))
        value = m.group(2).strip()
        if not key or not value:
            continue
        if key == "name":
            parts = value.split()
            got["first_name"] = parts[0]
            if len(parts) > 1:
                got["last_name"] = " ".join(parts[1:])
        elif key == "billable":
            yn = _yes_no(value)
            if yn is not None:
                got["billable"] = yn
        elif key == "hiring_date":
            got["hiring_date"] = _date(value) or value
        else:
            got[key] = value
    return got


def from_form(draft: Dict, value: Dict, people: Dict[int, str]) -> Dict:
    """The submitted Teams form -> draft fields (the form holds every field, so it replaces them)."""
    data = dict(draft)
    for key in ("first_name", "last_name", "email", "designation", "role", "department", "type", "phone"):
        data[key] = (value.get(key) or "").strip()
    sup = (value.get("supervisor") or "").strip()
    try:
        data["supervisor"] = people.get(int(sup), "") if sup else ""
    except ValueError:
        data["supervisor"] = sup
    data["hiring_date"] = (value.get("hiring_date") or "").strip()
    data["billable"] = _yes_no(value.get("billable") or "")
    return data


# ------------------------------------------------------------------ checking against TaskSprint

@dataclass
class Resolved:
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    designation: str = ""
    role: Optional[Dict] = None
    department: Optional[Dict] = None
    supervisor: Optional[object] = None          # a User row (id, name)
    type: str = DEFAULT_ROLE
    hiring_date: Optional[date] = None
    billable: bool = False
    phone: str = ""
    work_calendar: Optional[Dict] = None
    missing: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return not self.missing and not self.problems

    @property
    def name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    def body(self) -> Dict:
        """The JSON TaskSprint's invite takes (billable cost / rate 1 like its Users page when not given)."""
        role = (self.role or {}).get("name", "")
        return {
            "firstName": self.first_name, "lastName": self.last_name, "email": self.email,
            "designation": self.designation, "roleId": int(self.role["id"]),
            "departmentId": int(self.department["id"]) if self.department else None,
            "supervisorId": int(self.supervisor.id) if self.supervisor else None,
            "type": self.type, "hiringDate": self.hiring_date.isoformat() if self.hiring_date else None,
            "workCalendarId": int(self.work_calendar["id"]),
            "billable": bool(self.billable), "billableCost": 1, "billableRate": 1,
            "canBePM": normalize(role) in ("project manager", "project admin", "system admin"),
            "canBeSupervisor": False, "phoneNumber": self.phone or None,
        }


def allowed_roles(roles: Sequence[Dict], manager: bool) -> List[Dict]:
    return [r for r in roles if manager or normalize(r["name"]) in PM_ROLES]


def resolve(data: Dict, roles: Sequence[Dict], departments: Sequence[Dict], supervisors: Sequence,
            calendars: Sequence[Dict], email_taken, manager: bool) -> Resolved:
    """Check the draft: required fields, a free email, known role / department / supervisor.
    email_taken(email) -> a short reason when TaskSprint already has that email, else ''."""
    r = Resolved()
    r.first_name = (data.get("first_name") or "").strip()
    r.last_name = (data.get("last_name") or "").strip()
    r.email = (data.get("email") or "").strip().lower()
    r.designation = (data.get("designation") or "").strip()
    r.phone = (data.get("phone") or "").strip()
    r.billable = bool(data.get("billable"))
    for key in ("first_name", "last_name", "email", "designation"):
        if not getattr(r, key):
            r.missing.append(LABELS[key])
    if r.email:
        if not EMAIL.match(r.email):
            r.problems.append(f"'{r.email}' is not a valid email.")
        else:
            taken = email_taken(r.email)
            if taken:
                r.problems.append(taken)
            elif not r.email.endswith("@" + COMPANY_DOMAIN):
                r.notes.append(f"The email is not an @{COMPANY_DOMAIN} address.")
    may = allowed_roles(roles, manager)
    role = (data.get("role") or "").strip() or DEFAULT_ROLE
    try:
        r.role = pick(role, may, "Role")
    except ValueError as exc:
        if any(normalize(x["name"]) == normalize(role) for x in roles):
            r.problems.append(f"Only management can give the {role} role; use Employee or Project Manager.")
        else:
            r.problems.append(str(exc))
    if (data.get("department") or "").strip():
        try:
            r.department = pick(data["department"], departments, "Department")
        except ValueError as exc:
            r.problems.append(str(exc))
    if (data.get("supervisor") or "").strip():
        try:
            r.supervisor = pick(data["supervisor"], [{"id": u.id, "name": u.name, "row": u} for u in supervisors],
                                "Supervisor")["row"]
        except ValueError as exc:
            r.problems.append(str(exc).replace("No active supervisor", "No supervisor"))
    kind = normalize(data.get("type") or "")
    r.type = "Contractor" if kind.startswith("contract") else "Employee"
    if (data.get("hiring_date") or "").strip():
        iso = _date(data["hiring_date"])
        if iso is None:
            r.problems.append(f"Hiring date '{data['hiring_date']}' is not a date (use DD-MM-YYYY).")
        else:
            r.hiring_date = date.fromisoformat(iso)
    r.work_calendar = calendars[0] if calendars else None
    if r.work_calendar is None:
        r.problems.append("TaskSprint has no active work calendar.")
    return r


# ------------------------------------------------------------------ messages

def form_html(data: Dict, roles: Sequence[Dict], departments: Sequence[Dict]) -> str:
    """The text form for a chat without cards (the signed-in account): copy, fill in, send."""
    lines = [f"First name: {data.get('first_name') or ''}", f"Last name: {data.get('last_name') or ''}",
             f"Email: {data.get('email') or ''}", "Designation: ",
             f"Role: {DEFAULT_ROLE}  ({' / '.join(r['name'] for r in roles)})",
             f"Department: ({' / '.join(d['name'] for d in departments)}, optional)",
             "Supervisor: (optional)", "Type: Employee  (or Contractor)", "Hiring date: (DD-MM-YYYY, optional)",
             "Billable: no"]
    return ("<p>New TaskSprint user. Copy these lines, fill them in and send them back:</p><pre>"
            + esc("\n".join(lines)) + "</pre><p>Send <b>cancel</b> to stop.</p>")


def summary_html(r: Resolved) -> str:
    facts = facts_of(r)
    text = "<p>New TaskSprint user:</p><ul>" + "".join(f"<li>{esc(k)}: <b>{esc(v)}</b></li>" for k, v in facts) + "</ul>"
    if r.problems:
        text += "<p>Please fix:</p><ul>" + "".join(f"<li>{esc(p)}</li>" for p in r.problems) + "</ul>"
    if r.missing:
        text += f"<p>Still needed: {esc(', '.join(r.missing))}. Send them as e.g. <b>Designation: Developer</b>.</p>"
    if r.ready:
        text += "".join(f"<p><i>{esc(n)}</i></p>" for n in r.notes)
        text += (f"<p>TaskSprint will email an invitation to <b>{esc(r.email)}</b> and put them on Idle and Leave. "
                 "Reply <b>yes</b> to create the user, or send changes, or <b>cancel</b>.</p>")
    return text


def facts_of(r: Resolved) -> List[tuple]:
    facts = [("Name", r.name), ("Email", r.email), ("Designation", r.designation),
             ("Role", (r.role or {}).get("name", "")), ("Department", (r.department or {}).get("name", "")),
             ("Supervisor", getattr(r.supervisor, "name", "") if r.supervisor else ""), ("Type", r.type),
             ("Hiring date", f"{r.hiring_date:%d-%m-%Y}" if r.hiring_date else ""),
             ("Billable", "Yes" if r.billable else "No"), ("Phone", r.phone)]
    return [(k, v) for k, v in facts if v]


def created_html(r: Resolved, user_id) -> str:
    return (f"<p>✅ Created <b>{esc(r.name)}</b> in TaskSprint (user id {esc(user_id)}) as {esc(r.role['name'])}. "
            f"TaskSprint has emailed the invitation to {esc(r.email)}; they set their password from it "
            "(the link works for 24 hours). They are on Idle and Leave; add them to projects as usual.</p>"
            "<p><i>Made a mistake? Make the user inactive in TaskSprint (Users); the chat does not delete users.</i></p>")


def partly_created(message: str) -> bool:
    """TaskSprint saved the user but then failed (invite email or Idle / Leave)."""
    return bool(re.search(r"\buser\s+created\b|\bcreated\s+user\b", message or "", re.I))
