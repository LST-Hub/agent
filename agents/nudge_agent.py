"""
Two Teams nudges (see services/nudges.py for the rules they share):

  python main.py approval-reminders [--dry-run] [--dm-to EMAIL]
      Mondays. Each PM gets one message: hours on their projects submitted but not approved yet (last 90 days,
      older than 2 days), per project with who and since when, and a link to TaskSprint approvals.
      PM_EMAIL gets a summary of every PM's backlog. PMs in FOLLOWUP_IGNORE_PM_IDS are skipped, and so are PMs on
      IGNORE_ID unless they are in CHAT_PM_IDS.

  python main.py description-reminders [--dry-run] [--dm-to EMAIL] [--day YYYY-MM-DD] [--include-idle]
      Weekday evenings. Each person whose entries for the day have no or a very short description (under 10
      characters; leave and Idle left out, Idle kept with --include-idle) gets one message listing them.

--dry-run prints who would get what and sends nothing. --dm-to (or TEAMS_DM_TEST_RECIPIENT) is test mode.
"""

import logging
from datetime import date, timedelta
from typing import List, Optional

from config.settings import settings
from database.connection import get_db_session
from database.repositories.timesheet_repo import TimesheetRepository
from services import nudges
from utils.date_utils import get_current_date

logger = logging.getLogger(__name__)

APPROVAL_KIND = "teams_approval_reminder"
DESCRIPTION_KIND = "teams_description_reminder"


def _print(items: List[nudges.Nudge], what: str) -> None:
    import html
    import re
    for n in items:
        text = re.sub(r"<br>", "\n    ", n.html)
        text = html.unescape(re.sub(r"<[^>]+>", "", text).replace("&bull;", "-"))
        print(f"[dry run] {n.name} <{n.email or 'no email'}>: {n.summary}\n    {text}\n")
    logger.info(f"Dry run: {len(items)} {what}, nothing sent.")


class ApprovalReminderAgent:
    def __init__(self, dry_run: bool = False, dm_to: Optional[str] = None, today: Optional[date] = None,
                 email_service=None, send=None):
        self.dry_run = dry_run
        self.test_recipient = (dm_to or settings.teams_dm_test_recipient or "").strip()
        self.today = today
        self._email = email_service
        self._send = send or nudges.send

    def build(self, today: date):
        start = today - timedelta(days=nudges.APPROVAL_DAYS)
        end = today - timedelta(days=nudges.APPROVAL_GRACE_DAYS + 1)
        session = next(get_db_session())
        try:
            rows = TimesheetRepository(session).get_pending_approval_totals(start, end)
        finally:
            session.close()
        ignored = settings.get_ignore_id_list()
        skip = {i: "on IGNORE_ID" for i in set(ignored) - set(settings.get_chat_pm_ids())}
        skip.update({i: "in FOLLOWUP_IGNORE_PM_IDS" for i in settings.get_followup_ignore_pm_ids()})
        backlogs = nudges.pm_backlogs(rows, ignored, skip)
        url = f"{settings.tasksprint_url.rstrip('/')}/ws/approvals" if settings.tasksprint_url else ""
        return backlogs, nudges.approval_nudges(backlogs, url, nudges.load_active_emp()), start, end

    def email_service(self):
        if self._email is None:
            from services.email_service import EmailService
            self._email = EmailService()
        return self._email

    def run(self):
        today = self.today or get_current_date()
        backlogs, items, start, end = self.build(today)
        logger.info(f"Approval reminders: {len(items)} PM(s) with hours waiting ({start} to {end}).")
        for b in backlogs:
            if b.skipped:
                logger.info(f"No reminder for {b.pm_name} ({b.skipped}): {nudges.hours(b.seconds)} waiting.")
        if self.dry_run:
            _print(items, "approval reminder(s)")
            return items
        note = self._send(items, today, APPROVAL_KIND, test_recipient=self.test_recipient,
                          email_service=self.email_service())
        for n in items:
            logger.info(f"Approval reminder {n.name}: {n.summary} -> {n.status}")
        to = settings.get_pm_email()
        if backlogs and to:
            self.email_service().send_alert(
                to_email=to, subject=f"Timesheets waiting for approval - {today:%d-%m-%Y}",
                body=nudges.approval_summary_html(backlogs, items, start, end), is_html=True)
        logger.info(f"{len(items)} approval reminder(s). {note}")
        return items


class DescriptionReminderAgent:
    def __init__(self, dry_run: bool = False, dm_to: Optional[str] = None, day: Optional[date] = None,
                 email_service=None, send=None, include_idle: bool = False):
        self.dry_run = dry_run
        self.test_recipient = (dm_to or settings.teams_dm_test_recipient or "").strip()
        self.day = day
        self.include_idle = include_idle
        self._email = email_service
        self._send = send or nudges.send

    def build(self, day: date):
        from database.repositories.user_repo import UserRepository
        session = next(get_db_session())
        try:
            entries = TimesheetRepository(session).get_entries(day, day, limit=20000)
            db_emails = {u.id: u.email for u in UserRepository(session).get_active_users()}
        finally:
            session.close()
        by_user = nudges.short_entries(entries, settings.get_ignore_id_list(), include_idle=self.include_idle)
        return nudges.description_nudges(by_user, day, nudges.load_active_emp(), db_emails)

    def run(self):
        day = self.day or get_current_date()
        items = self.build(day)
        logger.info(f"Description reminders for {day}: {len(items)} person(s) with short or missing descriptions.")
        if self.dry_run:
            _print(items, "description reminder(s)")
            return items
        if self._email is None:
            from services.email_service import EmailService
            self._email = EmailService()
        note = self._send(items, get_current_date(), DESCRIPTION_KIND, test_recipient=self.test_recipient,
                          email_service=self._email)
        for n in items:
            logger.info(f"Description reminder {n.name}: {n.summary} -> {n.status}")
        logger.info(f"{len(items)} description reminder(s). {note}")
        return items
