"""
Agent-owned operational store (PostgreSQL in production).

Holds state the agent needs between runs: follow-ups sent to PMs, a log of
every notification, the day plans read from the Teams allocation chat, and the
encrypted login of the account Teams reminders are sent from, and which 1:1 chat
messages have been turned into TaskSprint allocations.
The PM tool's MySQL database stays read-only.

Tables are created on first use (create_all is idempotent). Move to Alembic
migrations once the schema starts changing.
"""

from datetime import datetime, timezone
from sqlalchemy import Column, Date, DateTime, Float, Integer, String, Text, Boolean, create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from config.settings import settings

Base = declarative_base()

# Follow-up lifecycle
STATUS_OPEN = "open"            # PM emailed, waiting for the issue to be fixed
STATUS_ESCALATED = "escalated"  # No action after the allowed emails; managers notified
STATUS_RESOLVED = "resolved"    # The issue no longer appears in the checks
STATUS_CLOSED = "closed"        # Closed manually
ACTIVE_STATUSES = (STATUS_OPEN, STATUS_ESCALATED)


def _utcnow() -> datetime:
    """Naive UTC timestamp (portable across PostgreSQL and SQLite)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class FollowUp(Base):
    __tablename__ = "followup_records"

    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, nullable=False, index=True)
    project_name = Column(String(255), nullable=False)
    pm_id = Column(Integer, index=True)
    pm_name = Column(String(255))
    pm_email = Column(String(255))
    finding_code = Column(String(64), nullable=False)
    title = Column(String(255), nullable=False)
    evidence = Column(Text)
    severity = Column(String(16))
    status = Column(String(16), nullable=False, default=STATUS_OPEN, index=True)
    emails_sent = Column(Integer, nullable=False, default=0)
    first_sent_on = Column(Date)
    last_sent_on = Column(Date)
    escalated_on = Column(Date)
    resolved_on = Column(Date)
    resolution_note = Column(Text)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)


class NotificationLog(Base):
    __tablename__ = "notification_log"

    id = Column(Integer, primary_key=True)
    kind = Column(String(32), nullable=False)       # followup, escalation
    recipients = Column(Text, nullable=False)
    subject = Column(String(255), nullable=False)
    followup_ids = Column(Text)                     # Comma-separated FollowUp ids covered by this email
    success = Column(Boolean, nullable=False)
    sent_at = Column(DateTime, nullable=False, default=_utcnow)


class TeamsPlan(Base):
    """One person, project and day from a plan posted in the Teams allocation chat."""
    __tablename__ = "teams_plans"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    user_name = Column(String(255), nullable=False)
    project_id = Column(Integer, nullable=False)
    project_name = Column(String(255), nullable=False)
    work_date = Column(Date, nullable=False, index=True)
    seconds = Column(Integer, nullable=False)
    hours_stated = Column(Boolean, nullable=False, default=True)  # False: not stated in the message, saved as 0 h
    confidence = Column(String(16), nullable=False)
    task = Column(Text)
    message_id = Column(String(64), nullable=False, index=True)   # Teams message the plan came from
    sent_at = Column(DateTime, nullable=False)
    sender = Column(String(255))
    evidence = Column(Text)
    match_note = Column(Text)
    saved_at = Column(DateTime, nullable=False, default=_utcnow)


class TeamsSenderLogin(Base):
    """The account Teams reminders are sent from (one row). Signing in again replaces it."""
    __tablename__ = "teams_sender_login"

    id = Column(Integer, primary_key=True)
    graph_user_id = Column(String(64), nullable=False)
    display_name = Column(String(255))
    upn = Column(String(255))
    refresh_token = Column(Text, nullable=False)   # Fernet-encrypted with TEAMS_TOKEN_KEY
    signed_in_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow)


class ChatAllocationMessage(Base):
    """A message from someone's 1:1 chat with the agent that chat-allocations has handled (each only once)."""
    __tablename__ = "chat_allocation_messages"

    id = Column(Integer, primary_key=True)
    message_id = Column(String(64), nullable=False, unique=True)
    user_id = Column(Integer, nullable=False, index=True)
    work_date = Column(Date, nullable=False, index=True)
    status = Column(String(16), nullable=False)   # pending, needs_fix, no_plan, confirmed, partly, failed, cancelled, nothing
    written = Column(Text)                        # rows sent to TaskSprint: project/task/seconds
    reply = Column(Text)                          # what the agent answered
    processed_at = Column(DateTime, nullable=False, default=_utcnow)
    text = Column(Text)                           # what the person wrote (for the misunderstood-messages list)
    sent_at = Column(DateTime)                    # when they wrote it (office time)


