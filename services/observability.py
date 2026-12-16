"""
Observability for the agent (agent-db): what each AI call cost and how long it took, every command run, failure
alerts and missed scheduled jobs.

  - ai_usage:   one row per OpenAI call: feature (pm_assistant, chat_reply, ...), model, tokens, estimated cost in
                USD, milliseconds, ok / error, and who it was for (audit.ACTOR).
  - job_runs:   one row per `python main.py <command>` run: start, seconds, ok / error.
  - ops_alerts: when an alert was last sent per key, so one problem sends one message (ALERT_EVERY_HOURS).

Alerts go to OPS_ALERT_TO (emails; empty = no alerts): a Teams message (the LST Ops app when they installed it,
else the signed-in account), and email when Teams cannot send. Sent when a command fails, when the chat or bot
service keeps failing, and when a scheduled job has not run (`ops-status --check`, hourly from cron).

Like the audit log, nothing here ever raises: observability must not stop the real work. OBSERVABILITY=off turns
it off (the tests do this). Costs are estimates from PRICES (USD per 1M tokens); check them against the OpenAI bill.
"""

import logging
import os
import socket
import time
import traceback
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from config.settings import settings

logger = logging.getLogger(__name__)

# USD per 1M tokens: (input, cached input, output). Longest matching prefix wins ("gpt-4.1-mini-2025-04-14").
PRICES = {
    "gpt-5.5": (5.00, 0.50, 30.00),
    "gpt-5.4-mini": (0.75, 0.075, 4.50),
    "gpt-4.1": (2.00, 0.50, 8.00),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4.1-nano": (0.10, 0.025, 0.40),
    "gpt-4o": (2.50, 1.25, 10.00),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
    "text-embedding-3-small": (0.02, 0.02, 0.0),
    "text-embedding-3-large": (0.13, 0.13, 0.0),
}
ALERT_EVERY_HOURS = 6
GRACE_MINUTES = 60                     # a scheduled job counts as missed this long after its time

# What cron runs (UTC, from the ops-deploy skill): command -> (weekdays 0=Mon, "HH:MM"). Only commands that have
# run at least once are checked, so a job that is not set up on this server is never reported as missed.
SCHEDULE = {
    "daily": ((0, 1, 2, 3, 4), "04:30"),
    "teams-plan-check": ((0, 1, 2, 3, 4), "05:30"),
    "daily-ops": ((0, 1, 2, 3, 4), "06:00"),
    "project-health": ((0, 1, 2, 3, 4), "06:05"),
    "followups": ((0, 1, 2, 3, 4), "06:30"),
    "forecast": ((0, 1, 2, 3, 4), "06:35"),
    "chat-timesheets": ((0, 1, 2, 3, 4), "12:30"),
    "description-reminders": ((0, 1, 2, 3, 4), "13:30"),
    "approval-reminders": ((0,), "05:15"),
    "management-report": ((0,), "04:00"),
    "weekly-status": ((4,), "13:00"),
    "rag-index": ((0, 1, 2, 3, 4, 5, 6), "21:00"),
}
_warned = False


def enabled() -> bool:
    return (os.getenv("OBSERVABILITY", "on").strip().lower() not in ("off", "0", "false", "no")
            and bool(settings.agent_database_url))


def _session_factory(session_factory=None):
    if session_factory is not None:
        return session_factory
    from database.agent_store import get_agent_session
    return get_agent_session


def _save(row, session_factory=None) -> None:
    global _warned
    if session_factory is None and not enabled():
        return
    try:
        session = _session_factory(session_factory)()
        try:
            session.add(row)
            session.commit()
        finally:
            session.close()
    except Exception as exc:
        if not _warned:
            logger.warning(f"Observability not written: {exc}")
            _warned = True


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ------------------------------------------------------------------ AI calls

def price(model: str) -> Optional[tuple]:
    model = (model or "").lower()
    best = max((k for k in PRICES if model.startswith(k)), key=len, default=None)
    return PRICES.get(best) if best else None


