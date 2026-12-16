"""
management-report: the Weekly Management Intelligence Report for MANAGEMENT_REPORT_TO (default PM_EMAIL), by
email or as cards in the LST Ops Teams app (MANAGEMENT_REPORT_VIA = email | teams | both; with teams, people who
have not installed the app get the email).

  python main.py management-report [--dry-run] [--week-start YYYY-MM-DD] [--email-to EMAIL] [--dm-to EMAIL]

Mondays it reports the previous Monday-Friday (from Friday on: the current week). --dry-run writes the HTML (and the
Teams cards as JSON) to ./out (REPORT_DIR) and sends nothing; --email-to emails only that address and --dm-to sends
the cards only to that person in the app (tests): neither saves the week's snapshot. A sent report's cards are kept
in agent-db (management_report_cards) so management can send "management report" in the Agent chat. Reads TaskSprint only; the snapshot of a sent report is kept in agent-db (management_report_snapshots)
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
                 writer=None, load=None, store=None, send=None, dm_to: Optional[str] = None, teams=None):
        self.dry_run, self.week_start, self.email_to, self.dm_to = dry_run, week_start, email_to, dm_to
        self._writer, self._load, self._store, self._send, self._teams = writer, load, store, send, teams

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

    def save_cards(self, report, cards) -> None:
        """Keep the cards so management can ask for the report in the Agent chat."""
        try:
            from database.agent_store import ManagementReportCards
            store = self._store_session()
            data = json.dumps({"cards": [[c, f] for c, f in cards], "text": mr.text_summary_html(report)},
                              ensure_ascii=False)
            row = store.query(ManagementReportCards).filter_by(week_start=report.monday).first()
            if row is None:
                store.add(ManagementReportCards(week_start=report.monday, data=data))
            else:
                row.data = data
            store.commit()
        except Exception as exc:
            logger.warning(f"Management report cards not saved: {exc}")

    def teams(self):
        """The LST Ops app's sender, or None when the app is not set up."""
        if self._teams is None:
            from services.teams_bot import BotSender, bot_configured
            self._teams = BotSender(self._store_session()) if bot_configured() else False
        return self._teams or None

    def send_teams(self, recipients: List[str], cards) -> List[str]:
        """The cards to each person who installed the app; returns who could not get them."""
        app, missed = self.teams(), []
        for email in recipients:
            if app is None or not app.has(email):
                missed.append(email)
                continue
            for card, fallback in cards:
                sent = app.send_card(email, card, fallback)
                if not sent.ok:
                    logger.error(f"Management report card to {email} not sent: {sent.error}")
                    missed.append(email)
                    break
        return missed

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
        cards = mr.teams_cards(report)
        if self.dry_run:
            path = report_path(f"management_report_{report.monday.isoformat()}.html")
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"<html><head><meta charset='utf-8'><title>{subject}</title></head><body>{body}</body></html>")
            with open(path[:-5] + "_cards.json", "w", encoding="utf-8") as f:
                json.dump([c for c, _ in cards], f, ensure_ascii=False, indent=1)
            logger.info(f"Dry run: management report for {span} written to {path} "
                        f"({len(report.projects)} projects, {len(report.people)} people, AI: {report.ai_used}).")
            return path
        if self.dm_to:                            # a test in the app: nothing saved, no email
            if self.send_teams([self.dm_to], cards):
                raise RuntimeError(f"{self.dm_to} has not installed the LST Ops app (or the card was refused)")
            logger.info(f"Management report for {span} sent to {self.dm_to} in Teams (test).")
            return {"teams": [self.dm_to], "email": []}
        to = [self.email_to] if self.email_to else settings.get_management_report_to()
        if not to:
            raise ValueError("MANAGEMENT_REPORT_TO (or PM_EMAIL) is not set")
        via = "email" if self.email_to else settings.management_report_via
        email_to, in_teams = list(to), []
        if via in ("teams", "both"):
            teams_to = to
            test_to = (settings.teams_dm_test_recipient or "").strip()
            if test_to:                           # Teams test mode, like every other Teams message
                logger.info(f"Test mode (TEAMS_DM_TEST_RECIPIENT): the cards go to {test_to}, not {', '.join(to)}")
                teams_to = [test_to]
            missed = self.send_teams(teams_to, cards)
            in_teams = [e for e in teams_to if e not in missed]
            if via == "teams":
                from services.teams_bot import email_fallback
                email_to = (missed if test_to else [e for e in to if e in missed]) if email_fallback() else []
                if missed:
                    logger.info(f"Not in the LST Ops app, so by email: {', '.join(missed)}")
        if email_to:
            send = self._send or (lambda **kw: EmailService().send_alert(**kw))
            if not send(to_email=email_to, subject=subject, body=body, is_html=True):
                raise RuntimeError("Failed to send the management report")
        if not self.email_to:                     # a test send does not become "what was reported"
            self.save_snapshot(report)
            self.save_cards(report, cards)
        logger.info(f"Management report for {span} sent: Teams {', '.join(in_teams) or '-'}; "
                    f"email {', '.join(email_to) or '-'}.")
        return email_to if via == "email" else {"teams": in_teams, "email": email_to}


