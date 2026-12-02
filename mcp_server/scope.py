"""
What each connector user may see: the same rules as PM questions in the Agent chat (services/pm_assistant.py).

  management  CHAT_MANAGER_IDS (TaskSprint user ids) or MCP_MANAGERS (emails, @domain or *): everything.
  PM          PM of at least one active project: those projects, and the members of those projects. A member's
              time on other projects shows as "Other projects" (no task or description).
  employee    anyone else with a TaskSprint account: only their own data.
  none        the email matches no active TaskSprint person: nothing (management via MCP_MANAGERS still works).

The signed-in email is matched to TaskSprint by data/active_emp.json, data/office_emails.json and User.email.
"""

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Set

from config.settings import settings

logger = logging.getLogger(__name__)

OTHER = "Other projects"
OTHER_NOTE = ("hours on projects the asker is not the PM of; which projects and the details are only visible to "
              "those projects' PMs. Always say this time exists, in one simple line per person.")
CACHE_SECONDS = 300
_cache: Dict[str, tuple] = {}


@dataclass
class Scope:
    email: str
    user_id: Optional[int] = None
    name: str = ""
    manager: bool = False
    projects: Dict[int, str] = field(default_factory=dict)   # active projects the PM manages
    people: Set[int] = field(default_factory=set)            # user ids they may see (members and themselves)

    @property
    def role(self) -> str:
        if self.manager:
            return "management"
        if self.projects:
            return "pm"
        return "employee" if self.user_id else "none"

    def sees_person(self, user_id) -> bool:
        return self.manager or user_id in self.people

    def sees_project(self, project_id=None, name: str = None) -> bool:
        if self.manager:
            return True
        if project_id is not None and project_id in self.projects:
            return True
        if name is not None:
            from services.pm_commands import is_idle
            from services.project_health_service import is_leave_project
            n = (name or "").strip().lower()
            return (is_idle(name or "Idle") or is_leave_project(name)
                    or n in {p.strip().lower() for p in self.projects.values()})
        return False

    def require(self, *roles: str, what: str = "This") -> None:
        if self.role not in roles:
            if self.role == "none":
                raise ValueError(f"{self.email} is not linked to an active TaskSprint person, so LST Ops has no data "
                                 "for you. Ask the operations team.")
            raise ValueError(f"{what} is only for {' and '.join(r if r != 'pm' else 'PMs' for r in roles)}.")

    def describe(self) -> Dict:
        out = {"email": self.email, "name": self.name, "role": self.role}
        if self.role == "management":
            out["sees"] = "all projects and people"
        elif self.role == "pm":
            out["sees"] = ("your active projects and their members; a member's time on other projects shows as "
                           f"'{OTHER}'")
            out["projects"] = sorted(self.projects.values())[:50]
            out["people"] = len(self.people)
        elif self.role == "employee":
            out["sees"] = "only your own data"
        else:
            out["sees"] = "nothing: your email is not linked to an active TaskSprint person"
        return out

    # ------------------------------------------------------------ filtering rows

    def rows(self, rows: Iterable[Dict], drop_other: bool = False) -> List[Dict]:
        """Rows with userId / projectId / projectName: people outside the scope dropped; projects outside it
        renamed to OTHER with task and description removed (or dropped with drop_other). The asker's own rows
        are always shown in full."""
        if self.manager:
            return list(rows)
        out = []
        for r in rows:
            if "userId" in r and not self.sees_person(r["userId"]):
                continue
            if self.user_id is not None and r.get("userId") == self.user_id:
                out.append(r)
                continue
            if "projectName" in r and not self.sees_project(r.get("projectId"), r.get("projectName")):
                if drop_other:
                    continue
                r = {**r, "projectName": OTHER, "projectId": None}
                for k in ("task", "taskName", "description", "ticket"):
                    if k in r:
                        r[k] = ""
            if isinstance(r.get("projects"), dict):
                r = {**r, "projects": self.project_dict(r["projects"])}
            out.append(r)
        return out

    def other_projects(self, rows: Iterable[Dict]) -> List[Dict]:
        """For a PM: members' total hours on projects outside the scope, per person (no project names), so the
        answer can say the time exists."""
        if self.manager:
            return []
        other: Dict[str, int] = {}
        for r in rows:
            uid = r.get("userId")
            if not self.sees_person(uid) or uid == self.user_id:
                continue
            name = r.get("projectName")
            if name is None or self.sees_project(r.get("projectId"), name):
                continue
            key = r.get("userName") or str(uid)
            other[key] = other.get(key, 0) + int(r.get("seconds") or 0)
        return [{"person": p, "hours": round(s / 3600, 2)} for p, s in sorted(other.items()) if s >= 36][:100]

    def project_dict(self, projects: Dict) -> Dict:
        """{project name: value} with projects outside the scope added up under OTHER (numbers or {k: number})."""
        if self.manager:
            return projects
        out: Dict = {}
        for name, value in projects.items():
            key = name if self.sees_project(name=name) else OTHER
            if key not in out:
                out[key] = dict(value) if isinstance(value, dict) else value
            elif isinstance(value, dict):
                for k, v in value.items():
                    out[key][k] = out[key].get(k, 0) + v
            else:
                out[key] += value
        return out


