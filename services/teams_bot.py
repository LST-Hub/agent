"""
The LST Ops Teams app (bot): people chat with "LST Ops" in Teams instead of with a signed-in person's account.

How it fits:
  - Teams pushes every message (and app install / remove) to the bot service (bot_server/app.py, POST /api/messages).
    Each request carries a token from Microsoft that is checked here (TokenVerifier) before anything is read.
  - A person who installs the app is remembered in agent-db (bot_conversations): that is where the bot can write to
    them later. Messages both ways are kept in bot_messages; the chat agent reads today's as its chat (BotChat).
  - Sending uses the Bot Framework REST API with the bot's own app login (client credentials), so no person has to
    sign in and nothing expires.
  - TEAMS_SEND_VIA picks how reminders go out (make_sender):
        user  (default) the signed-in account (teams-signin), as before
        auto  the LST Ops app for people who installed it, the signed-in account for the rest
        bot   only the LST Ops app (people without it get nothing on Teams)

Settings (.env): BOT_APP_ID, BOT_APP_PASSWORD (secret), BOT_TENANT_ID (default TENANT_ID), TEAMS_SEND_VIA,
BOT_APP_TYPE (SingleTenant, default: an Azure Bot, and bots made in the Teams Developer Portal now, whose service
URL carries our tenant id; MultiTenant: an old multi-tenant registration, which gets its sending token from the
botframework.com tenant). With the wrong type the bot receives messages but Teams answers 401 to its calls).
Azure: an Azure Bot resource, single tenant, Microsoft Teams channel on, messaging endpoint
https://<BOT_HOST>/api/messages. The Teams app package comes from `python main.py teams-app-package`.
"""

import html
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional
from urllib.parse import urlparse

import requests

from config.settings import settings
from services.teams_sender import SendResult, TeamsSignInError

logger = logging.getLogger(__name__)

BOTFRAMEWORK_ISSUER = "https://api.botframework.com"
BOTFRAMEWORK_KEYS = "https://login.botframework.com/v1/.well-known/keys"
AAD_KEYS = "https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys"
BOT_SCOPE = "https://api.botframework.com/.default"
# Only these hosts get the bot's token (the service URL comes in the request; never send the token elsewhere)
SERVICE_HOSTS = ("smba.trafficmanager.net",)
SERVICE_HOST_SUFFIXES = (".botframework.com", ".botframework.us", ".teams.microsoft.com")
BOT_SENDER_ID = "lst-ops-bot"       # sender_id of the bot's own messages in BotChat
APP_NAME = "LST Ops"
SEND_MODES = ("user", "auto", "bot")


class BotAuthError(Exception):
    """The request to the bot endpoint did not come from Microsoft for this bot."""


def bot_app_id() -> str:
    return (os.getenv("BOT_APP_ID") or "").strip()


def token_tenant() -> str:
    """Where the bot gets its sending token: our tenant (single tenant) or botframework.com (multi-tenant)."""
    kind = (os.getenv("BOT_APP_TYPE") or "SingleTenant").strip().lower().replace("-", "").replace(" ", "")
    return "botframework.com" if kind == "multitenant" else bot_tenant_id()


def bot_tenant_id() -> str:
    return (os.getenv("BOT_TENANT_ID") or settings.tenant_id or "").strip()


def bot_configured() -> bool:
    return bool(bot_app_id() and (os.getenv("BOT_APP_PASSWORD") or "").strip() and bot_tenant_id())


def send_mode() -> str:
    mode = (os.getenv("TEAMS_SEND_VIA") or "user").strip().lower()
    return mode if mode in SEND_MODES else "user"


def email_fallback() -> bool:
    """EMAIL_FALLBACK=on: a reminder / summary / alert that Teams could not deliver is emailed instead.
    Default off: Teams only (the failure is logged and shown in the run's status)."""
    return (os.getenv("EMAIL_FALLBACK") or "off").strip().lower() in ("on", "1", "true", "yes")


