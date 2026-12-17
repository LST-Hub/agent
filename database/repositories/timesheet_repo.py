"""
Timesheet Repository implementation.
"""

from typing import List, Optional
from datetime import date, datetime
from sqlalchemy import text
from database.repositories.base import BaseRepository
from models.schemas import Timesheet, TimesheetStatus, RetractStatus
from utils.constants import LEAVE_PROJECT_KEYWORDS

class TimesheetRepository(BaseRepository[Timesheet]):
    """
    Handles database operations for timesheets using raw SQL.
    """
    
    def _map_row(self, row) -> Timesheet:
        """Maps a database row to a Timesheet object."""
        # Helper to safely map row attributes
        return Timesheet(
            globalId=row.globalId,
            id=row.id,
            date=row.date,
            duration=row.duration,
            description=row.description,
            taskId=row.taskId,
            projectId=row.projectId,
            createdById=row.createdById,
            approved=bool(row.approved),
            approvedById=row.approvedById,
            approvedAt=row.approvedAt,
            rejected=bool(row.rejected),
            rejectedById=row.rejectedById,
            rejectedAt=row.rejectedAt,
            rejectionNote=row.rejectionNote,
            submittedForApproval=bool(row.submittedForApproval),
            status=TimesheetStatus(row.status) if row.status else TimesheetStatus.DRAFT,
            createdAt=row.createdAt,
            updatedAt=row.updatedAt,
            workspaceId=row.workspaceId,
            ticket=row.ticket,
            resourceAllocationId=row.resourceAllocationId,
            retractApproval=bool(row.retractApproval),
            retractReason=row.retractReason,
            retractStatus=RetractStatus(row.retractStatus) if row.retractStatus else RetractStatus.NOT_SUBMITTED,
            retractrejectionNote=row.retractrejectionNote
        )

    def get_by_id(self, id: int) -> Optional[Timesheet]:
        query = text("SELECT * FROM Timesheet WHERE id = :id")
        result = self.session.execute(query, {"id": id}).fetchone()
        if result:
            return self._map_row(result)
        return None

    def get_all(self) -> List[Timesheet]:
        query = text("SELECT * FROM Timesheet")
        result = self.session.execute(query).fetchall()
        return [self._map_row(row) for row in result]

    def get_by_user_and_date(self, user_id: int, date_val: date) -> List[Timesheet]:
        """Fetch timesheets for a specific user and date."""
        query = text("SELECT * FROM Timesheet WHERE createdById = :user_id AND date = :date")
        result = self.session.execute(query, {"user_id": user_id, "date": date_val}).fetchall()
        return [self._map_row(row) for row in result]

    def get_by_user_date_range(self, user_id: int, start_date: date, end_date: date) -> List[Timesheet]:
        """Fetch timesheets for a specific user within a date range."""
        query = text("SELECT * FROM Timesheet WHERE createdById = :user_id AND date >= :start_date AND date <= :end_date")
        result = self.session.execute(query, {"user_id": user_id, "start_date": start_date, "end_date": end_date}).fetchall()
        return [self._map_row(row) for row in result]

    def get_by_date_range(self, start_date: date, end_date: date) -> List[Timesheet]:
        """Fetch timesheets within a date range."""
        query = text("SELECT * FROM Timesheet WHERE date >= :start_date AND date <= :end_date")
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()
        return [self._map_row(row) for row in result]

    def get_pending_approvals(self, days_pending: int) -> List[Timesheet]:
        """Fetch timesheets pending approval for more than X days."""
        query = text("""
            SELECT * FROM Timesheet 
            WHERE status = 'Pending' 
            AND approved = 0 
            AND updatedAt < DATE_SUB(NOW(), INTERVAL :days DAY)
        """)
        result = self.session.execute(query, {"days": days_pending}).fetchall()
        return [self._map_row(row) for row in result]

    def get_rejected_no_update(self, days_since_rejection: int) -> List[Timesheet]:
        """Fetch rejected timesheets not updated for X days."""
        query = text("""
            SELECT * FROM Timesheet 
            WHERE status = 'Rejected' 
            AND updatedAt < DATE_SUB(NOW(), INTERVAL :days DAY)
        """)
        result = self.session.execute(query, {"days": days_since_rejection}).fetchall()
        return [self._map_row(row) for row in result]

    def get_bad_descriptions(self, min_length: int) -> List[Timesheet]:
        """Fetch timesheets with missing or short descriptions."""
        query = text("""
            SELECT * FROM Timesheet 
            WHERE description IS NULL 
            OR CHAR_LENGTH(description) < :min_length
        """)
        result = self.session.execute(query, {"min_length": min_length}).fetchall()
        return [self._map_row(row) for row in result]

    def get_missing_tickets(self) -> List[Timesheet]:
        """
        Fetch timesheets that are billable (via Project or Task) but have no ticket.
        """
        # Note: This query joins across tables, adhering to SQL isolation.
        query = text("""
            SELECT T.* 
            FROM Timesheet T
            JOIN Project P ON T.projectId = P.id
            LEFT JOIN Task K ON T.taskId = K.id
            WHERE (P.billable = 1 OR K.billable = 1)
            AND (T.ticket IS NULL OR T.ticket = '')
        """)
        result = self.session.execute(query).fetchall()
        return [self._map_row(row) for row in result]

    def get_user_project_day_totals(self, start_date: date, end_date: date) -> List[dict]:
        """
        Logged seconds per active user, project and date (rejected timesheets excluded).
        """
        query = text("""
            SELECT t.createdById AS userId, u.name AS userName, t.projectId,
                   COALESCE(p.name, 'Idle') AS projectName, t.date, SUM(t.duration) AS seconds
            FROM Timesheet t
            INNER JOIN User u ON u.id = t.createdById AND u.workspaceId = 3 AND u.active = 1
            LEFT JOIN Project p ON p.id = t.projectId AND p.workspaceId = 3
            WHERE t.workspaceId = 3
            AND t.rejected = 0
            AND t.date >= :start_date AND t.date <= :end_date
            GROUP BY t.createdById, u.name, t.projectId, p.name, t.date
        """)
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()
        return [dict(row._mapping) for row in result]

    def get_user_project_task_day_totals(self, start_date: date, end_date: date) -> List[dict]:
        """
        Logged seconds per active user, project, task, date and approval status (rejected timesheets excluded),
        with the project's billable flag and PM.
        """
        query = text("""
            SELECT t.createdById AS userId, u.name AS userName, t.projectId,
                   COALESCE(p.name, 'Idle') AS projectName, t.taskId, k.name AS taskName,
                   t.date, t.status, p.billable, pm.name AS pmName, SUM(t.duration) AS seconds
            FROM Timesheet t
            INNER JOIN User u ON u.id = t.createdById AND u.workspaceId = 3 AND u.active = 1
            LEFT JOIN Project p ON p.id = t.projectId AND p.workspaceId = 3
            LEFT JOIN User pm ON pm.id = p.pmId AND pm.workspaceId = 3
            LEFT JOIN Task k ON k.id = t.taskId AND k.workspaceId = 3
            WHERE t.workspaceId = 3
            AND t.rejected = 0
            AND t.date >= :start_date AND t.date <= :end_date
            GROUP BY t.createdById, u.name, t.projectId, p.name, t.taskId, k.name, t.date, t.status, p.billable, pm.name
        """)
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()
        return [dict(row._mapping) for row in result]

    def get_pending_approval_totals(self, start_date: date, end_date: date) -> List[dict]:
        """
        Timesheet hours submitted and waiting for approval (status Pending, not rejected), per project and person,
        with the project's PM and the oldest waiting date.
        """
        query = text("""
            SELECT t.projectId, COALESCE(p.name, 'Idle') AS projectName, p.pmId, pm.name AS pmName,
                   pm.email AS pmEmail, pm.active AS pmActive, t.createdById AS userId, u.name AS userName,
                   MIN(t.date) AS oldest, COUNT(*) AS entries, SUM(t.duration) AS seconds
            FROM Timesheet t
            INNER JOIN User u ON u.id = t.createdById AND u.workspaceId = 3 AND u.active = 1
            LEFT JOIN Project p ON p.id = t.projectId AND p.workspaceId = 3
            LEFT JOIN User pm ON pm.id = p.pmId AND pm.workspaceId = 3
            WHERE t.workspaceId = 3
            AND t.rejected = 0
            AND t.status = 'Pending'
            AND t.date >= :start_date AND t.date <= :end_date
            GROUP BY t.projectId, p.name, p.pmId, pm.name, pm.email, pm.active, t.createdById, u.name
        """)
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()
        return [dict(row._mapping) for row in result]

    def get_pending_entries(self, start_date: date, end_date: date) -> List[dict]:
        """Single entries waiting for approval (status Pending, not rejected) with project, PM, task and owner."""
        query = text("""
            SELECT t.id, t.date, t.projectId, COALESCE(p.name, 'Idle') AS projectName, p.pmId,
                   COALESCE(k.name, '') AS taskName, t.createdById AS userId, u.name AS userName,
                   t.duration AS seconds, COALESCE(t.description, '') AS description, COALESCE(t.ticket, '') AS ticket
            FROM Timesheet t
            INNER JOIN User u ON u.id = t.createdById AND u.workspaceId = 3
            LEFT JOIN Project p ON p.id = t.projectId AND p.workspaceId = 3
            LEFT JOIN Task k ON k.id = t.taskId AND k.workspaceId = 3
            WHERE t.workspaceId = 3 AND t.rejected = 0 AND t.status = 'Pending'
            AND t.date >= :start_date AND t.date <= :end_date
            ORDER BY t.date, t.id
        """)
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()
        return [dict(row._mapping) for row in result]

    def get_user_day_task_ids(self, user_id: int, day: date) -> List[int]:
        """Tasks one person already has in their timesheet on a day (rejected entries left out)."""
        query = text("""
            SELECT DISTINCT t.taskId FROM Timesheet t
            WHERE t.workspaceId = 3 AND t.createdById = :user_id AND t.date = :day AND t.status <> 'Rejected'
        """)
        return [r[0] for r in self.session.execute(query, {"user_id": user_id, "day": day}).fetchall()]

    def get_entries(self, start_date: date, end_date: date, user_ids: Optional[List[int]] = None,
                    project_ids: Optional[List[int]] = None, limit: int = 1000) -> List[dict]:
        """
        Single timesheet entries with their description (rejected excluded), oldest first, for some people
        and/or projects.
        """
        from sqlalchemy import bindparam
        where, params = "", {"start_date": start_date, "end_date": end_date, "limit": int(limit)}
        if user_ids:
            where += " AND t.createdById IN :user_ids"
            params["user_ids"] = list(user_ids)
        if project_ids:
            where += " AND t.projectId IN :project_ids"
            params["project_ids"] = list(project_ids)
        query = text(f"""
            SELECT t.createdById AS userId, u.name AS userName, t.projectId,
                   COALESCE(p.name, 'Idle') AS projectName, k.name AS taskName, t.date,
                   t.duration AS seconds, t.description, t.status
            FROM Timesheet t
            INNER JOIN User u ON u.id = t.createdById AND u.workspaceId = 3 AND u.active = 1
            LEFT JOIN Project p ON p.id = t.projectId AND p.workspaceId = 3
            LEFT JOIN Task k ON k.id = t.taskId AND k.workspaceId = 3
            WHERE t.workspaceId = 3
            AND t.rejected = 0
            AND t.date >= :start_date AND t.date <= :end_date{where}
            ORDER BY t.date, t.id
            LIMIT :limit
        """)
        if user_ids:
            query = query.bindparams(bindparam("user_ids", expanding=True))
        if project_ids:
            query = query.bindparams(bindparam("project_ids", expanding=True))
        result = self.session.execute(query, params).fetchall()
        return [dict(row._mapping) for row in result]

    def get_user_entries(self, user_id: int, start_date: date, end_date: date, limit: int = 500) -> List[dict]:
        """One person's own timesheet entries ('my timesheet' in the Agent chat), rejected ones included."""
        query = text("""
            SELECT t.date, COALESCE(p.name, 'Idle') AS projectName, k.name AS taskName,
                   t.duration AS seconds, t.description, t.status, t.rejected
            FROM Timesheet t
            LEFT JOIN Project p ON p.id = t.projectId AND p.workspaceId = 3
            LEFT JOIN Task k ON k.id = t.taskId AND k.workspaceId = 3
            WHERE t.workspaceId = 3 AND t.createdById = :user_id
            AND t.date >= :start_date AND t.date <= :end_date
            ORDER BY t.date, t.id
            LIMIT :limit
        """)
        result = self.session.execute(query, {"user_id": int(user_id), "start_date": start_date,
                                              "end_date": end_date, "limit": int(limit)}).fetchall()
        return [dict(row._mapping) for row in result]

    def get_user_day_submitted_totals(self, start_date: date, end_date: date) -> List[dict]:
        """
        Logged seconds per active user and date, with the part still in Draft (rejected excluded).
        """
        query = text("""
            SELECT t.createdById AS userId, t.date, SUM(t.duration) AS seconds,
                   SUM(CASE WHEN t.status = 'Draft' THEN t.duration ELSE 0 END) AS draftSeconds
            FROM Timesheet t
            INNER JOIN User u ON u.id = t.createdById AND u.workspaceId = 3 AND u.active = 1
            WHERE t.workspaceId = 3
            AND t.rejected = 0
            AND t.date >= :start_date AND t.date <= :end_date
            GROUP BY t.createdById, t.date
        """)
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()
        return [dict(row._mapping) for row in result]

    def get_entries_missing_ticket(self, start_date: date, end_date: date) -> List[dict]:
        """
        Entries without a ticket on projects that require one (Project.ticket = 1),
        grouped by user and project.
        """
        query = text("""
            SELECT t.createdById AS userId, u.name AS userName, p.id AS projectId,
                   p.name AS projectName, COUNT(*) AS entries, SUM(t.duration) AS seconds
            FROM Timesheet t
            INNER JOIN Project p ON p.id = t.projectId AND p.workspaceId = 3 AND p.ticket = 1
            INNER JOIN User u ON u.id = t.createdById AND u.workspaceId = 3 AND u.active = 1
            WHERE t.workspaceId = 3
            AND t.rejected = 0
            AND t.date >= :start_date AND t.date <= :end_date
            AND (t.ticket IS NULL OR TRIM(t.ticket) = '')
            GROUP BY t.createdById, u.name, p.id, p.name
        """)
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()
        return [dict(row._mapping) for row in result]

    def get_billable_entries_short_description(self, start_date: date, end_date: date, min_length: int) -> List[dict]:
        """
        Entries on billable projects with a missing or too-short description.
        """
        query = text("""
            SELECT t.createdById AS userId, u.name AS userName, p.name AS projectName,
                   t.date, t.duration AS seconds, t.description
            FROM Timesheet t
            INNER JOIN Project p ON p.id = t.projectId AND p.workspaceId = 3 AND p.billable = 1
            INNER JOIN User u ON u.id = t.createdById AND u.workspaceId = 3 AND u.active = 1
            WHERE t.workspaceId = 3
            AND t.rejected = 0
            AND t.date >= :start_date AND t.date <= :end_date
            AND (t.description IS NULL OR CHAR_LENGTH(TRIM(t.description)) < :min_length)
            ORDER BY u.name, t.date
        """)
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date, "min_length": min_length}).fetchall()
        return [dict(row._mapping) for row in result]

    def get_missing_timesheets(self, start_date: date, end_date: date) -> List[int]:
        """
        Fetch user IDs who haven't logged any timesheets within the date range.
        Only includes active users (workspaceId = 3 and active = 1).
        Returns a list of user IDs (createdById).
        """
        query = text("""
            SELECT DISTINCT u.id
            FROM User u
            LEFT JOIN Timesheet t ON u.id = t.createdById 
                AND t.date >= :start_date 
                AND t.date <= :end_date
            WHERE t.id IS NULL
            AND u.workspaceId = 3
            AND u.active = 1
        """)
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()
        return [row.id for row in result]

    def get_weekly_timesheets_for_report(self, start_date: date, end_date: date) -> List[dict]:
        """
        Fetch timesheets for weekly report with specific columns.
        Returns raw data as dictionaries for Excel export.
        """
        query = text("""
            SELECT 
                t.date,
                t.duration,
                t.description,
                t.taskId,
                task.name AS taskName,
                t.projectId,
                project.name AS projectName,
                t.approved,
                t.approvedById,
                approver.name AS approvedByName,
                t.rejected,
                t.rejectedById,
                rejecter.name AS rejectedByName,
                t.rejectedAt,
                t.rejectionNote,
                t.status,
                t.createdById,
                creator.name AS userName
            FROM Timesheet t
            LEFT JOIN Task task ON t.taskId = task.id AND task.workspaceId = 3
            LEFT JOIN Project project ON t.projectId = project.id AND project.workspaceId = 3
            LEFT JOIN User creator ON t.createdById = creator.id
            LEFT JOIN User approver ON t.approvedById = approver.id
            LEFT JOIN User rejecter ON t.rejectedById = rejecter.id
            WHERE t.date >= :start_date
            AND t.date < :end_date
            AND creator.workspaceId = 3
            ORDER BY t.date
        """)
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()
        
        def format_duration(seconds):
            """Convert seconds to human-readable format (e.g., '8 hrs', '30 mins', '2 hrs 15 mins')"""
            hours = seconds / 3600
            
            if hours >= 1:
                full_hours = int(hours)
                remaining_minutes = int((hours - full_hours) * 60)
                
                if remaining_minutes > 0:
                    return f"{full_hours} hrs {remaining_minutes} mins"
                else:
                    return f"{full_hours} hrs"
            else:
                minutes = int(seconds / 60)
                return f"{minutes} mins"
            # Convert to list of dictionaries

        return [
            {
                "date": row.date,
                "userName": row.userName,
                "duration": format_duration(row.duration),
                "description": row.description,
                #"taskId": row.taskId,
                "taskName": row.taskName,
                #"projectId": row.projectId,
                "projectName": row.projectName,
                "approved": row.approved,
                #"approvedById": row.approvedById,
                "approvedByName": row.approvedByName,
                "rejected": row.rejected,
                #"rejectedById": row.rejectedById,
                "rejectedByName": row.rejectedByName,
                "rejectedAt": row.rejectedAt,
                "rejectionNote": row.rejectionNote,
                "status": row.status,
                #"userId": row.createdById,
                
            }
            for row in result
        ]
    
    def get_weekly_summary_for_report(self, start_date: date, end_date: date) -> List[dict]:
        """
        Fetch aggregated weekly data grouped by user and project.
        Includes idle timesheets (no project) and leave projects.
        """
        query = text("""
            SELECT 
                creator.id AS userId,
                creator.name AS userName,
                project.id AS projectId,
                COALESCE(project.name, 'Idle') AS projectName,
                COALESCE(project.billable, 0) AS billable,
                GROUP_CONCAT(DISTINCT task.name ORDER BY task.name SEPARATOR ', ') AS taskNames,
                SUM(t.duration) AS totalWorkedSeconds,
                GROUP_CONCAT(t.description ORDER BY t.date SEPARATOR ' | ') AS allDescriptions,
                COUNT(t.id) AS timesheetCount,
                (
                    SELECT ra.duration 
                    FROM ResourceAllocation ra 
                    WHERE ra.createdById = creator.id 
                    AND ra.projectId = project.id 
                    LIMIT 1
                ) AS allocatedHours
            FROM Timesheet t
            LEFT JOIN Task task ON t.taskId = task.id AND task.workspaceId = 3
            LEFT JOIN Project project ON t.projectId = project.id AND project.workspaceId = 3
            INNER JOIN User creator ON t.createdById = creator.id
            WHERE t.date >= :start_date
            AND t.date < :end_date
            AND creator.workspaceId = 3
            AND creator.active = 1
            GROUP BY creator.id, creator.name, project.id, project.name, project.billable
            ORDER BY creator.name, project.name
        """)
        result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()

        LEAVE_KEYWORDS = LEAVE_PROJECT_KEYWORDS

        def format_duration(seconds):
            if not seconds:
                return "0 hrs"
            hours = seconds / 3600
            full_hours = int(hours)
            remaining_minutes = int((hours - full_hours) * 60)
            if remaining_minutes > 0:
                return f"{full_hours} hrs {remaining_minutes} mins"
            return f"{full_hours} hrs"

        def format_allocated(seconds):
            if not seconds:
                return "N/A"
            hours = seconds / 3600
            full_hours = int(hours)
            remaining_minutes = int((hours - full_hours) * 60)
            if remaining_minutes > 0:
                return f"{full_hours} hrs {remaining_minutes} mins"
            return f"{full_hours} hrs"

        def get_row_type(project_name: str) -> str:
            """Classify the row as 'leave', 'idle', or 'work'."""
            name = (project_name or "").strip().lower()
            if not name or name == "idle":
                return "idle"
            if any(kw in name for kw in LEAVE_KEYWORDS):
                return "leave"
            return "work"

        return [
            {
                "userId": row.userId,
                "userName": row.userName,
                "projectId": row.projectId,
                "projectName": (row.projectName or "Idle").strip(),
                "billable": bool(row.billable),
                "taskNames": row.taskNames or "N/A",
                "totalWorkedSeconds": row.totalWorkedSeconds or 0,
                "totalWorkedFormatted": format_duration(row.totalWorkedSeconds or 0),
                "allDescriptions": row.allDescriptions or "",
                "timesheetCount": row.timesheetCount,
                "allocatedHours": format_allocated(row.allocatedHours),
                "rowType": get_row_type(row.projectName),  # 'work', 'leave', or 'idle'
            }
            for row in result
        ]
    
    def get_project_info(self, start_date: date, end_date: date) -> List[dict]:
        query = text("""
            SELECT 
                p.id AS projectId,
                p.name AS projectName,
                p.billable AS billable,
                p.pmId,
                u.name AS pmName,
                (SELECT s.name FROM Status s WHERE s.id = p.statusId LIMIT 1) AS statusName,
                SUM(t.duration) AS totalWorkedSeconds,
                SUM(CASE WHEN t.approved = 1 AND p.billable = 1 THEN t.duration ELSE 0 END) AS approvedBillableSeconds,
                SUM(CASE WHEN t.rejected = 1 THEN t.duration ELSE 0 END) AS rejectedSeconds
            FROM Timesheet t
            LEFT JOIN Project p ON t.projectId = p.id AND p.workspaceId = 3
            LEFT JOIN User u ON p.pmId = u.id AND u.workspaceId = 3
            WHERE t.date >= :start_date
            AND t.date < :end_date
            GROUP BY p.id, p.name, p.billable, p.pmId, u.name
            ORDER BY p.name
        """)
        proj_result = self.session.execute(query, {"start_date": start_date, "end_date": end_date}).fetchall()

        project_summary = []
        for row in proj_result:
            project_summary.append({
                "projectId": row.projectId,
                "projectName": row.projectName or "Unknown",
                "billable": "Yes" if row.billable else "No",
                "pmId": row.pmId,
                "pmName": row.pmName or "",
                "statusName": row.statusName or "",
                "totalWorkedSeconds": int(row.totalWorkedSeconds or 0),
                "approvedBillableSeconds": int(row.approvedBillableSeconds or 0),
                "rejectedSeconds": int(row.rejectedSeconds or 0)
            })
        return project_summary