def cost(model: str, prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> Optional[float]:
    p = price(model)
    if p is None:
        return None
    fresh = max(prompt_tokens - cached_tokens, 0)
    return round((fresh * p[0] + cached_tokens * p[1] + completion_tokens * p[2]) / 1_000_000, 6)


def _usage(response) -> tuple:
    u = getattr(response, "usage", None)
    if u is None:
        return 0, 0, 0
    details = getattr(u, "prompt_tokens_details", None)
    cached = getattr(details, "cached_tokens", 0) if details is not None else 0
    def num(v):
        return v if isinstance(v, int) else 0
    return num(getattr(u, "prompt_tokens", 0)), num(cached), num(getattr(u, "completion_tokens", 0))


def record_ai(feature: str, model: str, prompt_tokens: int = 0, cached_tokens: int = 0, completion_tokens: int = 0,
              ms: int = 0, ok: bool = True, error: str = "", session_factory=None) -> None:
    if session_factory is None and not enabled():
        return
    from database.agent_store import AiUsage
    from services.audit import ACTOR
    _save(AiUsage(feature=feature[:64], model=(model or "")[:64], actor=ACTOR.get()[:255],
                  prompt_tokens=prompt_tokens, cached_tokens=cached_tokens, completion_tokens=completion_tokens,
                  cost_usd=cost(model, prompt_tokens, cached_tokens, completion_tokens), ms=int(ms), ok=ok,
                  error=(error or "")[:500] or None), session_factory)


class _Completions:
    def __init__(self, inner, feature: str, record: Callable):
        self._inner, self._feature, self._record = inner, feature, record

    def create(self, **kw):
        """One call, recorded; on a rate limit, timeout or server error one more try with the fallback model
        (services/ai_router.py), recorded too."""
        from services import ai_router
        try:
            return self._once(**kw)
        except Exception as exc:
            other = ai_router.fallback_for(kw.get("model", "")) if ai_router.retryable(exc) else None
            if not other:
                raise
            logger.warning(f"OpenAI {kw.get('model')} failed ({type(exc).__name__}); trying {other}")
            return self._once(**{**kw, "model": other})

    def _once(self, **kw):
        from services import ai_router, guardrails
        guardrails.check_budget(self._feature)    # OPENAI_DAILY_BUDGET_USD
        kw, findings = guardrails.guard_request(kw, self._feature)    # private data, injection, safety rule
        guardrails.report(self._feature, findings)
        kw = ai_router.adapt(kw)                  # GPT-5 settings (services/ai_router.py)
        started = time.monotonic()
        try:
            try:
                response = self._inner.create(**kw)
            except Exception as exc:              # one unsupported setting: once more without it
                relaxed = ai_router.relax(kw, exc)
                if relaxed is None:
                    raise
                logger.warning(f"OpenAI {kw.get('model')} refused a setting; trying without it: {str(exc)[:160]}")
                response = self._inner.create(**relaxed)
        except Exception as exc:
            self._record(self._feature, kw.get("model", ""), ms=(time.monotonic() - started) * 1000, ok=False,
                         error=f"{type(exc).__name__}: {exc}")
            raise
        prompt, cached, completion = _usage(response)
        self._record(self._feature, getattr(response, "model", None) or kw.get("model", ""), prompt, cached,
                     completion, ms=(time.monotonic() - started) * 1000)
        return response


class _Chat:
    def __init__(self, inner, feature, record):
        self.completions = _Completions(inner.completions, feature, record)


class TrackedClient:
    """An OpenAI client whose chat.completions.create calls are recorded in ai_usage; everything else passes on."""

    def __init__(self, client, feature: str, record: Callable = None):
        self._client, self._feature = client, feature
        self.chat = _Chat(client.chat, feature, record or record_ai)

    def __getattr__(self, name):
        return getattr(self._client, name)


def tracked(client, feature: str):
    """Wrap an OpenAI client (None stays None; an already tracked client is not wrapped twice)."""
    if client is None or isinstance(client, TrackedClient) or not hasattr(client, "chat"):
        return client
    return TrackedClient(client, feature)


# ------------------------------------------------------------------ alerts

def alert_recipients() -> List[str]:
    return [e.strip() for e in (os.getenv("OPS_ALERT_TO") or "").split(",") if e.strip()]


def _due(key: str, session, hours: float) -> bool:
    """True (and remembered) when this alert was not sent in the last `hours`."""
    from database.agent_store import OpsAlert
    row = session.query(OpsAlert).filter_by(key=key[:128]).first()
    now = _utcnow()
    if row is not None and row.last_at and now - row.last_at < timedelta(hours=hours):
        row.count = (row.count or 0) + 1
        session.commit()
        return False
    if row is None:
        session.add(OpsAlert(key=key[:128], last_at=now, count=1))
    else:
        row.last_at, row.count = now, 1
    session.commit()
    return True


def _send_alert(to: List[str], title: str, html_body: str, session) -> None:
    sent_teams = set()
    try:
        from services.teams_bot import make_sender
        sender = make_sender(session)
        for email in to:
            try:
                if sender.send(email, f"<p><b>⚠️ {title}</b></p>{html_body}").ok:
                    sent_teams.add(email)
            except Exception:
                pass
    except Exception:
        pass                                  # no Teams set up: email below
    rest = [e for e in to if e not in sent_teams]
    from services.teams_bot import email_fallback
    if rest and not email_fallback():
        logger.warning(f"Alert '{title}' not delivered in Teams to {', '.join(rest)} (EMAIL_FALLBACK off).")
        rest = []
    if rest:
        from services.email_service import EmailService
        EmailService().send_alert(to_email=rest, subject=f"LST Ops agent: {title}",
                                  body=f"<p><b>{title}</b></p>{html_body}", is_html=True)


def alert(key: str, title: str, detail: str = "", hours: float = ALERT_EVERY_HOURS, session_factory=None,
          send: Callable = None) -> bool:
    """Tell OPS_ALERT_TO about a problem, at most once per `hours` per key. Returns True when sent."""
    import html
    to = alert_recipients()
    if not to or (session_factory is None and not enabled()):
        logger.warning(f"Alert (not sent: {'no OPS_ALERT_TO' if not to else 'off'}): {title} {detail[:300]}")
        return False
    try:
        session = _session_factory(session_factory)()
        try:
            if not _due(key, session, hours):
                return False
            body = (f"<p>{html.escape(detail[:1500]).replace(chr(10), '<br>')}</p>" if detail else "")
            body += (f"<p><i>{html.escape(socket.gethostname())}, {_utcnow():%d %b %H:%M} UTC. Same problem again: "
                     f"no new message for {hours:g} h. Details: ops-status, or the logs.</i></p>")
            (send or _send_alert)(to, title, body, session)
            from services import audit
            audit.record("ops_alert", target=", ".join(to), params={"key": key}, result=title)
            return True
        finally:
            session.close()
    except Exception as exc:
        logger.warning(f"Alert not sent ({title}): {exc}")
        return False


# ------------------------------------------------------------------ command runs

def start_job(command: str, args: str = "", session_factory=None) -> Dict:
    return {"command": command, "args": args, "started": _utcnow(), "mono": time.monotonic(),
            "session_factory": session_factory}


def end_job(run: Dict, exc: BaseException = None) -> None:
    """Save the run in job_runs; a failure also sends an alert (once per ALERT_EVERY_HOURS per command)."""
    error = f"{type(exc).__name__}: {exc}" if exc is not None else ""
    _finish(run["command"], run["args"], run["started"], run["mono"], exc is None, error, run["session_factory"])
    if exc is not None and not isinstance(exc, KeyboardInterrupt):
        trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__, limit=6))[-1200:]
        alert(f"job:{run['command']}", f"{run['command']} failed", f"{error}\n\n{trace}",
              session_factory=run["session_factory"])


