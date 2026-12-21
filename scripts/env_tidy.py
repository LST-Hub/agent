"""
Put .env in order: settings grouped by what they are for, each with a one-line comment. Every value is kept
exactly as it is (the text after "=" is copied byte for byte); the file's old comments are dropped (the backup
keeps them). Nothing is printed except setting names, so passwords and keys never show.

Usage (stdlib only, runs on the host):
    python3 scripts/env_tidy.py            # preview: the new layout with values hidden
    python3 scripts/env_tidy.py --write    # back up .env to .env.bak-<time> (same permissions), then rewrite it
    ... --file PATH                        # another .env file

Settings not in the catalog below go to "Other" at the end, unchanged. Add new settings to SECTIONS.
"""

import os
import shutil
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(ROOT, ".env")

# (section title, [(key, what it is for)]) in the order they are written. [secret] = never share or print.
SECTIONS = [
    ("TaskSprint (the PM tool)", [
        ("DATABASE_URL", "[secret] TaskSprint MySQL, read only: every report and chat lookup reads it"),
        ("TASKSPRINT_URL", "TaskSprint web/API address: the only way the agent writes (as the agent account)"),
        ("TASKSPRINT_AGENT_EMAIL", "Login of the agent account (user 116) for TaskSprint API writes"),
        ("TASKSPRINT_AGENT_PASSWORD", "[secret] Password of the agent account"),
    ]),
    ("Agent database (agent-db, PostgreSQL: chat state, audit log, costs, search index)", [
        ("AGENT_DB_PASSWORD", "[secret] Password the agent-db container is created with"),
        ("AGENT_DATABASE_URL", "[secret] Connection string to agent-db (uses the password above)"),
    ]),
    ("Microsoft 365 app (Graph): email by Graph, SharePoint", [
        ("TENANT_ID", "Microsoft 365 tenant (directory) ID"),
        ("CLIENT_ID", "App registration used for Graph email and SharePoint"),
        ("CLIENT_SECRET", "[secret] Secret of that app registration"),
        ("SITE_ID", "SharePoint site for the older Excel report uploads"),
        ("DRIVE_ID", "SharePoint document library for the older Excel report uploads"),
        ("FILE_NAME", "Excel file name for the older report uploads"),
        ("TABLE_NAME", "Excel table name for the older report uploads"),
        ("WEEKLY_STATUS_WORKBOOK_URL", "SharePoint workbook the weekly-status report adds a tab to"),
    ]),
    ("Email", [
        ("EMAIL_TRANSPORT", "smtp or graph: how email is sent"),
        ("EMAIL_FROM", "Sender address shown on agent emails"),
        ("EMAIL_SERVICE", "Mail service name for SMTP"),
        ("EMAIL_SERVER_HOST", "SMTP server"),
        ("EMAIL_SERVER_PORT", "SMTP port"),
        ("EMAIL_SERVER_SECURE", "true = SSL from the start (port 465); false = STARTTLS (587)"),
        ("EMAIL_SERVER_USER", "SMTP login"),
        ("EMAIL_SERVER_PASSWORD", "[secret] SMTP password"),
        ("GRAPH_SENDER_MAILBOX", "Mailbox that sends when EMAIL_TRANSPORT=graph"),
        ("EMAIL_SEND_DELAY_SECONDS", "Pause between emails (mail server limits)"),
        ("EMAIL_MAX_PER_RUN", "Most emails one run may send"),
        ("EMAIL_FALLBACK", "on = email when Teams cannot deliver a reminder/summary/alert; off (default) = Teams only"),
    ]),
    ("Teams: signed-in account and reminders", [
        ("TEAMS_TOKEN_KEY", "[secret] Encrypts the signed-in Teams account's token in agent-db"),
        ("TEAMS_CHAT_ID", "The old Teams allocation group chat (read only with TEAMS_GROUP_PLANS=on)"),
        ("TEAMS_GROUP_PLANS", "on = the 11:00 check also reads the allocation group; off (default) = 1:1 chat plans only"),
        ("TEAMS_SEND_VIA", "user = signed-in account; auto = LST Ops app if installed, else account; bot = app only"),
        ("TIMESHEET_REMINDER_CHANNEL", "10:00 missing-timesheet reminders: email, teams or both"),
        ("TEAMS_LOOKBACK_DAYS", "Days of the Teams group chat read for plans"),
    ]),
    ("Teams: LST Ops app (bot)", [
        ("BOT_HOST", "Public host name Teams sends app messages to (https://BOT_HOST/api/messages)"),
        ("BOT_APP_ID", "The bot's app ID (Teams Developer Portal / Azure Bot)"),
        ("BOT_APP_PASSWORD", "[secret] The bot's client secret"),
        ("BOT_APP_TYPE", "SingleTenant (default, Developer Portal bots) or MultiTenant (old registrations)"),
        ("BOT_SUGGESTIONS", "on (default) = 3 role-based quick-reply buttons on every app reply; off = none"),
        ("BOT_TENANT_ID", "Tenant of the bot (default TENANT_ID)"),
        ("BOT_APP_WEBSITE", "Website link in the Teams app package"),
    ]),
    ("OpenAI (AI answers, plan reading, reports, search)", [
        ("OPENAI_API_KEY", "[secret] OpenAI API key"),
        ("OPENAI_ASSISTANT_MODEL", "Model for PM/management questions and the management report (default gpt-5.5)"),
        ("OPENAI_EXTRACTION_MODEL", "Model for reading plans, timesheets and the rest (default gpt-5.4-mini)"),
        ("OPENAI_SIMPLE_MODEL", "Model for short plain PM questions when AI_ROUTER=on"),
        ("OPENAI_FALLBACK_MODEL", "Model tried once when the main one fails (rate limit, timeout)"),
        ("OPENAI_REASONING_EFFORT", "GPT-5 reasoning effort (default none = fastest)"),
        ("AI_ROUTER", "on = send simple PM questions to the cheaper model; off (default)"),
        ("LOOKUP_CACHE_SECONDS", "How long the PM assistant reuses TaskSprint lookups (default 120, 0 = off)"),
        ("OPENAI_DAILY_BUDGET_USD", "AI stops for the rest of the UTC day past this cost (0 = no limit)"),
        ("PM_AGENT", "tools (default) = one AI reads every PM message; rules = the older keyword rules"),
        ("GUARDRAILS", "off turns off the personal-data / prompt-injection filters (tests only)"),
        ("GUARDRAIL_EMAIL_DOMAINS", "Email domains the AI may see (default lstconsultancy.com)"),
        ("CHAT_RATE_LIMIT_PER_HOUR", "Most Agent chat messages per person per hour (default 60)"),
        ("RAG", "off turns off 'who worked on X' search over timesheet descriptions"),
        ("RAG_EMBED_MODEL", "Embedding model for that search"),
        ("RAG_DIMENSIONS", "Embedding size for that search"),
        ("RAG_WINDOW_DAYS", "Days the nightly search index re-checks"),
    ]),
    ("Who uses the Agent chat and what they may do", [
        ("CHAT_ALLOCATION_USERS", "Emails who may use the Agent chat / LST Ops app (plans, my tasks, questions)"),
        ("TIMESHEET_CHAT_USERS", "Emails who get the 18:00 timesheet card and may send 'timesheet'"),
        ("TIMESHEET_CHAT_MODE", "submit (default) = timesheets go for approval; draft = saved as Draft"),
        ("TIMESHEET_CHAT_DAYS_BACK", "days back the chat may fill a timesheet (default 7); same as TaskSprint's "
                                     "AGENT_TIMESHEET_DAYS_BACK"),
        ("CHAT_MANAGER_IDS", "TaskSprint user IDs of management: all projects, people edits, offboarding, clients"),
        ("CHAT_CHANGE_PM_IDS", "PM user IDs allowed to change TaskSprint from the chat (add/remove/edit/new project...)"),
        ("CHAT_PM_IDS", "PMs on IGNORE_ID who still get PM requests and approval reminders"),
    ]),
    ("People left out", [
        ("IGNORE_ID", "TaskSprint user IDs left out of every report, reminder and timesheet check"),
        ("TEAMS_PLAN_IGNORE_IDS", "User IDs not expected to post a daily plan"),
        ("FOLLOWUP_IGNORE_PM_IDS", "PM IDs who get no follow-ups or approval reminders"),
    ]),
    ("Who receives reports and alerts", [
        ("PM_EMAIL", "The 11:00 plan-check summary (and older summary reports)"),
        ("SUMMARY_VIA", "teams (default), email or both: how the plan-check and weekly ops summaries go"),
        ("MANAGEMENT_REPORT_TO", "Monday Management Intelligence Report (empty = PM_EMAIL)"),
        ("MANAGEMENT_REPORT_VIA", "email, teams (LST Ops app cards) or both"),
        ("WEEKLY_STATUS_TO", "Weekly project status draft (empty = PM_EMAIL)"),
        ("OPS_ALERT_TO", "Failed / missed job alerts and the Monday ops summary"),
    ]),
    ("Test mode (set = messages go to these people instead of the real ones; empty = live)", [
        ("EMAIL_TEST_RECIPIENT", "Every email goes here instead (the real recipients are named in it)"),
        ("FOLLOWUP_TEST_RECIPIENT", "Only the PM follow-up emails go here"),
        ("TEAMS_DM_TEST_RECIPIENT", "Teams reminders, remind, summaries and the Monday report cards go here"),
        ("CHAT_PM_TEST_RECIPIENT", "PM requests from the chat ('please add X') go here; wins over the one above"),
    ]),
    ("LST Ops connector for claude.ai (MCP server)", [
        ("MCP_HOST", "Public host name of the connector"),
        ("MCP_BASE_URL", "Public base URL of the connector"),
        ("MCP_AZURE_CLIENT_ID", "Entra app registration for connector sign-in"),
        ("MCP_AZURE_CLIENT_SECRET", "[secret] Secret of that app registration"),
        ("MCP_JWT_SIGNING_KEY", "[secret] Signs the connector's sign-in tokens"),
        ("MCP_ALLOWED_USERS", "Who may use the connector (emails, @domain or *)"),
        ("MCP_SENDERS", "Who may send plan reminders from the connector"),
        ("MCP_MANAGERS", "Emails treated as management in the connector"),
    ]),
    ("Web routing (Traefik on the VPS)", [
        ("TRAEFIK_NETWORK", "Docker network Traefik uses to reach the bot and connector"),
        ("TRAEFIK_CERTRESOLVER", "Traefik certificate resolver for HTTPS"),
    ]),
    ("Report tuning and logging", [
        ("DAILY_OPS_LOOKBACK_DAYS", "Days daily-ops looks back"),
        ("HEALTH_INACTIVE_DAYS", "Days without time before project-health flags a project"),
        ("FOLLOWUP_REMINDER_DAYS", "Days between PM follow-up reminders"),
        ("LOG_LEVEL", "INFO (default) or DEBUG"),
    ]),
]


