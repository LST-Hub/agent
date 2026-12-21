"""
Chat Allocation Agent: reads day plans people post in their 1:1 Teams chat with the agent
account and, once the person confirms, writes them to TaskSprint as allocations (through
the TaskSprint API, as the agent's TaskSprint account).

Conversation: the person posts a plan -> the agent answers "I read: Project / Task / hours, reply
yes to save" (and what to fix) -> "yes" saves the waiting plan, "no" drops it, a new plan replaces it.
Every other message gets an answer too (help, greetings, "add this task to me", "my tasks").
Project managers can also give team commands (team today, who hasn't posted, remind, done, project
health, hours on a project); see services/pm_commands.py. A PM sees only their own projects' members;
CHAT_MANAGER_IDS see all projects.

- Only people in CHAT_ALLOCATION_USERS are read (empty = nobody); IGNORE_ID people are skipped.
- Only today's messages; each message is handled once (agent-db chat_allocation_messages).
- TaskSprint is read from MySQL (read-only) and written only through its API.
- When the person is not on the project or the task, or the task does not exist, the project's PM
  gets a Teams message from the agent (once per person, request and day; CHAT_PM_TEST_RECIPIENT / TEAMS_DM_TEST_RECIPIENT test
  mode applies). PMs on IGNORE_ID get it only when they are in CHAT_PM_IDS.
- --dry-run: reads and matches, prints the reply; saves, writes and sends nothing.
- --watch: keeps running and checks the chats every CHAT_POLL_SECONDS (default 10) in office hours.
- CHAT_ACK (default off; "on" to enable): a short "one moment" message as soon as new messages are seen, then the answer.
"""

import json
import re
import logging
import os
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from config.settings import settings
from database.connection import get_db_session
from database.repositories.allocation_repo import ResourceAllocationRepository
from database.repositories.project_repo import ProjectRepository
from database.repositories.projectuser_repo import ProjectUserRepository
from database.repositories.task_repo import TaskRepository
from database.repositories.user_repo import UserRepository
from services.allocation_extraction import OpenAIAllocationExtractor
from services.allocation_matching import NameMatcher, load_aliases, normalize
from services.chat_allocations import (
    ADD_TO_PROJECT, CANCELLED_HTML, GREETING_HTML, HELP_HTML, NOTHING_WAITING_HTML, THANKS_HTML, AllocationRow,
    ChatPlan, PmRequest, build_plan, classify_reply, drop_greeting, greeting_html, has_content, merge_rows, my_tasks, my_tasks_html,
    pick_task, pm_message_html, reply_html, requested_html, self_request, rows_from_json, rows_to_json,
    not_found_html, suggest,
)
from services.chat_intent import PERIOD_INTENTS, PM_INTENTS, Intent
from services.management_report import is_report_request as mr_is_report_request
from services import guardrails
from services import chat_timesheets as cts
from services import bot_menu, my_timesheet
from services import teams_cards
from services import pm_commands as pmc

NOT_READ_HTML = ("<p>I could not read a plan from that. Send it like: Project - Task - Hours (one line per task); "
                 "send <b>my tasks</b> for your exact names.</p>")
ACK_HTML = "<p>\u23f3 One moment, checking TaskSprint...</p>"
ERROR_HTML = ("<p>Sorry, something went wrong while answering that. It has been logged for the operations team. "
              "Please try again in a few minutes, or say it in other words.</p>")
_ACKED: set = set()          # message ids already acknowledged by this process
STATUS_LEN = 16              # chat_allocation_messages.status is VARCHAR(16)
from services.project_health_service import CLOSED_STATUSES
from services.tasksprint_api import TaskSprintClient, TaskSprintError
from utils.date_utils import is_holiday, is_weekend

logger = logging.getLogger(__name__)

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
LOCK_KEY = 7310_0001          # Postgres advisory lock: one chat-allocations run at a time
OFFICE_START = (8, 30)        # --watch checks chats between these office times (Mon-Fri)
OFFICE_END = (20, 30)
LOGIN_REFRESH_SECONDS = 30 * 60   # --watch renews the Teams and TaskSprint logins this often
AGENT_ACCOUNT_ID = 116            # the agent's own TaskSprint account (agent@lstconsultancy.com)
DRAFT_IDLE = timedelta(hours=4)   # a new-project draft nobody touched for this long is no longer open
CHANGE_TTL = timedelta(minutes=30)
MAX_REMOVE_PROJECTS = 40          # one remove request at most changes this many projects


def pc_access_note(error: str) -> str:
    from services import pm_changes as pc
    return " " + pc.ACCESS_NOTE if pc.is_access_error(error) else ""


def office_now() -> datetime:
    """Office time now (the VPS clock is UTC)."""
    return (datetime.now(timezone.utc) + timedelta(minutes=settings.teams_utc_offset_minutes)).replace(tzinfo=None)


def office_today() -> date:
    """Today in office time. AGENT_TODAY=YYYY-MM-DD overrides it for tests."""
    override = (os.getenv("AGENT_TODAY") or "").strip()
    if override:
        return date.fromisoformat(override)
    return office_now().date()


def _load_email_files() -> List[Dict]:
    found = []
    for name in ("active_emp.json", "office_emails.json"):
        try:
            with open(os.path.join(DATA_DIR, name), "r", encoding="utf-8") as f:
                found.append({int(uid): email.strip() for uid, email in json.load(f).items() if email})
        except (OSError, ValueError):
            pass
    return found


def _id_to_email() -> Dict[int, str]:
    """TaskSprint user id -> office email (active_emp.json first, then office_emails.json)."""
    found: Dict[int, str] = {}
    for mapping in _load_email_files():
        for uid, email in mapping.items():
            found.setdefault(uid, email)
    return found


def _email_maps() -> Dict[str, int]:
    """email (lower case) -> TaskSprint user id."""
    found: Dict[str, int] = {}
    for mapping in _load_email_files():
        for uid, email in mapping.items():
            found.setdefault(email.lower(), uid)
    return found


def tasksprint_client() -> TaskSprintClient:
    return TaskSprintClient(settings.tasksprint_url, settings.tasksprint_agent_email, settings.tasksprint_agent_password)


def write_plan(client, today: date, user_id: int, plan: ChatPlan) -> ChatPlan:
    """Write plan.rows to TaskSprint, one call per project. Returns the plan with only the saved rows;
    rows TaskSprint refused become problems."""
    by_project: Dict[int, List[AllocationRow]] = defaultdict(list)
    for r in plan.rows:
        by_project[r.project_id].append(r)
    saved: List[AllocationRow] = []
    for project_id, rows in by_project.items():
        try:
            # The person's own plan: no TaskSprint email (only allocations made by a PM send one).
            client.create_allocation(project_id, today, [{"employeeId": user_id, "taskId": r.task_id, "seconds": r.seconds}
                                                         for r in rows], notify=False)
            saved.extend(rows)
        except (TaskSprintError, OSError) as exc:
            logger.error(f"TaskSprint refused the allocation for user {user_id}, project {project_id}: {exc}")
            plan.problems.extend(f"{r.project_name} / {r.task_name}: TaskSprint did not save it ({exc}). "
                                 "Add it in TaskSprint or send it again later." for r in rows)
    plan.rows = saved
    return plan



def pc_is_change_yes(text: str) -> bool:
    from services.pm_changes import is_change_yes
    return is_change_yes(text)


def pc_is_undo(text: str) -> bool:
    from services.pm_changes import is_undo
    return is_undo(text)

UNDO_DAYS = 30          # a PM's "undo" reaches their changes of the last 30 days, newest first
UNDO_HINT = "<p>Made a mistake? Send <b>undo</b> to put it back.</p>"

PERSON_FAILS: Dict[str, int] = {}     # email -> failed rounds in a row (this process)
PERSON_ALERT_AFTER = 3