@contextmanager
def job(command: str, args: str = "", session_factory=None):
    """Around one command run: saved in job_runs; a failure also sends an alert."""
    run = start_job(command, args, session_factory)
    try:
        yield
    except Exception as exc:
        end_job(run, exc)
        raise
    end_job(run)


def _finish(command, args, started, mono, ok, error, session_factory):
    from database.agent_store import JobRun
    if session_factory is None and not enabled():
        return
    _save(JobRun(command=command[:64], args=(args or "")[:255] or None, started_at=started,
                 seconds=round(time.monotonic() - mono, 1), ok=ok, error=(error or "")[:1000] or None,
                 host=socket.gethostname()[:64]), session_factory)


class FailureCounter:
    """For the long-running services: alert after `limit` failures in a row (one success resets it)."""

    def __init__(self, key: str, title: str, limit: int = 3, alert_fn: Callable = None):
        self.key, self.title, self.limit, self.failures = key, title, limit, 0
        self._alert = alert_fn or alert

    def ok(self) -> None:
        self.failures = 0

    def failed(self, exc: BaseException = None) -> None:
        self.failures += 1
        if self.failures >= self.limit:
            detail = f"{self.failures} failures in a row."
            if exc is not None:
                detail += f"\n{type(exc).__name__}: {exc}"
            self._alert(self.key, self.title, detail)


# ------------------------------------------------------------------ status, missed jobs

