"""Read-only lists the agent needs to create a project in TaskSprint: clients, project types, statuses."""

from typing import Dict, List

from sqlalchemy import text
from sqlalchemy.orm import Session


class LookupRepository:
    def __init__(self, session: Session):
        self.session = session

    def _rows(self, sql: str) -> List[Dict]:
        return [dict(r._mapping) for r in self.session.execute(text(sql)).fetchall()]

    def active_clients(self) -> List[Dict]:
        return self._rows("SELECT id, name FROM Client WHERE workspaceId = 3 AND active = 1 ORDER BY name")

    def all_clients(self) -> List[Dict]:
        return self._rows("SELECT id, name, active FROM Client WHERE workspaceId = 3 ORDER BY name")

    def project_types(self) -> List[Dict]:
        return self._rows("SELECT id, name FROM ProjectType WHERE workspaceId = 3 AND active = 1 ORDER BY id")

    def statuses(self) -> List[Dict]:
        return self._rows("SELECT id, name FROM Status WHERE workspaceId = 3 AND active = 1 ORDER BY id")

    def priorities(self) -> List[Dict]:
        return self._rows("SELECT id, name FROM Priority WHERE workspaceId = 3 AND active = 1 ORDER BY id")

    def task_types(self) -> List[Dict]:
        return self._rows("SELECT id, name FROM TaskType WHERE workspaceId = 3 AND active = 1 ORDER BY id")

    def roles(self) -> List[Dict]:
        return self._rows("SELECT id, name, isAdmin FROM Role WHERE workspaceId = 3 AND active = 1 ORDER BY id")

    def departments(self) -> List[Dict]:
        return self._rows("SELECT id, name FROM Department WHERE workspaceId = 3 AND active = 1 ORDER BY name")

    def work_calendars(self) -> List[Dict]:
        return self._rows("SELECT id, name FROM WorkCalendar WHERE workspaceId = 3 AND active = 1 ORDER BY id")

    def supervisors(self) -> List[Dict]:
        """Active people TaskSprint lets be a supervisor (canBeSupervisor)."""
        return self._rows("SELECT id, name FROM User WHERE workspaceId = 3 AND active = 1 AND canBeSupervisor = 1 "
                          "AND deleted = 0 ORDER BY name")

    def supervised_by(self, user_id: int) -> List[Dict]:
        """Active people whose supervisor is this person."""
        return [dict(r._mapping) for r in self.session.execute(text(
            "SELECT id, name FROM User WHERE workspaceId = 3 AND active = 1 AND supervisorId = :u ORDER BY name"),
            {"u": int(user_id)}).fetchall()]

    def user_project_ids(self, user_id: int) -> List[int]:
        """Projects a person is a member of, or on one of whose tasks they are (any project state)."""
        return [r[0] for r in self.session.execute(text("""
            SELECT pu.projectId FROM ProjectUser pu WHERE pu.workspaceId = 3 AND pu.userId = :u
            UNION
            SELECT k.projectId FROM TaskUser tu INNER JOIN Task k ON k.id = tu.taskId AND k.workspaceId = 3
            WHERE tu.workspaceId = 3 AND tu.userId = :u
        """), {"u": int(user_id)}).fetchall()]

    def user_by_email(self, email: str) -> List[Dict]:
        """Any TaskSprint account with this email, in any workspace (emails are unique across TaskSprint)."""
        rows = self.session.execute(text(
            "SELECT id, name, workspaceId, active, invited, acceptedinvite FROM User WHERE LOWER(email) = :e"),
            {"e": (email or "").strip().lower()}).fetchall()
        return [dict(r._mapping) for r in rows]

    def client_details(self) -> List[Dict]:
        """Every client with its business details (no email / phone: they never go to the AI)."""
        return self._rows("SELECT id, name, active, country, address, notes FROM Client WHERE workspaceId = 3 "
                          "ORDER BY name")

    def project_names(self) -> List[Dict]:
        return self._rows("SELECT id, name, clientId, active FROM Project WHERE workspaceId = 3")

    def project_member_ids(self, project_id: int) -> List[int]:
        rows = self.session.execute(text(
            "SELECT pu.userId FROM ProjectUser pu WHERE pu.workspaceId = 3 AND pu.projectId = :pid"),
            {"pid": int(project_id)}).fetchall()
        return [r[0] for r in rows]

    def project_tasks_with_users(self, project_id: int) -> List[Dict]:
        """Every task of a project with the people on it: [{id, name, active, user_ids}]."""
        rows = self.session.execute(text("""
            SELECT k.id, k.name, k.active, tu.userId
            FROM Task k
            LEFT JOIN TaskUser tu ON tu.taskId = k.id AND tu.workspaceId = 3
            WHERE k.workspaceId = 3 AND k.projectId = :pid
            ORDER BY k.id
        """), {"pid": int(project_id)}).fetchall()
        tasks: Dict[int, Dict] = {}
        for r in rows:
            t = tasks.setdefault(r.id, {"id": r.id, "name": r.name, "active": bool(r.active), "user_ids": []})
            if r.userId is not None:
                t["user_ids"].append(r.userId)
        return list(tasks.values())
