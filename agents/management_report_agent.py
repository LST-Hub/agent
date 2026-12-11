"""
management-report: the Weekly Management Intelligence Report, emailed to MANAGEMENT_REPORT_TO (default PM_EMAIL).

  python main.py management-report [--dry-run] [--week-start YYYY-MM-DD] [--email-to EMAIL]

Mondays it reports the previous Monday-Friday (from Friday on: the current week). --dry-run writes the HTML to ./out
(REPORT_DIR) and sends nothing; --email-to sends only to that address (a test) and does not save the week's
snapshot. Reads TaskSprint only; the snapshot of a sent report is kept in agent-db (management_report_snapshots)
so next week's "previous week" column matches it. See services/management_report.py for the rules.
"""

import json
import logging
from datetime import date, timedelta
from typing import Dict, List, Optional

from config.settings import settings
from database.connection import get_db_session
from database.repositories.project_repo import ProjectRepository
from database.repositories.task_repo import TaskRepository
from database.repositories.timesheet_repo import TimesheetRepository
from database.repositories.user_repo import UserRepository
from services import management_report as mr
from services import weekly_status as ws
from services.email_service import EmailService
from utils.date_utils import get_current_date, is_floater_holiday, is_holiday, is_weekend
from utils.reports import report_path

logger = logging.getLogger(__name__)
SYSTEM_ACCOUNTS = {114, 115, 116}         # Operations Agent, LST Operations Manager, the agent account


class ManagementReportAgent:
    def __init__(self, dry_run: bool = False, week_start: Optional[date] = None, email_to: Optional[str] = None,
                 writer=None, load=None, store=None, send=None):
        self.dry_run, self.week_start, self.email_to = dry_run, week_start, email_to
        self._writer, self._load, self._store, self._send = writer, load, store, send

    # ------------------------------------------------------------ data

    def load(self, monday: date, friday: date, today: date) -> Dict:
        """Everything the report needs from TaskSprint (read-only)."""
        if self._load is not None:                # tests
            return self._load(monday, friday)
        from services.project_health_service import ProjectHealthService
        first = monday - timedelta(weeks=mr.TREND_WEEKS - 1)
        session = next(get_db_session())
        try:
            entries = TimesheetRepository(session).get_entries(first, friday, limit=100000)
            this_week: Dict[int, float] = {}
            for e in entries:
                if monday <= mr._day(e["date"]) <= friday:
                    this_week[e["projectId"]] = this_week.get(e["projectId"], 0) + int(e["seconds"] or 0) / 3600
            all_projects = ProjectRepository(session).get_projects_for_matching()
            ids = sorted({p["id"] for p in all_projects if p.get("active")} | set(this_week))
            details = ProjectRepository(session).get_project_details(ids)
            projects = ws.pick_projects(details, this_week, ws.load_config())
            tasks = TaskRepository(session).get_project_tasks([p["id"] for p in projects])
            health = {h.project_id: h for h in ProjectHealthService(
                session, estimated_time_unit=settings.estimated_time_unit,
                inactive_days=settings.health_inactive_days).check_all(today)}
            users = UserRepository(session).get_active_users()
            day_totals = TimesheetRepository(session).get_user_day_submitted_totals(monday, friday)
        finally:
            session.close()
        return {"entries": entries, "projects": projects, "tasks": tasks, "health": health,
                "users": {u.id: u.name for u in users}, "day_totals": day_totals}

    def _store_session(self):
        if self._store is not None:
            return self._store
        from database.agent_store import get_agent_session
        return get_agent_session()

    def previous_snapshot(self, monday: date) -> Dict:
        try:
            from database.agent_store import ManagementReportSnapshot
            store = self._store_session()
            row = store.query(ManagementReportSnapshot).filter_by(week_start=monday - timedelta(weeks=1)).first()
            return json.loads(row.data) if row else {}
        except Exception as exc:                # never stop the report for the snapshot
            logger.warning(f"Previous management report snapshot not read: {exc}")
            return {}

    def save_snapshot(self, report) -> None:
        try:
            from database.agent_store import ManagementReportSnapshot
            store = self._store_session()
            row = store.query(ManagementReportSnapshot).filter_by(week_start=report.monday).first()
            if row is None:
                store.add(ManagementReportSnapshot(week_start=report.monday, data=mr.snapshot_json(report)))
            else:
                row.data = mr.snapshot_json(report)
            store.commit()
        except Exception as exc:
            logger.warning(f"Management report snapshot not saved: {exc}")

    def writer(self):
        if self._writer is None and settings.ai.api_key:
            self._writer = mr.OpenAIWriter(settings.ai.api_key, settings.ai.extraction_model,
                                           settings.ai.assistant_model)
        return self._writer

    # ------------------------------------------------------------ build and send

    def build(self, today: date):
        monday, friday = ws.report_week(today, self.week_start)
        data = self.load(monday, friday, today)
        ignored = set(settings.get_ignore_id_list()) | SYSTEM_ACCOUNTS
        users = {uid: n for uid, n in data["users"].items() if uid not in ignored and uid > 0}
        from services.project_health_service import UNIT_TO_SECONDS
        unit = UNIT_TO_SECONDS.get(settings.estimated_time_unit, 1)
        writer = self.writer()

        # per-project notes from this week's descriptions (AI), only for projects with hours
        notes: Dict[int, Dict] = {}
        waiting: Dict[str, List[Dict]] = {}
        if writer is not None:
            by_project: Dict[int, List[Dict]] = {}
            for e in data["entries"]:
                if monday <= mr._day(e["date"]) <= friday and e["userId"] not in ignored:
                    by_project.setdefault(e["projectId"], []).append(e)
            for p in data["projects"]:
                got = writer.project(p["name"], by_project.get(p["id"], [])) if by_project.get(p["id"]) else None
                if got:
                    notes[p["id"]] = got
                    if got.get("client_waiting"):
                        waiting[p["name"]] = got["client_waiting"]

        report = mr.build_facts(monday, friday, data["entries"], data["projects"], data["health"], data["tasks"],
                                users, data["day_totals"], ignored, lambda d: is_weekend(d) or is_holiday(d),
                                is_floater_holiday, unit, previous=self.previous_snapshot(monday), summaries=notes)
        narrative = writer.narrative(mr.facts_for_ai(report, waiting)) if writer is not None else None
        report.ai_used = bool(narrative)
        report.narrative = narrative or mr.fallback_narrative(report)
        return report

    def run(self):
        report = self.build(get_current_date())
        span = f"{report.monday:%d %b} - {report.friday:%d %b %Y}"
        subject = f"Weekly Management Intelligence Report ({span})"
        body = mr.render_html(report)
        if self.dry_run:
            path = report_path(f"management_report_{report.monday.isoformat()}.html")
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"<html><head><meta charset='utf-8'><title>{subject}</title></head><body>{body}</body></html>")
            logger.info(f"Dry run: management report for {span} written to {path} "
                        f"({len(report.projects)} projects, {len(report.people)} people, AI: {report.ai_used}).")
            return path
        to = [self.email_to] if self.email_to else settings.get_management_report_to()
        if not to:
            raise ValueError("MANAGEMENT_REPORT_TO (or PM_EMAIL) is not set")
        send = self._send or (lambda **kw: EmailService().send_alert(**kw))
        if not send(to_email=to, subject=subject, body=body, is_html=True):
            raise RuntimeError("Failed to send the management report")
        if not self.email_to:                     # a test send does not become "what was reported"
            self.save_snapshot(report)
        logger.info(f"Management report for {span} sent to {', '.join(to)}.")
        return to