def last_due(days, hhmm: str, now: datetime) -> Optional[datetime]:
    """The latest scheduled time (UTC) that is at least GRACE_MINUTES before now, within the last 8 days."""
    h, m = (int(x) for x in hhmm.split(":"))
    for back in range(0, 9):
        d = (now - timedelta(days=back)).date()
        at = datetime(d.year, d.month, d.day, h, m)
        if d.weekday() in days and at <= now - timedelta(minutes=GRACE_MINUTES):
            return at
    return None


def missed_jobs(now: datetime, last_ok: Dict[str, datetime], seen: set, is_holiday: Callable = None) -> List[Dict]:
    """Scheduled commands whose latest run time passed without a successful run (only commands seen before)."""
    out = []
    for command, (days, hhmm) in SCHEDULE.items():
        if command not in seen:
            continue
        due = last_due(days, hhmm, now)
        if due is None or (is_holiday and is_holiday(due.date())):
            continue
        last = last_ok.get(command)
        if last is None or last < due - timedelta(minutes=5):
            out.append({"command": command, "due": due, "last_ok": last})
    return out


def collect(days: int = 7, now: datetime = None, session_factory=None) -> Dict:
    """Numbers for ops-status: job runs, AI usage, missed jobs."""
    from sqlalchemy import func
    from database.agent_store import AiUsage, JobRun
    now = now or _utcnow()
    since = now - timedelta(days=days)
    session = _session_factory(session_factory)()
    try:
        runs = session.query(JobRun).filter(JobRun.started_at >= since).order_by(JobRun.started_at).all()
        last_ok = dict(session.query(JobRun.command, func.max(JobRun.started_at)).filter(JobRun.ok.is_(True))
                       .group_by(JobRun.command).all())
        seen = {c for (c,) in session.query(JobRun.command).distinct().all()}
        usage = session.query(AiUsage).filter(AiUsage.at >= since).all()
    finally:
        session.close()
    jobs: Dict[str, Dict] = {}
    for r in runs:
        j = jobs.setdefault(r.command, {"command": r.command, "runs": 0, "failed": 0, "seconds": 0.0,
                                        "last": None, "last_ok": None, "last_error": ""})
        j["runs"] += 1
        j["seconds"] += r.seconds or 0
        j["last"] = r.started_at
        if r.ok:
            j["last_ok"] = r.started_at
        else:
            j["failed"] += 1
            j["last_error"] = r.error or ""
    by_feature: Dict[str, Dict] = {}
    by_day: Dict[date, float] = {}
    by_actor: Dict[str, float] = {}
    total = {"calls": 0, "errors": 0, "tokens": 0, "cost": 0.0, "unpriced": 0}
    for u in usage:
        f = by_feature.setdefault(u.feature, {"feature": u.feature, "models": set(), "calls": 0, "errors": 0,
                                              "prompt": 0, "cached": 0, "completion": 0, "cost": 0.0, "ms": 0})
        f["models"].add(u.model)
        f["calls"] += 1
        f["errors"] += 0 if u.ok else 1
        f["prompt"] += u.prompt_tokens or 0
        f["cached"] += u.cached_tokens or 0
        f["completion"] += u.completion_tokens or 0
        f["cost"] += u.cost_usd or 0
        f["ms"] += u.ms or 0
        by_day[u.at.date()] = by_day.get(u.at.date(), 0) + (u.cost_usd or 0)
        by_actor[u.actor] = by_actor.get(u.actor, 0) + (u.cost_usd or 0)
        total["calls"] += 1
        total["errors"] += 0 if u.ok else 1
        total["tokens"] += (u.prompt_tokens or 0) + (u.completion_tokens or 0)
        total["cost"] += u.cost_usd or 0
        total["unpriced"] += 1 if u.cost_usd is None and u.ok else 0
    from utils.date_utils import is_holiday
    try:
        from services import misreads
        misread = misreads.collect(since, _session_factory(session_factory),
                                   None if session_factory is not None else misreads.tasksprint_names)
    except Exception as exc:                         # never stops the summary
        logger.warning(f"Misunderstood messages not read: {exc}")
        misread = []
    return {"misread": misread, "since": since, "now": now, "days": days,
            "jobs": sorted(jobs.values(), key=lambda j: j["command"]),
            "features": sorted(by_feature.values(), key=lambda f: -f["cost"]), "by_day": sorted(by_day.items()),
            "by_actor": sorted(by_actor.items(), key=lambda a: -a[1])[:10], "total": total,
            "missed": missed_jobs(now, last_ok, seen, is_holiday)}


def _t(dt: Optional[datetime]) -> str:
    return f"{dt:%a %d %b %H:%M}" if dt else "–"


