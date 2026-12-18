"""
Watchdog for the long-running services (chat, bot): if one piece of work hangs, the process exits and docker
(restart: unless-stopped) starts it again with fresh connections.

Why: when agent-db is replaced (docker compose build / up), connections in the pool can point at the old
container; a call on them may wait a very long time. The engine has connect / TCP timeouts (database/agent_store.py),
this is the second line: a round or message that takes longer than the limit means something is stuck.

    dog = Watchdog("chat round", limit=900)
    with dog.busy():
        work()

WATCHDOG=off turns the exit off (it only logs then); WATCHDOG_SECONDS changes the default limit (900 s).
"""

import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 900


def default_limit() -> int:
    try:
        return max(60, int(os.getenv("WATCHDOG_SECONDS") or DEFAULT_LIMIT))
    except ValueError:
        return DEFAULT_LIMIT


def enabled() -> bool:
    return (os.getenv("WATCHDOG") or "on").strip().lower() not in ("off", "0", "false", "no")


class Watchdog:
    """Counts the pieces of work in progress; exits the process if any one runs longer than `limit` seconds."""

    def __init__(self, name: str, limit: Optional[int] = None, exit_fn: Callable[[int], None] = None,
                 clock: Callable[[], float] = time.monotonic, check_every: float = 15.0):
        self.name = name
        self.limit = limit or default_limit()
        self.exit_fn = exit_fn or os._exit
        self.clock = clock
        self.check_every = check_every
        self._lock = threading.Lock()
        self._started = {}            # token -> start time
        self._next = 0
        self._thread = None

    @contextmanager
    def busy(self, what: str = ""):
        with self._lock:
            self._next += 1
            token = self._next
            self._started[token] = (self.clock(), what)
        self._ensure_thread()
        try:
            yield
        finally:
            with self._lock:
                self._started.pop(token, None)

    def stuck(self) -> Optional[str]:
        """What has been running longer than the limit (None when nothing)."""
        now = self.clock()
        with self._lock:
            for started, what in self._started.values():
                if now - started > self.limit:
                    return f"{self.name}{' (' + what + ')' if what else ''} running {int(now - started)} s"
        return None

    def check(self) -> bool:
        """True (and the process exits, unless WATCHDOG=off) when something is stuck."""
        why = self.stuck()
        if why is None:
            return False
        if not enabled():
            logger.error(f"Watchdog: {why}; WATCHDOG=off, not restarting.")
            return True
        logger.critical(f"Watchdog: {why} (limit {self.limit} s); exiting so docker starts the service again.")
        for h in logging.getLogger().handlers:
            try:
                h.flush()
            except Exception:
                pass
        self.exit_fn(1)
        return True

    def _ensure_thread(self):
        if self._thread is not None:
            return
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._loop, name=f"watchdog-{self.name}", daemon=True)
            self._thread.start()

    def _loop(self):
        while True:
            time.sleep(self.check_every)
            try:
                self.check()
            except Exception:
                logger.exception("Watchdog check failed")