class ChatAllocationAgent:
    def __init__(self, dry_run: bool = False, today: Optional[date] = None,
                 teams=None, client=None, extractor=None, store=None, intents=None, writer=None, ack=None,
                 remind=None, assistant=None, lock_key: int = None, project_extractor=None, lookups=None,
                 timesheet_extractor=None, user_lookups=None):
        self.dry_run = dry_run
        self.lock_key = lock_key or LOCK_KEY   # the Teams app (bot) uses its own, so it never waits for the chat service
        self.ack = ((os.getenv("CHAT_ACK") or "off").strip().lower() in ("on", "1", "yes", "true")
                    if ack is None else ack)
        self.today = today or office_today()
        self._teams, self._client, self._extractor, self._store = teams, client, extractor, store
        self._intents, self._writer, self._remind = intents, writer, remind
        self._assistant = assistant          # False: fixed PM answers only (tests, or no AI)
        self._project_extractor = project_extractor
        self._lookups = lookups              # tests: (clients, types, statuses, projects)
        self._timesheet_extractor = timesheet_extractor
        self._user_lookups = user_lookups    # tests: (roles, departments, calendars, supervisors, email_taken)

    # ------------------------------------------------------------ setup

    def _open_store(self):
        if self._store is not None:
            return self._store
        from database.agent_store import get_agent_session
        return get_agent_session()

    def _lock(self, store, take: bool = True) -> bool:
        """Postgres advisory lock so two runs never handle the same message twice (take=False releases it).
        Held on its own connection for the whole run: the session gives its connection back to the pool at every
        commit, so a lock taken through it would be released on another connection (or not at all) and every later
        run would think another one is still busy."""
        try:
            if store.bind.dialect.name != "postgresql":
                return True
        except AttributeError:
            return True   # test store
        from sqlalchemy import text
        if take:
            conn = store.bind.connect()
            try:
                got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": self.lock_key}).scalar())
            except Exception:
                conn.close()
                raise
            if not got:
                conn.close()
                return False
            self._lock_conn = conn
            return True
        conn, self._lock_conn = getattr(self, "_lock_conn", None), None
        if conn is None:
            return False
        try:
            return bool(conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": self.lock_key}).scalar())
        except Exception as exc:
            # the connection died (agent-db restarted): the lock went with its session; drop the connection
            logger.warning(f"Could not release the chat lock ({type(exc).__name__}); its connection is gone.")
            try:
                conn.invalidate()
            except Exception:
                pass
            return False
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _load_people(self, emails: List[str]):
        """[(email, user)] for the listed emails that are active TaskSprint people."""
        session = next(get_db_session())
        try:
            users = {u.id: u for u in UserRepository(session).get_active_users()}
        finally:
            session.close()
        by_email = _email_maps()
        for u in users.values():
            if u.email:
                by_email.setdefault(u.email.strip().lower(), u.id)
        # Being listed is enough: IGNORE_ID only keeps people out of reports, reminders and timesheet checks
        # (e.g. a tester who does not log timesheets still uses the chat)
        people = []
        for email in emails:
            uid = by_email.get(email)
            if uid is None or uid not in users:
                logger.warning(f"CHAT_ALLOCATION_USERS: {email} is not an active TaskSprint person; skipped.")
            else:
                people.append((email, users[uid]))
        return people

    # ------------------------------------------------------------ run

    def run(self, people: Optional[List[tuple]] = None) -> List[Dict]:
        """Handle new messages of CHAT_ALLOCATION_USERS, or only of `people` ([(email, user)], from the Teams app)."""
        if is_weekend(self.today) or is_holiday(self.today):
            logger.info(f"{self.today}: weekend or company holiday, chat plans not read.")
            return []
        if people is None:
            emails = settings.get_chat_allocation_users()
            if not emails:
                logger.info("CHAT_ALLOCATION_USERS is empty: nobody's chat is read.")
                return []
            people = self._load_people(emails)
        if not people:
            return []

        store = self._open_store()
        locked = False
        try:
            if not self.dry_run:
                locked = self._lock(store)
                if not locked:
                    logger.info("Another chat-allocations run is still busy; this one stops.")
                    return []
            teams = self._teams or self._make_teams(store)
            results = []
            for email, user in people:
                try:
                    results.append(self._handle_person(store, teams, email, user))
                    PERSON_FAILS.pop(email, None)
                except Exception as exc:    # one person's problem must not stop the others
                    logger.exception(f"chat-allocations failed for {email}")
                    PERSON_FAILS[email] = PERSON_FAILS.get(email, 0) + 1
                    # one failed round is usually a short Microsoft Graph hiccup (e.g. 504): alert only when
                    # the same person's chat fails PERSON_ALERT_AFTER rounds in a row
                    if not self.dry_run and PERSON_FAILS[email] >= PERSON_ALERT_AFTER:
                        from services.observability import alert
                        alert(f"chat-person:{email}", f"The Agent chat could not answer {email}",
                              f"{PERSON_FAILS[email]} rounds in a row. {type(exc).__name__}: {exc}")
                    if hasattr(store, "rollback"):
                        store.rollback()
            return [r for r in results if r]
        finally:
            if locked:
                self._lock(store, take=False)
            if self._store is None:
                store.close()

    @staticmethod
    def _make_teams(store):
        from services.teams_sender import CHAT_READ_SCOPES, TeamsSender
        return TeamsSender(store, scopes=CHAT_READ_SCOPES)

    def _handled_ids(self, store, message_ids: List[str]) -> set:
        from database.agent_store import ChatAllocationMessage
        if not message_ids:
            return set()
        rows = store.query(ChatAllocationMessage.message_id).filter(
            ChatAllocationMessage.message_id.in_(message_ids)).all()
        return {r[0] for r in rows}

    def _handle_person(self, store, teams, email: str, user) -> Optional[Dict]:
        chat_id = teams.open_chat(email)
        since = datetime.combine(self.today, datetime.min.time())
        today = [m for m in teams.read_chat(chat_id, since) if m.sent_at.date() == self.today]   # both sides
        mine = [m for m in today if m.sender_id != teams.sender_id]
        handled = self._handled_ids(store, [m.id for m in mine])
        new = [m for m in mine if m.id not in handled]
        if not new:
            return None

        ids = {m.id for m in new}
        if self.ack and not self.dry_run and not ids <= _ACKED:
            _ACKED.update(ids)             # once per message, even if handling fails and is tried again
            teams.send(email, ACK_HTML)    # Teams shows no typing for a user account; this says we are on it
        try:
            from services import audit
            with audit.acting_as(email, "chat"):    # messages sent while handling this person are theirs
                return self._reply(store, teams, email, user, today, new)
        except Exception:
            # Never retry the same message forever: mark it handled, say sorry once, keep the details in the log
            logger.exception(f"chat-allocations failed for {email}; messages marked as error")
            if hasattr(store, "rollback"):
                store.rollback()
            if self.dry_run:
                raise
            self._mark(store, new, user.id, "error", ERROR_HTML)
            teams.send(email, greeting_html(user.name) + ERROR_HTML)
            return {"user": user.name, "messages": len(new), "reply": ERROR_HTML}

    def _reply(self, store, teams, email: str, user, today, new) -> Optional[Dict]:
        """Act on the person's new messages and send one reply (plus Adaptive Cards where the chat can show them)."""
        ctx = self._context(user)
        self._cards, self._cards_ok = [], bool(getattr(teams, "supports_cards", False))

        def before(m):
            """Earlier messages of today, the agent's own included (context for the AI)."""
            return today[:today.index(m)]

        # In the order sent: plan messages are collected and read together; anything else first acts on them
        parts, buffer = [], []

        def flush():
            if buffer:
                parts.append(self._read_plan(store, teams, user, list(buffer), ctx, before(buffer[0])))
                buffer.clear()

        draft = self._open_draft(store, user.id) if ctx["managed"] else None
        draft_waiting = None               # an open draft a message went past: say it is still open
        udraft = self._open_user_draft(store, user.id) if ctx["managed"] else None
        udraft_waiting = None
        timesheet_on = email in set(settings.get_timesheet_chat_users())
        sheet = self._open_timesheet(store, user.id) if timesheet_on else None
        for m in new:
            value = teams_cards.parse(m.text)
            if value is not None:          # a card button / form (Teams app): acted on directly, no AI
                flush()
                parts.append(self._card_submit(store, teams, email, user, m, value, sheet if timesheet_on else None, ctx))
                sheet = self._open_timesheet(store, user.id) if timesheet_on else None
                continue
            allowed, tell = guardrails.allow_message(email)      # CHAT_RATE_LIMIT_PER_HOUR (buttons are not counted)
            if not allowed:
                flush()
                note = guardrails.RATE_LIMIT_HTML if tell else ""
                self._mark(store, [m], user.id, "rate_limited", note)
                if tell:
                    logger.warning(f"{email} reached the chat rate limit")
                    from services import audit
                    audit.record("guardrail", target=email, params={"rate_limit": guardrails.rate_limit()},
                                 result="messages paused")
                    parts.append(note)
                continue
            if self._cards_ok and bot_menu.is_menu_request(m.text):   # "menu" / "help" in the app: buttons
                flush()
                parts.append(self._menu(store, user, m, ctx, timesheet_on))
                continue
            asked = my_timesheet.view_request(m.text, self.today)   # "my timesheet [period]": own entries, read only
            if asked is not None:
                flush()
                parts.append(self._my_timesheet(store, user, m, asked))
                continue
            fill_day = cts.fill_request(m.text, self.today) if timesheet_on else None
            if fill_day is not None:       # "timesheet [yesterday / 16 Dec]": start (again) that day's timesheet
                flush()
                parts.append(self._start_timesheet(store, user, m, fill_day))
                sheet = self._open_timesheet(store, user.id)
                continue
            if sheet is not None:          # today's timesheet is being filled in: its messages go there first
                part = self._timesheet_message(store, user, m, sheet, ctx, before(m))
                if part is not None:
                    flush()
                    parts.append(part)
                    sheet = self._open_timesheet(store, user.id)
                    continue
            if udraft is not None:         # a new TaskSprint user being filled in: Key: value lines, yes, cancel
                part = self._user_draft_message(store, user, m, udraft, ctx)
                if part is not None:
                    flush()
                    parts.append(part)
                    udraft = self._open_user_draft(store, user.id)
                    continue
                udraft_waiting = udraft
            if draft is not None:          # a PM describing a new project: their messages go there first
                part = self._draft_message(store, teams, user, m, draft, ctx)
                if part is not None:
                    flush()
                    parts.append(part)
                    draft = self._open_draft(store, user.id)
                    continue
                draft_waiting = draft
            kind = classify_reply(m.text)
            if kind in ("yes", "no"):
                flush()
                change = self._pending_change(store, user.id)      # a PM's "remove ..." waiting for yes first
                if change is not None and kind == "yes" and not pc_is_change_yes(m.text):
                    part = ("<p>This changes TaskSprint, so I need a clear <b>yes</b> to do it "
                            "(or <b>no</b> to drop it).</p>")
                    self._mark(store, [m], user.id, "change_unclear", part)
                    parts.append(part)
                    continue
                parts.append(self._confirm_change(store, user, m, change, kind) if change is not None
                             else self._answer(store, user, m, kind))
                continue
            if pc_is_undo(m.text) and user.id in set(settings.get_chat_change_pm_ids()):
                flush()
                parts.append(self._pm_undo(store, user, m))
                continue
            if mr_is_report_request(m.text) and self._may_see_report(user, email):
                flush()
                self._report_email = email
                parts.append(self._management_report(store, user, m))
                continue
            self._text, self._earlier, self._person_name = m.text, before(m), m.sender
            if kind != "my_tasks" and self._brain_on(ctx):
                # PM / management: one AI reads the message and either answers it (lookups) or picks an action;
                # the action becomes the exact command the handlers below check and confirm (yes / undo)
                from services import pm_changes as pc
                fixed = pc.fixed_reply_intent(m.text)
                what, value = (("intent", fixed) if fixed is not None
                               else self._pm_brain(store, teams, email, user, m, ctx, before(m)))
                if what == "plan":
                    buffer.append(m)
                    continue
                flush()
                waiting = self._pending_change(store, user.id) if self._cards_ok else None
                waiting_id = waiting.id if waiting is not None else None
                if what == "html":
                    parts.append(value)
                elif what == "timesheet":
                    if timesheet_on:
                        parts.append(self._start_timesheet(store, user, m))
                        sheet = self._open_timesheet(store, user.id)
                    else:
                        part = ("<p>Filling in your timesheet from the chat is not switched on for you yet; please "
                                "fill it in TaskSprint.</p>")
                        self._mark(store, [m], user.id, "timesheet_off", part)
                        parts.append(part)
                elif what == "report":
                    if self._may_see_report(user, email):
                        self._report_email = email
                        parts.append(self._management_report(store, user, value))
                    else:
                        part = "<p>The management report is only for management.</p>"
                        self._mark(store, [m], user.id, "report_denied", part)
                        parts.append(part)
                elif what == "edit":
                    parts.append(self._pm_edit_project(store, user, m, ctx, value))
                elif what == "edit_tasks":
                    parts.append(self._pm_edit_tasks(store, user, m, ctx, value))
                elif what == "allocate":
                    parts.append(self._pm_allocate(store, user, m, ctx, value))
                elif what == "review":
                    parts.append(self._pm_review(store, user, m, ctx, value))
                elif what in ("edit_user", "offboard", "new_client", "team_move"):
                    handler = {"edit_user": self._pm_edit_user, "offboard": self._pm_offboard,
                               "new_client": self._pm_new_client, "team_move": self._pm_team_move}[what]
                    parts.append(handler(store, user, m, ctx, value))
                elif what == "undo":
                    if user.id in set(settings.get_chat_change_pm_ids()):
                        parts.append(self._pm_undo(store, user, m))
                    else:
                        part = "<p>There is no change of yours from the chat to undo.</p>"
                        self._mark(store, [m], user.id, "undo", part)
                        parts.append(part)
                elif value.intent in PM_INTENTS:
                    parts.append(self._pm_command(store, teams, email, user, m, value, ctx))
                else:
                    parts.append(self._other_message(store, teams, user, m, ctx, value, before(m)))
                if self._cards_ok and parts and what != "html":
                    fresh = self._pending_change(store, user.id)    # a change this message asked for: Yes / No card
                    if fresh is not None and fresh.id != waiting_id:
                        self._card(parts[-1], teams_cards.change_card(parts[-1], fresh.id))
                continue
            intent = (Intent("my_tasks") if kind == "my_tasks"
                      else self._intent(m, before(m), ctx))
            if intent.intent == "plan":
                buffer.append(m)
                continue
            flush()
            # the AI read "my tasks" from free text: a PM's own words go to the assistant (only the fixed words
            # "my tasks" give the copy-ready list), so "projects where I am PM" is answered, not listed as tasks
            ai_my_tasks = intent.intent == "my_tasks" and kind != "my_tasks"
            if (ctx["managed"] or ctx.get("own_any")) and self._assistant is not False \
                    and (self._for_assistant(intent, m.text) or ai_my_tasks):
                parts.append(self._pm_ask(store, teams, email, user, m, intent, ctx, before(m)))
            elif intent.intent in PM_INTENTS:
                parts.append(self._pm_command(store, teams, email, user, m, intent, ctx))
            else:
                parts.append(self._other_message(store, teams, user, m, ctx, intent, before(m)))
        flush()
        if draft_waiting is not None and self._open_draft(store, user.id) is not None:
            name = json.loads(draft_waiting.data or "{}").get("name") or "(no name yet)"
            parts.append(f"<p><i>Your new project '{pmc._esc(name)}' is still open: send its details, or "
                         "<b>cancel</b> to drop it.</i></p>")
        if udraft_waiting is not None and self._open_user_draft(store, user.id) is not None:
            parts.append("<p><i>Your new TaskSprint user is still open: fill in the form, or <b>cancel</b> to "
                         "drop it.</i></p>")

        result = {"user": user.name, "messages": len(new), "reply": ""}
        cards = list(self._cards)
        by_part: Dict[int, List] = defaultdict(list)
        for c in cards:
            by_part[id(c[0])].append(c)
        # In order: text parts are joined until a part with a card; a card takes the place of its text (replace)
        # or follows it. Cards whose part is not in the reply go last.
        steps, buffer, used = [], [], set()
        for p in parts:
            if not p:
                continue
            here = by_part.get(id(p), [])
            if not here:
                buffer.append(p)
                continue
            if not all(c[3] for c in here):
                buffer.append(p)
            if buffer:
                steps.append(("text", "".join(buffer)))
                buffer = []
            for c in here:
                steps.append(("card", c))
                used.add(id(c))
        if buffer:
            steps.append(("text", "".join(buffer)))
        steps += [("card", c) for c in cards if id(c) not in used]
        if not steps:
            return result
        first_text = next((i for i, s in enumerate(steps) if s[0] == "text"), None)
        if first_text is not None:
            steps[first_text] = ("text", greeting_html(user.name) + drop_greeting(steps[first_text][1]))
        result["reply"] = greeting_html(user.name) + drop_greeting("".join(p for p in parts if p))
        result["cards"] = len(cards)
        if self.dry_run:
            print(f"\n--- {user.name} ({email}): {len(new)} new message(s) ---\n  reply: {result['reply']}")
            return result
        if self._cards_ok and hasattr(teams, "suggest") and bot_menu.suggestions_on():
            teams.suggest(email, bot_menu.suggestions(ctx["role"]))     # quick replies for the person's role
        for kind, value in steps:
            if kind == "text":
                sent = teams.send(email, value)
                if not sent.ok:
                    logger.error(f"Reply to {email} not sent: {sent.error}")
            else:
                sent = teams.send_card(email, value[1], value[2])
                if not sent.ok:
                    logger.error(f"Card to {email} not sent: {sent.error}")
        return result

    def _menu_for(self, user, ctx, timesheet_on: bool, welcome: bool = False):
        change = user.id in set(settings.get_chat_change_pm_ids())
        return bot_menu.for_person(user.name, ctx["role"], timesheet_on, change and bool(ctx["managed"]),
                                   change or bool(ctx["manager"]), welcome)

    def _menu(self, store, user, message, ctx, timesheet_on: bool) -> str:
        """'menu' / 'help' in the Teams app: the person's commands as buttons (role-based)."""
        card, part = self._menu_for(user, ctx, timesheet_on)
        self._card(part, card)
        self._mark(store, [message], user.id, "menu", part)
        return part

    def welcome(self, email: str) -> Optional[tuple]:
        """(card, fallback html, quick replies) greeting a person who just installed the app, or None when they
        are not a TaskSprint person."""
        people = self._load_people([email])
        if not people:
            return None
        email, user = people[0]
        ctx = self._context(user)
        card, part = self._menu_for(user, ctx, email in set(settings.get_timesheet_chat_users()), welcome=True)
        return card, part, (bot_menu.suggestions(ctx["role"]) if bot_menu.suggestions_on() else [])

    def _card(self, part: str, card: Dict, replace: bool = True) -> str:
        """Send this card with the reply where the chat can show cards (the Teams app). replace: the card says
        the same as the text part, so only the card is sent; else both."""
        if getattr(self, "_cards_ok", False):
            self._cards.append((part, card, part, replace))
        return part

    def _card_submit(self, store, teams, email, user, message, value: Dict, sheet, ctx=None) -> str:
        """A pressed card button or submitted card form."""
        from database.agent_store import _utcnow
        action = value.get("action")
        if action in ("change_yes", "change_no"):      # Yes / No on a change summary
            change = self._pending_change(store, user.id)
            try:
                wanted = int(value.get("change"))
            except (TypeError, ValueError):
                wanted = None
            if change is None or change.id != wanted:
                part = "<p>That change is no longer waiting (already done, cancelled or replaced by a newer one).</p>"
                self._mark(store, [message], user.id, "change_card_old", part)
                return part
            return self._confirm_change(store, user, message, change, "yes" if action == "change_yes" else "no")
        if action in ("pm_add", "pm_done"):            # a PM request card
            try:
                rid = int(value.get("request"))
            except (TypeError, ValueError):
                rid = None
            intent = Intent("approve" if action == "pm_add" else "done")
            part = (self._pm_approve(store, teams, email, user, intent, ctx, only={rid}) if action == "pm_add"
                    else self._pm_done(store, teams, email, user, intent, ctx, only={rid}))
            self._mark(store, [message], user.id, "pm_card", part)
            return part
        if action in ("project_submit", "project_create", "project_edit", "project_cancel"):
            part = self._project_card(store, user, value)
            self._mark(store, [message], user.id, "new_project", part)
            return part
        if action in ("user_submit", "user_create", "user_edit", "user_cancel"):
            part = self._user_card(store, user, value, ctx)
            self._mark(store, [message], user.id, "new_user", part)
            return part
        if action in ("plan_yes", "plan_no"):
            return self._answer(store, user, message, "yes" if action == "plan_yes" else "no")
        if action in ("timesheet_submit", "timesheet_cancel", "timesheet_more"):
            if sheet is None:
                part = ("<p>That timesheet is already saved or cancelled. Send <b>timesheet</b> to start "
                        "again.</p>")
            elif action == "timesheet_cancel":
                if not self.dry_run:
                    sheet.status, sheet.updated_at = "cancelled", _utcnow()
                part = cts.CANCELLED_HTML
            elif value.get("date") != sheet.work_date.isoformat() or value.get("sheet") not in (None, sheet.id):
                part = "<p>That form is out of date; please use the latest timesheet form.</p>"
            else:
                part = self._timesheet_form(store, user, sheet, value, more=action == "timesheet_more")
            self._mark(store, [message], user.id, "timesheet", part)
            return part
        part = "<p>That button is no longer active. Send <b>help</b> to see what I can do.</p>"
        self._mark(store, [message], user.id, "card", part)
        return part

    def _my_timesheet(self, store, user, message, period) -> str:
        """'my timesheet [period]': the person's own TaskSprint entries (read only), a table card in the app."""
        from database.repositories.timesheet_repo import TimesheetRepository
        if (period.last - period.first).days >= my_timesheet.MAX_DAYS:
            part = ("<p>That is a long period; please ask for at most two months at a time, e.g. "
                    "<b>my timesheet this month</b> or <b>my timesheet last month</b>.</p>")
        else:
            try:
                session = next(get_db_session())
                try:
                    rows = TimesheetRepository(session).get_user_entries(user.id, period.first, period.last)
                finally:
                    session.close()
                sheet = my_timesheet.collect(rows, period, self.today, user.id)
                part = my_timesheet.to_html(sheet)
                table = my_timesheet.to_card(sheet)
                if table is not None:
                    self._card(part, table)
            except Exception:
                logger.exception(f"my timesheet failed for {user.name}")
                part = "<p>I could not read your timesheet from TaskSprint just now; please try again shortly.</p>"
        self._mark(store, [message], user.id, "my_timesheet", part)
        return part

    def _timesheet_form(self, store, user, sheet, value: Dict, more: bool = False) -> str:
        """The timesheet card submitted: apply its fields; save in TaskSprint when complete, else ask again.
        more ("Add more work"): keep what was filled in and show the card again with empty rows for more work."""
        from database.agent_store import _utcnow
        mode = "draft" if settings.timesheet_chat_mode == "draft" else "submit"
        lines = cts.from_form(cts.lines_from_json(sheet.data), value)
        ctx = None
        if any(value.get(f"pick_{j}") for j in range(1, cts.MAX_NEW_ROWS + 1)):
            ctx = self._context(user)
            lines = cts.add_from_form(lines, value, self._pick_lines(ctx))
        if not self.dry_run:
            sheet.data, sheet.updated_at = cts.lines_to_json(lines), _utcnow()
        day = sheet.work_date
        if more:
            if not self.dry_run:
                store.commit()
            part = (f"<p>Kept what you filled in for {day:%a %d-%m-%Y} ({len(lines)} "
                    f"{'entry' if len(lines) == 1 else 'entries'}); add more work below, then press Submit.</p>")
            return self._card(part, teams_cards.timesheet_card(day, lines, sheet.id, mode,
                                                               picks=self._picks_safe(user, ctx)))
        if cts.ready(lines):
            return self._save_timesheet(store, user, sheet, lines, mode)
        part = cts.summary_html(day, lines, mode=mode)
        return self._card(part, teams_cards.timesheet_card(day, lines, sheet.id, mode,
                                                           todo=cts.problems(lines),
                                                           picks=self._picks_safe(user, ctx)))

    def _intent(self, m, earlier, ctx) -> Intent:
        """Keywords first (certain), else the AI. Names come from the AI; a missing period from the sender's
        earlier messages ("hours of Sachin last week" ... "and Vasanth?")."""
        intent = pmc.keyword_intent(m.text, bool(ctx["managed"]))
        if intent is None or intent.intent in ("idle_hours", "missing_timesheet"):
            ai = self._classifier().classify(m.text, earlier, role=ctx["role"], today=self.today)
            if intent is None:
                intent = ai
            elif ai.intent in PERIOD_INTENTS:      # keep the keyword's command, take the names the AI read
                intent.people, intent.project = ai.people, ai.project
                intent.period = intent.period or ai.period
                if ai.start_date and not pmc.period_from_text(m.text):
                    intent.period, intent.start_date, intent.end_date = None, ai.start_date, ai.end_date
        if intent.intent in PERIOD_INTENTS and intent.period is None and intent.start_date is None:
            intent.period = pmc.period_from_text(m.text)
            for e in reversed([e for e in earlier if e.sender == m.sender]):
                if intent.period:
                    break
                intent.period = pmc.period_from_text(e.text)
        return intent

    def _context(self, user) -> Dict:
        """TaskSprint data for matching one person's plan (read-only)."""
        session = next(get_db_session())
        try:
            every = ProjectRepository(session).get_projects_for_matching()
            projects = [p for p in every if (p.get("statusName") or "").strip().lower() not in CLOSED_STATUSES]
            member_ids = set(ProjectUserRepository(session).get_member_project_ids(user.id))
            tasks = TaskRepository(session).get_active_tasks_in_projects(sorted(member_ids), user.id)
            existing = ResourceAllocationRepository(session).get_user_day_allocations(user.id, self.today)
        finally:
            session.close()
        tasks_by_project: Dict[int, List[Dict]] = defaultdict(list)
        for t in tasks:
            tasks_by_project[t["projectId"]].append(t)
        names = {p["id"]: p["name"] for p in projects}
        active = {p["id"] for p in projects if p.get("active")}
        _, project_aliases = load_aliases()
        manager = user.id in set(settings.get_chat_manager_ids())
        # Projects this person can give PM commands about: their own active projects (all for management)
        managed = set(active) if manager else {p["id"] for p in projects if p["id"] in active and p.get("pmId") == user.id}
        all_names = {p["id"]: p["name"] for p in every}
        own_any = {p["id"] for p in every if p.get("pmId") == user.id}
        return {"names": names, "active": active, "projects": {p["id"]: p for p in projects},
                # every project, Completed / inactive too: PM questions and changes name them, plans never do
                "all_names": all_names, "all_projects": {p["id"]: p for p in every},
                "all_matcher": NameMatcher(all_names, project_aliases, preferred=active),
                "own_any": own_any,
                "member_ids": member_ids, "tasks": tasks_by_project, "existing": existing,
                "matcher": NameMatcher(names, project_aliases, preferred=active),
                "manager": manager, "managed": managed,
                "role": "manager" if manager else "pm" if managed or own_any else "employee"}

    def _existing_now(self, user_id: int) -> List[Dict]:
        session = next(get_db_session())
        try:
            return ResourceAllocationRepository(session).get_user_day_allocations(user_id, self.today)
        finally:
            session.close()

    def _pending(self, store, user_id: int):
        from database.agent_store import ChatPendingPlan
        return (store.query(ChatPendingPlan)
                .filter_by(user_id=user_id, work_date=self.today, status="pending")
                .order_by(ChatPendingPlan.id.desc()).first())

    def _ask_pms(self, store, teams, user, requests: List[PmRequest], ctx) -> Dict[str, str]:
        """Send (or, in a dry run, describe) the PM requests. Returns request key -> line for the person."""
        if self.dry_run:
            return {r.key: f"(dry run) the PM, {ctx['projects'][r.project_id].get('pmName') or 'not set'}, would be "
                           f"asked to {r.describe().replace(' you', ' the person', 1)}." for r in requests}
        return {r.key: self._tell_pm(store, teams, user, r, ctx["projects"][r.project_id]) for r in requests}

    def _classifier(self):
        if self._intents is None:
            from services.chat_intent import OpenAIIntentClassifier
            self._intents = OpenAIIntentClassifier(settings.ai.api_key, settings.ai.extraction_model)
        return self._intents

    def _read_plan(self, store, teams, user, messages, ctx, context=()) -> str:
        """Plan messages -> waiting plan + the reply part asking for yes (and what to fix).
        context: earlier messages of today, e.g. the agent's "how many hours?" that "2hr" answers.
        A follow-up adds to the plan still waiting; it replaces it only when the message says so."""
        from database.agent_store import ChatPendingPlan, _utcnow
        extractor = self._extractor or OpenAIAllocationExtractor(settings.ai.api_key, settings.ai.extraction_model)
        raw = extractor.extract(messages, [user.name], [ctx["names"][i] for i in ctx["active"]], context=context)
        plan = build_plan(raw, {user.name, *(m.sender for m in messages)}, self.today, ctx["matcher"], ctx["active"],
                          ctx["member_ids"], ctx["tasks"], ctx["existing"])
        if not has_content(plan):
            self._mark(store, messages, user.id, "no_plan", NOT_READ_HTML)
            return NOT_READ_HTML
        pm_notes = self._ask_pms(store, teams, user, plan.requests, ctx)
        earlier = self._pending(store, user.id)
        if plan.rows and earlier is not None and not plan.replaces:
            plan.rows = merge_rows(rows_from_json(earlier.rows), plan.rows)
        if self.dry_run:
            return reply_html(self.today, plan, pm_notes, state="dry")
        if plan.rows:
            if earlier is not None:          # the new (or merged) plan takes the place of the waiting one
                earlier.status, earlier.decided_at = "replaced", _utcnow()
            store.add(ChatPendingPlan(user_id=user.id, work_date=self.today, rows=rows_to_json(plan.rows),
                                      status="pending"))
        part = reply_html(self.today, plan, pm_notes, state="pending")
        if plan.rows:
            self._card(part, teams_cards.plan_card(self.today, plan.rows), replace=False)
        self._mark(store, messages, user.id, "pending" if plan.rows else "needs_fix", part)
        logger.info(f"{user.name}: plan read ({len(plan.rows)} row(s) waiting for yes, {len(plan.requests)} PM request(s)).")
        return part

    def _other_message(self, store, teams, user, message, ctx, intent: Intent, context=()) -> str:
        """A message that is not a plan: "my tasks", requests ("add this task to me"), and anything else
        (greetings, thanks, questions), which the AI answers from facts."""
        if intent.intent == "request":
            part = self._request(store, teams, user, intent, ctx)
        elif intent.intent == "my_tasks":
            mine = my_tasks(ctx["names"], ctx["active"], ctx["member_ids"], ctx["tasks"])
            part = my_tasks_html(mine)
            table = teams_cards.my_tasks_card(mine)
            if table is not None:
                part = self._card(part, table)
        else:
            help_html = pmc.PM_HELP_HTML if ctx["managed"] else HELP_HTML
            part = self._natural_reply(store, user, message, ctx, context) or \
                {"greeting": GREETING_HTML, "thanks": THANKS_HTML}.get(intent.intent, help_html)
        self._mark(store, [message], user.id, intent.intent, part)
        return part

    def _natural_reply(self, store, user, message, ctx, context) -> str:
        """The AI's answer, written only from facts the code gives it ("" if it fails: fixed text is used)."""
        try:
            if self._writer is None:
                from services.chat_reply import OpenAIReplyWriter
                self._writer = OpenAIReplyWriter(settings.ai.api_key, settings.ai.extraction_model)
            pending = self._pending(store, user.id)
            facts = {
                "today": f"{self.today:%a %d-%m-%Y}",
                "employee_first_name": (user.name or "").split()[0] if user.name else "",
                "my_projects_and_tasks": [{"project": p, "tasks": t} for p, t in
                                          my_tasks(ctx["names"], ctx["active"], ctx["member_ids"], ctx["tasks"])],
                "other_tasks_in_my_projects_i_am_not_on": [
                    {"project": ctx["names"][p], "tasks": sorted(t["name"] for t in ts if not t["assigned"])[:25]}
                    for p, ts in sorted(ctx["tasks"].items()) if p in ctx["active"] and any(not t["assigned"] for t in ts)
                ][:15],
                "plan_waiting_for_yes": [f"{r.project_name} - {r.task_name} - {r.seconds / 3600:g}h"
                                         for r in rows_from_json(pending.rows)] if pending is not None else [],
                "allocations_already_in_tasksprint_today": len(ctx["existing"]),
                "pm_requests_sent_today": [f"{pm}: {what}" for pm, what in self._asked_today(store, user.id)],
                "role": ctx["role"],
                "projects_you_manage": sorted(ctx["names"][i] for i in ctx["managed"])[:30],
            }
            return self._writer.write(message.text, context, facts)
        except Exception:
            logger.exception("Natural reply failed; using the fixed text")
            return ""

    def _request(self, store, teams, user, intent, ctx) -> str:
        """'add me to X - Y': ask the PM. Without a project: say what the PMs were already asked today."""
        if not intent.project:
            return requested_html(self._asked_today(store, user.id))
        prj = ctx["matcher"].match(intent.project)
        pid, pname, task_name = prj.id, prj.name, intent.task
        if pid is None or pid not in ctx["active"]:
            # "add me to SOC 2 compliance": maybe a task name, not a project
            hits = self._task_anywhere(intent.task or intent.project, user, ctx)
            if not hits and intent.task:
                hits = self._task_anywhere(intent.project, user, ctx)
            names = sorted({ctx["names"].get(p, str(p)) for p, _ in hits})
            if len(hits) == 1:
                pid, t = hits[0]
                pname, task_name = ctx["names"].get(pid, str(pid)), t["name"]
            elif len(names) > 1:
                return (f"<p>'{pmc._esc(hits[0][1]['name'])}' is a task in more than one project: "
                        f"{pmc._esc(', '.join(names))}. Which project do you mean?</p>")
            else:
                found = suggest(intent.project, ctx["names"], ctx["active"], ctx["member_ids"], ctx["tasks"])
                return f"<p>{not_found_html(intent.project, found)}</p>"
        if pid not in ctx["member_ids"]:
            request = PmRequest(ADD_TO_PROJECT, pid, pname, posted=[task_name] if task_name else [])
        else:
            task, problem, _, request = pick_task(task_name or "", pid, pname, ctx["tasks"].get(pid, []),
                                                  strict=True)
            if request is None:
                if task is not None:
                    return (f"<p>You are already on task {task['name']} in {pname}. Post your plan like: "
                            f"{pname} - {task['name']} - 3 h</p>")
                return f"<p>{problem} Which task should the PM add you to?</p>"
        note = self._ask_pms(store, teams, user, [request], ctx)[request.key]
        return f"<p>{request.problem()} {note}</p>"

    def _task_anywhere(self, written: str, user, ctx) -> List[tuple]:
        """Active tasks with this name (spaces ignored, "project" / "task" at the end left out) in active projects:
        [(project id, task)]. The person's own projects first; then the other active projects (read-only)."""
        import re as _re
        key = _re.sub(r"(project|task)$", "", normalize(written or "").replace(" ", ""))
        if not key:
            return []
        same = lambda t: normalize(t["name"]).replace(" ", "") == key
        hits = [(p, t) for p, ts in ctx["tasks"].items() if p in ctx["active"] for t in ts if same(t)]
        if hits:
            return hits
        others = sorted(set(ctx["active"]) - set(ctx["tasks"]))
        if not others:
            return []
        session = next(get_db_session())
        try:
            rows = TaskRepository(session).get_active_tasks_in_projects(others, user.id)
        finally:
            session.close()
        return [(t["projectId"], t) for t in rows if same(t)]

    def _asked_today(self, store, user_id: int) -> List[tuple]:
        from database.agent_store import ChatPmRequest
        rows = store.query(ChatPmRequest).filter_by(user_id=user_id, work_date=self.today, success=True).all()
        return [(r.pm_name, r.what) for r in rows]

    def _answer(self, store, user, message, kind: str) -> str:
        """A "yes" saves the waiting plan in TaskSprint; a "no" drops it."""
        from database.agent_store import _utcnow
        pending = self._pending(store, user.id)
        if pending is None:
            self._mark(store, [message], user.id, "nothing", NOTHING_WAITING_HTML)
            return NOTHING_WAITING_HTML
        if kind == "no":
            if not self.dry_run:
                pending.status, pending.decided_at = "cancelled", _utcnow()
            self._mark(store, [message], user.id, "cancelled", CANCELLED_HTML)
            return CANCELLED_HTML

        rows = rows_from_json(pending.rows)
        already = {(e["projectId"], e["taskId"]) for e in self._existing_now(user.id)}
        plan = ChatPlan(rows=[r for r in rows if (r.project_id, r.task_id) not in already],
                        skipped=[f"{r.project_name} / {r.task_name}: already allocated today."
                                 for r in rows if (r.project_id, r.task_id) in already])
        if self.dry_run:
            return "<p>(dry run) yes would save:</p>" + reply_html(self.today, plan, state="saved")
        wanted = len(plan.rows)
        plan = write_plan(self._client or self._get_client(), self.today, user.id, plan)
        status = "failed" if wanted and not plan.rows else "partly" if plan.problems else "confirmed"
        pending.status, pending.decided_at = status, _utcnow()
        part = reply_html(self.today, plan, state="saved")
        self._mark(store, [message], user.id, status, part)
        logger.info(f"{user.name}: confirmed, {len(plan.rows)} allocation row(s) saved in TaskSprint ({status}).")
        return part

    # ------------------------------------------------------------ PM commands

    @staticmethod
    def _for_assistant(intent: Intent, text: str) -> bool:
        """For a PM / management: every message goes to the assistant, except their own plan ("plan" is handled
        before this), "my tasks", the actions remind / done, short greetings and thanks, and asking to be added
        THEMSELVES to a project or task. So a misread question still reaches the lookups."""
        if intent.intent in ("my_tasks", "remind", "done", "approve", "add_people", "new_project", "new_user", "remove",
                             "project_status", "greeting", "thanks"):
            return False
        if intent.intent == "request":
            return not self_request(text)
        return True

    def _get_assistant(self):
        if self._assistant is None:
            from services.pm_assistant import OpenAIPmAssistant
            self._assistant = OpenAIPmAssistant(settings.ai.api_key, settings.ai.assistant_model)
        return self._assistant

    def _pending_lines(self, store, day: date) -> Dict[int, List[str]]:
        """Agent-chat plans still waiting for yes (today only): user id -> plan lines."""
        from database.agent_store import ChatPendingPlan
        if day != self.today:
            return {}
        lines: Dict[int, List[str]] = defaultdict(list)
        for pending in store.query(ChatPendingPlan).filter_by(work_date=day, status="pending").all():
            lines[pending.user_id] += [f"{r.project_name} {r.seconds / 3600:g} h (Agent chat, waiting for yes)"
                                       for r in rows_from_json(pending.rows)]
        return lines

    def _pm_ask(self, store, teams, email, user, message, intent: Intent, ctx, earlier) -> str:
        """Any data question from a PM / management: the AI picks read-only lookups, the code limits them."""
        from services.pm_assistant import PmData
        from services.lookup_cache import caching
        data = PmData(user, ctx, self.today, lambda: caching(next(get_db_session())),
                      pending_plans=lambda day: self._pending_lines(store, day))
        try:
            part = self._get_assistant().answer(message.text, earlier, data)
        except Exception:
            if intent.intent not in PM_INTENTS:
                raise
            logger.exception(f"PM question from {user.name} failed; using the fixed answer")
            return self._pm_command(store, teams, email, user, message, intent, ctx)
        self._mark(store, [message], user.id, "pm_question", part)
        table = teams_cards.answer_card(getattr(self._get_assistant(), "last_text", "") or "")
        if table is not None:
            part = self._card(part, table)
        from services import audit
        audit.record("pm_question", params={"question": message.text[:500], "lookups": data.calls},
                     result=audit.plain(part, 1000))
        logger.info(f"{user.name} (PM question, {intent.intent}) answered")
        return part

    def _brain_on(self, ctx) -> bool:
        """PM_AGENT=tools (default): a PM's / management's messages go to one AI with lookups and action tools.
        PM_AGENT=rules: the older keyword rules + intent classifier."""
        if os.getenv("PM_AGENT", "tools").strip().lower() == "rules" or self._assistant is False:
            return False
        return bool(ctx["managed"] or ctx.get("own_any") or ctx.get("manager"))

    def _pm_brain(self, store, teams, email, user, m, ctx, earlier):
        """('html', answer) | ('plan', None) | ('timesheet', None) | ('report', message) | ('undo', None) |
        ('intent', Intent) for the handlers. OpenAI down / over budget: the fixed keyword rules, else the error."""
        import copy
        from services import audit
        from services import pm_changes as pc
        from services.lookup_cache import caching
        from services.pm_assistant import Action, PmData
        data = PmData(user, ctx, self.today, lambda: caching(next(get_db_session())),
                      pending_plans=lambda day: self._pending_lines(store, day))
        try:
            got = self._get_assistant().answer(m.text, earlier, data, actions=True)
        except Exception:
            intent = pmc.keyword_intent(m.text, True)
            if intent is None or intent.intent not in PM_INTENTS:
                raise
            logger.exception(f"PM message from {user.name} failed in the AI; using the fixed rules")
            return "intent", intent
        if not isinstance(got, Action):
            part = got
            self._mark(store, [m], user.id, "pm_question", part)
            table = teams_cards.answer_card(getattr(self._get_assistant(), "last_text", "") or "")
            if table is not None:
                part = self._card(part, table)
            audit.record("pm_question", params={"question": m.text[:500], "lookups": data.calls},
                         result=audit.plain(part, 1000))
            logger.info(f"{user.name} (PM message) answered")
            return "html", part
        a, name = got.args or {}, got.name
        audit.record("pm_action", params={"message": m.text[:500], "action": name, "args": a})
        if name == "my_plan":
            return "plan", None
        if name == "fill_my_timesheet":
            return "timesheet", None
        if name == "undo_last_change":
            return "undo", None
        if name == "edit_project":
            return "edit", a
        if name == "edit_tasks":
            return "edit_tasks", a
        if name == "allocate_team":
            return "allocate", a
        if name == "review_timesheets":
            return "review", a
        if name == "edit_user":
            return "edit_user", a
        if name == "offboard_user":
            return "offboard", a
        if name == "new_client":
            a = dict(a)
            found = re.search(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", m.text or "")
            phone = re.search(r"\+?\d[\d\s()-]{7,}\d", m.text or "")
            a["email"] = found.group(0) if found else ""   # from the message itself: the AI never sees them
            a["phone"] = phone.group(0).strip() if phone else ""
            return "new_client", a
        if name == "team_move":
            return "team_move", a
        if name == "management_report":
            msg = copy.copy(m)
            msg.text = " ".join(x for x in ("management report", str(a.get("week") or ""),
                                            "refresh" if a.get("refresh") else "") if x).strip()
            return "report", msg
        first = next((it for it in (a.get("items") or []) if isinstance(it, dict)), {})
        if name in ("add_people", "remove_people"):
            verb = "add" if name == "add_people" else "remove"
            self._text = pc.command_lines(verb, a.get("items"))
            return "intent", Intent("add_people" if verb == "add" else "remove", project=first.get("project"),
                                    task=first.get("task") or None, people=list(first.get("people") or []))
        if name == "change_projects":
            self._text = pc.project_command(a.get("action"), a.get("projects"))
            return "intent", Intent("project_status", project=", ".join(a.get("projects") or []),
                                    task=a.get("action") if a.get("action") in ("deactivate", "activate", "delete")
                                    else "deactivate")
        if name == "approve_request":
            self._text = ""               # a reply to the agent's request, never a direct add
            return "intent", Intent("approve", people=list(a.get("people") or []))
        simple = {"new_project": Intent("new_project", project=(a.get("name") or "").strip() or None),
                  "new_user": Intent("new_user"), "pm_done": Intent("done"), "my_tasks_list": Intent("my_tasks"),
                  "remind_people": Intent("remind", people=list(a.get("people") or []),
                                          everyone_not_posted=bool(a.get("everyone_not_posted"))),
                  "add_me": Intent("request", project=a.get("project"), task=a.get("task") or None)}
        return "intent", simple[name]

    def _pm_edit_project(self, store, user, m, ctx, args: Dict) -> str:
        """edit_project: change fields of one project after a clear yes. Management: any project; a PM in
        CHAT_CHANGE_PM_IDS: their own. undo puts the old values back."""
        from database.agent_store import ChatPendingChange
        from database.repositories.lookup_repo import LookupRepository
        from mcp_server import tools
        from services import pm_changes as pc
        from services import project_edits as pe
        part = self._edit_project_part(store, user, ctx, args, ChatPendingChange, LookupRepository, tools, pc, pe)
        self._mark(store, [m], user.id, "edit_project", part)
        return part

    def _edit_project_part(self, store, user, ctx, args, ChatPendingChange, LookupRepository, tools, pc, pe) -> str:
        manager = bool(ctx.get("manager"))
        target = str(args.get("project") or "").strip()
        changes = args.get("changes") if isinstance(args.get("changes"), dict) else {}
        if not target or not changes:
            if not manager and user.id not in set(settings.get_chat_change_pm_ids()):
                return ("<p>Changing projects from the chat is not switched on for you yet; please do it in "
                        "TaskSprint.</p>")
            return ("<p>Tell me the project and what to change, like <b>set Plaid to In Progress</b> or "
                    "<b>make Varad the PM of Lead Forge AI</b>.</p>")
        pid, pname, refused = self._change_target(user, ctx, target)
        if refused:
            return refused
        m = SimpleMatch(pid, pname)
        client = self._client or self._get_client()
        body = client.project_body(client.get_project(m.id))
        session = next(get_db_session())
        try:
            repo = LookupRepository(session)
            statuses, priorities, types = repo.statuses(), repo.priorities(), repo.project_types()
            users = UserRepository(session).get_active_users()
        finally:
            session.close()
        new, lines, notes = pe.resolve(changes, body, statuses, priorities, types, users, tools.resolve_person)
        note_html = "".join(f"<p>{pmc._esc(n)}</p>" for n in notes)
        if not new:
            return note_html or "<p>Nothing to change.</p>"
        if not manager and new.get("pmId") not in (None, user.id):
            notes_after = "<p>After this you are no longer its PM, so you cannot change it from the chat.</p>"
        else:
            notes_after = ""
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="edit", status="pending", data=json.dumps(
                {"project_id": m.id, "project": m.name, "new": new, "old": {k: body.get(k) for k in new},
                 "lines": lines})))
            store.commit()
        rows = "".join(f"<li>{pmc._esc(label)}: {pmc._esc(a)} \u2192 <b>{pmc._esc(b)}</b></li>"
                       for label, a, b in lines)
        return (f"<p>Change <b>{pmc._esc(m.name)}</b> in TaskSprint?</p><ul>{rows}</ul>" + note_html + notes_after +
                "<p>Reply <b>yes</b> to do it, or <b>no</b>. (<b>undo</b> puts the old values back.)</p>")

    def _change_target(self, user, ctx, target: str):
        """(project id, name, None) for a project the asker may change, or (None, None, reply)."""
        from services import pm_changes as pc
        manager = bool(ctx.get("manager"))
        if not manager and user.id not in set(settings.get_chat_change_pm_ids()):
            return None, None, ("<p>Changing projects from the chat is not switched on for you yet; please do it in "
                                "TaskSprint.</p>")
        m = ctx["all_matcher"].match(target)
        if m.id is None:
            m = ctx["all_matcher"].match(pc._drop_project_word(target))
        if m.id is None:
            found = suggest(target, ctx["all_names"], ctx["all_names"].keys(), ctx["member_ids"], {})
            did = f" Did you mean: {', '.join(found)}?" if found else ""
            return None, None, f"<p>I could not find a project '{pmc._esc(target)}' in TaskSprint.{did}</p>"
        if not manager and ctx["all_projects"][m.id].get("pmId") != user.id:
            return None, None, f"<p>{pmc._esc(m.name)} is not one of your projects, so I cannot change it.</p>"
        return m.id, m.name, None

    def _pm_edit_tasks(self, store, user, m, ctx, args: Dict) -> str:
        """edit_tasks: change fields of tasks in one project after a clear yes; undo puts the old values back."""
        part = self._edit_tasks_part(store, user, ctx, args)
        self._mark(store, [m], user.id, "edit_tasks", part)
        return part

    def _edit_tasks_part(self, store, user, ctx, args: Dict) -> str:
        from database.agent_store import ChatPendingChange
        from database.repositories.lookup_repo import LookupRepository
        from mcp_server import tools
        from services import project_edits as pe
        target = str(args.get("project") or "").strip()
        wanted = [str(t).strip() for t in args.get("tasks") or [] if str(t).strip()]
        changes = args.get("changes") if isinstance(args.get("changes"), dict) else {}
        if not target or not wanted or not changes:
            return ("<p>Tell me the project, the task and what to change, like <b>mark Testing in Protecta as "
                    "completed</b> or <b>Development in Plaid: estimate 40h</b>.</p>")
        pid, pname, refused = self._change_target(user, ctx, target)
        if refused:
            return refused
        _, tasks = self._project_people(pid)
        notes, chosen = [], []
        if any(normalize(w) in ("all", "all tasks", "every task", "everything") for w in wanted):
            chosen = [t for t in tasks if t.get("active")]
        else:
            matcher = NameMatcher({t["id"]: t["name"] for t in tasks})
            for w in wanted:
                hit = matcher.match(w)
                task = next((t for t in tasks if t["id"] == hit.id), None)
                if task is None:
                    notes.append(f"{pname} has no task '{w}'. Its tasks: "
                                 f"{', '.join(t['name'] for t in tasks if t.get('active')) or 'none'}.")
                elif task not in chosen:
                    chosen.append(task)
        if "name" in changes and len(chosen) > 1:
            changes = {k: v for k, v in changes.items() if k != "name"}
            notes.append("A new name is for one task at a time; the name was left out.")
        if len(chosen) > MAX_REMOVE_PROJECTS:
            return f"<p>That is {len(chosen)} tasks; I can change at most {MAX_REMOVE_PROJECTS} at a time.</p>"
        if not chosen:
            return "".join(f"<p>{pmc._esc(n)}</p>" for n in notes) or "<p>Nothing to change.</p>"
        client = self._client or self._get_client()
        session = next(get_db_session())
        try:
            repo = LookupRepository(session)
            statuses, priorities, types = repo.statuses(), repo.priorities(), repo.task_types()
            users = UserRepository(session).get_active_users()
        finally:
            session.close()
        plan, said = [], set()
        for task in chosen:
            body = client.task_body(client.get_task(task["id"]))
            new, lines, more = pe.resolve(changes, body, statuses, priorities, types, users, tools.resolve_person,
                                          fields=pe.TASK_FIELDS)
            for n in more:
                if n.startswith(("Status is already", "Priority is already", "Billable is already", "Active is",
                                 "Task type is already", "Estimated time is already")) and len(chosen) > 1:
                    n = f"{task['name']}: {n}"
                if n not in said:
                    said.add(n)
                    notes.append(n)
            if new:
                plan.append({"id": task["id"], "name": task["name"], "new": new,
                             "old": {k: body.get(k) for k in new}, "lines": lines})
        note_html = "".join(f"<p>{pmc._esc(n)}</p>" for n in notes)
        if not plan:
            return note_html or "<p>Nothing to change.</p>"
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="edit_tasks", status="pending", data=json.dumps(
                {"project_id": pid, "project": pname, "tasks": plan})))
            store.commit()
        e = pmc._esc
        items = "".join(f"<li><b>{e(t['name'])}</b>: " + "; ".join(f"{e(l)} {e(a)} \u2192 <b>{e(b)}</b>"
                                                                  for l, a, b in t["lines"]) + "</li>" for t in plan)
        completed = any(l == "Status" and b.lower() == "completed" for t in plan for l, a, b in t["lines"])
        mail = ("<p>TaskSprint emails the people on a task (and the PM) when it is set to Completed.</p>"
                if completed else "")
        count = f"{len(plan)} task{'s' if len(plan) != 1 else ''}"
        return (f"<p>Change {count} in <b>{e(pname)}</b> in TaskSprint?</p><ul>{items}</ul>" + note_html + mail +
                "<p>Reply <b>yes</b> to do it, or <b>no</b>. (<b>undo</b> puts the old values back.)</p>")

    def _confirm_edit_tasks(self, store, user, message, change, data) -> str:
        from database.agent_store import _utcnow
        client = self._client or self._get_client()
        ok, failed = [], []
        for t in data.get("tasks") or []:
            try:
                client.update_task(t["id"], t.get("new") or {})
            except TaskSprintError as exc:
                logger.error(f"Editing task {t.get('name')} for {user.name} failed: {exc}")
                failed.append(f"{t.get('name')}: {exc}{pc_access_note(str(exc))}")
                continue
            t["ok"] = True
            ok.append(f"{t['name']}: " + "; ".join(f"{l} {b}" for l, a, b in t.get("lines") or []))
        change.status = "failed" if failed and not ok else "partly" if failed else "done"
        change.decided_at = _utcnow()
        change.data = json.dumps(data)
        store.commit()
        e = pmc._esc
        part = ""
        if ok:
            part += (f"<p>\u2705 Done in TaskSprint ({e(data.get('project'))}):</p><ul>"
                     + "".join(f"<li>{e(x)}</li>" for x in ok) + "</ul>" + UNDO_HINT)
            logger.info(f"{user.name}: edited {len(ok)} task(s) in {data.get('project')} in TaskSprint.")
        if failed:
            part += ("<p>TaskSprint did not change these:</p><ul>" + "".join(f"<li>{e(x)}</li>" for x in failed)
                     + "</ul>")
        self._mark(store, [message], user.id, "change_yes", part)
        return part

    def _pm_allocate(self, store, user, m, ctx, args: Dict) -> str:
        """allocate_team: allocations in TaskSprint for members of the asker's projects (management: any), shown
        first, saved after a clear yes (TaskSprint emails each person); undo deletes exactly those rows."""
        part = self._allocate_part(store, user, ctx, args)
        self._mark(store, [m], user.id, "allocate_team", part)
        return part

    def _allocate_part(self, store, user, ctx, args: Dict) -> str:
        from database.agent_store import ChatPendingChange
        from mcp_server import tools
        items = [it for it in args.get("items") or [] if isinstance(it, dict)]
        if not items:
            return ("<p>Tell me who, which project and task, how many hours and when, like <b>allocate Mayur 4h on "
                    "Protecta - Testing tomorrow</b>.</p>")
        session = next(get_db_session())
        try:
            active_users = UserRepository(session).get_active_users()
        finally:
            session.close()
        rows, notes, checked = [], [], {}
        for it in items:
            target = str(it.get("project") or "").strip()
            pid, pname, refused = self._change_target(user, ctx, target)
            if refused:
                notes.append(re.sub(r"<[^>]+>", "", refused))
                continue
            project = ctx["all_projects"][pid]
            if not project.get("active") or (project.get("statusName") or "").strip().lower() in CLOSED_STATUSES:
                notes.append(f"{pname} is not open (inactive or {project.get('statusName') or 'closed'}); "
                             "make it active / In Progress first.")
                continue
            if pid not in checked:
                checked[pid] = self._project_people(pid)
            members, tasks = checked[pid]
            hit = NameMatcher({t["id"]: t["name"] for t in tasks if t.get("active")}).match(str(it.get("task") or ""))
            task = next((t for t in tasks if t["id"] == hit.id), None)
            if task is None:
                notes.append(f"{pname} has no active task '{it.get('task')}'. Its tasks: "
                             f"{', '.join(t['name'] for t in tasks if t.get('active')) or 'none'}.")
                continue
            try:
                hours = float(it.get("hours") or 0)
            except (TypeError, ValueError):
                hours = 0
            if not 0 < hours <= 12:
                notes.append(f"{it.get('hours')} hours a day is not possible (more than 0, at most 12).")
                continue
            try:
                start = date.fromisoformat(str(it.get("start_date"))[:10])
                end = date.fromisoformat(str(it.get("end_date") or it.get("start_date"))[:10])
            except ValueError:
                notes.append(f"I could not read the dates for {pname} - {task['name']}.")
                continue
            if end < start or (end - start).days > 31 or start < self.today - timedelta(days=7) or \
                    end > self.today + timedelta(days=90):
                notes.append(f"{start:%d %b} to {end:%d %b} is not a range I can plan (up to 31 days, from a week "
                             "ago to three months ahead).")
                continue
            days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
            days = [d for d in days if not is_weekend(d) and not is_holiday(d)]
            if not days:
                notes.append(f"{start:%a %d %b}" + (f" to {end:%a %d %b}" if end != start else "") +
                             " has no working day.")
                continue
            for name in it.get("people") or []:
                try:
                    person = tools.resolve_person(str(name), active_users)
                except ValueError as exc:
                    notes.append(str(exc))
                    continue
                if person.id not in members or person.id not in task["user_ids"]:
                    notes.append(f"{person.name} is not on {pname} - {task['name']}; send 'add {person.name} to "
                                 f"{pname} - {task['name']}' first.")
                    continue
                for d in days:
                    rows.append({"user_id": person.id, "name": person.name, "project_id": pid, "project": pname,
                                 "task_id": task["id"], "task": task["name"], "day": d.isoformat(),
                                 "seconds": int(round(hours * 3600))})
        note_html = "".join(f"<p>{pmc._esc(n)}</p>" for n in dict.fromkeys(notes))
        if not rows:
            return note_html or "<p>Nothing to plan.</p>"
        if len(rows) > 120:
            return note_html + f"<p>That is {len(rows)} allocation rows; I can save at most 120 at a time.</p>"
        # what each person already has on those days
        session = next(get_db_session())
        try:
            repo = ResourceAllocationRepository(session)
            have = {}
            for r in rows:
                key = (r["user_id"], r["day"])
                if key not in have:
                    have[key] = sum(x.get("seconds") or 0 for x in repo.get_user_day_allocations(
                        r["user_id"], date.fromisoformat(r["day"])))
        finally:
            session.close()
        total = defaultdict(int)
        for r in rows:
            total[(r["user_id"], r["day"])] += r["seconds"]
        heavy = sorted({f"{r['name']} would have {(have[(r['user_id'], r['day'])] + total[(r['user_id'], r['day'])]) / 3600:g} h "
                        f"on {date.fromisoformat(r['day']):%a %d %b}" for r in rows
                        if have[(r["user_id"], r["day"])] + total[(r["user_id"], r["day"])] > 9 * 3600})
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="allocate", status="pending",
                                        data=json.dumps({"rows": rows})))
            store.commit()
        e = pmc._esc
        lines = defaultdict(list)
        for r in rows:
            lines[(r["name"], r["project"], r["task"], r["seconds"])].append(date.fromisoformat(r["day"]))
        items_html = "".join(
            f"<li><b>{e(n)}</b>: {e(p)} - {e(t)}, {s / 3600:g} h on " + e(", ".join(f"{d:%a %d %b}" for d in ds))
            + "</li>" for (n, p, t, s), ds in lines.items())
        warn = ("<p>\u26a0\ufe0f " + e("; ".join(heavy)) + " (with what is already planned).</p>") if heavy else ""
        return (f"<p>Allocate in TaskSprint ({len(rows)} row{'s' if len(rows) != 1 else ''})?</p><ul>{items_html}</ul>"
                + note_html + warn + "<p>TaskSprint emails each person about their allocation. Reply <b>yes</b> to "
                "save it, or <b>no</b>. (<b>undo</b> deletes these allocations again.)</p>")

    def _confirm_allocate(self, store, user, message, change, data) -> str:
        from database.agent_store import _utcnow
        client = self._client or self._get_client()
        groups = defaultdict(list)
        for r in data.get("rows") or []:
            groups[(r["project_id"], r["day"])].append(r)
        ok, failed, created = 0, [], []
        for (pid, day), group in groups.items():
            d = date.fromisoformat(day)
            before = self._allocation_ids(group, d)
            try:
                # A PM allocating someone else: TaskSprint emails them; their own rows: no email.
                client.create_allocation(pid, d, [{"employeeId": r["user_id"], "taskId": r["task_id"],
                                                   "seconds": r["seconds"]} for r in group],
                                         notify=any(r["user_id"] != user.id for r in group))
            except TaskSprintError as exc:
                logger.error(f"Allocating on {group[0]['project']} {day} for {user.name} failed: {exc}")
                failed.append(f"{group[0]['project']} on {d:%a %d %b}: {exc}{pc_access_note(str(exc))}")
                continue
            ok += len(group)
            created += sorted(self._allocation_ids(group, d) - before)
        data["created"] = created              # what undo deletes
        change.status = "failed" if failed and not ok else "partly" if failed else "done"
        change.decided_at = _utcnow()
        change.data = json.dumps(data)
        store.commit()
        e = pmc._esc
        part = ""
        if ok:
            people = sorted({r["name"] for r in data.get("rows") or []})
            part += (f"<p>\u2705 Allocated in TaskSprint: {ok} row{'s' if ok != 1 else ''} for "
                     f"{e(', '.join(people))}. TaskSprint emails them.</p>" + UNDO_HINT)
            logger.info(f"{user.name}: allocated {ok} row(s) for {', '.join(people)} in TaskSprint.")
        if failed:
            part += ("<p>TaskSprint did not save these:</p><ul>" + "".join(f"<li>{e(x)}</li>" for x in failed)
                     + "</ul>")
        self._mark(store, [message], user.id, "change_yes", part)
        return part

    def _allocation_ids(self, group, day: date) -> set:
        """Ids of the allocation rows matching these rows (person, task, hours) on that day."""
        session = next(get_db_session())
        try:
            repo = ResourceAllocationRepository(session)
            ids = set()
            for uid in {r["user_id"] for r in group}:
                want = {(r["task_id"], r["seconds"]) for r in group if r["user_id"] == uid}
                ids |= {x["id"] for x in repo.get_user_day_allocations(uid, day)
                        if (x.get("taskId"), x.get("seconds")) in want}
            return ids
        finally:
            session.close()

    def _pm_review(self, store, user, m, ctx, args: Dict) -> str:
        """review_timesheets: approve / reject Pending entries on the asker's projects (management: all) after a
        clear yes. Not undoable (only the person can retract an entry)."""
        part = self._review_part(store, user, ctx, args)
        self._mark(store, [m], user.id, "review_timesheets", part)
        return part

    def _pending_for(self, user, ctx, args: Dict):
        """(entries, notes): the Pending entries the asker may approve, filtered as asked."""
        from database.repositories.timesheet_repo import TimesheetRepository
        from mcp_server import tools
        from services import pm_changes as pc
        notes = []
        try:
            start = date.fromisoformat(str(args.get("start_date"))[:10]) if args.get("start_date") \
                else self.today - timedelta(days=90)
            end = date.fromisoformat(str(args.get("end_date"))[:10]) if args.get("end_date") else self.today
        except ValueError:
            return [], ["I could not read those dates."]
        session = next(get_db_session())
        try:
            entries = TimesheetRepository(session).get_pending_entries(start, end)
            active_users = UserRepository(session).get_active_users()
        finally:
            session.close()
        manager = bool(ctx.get("manager"))
        entries = [x for x in entries if manager or x.get("pmId") == user.id]
        own = [x for x in entries if x["userId"] == user.id]
        if own:
            entries = [x for x in entries if x["userId"] != user.id]
            notes.append(f"Your own {len(own)} entr{'y' if len(own) == 1 else 'ies'} are left out: another "
                         "approver should approve them.")
        wanted_people = set()
        for n in args.get("people") or []:
            try:
                wanted_people.add(tools.resolve_person(str(n), active_users).id)
            except ValueError as exc:
                notes.append(str(exc))
        if args.get("people"):
            entries = [x for x in entries if x["userId"] in wanted_people]
        if args.get("projects"):
            ids = set()
            for t in args.get("projects") or []:
                hit = ctx["all_matcher"].match(str(t))
                if hit.id is None:
                    hit = ctx["all_matcher"].match(pc._drop_project_word(str(t)))
                if hit.id is None:
                    notes.append(f"I could not find a project '{t}' in TaskSprint.")
                else:
                    ids.add(hit.id)
            entries = [x for x in entries if x["projectId"] in ids]
        try:
            older = int(args.get("older_than_days") or 0)
        except (TypeError, ValueError):
            older = 0
        if older > 0:
            entries = [x for x in entries if _as_date(x["date"]) <= self.today - timedelta(days=older)]
        return entries, notes

    def _review_part(self, store, user, ctx, args: Dict) -> str:
        from database.agent_store import ChatPendingChange
        if not ctx.get("manager") and user.id not in set(settings.get_chat_change_pm_ids()):
            return ("<p>Approving timesheets from the chat is not switched on for you yet; please use TaskSprint's "
                    "Approvals page.</p>")
        approve = (args.get("decision") or "approve") != "reject"
        reason = str(args.get("reason") or "").strip()
        if not approve and not reason:
            return "<p>What reason should the people see for the rejection?</p>"
        entries, notes = self._pending_for(user, ctx, args)
        note_html = "".join(f"<p>{pmc._esc(n)}</p>" for n in notes)
        if not entries:
            return note_html + "<p>Nothing is waiting for your approval with that.</p>"
        if len(entries) > 300:
            return note_html + f"<p>That is {len(entries)} entries; I can do at most 300 at a time. Narrow it down.</p>"
        groups = defaultdict(lambda: [0, 0, None])
        for x in entries:
            g = groups[(x["userName"], x["projectName"])]
            g[0] += 1
            g[1] += x["seconds"] or 0
            d = _as_date(x["date"])
            g[2] = d if g[2] is None or d < g[2] else g[2]
        e = pmc._esc
        rows = "".join(f"<li><b>{e(p)}</b> on {e(pr)}: {s / 3600:g} h in {n} entr{'y' if n == 1 else 'ies'}, "
                       f"from {d:%d %b}</li>" for (p, pr), (n, s, d) in sorted(groups.items()))
        total = sum(x["seconds"] or 0 for x in entries) / 3600
        email_rows = [] if approve else [
            {"submitedById": x["userId"], "projectName": x["projectName"], "taskName": x["taskName"],
             "duration": x["seconds"], "date": f"{_as_date(x['date']):%d-%m-%Y}", "ticket": x["ticket"] or "",
             "description": x["description"] or ""} for x in entries]
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="review", status="pending", data=json.dumps(
                {"approve": approve, "ids": [x["id"] for x in entries], "reason": reason,
                 "email_rows": email_rows, "hours": total})))
            store.commit()
        verb = "Approve" if approve else "Reject"
        after = ("TaskSprint shows the agent account as the approver (the audit log keeps that it was you). "
                 if approve else f"Reason they will see: \u201c{e(reason)}\u201d. TaskSprint emails each person. ")
        return (note_html + f"<p>{verb} {len(entries)} timesheet entr{'y' if len(entries) == 1 else 'ies'} "
                f"({total:g} h)?</p><ul>{rows}</ul><p>{after}This cannot be undone from the chat"
                f"{'' if approve else ' (the person corrects and submits again)'}. Reply <b>yes</b> to "
                f"{verb.lower()}, or <b>no</b>.</p>")

    def _confirm_review(self, store, user, message, change, data) -> str:
        from database.agent_store import _utcnow
        from database.repositories.timesheet_repo import TimesheetRepository
        client = self._client or self._get_client()
        session = next(get_db_session())
        try:                               # only what is still waiting (someone may have acted meanwhile)
            still = {x["id"] for x in TimesheetRepository(session).get_pending_entries(
                self.today - timedelta(days=400), self.today + timedelta(days=60))}
        finally:
            session.close()
        ids = [i for i in data.get("ids") or [] if i in still]
        rows = [r for r, i in zip(data.get("email_rows") or [], data.get("ids") or []) if i in still]
        approve, done, failed = bool(data.get("approve")), 0, []
        for n in range(0, len(ids), 100):
            batch = ids[n:n + 100]
            try:
                client.review_timesheets(batch, approve, data.get("reason") or "",
                                         [] if approve else rows[n:n + 100])
                done += len(batch)
            except TaskSprintError as exc:
                logger.error(f"Timesheet review for {user.name} failed: {exc}")
                failed.append(f"{exc}{pc_access_note(str(exc))}")
        change.status = "failed" if failed and not done else "partly" if failed else "final"
        change.decided_at = _utcnow()
        store.commit()
        gone = len(data.get("ids") or []) - len(ids)
        part = ""
        if done:
            part += (f"<p>\u2705 {'Approved' if approve else 'Rejected'} {done} timesheet "
                     f"entr{'y' if done == 1 else 'ies'} in TaskSprint.</p>")
            logger.info(f"{user.name}: {'approved' if approve else 'rejected'} {done} timesheet entries.")
        if gone:
            part += f"<p>{gone} were no longer waiting (already approved, rejected or retracted).</p>"
        if failed:
            part += "<p>TaskSprint did not take these: " + pmc._esc("; ".join(failed)) + "</p>"
        if not part:
            part = "<p>Nothing was waiting any more.</p>"
        self._mark(store, [message], user.id, "change_yes", part)
        return part

    def _account_of(self, user, ctx, name: str, include_inactive: bool):
        """(person, None) for a person management may change, or (None, reply)."""
        from mcp_server import tools
        if not ctx.get("manager"):
            return None, ("<p>Changing people's TaskSprint accounts from the chat is for management only; please "
                          "ask them or do it in TaskSprint.</p>")
        session = next(get_db_session())
        try:
            repo = UserRepository(session)
            people = repo.get_active_users()
            if include_inactive:
                known = {u.id for u in people}
                people += [u for u in repo.get_inactive_users() if u.id not in known]
        finally:
            session.close()
        try:
            person = tools.resolve_person(str(name or ""), [u for u in people if u.id != AGENT_ACCOUNT_ID])
        except ValueError as exc:
            return None, f"<p>{pmc._esc(exc)}</p>"
        return person, None

    def _pm_edit_user(self, store, user, m, ctx, args: Dict) -> str:
        part = self._edit_user_part(store, user, ctx, args)
        self._mark(store, [m], user.id, "edit_user", part)
        return part

    def _edit_user_part(self, store, user, ctx, args: Dict) -> str:
        from database.agent_store import ChatPendingChange
        from mcp_server import tools
        from services import user_edits as ue
        changes = args.get("changes") if isinstance(args.get("changes"), dict) else {}
        person, refused = self._account_of(user, ctx, args.get("person"), include_inactive=True)
        if refused:
            return refused
        if not changes:
            return ("<p>Tell me what to change, like <b>Rohan's supervisor is now Varad</b> or <b>move Sakshi to "
                    "the Salesforce department</b>.</p>")
        if person.id == user.id and ({"role", "active"} & set(changes)):
            return "<p>You cannot change your own role or switch off your own account from the chat.</p>"
        client = self._client or self._get_client()
        body = client.user_body(client.get_user(person.id))
        roles, departments, _, supervisors, _ = self._new_user_lookups()
        new, lines, notes = ue.resolve(changes, body, roles, departments, supervisors, tools.resolve_person,
                                       person.id)
        note_html = "".join(f"<p>{pmc._esc(n)}</p>" for n in notes)
        if not new:
            return note_html or "<p>Nothing to change.</p>"
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="edit_user", status="pending", data=json.dumps(
                {"user_id": person.id, "name": person.name, "new": new, "old": {k: body.get(k) for k in new},
                 "lines": lines}, default=str)))
            store.commit()
        e = pmc._esc
        rows = "".join(f"<li>{e(label)}: {e(a)} \u2192 <b>{e(b)}</b></li>" for label, a, b in lines)
        return (f"<p>Change <b>{e(person.name)}</b> in TaskSprint?</p><ul>{rows}</ul>" + note_html +
                "<p>Reply <b>yes</b> to do it, or <b>no</b>. (<b>undo</b> puts the old values back.)</p>")

    def _pm_offboard(self, store, user, m, ctx, args: Dict) -> str:
        part = self._offboard_part(store, user, ctx, args)
        self._mark(store, [m], user.id, "offboard_user", part)
        return part

    def _offboard_part(self, store, user, ctx, args: Dict) -> str:
        from database.agent_store import ChatPendingChange
        from database.repositories.lookup_repo import LookupRepository
        from database.repositories.timesheet_repo import TimesheetRepository
        person, refused = self._account_of(user, ctx, args.get("person"), include_inactive=False)
        if refused:
            return refused
        if person.id == user.id:
            return "<p>You cannot offboard yourself from the chat.</p>"
        try:
            last = date.fromisoformat(str(args.get("last_day"))[:10]) if args.get("last_day") else self.today
        except ValueError:
            last = self.today
        e = pmc._esc
        leads = sorted(p["name"] for p in ctx["all_projects"].values() if p.get("pmId") == person.id and p.get("active")
                       and (p.get("statusName") or "").strip().lower() not in CLOSED_STATUSES)
        if leads:
            return (f"<p>{e(person.name)} is still the PM of {e(', '.join(leads))}. Give those projects a new PM "
                    f"first (e.g. <b>make Varad the PM of {e(leads[0])}</b>), then ask again.</p>")
        session = next(get_db_session())
        try:
            look = LookupRepository(session)
            pids = look.user_project_ids(person.id)
            reports = [r["name"] for r in look.supervised_by(person.id)]
            allocations = ResourceAllocationRepository(session).get_user_allocations_from(
                person.id, last + timedelta(days=1))
            waiting = [x for x in TimesheetRepository(session).get_pending_entries(
                self.today - timedelta(days=120), self.today) if x["userId"] == person.id]
        finally:
            session.close()
        changes = []
        for pid in pids:
            project = ctx["all_projects"].get(pid)
            if project is None or project.get("pmId") == person.id:
                continue                     # their own (closed) projects stay as they are
            members, tasks = self._project_people(pid)
            on = [[t["id"], t["name"], [person.id]] for t in tasks if person.id in t["user_ids"]]
            if person.id in members or on:
                changes.append({"project_id": pid, "project": project["name"], "people": [[person.id, person.name]],
                                "whole_project": person.id in members, "tasks": on})
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="offboard", status="pending", data=json.dumps(
                {"user_id": person.id, "name": person.name, "changes": changes,
                 "allocations": [a["id"] for a in allocations]})))
            store.commit()
        names = ", ".join(c["project"] for c in changes[:15]) + (f" and {len(changes) - 15} more"
                                                                 if len(changes) > 15 else "")
        steps = ["Make the TaskSprint account inactive (they can no longer sign in)"]
        if changes:
            steps.append(f"Take them off {len(changes)} project{'s' if len(changes) != 1 else ''} and their tasks: "
                         f"{names}")
        if allocations:
            steps.append(f"Delete {len(allocations)} allocation{'s' if len(allocations) != 1 else ''} from "
                         f"{last + timedelta(days=1):%a %d %b} on")
        notes = []
        if reports:
            notes.append(f"They supervise {', '.join(reports)}: give them a new supervisor (e.g. '{reports[0]}'s "
                         "supervisor is now ...').")
        if waiting:
            notes.append(f"{len(waiting)} of their timesheet entr{'y is' if len(waiting) == 1 else 'ies are'} still "
                         "waiting for approval.")
        return (f"<p>Offboard <b>{e(person.name)}</b> (last day {last:%a %d %b})?</p><ul>" +
                "".join(f"<li>{e(x)}</li>" for x in steps) + "</ul>" + "".join(f"<p>{e(n)}</p>" for n in notes) +
                "<p>Their logged hours stay. Reply <b>yes</b> to do it, or <b>no</b>. (<b>undo</b> makes the account "
                "active and puts them back on the projects and tasks; deleted allocations do not come back.)</p>")

    def _confirm_user_change(self, store, user, message, change, data) -> str:
        """yes to edit_user / offboard."""
        from database.agent_store import _utcnow
        client = self._client or self._get_client()
        e = pmc._esc
        ok, failed = [], []
        if change.kind == "edit_user":
            try:
                client.update_user(data["user_id"], data.get("new") or {})
                ok.append(f"{data['name']}: " + "; ".join(f"{l} {b}" for l, a, b in data.get("lines") or []))
            except TaskSprintError as exc:
                failed.append(f"{data['name']}: {exc}{pc_access_note(str(exc))}")
        else:
            for c in data.get("changes") or []:
                try:
                    for task_id, task_name, ids in c.get("tasks", []):
                        client.remove_task_users(task_id, ids)
                    if c.get("whole_project"):
                        client.remove_project_users(c["project_id"], [data["user_id"]])
                    c["ok"] = True
                except TaskSprintError as exc:
                    failed.append(f"{c.get('project')}: {exc}{pc_access_note(str(exc))}")
            gone = 0
            for aid in data.get("allocations") or []:
                try:
                    client.delete_allocation(aid)
                    gone += 1
                except TaskSprintError as exc:
                    failed.append(f"allocation {aid}: {exc}")
            try:
                client.update_user(data["user_id"], {"active": False})
                data["deactivated"] = True
                done_projects = sum(1 for c in data.get("changes") or [] if c.get("ok"))
                ok.append(f"{data['name']}: account inactive, off {done_projects} project(s)"
                          + (f", {gone} allocation(s) deleted" if gone else ""))
            except TaskSprintError as exc:
                failed.append(f"making the account inactive: {exc}{pc_access_note(str(exc))}")
        change.status = "failed" if failed and not ok else "partly" if failed else "done"
        change.decided_at = _utcnow()
        change.data = json.dumps(data, default=str)
        store.commit()
        part = ""
        if ok:
            part += "<p>\u2705 Done in TaskSprint:</p><ul>" + "".join(f"<li>{e(x)}</li>" for x in ok) + "</ul>"
            part += UNDO_HINT
            logger.info(f"{user.name}: {change.kind} {data.get('name')} in TaskSprint.")
        if failed:
            part += "<p>TaskSprint did not make these:</p><ul>" + "".join(f"<li>{e(x)}</li>" for x in failed) + "</ul>"
        self._mark(store, [message], user.id, "change_yes", part)
        return part

    def _pm_new_client(self, store, user, m, ctx, args: Dict) -> str:
        part = self._new_client_part(store, user, ctx, args)
        self._mark(store, [m], user.id, "new_client", part)
        return part

    def _new_client_part(self, store, user, ctx, args: Dict) -> str:
        from database.agent_store import ChatPendingChange
        from database.repositories.lookup_repo import LookupRepository
        if not ctx.get("manager"):
            return "<p>Adding clients from the chat is for management only; please ask them or add it in TaskSprint.</p>"
        name = re.sub(r"\s+", " ", str(args.get("name") or "")).strip(" \"'.")
        if not name:
            return "<p>What is the client's name?</p>"
        if len(name) > 100:
            return "<p>That name is too long for TaskSprint (at most 100 characters).</p>"
        session = next(get_db_session())
        try:
            clients = LookupRepository(session).all_clients()
        finally:
            session.close()
        same = next((c for c in clients if normalize(c["name"]) == normalize(name)), None)
        if same is not None:
            state = "" if same.get("active") else " (inactive)"
            return f"<p>The client <b>{pmc._esc(same['name'])}</b>{state} is already in TaskSprint.</p>"
        close = [c["name"] for c in clients if normalize(name) in normalize(c["name"])
                 or normalize(c["name"]) in normalize(name)][:3]
        details = {k: str(args.get(k) or "").strip()[:500] for k in ("email", "phone", "country", "address", "notes")}
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="new_client", status="pending",
                                        data=json.dumps({"name": name, **details})))
            store.commit()
        e = pmc._esc
        facts = "".join(f"<li>{e(k.capitalize())}: {e(v)}</li>" for k, v in details.items() if v)
        similar = (f"<p>Similar clients already there: {e(', '.join(close))}.</p>" if close else "")
        return (f"<p>Create the client <b>{e(name)}</b> in TaskSprint?</p>" + (f"<ul>{facts}</ul>" if facts else "")
                + similar + "<p>Reply <b>yes</b> to create it, or <b>no</b>. (<b>undo</b> makes it inactive "
                "again.)</p>")

    def _pm_team_move(self, store, user, m, ctx, args: Dict) -> str:
        part = self._team_move_part(store, user, ctx, args)
        self._mark(store, [m], user.id, "team_move", part)
        return part

    def _team_move_part(self, store, user, ctx, args: Dict) -> str:
        from database.agent_store import ChatPendingChange
        from mcp_server import tools
        move = (args.get("mode") or "copy") == "move"
        src, sname, refused = self._change_target(user, ctx, str(args.get("from_project") or ""))
        if refused:
            return refused
        dst, dname, refused = self._change_target(user, ctx, str(args.get("to_project") or ""))
        if refused:
            return refused
        if src == dst:
            return "<p>That is the same project twice.</p>"
        target = ctx["all_projects"][dst]
        if not target.get("active") or (target.get("statusName") or "").strip().lower() in CLOSED_STATUSES:
            return (f"<p>{pmc._esc(dname)} is not open (inactive or {pmc._esc(target.get('statusName') or 'closed')}); "
                    "make it active / In Progress first.</p>")
        src_members, src_tasks = self._project_people(src)
        dst_members, dst_tasks = self._project_people(dst)
        session = next(get_db_session())
        try:
            active = UserRepository(session).get_active_users()
        finally:
            session.close()
        source_pm = ctx["all_projects"][src].get("pmId")
        pool = [u for u in active if u.id in src_members and u.id not in (source_pm, AGENT_ACCOUNT_ID)]
        notes = []
        if args.get("people"):
            chosen = []
            for n in args.get("people") or []:
                try:
                    p = tools.resolve_person(str(n), pool)
                except ValueError:
                    notes.append(f"{n} is not a member of {sname} (or is its PM).")
                    continue
                if p not in chosen:
                    chosen.append(p)
        else:
            chosen = pool
        if not chosen:
            return "".join(f"<p>{pmc._esc(n)}</p>" for n in notes) or f"<p>Nobody but the PM is on {pmc._esc(sname)}.</p>"
        task = None
        if args.get("to_task"):
            hit = NameMatcher({t["id"]: t["name"] for t in dst_tasks if t.get("active")}).match(str(args["to_task"]))
            task = next((t for t in dst_tasks if t["id"] == hit.id), None)
            if task is None:
                return (f"<p>{pmc._esc(dname)} has no active task '{pmc._esc(args['to_task'])}'. Its tasks: "
                        f"{pmc._esc(', '.join(t['name'] for t in dst_tasks if t.get('active')) or 'none')}.</p>")
        already = [p.name for p in chosen if p.id in dst_members and (task is None or p.id in task["user_ids"])]
        add = {"project_id": dst, "project": dname, "people": [[p.id, p.name] for p in chosen],
               "add_project": [p.id for p in chosen if p.id not in dst_members],
               "tasks": ([[task["id"], task["name"], [p.id for p in chosen if p.id not in task["user_ids"]]]]
                         if task else [])}
        remove = None
        if move:
            ids = [p.id for p in chosen]
            remove = {"project_id": src, "project": sname, "people": [[p.id, p.name] for p in chosen],
                      "whole_project": True,
                      "tasks": [[t["id"], t["name"], [i for i in ids if i in t["user_ids"]]] for t in src_tasks
                                if any(i in t["user_ids"] for i in ids)]}
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="team_move", status="pending",
                                        data=json.dumps({"move": move, "add": add, "remove": remove})))
            store.commit()
        e = pmc._esc
        names = ", ".join(p.name for p in chosen)
        where = f"<b>{e(dname)}</b>" + (f" - <b>{e(task['name'])}</b>" if task else "")
        steps = [f"Put {len(chosen)} {'person' if len(chosen) == 1 else 'people'} on {where}: {e(names)}"]
        if already:
            steps.append(f"Already there (no change): {e(', '.join(already))}")
        if move:
            steps.append(f"Take them off <b>{e(sname)}</b> and its tasks")
        return (f"<p>{'Move' if move else 'Copy'} the team from <b>{e(sname)}</b> to <b>{e(dname)}</b> in "
                "TaskSprint?</p><ul>" + "".join(f"<li>{x}</li>" for x in steps) + "</ul>" +
                "".join(f"<p>{e(n)}</p>" for n in notes) +
                "<p>Reply <b>yes</b> to do it, or <b>no</b>. (<b>undo</b> puts everything back.)</p>")

    def _confirm_more(self, store, user, message, change, data) -> str:
        """yes to new_client / team_move."""
        from database.agent_store import _utcnow
        client = self._client or self._get_client()
        e = pmc._esc
        ok, failed = [], []
        if change.kind == "new_client":
            try:
                made = client.create_client(data["name"], data.get("email"), data.get("phone"), data.get("country"),
                                            data.get("address"), data.get("notes"))
                data["client_id"] = (made or {}).get("id")
                ok.append(f"Client {data['name']} created")
            except TaskSprintError as exc:
                failed.append(f"{data['name']}: {exc}{pc_access_note(str(exc))}")
        else:
            add, remove = data.get("add") or {}, data.get("remove")
            try:
                if add.get("add_project"):
                    client.add_project_users(add["project_id"], add["add_project"])
                for task_id, task_name, ids in add.get("tasks", []):
                    if ids:
                        client.add_task_users(task_id, ids)
                add["ok"] = True
                ok.append(f"{len(add.get('people') or [])} people on {add['project']}")
            except TaskSprintError as exc:
                failed.append(f"{add.get('project')}: {exc}{pc_access_note(str(exc))}")
            if remove and add.get("ok"):              # never take them off before they are on the new project
                try:
                    for task_id, task_name, ids in remove.get("tasks", []):
                        client.remove_task_users(task_id, ids)
                    client.remove_project_users(remove["project_id"], [p[0] for p in remove.get("people") or []])
                    remove["ok"] = True
                    ok.append(f"taken off {remove['project']}")
                except TaskSprintError as exc:
                    failed.append(f"{remove.get('project')}: {exc}{pc_access_note(str(exc))}")
        change.status = "failed" if failed and not ok else "partly" if failed else "done"
        change.decided_at = _utcnow()
        change.data = json.dumps(data)
        store.commit()
        part = ""
        if ok:
            part += f"<p>\u2705 Done in TaskSprint: {e('; '.join(ok))}.</p>" + UNDO_HINT
            logger.info(f"{user.name}: {change.kind} done in TaskSprint ({'; '.join(ok)}).")
        if failed:
            part += "<p>TaskSprint did not make these:</p><ul>" + "".join(f"<li>{e(x)}</li>" for x in failed) + "</ul>"
        self._mark(store, [message], user.id, "change_yes", part)
        return part

    def _confirm_edit(self, store, user, message, change, data) -> str:
        from database.agent_store import _utcnow
        client = self._client or self._get_client()
        try:
            client.update_project(data["project_id"], data.get("new") or {})
        except TaskSprintError as exc:
            logger.error(f"Editing {data.get('project')} for {user.name} failed: {exc}")
            change.status, change.decided_at = "failed", _utcnow()
            store.commit()
            part = (f"<p>TaskSprint did not change {pmc._esc(data.get('project'))}: {pmc._esc(exc)}"
                    f"{pc_access_note(str(exc))}</p>")
            self._mark(store, [message], user.id, "change_yes", part)
            return part
        change.status, change.decided_at = "done", _utcnow()
        store.commit()
        what = "; ".join(f"{label} {b}" for label, a, b in data.get("lines") or [])
        logger.info(f"{user.name}: edited {data.get('project')} in TaskSprint ({what}).")
        part = (f"<p>\u2705 Done in TaskSprint: <b>{pmc._esc(data.get('project'))}</b>: {pmc._esc(what)}.</p>"
                + UNDO_HINT)
        self._mark(store, [message], user.id, "change_yes", part)
        return part

    def _pm_command(self, store, teams, email: str, user, message, intent: Intent, ctx) -> str:
        """team_today, not_posted, remind, done, project_health, logged_hours (PMs and management only)."""
        if not ctx["managed"]:
            part = pmc.NOT_A_PM_HTML
        else:
            try:
                handler = {"team_today": self._pm_team_today, "not_posted": self._pm_not_posted,
                           "remind": self._pm_remind, "done": self._pm_done,
                           "approve": self._pm_approve, "new_project": self._pm_new_project, "new_user": self._pm_new_user,
                           "remove": self._pm_remove, "add_people": self._pm_add,
                           "project_status": self._pm_projects,
                           "project_health": self._pm_health, "logged_hours": self._pm_hours,
                           "idle_hours": self._pm_idle, "missing_timesheet": self._pm_timesheets}[intent.intent]
                part = handler(store, teams, email, user, intent, ctx)
            except ValueError as exc:      # e.g. a name that matches nobody or several people
                part = f"<p>{pmc._esc(exc)}</p>"
        self._mark(store, [message], user.id, intent.intent, part)
        logger.info(f"{user.name} (PM command) -> {intent.intent}")
        return part

    def _team(self, store, user, ctx):
        """(members expected to post: id -> name, plans today: id -> lines, active users) for the PM's projects."""
        from database.agent_store import ChatPendingPlan
        from services.teams_plans import load_plans_safe
        from utils.date_utils import is_floater_holiday
        session = next(get_db_session())
        try:
            pairs = ProjectUserRepository(session).get_project_members(sorted(ctx["managed"]))
            users = UserRepository(session).get_active_users()
            allocated = ResourceAllocationRepository(session).get_user_project_day_allocations(self.today, self.today)
        finally:
            session.close()
        skip = set(settings.get_ignore_id_list()) | set(settings.get_teams_plan_ignore_ids()) | {user.id}
        by_id = {u.id: u for u in users}
        member_ids = {uid for _, uid in pairs if uid in by_id and uid not in skip}
        members = {uid: by_id[uid].name for uid in member_ids if not is_floater_holiday(self.today, uid)}
        plans: Dict[int, List[str]] = defaultdict(list)
        for r in allocated:
            if r["userId"] in members:
                plans[r["userId"]].append(f"{r['projectName']} {int(r['seconds'] or 0) / 3600:g} h (TaskSprint)")
        for r in load_plans_safe(self.today, self.today):
            if r["userId"] in members:
                plans[r["userId"]].append(f"{r['projectName']} {int(r['seconds'] or 0) / 3600:g} h (Teams group)")
        for pending in store.query(ChatPendingPlan).filter_by(work_date=self.today, status="pending").all():
            if pending.user_id in members:
                plans[pending.user_id] += [f"{r.project_name} {r.seconds / 3600:g} h (waiting for yes)"
                                           for r in rows_from_json(pending.rows)]
        return members, plans, [by_id[uid] for uid in member_ids]

    def _pm_team_today(self, store, teams, email, user, intent, ctx) -> str:
        members, plans, _ = self._team(store, user, ctx)
        return pmc.team_today_html(pmc.team_day(members, plans), self.today)

    def _pm_not_posted(self, store, teams, email, user, intent, ctx) -> str:
        members, plans, _ = self._team(store, user, ctx)
        return pmc.not_posted_html(pmc.team_day(members, plans), self.today)

    def _pm_remind(self, store, teams, email, user, intent, ctx) -> str:
        members, plans, people = self._team(store, user, ctx)
        names = pmc.team_day(members, plans).missing if intent.everyone_not_posted else intent.people
        if not names:
            return ("<p>Everyone on your projects has a plan for today.</p>" if intent.everyone_not_posted else
                    "<p>Whom should I remind? Send e.g. <b>remind Mayur, Poonam</b> or "
                    "<b>remind everyone who hasn't posted</b>.</p>")
        if self.dry_run:
            return f"<p>(dry run) would remind: {pmc._esc(', '.join(names))}</p>"
        from mcp_server import tools
        remind = self._remind or tools.remind_to_post_plan
        try:
            result = remind(names[:tools.MAX_REMIND_PEOPLE], email, users=people, sender_factory=lambda _store: teams)
        except ValueError as exc:
            raise ValueError(f"{exc} (I can only remind members of your projects.)")
        note = (f"<p>Only the first {tools.MAX_REMIND_PEOPLE} were reminded; send it again for the rest.</p>"
                if len(names) > tools.MAX_REMIND_PEOPLE else "")
        return pmc.remind_html(result) + note

    def _pm_done(self, store, teams, email, user, intent, ctx, only=None) -> str:
        """Recheck this week's requests the agent sent to this PM; tell each person whose change is done."""
        from database.agent_store import ChatPmRequest, NotificationLog
        since = self.today - timedelta(days=7)
        latest: Dict[tuple, object] = {}
        for r in store.query(ChatPmRequest).filter_by(pm_id=user.id, success=True).all():
            if only is not None and r.id not in only:
                continue
            if r.work_date >= since:
                latest[(r.user_id, r.request_key)] = r
        fixed, still_open = [], []
        session = next(get_db_session())
        try:
            names = {u.id: u for u in UserRepository(session).get_active_users()}
            for r in latest.values():
                subject = f"pm request {r.id}"
                if store.query(NotificationLog).filter_by(kind="chat_pm_done", subject=subject, success=True).first():
                    continue      # already told the person
                person = names.get(r.user_id)
                if person is None:
                    continue
                member = ProjectUserRepository(session).get_member_project_ids(r.user_id)
                tasks = TaskRepository(session).get_active_tasks_in_projects([r.project_id], r.user_id)
                if not pmc.request_fixed(r.request_key, member, tasks):
                    still_open.append((person.name, r.what.replace("you", person.name.split()[0], 1)))
                    continue
                what = r.what.replace("you", person.name.split()[0], 1)
                if not self.dry_run:
                    to = _id_to_email().get(person.id) or person.email or ""
                    outcome = teams.send(to, pmc.person_done_html(person.name.split()[0], user.name, r.what))
                    store.add(NotificationLog(kind="chat_pm_done", recipients=to, subject=subject, success=outcome.ok))
                    store.commit()
                fixed.append((person.name, what))
        finally:
            session.close()
        return pmc.done_html(fixed, still_open)

    # ------------------------------------------------------------ PM-approved TaskSprint changes

    def _pm_approve(self, store, teams, email, user, intent, ctx, only=None) -> str:
        """The PM replied "add" (or "add Sachin", "go ahead") to the agent's requests: make the change in
        TaskSprint as the agent account and tell each person. Only requests sent to this PM (or to them as the
        test recipient) in the last 7 days, and only those not done yet."""
        from database.agent_store import ChatPmRequest, NotificationLog
        from services import pm_changes as pc
        since = self.today - timedelta(days=7)
        latest: Dict[tuple, object] = {}
        for r in store.query(ChatPmRequest).filter_by(success=True).order_by(ChatPmRequest.id).all():
            if only is not None and r.id not in only:
                continue
            if r.work_date >= since and (r.pm_id == user.id or (r.recipients or "").lower() == email.lower()):
                latest[(r.user_id, r.request_key)] = r
        session = next(get_db_session())
        try:
            people = {u.id: u for u in UserRepository(session).get_active_users()}
            open_requests = []
            for r in latest.values():
                if store.query(NotificationLog).filter_by(kind="chat_pm_done", subject=f"pm request {r.id}",
                                                          success=True).first():
                    continue
                if r.user_id in people:
                    open_requests.append(r)
            if intent.people:
                wanted = [normalize(n) for n in intent.people]
                open_requests = [r for r in open_requests
                                 if any(w and w in normalize(people[r.user_id].name) for w in wanted)]
            changed, already, failed = [], [], []
            allowed = set(settings.get_chat_change_pm_ids())
            if open_requests and not any(r.pm_id in allowed for r in open_requests):
                return ("<p>Making these changes for you is not switched on yet; please do it in TaskSprint "
                        "and reply <b>done</b>.</p>")
            open_requests = [r for r in open_requests if r.pm_id in allowed]
            if not open_requests and pc.add_intents(getattr(self, "_text", "") or ""):
                return self._pm_add(store, teams, email, user, intent, ctx)   # "please add A to X": not a reply
            for r in open_requests:
                person = people[r.user_id]
                first = person.name.split()[0]
                what = r.what.replace("you", first, 1)
                member = ProjectUserRepository(session).get_member_project_ids(r.user_id)
                tasks = TaskRepository(session).get_active_tasks_in_projects([r.project_id], r.user_id)
                if pmc.request_fixed(r.request_key, member, tasks):
                    already.append((person.name, what))
                    self._tell_added(store, teams, r, person, user.name, r.what, done_by_pm=True)
                    continue
                try:
                    did = self._apply_request(r, person, tasks)
                except ValueError as exc:
                    failed.append((person.name, what, pmc._esc(exc)))
                    continue
                except TaskSprintError as exc:
                    logger.warning(f"TaskSprint change for {person.name} ({r.what}) refused: {exc}")
                    failed.append((person.name, what, pc.ACCESS_NOTE if pc.is_access_error(exc)
                                   else pmc._esc(f"TaskSprint said: {exc}")))
                    continue
                changed.append((person.name, what if did else f"{what} (nothing to change)"))
                if not self.dry_run:
                    self._tell_added(store, teams, r, person, user.name, r.what)
        finally:
            session.close()
        return pc.approve_html(changed, already, failed, dry_run=self.dry_run)

    def _apply_request(self, r, person, tasks) -> bool:
        """Do one request in TaskSprint (nothing in a dry run). tasks: the project's active tasks with
        `assigned` for the person. ValueError when the agent cannot know what to do."""
        from services import pm_changes as pc
        from services.chat_allocations import ADD_TO_PROJECT, ANY_TASK, ASSIGN_TASK, CREATE_TASK
        kind, _, rest = r.request_key.partition(":")
        key_task = rest.partition(":")[2]
        if kind == ANY_TASK:
            raise ValueError("I do not know which task; add them to the right task in TaskSprint and reply done")
        if kind not in (ADD_TO_PROJECT, ASSIGN_TASK, CREATE_TASK):
            raise ValueError(f"unknown request '{kind}'")
        if self.dry_run:
            return True
        client = self._client or self._get_client()
        if kind == ADD_TO_PROJECT:
            return client.add_project_users(r.project_id, [person.id])
        if kind == ASSIGN_TASK:
            task = next((t for t in tasks if normalize(t["name"]) == key_task), None)
            if task is None:
                raise ValueError("that task is no longer active in TaskSprint")
            return client.add_task_users(task["id"], [person.id])
        name = pc.task_from_what(r.what)                   # CREATE_TASK
        task = next((t for t in tasks if normalize(t["name"]) == normalize(name)), None)
        if task is not None:                               # created meanwhile: just put the person on it
            return client.add_task_users(task["id"], [person.id])
        _, _, statuses, _, _ = self._project_lookups()
        status = next((s for s in statuses if normalize(s["name"]) == "inprogress"),
                      statuses[0] if statuses else None)
        if status is None or not name:
            raise ValueError("I could not read the task name or a status")
        client.create_task(r.project_id, name, status["id"], [person.id])
        return True

    def _tell_added(self, store, teams, r, person, pm_name: str, what: str, done_by_pm: bool = False):
        """Tell the person their request is done (once per request; never in a dry run)."""
        from database.agent_store import NotificationLog
        from services import pm_changes as pc
        if self.dry_run:
            return
        to = _id_to_email().get(person.id) or person.email or ""
        first = person.name.split()[0]
        text = pmc.person_done_html(first, pm_name, what) if done_by_pm else pc.person_added_html(first, pm_name, what)
        outcome = teams.send(to, text)
        store.add(NotificationLog(kind="chat_pm_done", recipients=to, subject=f"pm request {r.id}", success=outcome.ok))
        store.commit()

    # ------------------------------------------------------------ timesheet through the chat (TIMESHEET_CHAT_USERS)

    def _open_timesheet(self, store, user_id: int):
        """The timesheet the person is filling in, or None: today's, or an earlier day's ("timesheet yesterday")
        worked on in the last 12 hours (an old unfinished one does not catch later replies)."""
        from database.agent_store import ChatTimesheetDraft, _utcnow
        rows = (store.query(ChatTimesheetDraft).filter_by(user_id=user_id, status="open")
                .order_by(ChatTimesheetDraft.id.desc()).all())[:5]
        recent = _utcnow() - timedelta(hours=12)
        for row in rows:
            if row.work_date == self.today or (row.work_date < self.today and row.updated_at
                                               and row.updated_at >= recent):
                return row
        return None

    def _task_picks(self, ctx) -> List[tuple]:
        """("projectId:taskId", "Project – Task") for every task the person is on in an open project: the
        timesheet card's "Add work" list."""
        out = []
        for pid in ctx["member_ids"]:
            if pid not in ctx["active"] or pid not in ctx["projects"]:
                continue
            for t in ctx["tasks"].get(pid, []):
                if t.get("assigned"):
                    out.append((f"{pid}:{t['id']}", f"{ctx['names'][pid]} – {t['name']}"))
        return sorted(out, key=lambda x: x[1].lower())

    def _pick_lines(self, ctx) -> Dict[str, "cts.Line"]:
        """The picks as timesheet lines (no hours / description yet)."""
        out = {}
        for key, _ in self._task_picks(ctx):
            pid, tid = (int(x) for x in key.split(":"))
            task = next(t for t in ctx["tasks"][pid] if t["id"] == tid)
            out[key] = cts.Line(pid, ctx["names"][pid], tid, task["name"],
                                needs_ticket=bool(ctx["projects"][pid].get("needsTicket")))
        return out

    def _pending_plan_rows(self, user_id: int, store=None) -> List[Dict]:
        """Today's plan the person sent in the 1:1 chat but did not confirm with yes yet (agent-db), as plan rows."""
        from services.chat_allocations import rows_from_json
        own = store is None
        try:
            store = store or self._open_store()
            row = self._pending(store, user_id)
            if row is None:
                return []
            return [{"allocationId": None, "projectId": r.project_id, "projectName": r.project_name,
                     "needsTicket": 0, "taskId": r.task_id, "taskName": r.task_name, "seconds": int(r.seconds or 0)}
                    for r in rows_from_json(row.rows) if r.task_id]
        except Exception:
            logger.exception("Reading the unconfirmed chat plan failed")
            return []
        finally:
            if own and store is not None and self._store is None:
                store.close()

    def _day_lines(self, user, store=None, day: Optional[date] = None):
        """(lines, already in the timesheet, unclear) for today: the person's TaskSprint allocations; when there
        are none, the plan they sent in the 1:1 chat without replying yes yet; else the plan they posted in the
        Teams allocation chat (saved by teams-allocations), each task matched to their TaskSprint tasks; a plan
        whose task is not clear is listed for them to write out (read-only)."""
        from database.repositories.timesheet_repo import TimesheetRepository
        day = day or self.today
        session = next(get_db_session())
        try:
            plan = ResourceAllocationRepository(session).get_user_day_plan(user.id, day)
            done = TimesheetRepository(session).get_user_day_task_ids(user.id, day)
        finally:
            session.close()
        unclear = []
        if not plan and day == self.today:        # the plan sent in the chat without yes is today's only
            plan = self._pending_plan_rows(user.id, store)
        if not plan:
            from services.teams_plans import load_plans_safe
            posted = [r for r in load_plans_safe(day, day) if r["userId"] == user.id]
            ctx = self._context(user) if posted else None
            for r in posted:
                pid, pname, written = r["projectId"], r["projectName"], (r.get("task") or "").strip()
                found = None
                if pid in ctx["member_ids"]:
                    found = pick_task(written, pid, pname, ctx["tasks"].get(pid, []))[0]
                if found is None:
                    unclear.append(f"{pname} ({written})" if written else pname)
                    continue
                plan.append({"allocationId": None, "projectId": pid, "projectName": pname, "needsTicket": 0,
                             "taskId": found["id"], "taskName": found["name"], "seconds": int(r["seconds"] or 0)})
        lines, skipped = cts.plan_lines(plan, done)
        if not plan and not unclear and done:        # no plan, but they already logged today in TaskSprint
            skipped = ["the entries you already logged today"]
        return lines, skipped, unclear

    def _new_timesheet(self, store, user, lines, day: Optional[date] = None):
        from database.agent_store import ChatTimesheetDraft, _utcnow
        if self.dry_run:
            return None
        old = self._open_timesheet(store, user.id)
        if old is not None:
            old.status, old.updated_at = "cancelled", _utcnow()
        row = ChatTimesheetDraft(user_id=user.id, work_date=day or self.today, data=cts.lines_to_json(lines),
                                 status="open", updated_at=_utcnow())
        store.add(row)
        store.commit()
        return row

    def _start_timesheet(self, store, user, message, day: Optional[date] = None) -> str:
        day = day or self.today
        problem = cts.day_problem(day, self.today)
        if problem:
            self._mark(store, [message], user.id, "timesheet", problem)
            return problem
        lines, skipped, unclear = self._day_lines(user, store, day)
        row = self._new_timesheet(store, user, lines, day)
        part = cts.prompt_html(day, lines, skipped, unclear)
        self._mark(store, [message], user.id, "timesheet", part)
        mode = "draft" if settings.timesheet_chat_mode == "draft" else "submit"
        return self._card(part, teams_cards.timesheet_card(day, lines, getattr(row, "id", None), mode,
                                                           skipped=skipped, unclear=unclear,
                                                           picks=self._picks_safe(user)))

    def _picks_safe(self, user, ctx=None) -> List[tuple]:
        try:
            return self._task_picks(ctx or self._context(user))
        except Exception:
            logger.exception("Task list for the timesheet card failed")
            return []

    def _find_task_line(self, ctx):
        """For work the person adds: (line, problem) when they are on that project's task."""
        def find(project: str, task: str):
            if not project:
                return None, f"Which project is '{task}' in? Write it as Project, Task, hours, description."
            prj = ctx["matcher"].match(project)
            if prj.id is None or prj.id not in ctx["active"]:
                found = suggest(project, ctx["names"], ctx["active"], ctx["member_ids"], ctx["tasks"])
                return None, (f"I could not find an active project '{project}'."
                              + (f" Did you mean: {', '.join(found)}?" if found else ""))
            if prj.id not in ctx["member_ids"]:
                return None, (f"You are not a member of {prj.name} in TaskSprint, so it cannot go in your timesheet. "
                              f"Send 'add me to {prj.name}' and I will ask the PM.")
            found, problem, _, request = pick_task(task, prj.id, prj.name, ctx["tasks"].get(prj.id, []))
            if found is not None:
                return cts.Line(prj.id, prj.name, found["id"], found["name"]), ""
            if request is not None:
                return None, (f"{prj.name}: you are not on a task '{task}' in TaskSprint. Send 'add me to "
                              f"{prj.name} - {task}' and I will ask the PM.")
            return None, problem
        return find

    def _timesheet_message(self, store, user, message, sheet, ctx, context) -> Optional[str]:
        """A message while today's timesheet is open: yes saves it in TaskSprint, cancel drops it, anything about
        the timesheet updates it. None when the message is about something else (handled as usual)."""
        from database.agent_store import _utcnow
        from services import pm_changes as pc
        mode = "draft" if settings.timesheet_chat_mode == "draft" else "submit"
        lines = cts.lines_from_json(sheet.data)
        kind = classify_reply(message.text)
        if pc.is_cancel(message.text) or kind == "no":
            if not self.dry_run:
                sheet.status, sheet.updated_at = "cancelled", _utcnow()
            part = cts.CANCELLED_HTML
        elif kind == "yes":
            part = self._save_timesheet(store, user, sheet, lines, mode)
        else:
            try:
                if self._timesheet_extractor is None:
                    self._timesheet_extractor = cts.OpenAITimesheetExtractor(settings.ai.api_key,
                                                                             settings.ai.extraction_model)
                got = self._timesheet_extractor.extract(message.text, lines, context)
            except Exception:
                logger.exception("Reading the timesheet reply failed")
                return None
            if not got.get("about_timesheet", True):
                return None
            lines, notes = cts.apply(lines, got, self._find_task_line(ctx))
            if not self.dry_run:
                sheet.data, sheet.updated_at = cts.lines_to_json(lines), _utcnow()
            part = cts.summary_html(sheet.work_date, lines, notes, mode)
            part = self._card(part, teams_cards.timesheet_card(sheet.work_date, lines, sheet.id, mode, notes=notes,
                                                               todo=cts.problems(lines),
                                                               picks=self._picks_safe(user, ctx)))
        self._mark(store, [message], user.id, "timesheet", part)
        return part

    def _save_timesheet(self, store, user, sheet, lines, mode: str) -> str:
        """After the person's yes: save the entries in their TaskSprint timesheet (all or nothing)."""
        from database.agent_store import _utcnow
        day = sheet.work_date
        if not cts.ready(lines):
            return cts.summary_html(day, lines, mode=mode)
        if self.dry_run:
            return f"<p>(dry run) yes would {'submit' if mode == 'submit' else 'save as Draft'} {len(lines)} entries.</p>"
        try:
            saved = (self._client or self._get_client()).save_timesheet(user.id, day, cts.entries(lines),
                                                                        submit=mode == "submit")
        except (TaskSprintError, OSError) as exc:
            logger.error(f"TaskSprint refused the timesheet of {user.name} on {day}: {exc}")
            return cts.refused_html(str(exc))
        sheet.status, sheet.updated_at = "submitted", _utcnow()
        sheet.timesheet_ids = json.dumps(saved.get("ids") or [])
        store.commit()
        logger.info(f"{user.name}: timesheet for {day} saved in TaskSprint ({len(lines)} entries, {mode}).")
        return cts.saved_html(day, lines, mode, settings.tasksprint_url)

    @staticmethod
    def _app_sender(store, email: str):
        """The Teams app's sender when the app is set up, TEAMS_SEND_VIA allows it and the person installed it."""
        try:
            from services import teams_bot as tb
            if not tb.bot_configured() or tb.send_mode() == "user":
                return None
            bot = tb.BotSender(store)
            return bot if bot.has(email) else None
        except Exception:
            logger.exception("Teams app sender not available; using the chat")
            return None

    def prompt_timesheets(self, only: Optional[str] = None) -> List[Dict]:
        """Evening (cron): ask each TIMESHEET_CHAT_USERS person for today's timesheet: their plan (TaskSprint
        allocations, else the plan they sent in the chat without yes) to describe, or, with no plan, their work to
        choose (the card's Project – Task list) or type. Skipped: today's timesheet already started in the chat,
        or no plan and the TaskSprint timesheet already has entries for today."""
        from database.agent_store import ChatTimesheetDraft
        if is_weekend(self.today) or is_holiday(self.today):
            logger.info(f"{self.today}: weekend or company holiday, no timesheet messages.")
            return []
        chat_users = set(settings.get_chat_allocation_users())
        emails = [e for e in settings.get_timesheet_chat_users() if not only or e == only.strip().lower()]
        for e in [e for e in emails if e not in chat_users]:
            logger.warning(f"TIMESHEET_CHAT_USERS: {e} is not in CHAT_ALLOCATION_USERS (their reply would not be "
                           "read); skipped.")
        people = self._load_people([e for e in emails if e in chat_users]) if emails else []
        if not people:
            logger.info("Nobody to ask for a timesheet (TIMESHEET_CHAT_USERS).")
            return []
        store = self._open_store()
        results = []
        try:
            teams = self._teams or self._make_teams(store)
            for email, user in people:
                if store.query(ChatTimesheetDraft).filter_by(user_id=user.id, work_date=self.today).first():
                    continue
                lines, skipped, unclear = self._day_lines(user, store)
                if not lines and not unclear and skipped:
                    logger.info(f"{user.name}: today's timesheet already filled in TaskSprint; not asked.")
                    continue
                html_text = greeting_html(user.name) + cts.prompt_html(self.today, lines, skipped, unclear)
                results.append({"user": user.name, "lines": len(lines), "reply": html_text})
                if self.dry_run:
                    print(f"\n--- {user.name} ({email}) ---\n  {html_text}")
                    continue
                app = self._app_sender(store, email)
                from services.teams_bot import send_mode
                if app is None and send_mode() == "bot":
                    logger.info(f"{user.name}: no LST Ops app and TEAMS_SEND_VIA=bot; not asked.")
                    continue
                row = self._new_timesheet(store, user, lines)
                if app is not None:            # they use the Teams app: the form instead of the text
                    mode = "draft" if settings.timesheet_chat_mode == "draft" else "submit"
                    sent = app.send_card(email, teams_cards.timesheet_card(
                        self.today, lines, getattr(row, "id", None), mode, skipped=skipped, unclear=unclear,
                        picks=self._picks_safe(user)), html_text)
                else:
                    sent = teams.send(email, html_text)
                if not sent.ok:
                    logger.error(f"Timesheet message to {email} not sent: {sent.error}")
            return results
        finally:
            if self._store is None:
                store.close()

    # ------------------------------------------------------------ remove people from a project / task (PM, after yes)

    def _pending_change(self, store, user_id: int):
        """The PM's change waiting for yes (asked in the last CHANGE_TTL), or None."""
        from database.agent_store import ChatPendingChange
        row = (store.query(ChatPendingChange).filter_by(user_id=user_id, status="pending")
               .order_by(ChatPendingChange.id.desc()).first())
        if row is None:
            return None
        made = row.created_at.replace(tzinfo=None) if row.created_at else None
        if made and datetime.now(timezone.utc).replace(tzinfo=None) - made > CHANGE_TTL:
            return None
        return row

    def _project_people(self, project_id: int):
        """(member ids, tasks with their people) of a project, read-only."""
        from database.repositories.lookup_repo import LookupRepository
        session = next(get_db_session())
        try:
            repo = LookupRepository(session)
            return set(repo.project_member_ids(project_id)), repo.project_tasks_with_users(project_id)
        finally:
            session.close()

    def _pm_remove(self, store, teams, email, user, intent, ctx) -> str:
        """'remove Mayur from Protecta' (or '- Testing' for one task, or 'all inactive'), several such lines in one
        message, or one project group ('remove all inactive users from the above listed projects / all my
        projects'): say what will change, do it all after one yes."""
        from database.agent_store import ChatPendingChange
        from services import pm_changes as pc
        if user.id not in set(settings.get_chat_change_pm_ids()):
            return "<p>Removing people from the chat is not switched on for you yet; please do it in TaskSprint.</p>"
        text = getattr(self, "_text", "") or ""
        commands = pc.remove_intents(text)
        if not commands:
            people = list(intent.people or [])
            if intent.project and not people and "inactive" in text.lower():
                people = ["inactive"]
            if intent.project and people:
                commands = [(people, intent.project, intent.task or "")]
        if not commands:
            return ("<p>Tell me who and from which project, like <b>remove Mayur from Protecta</b>, "
                    "<b>remove Mayur from Protecta - Testing</b> for one task, or <b>remove all inactive users from "
                    "my projects</b>.</p>")
        session = next(get_db_session())
        try:
            repo = UserRepository(session)
            active_users = repo.get_active_users()
            inactive_users = repo.get_inactive_users()
        finally:
            session.close()
        # Anyone on the project can be taken off: active or inactive accounts, IGNORE_ID or not (IGNORE_ID only
        # keeps people out of reminders and reports). Names are looked up among the project's people first.
        inactive_ids = {u.id for u in inactive_users}
        everyone = list(active_users) + [u for u in inactive_users if u.id not in {a.id for a in active_users}]
        changes, notes = [], []
        for people, target, task_text in commands:
            if pc.is_project_group(target) and any(pc.is_everyone_group(n) for n in people):
                # "remove everyone from the above listed projects": only the projects the agent's last answer named
                listed = self._listed_projects(ctx)
                if not listed:
                    notes.append("Which projects? Name them, like remove everyone from Drew, Daniel.")
                    continue
                for pid in listed:
                    project = ctx["all_projects"][pid]
                    if not ctx["manager"] and project.get("pmId") != user.id:
                        notes.append(f"{project['name']} is not one of your projects, so I cannot change its people.")
                        continue
                    data, more = self._remove_plan(project, project["name"], people, "", everyone, inactive_ids)
                    notes += more
                    if data is not None:
                        changes.append(data)
                continue
            if pc.is_project_group(target):
                found = self._remove_from_group(user, ctx, people, everyone, inactive_ids)
                if not found:
                    notes.append("Nobody to remove on your projects" + (
                        " (no inactive accounts on them)." if all(pc.is_inactive_group(n) for n in people) else "."))
                changes += found
                continue
            if task_text:                  # "Power BI - Protecta" is one project name, not project + task
                whole = f"{target} - {task_text}"
                same = [i for i, n in ctx["all_names"].items() if normalize(n) == normalize(whole)]
                if same:
                    target, task_text = ctx["all_names"][same[0]], ""
            exact = any(normalize(n) == normalize(target) for n in ctx["all_names"].values())
            if not task_text and not exact and re.search(r"\s(?:in|of|on)\s", target):
                # "take Poonam off Testing in Protecta": task Testing in project Protecta
                parts = re.split(r"\s(?:in|of|on)\s", target)
                head, tail = " ".join(parts[:-1]), parts[-1]
                if ctx["all_matcher"].match(tail).id is not None:
                    task_text, target = head.strip(), tail.strip()
            targets = [target]
            if not task_text and not exact:       # "remove everyone from Drew, Daniel and Ad- hoc"
                parts = [p.strip() for p in re.split(r"\s*(?:,|;|\band\b|&)\s*", target) if p.strip()]
                if len(parts) > 1 and all(ctx["all_matcher"].match(p).id is not None for p in parts):
                    targets = parts
            for target in targets:
                m = ctx["all_matcher"].match(target)
                if m.id is None:               # "Presales project", "LST Training proojject": without the last word
                    m = ctx["all_matcher"].match(pc._drop_project_word(target))
                if m.id is None:
                    found = suggest(target, ctx["all_names"], ctx["all_names"].keys(), ctx["member_ids"], {})
                    did = f" Did you mean: {', '.join(found)}?" if found else ""
                    notes.append(f"I could not find a project '{target}' in TaskSprint.{did}")
                    continue
                project = ctx["all_projects"][m.id]
                if not ctx["manager"] and project.get("pmId") != user.id:
                    notes.append(f"{m.name} is not one of your projects, so I cannot change its people.")
                    continue
                data, more = self._remove_plan(project, m.name, people, task_text, everyone, inactive_ids)
                notes += more
                if data is not None:
                    changes.append(data)
        # the same project twice (two lines): one change with everyone
        merged: Dict[tuple, Dict] = {}
        for c in changes:
            key = (c["project_id"], c["whole_project"], tuple(t[0] for t in c["tasks"]) if not c["whole_project"]
                   else ())
            if key in merged:
                have = merged[key]
                known = {p[0] for p in have["people"]}
                have["people"] += [p for p in c["people"] if p[0] not in known]
                steps = {t[0]: t for t in have["tasks"]}
                for t in c["tasks"]:
                    if t[0] in steps:
                        steps[t[0]][2] = sorted(set(steps[t[0]][2]) | set(t[2]))
                    else:
                        have["tasks"].append(t)
            else:
                merged[key] = c
        changes = list(merged.values())
        note_html = "".join(f"<p>{pmc._esc(n)}</p>" for n in notes)
        if not changes:
            return note_html or "<p>Nobody to remove.</p>"
        if len(changes) > MAX_REMOVE_PROJECTS:
            return (note_html + f"<p>That is {len(changes)} projects; I can do at most {MAX_REMOVE_PROJECTS} at a "
                    "time. Please split it.</p>")
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="remove", data=json.dumps({"changes": changes}),
                                        status="pending"))
            store.commit()

        def line(c):
            names = ", ".join(f"<b>{pmc._esc(p[1])}</b>" + (" (inactive account)" if p[0] in inactive_ids else "")
                              for p in c["people"])
            if not c["whole_project"]:
                return f"{names} from task <b>{pmc._esc(c['tasks'][0][1])}</b> in <b>{pmc._esc(c['project'])}</b>"
            on = ", ".join(t[1] for t in c["tasks"])
            return (f"{names} from project <b>{pmc._esc(c['project'])}</b>" +
                    (f" and its tasks they are on ({pmc._esc(on)})" if on else ""))

        if len(changes) == 1:
            ask = f"<p>Remove {line(changes[0])} in TaskSprint?"
        else:
            total = len({p[0] for c in changes for p in c["people"]})
            ask = (f"<p>Remove these people ({total}) from {len(changes)} projects in TaskSprint?</p><ul>"
                   + "".join(f"<li>{line(c)}</li>" for c in changes) + "</ul><p>")
        return (note_html + ask + " Reply <b>yes</b> to do it, or <b>no</b>. (Their logged hours stay, and "
                "<b>undo</b> puts them back afterwards.)</p>")

    def _pm_add(self, store, teams, email, user, intent, ctx) -> str:
        """'add Sakshi and Shubham to Plaid' (or '- Testing' / 'to task Testing in Plaid' for a task), several such
        lines in one message: say what will change, do it after one yes. The PM's own projects (management: all)."""
        from database.agent_store import ChatPendingChange
        from mcp_server import tools
        from services import pm_changes as pc
        if user.id not in set(settings.get_chat_change_pm_ids()):
            return ("<p>Adding people from the chat is not switched on for you yet; please do it in TaskSprint.</p>")
        text = getattr(self, "_text", "") or ""
        commands = pc.add_intents(text)
        if not commands and intent.project and intent.people:
            commands = [(list(intent.people), intent.project, intent.task or "")]
        if not commands:
            return ("<p>Tell me who and to which project, like <b>add Sakshi and Shubham to Plaid</b>, or "
                    "<b>add Sakshi to Plaid - Development</b> for one task.</p>")
        session = next(get_db_session())
        try:
            active_users = UserRepository(session).get_active_users()
        finally:
            session.close()
        changes, notes = [], []
        for people, target, task_text in commands:
            if task_text:                  # "Power BI - Protecta" is one project name, not project + task
                whole = f"{target} - {task_text}"
                same = [i for i, n in ctx["all_names"].items() if normalize(n) == normalize(whole)]
                if same:
                    target, task_text = ctx["all_names"][same[0]], ""
            exact = any(normalize(n) == normalize(target) for n in ctx["all_names"].values())
            if not task_text and not exact and re.search(r"\s(?:in|of|on)\s", target):
                parts = re.split(r"\s(?:in|of|on)\s", target)    # "Testing in Protecta": task in project
                head, tail = " ".join(parts[:-1]), parts[-1]
                if ctx["all_matcher"].match(tail).id is not None or \
                        ctx["all_matcher"].match(pc._drop_project_word(tail)).id is not None:
                    task_text, target = head.strip(), tail.strip()
            m = ctx["all_matcher"].match(target)
            if m.id is None:
                m = ctx["all_matcher"].match(pc._drop_project_word(target))
            if m.id is None:
                found = suggest(target, ctx["all_names"], ctx["all_names"].keys(), ctx["member_ids"], {})
                did = f" Did you mean: {', '.join(found)}?" if found else ""
                notes.append(f"I could not find a project '{target}' in TaskSprint.{did}")
                continue
            project = ctx["all_projects"][m.id]
            if not ctx["manager"] and project.get("pmId") != user.id:
                notes.append(f"{m.name} is not one of your projects, so I cannot change its people.")
                continue
            members, tasks = self._project_people(m.id)
            task = None
            if task_text:
                hit = NameMatcher({t["id"]: t["name"] for t in tasks}).match(task_text)
                task = next((t for t in tasks if t["id"] == hit.id), None)
                if task is None:
                    notes.append(f"{m.name} has no task '{task_text}'. Its tasks: "
                                 f"{', '.join(t['name'] for t in tasks) or 'none'}.")
                    continue
            chosen = []
            for n in people:
                try:
                    p = tools.resolve_person(n, active_users)
                except ValueError as exc:
                    notes.append(str(exc))
                    continue
                if p.id in [q.id for q in chosen]:
                    continue
                if (task is None and p.id in members) or (task is not None and p.id in task["user_ids"]
                                                          and p.id in members):
                    notes.append(f"{p.name} is already on {m.name}" + (f" - {task['name']}" if task else "") + ".")
                    continue
                chosen.append(p)
            if not chosen:
                continue
            to_project = [p.id for p in chosen if p.id not in members]
            steps = ([[task["id"], task["name"], [p.id for p in chosen if p.id not in task["user_ids"]]]]
                     if task is not None else [])
            changes.append({"project_id": m.id, "project": m.name, "people": [[p.id, p.name] for p in chosen],
                            "add_project": to_project, "tasks": steps, "inactive": not project.get("active")})
            if (project.get("statusName") or "").strip().lower() == "completed":
                notes.append(f"{m.name} has the status Completed, so it is not shown in the TaskSprint timesheet; "
                             f"send 'set {m.name} to In Progress' so they can log time on it.")
        note_html = "".join(f"<p>{pmc._esc(n)}</p>" for n in notes)
        if not changes:
            return note_html or "<p>Nobody to add.</p>"
        if len(changes) > MAX_REMOVE_PROJECTS:
            return (note_html + f"<p>That is {len(changes)} projects; I can do at most {MAX_REMOVE_PROJECTS} at a "
                    "time. Please split it.</p>")
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="add", data=json.dumps({"changes": changes}),
                                        status="pending"))
            store.commit()

        def line(c):
            names = ", ".join(f"<b>{pmc._esc(p[1])}</b>" for p in c["people"])
            off = " (an inactive project; make it active to plan on it)" if c.get("inactive") else ""
            if c["tasks"]:
                return (f"{names} to task <b>{pmc._esc(c['tasks'][0][1])}</b> in <b>{pmc._esc(c['project'])}</b>"
                        + off)
            return f"{names} to project <b>{pmc._esc(c['project'])}</b>{off}"

        if len(changes) == 1:
            ask = f"<p>Add {line(changes[0])} in TaskSprint?"
        else:
            ask = (f"<p>Add these people to {len(changes)} projects in TaskSprint?</p><ul>"
                   + "".join(f"<li>{line(c)}</li>" for c in changes) + "</ul><p>")
        return (note_html + ask + " Reply <b>yes</b> to do it, or <b>no</b>. (<b>undo</b> takes them off again "
                "afterwards.)</p>")

    def _confirm_add(self, store, user, message, change, data) -> str:
        """The PM's yes to adding people: project first, then the task."""
        from database.agent_store import _utcnow
        client = self._client or self._get_client()
        ok_lines, failed_lines = [], []
        for c in data.get("changes") or []:
            names = ", ".join(p[1] for p in c.get("people", []))
            try:
                if c.get("add_project"):
                    client.add_project_users(c["project_id"], c["add_project"])
                for task_id, task_name, ids in c.get("tasks", []):
                    if ids:
                        client.add_task_users(task_id, ids)
            except TaskSprintError as exc:
                logger.error(f"Adding {names} to {c.get('project')} for {user.name} failed: {exc}")
                failed_lines.append(f"{c.get('project')}: {exc}{pc_access_note(str(exc))}")
                continue
            c["ok"] = True                   # what undo takes back
            where = (f"task {c['tasks'][0][1]} in {c.get('project')}" if c.get("tasks")
                     else f"project {c.get('project')}")
            ok_lines.append(f"{names} added to {where}")
            logger.info(f"{user.name}: added {names} to {where} in TaskSprint.")
        change.status = "failed" if failed_lines and not ok_lines else "partly" if failed_lines else "done"
        change.decided_at = _utcnow()
        change.data = json.dumps(data)
        store.commit()
        part = ""
        if ok_lines:
            part += ("<p>\u2705 Done in TaskSprint:</p><ul>"
                     + "".join(f"<li>{pmc._esc(l)}</li>" for l in ok_lines) + "</ul>")
        if failed_lines:
            part += ("<p>TaskSprint did not make these changes:</p><ul>"
                     + "".join(f"<li>{pmc._esc(l)}</li>" for l in failed_lines) + "</ul>")
        if ok_lines:
            part += UNDO_HINT
        self._mark(store, [message], user.id, "change_yes", part)
        return part

    def _remove_from_group(self, user, ctx, people, everyone, inactive_ids) -> List[Dict]:
        """'from all my projects / the above listed projects': each project the PM may change (management: all)
        where one of these people is; one change per project."""
        from database.repositories.projectuser_repo import ProjectUserRepository
        from mcp_server import tools
        from services import pm_changes as pc
        pids = set(ctx["all_projects"]) if ctx["manager"] else set(ctx.get("own_any") or ())
        inactive_group = any(pc.is_inactive_group(n) for n in people)
        named = set()
        for n in people:
            if not pc.is_inactive_group(n):
                try:
                    named.add(tools.resolve_person(n, everyone).id)
                except ValueError:
                    pass
        session = next(get_db_session())
        try:
            pairs = ProjectUserRepository(session).get_project_members(sorted(pids))
        finally:
            session.close()
        hit = sorted({pid for pid, uid in pairs if (inactive_group and uid in inactive_ids) or uid in named})
        out = []
        for pid in hit:
            project = ctx["all_projects"].get(pid)
            if project is None:
                continue
            data, _ = self._remove_plan(project, project["name"], people, "", everyone, inactive_ids, quiet=True)
            if data is not None:
                out.append(data)
        return out

    def _remove_plan(self, project: Dict, name: str, people, task_text: str, everyone, inactive_ids,
                     quiet: bool = False):
        """One project's change: (data or None, notes). quiet: no notes for people who are not on it."""
        from mcp_server import tools
        from services import pm_changes as pc
        pid = project["id"]
        members, tasks = self._project_people(pid)
        task = None
        if task_text:
            hit = NameMatcher({t["id"]: t["name"] for t in tasks}).match(task_text)
            task = next((t for t in tasks if t["id"] == hit.id), None)
            if task is None:
                return None, [f"{name} has no task '{task_text}'. Its tasks: "
                              f"{', '.join(t['name'] for t in tasks) or 'none'}."]
        on_project = set(members) | {i for t in tasks for i in t["user_ids"]}
        pool = [u for u in everyone if u.id in on_project]
        wanted = []
        for n in people:
            if pc.is_inactive_group(n):                 # "all inactive": every deactivated account on it
                wanted.extend(u for u in pool if u.id in inactive_ids)
                continue
            if pc.is_everyone_group(n):                 # "everyone": every member but the PM
                wanted.extend(u for u in pool if u.id != project.get("pmId"))
                continue
            try:
                wanted.append(tools.resolve_person(n, pool))
            except ValueError:
                if quiet:
                    continue
                try:
                    wanted.append(tools.resolve_person(n, everyone))   # shown as "not on" below
                except ValueError as exc:
                    return None, [str(exc)]
        notes = []
        if not wanted and any(pc.is_inactive_group(n) for n in people) and not quiet:
            return None, [f"Nobody on {name} has an inactive TaskSprint account."]
        if not wanted and any(pc.is_everyone_group(n) for n in people) and not quiet:
            return None, [f"Nobody but the PM is on {name}."]
        chosen = []
        for p in wanted:
            if p.id == project.get("pmId"):
                notes.append(f"{p.name} is the PM of {name}; change the PM in TaskSprint instead.")
            elif task is not None and p.id not in task["user_ids"]:
                notes.append(f"{p.name} is not on task {task['name']}.")
            elif task is None and p.id not in on_project:
                notes.append(f"{p.name} is not on {name}.")
            elif p.id not in [q.id for q in chosen]:
                chosen.append(p)
        if quiet:
            notes = [n for n in notes if "is the PM of" in n]
        if not chosen:
            return None, notes
        ids = [p.id for p in chosen]
        if task is not None:
            steps = [[task["id"], task["name"], [i for i in ids if i in task["user_ids"]]]]
        else:
            steps = [[t["id"], t["name"], [i for i in ids if i in t["user_ids"]]] for t in tasks
                     if any(i in t["user_ids"] for i in ids)]
        return {"project_id": pid, "project": name, "people": [[p.id, p.name] for p in chosen],
                "whole_project": task is None, "tasks": steps}, notes

    def _listed_projects(self, ctx) -> List[int]:
        """Projects named in the agent's latest answer today that names any ('the above listed projects')."""
        from services.chat_context import plain
        me = getattr(self, "_earlier", None) or []
        person = getattr(self, "_person_name", None)
        names = sorted(((pid, n) for pid, n in ctx["all_names"].items() if n and len(n.strip()) >= 3),
                       key=lambda x: -len(x[1]))
        for e in reversed(me):
            if person is not None and e.sender == person:
                continue
            text = plain(getattr(e, "text", "") or "")
            taken, found = [], []
            for pid, n in names:
                for hit in re.finditer(r"(?<![\w])" + re.escape(n.strip()) + r"(?![\w])", text, re.I):
                    if any(a < hit.end() and hit.start() < b for a, b in taken):
                        continue
                    taken.append((hit.start(), hit.end()))
                    if pid not in found:
                        found.append(pid)
            if found:
                return found
        return []

    def _resolve_projects(self, targets: List[str], ctx):
        """Project names as written -> ([project ids], notes, a group like 'the above listed' was named)."""
        from services import pm_changes as pc
        ids, notes, group = [], [], False
        exact = lambda t: next((i for i, n in ctx["all_names"].items() if normalize(n) == normalize(t)), None)
        for t in targets:
            t = t.strip()
            if not t:
                continue
            if pc.is_project_group(t):
                group = True
                continue
            found = exact(t)
            if found is None:
                parts = [p.strip() for p in re.split(r"\s+(?:and|&)\s+", t) if p.strip()]
                if len(parts) > 1 and all(exact(p) is not None or ctx["all_matcher"].match(p).id is not None
                                          for p in parts):
                    for p in parts:
                        pid = exact(p) or ctx["all_matcher"].match(p).id
                        if pid not in ids:
                            ids.append(pid)
                    continue
                m = ctx["all_matcher"].match(t)
                if m.id is None:
                    m = ctx["all_matcher"].match(pc._drop_project_word(t))
                found = m.id
            if found is None:
                hint = suggest(t, ctx["all_names"], ctx["all_names"].keys(), ctx["member_ids"], {})
                did = f" Did you mean: {', '.join(hint)}?" if hint else ""
                notes.append(f"I could not find a project '{t}' in TaskSprint.{did}")
            elif found not in ids:
                ids.append(found)
        return ids, notes, group

    def _pm_projects(self, store, teams, email, user, intent, ctx) -> str:
        """'delete projects A, B', 'make A inactive', 'reactivate A', 'archive the above listed projects': say what
        will happen to each project, do it after yes. A project with tasks or hours cannot be deleted in
        TaskSprint; it is made inactive instead (its data stays)."""
        from database.agent_store import ChatPendingChange
        from services import pm_changes as pc
        if user.id not in set(settings.get_chat_change_pm_ids()):
            return "<p>Changing projects from the chat is not switched on for you yet; please do it in TaskSprint.</p>"
        parsed = pc.project_action_intent(getattr(self, "_text", "") or "")
        if parsed is None and intent.task in ("delete", "deactivate", "activate") and intent.project:
            parsed = (intent.task, [p for p in re.split(r"[,;\n]+", intent.project) if p.strip()])
        if parsed is None:
            return ("<p>Tell me what to do and which projects, like <b>delete projects Drew, Daniel</b>, "
                    "<b>make Strikenow inactive</b> or <b>make Drew active</b>.</p>")
        action, targets = parsed
        ids, notes, group = self._resolve_projects(targets, ctx)
        if group:
            listed = self._listed_projects(ctx)
            if not listed and not ids:
                return "<p>Which projects? Name them, like <b>delete projects Drew, Daniel</b>.</p>"
            ids += [i for i in listed if i not in ids]
        mine = []
        for pid in ids:
            p = ctx["all_projects"][pid]
            if not ctx["manager"] and p.get("pmId") != user.id:
                notes.append(f"{p['name']} is not one of your projects, so I cannot change it.")
            else:
                mine.append(p)
        if action == "delete":
            # Never deleted from the chat: a deleted project cannot be brought back. Inactive hides it everywhere
            # and keeps its data, and undo makes it active again. Deleting for good is done in TaskSprint.
            notes.append("I don't delete projects from the chat, so nothing can be lost by mistake. I'll make them "
                         "inactive instead: hidden from lists, all data kept, and undo brings them back. To delete "
                         "a project for good, do it in TaskSprint.")
            action = "deactivate"
        plan = []
        for p in mine:
            active = bool(p.get("active"))
            if action == "activate":
                if active:
                    notes.append(f"{p['name']} is already active.")
                else:
                    plan.append({"id": p["id"], "name": p["name"], "action": "activate", "why": ""})
                continue
            if not active:
                notes.append(f"{p['name']} is already inactive.")
            else:
                plan.append({"id": p["id"], "name": p["name"], "action": "deactivate", "why": ""})
        note_html = "".join(f"<p>{pmc._esc(n)}</p>" for n in notes)
        if not plan:
            return note_html or "<p>Nothing to change.</p>"
        if len(plan) > MAX_REMOVE_PROJECTS:
            return (note_html + f"<p>That is {len(plan)} projects; I can do at most {MAX_REMOVE_PROJECTS} at a "
                    "time. Please split it.</p>")
        if not self.dry_run:
            old = self._pending_change(store, user.id)
            if old is not None:
                old.status = "replaced"
            store.add(ChatPendingChange(user_id=user.id, kind="projects", data=json.dumps({"projects": plan}),
                                        status="pending"))
            store.commit()
        e = pmc._esc
        groups = [("deactivate", "<b>Make inactive</b> (all their data stays; <b>undo</b> makes them active again)"),
                  ("activate", "<b>Make active again</b>")]
        body = ""
        for key, title in groups:
            rows = [x for x in plan if x["action"] == key]
            if rows:
                body += f"<p>{title}:</p><ul>" + "".join(
                    f"<li>{e(x['name'])}" + (f" ({e(x['why'])})" if x["why"] else "") + "</li>" for x in rows) + "</ul>"
        return (note_html + f"<p>In TaskSprint ({len(plan)} project{'s' if len(plan) != 1 else ''}):</p>" + body +
                "<p>Reply <b>yes</b> to do it, or <b>no</b>.</p>")

    def _confirm_projects(self, store, user, message, change, data) -> str:
        """The PM's yes to deleting / deactivating / reactivating projects."""
        from database.agent_store import _utcnow
        if self.dry_run:
            return "<p>(dry run) yes would make the change in TaskSprint.</p>"
        client = self._client or self._get_client()
        done = {"deactivate": [], "activate": []}
        failed = []
        for x in data.get("projects") or []:
            if x.get("action") not in done:          # never delete (older waiting rows included)
                continue
            try:
                client.set_project_active(x["id"], x["action"] == "activate")
            except TaskSprintError as exc:
                logger.error(f"{x['action']} project {x['name']} for {user.name} failed: {exc}")
                failed.append(f"{x['name']}: {exc}" + pc_access_note(str(exc)))
                continue
            x["ok"] = True
            done[x["action"]].append(x["name"])
            logger.info(f"{user.name}: {x['action']} project {x['name']} in TaskSprint.")
        ok = sum(len(v) for v in done.values())
        change.status = "failed" if failed and not ok else "partly" if failed else "done"
        change.decided_at = _utcnow()
        change.data = json.dumps(data)
        store.commit()
        e = pmc._esc
        part = ""
        for key, title in (("deactivate", "Made inactive"), ("activate", "Made active")):
            if done[key]:
                part += f"<p>✅ {title} in TaskSprint: {e(', '.join(done[key]))}.</p>"
        if failed:
            part += ("<p>TaskSprint did not make these changes:</p><ul>"
                     + "".join(f"<li>{e(l)}</li>" for l in failed) + "</ul>")
        if ok:
            part += UNDO_HINT
        self._mark(store, [message], user.id, "change_yes", part)
        return part

    def _pm_undo(self, store, user, message) -> str:
        """'undo': put back the PM's latest change made from the chat (last UNDO_DAYS days): people go back on the
        projects and tasks they were taken off, projects get their old active / inactive state. Each undo reaches
        one change further back."""
        from database.agent_store import ChatPendingChange, _utcnow
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=UNDO_DAYS)
        rows = (store.query(ChatPendingChange).filter_by(user_id=user.id).order_by(ChatPendingChange.id.desc()).all())
        change = next((r for r in rows if r.status in ("done", "partly", "final") and r.decided_at is not None
                       and r.decided_at.replace(tzinfo=None) >= since), None)
        if change is not None and change.status == "final":       # approvals / rejections: never undone here
            part = ("<p>Your last change was approving / rejecting timesheets, which cannot be undone from the "
                    "chat: the person can retract an approved entry in TaskSprint, a rejected one they correct "
                    "and submit again. Send <b>undo</b> again for the change before it.</p>")
            if not self.dry_run:
                change.status = "final_seen"
                store.commit()
            self._mark(store, [message], user.id, "undo", part)
            return part
        if change is None:
            part = f"<p>There is no change of yours from the last {UNDO_DAYS} days to undo.</p>"
            self._mark(store, [message], user.id, "undo", part)
            return part
        if self.dry_run:
            return "<p>(dry run) undo would put the last change back in TaskSprint.</p>"
        data = json.loads(change.data or "{}")
        client = self._client or self._get_client()
        back, failed = [], []
        if change.kind == "projects":
            for x in data.get("projects") or []:
                if not x.get("ok", change.status == "done") or x.get("action") not in ("deactivate", "activate"):
                    continue
                try:
                    client.set_project_active(x["id"], x["action"] == "deactivate")
                    back.append(f"{x['name']} is {'active' if x['action'] == 'deactivate' else 'inactive'} again")
                except TaskSprintError as exc:
                    failed.append(f"{x['name']}: {exc}{pc_access_note(str(exc))}")
        elif change.kind == "new_client":
            try:
                if data.get("client_id"):
                    client.set_client_active(data["client_id"], False)
                    back.append(f"Client {data.get('name')} is inactive again")
            except TaskSprintError as exc:
                failed.append(f"{data.get('name')}: {exc}{pc_access_note(str(exc))}")
        elif change.kind == "team_move":
            add, remove = data.get("add") or {}, data.get("remove") or {}
            try:
                if remove.get("ok"):
                    client.add_project_users(remove["project_id"], [p[0] for p in remove.get("people") or []])
                    for task_id, task_name, ids in remove.get("tasks", []):
                        client.add_task_users(task_id, ids)
                    back.append(f"back on {remove['project']}")
                if add.get("ok"):
                    for task_id, task_name, ids in add.get("tasks", []):
                        if ids:
                            client.remove_task_users(task_id, ids)
                    if add.get("add_project"):
                        client.remove_project_users(add["project_id"], add["add_project"])
                    back.append(f"off {add['project']} again")
            except TaskSprintError as exc:
                failed.append(f"{exc}{pc_access_note(str(exc))}")
        elif change.kind == "edit_user":
            try:
                client.update_user(data["user_id"], data.get("old") or {})
                back.append(f"{data.get('name')}: " + "; ".join(f"{l} {a}" for l, a, b in data.get("lines") or [])
                            + " again")
            except TaskSprintError as exc:
                failed.append(f"{data.get('name')}: {exc}{pc_access_note(str(exc))}")
        elif change.kind == "offboard":
            try:
                if data.get("deactivated"):
                    client.update_user(data["user_id"], {"active": True})
                    back.append(f"{data.get('name')}'s account is active again")
                for c in data.get("changes") or []:
                    if not c.get("ok"):
                        continue
                    if c.get("whole_project"):
                        client.add_project_users(c["project_id"], [data["user_id"]])
                    for task_id, task_name, ids in c.get("tasks", []):
                        client.add_task_users(task_id, ids)
                    back.append(f"{data.get('name')} back on {c.get('project')}")
            except TaskSprintError as exc:
                failed.append(f"{data.get('name')}: {exc}{pc_access_note(str(exc))}")
        elif change.kind == "allocate":
            gone = 0
            for aid in data.get("created") or []:
                try:
                    client.delete_allocation(aid)
                    gone += 1
                except TaskSprintError as exc:
                    failed.append(f"allocation {aid}: {exc}{pc_access_note(str(exc))}")
            if gone:
                back.append(f"{gone} allocation row{'s' if gone != 1 else ''} deleted")
        elif change.kind == "edit_tasks":
            for t in data.get("tasks") or []:
                if not t.get("ok", change.status == "done"):
                    continue
                try:
                    client.update_task(t["id"], t.get("old") or {})
                    back.append(f"{t['name']} in {data.get('project')}: " +
                                "; ".join(f"{l} {a}" for l, a, b in t.get("lines") or []) + " again")
                except TaskSprintError as exc:
                    failed.append(f"{t.get('name')}: {exc}{pc_access_note(str(exc))}")
        elif change.kind == "edit":
            try:
                client.update_project(data["project_id"], data.get("old") or {})
                back.append(f"{data.get('project')}: " + "; ".join(f"{label} {a}" for label, a, b in
                                                                 data.get("lines") or []) + " again")
            except TaskSprintError as exc:
                failed.append(f"{data.get('project')}: {exc}{pc_access_note(str(exc))}")
        elif change.kind == "add":
            for c in data.get("changes") or []:
                if not c.get("ok", change.status == "done"):
                    continue
                names = ", ".join(p[1] for p in c.get("people", []))
                try:
                    for task_id, task_name, ids in c.get("tasks", []):
                        if ids:
                            client.remove_task_users(task_id, ids)
                    if c.get("add_project"):
                        client.remove_project_users(c["project_id"], c["add_project"])
                    back.append(f"{names} off " + (f"task {c['tasks'][0][1]} in {c.get('project')}" if c.get("tasks")
                                                   else f"project {c.get('project')}") + " again")
                except TaskSprintError as exc:
                    failed.append(f"{c.get('project')}: {exc}{pc_access_note(str(exc))}")
        else:
            for c in data.get("changes") or [data]:
                if not c.get("ok", change.status == "done"):
                    continue
                ids = [p[0] for p in c.get("people", [])]
                names = ", ".join(p[1] for p in c.get("people", []))
                try:
                    if c.get("whole_project"):
                        client.add_project_users(c["project_id"], ids)
                    tasks = []
                    for task_id, task_name, on in c.get("tasks", []):
                        if on:
                            client.add_task_users(task_id, on)
                            tasks.append(task_name)
                    where = (f"project {c.get('project')}" + (f" and task(s) {', '.join(tasks)}" if tasks else "")
                             if c.get("whole_project") else f"task {', '.join(tasks)} in {c.get('project')}")
                    back.append(f"{names} back on {where}")
                except TaskSprintError as exc:
                    failed.append(f"{c.get('project')}: {exc}{pc_access_note(str(exc))}")
        change.status = "undone" if back and not failed else "undo_partly" if back else change.status
        if back:
            change.decided_at = _utcnow()
        store.commit()
        logger.info(f"{user.name}: undo of change {change.id}: {len(back)} put back, {len(failed)} failed.")
        e = pmc._esc
        part = ""
        if back:
            part += "<p>\u21a9\ufe0f Undone in TaskSprint:</p><ul>" + "".join(f"<li>{e(b)}</li>" for b in back) + "</ul>"
        if failed:
            part += ("<p>TaskSprint did not take these back:</p><ul>"
                     + "".join(f"<li>{e(f)}</li>" for f in failed) + "</ul>")
        if not part:
            part = "<p>Nothing from that change could be put back.</p>"
        self._mark(store, [message], user.id, "undo", part)
        return part

    def _confirm_change(self, store, user, message, change, kind: str) -> str:
        """The PM's yes / no to a change waiting for it (one project or several)."""
        from database.agent_store import _utcnow
        data = json.loads(change.data or "{}")
        if kind == "yes" and change.kind == "projects":
            return self._confirm_projects(store, user, message, change, data)
        if kind == "yes" and change.kind in ("new_client", "team_move"):
            if self.dry_run:
                return "<p>(dry run) yes would make the change in TaskSprint.</p>"
            return self._confirm_more(store, user, message, change, data)
        if kind == "yes" and change.kind in ("edit_user", "offboard"):
            if self.dry_run:
                return "<p>(dry run) yes would make the change in TaskSprint.</p>"
            return self._confirm_user_change(store, user, message, change, data)
        if kind == "yes" and change.kind == "review":
            if self.dry_run:
                return "<p>(dry run) yes would make the change in TaskSprint.</p>"
            return self._confirm_review(store, user, message, change, data)
        if kind == "yes" and change.kind == "allocate":
            if self.dry_run:
                return "<p>(dry run) yes would save the allocations in TaskSprint.</p>"
            return self._confirm_allocate(store, user, message, change, data)
        if kind == "yes" and change.kind == "edit_tasks":
            if self.dry_run:
                return "<p>(dry run) yes would make the change in TaskSprint.</p>"
            return self._confirm_edit_tasks(store, user, message, change, data)
        if kind == "yes" and change.kind == "edit":
            if self.dry_run:
                return "<p>(dry run) yes would make the change in TaskSprint.</p>"
            return self._confirm_edit(store, user, message, change, data)
        if kind == "yes" and change.kind == "add":
            if self.dry_run:
                return "<p>(dry run) yes would make the change in TaskSprint.</p>"
            return self._confirm_add(store, user, message, change, data)
        if kind == "no":
            if not self.dry_run:
                change.status, change.decided_at = "cancelled", _utcnow()
            part = "<p>OK, nothing was changed in TaskSprint.</p>"
            self._mark(store, [message], user.id, "change_no", part)
            return part
        if self.dry_run:
            return "<p>(dry run) yes would make the change in TaskSprint.</p>"
        client = self._client or self._get_client()
        ok_lines, failed_lines = [], []
        for c in data.get("changes") or [data]:
            ids = [p[0] for p in c.get("people", [])]
            names = ", ".join(p[1] for p in c.get("people", []))
            done = []
            try:
                for task_id, task_name, on in c.get("tasks", []):
                    if on:
                        client.remove_task_users(task_id, on)
                        done.append(task_name)
                if c.get("whole_project"):
                    client.remove_project_users(c["project_id"], ids)
            except TaskSprintError as exc:
                logger.error(f"Removing {names} from {c.get('project')} for {user.name} failed: {exc}")
                failed_lines.append(f"{c.get('project')}: {exc}" +
                                    (f" (already off task(s) {', '.join(done)})" if done else "") +
                                    pc_access_note(str(exc)))
                continue
            c["ok"] = True                   # what undo puts back
            where = (f"project {c.get('project')}" + (f" and task(s) {', '.join(done)}" if done else "")
                     if c.get("whole_project") else f"task {', '.join(done)} in {c.get('project')}")
            ok_lines.append(f"{names} removed from {where}")
            logger.info(f"{user.name}: removed {names} from {where} in TaskSprint.")
        change.status = "failed" if failed_lines and not ok_lines else "partly" if failed_lines else "done"
        change.decided_at = _utcnow()
        change.data = json.dumps(data)
        store.commit()
        if len(ok_lines) == 1 and not failed_lines:
            part = f"<p>\u2705 Done in TaskSprint: {pmc._esc(ok_lines[0])}.</p>"
        else:
            part = ""
            if ok_lines:
                part += ("<p>\u2705 Done in TaskSprint:</p><ul>"
                         + "".join(f"<li>{pmc._esc(l)}</li>" for l in ok_lines) + "</ul>")
            if failed_lines:
                part += ("<p>TaskSprint did not make these changes:</p><ul>"
                         + "".join(f"<li>{pmc._esc(l)}</li>" for l in failed_lines) + "</ul>")
        if ok_lines:
            part += UNDO_HINT
        self._mark(store, [message], user.id, "change_yes", part)
        return part

    # ------------------------------------------------------------ new project (PM describes it, agent creates it)

    def _open_draft(self, store, user_id: int):
        """The PM's new-project draft still being filled in (changed in the last DRAFT_IDLE), or None."""
        from database.agent_store import ChatProjectDraft
        draft = (store.query(ChatProjectDraft).filter_by(user_id=user_id, status="open")
                 .order_by(ChatProjectDraft.id.desc()).first())
        if draft is None:
            return None
        changed = draft.updated_at.replace(tzinfo=None) if draft.updated_at else None
        if changed and datetime.now(timezone.utc).replace(tzinfo=None) - changed > DRAFT_IDLE:
            return None
        return draft

    def _project_lookups(self):
        """(clients, project types, statuses, projects, active users) from TaskSprint, read-only."""
        if self._lookups is not None:
            return self._lookups
        from database.repositories.lookup_repo import LookupRepository
        session = next(get_db_session())
        try:
            repo = LookupRepository(session)
            ignored = set(settings.get_ignore_id_list())
            users = [u for u in UserRepository(session).get_active_users() if u.id not in ignored]
            return repo.active_clients(), repo.project_types(), repo.statuses(), repo.project_names(), users
        finally:
            session.close()

    def _pm_new_project(self, store, teams, email, user, intent, ctx) -> str:
        """'new project <name>': start a draft and ask for the details."""
        from database.agent_store import ChatProjectDraft, _utcnow
        from services import pm_changes as pc
        if user.id not in set(settings.get_chat_change_pm_ids()):
            return ("<p>Creating projects from the chat is not switched on for you yet. Please create it in "
                    "TaskSprint.</p>")
        old = self._open_draft(store, user.id)
        if old is not None and not self.dry_run:
            old.status, old.updated_at = "cancelled", _utcnow()
        name = (intent.project or "").strip()
        types = self._project_lookups()[1]
        if not self.dry_run:
            store.add(ChatProjectDraft(user_id=user.id, data=json.dumps({"name": name, "pm": user.name}),
                                       status="open"))
            store.commit()
        part = pc.form_html(name, user.name, [t["name"] for t in types])
        if getattr(self, "_cards_ok", False) and not self.dry_run:
            draft = self._open_draft(store, user.id)
            if draft is not None:
                return self._card(part, self._project_form(draft, {"name": name, "pm": user.name}))
        return part

    def _draft_message(self, store, teams, user, message, draft, ctx) -> Optional[str]:
        """A message while a new-project draft is open: yes creates it, cancel drops it, details fill it in.
        None when the message is about something else (it is then handled as usual)."""
        from database.agent_store import _utcnow
        from services import pm_changes as pc
        data = json.loads(draft.data or "{}")
        kind = classify_reply(message.text)
        if pc.new_project_name(message.text) is not None:
            return None                    # "new project ..." again: starts over (handled as a command)
        if kind not in ("yes", "no") and not pc.is_cancel(message.text) and pc.is_question(message.text):
            return None                    # a question about existing work: answered as usual, the draft waits
        if pc.is_cancel(message.text) or kind == "no":
            if not self.dry_run:
                draft.status, draft.updated_at = "cancelled", _utcnow()
            part = "<p>OK, the new project is cancelled; nothing was created in TaskSprint.</p>"
        elif kind == "yes":
            part = self._create_project(store, user, draft, data)
        else:
            try:
                if self._project_extractor is None:
                    self._project_extractor = pc.OpenAIProjectExtractor(settings.ai.api_key,
                                                                        settings.ai.extraction_model)
                got = self._project_extractor.extract(message.text, data, self.today)
            except Exception:
                logger.exception("Reading the new project details failed")
                return None
            if not got.get("about_project", True):
                return None
            data = pc.merge(data, got)
            if not self.dry_run:
                draft.data, draft.updated_at = json.dumps(data), _utcnow()
            part = self._project_reply(draft, data)
        self._mark(store, [message], user.id, "new_project", part)
        return part

    def _project_form(self, draft, data: Dict, todo=()) -> Dict:
        clients, types, _, _, users = self._project_lookups()
        people = sorted(((u.id, u.name) for u in users), key=lambda p: p[1].lower())
        return teams_cards.project_form_card(data, draft.id, [c["name"] for c in clients],
                                             [t["name"] for t in types], people, todo)

    def _project_reply(self, draft, data: Dict) -> str:
        """The summary text; in the app the summary card (ready) or the form with what to fix."""
        from services import pm_changes as pc
        r = self._resolve_draft(data)
        part = pc.summary_html(r)
        if not getattr(self, "_cards_ok", False):
            return part
        if r.ready:
            return self._card(part, teams_cards.project_summary_card(r, draft.id))
        todo = list(r.problems) + ([f"Still needed: {', '.join(r.missing)}."] if r.missing else [])
        return self._card(part, self._project_form(draft, data, todo))

    def _project_card(self, store, user, value: Dict) -> str:
        """A button or the form of the new-project card."""
        from database.agent_store import _utcnow
        from services import pm_changes as pc
        draft = self._open_draft(store, user.id)
        if draft is None or value.get("draft") != draft.id:
            return "<p>That new project is already created or cancelled. Send <b>new project</b> &lt;name&gt; " \
                   "to start again.</p>"
        if user.id not in set(settings.get_chat_change_pm_ids()):
            return "<p>Creating projects from the chat is not switched on for you.</p>"
        data = json.loads(draft.data or "{}")
        action = value.get("action")
        if action == "project_cancel":
            if not self.dry_run:
                draft.status, draft.updated_at = "cancelled", _utcnow()
            return "<p>OK, the new project is cancelled; nothing was created in TaskSprint.</p>"
        if action == "project_create":
            return self._create_project(store, user, draft, data)
        if action == "project_edit":
            return self._card("<p>Change the details and press Check details.</p>", self._project_form(draft, data))
        users = self._project_lookups()[4]
        data = pc.from_form(data, value, {u.id: u.name for u in users})
        if not self.dry_run:
            draft.data, draft.updated_at = json.dumps(data), _utcnow()
        return self._project_reply(draft, data)

    def _resolve_draft(self, data: Dict):
        from services import pm_changes as pc
        clients, types, statuses, projects, users = self._project_lookups()
        return pc.resolve(data, clients, users, types, statuses, projects, self.today)

    def _create_project(self, store, user, draft, data: Dict) -> str:
        """Create the project and its tasks in TaskSprint (after the PM's yes)."""
        from database.agent_store import _utcnow
        from services import pm_changes as pc
        r = self._resolve_draft(data)
        if not r.ready:
            return pc.summary_html(r)
        if self.dry_run:
            return f"<p>(dry run) would create project {pmc._esc(r.name)} with {len(r.tasks)} task(s).</p>"
        client = self._client or self._get_client()
        member_ids = [m.id for m in r.members]
        try:
            project = client.create_project(r.name, r.client["id"], r.pm.id, r.status["id"], member_ids, r.billable,
                                            project_type_id=r.project_type["id"], start=r.start, end=r.end,
                                            estimate_seconds=int(r.estimate_hours * 3600), description=r.description)
        except TaskSprintError as exc:
            logger.error(f"Creating project {r.name} for {user.name} failed: {exc}")
            return (f"<p>TaskSprint did not create the project: {pmc._esc(exc)}. "
                    "Change the details and reply yes again, or <b>cancel</b>.</p>")
        pid = project.get("id")
        draft.status, draft.project_id, draft.updated_at = "created", pid, _utcnow()
        store.commit()
        ok, failed = [], []
        for name in r.tasks:
            try:
                client.create_task(pid, name, r.status["id"], [u.id for u in r.task_people.get(name, [])],
                                   billable=r.billable)
                ok.append(name)
            except TaskSprintError as exc:
                failed.append((name, str(exc)))
        logger.info(f"{user.name}: created project {r.name} (id {pid}) with {len(ok)} task(s) in TaskSprint.")
        return pc.created_html(r.name, pid, ok, failed)

    # ------------------------------------------------------------ new TaskSprint user (form, then Create user)

    def _may_add_users(self, user) -> bool:
        return user.id in set(settings.get_chat_change_pm_ids()) | set(settings.get_chat_manager_ids())

    def _open_user_draft(self, store, user_id: int):
        """The new-user draft still being filled in (changed in the last DRAFT_IDLE), or None."""
        from database.agent_store import ChatUserDraft
        draft = (store.query(ChatUserDraft).filter_by(user_id=user_id, status="open")
                 .order_by(ChatUserDraft.id.desc()).first())
        if draft is None:
            return None
        changed = draft.updated_at.replace(tzinfo=None) if draft.updated_at else None
        if changed and datetime.now(timezone.utc).replace(tzinfo=None) - changed > DRAFT_IDLE:
            return None
        return draft

    def _new_user_lookups(self):
        """(roles, departments, work calendars, supervisors, email_taken) from TaskSprint, read-only."""
        if self._user_lookups is not None:
            return self._user_lookups
        from types import SimpleNamespace
        from database.repositories.lookup_repo import LookupRepository
        session = next(get_db_session())
        try:
            repo = LookupRepository(session)
            found = (repo.roles(), repo.departments(), repo.work_calendars(),
                     [SimpleNamespace(**u) for u in repo.supervisors()
                      if u["id"] > 0 and u["id"] != AGENT_ACCOUNT_ID])    # not placeholders or the agent itself
        finally:
            session.close()

        def email_taken(email: str) -> str:
            s2 = next(get_db_session())
            try:
                rows = LookupRepository(s2).user_by_email(email)
            finally:
                s2.close()
            if not rows:
                return ""
            mine = [r for r in rows if r.get("workspaceId") == 3]
            if mine:
                r = mine[0]
                state = "active" if r.get("active") else "inactive"
                return f"TaskSprint already has {r.get('name')} (user {r.get('id')}, {state}) with {email}."
            return f"{email} is already used in another TaskSprint workspace; use a different email."
        self._user_lookups = found + (email_taken,)
        return self._user_lookups

    def _resolve_user(self, data: Dict, ctx):
        from services import user_changes as uc
        roles, departments, calendars, supervisors, email_taken = self._new_user_lookups()
        return uc.resolve(data, roles, departments, supervisors, calendars, email_taken, bool(ctx.get("manager")))

    def _user_form(self, draft, data: Dict, ctx, todo=()) -> Dict:
        from services import user_changes as uc
        roles, departments, _, supervisors, _ = self._new_user_lookups()
        return teams_cards.user_form_card(
            data, draft.id, [r["name"] for r in uc.allowed_roles(roles, bool(ctx.get("manager")))],
            [d["name"] for d in departments], [(u.id, u.name) for u in supervisors], todo)

    def _pm_new_user(self, store, teams, email, user, intent, ctx) -> str:
        """'new user' / 'add a new employee Rohan Patil ...': start a draft and show the form."""
        from database.agent_store import ChatUserDraft, _utcnow
        from services import user_changes as uc
        if not self._may_add_users(user):
            return "<p>Adding TaskSprint users from the chat is not switched on for you. Please add them in TaskSprint.</p>"
        old = self._open_user_draft(store, user.id)
        if old is not None and not self.dry_run:
            old.status, old.updated_at = "cancelled", _utcnow()
        data = uc.new_user_intent(getattr(self, "_text", "") or "") or {}
        roles, departments, _, _, _ = self._new_user_lookups()
        if self.dry_run:
            return uc.form_html(data, uc.allowed_roles(roles, bool(ctx.get("manager"))), departments)
        store.add(ChatUserDraft(user_id=user.id, data=json.dumps(data), status="open"))
        store.commit()
        part = uc.form_html(data, uc.allowed_roles(roles, bool(ctx.get("manager"))), departments)
        if getattr(self, "_cards_ok", False):
            draft = self._open_user_draft(store, user.id)
            if draft is not None:
                return self._card(part, self._user_form(draft, data, ctx))
        return part

    def _user_reply(self, draft, data: Dict, ctx) -> str:
        """The summary text; in the app the summary card (ready) or the form with what to fix."""
        from services import user_changes as uc
        r = self._resolve_user(data, ctx)
        part = uc.summary_html(r)
        if not getattr(self, "_cards_ok", False):
            return part
        if r.ready:
            return self._card(part, teams_cards.user_summary_card(uc.facts_of(r), r.notes, r.email, draft.id))
        todo = list(r.problems) + ([f"Still needed: {', '.join(r.missing)}."] if r.missing else [])
        return self._card(part, self._user_form(draft, data, ctx, todo))

    def _user_draft_message(self, store, user, message, draft, ctx) -> Optional[str]:
        """A message while a new-user draft is open: yes creates, cancel / no drops, Key: value lines fill it in.
        None when the message is about something else (handled as usual; the draft waits)."""
        from database.agent_store import _utcnow
        from services import user_changes as uc
        from services import pm_changes as pc
        text = message.text or ""
        if uc.new_user_intent(text) is not None:
            return None                    # "new user ..." again: starts over (handled as a command)
        kind = classify_reply(text)
        if uc.is_cancel(text) or pc.is_cancel(text) or kind == "no":
            if not self.dry_run:
                draft.status, draft.updated_at = "cancelled", _utcnow()
            part = "<p>OK, the new user is cancelled; nothing was created in TaskSprint.</p>"
        elif kind == "yes":
            if not pc_is_change_yes(text):
                part = "<p>This creates a TaskSprint user, so I need a clear <b>yes</b> (or <b>cancel</b>).</p>"
            else:
                part = self._create_user(store, user, draft, json.loads(draft.data or "{}"), ctx)
        else:
            got = uc.parse_lines(text)
            if not got:
                return None
            data = {**json.loads(draft.data or "{}"), **got}
            if not self.dry_run:
                draft.data, draft.updated_at = json.dumps(data), _utcnow()
            part = self._user_reply(draft, data, ctx)
        self._mark(store, [message], user.id, "new_user", part)
        return part

    def _user_card(self, store, user, value: Dict, ctx) -> str:
        """A button or the form of the new-user card."""
        from database.agent_store import _utcnow
        from services import user_changes as uc
        draft = self._open_user_draft(store, user.id)
        if draft is None or value.get("draft") != draft.id:
            return "<p>That new user is already created or cancelled. Send <b>new user</b> to start again.</p>"
        if not self._may_add_users(user):
            return "<p>Adding TaskSprint users from the chat is not switched on for you.</p>"
        data = json.loads(draft.data or "{}")
        action = value.get("action")
        if action == "user_cancel":
            if not self.dry_run:
                draft.status, draft.updated_at = "cancelled", _utcnow()
            return "<p>OK, the new user is cancelled; nothing was created in TaskSprint.</p>"
        if action == "user_create":
            return self._create_user(store, user, draft, data, ctx)
        if action == "user_edit":
            return self._card("<p>Change the details and press Check details.</p>", self._user_form(draft, data, ctx))
        supervisors = self._new_user_lookups()[3]
        data = uc.from_form(data, value, {u.id: u.name for u in supervisors})
        if not self.dry_run:
            draft.data, draft.updated_at = json.dumps(data), _utcnow()
        return self._user_reply(draft, data, ctx)

    def _create_user(self, store, user, draft, data: Dict, ctx) -> str:
        """Invite the user in TaskSprint (after Create user / yes); checked again first."""
        from database.agent_store import _utcnow
        from services import user_changes as uc
        if not self._may_add_users(user):
            return "<p>Adding TaskSprint users from the chat is not switched on for you.</p>"
        r = self._resolve_user(data, ctx)
        if not r.ready:
            return self._user_reply(draft, data, ctx)
        if self.dry_run:
            return f"<p>(dry run) would create TaskSprint user {uc.esc(r.name)} ({uc.esc(r.email)}).</p>"
        client = self._client or self._get_client()
        try:
            made = client.invite_user(r.body())
        except TaskSprintError as exc:
            logger.error(f"Creating TaskSprint user {r.email} for {user.name} failed: {exc}")
            if uc.partly_created(str(exc)):
                draft.status, draft.updated_at = "created", _utcnow()
                store.commit()
                return (f"<p>TaskSprint created <b>{uc.esc(r.name)}</b> but then said: {uc.esc(exc)}. Please check "
                        "the user in TaskSprint (Users) and re-send the invite from there if needed.</p>")
            return (f"<p>TaskSprint did not create the user: {uc.esc(exc)}. Change the details, or "
                    "<b>cancel</b>.</p>")
        new_id = (made or {}).get("id")
        draft.status, draft.new_user_id, draft.updated_at = "created", new_id, _utcnow()
        store.commit()
        logger.info(f"{user.name}: created TaskSprint user {r.name} (id {new_id}, {r.role['name']}).")
        return uc.created_html(r, new_id)

    def _pm_project(self, intent, ctx):
        """The project named in a PM command, checked against the projects they may see (None = all of theirs)."""
        if not intent.project:
            return None
        prj = ctx["matcher"].match(intent.project)
        if prj.id is None or prj.id not in ctx["active"]:
            raise ValueError(f"I could not find an active project '{intent.project}' in TaskSprint.")
        if prj.id not in ctx["managed"]:
            raise ValueError(f"{prj.name} is not one of your projects.")
        return prj

    def _pm_health(self, store, teams, email, user, intent, ctx) -> str:
        from mcp_server import tools
        prj = self._pm_project(intent, ctx)
        if prj is not None:
            return pmc.health_html(tools.project_health(project=prj.name), prj.name)
        if ctx["manager"]:
            return pmc.health_html(tools.project_health(), "all active projects")
        return pmc.health_html(tools.project_health(pm=user.name), "your projects")

    def _pm_hours(self, store, teams, email, user, intent, ctx) -> str:
        from mcp_server import tools
        prj = self._pm_project(intent, ctx)
        person = None
        if intent.people:
            members, _, people = self._team(store, user, ctx)
            pool = people if not ctx["manager"] else None
            if pool is None:
                session = next(get_db_session())
                try:
                    pool = UserRepository(session).get_active_users()
                finally:
                    session.close()
            person = tools.resolve_person(intent.people[0], pool).name
        if prj is None and person is None:
            return "<p>Hours on which project or person? Send e.g. <b>hours on Protecta this week</b>.</p>"
        first, last, label = pmc.intent_dates(intent, self.today, "this_month")   # no period named: this month
        result = tools.logged_hours(first.isoformat(), last.isoformat(), person=person,
                                    project=prj.name if prj else None, group_by="person" if prj else "project",
                                    task=intent.task)
        if prj is None and not ctx["manager"]:
            # a PM sees a member's hours on their own projects and Idle; other projects as one line
            mine = {ctx["names"][i] for i in ctx["managed"]}
            groups = result.get("groups", [])
            kept = [g for g in groups if g.get("project") in mine or pmc.is_idle(g.get("project"))]
            other = round(sum(g["hours"] for g in groups if g not in kept), 2)
            result["groups"] = kept + ([{"project": "Other projects", "hours": other}] if other else [])
        what = prj.name if prj else person
        if intent.task:
            what += f", task {', '.join(result.get('tasks') or [intent.task])}"
            if prj and person:
                what += f", by {person}"
        return pmc.hours_html(result, what, label)

    def _pm_people(self, store, user, intent, ctx):
        """(user id -> name, label) for a command about the PM's team or the people named in it."""
        session = next(get_db_session())
        try:
            users = UserRepository(session).get_active_users()
            ids = None if ctx["manager"] else {
                uid for _, uid in ProjectUserRepository(session).get_project_members(sorted(ctx["managed"]))}
        finally:
            session.close()
        skip = set(settings.get_ignore_id_list()) | {user.id}   # plan-posting exemptions still log timesheets
        pool = {u.id: u for u in users if u.id not in skip and (ids is None or u.id in ids)}
        if not intent.people:
            return {i: u.name for i, u in pool.items()}, ("of everyone" if ctx["manager"] else "on your projects")
        from mcp_server import tools
        picked = {}
        for name in intent.people:
            u = tools.resolve_person(name, list(pool.values()))
            picked[u.id] = u.name
        return picked, "of " + ", ".join(picked.values())

    def _pm_idle(self, store, teams, email, user, intent, ctx) -> str:
        from database.repositories.timesheet_repo import TimesheetRepository
        people, label = self._pm_people(store, user, intent, ctx)
        first, last, when = pmc.intent_dates(intent, self.today, "last_week")
        session = next(get_db_session())
        try:
            rows = TimesheetRepository(session).get_user_project_day_totals(first, last)
        finally:
            session.close()
        return pmc.idle_html(pmc.idle_rows(rows, people), f"{label} {when}", first, last)

    def _pm_timesheets(self, store, teams, email, user, intent, ctx) -> str:
        """Who has not logged / submitted 8 h on each working day of the period (up to yesterday)."""
        from database.repositories.timesheet_repo import TimesheetRepository
        from utils.date_utils import is_floater_holiday, is_holiday, is_weekend
        people, label = self._pm_people(store, user, intent, ctx)
        first, last, when = pmc.intent_dates(intent, self.today, "last_week")
        last = min(last, self.today - timedelta(days=1))
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        days = [d for d in days if not is_weekend(d) and not is_holiday(d)]
        if not days:
            return f"<p>No working days to check {pmc._esc(when)} yet (today is not counted). Try <b>last week</b>.</p>"
        session = next(get_db_session())
        try:
            rows = TimesheetRepository(session).get_user_day_submitted_totals(days[0], days[-1])
        finally:
            session.close()
        days_of = {uid: [d for d in days if not is_floater_holiday(d, uid)] for uid in people}
        gaps = pmc.timesheet_gaps(rows, people, days_of)
        return pmc.timesheet_gaps_html(gaps, f"{label} {when}", days[0], days[-1])

    def _tell_pm(self, store, teams, user, request: PmRequest, project: Dict) -> str:
        """Ask the project's PM to fix TaskSprint for the person. Returns the line for the person's reply."""
        from database.agent_store import ChatPmRequest
        pm_id, pm_name = project.get("pmId"), project.get("pmName") or ""
        if not pm_id or not pm_name:
            return "The project has no PM in TaskSprint; ask the operations team."
        if pm_id == user.id:
            return "You are its PM; change it in TaskSprint yourself."
        if pm_id in set(settings.get_ignore_id_list()) and pm_id not in set(settings.get_chat_pm_ids()):
            return f"Ask the PM, {pm_name}."     # IGNORE_ID people get no Teams messages
        pm_email = _id_to_email().get(pm_id) or (project.get("pmEmail") or "").strip()
        if not pm_email:
            return f"Ask the PM, {pm_name} (no email found for them)."
        done = store.query(ChatPmRequest).filter_by(user_id=user.id, work_date=self.today,
                                                   request_key=request.key, success=True).first()
        if done is not None:
            return f"I have already asked the PM, {pm_name}, today."
        # Test mode: CHAT_PM_TEST_RECIPIENT (PM messages only) wins over TEAMS_DM_TEST_RECIPIENT (all Teams messages)
        test_to = settings.chat_pm_test_recipient or settings.teams_dm_test_recipient
        to = test_to or pm_email
        # "Reply add" only for PMs switched on (CHAT_CHANGE_PM_IDS) whose reply the agent reads
        can_reply = (pm_id in set(settings.get_chat_change_pm_ids())
                     and to.strip().lower() in set(settings.get_chat_allocation_users()))
        text = pm_message_html(pm_name, user.name, self.today, request, intended_for=pm_name if test_to else "",
                               can_reply=can_reply)
        row = ChatPmRequest(user_id=user.id, work_date=self.today, request_key=request.key,
                            project_id=request.project_id, what=request.describe(), pm_id=pm_id,
                            pm_name=pm_name, recipients=to, success=False)
        store.add(row)
        store.commit()                      # the id goes on the card's buttons
        app = self._app_sender(store, to) if can_reply else None
        if app is not None:
            outcome = app.send_card(to, self._pm_request_card(pm_name, user.name, request, row.id,
                                                              bool(test_to)), text)
        else:
            outcome = teams.send(to, text)
        row.success = outcome.ok
        store.commit()
        if not outcome.ok:
            logger.error(f"Message to PM {pm_name} ({to}) not sent: {outcome.error}")
            return f"Ask the PM, {pm_name} (my message to them could not be sent)."
        logger.info(f"Asked PM {pm_name} ({to}) to {request.describe()} ({user.name}).")
        return f"I have asked the PM, {pm_name}, to {request.describe()}."

    def _pm_request_card(self, pm_name: str, person: str, request: PmRequest, request_id: int, test: bool) -> Dict:
        from services.chat_allocations import ANY_TASK, CREATE_TASK
        first = person.split()[0]
        what = request.describe().replace("you", first, 1)
        intro = f"{person} posted a plan for today on {request.project_name}. Please {what} in TaskSprint."
        if test:
            intro = f"[TEST, meant for {pm_name}] " + intro
        add = "" if request.kind == ANY_TASK else "Create task and add" if request.kind == CREATE_TASK else "Add them"
        facts = [("Person", person), ("Project", request.project_name), ("Task", request.task or ""),
                 ("Plan", "; ".join(request.posted)), ("Day", f"{self.today:%a %d-%m-%Y}")]
        return teams_cards.pm_request_card(intro, facts, request_id, add)

    def _get_client(self):
        if self._client is None:
            self._client = tasksprint_client()
        return self._client

    @staticmethod
    def _may_see_report(user, email: str) -> bool:
        """Management (CHAT_MANAGER_IDS) and the people the management report goes to (MANAGEMENT_REPORT_TO)."""
        to = {e.lower() for e in settings.get_management_report_to()}
        return user.id in set(settings.get_chat_manager_ids()) or (email or "").lower() in to

    def _management_report(self, store, user, message) -> str:
        """'management report [for the week of 30 Nov | last week] [refresh]': a saved report at once (cards in the
        app, else a short text); otherwise it is prepared in the background (about a minute) and sent when ready."""
        from database.agent_store import ManagementReportCards
        from agents import management_report_agent as mra
        from services import management_report as mr
        from services import weekly_status as ws
        asked, why_not = mr.requested_week(message.text, self.today)
        if why_not:
            part = f"<p>{pmc._esc(why_not)}</p>"
            self._mark(store, [message], user.id, "mgmt_report", part)
            return part
        monday, friday = ws.report_week(self.today, asked)
        span = f"{monday:%d %b} – {friday:%d %b %Y}"
        complete = friday < self.today                    # a week still running is never kept
        row = store.query(ManagementReportCards).filter_by(week_start=monday).first() if complete else None
        if row is not None and not mr.wants_refresh(message.text):
            data = json.loads(row.data or "{}")
            part = data.get("text") or "<p>Weekly Management Intelligence Report.</p>"
            if getattr(self, "_cards_ok", False) and data.get("cards"):
                for card, _fallback in data["cards"]:
                    self._card(part, card)
            else:
                part += "<p><i>Open the LST Ops app in Teams for the full report.</i></p>"
            result = "shown"
        elif self.dry_run:
            part = f"<p>(dry run) I would prepare the management report for {span}.</p>"
            result = "dry run"
        elif self._start_report(monday, self._email_of(user, message), complete):
            part = (f"<p>Preparing the Weekly Management Intelligence Report for <b>{span}</b>. It takes about a "
                    "minute; I will send it here when it is ready.</p>")
            result = "preparing"
        else:
            part = f"<p>The report for {span} is already being prepared; it will arrive here shortly.</p>"
            result = "already preparing"
        self._mark(store, [message], user.id, "mgmt_report", part)
        from services import audit
        audit.record("management_report", target=user.name, params={"week": monday.isoformat()}, result=result)
        return part

    def _email_of(self, user, message) -> str:
        return getattr(self, "_report_email", None) or getattr(user, "email", "") or ""

    def _start_report(self, monday, email: str, keep: bool) -> bool:
        """Start the background build (tests replace this)."""
        from agents import management_report_agent as mra
        return mra.start_on_request(monday, email, self.today, keep)

    def _mark(self, store, messages, user_id: int, status: str, reply: str):
        """Remember that these messages are handled (never in a dry run)."""
        from database.agent_store import ChatAllocationMessage
        if self.dry_run:
            return
        for m in messages:
            text = getattr(m, "text", "") or ""
            text = "(card button)" if text.startswith("[[card]]") else re.sub(r"<[^>]+>", " ", text).strip()[:2000]
            store.add(ChatAllocationMessage(message_id=m.id, user_id=user_id, work_date=self.today,
                                            status=status[:STATUS_LEN], reply=reply, text=text,
                                            sent_at=getattr(m, "sent_at", None)))
        store.commit()