# ------------------------------------------------------------------ on request from the Agent chat

_building: set = set()
_building_lock = __import__("threading").Lock()


def start_on_request(monday: date, requester: str, today: date, keep: bool, starter=None) -> bool:
    """Build the report for the week starting `monday` in the background and send it to the requester (cards in the
    LST Ops app, else a short text). keep: save the cards for the next request (complete past weeks only). False
    when this week's report is already being prepared."""
    with _building_lock:
        if monday in _building:
            return False
        _building.add(monday)
    import threading
    (starter or (lambda fn: threading.Thread(target=fn, name=f"management-report-{monday}", daemon=True).start()))(
        lambda: _build_and_send(monday, requester, today, keep))
    return True


def _build_and_send(monday: date, requester: str, today: date, keep: bool, agent=None, sender_factory=None) -> None:
    from services import audit
    try:
        with audit.acting_as(requester, "chat"):
            try:
                agent = agent or ManagementReportAgent(week_start=monday)
                report = agent.build(today)
                cards = mr.teams_cards(report)
                if keep:
                    agent.save_cards(report, cards)
                _deliver(requester, cards, mr.text_summary_html(report), sender_factory)
                audit.record("management_report", target=requester,
                             params={"week": str(monday), "on_request": True}, result="sent")
                logger.info(f"Management report for the week of {monday} sent to {requester} on request.")
            except Exception as exc:
                logger.exception(f"Management report for {requester} (week of {monday}) failed")
                try:
                    _deliver(requester, [], f"<p>Sorry, the management report for the week of {monday:%d %b %Y} "
                                            f"could not be prepared ({type(exc).__name__}). Please try again "
                                            "later.</p>", sender_factory)
                except Exception:
                    pass
    finally:
        with _building_lock:
            _building.discard(monday)


def _deliver(email: str, cards, text_html: str, sender_factory=None) -> None:
    """The cards when the person has the LST Ops app, else one text message (the signed-in account's chat)."""
    from database.agent_store import get_agent_session
    session = None
    try:
        if sender_factory is not None:
            app, other = sender_factory()
        else:
            from services.teams_bot import BotSender, bot_configured, make_sender
            session = get_agent_session()
            app = BotSender(session) if bot_configured() else None
            other = None if app is not None and app.has(email) else make_sender(session)
        if cards and app is not None and app.has(email):
            for card, fallback in cards:
                result = app.send_card(email, card, fallback)
                if not result.ok:
                    raise RuntimeError(result.error)
            return
        text = text_html + ("<p><i>Open the LST Ops app in Teams for the full report.</i></p>" if cards else "")
        result = (other or app).send(email, text)
        if not result.ok:
            raise RuntimeError(result.error)
    finally:
        if session is not None:
            session.close()
