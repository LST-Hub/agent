"""
ProjectUser Repository implementation.
"""

from typing import List, Optional
from sqlalchemy import text
from database.repositories.base import BaseRepository

class ProjectUserRepository:
    """
    Handles database operations for ProjectUser table.
    """
    
    def __init__(self, session):
        self.session = session

    def get_projects_by_user(self, user_id: int) -> List[int]:
        """Get all project IDs for a given user."""
        query = text("""
            SELECT DISTINCT projectId 
            FROM ProjectUser 
            WHERE userId = :user_id
        """)
        result = self.session.execute(query, {"user_id": user_id}).fetchall()
        return [row.projectId for row in result]

    def get_users_by_project(self, project_id: int) -> List[int]:
        """Get all user IDs for a given project."""
        query = text("""
            SELECT DISTINCT userId 
            FROM ProjectUser 
            WHERE projectId = :project_id
        """)
        result = self.session.execute(query, {"project_id": project_id}).fetchall()
        return [row.userId for row in result]

    def get_project_members(self, project_ids: List[int]) -> List[tuple]:
        """(projectId, userId) for the members of the given projects, workspace 3."""
        if not project_ids:
            return []
        from sqlalchemy import bindparam
        query = text("SELECT DISTINCT projectId, userId FROM ProjectUser WHERE workspaceId = 3 AND projectId IN :ids"
                     ).bindparams(bindparam("ids", expanding=True))
        return [(r.projectId, r.userId) for r in self.session.execute(query, {"ids": list(project_ids)}).fetchall()]

    def get_member_project_ids(self, user_id: int) -> List[int]:
        """Projects the person is a member of (ProjectUser), workspace 3."""
        query = text("SELECT DISTINCT projectId FROM ProjectUser WHERE workspaceId = 3 AND userId = :user_id")
        return [row.projectId for row in self.session.execute(query, {"user_id": user_id}).fetchall()]