def _as_date(value) -> date:
    return value.date() if isinstance(value, datetime) else value if isinstance(value, date) \
        else date.fromisoformat(str(value)[:10])


class SimpleMatch:
    def __init__(self, id, name):
        self.id, self.name = id, name


def in_office_hours(now: datetime) -> bool:
    return now.weekday() < 5 and OFFICE_START <= (now.hour, now.minute) < OFFICE_END


def reset_agent_pool() -> None:
    """Drop every pooled agent-db connection (after a failed round: agent-db may have been replaced)."""
    try:
        from database import agent_store
        factory = agent_store._session_factory
        if factory is not None:
            factory.kw["bind"].dispose()
    except Exception:
        logger.debug("Could not reset the agent-db pool", exc_info=True)


def watch(interval: int = None, sleep=time.sleep, now=office_now, rounds: Optional[int] = None) -> None:
    """Keep checking the chats every `interval` seconds in office hours (the chat service in docker).
    The Teams and TaskSprint logins are renewed every LOGIN_REFRESH_SECONDS."""
    interval = interval or int(os.getenv("CHAT_POLL_SECONDS") or 10)
    logger.info(f"Watching the agent's chats every {interval} s, {OFFICE_START[0]:02d}:{OFFICE_START[1]:02d}-"
                f"{OFFICE_END[0]:02d}:{OFFICE_END[1]:02d} office time, Mon-Fri.")
    teams = client = None
    logins_at = 0.0
    done = 0
    from services.observability import FailureCounter
    failures = FailureCounter("service:chat", "The Agent chat service keeps failing", limit=6)
    from services.watchdog import Watchdog
    dog = Watchdog("chat round")
    while rounds is None or done < rounds:
        done += 1
        if not in_office_hours(now()):
            teams = client = None
            sleep(300)
            continue
        try:
            with dog.busy():
                if teams is None or time.monotonic() - logins_at > LOGIN_REFRESH_SECONDS:
                    from database.agent_store import get_agent_session
                    login_store = get_agent_session()
                    try:
                        teams = ChatAllocationAgent._make_teams(login_store)
                    finally:
                        login_store.close()
                    client, logins_at = None, time.monotonic()
                agent = ChatAllocationAgent(teams=teams, client=client)
                agent.run()
            client = agent._client          # keep the TaskSprint login between rounds
            failures.ok()
        except Exception as exc:
            logger.exception("chat-allocations round failed; trying again next round")
            teams = client = None
            reset_agent_pool()
            failures.failed(exc)
        sleep(interval)


def tasksprint_check(user_id: Optional[int] = None) -> None:
    """Log in to TaskSprint as the agent account and show what it can see. Writes nothing."""
    client = tasksprint_client()
    client.login()
    session = client.session_info()
    user = session.get("user") or {}
    print(f"Logged in to {settings.tasksprint_url} as {user.get('name') or '?'} ({user.get('email') or client.email}).")
    extra = {k: v for k, v in user.items() if k not in ("name", "email", "image")}
    if extra:
        print("Session details: " + ", ".join(f"{k}={v}" for k, v in sorted(extra.items())))
    today = office_today()
    rows = client.allocations(today, today, user_id)
    who = f"user {user_id}" if user_id is not None else "everyone it can see"
    print(f"Allocations on {today} for {who}: {len(rows)} row(s).")
    for r in rows[:20]:
        project = (r.get("project") or {}).get("name") or r.get("projectId")
        task = (r.get("task") or {}).get("name") or r.get("taskId")
        person = (r.get("allocatedUser") or {}).get("name") or r.get("allocatedUserId")
        print(f"  {person}: {project} / {task}  {int(r.get('duration') or 0) / 3600:g} h")
