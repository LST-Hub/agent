"""
Audit log in the agent-db (table audit_log): who asked the agent for what, and what the agent did.

Recorded:
  - every LST Ops connector call (who, tool, arguments, result or error)
  - every PM / management question in the Agent chat (question, lookups used, answer)
  - every TaskSprint write (allocations through the API)
  - every Teams message and email the agent sends

Who did it comes from acting_as(): the command (agent:<command>), the connector user's email or the person
whose chat message is being handled. record() never raises: an audit problem must not stop the real work.
AUDIT_LOG=off turns it off (the tests do this).
"""

import contextvars
import json
import logging
import os
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from config.settings import settings

logger = logging.getLogger(__name__)

ACTOR: contextvars.ContextVar[str] = contextvars.ContextVar("audit_actor", default="agent")
CHANNEL: contextvars.ContextVar[str] = contextvars.ContextVar("audit_channel", default="agent")
MAX_TEXT = 1000
_warned = False


def enabled() -> bool:
    return (os.getenv("AUDIT_LOG", "on").strip().lower() not in ("off", "0", "false", "no")
            and bool(settings.agent_database_url))


@contextmanager
def acting_as(actor: str, channel: str):
    """Everything recorded inside is attributed to actor (an email or agent:<command>)."""
    a, c = ACTOR.set(actor or "unknown"), CHANNEL.set(channel)
    try:
        yield
    finally:
        ACTOR.reset(a)
        CHANNEL.reset(c)


def set_actor(actor: str, channel: str = "agent") -> None:
    """For the whole run (main.py)."""
    ACTOR.set(actor)
    CHANNEL.set(channel)


def plain(html_text: str, limit: int = 300) -> str:
    """HTML message -> short plain text for the log."""
    import html
    text = re.sub(r"<br\s*/?>|</p>|</li>", " ", html_text or "")
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _json(value) -> str:
    def default(o):
        if isinstance(o, (date, datetime)):
            return o.isoformat()
        return str(o)
    try:
        return json.dumps(value, default=default, ensure_ascii=False)[:MAX_TEXT * 4]
    except Exception:
        return str(value)[:MAX_TEXT]


def record(action: str, target: str = "", params: Optional[Dict] = None, result="", ok: bool = True,
           actor: Optional[str] = None, channel: Optional[str] = None, session_factory=None) -> None:
    global _warned
    if session_factory is None and not enabled():
        return
    try:
        from database.agent_store import AuditLog
        if session_factory is None:
            from database.agent_store import get_agent_session as session_factory
        session = session_factory()
        try:
            session.add(AuditLog(actor=(actor or ACTOR.get())[:255], channel=(channel or CHANNEL.get())[:32],
                                 action=action[:64], target=str(target or "")[:MAX_TEXT],
                                 params=_json(params) if params else None,
                                 result=(result if isinstance(result, str) else _json(result))[:MAX_TEXT],
                                 ok=bool(ok)))
            session.commit()
        finally:
            session.close()
    except Exception as exc:
        if not _warned:
            logger.warning(f"Audit log not written ({action}): {exc}")
            _warned = True


def summary(result) -> str:
    """A short description of a tool result: counts, not the data itself."""
    if isinstance(result, dict):
        parts = []
        for k, v in result.items():
            if isinstance(v, (list, dict)):
                parts.append(f"{k}: {len(v)}")
            elif isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) < 60):
                parts.append(f"{k}: {v}")
        return ", ".join(parts)[:MAX_TEXT]
    return str(result)[:MAX_TEXT]


def search(start: date, end: date, who: str = None, action: str = None, limit: int = 200,
           session_factory=None) -> List[Dict]:
    """Audit rows between two dates (UTC), newest first; who / action match part of the text."""
    from database.agent_store import AuditLog
    if session_factory is None:
        from database.agent_store import get_agent_session as session_factory
    session = session_factory()
    try:
        q = session.query(AuditLog).filter(AuditLog.at >= datetime.combine(start, datetime.min.time()),
                                           AuditLog.at < datetime.combine(end + timedelta(days=1), datetime.min.time()))
        if who:
            q = q.filter((AuditLog.actor.ilike(f"%{who}%")) | (AuditLog.target.ilike(f"%{who}%")))
        if action:
            q = q.filter(AuditLog.action.ilike(f"%{action}%"))
        rows = q.order_by(AuditLog.at.desc()).limit(limit).all()
        return [{"at": r.at.isoformat(timespec="seconds"), "actor": r.actor, "channel": r.channel,
                 "action": r.action, "target": r.target or "", "params": r.params or "",
                 "result": r.result or "", "ok": r.ok} for r in rows]
    finally:
        session.close()
