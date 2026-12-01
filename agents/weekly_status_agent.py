"""
weekly-status: the Weekly Project Status Report drafted from TaskSprint, as an Excel file emailed to
WEEKLY_STATUS_TO (default PM_EMAIL) for the PM to complete and send on to management.

  python main.py weekly-status [--dry-run] [--week-start YYYY-MM-DD] [--check-workbook]

With WEEKLY_STATUS_WORKBOOK_URL set, the week is added as a new tab (e.g. "23Nov - 27Nov") to the PM's workbook on
SharePoint (columns in the order of its newest tab; an existing tab is never changed) and the email links to it;
otherwise, or if that fails, the Excel file is attached.
--dry-run writes the Excel file (and the email preview) to ./out and only reads the workbook.
--check-workbook only reads the workbook: name, tabs, columns of the newest tab.
Reads TaskSprint only. See services/weekly_status.py for the columns and rules.
"""

import html
import logging
from collections import defaultdict
from datetime import date
from typing import Dict, List, Optional

from config.settings import settings
from database.connection import get_db_session
from database.repositories.project_repo import ProjectRepository
from database.repositories.task_repo import TaskRepository
from database.repositories.timesheet_repo import TimesheetRepository
from services import weekly_status as ws
from services.email_service import EmailService
from utils.date_utils import get_current_date
from utils.reports import report_path

logger = logging.getLogger(__name__)


class WeeklyStatusAgent:
    def __init__(self, dry_run: bool = False, week_start: Optional[date] = None, summarise=None, health=None,
                 open_workbook=None):
        self.dry_run = dry_run
        self._open_workbook = open_workbook
        self.week_start = week_start
        self._summarise = summarise
        self._health = health

    def build(self, today: date):
        """(rows, monday, friday) for the report week."""
        monday, friday = ws.report_week(today, self.week_start)
        session = next(get_db_session())
        try:
            all_projects = ProjectRepository(session).get_projects_for_matching()
            entries = TimesheetRepository(session).get_entries(monday, friday, limit=20000)
            booked: Dict[int, float] = defaultdict(float)
            for e in entries:
                booked[e["projectId"]] += int(e["seconds"] or 0) / 3600
            ids = sorted({p["id"] for p in all_projects if p.get("active")} | set(booked))
            details = ProjectRepository(session).get_project_details(ids)
            projects = ws.pick_projects(details, booked, ws.load_config())
            tasks = TaskRepository(session).get_project_tasks([p["id"] for p in projects])
        finally:
            session.close()

        ignored = set(settings.get_ignore_id_list())
        entries_by_project: Dict[int, List[Dict]] = defaultdict(list)
        for e in entries:
            if e["userId"] not in ignored:
                entries_by_project[e["projectId"]].append(e)
        tasks_by_project: Dict[int, List[Dict]] = defaultdict(list)
        for t in tasks:
            tasks_by_project[t["projectId"]].append(t)
        health = self._health_by_name()
        rows = ws.build_rows(projects, entries_by_project, tasks_by_project, health, friday, self._summariser())
        return rows, monday, friday

    def _summariser(self):
        if self._summarise is None and settings.ai.api_key:
            self._summarise = ws.OpenAISummariser(settings.ai.api_key, settings.ai.extraction_model)
        return self._summarise

    def _health_by_name(self) -> Dict[str, Dict]:
        if self._health is not None:
            return self._health
        try:
            from mcp_server import tools
            return {p["project"]: p for p in tools.project_health().get("projects", [])}
        except Exception as exc:
            logger.warning(f"Project health not available for the weekly status: {exc}")
            return {}

    def _workbook(self):
        if self._open_workbook is not None:                # tests
            return self._open_workbook()
        from services.sharepoint_workbook import WorkbookClient, graph_token
        return WorkbookClient(settings.weekly_status_workbook_url,
                              lambda: graph_token(settings.tenant_id, settings.client_id, settings.client_secret)).open()

    def check_workbook(self) -> None:
        """Read only: can the agent open the workbook, which tabs are there, which columns the newest one has."""
        book = self._workbook()
        print(f"Workbook: {book.name}\n{book.web_url}")
        print("Tabs: " + ", ".join(book.sheets()))
        print("Columns of the newest report tab: " + " | ".join(book.latest_headers()))

    def run(self):
        today = get_current_date()
        rows, monday, friday = self.build(today)
        span = f"{monday:%d %b} - {friday:%d %b %Y}"
        tab = ws.week_tab(monday, friday)
        subject = f"Weekly Project Status Report ({span}) - draft"
        data = ws.to_excel(rows, subject)
        filename = f"Weekly_Project_Status_Report_{monday:%d%b}-{friday:%d%b%Y}.xlsx"

        if self.dry_run:
            path = report_path(filename)
            with open(path, "wb") as f:
                f.write(data)
            with open(report_path(f"weekly_status_{monday.isoformat()}.html"), "w", encoding="utf-8") as f:
                f.write(email_body(rows, span))
            logger.info(f"Dry run: {len(rows)} projects, report written to {path}")
            if settings.weekly_status_workbook_url:          # read only: show where the tab would go
                book = self._workbook()
                columns = align_columns(book.latest_headers())
                logger.info(f"Dry run: would add tab '{tab}' to {book.name} (tabs now: {', '.join(book.sheets())}) "
                            f"with columns: {' | '.join(columns)}")
            return path

        workbook_note, attach = "", True
        if settings.weekly_status_workbook_url:
            try:
                book = self._workbook()
                columns = align_columns(book.latest_headers())
                result = book.add_tab(tab, columns, [[r.values.get(c, "") for c in columns] for r in rows], ws.WIDTHS)
                link = html.escape(book.web_url)
                if result == "added":
                    workbook_note = (f"<p>Added as the new tab <b>{html.escape(tab)}</b> in "
                                     f"<a href=\"{link}\">{html.escape(book.name)}</a>; please complete it there.</p>")
                    attach = False
                else:
                    workbook_note = (f"<p>The tab <b>{html.escape(tab)}</b> already exists in "
                                     f"<a href=\"{link}\">{html.escape(book.name)}</a>, so it was not changed; "
                                     "the draft is attached instead.</p>")
                logger.info(f"Weekly status workbook: tab '{tab}' {result}.")
            except Exception as exc:                      # never lose the report: fall back to the attachment
                logger.error(f"Weekly status workbook not updated: {exc}")
                workbook_note = ("<p>The new tab could not be added to the SharePoint workbook "
                                 f"({html.escape(str(exc))}); the draft is attached instead.</p>")

        to = settings.get_weekly_status_to()
        if not to:
            raise ValueError("WEEKLY_STATUS_TO (or PM_EMAIL) is not set")
        ok = EmailService().send_alert(to_email=to, subject=subject, body=email_body(rows, span, workbook_note),
                                       is_html=True,
                                       attachments=[{"filename": filename, "data": data}] if attach else None)
        if not ok:
            raise RuntimeError("Failed to send the weekly status report")
        logger.info(f"Weekly status report sent ({len(rows)} projects).")