def safe_service_url(url: str) -> bool:
    try:
        u = urlparse(url or "")
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and (host in SERVICE_HOSTS or host.endswith(SERVICE_HOST_SUFFIXES))


# ------------------------------------------------------------ incoming requests

class TokenVerifier:
    """Checks the Authorization header Teams (the Bot Connector) sends with every request."""

    def __init__(self, app_id: str = None, tenant_id: str = None, key_for: Callable = None):
        self.app_id = app_id if app_id is not None else bot_app_id()
        self.tenant_id = tenant_id if tenant_id is not None else bot_tenant_id()
        self._key_for = key_for or self._jwks_key
        self._clients: Dict[str, object] = {}

    def _jwks_key(self, token: str, issuer: str):
        import jwt
        url = BOTFRAMEWORK_KEYS if issuer == BOTFRAMEWORK_ISSUER else AAD_KEYS.format(tenant=self.tenant_id)
        if url not in self._clients:
            self._clients[url] = jwt.PyJWKClient(url, cache_keys=True, lifespan=24 * 3600)
        return self._clients[url].get_signing_key_from_jwt(token).key

    def issuers(self) -> List[str]:
        return [BOTFRAMEWORK_ISSUER, f"https://sts.windows.net/{self.tenant_id}/",
                f"https://login.microsoftonline.com/{self.tenant_id}/v2.0"]

    def verify(self, authorization: str, service_url: str) -> Dict:
        import jwt
        if not self.app_id:
            raise BotAuthError("BOT_APP_ID is not set")
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise BotAuthError("no bearer token")
        try:
            issuer = jwt.decode(token, options={"verify_signature": False}).get("iss")
        except jwt.PyJWTError as exc:
            raise BotAuthError(f"unreadable token: {exc}")
        if issuer not in self.issuers():
            raise BotAuthError(f"token from an unknown issuer: {issuer}")
        try:
            claims = jwt.decode(token, self._key_for(token, issuer), algorithms=["RS256"], issuer=issuer,
                                audience=[self.app_id, f"api://{self.app_id}"], leeway=300,
                                options={"require": ["exp", "iss", "aud"]})
        except Exception as exc:                       # bad signature, expired, wrong audience, key not found
            raise BotAuthError(f"invalid token: {exc}")
        claimed = next((v for k, v in claims.items() if k.lower() == "serviceurl"), None)
        if issuer == BOTFRAMEWORK_ISSUER and claimed is None:
            raise BotAuthError("token has no serviceUrl")
        if claimed is not None and claimed.rstrip("/") != (service_url or "").rstrip("/"):
            raise BotAuthError("serviceUrl in the token does not match the request")
        if issuer != BOTFRAMEWORK_ISSUER and claims.get("tid") not in (None, self.tenant_id):
            raise BotAuthError("token from another tenant")
        return claims


def activity_tenant(activity: Dict) -> str:
    return ((activity.get("conversation") or {}).get("tenantId")
            or ((activity.get("channelData") or {}).get("tenant") or {}).get("id") or "")


def accepted(activity: Dict, tenant_id: str = None) -> Optional[str]:
    """None when the bot should handle the activity, else why not (another tenant, not a 1:1 chat, ...)."""
    tenant_id = tenant_id if tenant_id is not None else bot_tenant_id()
    if activity.get("channelId") != "msteams":
        return f"channel {activity.get('channelId')}"
    if activity_tenant(activity) != tenant_id:
        return f"tenant {activity_tenant(activity)}"
    if not safe_service_url(activity.get("serviceUrl")):
        return f"service URL {activity.get('serviceUrl')}"
    kind = (activity.get("conversation") or {}).get("conversationType") or "personal"
    if kind != "personal":
        return f"{kind} conversation"
    return None