def status_text(s: Dict) -> str:
    lines = [f"LST Ops agent, last {s['days']} days (UTC)", "",
             "Scheduled jobs" + (f": {len(s['missed'])} MISSED" if s["missed"] else ": none missed")]
    for m in s["missed"]:
        lines.append(f"  MISSED  {m['command']}: due {_t(m['due'])}, last good run {_t(m['last_ok'])}")
    lines += ["", f"{'Command':24} {'Runs':>5} {'Failed':>6} {'Avg s':>7}  {'Last run':16}  Last error"]
    for j in s["jobs"]:
        avg = j["seconds"] / j["runs"] if j["runs"] else 0
        lines.append(f"{j['command'][:24]:24} {j['runs']:>5} {j['failed']:>6} {avg:>7.1f}  {_t(j['last']):16}  "
                     f"{j['last_error'][:60]}")
    t = s["total"]
    lines += ["", f"AI: {t['calls']} calls, {t['errors']} errors, {t['tokens']:,} tokens, "
                  f"about ${t['cost']:.2f}" + (f" ({t['unpriced']} calls with an unknown model price)"
                                               if t["unpriced"] else ""),
              f"{'Feature':22} {'Model':22} {'Calls':>6} {'Errors':>6} {'Tokens':>10} {'Cached':>8} {'Cost $':>8} "
              f"{'Avg ms':>7}"]
    for f in s["features"]:
        tokens = f["prompt"] + f["completion"]
        lines.append(f"{f['feature'][:22]:22} {', '.join(sorted(m for m in f['models'] if m))[:22]:22} "
                     f"{f['calls']:>6} {f['errors']:>6} {tokens:>10,} {f['cached']:>8,} {f['cost']:>8.2f} "
                     f"{(f['ms'] / f['calls'] if f['calls'] else 0):>7.0f}")
    if s["by_day"]:
        lines += ["", "AI cost per day: " + ", ".join(f"{d:%a %d} ${c:.2f}" for d, c in s["by_day"])]
    if s["by_actor"]:
        lines += ["AI cost by who asked: " + ", ".join(f"{a} ${c:.2f}" for a, c in s["by_actor"] if c)]
    from services.misreads import WHY
    misread = s.get("misread") or []
    lines += ["", f"Possibly misunderstood chat messages: {len(misread)}" +
              (" (add them to data/evals/chat_cases.json with the right action)" if misread else "")]
    for m in misread:
        lines.append(f"  {_t(m['when'])}  {m['who'][:20]:20} {WHY[m['why']]:22} {m['text'][:70]!r}")
        lines.append(f"  {'':40} agent: {m['reply'][:90]}")
    return "\n".join(lines)


def status_html(s: Dict) -> str:
    import html
    e = html.escape
    td = "padding:4px 8px;border-bottom:1px solid #ddd;font-size:13px"
    th = "padding:4px 8px;background:#1F3864;color:#fff;font-size:12px;text-align:left"

    def table(header, rows):
        return ('<table style="border-collapse:collapse;margin:6px 0">' + "<tr>" +
                "".join(f'<th style="{th}">{e(h)}</th>' for h in header) + "</tr>" +
                "".join("<tr>" + "".join(f'<td style="{td}">{e(str(c))}</td>' for c in r) + "</tr>" for r in rows)
                + "</table>")

    t = s["total"]
    parts = [f"<p><b>LST Ops agent: the last {s['days']} days</b> (times in UTC)</p>",
             f"<p><b>AI cost: about ${t['cost']:.2f}</b> for {t['calls']} calls ({t['errors']} errors, "
             f"{t['tokens']:,} tokens). Estimated from list prices; the OpenAI bill is the real number.</p>"]
    if s["missed"]:
        parts.append("<p><b>⚠️ Missed scheduled jobs</b></p>" + table(
            ["Command", "Was due", "Last good run"], [[m["command"], _t(m["due"]), _t(m["last_ok"])]
                                                       for m in s["missed"]]))
    failed = [j for j in s["jobs"] if j["failed"]]
    parts.append(f"<p><b>Jobs</b>: {sum(j['runs'] for j in s['jobs'])} runs, "
                 f"{sum(j['failed'] for j in s['jobs'])} failed.</p>")
    parts.append(table(["Command", "Runs", "Failed", "Avg seconds", "Last run", "Last error"],
                       [[j["command"], j["runs"], j["failed"], f"{j['seconds'] / max(j['runs'], 1):.1f}",
                         _t(j["last"]), j["last_error"][:120]] for j in (failed + [j for j in s["jobs"]
                                                                                 if not j["failed"]])]))
    parts.append("<p><b>AI by feature</b></p>" + table(
        ["Feature", "Model", "Calls", "Errors", "Tokens", "Cost $", "Avg ms"],
        [[f["feature"], ", ".join(sorted(m for m in f["models"] if m)), f["calls"], f["errors"],
          f"{f['prompt'] + f['completion']:,}", f"{f['cost']:.2f}", f"{f['ms'] / max(f['calls'], 1):.0f}"]
         for f in s["features"]]))
    if s["by_actor"]:
        parts.append("<p><b>AI cost by who asked</b></p>" + table(
            ["Who", "Cost $"], [[a, f"{c:.2f}"] for a, c in s["by_actor"] if c]))
    from services.misreads import WHY
    misread = s.get("misread") or []
    if misread:
        parts.append(f"<p><b>Possibly misunderstood chat messages ({len(misread)})</b>: the agent could not help, "
                     "the person asked again within a few minutes, or it failed. Add each one to the test set "
                     "(data/evals/chat_cases.json) with the right action, then fix.</p>" + table(
                         ["When (office time)", "Who", "Why", "Message", "Agent replied"],
                         [[_t(m["when"]), m["who"], WHY[m["why"]], m["text"][:200], m["reply"][:200]]
                          for m in misread]))
    else:
        parts.append("<p><b>Possibly misunderstood chat messages</b>: none this week.</p>")
    return "".join(parts)


