"""
The LST Ops Teams app endpoint: Teams posts every message and install / remove here (POST /api/messages).

Each request's token is checked first (services/teams_bot.TokenVerifier); only 1:1 chats in our tenant are handled.
The request is answered at once; the work happens in one background worker, one message batch at a time:
  - install          remember the person (bot_conversations) and send a short welcome
  - remove           stop writing to them
  - message          save it (bot_messages), show "typing", then run the chat agent for that person: the same
                     plan reading, yes / no, my tasks and PM questions as the chat service, answered in this chat
Only CHAT_ALLOCATION_USERS get answers; anyone else is told it is not switched on yet (reminders still arrive).

Run: python main.py teams-bot   (docker-compose.bot.yml on the VPS; BOT_PORT, default 3978)
"""

import logging
import os
import queue
import threading
import time
from contextlib import asynccontextmanager, nullcontext
from typing import Callable, Optional

from config.settings import settings
from services import teams_bot as tb

logger = logging.getLogger(__name__)

BOT_LOCK_KEY = 7310_0002          # Postgres advisory lock of the app's chat runs (the chat service uses 7310_0001)
LOGIN_REFRESH_SECONDS = 30 * 60   # TaskSprint login kept between messages this long


def _store_factory():
    from database.agent_store import get_agent_session
    return get_agent_session()


def allowed_email(conv) -> Optional[str]:
    """The person's email as listed in CHAT_ALLOCATION_USERS (their email or UPN), else None."""
    users = set(settings.get_chat_allocation_users())
    for key in (conv.email, conv.upn):
        if key and key.lower() in users:
            return key.lower()
    return None


class Worker:
    """Handles jobs one at a time: ("welcome", email) and ("message", email)."""

    def __init__(self, store_factory: Callable = None, connector: tb.BotConnector = None, agent_factory=None,
                 today: Callable = None):
        self.store_factory = store_factory or _store_factory
        self.connector = connector or tb.BotConnector()
        self.agent_factory = agent_factory
        self.today = today
        self.jobs: "queue.Queue[tuple]" = queue.Queue()
        self._client, self._client_at = None, 0.0
        self._thread = None
        from services.watchdog import Watchdog
        self.dog = Watchdog("Teams app")

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="teams-bot-worker", daemon=True)
            self._thread.start()

    def put(self, kind: str, email: str):
        self.jobs.put((kind, email))

    def _loop(self):
        from services import audit
        from services.observability import FailureCounter
        audit.set_actor("agent:teams-bot")
        failures = FailureCounter("service:bot", "The LST Ops Teams app keeps failing", limit=3)
        while True:
            kind, email = self.jobs.get()
            try:
                with self.dog.busy(f"{kind} for {email}"):
                    self.handle(kind, email)
                failures.ok()
            except Exception as exc:
                logger.exception(f"Teams app: {kind} for {email} failed")
                failures.failed(exc)
                from agents.chat_allocation_agent import reset_agent_pool
                reset_agent_pool()

    def drain(self):
        """Handle every queued job now (tests)."""
        while not self.jobs.empty():
            self.handle(*self.jobs.get())

    def handle(self, kind: str, email: str):
        store = self.store_factory()
        try:
            bot = tb.BotSender(store, self.connector)
            conv = tb.find_conversation(store, email)
            if conv is None:
                return
            if kind == "welcome":
                self._welcome(store, bot, conv)
            elif kind == "message":
                self._message(store, bot, conv)
        finally:
            store.close()

    def _welcome(self, store, bot: tb.BotSender, conv):
        """The role-based menu card (services/bot_menu.py) for people the chat is on for; else the short text."""
        listed = allowed_email(conv)
        got = None
        if listed is not None:
            try:
                from agents.chat_allocation_agent import ChatAllocationAgent, office_today
                factory = self.agent_factory or ChatAllocationAgent
                agent = factory(teams=tb.BotChat(store, bot), client=self._client, ack=False, lock_key=BOT_LOCK_KEY,
                                store=store, today=self.today() if self.today else office_today())
                got = agent.welcome(listed) if hasattr(agent, "welcome") else None
            except Exception:
                logger.exception(f"Teams app: welcome card for {conv.email} failed; sending the text")
        if got is None:
            bot.send(conv.email, tb.welcome_html(conv.name, listed is not None))
            return
        card, part, quick = got
        bot.suggest(conv.email, quick)
        bot.send_card(conv.email, card, part)

    def _message(self, store, bot: tb.BotSender, conv):
        listed = allowed_email(conv)
        if listed is None:
            logger.info(f"Teams app: message from {conv.email}, not in CHAT_ALLOCATION_USERS.")
            bot.send(conv.email, tb.NOT_ENABLED_HTML)
            return
        from agents.chat_allocation_agent import ChatAllocationAgent, office_today
        from utils.date_utils import is_holiday, is_weekend
        today = self.today() if self.today else office_today()
        if is_weekend(today) or is_holiday(today):
            bot.send(conv.email, tb.DAY_OFF_HTML)
            return
        bot.typing(conv.email)
        if self._client is not None and time.monotonic() - self._client_at > LOGIN_REFRESH_SECONDS:
            self._client = None
        sender = tb.RoutedSender(store, fallback=tb.send_mode() != "bot", bot=bot)
        factory = self.agent_factory or ChatAllocationAgent
        agent = factory(teams=tb.BotChat(store, sender), client=self._client, ack=False, lock_key=BOT_LOCK_KEY,
                        store=store, today=today)
        people = agent._load_people([listed])
        if not people:
            bot.send(conv.email, tb.NOT_FOUND_HTML)
            return
        agent.run(people=people)
        if agent._client is not None and agent._client is not self._client:
            self._client, self._client_at = agent._client, time.monotonic()