class ChatPendingPlan(Base):
    """A plan read from someone's 1:1 chat, waiting for them to reply "yes" before it goes to TaskSprint."""
    __tablename__ = "chat_pending_plans"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    work_date = Column(Date, nullable=False, index=True)
    rows = Column(Text, nullable=False)            # JSON: project/task ids and names, seconds, note
    status = Column(String(16), nullable=False)    # pending, confirmed, partly, failed, cancelled, replaced
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    decided_at = Column(DateTime)


class ChatPmRequest(Base):
    """A Teams message chat-allocations sent to a PM: add someone to a project or task (once per day each)."""
    __tablename__ = "chat_pm_requests"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    work_date = Column(Date, nullable=False, index=True)
    request_key = Column(String(255), nullable=False)    # kind:project id:task
    project_id = Column(Integer, nullable=False)
    what = Column(Text, nullable=False)                  # "add you to project X", shown to the person
    pm_id = Column(Integer)
    pm_name = Column(String(255))
    recipients = Column(Text)
    success = Column(Boolean, nullable=False)
    sent_at = Column(DateTime, nullable=False, default=_utcnow)


class ChatProjectDraft(Base):
    """A new TaskSprint project a PM is describing in the Agent chat; created after they reply yes."""
    __tablename__ = "chat_project_drafts"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)       # the PM who asked
    data = Column(Text, nullable=False)                         # JSON: the fields as written so far
    status = Column(String(16), nullable=False)                 # open, created, cancelled, failed
    project_id = Column(Integer)                                # TaskSprint id once created
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow)


class ManagementReportSnapshot(Base):
    """The numbers of a sent management report, so next week's "previous week" matches what was reported."""
    __tablename__ = "management_report_snapshots"

    id = Column(Integer, primary_key=True)
    week_start = Column(Date, nullable=False, unique=True, index=True)
    data = Column(Text, nullable=False)                         # JSON: the snapshot numbers
    created_at = Column(DateTime, nullable=False, default=_utcnow)


class ManagementReportCards(Base):
    """The latest management reports as Teams cards, so management can ask for them in the Agent chat."""
    __tablename__ = "management_report_cards"

    id = Column(Integer, primary_key=True)
    week_start = Column(Date, nullable=False, unique=True, index=True)
    data = Column(Text, nullable=False)                         # JSON: {"cards": [[card, fallback], ...], "text": html}
    created_at = Column(DateTime, nullable=False, default=_utcnow)


class ChatUserDraft(Base):
    """A new TaskSprint user a PM / manager is filling in from the Agent chat; invited after Create user / yes."""
    __tablename__ = "chat_user_drafts"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)       # the PM / manager who asked
    data = Column(Text, nullable=False)                         # JSON: the fields as written so far
    status = Column(String(16), nullable=False)                 # open, created, cancelled, failed
    new_user_id = Column(Integer)                               # TaskSprint id once created
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow)


class ChatTimesheetDraft(Base):
    """A person's timesheet for one day being filled in through the Agent chat (chat-timesheets); submitted to
    TaskSprint (API, agent account) after they reply yes."""
    __tablename__ = "chat_timesheet_drafts"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    work_date = Column(Date, nullable=False, index=True)
    data = Column(Text, nullable=False)                         # JSON: the lines (project, task, hours, description)
    status = Column(String(16), nullable=False)                 # open, submitted, cancelled
    timesheet_ids = Column(Text)                                # TaskSprint ids once saved (JSON list)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow)


class ChatPendingChange(Base):
    """A TaskSprint change a PM asked for in the Agent chat (e.g. remove people from a project), done after yes."""
    __tablename__ = "chat_pending_changes"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)       # the PM who asked
    kind = Column(String(32), nullable=False)                   # remove
    data = Column(Text, nullable=False)                         # JSON: what exactly
    status = Column(String(16), nullable=False)                 # pending, done, cancelled, failed
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    decided_at = Column(DateTime)


class AiUsage(Base):
    """One OpenAI call: feature, model, tokens, estimated cost, time (services/observability.py)."""
    __tablename__ = "ai_usage"

    id = Column(Integer, primary_key=True)
    at = Column(DateTime, nullable=False, default=_utcnow, index=True)
    feature = Column(String(64), nullable=False, index=True)    # pm_assistant, chat_reply, intent, ...
    model = Column(String(64), nullable=False, default="")
    actor = Column(String(255), nullable=False, default="agent")
    prompt_tokens = Column(Integer, nullable=False, default=0)
    cached_tokens = Column(Integer, nullable=False, default=0)
    completion_tokens = Column(Integer, nullable=False, default=0)
    cost_usd = Column(Float)                                    # estimate; None for an unknown model
    ms = Column(Integer, nullable=False, default=0)
    ok = Column(Boolean, nullable=False, default=True)
    error = Column(Text)