def check(now: datetime = None, session_factory=None) -> List[Dict]:
    """ops-status --check (hourly cron): alert once per missed job and day."""
    s = collect(1, now, session_factory)
    for m in s["missed"]:
        alert(f"missed:{m['command']}:{m['due']:%Y-%m-%d}", f"{m['command']} did not run",
              f"It was due {_t(m['due'])} UTC; last good run {_t(m['last_ok'])}. Check the crontab and "
              f"/var/log/agent.log.", hours=24, session_factory=session_factory)
    return s["missed"]


def status_markdown(s: Dict) -> str:
    """The weekly summary for Teams (services/summaries.py: a card in the app, a message otherwise)."""
    from services.misreads import WHY
    from services.summaries import markdown_table
    t = s["total"]
    out = [f"Last {s['days']} days (UTC). **AI cost: about ${t['cost']:.2f}** for {t['calls']} calls "
           f"({t['errors']} errors, {t['tokens']:,} tokens)."]
    out.append(f"**Missed jobs: {len(s['missed'])}**" if s["missed"] else "**Missed jobs: none**")
    if s["missed"]:
        out.append(markdown_table(["Job", "Due", "Last good run"],
                                  [[m["command"], _t(m["due"]), _t(m["last_ok"])] for m in s["missed"]]))
    if s["jobs"]:
        out.append("**Jobs**")
        out.append(markdown_table(["Command", "Runs", "Failed", "Last run", "Last error"],
                                  [[j["command"], j["runs"], j["failed"], _t(j["last"]), j["last_error"][:80]]
                                   for j in s["jobs"]]))
    if s["features"]:
        out.append("**AI cost per feature**")
        out.append(markdown_table(["Feature", "Calls", "Errors", "Cost $"],
                                  [[f["feature"], f["calls"], f["errors"], f"{f['cost']:.2f}"] for f in s["features"]]))
    misread = s.get("misread") or []
    out.append(f"**Possibly misunderstood chat messages: {len(misread)}**")
    if misread:
        out.append(markdown_table(["When", "Who", "Why", "Message"],
                                  [[_t(m["when"]), m["who"], WHY[m["why"]], m["text"][:120]] for m in misread]))
    return "\n".join(out)


def send_status(days: int = 7, session_factory=None) -> bool:
    """ops-status --send: the weekly summary to OPS_ALERT_TO, in Teams by SUMMARY_VIA (email for the rest)."""
    to = alert_recipients()
    if not to:
        logger.warning("OPS_ALERT_TO is not set; the ops summary is not sent.")
        return False
    from services import summaries
    from services.email_service import EmailService
    s = collect(days, session_factory=session_factory)
    try:
        summaries.deliver(to, "LST Ops agent: weekly summary", status_markdown(s),
                          f"LST Ops agent: weekly summary (AI about ${s['total']['cost']:.2f})", status_html(s),
                          EmailService().send_alert)
        return True
    except RuntimeError as exc:
        logger.error(str(exc))
        return False