def message_text(activity: Dict) -> str:
    """Plain text of a message the person sent (Teams may send formatted text as HTML)."""
    from services.teams_chat_service import html_to_text
    text = activity.get("text") or ""
    if not text:
        for a in activity.get("attachments") or []:
            if a.get("contentType") == "text/html" and a.get("content"):
                text = a["content"]
                break
    return html_to_text(text) if "<" in text or "&" in text else text.strip()


# ------------------------------------------------------------ calling Teams

class BotConnector:
    """Bot Framework REST calls with the bot's app login."""

    def __init__(self, app_id: str = None, password: str = None, tenant_id: str = None, http=requests):
        self.app_id = app_id if app_id is not None else bot_app_id()
        self.password = password if password is not None else (os.getenv("BOT_APP_PASSWORD") or "").strip()
        self.tenant_id = tenant_id if tenant_id is not None else bot_tenant_id()
        self.token_tenant = token_tenant() if tenant_id is None else tenant_id
        self.http = http
        self._token, self._expires = "", 0.0
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._expires - 300:
                return self._token
            if not (self.app_id and self.password and self.tenant_id):
                raise TeamsSignInError("The LST Ops app is not set up: BOT_APP_ID, BOT_APP_PASSWORD and "
                                       "BOT_TENANT_ID (or TENANT_ID) must be in .env")
            r = self.http.post(f"https://login.microsoftonline.com/{self.token_tenant}/oauth2/v2.0/token", timeout=30,
                               data={"grant_type": "client_credentials", "client_id": self.app_id,
                                     "client_secret": self.password, "scope": BOT_SCOPE})
            body = r.json()
            if r.status_code != 200:
                raise TeamsSignInError("The LST Ops app login failed: "
                                       f"{body.get('error_description') or body.get('error') or r.status_code}")
            self._token, self._expires = body["access_token"], time.time() + int(body.get("expires_in", 3600))
            return self._token

    def _url(self, service_url: str, path: str) -> str:
        if not safe_service_url(service_url):
            raise ValueError(f"not a Teams service URL: {service_url}")
        return service_url.rstrip("/") + path

    def send(self, service_url: str, conversation_id: str, activity: Dict) -> SendResult:
        try:
            url = self._url(service_url, f"/v3/conversations/{conversation_id}/activities")
            r = self.http.post(url, json=activity, timeout=30, headers={"Authorization": f"Bearer {self.token()}"})
        except (ValueError, TeamsSignInError, requests.RequestException) as exc:
            return SendResult(False, str(exc))
        if r.status_code not in (200, 201, 202):
            if r.status_code == 403 or "not installed" in r.text.lower() or "BotDisabledByAdmin" in r.text:
                return SendResult(False, f"the LST Ops app is removed or blocked for this person ({r.status_code})")
            return SendResult(False, f"message not sent: {r.status_code} {r.text[:300]}")
        return SendResult(True)

    def member(self, service_url: str, conversation_id: str, member_id: str) -> Dict:
        """{id, name, email, userPrincipalName, aadObjectId, tenantId} of the person in a conversation."""
        url = self._url(service_url, f"/v3/conversations/{conversation_id}/members/{member_id}")
        r = self.http.get(url, timeout=30, headers={"Authorization": f"Bearer {self.token()}"})
        r.raise_for_status()
        return r.json()


# ------------------------------------------------------------ agent-db

def _utc(dt: datetime = None) -> datetime:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)


def find_conversation(session, email: str):
    from database.agent_store import BotConversation
    key = (email or "").strip().lower()
    if not key:
        return None
    row = session.query(BotConversation).filter(BotConversation.email == key).first()
    if row is None:
        row = session.query(BotConversation).filter(BotConversation.upn == key).first()
    return row if row is not None and row.active else None


