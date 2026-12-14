"""Messages the Agent chat probably misunderstood, for the weekly ops summary (ops-status).

A message counts when
  - no_help:  the agent answered that it could not help ("I could not find", "Tell me who ...", "Did you mean"),
  - repeated: the same person sent a similar message again within REPEAT_MINUTES (the first answer did not land),
  - error:    handling it failed (the person got the "something went wrong" reply).
Each one is a candidate for the test set (data/evals/chat_cases.json, scripts/eval_chat.py): add it with the right
action, fix, and rerun the set.
"""
import difflib
import re
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional

REPEAT_MINUTES = 5
REPEAT_SIMILARITY = 0.6
MAX_ITEMS = 40

NO_HELP = re.compile(
    r"could not find|couldn't find|could not read|could not tell|i can'?t see|i cannot see|i do not know|"
    r"i don'?t know|not sure what|did not understand|didn'?t understand|no open request|did you mean|"
    r"tell me (?:who|what|the project|which)|which projects\?|something went wrong|i can only|"
    r"is not something i can", re.IGNORECASE)
# short replies that are often sent twice on purpose (not a sign of a misread)
SHORT = {"yes", "no", "ok", "okay", "y", "n", "cancel", "undo", "thanks", "thank you", "hi", "hello", "done", "add",
         "(card button)"}


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", _plain(text).lower())


def find(rows: List, names: Optional[Dict[int, str]] = None) -> List[Dict]:
    """rows: ChatAllocationMessage-like objects (user_id, text, reply, status, sent_at / processed_at).
    One item per misread message, newest first."""
    names = names or {}
    out: Dict[str, Dict] = {}
    by_user: Dict[int, List] = {}
    for r in rows:
        if not (r.text or "").strip():
            continue                    # stored before the text was kept
        by_user.setdefault(r.user_id, []).append(r)
    for user_id, mine in by_user.items():
        mine.sort(key=lambda r: (r.sent_at or r.processed_at))
        for i, r in enumerate(mine):
            reply = _plain(r.reply)
            why = None
            if r.status == "error":
                why = "error"
            elif NO_HELP.search(reply):
                why = "no_help"
            if why is None and i + 1 < len(mine):
                nxt = mine[i + 1]
                a, b = _key(r.text), _key(nxt.text)
                when_a, when_b = (r.sent_at or r.processed_at), (nxt.sent_at or nxt.processed_at)
                refinement = b.startswith(a) or a.startswith(b)    # "hours of mayur" -> "... last week"
                if a and a not in SHORT and b not in SHORT and not refinement and when_a and when_b and \
                        timedelta(0) <= when_b - when_a <= timedelta(minutes=REPEAT_MINUTES) and \
                        difflib.SequenceMatcher(None, a, b).ratio() >= REPEAT_SIMILARITY:
                    why = "repeated"
            if why is None:
                continue
            out[r.message_id] = {"when": r.sent_at or r.processed_at, "who": names.get(user_id, f"user {user_id}"),
                                 "text": _plain(r.text)[:300], "reply": reply[:300], "why": why}
    items = sorted(out.values(), key=lambda x: x["when"] or datetime.min, reverse=True)
    return items[:MAX_ITEMS]


def collect(since: datetime, session_factory: Callable, names_factory: Optional[Callable] = None) -> List[Dict]:
    """The misread messages since `since` from agent-db (names from TaskSprint when it can be read)."""
    from database.agent_store import ChatAllocationMessage
    session = session_factory()
    try:
        rows = session.query(ChatAllocationMessage).filter(ChatAllocationMessage.processed_at >= since).all()
    finally:
        session.close()
    names = {}
    if names_factory is not None:
        try:
            names = names_factory() or {}
        except Exception:
            names = {}
    return find(rows, names)


def tasksprint_names() -> Dict[int, str]:
    from database.connection import get_db_session
    from database.repositories.user_repo import UserRepository
    session = next(get_db_session())
    try:
        return {u.id: u.name for u in UserRepository(session).get_active_users()}
    finally:
        session.close()


WHY = {"no_help": "agent could not help", "repeated": "asked again", "error": "failed"}
