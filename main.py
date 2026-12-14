"""
Main entry point for the Operations Agent.
Usage:
    python main.py daily [--dry-run] [--dm-to EMAIL]   (TIMESHEET_REMINDER_CHANNEL email|teams|both)
    python main.py weekly
    python main.py weekly-report
    python main.py project-health [--dry-run]
    python main.py daily-ops [--dry-run]
    python main.py followups [--dry-run]
    python main.py followups-list
    python main.py followups-close <id> [note]
    python main.py forecast [--dry-run]
    python main.py forecast-skills-template
    python main.py forecast-skills-import <file.csv> [--practice NAME]
    python main.py teams-allocations [--sample FILE] [--no-save]
    python main.py teams-plan-check [--dry-run] [--dm-to EMAIL]
    python main.py approval-reminders [--dry-run] [--dm-to EMAIL]   (PMs: timesheets waiting for approval)
    python main.py description-reminders [--dry-run] [--dm-to EMAIL] [--day YYYY-MM-DD] [--include-idle]
    python main.py teams-signin [--status] [--send-only]
    python main.py teams-bot [--status]           # the LST Ops Teams app endpoint (or who installed it)
    python main.py teams-app-package [--out FILE] [--version X.Y.Z]
    python main.py chat-allocations [--dry-run | --watch]   (plans from 1:1 chats with the agent -> TaskSprint)
    python main.py chat-timesheets [--dry-run] [--user EMAIL]  (evening: ask TIMESHEET_CHAT_USERS for timesheet descriptions)
    python main.py tasksprint-check [--user ID]   (log in to the TaskSprint API, read only)
    python main.py audit [--days N] [--who TEXT] [--action TEXT]   (audit log: who asked the agent what, what it sent)
    python main.py teams-signout

"""
import sys
import os
import logging
from datetime import datetime, timedelta
from agents.daily_agent import DailyAgent
from agents.weekly_agent import WeeklyAgent
from agents.weekly_report_agent import WeeklyReportAgent
from agents.weekly_billable_project_report_agent import BillableReportAgent
from agents.project_health_agent import ProjectHealthAgent
from agents.daily_operations_agent import DailyOperationsAgent
from agents.followup_agent import FollowUpAgent, list_followups, close_followup
from agents.forecast_agent import ForecastAgent, refresh_skills_template, import_skills_sheet
from agents.teams_allocation_agent import TeamsAllocationAgent
from agents.teams_plan_check_agent import TeamsPlanCheckAgent
from services.email_service import EmailService
from config.settings import settings
from utils.date_utils import get_previous_week_start_end

