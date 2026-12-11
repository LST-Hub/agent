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

    def project_types(self) -> List[Dict]:
        return self._rows("SELECT id, name FROM ProjectType WHERE workspaceId = 3 AND active = 1 ORDER BY id")

    def statuses(self) -> List[Dict]:
        return self._rows("SELECT id, name FROM Status WHERE workspaceId = 3 AND active = 1 ORDER BY id")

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
