"""
A short-lived cache for the PM assistant's TaskSprint reads (services/pm_assistant.py).

A PM's follow-up questions ("and last week?", "only Protecta") often run the same SELECT again within a minute.
CachingSession wraps a TaskSprint session: a SELECT with the same SQL and parameters within LOOKUP_CACHE_SECONDS
(default 120; 0 = off) returns the rows read before instead of asking MySQL again. The cache holds the raw rows,
before the assistant limits them to what the asker may see, so it never widens anyone's access.

Any TaskSprint change the agent makes (services/tasksprint_api.py: everything but GET) clears it, so the agent's own
changes show at once; a change someone makes in TaskSprint itself shows within LOOKUP_CACHE_SECONDS.
"""

import os
import threading
import time
from typing import Dict, Tuple

MAX_ENTRIES = 200
MAX_ROWS = 50000                    # bigger results are not kept
_lock = threading.Lock()
_cache: Dict[tuple, Tuple[float, list]] = {}
stats = {"hits": 0, "misses": 0}


def ttl() -> float:
    try:
        return max(float(os.getenv("LOOKUP_CACHE_SECONDS", "120")), 0.0)
    except ValueError:
        return 120.0


def clear() -> None:
    with _lock:
        _cache.clear()


def _freeze(value):
    if isinstance(value, dict):
        return tuple(sorted((k, _freeze(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple, set)):
        return tuple(_freeze(v) for v in value)
    return value if isinstance(value, (str, int, float, bool, type(None))) else repr(value)


class CachedResult:
    """Enough of a SQLAlchemy result for the repositories: fetchall / fetchone / first / scalar / all."""

    def __init__(self, rows: list):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    all = fetchall

    def fetchone(self):
        return self._rows[0] if self._rows else None

    first = fetchone

    def scalar(self):
        return self._rows[0][0] if self._rows else None

    def __iter__(self):
        return iter(list(self._rows))


class CachingSession:
    """A session whose SELECTs are cached for ttl() seconds; everything else goes to the real session."""

    def __init__(self, session, now=time.monotonic):
        self._session, self._now = session, now

    def _run(self, statement, params, args, kw):
        if params is None and not args and not kw:
            return self._session.execute(statement)
        return self._session.execute(statement, params, *args, **kw)

    def execute(self, statement, params=None, *args, **kw):
        sql = str(statement)
        seconds = ttl()
        if seconds <= 0 or args or kw or not sql.lstrip().upper().startswith(("SELECT", "WITH")):
            return self._run(statement, params, args, kw)
        key = (sql, _freeze(params or {}))
        now = self._now()
        with _lock:
            hit = _cache.get(key)
            if hit is not None and now - hit[0] < seconds:
                stats["hits"] += 1
                return CachedResult(hit[1])
        rows = self._run(statement, params, (), {}).fetchall()
        with _lock:
            stats["misses"] += 1
            if len(rows) <= MAX_ROWS:
                if len(_cache) >= MAX_ENTRIES:                     # drop the oldest
                    del _cache[min(_cache, key=lambda k: _cache[k][0])]
                _cache[key] = (now, rows)
        return CachedResult(rows)

    def __getattr__(self, name):
        return getattr(self._session, name)


def caching(session):
    return CachingSession(session)