def remember_conversation(session, activity: Dict, member: Dict) -> tuple:
    """Save where the bot can write to this person. Returns (row, new) where new = first install or re-install."""
    from database.agent_store import BotConversation
    email = (member.get("email") or member.get("userPrincipalName") or "").strip().lower()
    if not email:
        raise ValueError("Teams did not give the person's email")
    upn = (member.get("userPrincipalName") or "").strip().lower()
    row = session.query(BotConversation).filter(BotConversation.email == email).first()
    new = row is None or not row.active
    if row is None:
        row = BotConversation(email=email, installed_at=_utc())
        session.add(row)
    elif not row.active:
        row.installed_at = _utc()
    row.upn = upn or None
    row.name = member.get("name") or (activity.get("from") or {}).get("name") or row.name
    row.aad_object_id = member.get("aadObjectId") or (activity.get("from") or {}).get("aadObjectId")
    row.teams_user_id = member.get("id") or (activity.get("from") or {}).get("id")
    row.conversation_id = activity["conversation"]["id"]
    row.service_url = activity["serviceUrl"]
    row.tenant_id = activity_tenant(activity)
    row.active = True
    row.updated_at = _utc()
    session.commit()
    return row, new


def forget_conversation(session, conversation_id: str) -> Optional[str]:
    """The person removed the app: stop writing to them. Returns their email."""
    from database.agent_store import BotConversation
    row = session.query(BotConversation).filter(BotConversation.conversation_id == conversation_id).first()
    if row is None:
        return None
    row.active, row.updated_at = False, _utc()
    session.commit()
    return row.email


def conversation_by_id(session, conversation_id: str):
    from database.agent_store import BotConversation
    return session.query(BotConversation).filter(BotConversation.conversation_id == conversation_id,
                                                 BotConversation.active.is_(True)).first()


def save_message(session, message_id: str, email: str, incoming: bool, sender: str, text: str,
                 sent_at: datetime = None) -> bool:
    """Keep a chat message; False when it was already saved (Teams can deliver a message twice)."""
    from database.agent_store import BotMessage
    if session.query(BotMessage.id).filter(BotMessage.message_id == message_id).first():
        return False
    session.add(BotMessage(message_id=message_id[:64], email=email, incoming=incoming, sender=(sender or "")[:255],
                           text=text, sent_at=_utc(sent_at)))
    session.commit()
    return True


def parse_time(value: str) -> Optional[datetime]:
    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def installs(session) -> List:
    from database.agent_store import BotConversation
    return session.query(BotConversation).order_by(BotConversation.name).all()


# ------------------------------------------------------------ sending