class JobRun(Base):
    """One `main.py <command>` run (services/observability.py)."""
    __tablename__ = "job_runs"

    id = Column(Integer, primary_key=True)
    command = Column(String(64), nullable=False, index=True)
    args = Column(String(255))
    started_at = Column(DateTime, nullable=False, default=_utcnow, index=True)
    seconds = Column(Float, nullable=False, default=0)
    ok = Column(Boolean, nullable=False, default=True)
    error = Column(Text)
    host = Column(String(64))


class OpsAlert(Base):
    """When an alert was last sent, per problem, so one problem sends one message."""
    __tablename__ = "ops_alerts"

    id = Column(Integer, primary_key=True)
    key = Column(String(128), nullable=False, unique=True, index=True)
    last_at = Column(DateTime, nullable=False, default=_utcnow)
    count = Column(Integer, nullable=False, default=1)          # times seen since the last message


class AuditLog(Base):
    """Who did what through the agent: connector calls, PM questions, TaskSprint writes, Teams messages, emails."""
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True)
    at = Column(DateTime, nullable=False, default=_utcnow, index=True)
    actor = Column(String(255), nullable=False, index=True)   # email of who asked, or agent:<command>
    channel = Column(String(32), nullable=False)              # connector, chat, agent
    action = Column(String(64), nullable=False, index=True)   # tool / lookup name, teams_message, email, ...
    target = Column(Text)                                     # recipient, project, ...
    params = Column(Text)                                     # JSON
    result = Column(Text)                                     # short summary or the error
    ok = Column(Boolean, nullable=False, default=True)


class BotConversation(Base):
    """A person who installed the LST Ops Teams app: where the bot writes to them (services/teams_bot.py)."""
    __tablename__ = "bot_conversations"

    id = Column(Integer, primary_key=True)
    email = Column(String(255), nullable=False, unique=True)     # lower-case email (or UPN) from Teams
    upn = Column(String(255))
    name = Column(String(255))
    aad_object_id = Column(String(64), index=True)
    teams_user_id = Column(String(255))                          # "29:..." id in the bot conversation
    conversation_id = Column(Text, nullable=False)
    service_url = Column(String(255), nullable=False)
    tenant_id = Column(String(64))
    active = Column(Boolean, nullable=False, default=True)       # False after the person removes the app
    installed_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow)


class BotMessage(Base):
    """Messages in a person's chat with the bot, both ways (the chat agent reads today's as context)."""
    __tablename__ = "bot_messages"

    id = Column(Integer, primary_key=True)
    message_id = Column(String(64), nullable=False, unique=True)   # "bot:<activity id>" or "out:<uuid>"
    email = Column(String(255), nullable=False, index=True)
    incoming = Column(Boolean, nullable=False)                     # True: from the person
    sender = Column(String(255))
    text = Column(Text)
    sent_at = Column(DateTime, nullable=False, default=_utcnow, index=True)   # UTC


_session_factory = None


# Columns added to tables that already exist (create_all only creates missing tables).
NEW_COLUMNS = [("chat_allocation_messages", "text", "TEXT"), ("chat_allocation_messages", "sent_at", "TIMESTAMP")]


def _add_columns(engine) -> None:
    if engine.dialect.name != "postgresql":
        return
    from sqlalchemy import text as sql
    with engine.begin() as conn:
        for table, column, kind in NEW_COLUMNS:
            conn.execute(sql(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {kind}"))


def engine_options(url: str) -> dict:
    """Connection settings so a call fails within about a minute instead of hanging when agent-db goes away
    (replaced by docker compose, restarted): connect timeout, TCP keepalives and a TCP user timeout on every
    connection, old connections recycled, and a limit on waiting for a free pooled connection."""
    options = {"pool_pre_ping": True}
    if url.startswith("postgresql"):
        options.update(pool_recycle=1800, pool_timeout=30, connect_args={
            "connect_timeout": 10,
            "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3,
            "tcp_user_timeout": 60000,        # ms: unacknowledged data on a dead connection fails after 60 s
        })
    return options


def get_agent_session(url: str = None):
    """Return a session on the agent store, creating tables on first use."""
    global _session_factory
    if _session_factory is None or url:
        url = url or settings.agent_database_url
        if not url:
            raise ValueError("AGENT_DATABASE_URL environment variable is not set")
        engine = create_engine(url, **engine_options(url))
        Base.metadata.create_all(engine)
        _add_columns(engine)
        _session_factory = sessionmaker(bind=engine)
    return _session_factory()