def parse(lines):
    """[(key, raw line)] for every setting; comments and blank lines are left out."""
    out = []
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key = s.split("=", 1)[0].strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        out.append((key, line.rstrip("\r\n")))
    return out


def build(settings):
    """The new file text, and the keys that went to Other."""
    raw = {}
    for key, line in settings:
        raw.setdefault(key, line)                 # a key twice: the first one counts, like env_list.py
    known = {k for _, items in SECTIONS for k, _ in items}
    out = ["# LST Ops agent settings. Grouped by purpose; [secret] values must never be shared or printed.",
           "# Non-secret ones can be changed with: python3 scripts/env_list.py get|set|add|remove KEY ...",
           "# Code reads these when a container starts: recreate chat / bot / mcp after a change.", ""]
    for title, items in SECTIONS:
        present = [(k, d) for k, d in items if k in raw]
        if not present:
            continue
        out.append("# " + "=" * 78)
        out.append(f"# {title}")
        out.append("# " + "=" * 78)
        for key, desc in present:
            out.append(f"# {desc}")
            out.append(raw[key])
        out.append("")
    other = [k for k in raw if k not in known]
    if other:
        out += ["# " + "=" * 78, "# Other (not in scripts/env_tidy.py yet)", "# " + "=" * 78]
        out += [raw[k] for k in other]
        out.append("")
    return "\n".join(out), other