class BotSender:
    """Sends 1:1 messages as the LST Ops app, to people who installed it."""

    sender_name = f"the {APP_NAME} Teams app"
    sender_id = BOT_SENDER_ID

    def __init__(self, session, connector: BotConnector = None):
        self.session = session
        self.connector = connector or BotConnector()
        self._suggested: Dict[str, List[Dict]] = {}     # conversation id -> quick-reply buttons (services/bot_menu)

    def has(self, email: str) -> bool:
        return find_conversation(self.session, email) is not None

    def suggest(self, recipient_email: str, actions: List[Dict]) -> None:
        """Quick-reply buttons for the messages this sender sends to the person from now on (Teams shows the
        last message's, above the message box)."""
        conv = find_conversation(self.session, recipient_email)
        if conv is not None:
            if actions:
                self._suggested[conv.conversation_id] = list(actions)
            else:
                self._suggested.pop(conv.conversation_id, None)

    def _with_suggestions(self, conv, activity: Dict) -> Dict:
        actions = self._suggested.get(conv.conversation_id)
        if actions:
            activity["suggestedActions"] = {"to": [conv.teams_user_id] if conv.teams_user_id else [],
                                            "actions": actions}
        return activity

    def send(self, recipient_email: str, html_text: str) -> SendResult:
        from services import audit
        result = self._send(recipient_email, html_text)
        audit.record("teams_message", target=recipient_email, params={"text": audit.plain(html_text), "via": "app"},
                     result=result.error or "sent", ok=result.ok)
        return result

    def _send(self, recipient_email: str, html_text: str) -> SendResult:
        conv = find_conversation(self.session, recipient_email)
        if conv is None:
            return SendResult(False, f"{recipient_email} has not installed the {APP_NAME} app in Teams")
        result = self.connector.send(conv.service_url, conv.conversation_id, self._with_suggestions(
            conv, {"type": "message", "textFormat": "xml", "text": html_text}))
        if result.ok:
            from services.audit import plain
            save_message(self.session, f"out:{uuid.uuid4().hex}", conv.email, False, APP_NAME,
                         plain(html_text, limit=4000))
        return result

    def send_card(self, recipient_email: str, card: Dict, fallback_html: str) -> SendResult:
        """An Adaptive Card; the fallback text is what the chat history keeps (and what notifications show)."""
        from services import audit
        from services.audit import plain
        from services.teams_cards import attachment
        conv = find_conversation(self.session, recipient_email)
        if conv is None:
            result = SendResult(False, f"{recipient_email} has not installed the {APP_NAME} app in Teams")
        else:
            result = self.connector.send(conv.service_url, conv.conversation_id, self._with_suggestions(
                conv, {"type": "message", "summary": plain(fallback_html, limit=200),
                       "attachments": [attachment(card)]}))
            if result.ok:
                save_message(self.session, f"out:{uuid.uuid4().hex}", conv.email, False, APP_NAME,
                             plain(fallback_html, limit=4000))
        audit.record("teams_message", target=recipient_email,
                     params={"text": audit.plain(fallback_html), "via": "app", "card": True},
                     result=result.error or "sent", ok=result.ok)
        return result

    def typing(self, recipient_email: str) -> None:
        conv = find_conversation(self.session, recipient_email)
        if conv is not None:
            self.connector.send(conv.service_url, conv.conversation_id, {"type": "typing"})


class RoutedSender:
    """TEAMS_SEND_VIA=auto / bot: the app for people who installed it; with auto, the signed-in account for the rest."""

    def __init__(self, session, fallback: bool = True, bot: BotSender = None, user_factory: Callable = None):
        self.session = session
        self.bot = bot or BotSender(session)
        self.fallback = fallback
        self._user_factory = user_factory
        self._user, self._user_error = None, ""
        self.sender_id = BOT_SENDER_ID

    def _user_sender(self):
        if self._user is None and not self._user_error:
            try:
                if self._user_factory is not None:
                    self._user = self._user_factory(self.session)
                else:
                    from services.teams_sender import TeamsSender
                    self._user = TeamsSender(self.session)
            except TeamsSignInError as exc:
                self._user_error = str(exc)
        return self._user

    @property
    def sender_name(self) -> str:
        if not self.fallback:
            return self.bot.sender_name
        from database.agent_store import TeamsSenderLogin
        login = self.session.get(TeamsSenderLogin, 1)
        rest = f"the Teams account of {login.display_name}" if login else "nobody (no teams-signin)"
        return f"{self.bot.sender_name} (people without it: {rest})"

    def suggest(self, recipient_email: str, actions: List[Dict]) -> None:
        self.bot.suggest(recipient_email, actions)

    def send_card(self, recipient_email: str, card: Dict, fallback_html: str) -> SendResult:
        """The card for people who installed the app; the text for the rest."""
        if self.bot.has(recipient_email):
            return self.bot.send_card(recipient_email, card, fallback_html)
        return self.send(recipient_email, fallback_html)

    def send(self, recipient_email: str, html_text: str) -> SendResult:
        if self.bot.has(recipient_email):
            return self.bot.send(recipient_email, html_text)
        if not self.fallback:
            return SendResult(False, f"{recipient_email} has not installed the {APP_NAME} app in Teams")
        user = self._user_sender()
        if user is None:
            return SendResult(False, f"{recipient_email} has not installed the {APP_NAME} app, and the signed-in "
                                     f"account cannot send ({self._user_error})")
        return user.send(recipient_email, html_text)