# Configure logging
logging.basicConfig(
    level=logging.INFO, 
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

def print_tree(startpath):
    for root, dirs, files in os.walk(startpath):
        level = root.replace(startpath, '').count(os.sep)
        indent = ' ' * 4 * (level)
        print('{}{}/'.format(indent, os.path.basename(root)))
        subindent = ' ' * 4 * (level + 1)
        for f in files:
            print('{}{}'.format(subindent, f))

def run_monday_summary():
    """Generate both reports and send one combined PM email."""
    week_start, _ = get_previous_week_start_end()

    weekly_agent = WeeklyReportAgent()
    billable_agent = BillableReportAgent()

    ws_week_start, timesheet_result, summary_result, project_result = weekly_agent.generate_weekly_timesheet_report(week_start)
    _, billable_url, billable_data, billable_bytes, billable_filename = billable_agent.generate_billable_report(week_start)

    week_end = ws_week_start + timedelta(days=6)
    total_projects = len(billable_data or [])
    total_allocated = sum(p.get("total_allocated_hours", 0) for p in (billable_data or []))
    total_worked = sum(p.get("total_worked_hours", 0) for p in (billable_data or []))
    total_approved = sum(p.get("approved_billable_hours", 0) for p in (billable_data or []))

    pm_email = settings.get_pm_email()
    if not pm_email:
        raise ValueError("PM_EMAIL environment variable is not set")

    subject = f"Weekly Reports Summary - {ws_week_start.strftime('%Y-W%U')}"
    body = f"""
    <html>
    <body>
        <h2>Weekly Reports Summary</h2>
        <p><strong>Week:</strong> {ws_week_start.strftime('%B %d, %Y')} - {week_end.strftime('%B %d, %Y')}</p>

        <h3>Timesheet Reports</h3>
        <p>Three timesheet files are attached: Weekly Timesheets, Weekly Summary, and Project Summary.</p>

        <h3>Billable Projects Report</h3>
        <p>Please find the billable projects report attached to this email.</p>

        <h3>Billable Summary</h3>
        <ul>
            <li><strong>Total Billable Projects:</strong> {total_projects}</li>
            <li><strong>Total Allocated Hours:</strong> {total_allocated:.2f}</li>
            <li><strong>Total Worked Hours:</strong> {total_worked:.2f}</li>
            <li><strong>Total Approved Billable Hours:</strong> {total_approved:.2f}</li>
            <li><strong>Overall Variance:</strong> {(total_worked - total_allocated):.2f} hours</li>
        </ul>

        <p>Best regards,<br>Operations Agent</p>
    </body>
    </html>
    """

    attachments = []
    for result in [timesheet_result, summary_result, project_result]:
        if result:
            _, excel_bytes, file_name = result
            if excel_bytes and file_name:
                attachments.append({'filename': file_name, 'data': excel_bytes})
    if billable_bytes and billable_filename:
        attachments.append({'filename': billable_filename, 'data': billable_bytes})

    ok = EmailService().send_alert(
        to_email=pm_email,
        subject=subject,
        body=body,
        is_html=True,
        attachments=attachments
    )
    if not ok:
        raise RuntimeError("Failed to send Monday summary email")

def arg_value(flag: str):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv and sys.argv.index(flag) + 1 < len(sys.argv) else None


def print_bot_status():
    """Is the LST Ops Teams app set up, how reminders go out, and who installed it."""
    from database.agent_store import get_agent_session
    from services import teams_bot as tb
    print(f"LST Ops app: {'set up' if tb.bot_configured() else 'NOT set up (BOT_APP_ID / BOT_APP_PASSWORD)'}; "
          f"TEAMS_SEND_VIA={tb.send_mode()}")
    store = get_agent_session()
    try:
        rows = tb.installs(store)
        active = [r for r in rows if r.active]
        print(f"Installed by {len(active)} person(s)" + (f", removed by {len(rows) - len(active)}" if len(rows) > len(active) else "") + ":")
        for r in rows:
            print(f"  {r.name or '?'} <{r.email}>  installed {r.installed_at:%d-%m-%Y %H:%M} UTC"
                  + ("" if r.active else "  (removed)"))
    finally:
        store.close()


def print_audit(days: int = 7, who: str = None, action: str = None):
    """Audit log rows of the last N days (UTC), newest first."""
    from datetime import timedelta
    from services.audit import search
    from utils.date_utils import get_current_date
    end = get_current_date()
    rows = search(end - timedelta(days=days - 1), end, who=who, action=action, limit=500)
    for r in rows:
        mark = "" if r["ok"] else "  FAILED"
        print(f"{r['at']}  {r['channel']:<9} {r['actor']:<34} {r['action']:<22} {r['target'][:40]:<40} "
              f"{r['result'][:70]}{mark}")
        if r["params"]:
            print(f"{'':>20}{r['params'][:200]}")
    print(f"{len(rows)} row(s).")


def main():
    if len(sys.argv) < 2:
        print("Usage: python main.py [daily|weekly|weekly-report|weekly-billable-report|project-health [--dry-run]|daily-ops [--dry-run]|followups [--dry-run]|followups-list|followups-close <id> [note]|forecast [--dry-run]|forecast-skills-template|teams-allocations [--sample FILE] [--no-save]|monday-summary|tree]")
        sys.exit(1)

    command = sys.argv[1].lower()
    from services import audit, observability
    audit.set_actor(f"agent:{command}")
    run = observability.start_job(command, " ".join(sys.argv[2:]))

    try:
        if command == "daily":
            logger.info("Running Daily Agent...")
            dm_to = sys.argv[sys.argv.index("--dm-to") + 1] if "--dm-to" in sys.argv else None
            DailyAgent(dry_run="--dry-run" in sys.argv, dm_to=dm_to).run()
        elif command == "weekly":
            logger.info("Running Weekly Agent...")
            agent = WeeklyAgent()
            agent.run()
        elif command == "weekly-report":
            logger.info("Running Weekly Report Agent...")
            agent = WeeklyReportAgent()
            agent.run()
        elif command == "weekly-billable-report":
            logger.info("Running Weekly Billable Report Agent...")
            agent = BillableReportAgent()
            agent.run()
        elif command == "project-health":
            logger.info("Running Project Health Agent...")
            agent = ProjectHealthAgent(dry_run="--dry-run" in sys.argv)
            agent.run()
        elif command == "daily-ops":
            logger.info("Running Daily Operations Agent...")
            agent = DailyOperationsAgent(dry_run="--dry-run" in sys.argv)
            agent.run()
        elif command == "followups":
            logger.info("Running Follow-up Agent...")
            agent = FollowUpAgent(dry_run="--dry-run" in sys.argv)
            agent.run()
        elif command == "followups-list":
            list_followups()
        elif command == "followups-close":
            if len(sys.argv) < 3:
                print("Usage: python main.py followups-close <id> [note]")
                sys.exit(1)
            close_followup(int(sys.argv[2]), " ".join(sys.argv[3:]))
        elif command == "forecast":
            logger.info("Running Forecast Agent...")
            agent = ForecastAgent(dry_run="--dry-run" in sys.argv)
            agent.run()
        elif command == "forecast-skills-template":
            refresh_skills_template()
        elif command == "forecast-skills-import":
            if len(sys.argv) < 3:
                print("Usage: python main.py forecast-skills-import <file.csv> [--practice NAME]")
                sys.exit(1)
            practice = sys.argv[sys.argv.index("--practice") + 1] if "--practice" in sys.argv else None
            import_skills_sheet(sys.argv[2], practice)
        elif command == "teams-allocations":
            logger.info("Running Teams Allocation Agent...")
            sample = sys.argv[sys.argv.index("--sample") + 1] if "--sample" in sys.argv else None
            TeamsAllocationAgent(sample_path=sample, save=False if "--no-save" in sys.argv else None).run()
        elif command == "teams-plan-check":
            logger.info("Running Teams Plan Check Agent...")
            dm_to = sys.argv[sys.argv.index("--dm-to") + 1] if "--dm-to" in sys.argv else None
            TeamsPlanCheckAgent(dry_run="--dry-run" in sys.argv, dm_to=dm_to).run()
        elif command in ("approval-reminders", "description-reminders"):
            from agents.nudge_agent import ApprovalReminderAgent, DescriptionReminderAgent
            dm_to = sys.argv[sys.argv.index("--dm-to") + 1] if "--dm-to" in sys.argv else None
            if command == "approval-reminders":
                ApprovalReminderAgent(dry_run="--dry-run" in sys.argv, dm_to=dm_to).run()
            else:
                day = (datetime.strptime(sys.argv[sys.argv.index("--day") + 1], "%Y-%m-%d").date()
                       if "--day" in sys.argv else None)
                DescriptionReminderAgent(dry_run="--dry-run" in sys.argv, dm_to=dm_to, day=day,
                                         include_idle="--include-idle" in sys.argv).run()
        elif command in ("teams-signin", "teams-signout"):
            from database.agent_store import get_agent_session
            from services.teams_sender import login_status, sign_in, sign_out
            store = get_agent_session()
            try:
                if command == "teams-signout":
                    print("Signed out." if sign_out(store) else "Nobody was signed in.")
                elif "--status" in sys.argv:
                    print("Signed in as " + (login_status(store) or "nobody") + ".")
                else:
                    from services.teams_sender import SCOPES
                    who = sign_in(store, scopes=SCOPES) if "--send-only" in sys.argv else sign_in(store)
                    print(f"Teams reminders will be sent as {who}.")
            finally:
                store.close()
        elif command == "teams-bot":
            if "--status" in sys.argv:
                print_bot_status()
            else:
                from bot_server.app import serve
                serve()
        elif command == "teams-app-package":
            from bot_server.package import build
            print("Teams app package: " + build(out=arg_value("--out"), version=arg_value("--version") or "1.0.0"))
        elif command == "chat-allocations":
            from agents.chat_allocation_agent import ChatAllocationAgent, watch
            if "--watch" in sys.argv:
                watch()
            else:
                logger.info("Running Chat Allocation Agent...")
                ChatAllocationAgent(dry_run="--dry-run" in sys.argv).run()
        elif command == "chat-timesheets":
            from agents.chat_allocation_agent import ChatAllocationAgent
            logger.info("Asking for today's timesheets in the Agent chat...")
            ChatAllocationAgent(dry_run="--dry-run" in sys.argv).prompt_timesheets(only=arg_value("--user"))
        elif command == "weekly-status":
            from datetime import date as _date
            from agents.weekly_status_agent import WeeklyStatusAgent
            start = (_date.fromisoformat(sys.argv[sys.argv.index("--week-start") + 1])
                     if "--week-start" in sys.argv else None)
            agent = WeeklyStatusAgent(dry_run="--dry-run" in sys.argv, week_start=start)
            agent.check_workbook() if "--check-workbook" in sys.argv else agent.run()
        elif command == "management-report":
            from datetime import date as _date
            from agents.management_report_agent import ManagementReportAgent
            start = _date.fromisoformat(arg_value("--week-start")) if arg_value("--week-start") else None
            ManagementReportAgent(dry_run="--dry-run" in sys.argv, week_start=start,
                                  email_to=arg_value("--email-to"), dm_to=arg_value("--dm-to")).run()
        elif command == "tasksprint-check":
            from agents.chat_allocation_agent import tasksprint_check
            tasksprint_check(int(sys.argv[sys.argv.index("--user") + 1]) if "--user" in sys.argv else None)
        elif command == "audit":
            print_audit(days=int(arg_value("--days") or 7), who=arg_value("--who"), action=arg_value("--action"))
        elif command == "rag-index":
            from services import rag
            print(rag.index(full="--full" in sys.argv, days=int(arg_value("--days")) if arg_value("--days") else None))
        elif command == "ops-status":
            days = int(arg_value("--days") or 7)
            if "--check" in sys.argv:
                missed = observability.check()
                print(f"{len(missed)} missed scheduled job(s): " + ", ".join(m["command"] for m in missed)
                      if missed else "No missed scheduled jobs.")
            elif "--send" in sys.argv:
                if not observability.send_status(days):
                    raise RuntimeError("Ops summary not sent (OPS_ALERT_TO empty or email failed)")
            else:
                print(observability.status_text(observability.collect(days)))
        elif command == "monday-summary":
            logger.info("Running Monday Summary Orchestrator...")
            run_monday_summary()
        elif command == "tree":
            print_tree(".")
        else:
            print(f"Unknown command: {command}")
            print("Available commands: daily, weekly, weekly-report, weekly-billable-report, project-health, daily-ops, followups, followups-list, followups-close, forecast, forecast-skills-template, teams-allocations, teams-plan-check, approval-reminders, description-reminders, teams-signin, teams-signout, teams-bot, teams-app-package, chat-allocations, chat-timesheets, tasksprint-check, audit, weekly-status, management-report, ops-status, rag-index, monday-summary, tree")
            sys.exit(1)
    except Exception as e:
        logger.error(f"Error executing {command} agent: {e}", exc_info=True)
        if command != "ops-status":
            observability.end_job(run, e)
        sys.exit(1)
    if command != "ops-status":
        observability.end_job(run)

if __name__ == "__main__":
    main()