def handle_activity(activity: dict, store_factory: Callable, connector: tb.BotConnector, worker: Worker) -> str:
    """Act on one request from Teams (already authenticated). Returns what happened, for the log."""
    why = tb.accepted(activity)
    if why:
        return f"ignored ({why})"
    kind = activity.get("type")
    conv_id = (activity.get("conversation") or {}).get("id")
    sender = activity.get("from") or {}
    store = store_factory()
    try:
        if kind == "installationUpdate" and str(activity.get("action", "")).startswith("remove"):
            email = tb.forget_conversation(store, conv_id)
            return f"app removed by {email or 'unknown'}"
        if kind not in ("installationUpdate", "conversationUpdate", "message"):
            return f"ignored ({kind})"
        conv = tb.conversation_by_id(store, conv_id)
        if conv is None or kind != "message" or conv.teams_user_id != sender.get("id"):
            member = connector.member(activity["serviceUrl"], conv_id, sender.get("id"))
            conv, new = tb.remember_conversation(store, activity, member)
            if new and kind != "message":
                worker.put("welcome", conv.email)
                return f"app installed by {conv.email}"
        elif conv.service_url != activity["serviceUrl"]:
            conv.service_url = activity["serviceUrl"]
            store.commit()
        if kind != "message":
            return f"{kind} from {conv.email}"
        text = tb.message_text(activity)
        if not text and isinstance(activity.get("value"), dict):    # a card button / form: acted on without the AI
            from services.teams_cards import value_text
            text = value_text(activity["value"])
        if not text:
            return f"empty message from {conv.email}"
        from services.teams_chat_service import clean_sender
        saved = tb.save_message(store, f"bot:{activity.get('id')}", conv.email, True,
                                clean_sender(sender.get("name") or conv.name), text,
                                tb.parse_time(activity.get("timestamp")))
        if not saved:
            return f"repeat of message {activity.get('id')}"
        worker.put("message", conv.email)
        return f"message from {conv.email}"
    finally:
        store.close()


def create_app(verifier: tb.TokenVerifier = None, store_factory: Callable = None, connector: tb.BotConnector = None,
               worker: Worker = None, start_worker: bool = True):
    from starlette.applications import Starlette
    from starlette.concurrency import run_in_threadpool
    from starlette.requests import Request
    from starlette.responses import PlainTextResponse, Response
    from starlette.routing import Route

    verifier = verifier or tb.TokenVerifier()
    store_factory = store_factory or _store_factory
    connector = connector or tb.BotConnector()
    worker = worker or Worker(store_factory, connector)

    async def messages(request: Request):
        try:
            activity = await request.json()
        except ValueError:
            return Response(status_code=400)
        if not isinstance(activity, dict):
            return Response(status_code=400)
        try:
            await run_in_threadpool(verifier.verify, request.headers.get("authorization", ""),
                                    activity.get("serviceUrl", ""))
        except tb.BotAuthError as exc:
            logger.warning(f"Teams app: request refused ({exc})")
            return Response(status_code=401)
        def run():
            dog = getattr(worker, "dog", None)
            with (dog.busy("request") if dog is not None else nullcontext()):
                return handle_activity(activity, store_factory, connector, worker)

        try:
            outcome = await run_in_threadpool(run)
            logger.info(f"Teams app: {outcome}")
        except Exception:
            logger.exception("Teams app: request failed")    # still 200: a retry would fail the same way
        return Response(status_code=200)

    async def health(request: Request):
        return PlainTextResponse("ok")

    @asynccontextmanager
    async def lifespan(app):
        if start_worker:
            worker.start()
        yield

    app = Starlette(routes=[Route("/api/messages", messages, methods=["POST"]), Route("/health", health)],
                    lifespan=lifespan)
    app.state.worker = worker
    return app


def serve():
    import uvicorn
    if not tb.bot_configured():
        raise SystemExit("The LST Ops app is not set up: add BOT_APP_ID and BOT_APP_PASSWORD (and BOT_TENANT_ID "
                         "if it differs from TENANT_ID) to .env.")
    port = int(os.getenv("BOT_PORT") or 3978)
    logger.info(f"LST Ops Teams app listening on :{port}; answers {len(settings.get_chat_allocation_users())} "
                f"CHAT_ALLOCATION_USERS; TEAMS_SEND_VIA={tb.send_mode()}.")
    uvicorn.run(create_app(), host="0.0.0.0", port=port, log_level="warning")