def make_sender(session, mode: str = None):
    """The Teams sender for reminders (see TEAMS_SEND_VIA). Raises TeamsSignInError like TeamsSender when no way
    to send is set up, so callers keep their email fallback."""
    mode = mode or send_mode()
    if mode == "user" or not bot_configured():
        if mode != "user":
            logger.warning(f"TEAMS_SEND_VIA={mode} but the {APP_NAME} app is not set up (BOT_APP_ID / "
                           "BOT_APP_PASSWORD); using the signed-in account.")
        from services.teams_sender import TeamsSender
        return TeamsSender(session)
    return RoutedSender(session, fallback=(mode == "auto"))


# ------------------------------------------------------------ the chat agent's view of the bot chat

class BotChat:
    """What ChatAllocationAgent needs from 'Teams' (open_chat / read_chat / send / sender_id), on bot_messages."""

    sender_id = BOT_SENDER_ID
    supports_cards = True              # the chat agent may answer with Adaptive Cards here

    def __init__(self, session, sender):
        self.session = session
        self.sender = sender
        self.sender_name = APP_NAME

    def open_chat(self, email: str) -> str:
        """The key of the person's messages: their stored email (the agent may know them by their UPN)."""
        conv = find_conversation(self.session, email)
        return conv.email if conv is not None else (email or "").strip().lower()

    def read_chat(self, chat_id: str, since: datetime):
        """Messages with this person since `since` (naive local office time), oldest first."""
        from database.agent_store import BotMessage
        from services.teams_chat_service import ChatMessage
        offset = timedelta(minutes=settings.teams_utc_offset_minutes)
        rows = (self.session.query(BotMessage).filter(BotMessage.email == chat_id, BotMessage.sent_at >= since - offset)
                .order_by(BotMessage.sent_at, BotMessage.id).all())
        return [ChatMessage(r.message_id, r.sent_at + offset, r.sender or "", r.text or "",
                            sender_id=("person:" + chat_id) if r.incoming else BOT_SENDER_ID) for r in rows]

    def send(self, to: str, html_text: str) -> SendResult:
        return self.sender.send(to, html_text)

    def suggest(self, to: str, actions: List[Dict]) -> None:
        if hasattr(self.sender, "suggest"):
            self.sender.suggest(to, actions)

    def send_card(self, to: str, card: Dict, fallback_html: str) -> SendResult:
        if hasattr(self.sender, "send_card"):
            return self.sender.send_card(to, card, fallback_html)
        return self.sender.send(to, fallback_html)


def welcome_html(name: str, can_post_plans: bool) -> str:
    first = html.escape((name or "").split(" ")[0] or "there")
    text = (f"<p>Hi {first}, I am <b>{APP_NAME}</b>, the operations agent of LST. Reminders about your day plan, "
            "timesheets and approvals will come to this chat.</p>")
    if can_post_plans:
        text += ("<p>You can post your day plan here, one line per task: <b>Project - Task - Hours</b>. I will show "
                 "what I read and save it in TaskSprint after you reply <b>yes</b>. Send <b>my tasks</b> for your "
                 "exact project and task names, or ask me about your hours.</p>")
    return text


NOT_ENABLED_HTML = ("<p>Thanks for your message. Answering in this chat is not switched on for you yet; "
                    "reminders will still come here. Please ask the operations team if you need it.</p>")
NOT_FOUND_HTML = ("<p>I could not find you as an active person in TaskSprint, so I cannot answer yet. "
                  "Please ask the operations team.</p>")
DAY_OFF_HTML = ("<p>Today is a weekend or company holiday, so I am not saving plans or answering today. "
                "Please send it again on the next working day.</p>")


def sender_label(sender) -> str:
    """'the Teams account of Varad X' for the signed-in account, else the app's own description."""
    from services.teams_sender import TeamsSender
    return f"the Teams account of {sender.sender_name}" if isinstance(sender, TeamsSender) else sender.sender_name
