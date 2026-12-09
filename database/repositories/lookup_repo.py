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