def manager_rules() -> list:
    from mcp_server.access import allowed_rules
    return allowed_rules(os.getenv("MCP_MANAGERS", ""))


def build_scope(email: str, users: List, projects: List[Dict], members_of: Callable[[List[int]], List[tuple]],
                office: Dict[int, str], manager_ids: Iterable[int], managers: list) -> Scope:
    """Pure: who the email is in TaskSprint and what they may see."""
    from mcp_server.access import is_allowed
    email = (email or "").strip().lower()
    ignored = set(settings.get_ignore_id_list())
    by_office = {(e or "").strip().lower(): uid for uid, e in office.items() if e}
    user = None
    uid = by_office.get(email)
    if uid is not None:
        user = next((u for u in users if u.id == uid), None)
    if user is None:
        user = next((u for u in users if (u.email or "").strip().lower() == email), None)
    manager = (user is not None and user.id in set(manager_ids)) or is_allowed(email, managers)
    scope = Scope(email=email, user_id=user.id if user else None, name=user.name if user else "", manager=manager)
    if manager or user is None:
        return scope
    scope.projects = {p["id"]: p["name"] for p in projects if p.get("active") and p.get("pmId") == user.id}
    scope.people = {user.id}
    if scope.projects:
        active = {u.id for u in users} - ignored
        scope.people |= {u for _, u in members_of(sorted(scope.projects)) if u in active}
    return scope


def load_scope(email: str) -> Scope:
    """Scope for a connector user, from TaskSprint (read-only); cached for a few minutes."""
    key = (email or "").strip().lower()
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    from services.project_health_service import CLOSED_STATUSES
    from database.connection import get_db_session
    from database.repositories.project_repo import ProjectRepository
    from database.repositories.projectuser_repo import ProjectUserRepository
    from database.repositories.user_repo import UserRepository
    from services.nudges import load_active_emp
    from agents.teams_plan_check_agent import _office_emails
    session = next(get_db_session())
    try:
        users = UserRepository(session).get_active_users()
        projects = [p for p in ProjectRepository(session).get_projects_for_matching()
                    if (p.get("statusName") or "").strip().lower() not in CLOSED_STATUSES]
        repo = ProjectUserRepository(session)
        scope = build_scope(key, users, projects, repo.get_project_members, {**_office_emails(), **load_active_emp()},
                            settings.get_chat_manager_ids(), manager_rules())
    finally:
        session.close()
    logger.info(f"Connector scope for {key}: {scope.role}, {len(scope.projects)} project(s), {len(scope.people)} people")
    _cache[key] = (time.time(), scope)
    return scope