def masked(text):
    lines = []
    for line in text.splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            line = f"{key}=<{'set' if value.strip().strip(chr(34)).strip(chr(39)) else 'empty'}>"
        lines.append(line)
    return "\n".join(lines)


def main():
    global ENV_FILE
    if "--file" in sys.argv:
        ENV_FILE = sys.argv[sys.argv.index("--file") + 1]
    with open(ENV_FILE, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    settings = parse(lines)
    text, other = build(settings)
    if sorted(k for k, _ in parse(text.splitlines())) != sorted({k for k, _ in settings}):
        sys.exit("Refused: the new file would not have exactly the same settings.")
    if "--write" not in sys.argv:
        print(masked(text))
        print(f"\n(preview: {len({k for k, _ in settings})} settings, values hidden"
              + (f"; Other: {', '.join(other)}" if other else "") + "). Run with --write to apply.")
        return
    backup = f"{ENV_FILE}.bak-{datetime.now():%Y%m%d-%H%M%S}"
    shutil.copy2(ENV_FILE, backup)                # copy2 keeps the permissions
    mode = os.stat(ENV_FILE).st_mode & 0o777
    with open(ENV_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.chmod(ENV_FILE, mode)
    print(f"Rewritten: {len({k for k, _ in settings})} settings in {sum(1 for t, i in SECTIONS)} groups. "
          f"Backup: {os.path.basename(backup)}" + (f". Other: {', '.join(other)}" if other else ""))


if __name__ == "__main__":
    main()