def align_columns(their_headers):
    from services.sharepoint_workbook import align_to_headers
    return align_to_headers(ws.COLUMNS, their_headers)


def email_body(rows, span: str, workbook_note: str = "") -> str:
    e = lambda v: html.escape(str(v), quote=False)  # noqa: E731
    v = [r.values for r in rows]
    booked = sum(float(x["No of hours booked in TS"] or 0) for x in v)
    not_approved = [x["Project Name"] for x in v if str(x["All Hours Approved/Rejected in TaskSprint?"]).startswith("no (")]
    at_risk = [x["Project Name"] for x in v if x["Current Status"] == "At Risk"]
    lines = [f"<p>Hello,</p><p>The draft <b>Weekly Project Status Report ({e(span)})</b> is ready: "
             f"{len(v)} projects, {booked:g} h booked in TaskSprint.</p>" + (workbook_note or "<p>It is attached.</p>"),
             "<p>Filled from TaskSprint: PM, project type, status, hours booked, approved billable hours, approval "
             "state and upcoming task end dates. Weekly Report, Deliverables and Blockers marked <i>Draft:</i> are "
             "written by AI from the week's timesheet descriptions; please check them and add blockers, milestones, "
             "comments and remarks before sending it on.</p>"]
    if not_approved:
        lines.append(f"<p><b>Hours not approved yet</b> ({len(not_approved)}): {e(', '.join(not_approved))}</p>")
    if at_risk:
        lines.append(f"<p><b>At risk</b> (over estimate or past end date): {e(', '.join(at_risk))}</p>")
    lines.append("<p>The <i>Agent checks</i> column lists data problems per project. "
                 "This is an automated draft from the operations agent.</p>")
    return "".join(lines)
