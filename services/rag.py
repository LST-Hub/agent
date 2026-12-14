"""
RAG: search TaskSprint timesheet descriptions by meaning (agent-db table rag_chunks, pgvector).

Questions like "who worked on SSO?", "when did we do the NetSuite upgrade for Protecta?" or "what was delivered on
Flatirons in October?" are about WHAT was done, which hours and plain keyword lookups answer badly. Every timesheet
entry with a real description (15+ characters; not Idle or Leave) is embedded with OpenAI (RAG_EMBED_MODEL,
default text-embedding-3-small, RAG_DIMENSIONS 512) and kept in agent-db with its date, person, project and task.

  - rag-index (nightly from cron): entries of the last RAG_WINDOW_DAYS (60) are compared with the index: new and
    changed descriptions are embedded, deleted / rejected / emptied ones removed. --full does all history (the
    first run; about 60,000 entries, a few cents). TaskSprint is only read.
  - search(): the question is embedded and the most similar entries come back, limited in SQL to the projects
    and people the asker may see (the same rules as the PM assistant's other lookups), optionally to dates.
    Words that look like ticket ids ("NSPHASEII-239") are also matched as text in the description, task and
    project name (ids are often the task name), so exact ids are never missed.

The agent-db needs the pgvector extension (docker/agent-db/Dockerfile). Without it, or with RAG=off, search_work
answers "not available" and the assistant uses its other lookups. Embedding calls are recorded in ai_usage.
"""

import hashlib
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from config.settings import settings

logger = logging.getLogger(__name__)

MIN_DESCRIPTION = 15
BATCH = 256
MAX_TEXT_CHARS = 2000
CODE = re.compile(r"\b[A-Za-z]*\d[\w-]*\b|\b[A-Z]{2,}-\d+\b")       # ticket ids, versions: NSPHASEII-239, v2


class RagUnavailable(Exception):
    pass


def enabled() -> bool:
    return os.getenv("RAG", "on").strip().lower() not in ("off", "0", "false", "no")


def embed_model() -> str:
    return (os.getenv("RAG_EMBED_MODEL") or "text-embedding-3-small").strip()


def dimensions() -> int:
    return int(os.getenv("RAG_DIMENSIONS") or 512)


def window_days() -> int:
    return int(os.getenv("RAG_WINDOW_DAYS") or 60)


# ------------------------------------------------------------------ what is indexed

def entry_text(e: Dict) -> str:
    """What is embedded: project and task give the description its context."""
    desc = " ".join((e.get("description") or "").split())[:MAX_TEXT_CHARS]
    return f"{e.get('projectName') or ''} / {e.get('taskName') or '(no task)'}: {desc}"


def content_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def plan_changes(existing: Dict[int, str], current: Sequence[Dict]) -> Tuple[List[Dict], List[int]]:
    """existing: timesheet id -> hash in the index (for the window); current: TaskSprint entries (for the window).
    Returns (entries to embed, ids to delete)."""
    seen, todo = set(), []
    for e in current:
        seen.add(e["id"])
        h = content_hash(entry_text(e))
        if existing.get(e["id"]) != h:
            todo.append({**e, "hash": h})
    return todo, sorted(set(existing) - seen)


def vector_literal(v: Sequence[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


# ------------------------------------------------------------------ OpenAI embeddings (recorded in ai_usage)

class Embedder:
    def __init__(self, client=None, model: str = None, dims: int = None, feature: str = "rag"):
        if client is None:
            from openai import OpenAI
            client = OpenAI(api_key=settings.ai.api_key)
        self.client, self.model, self.dims, self.feature = client, model or embed_model(), dims or dimensions(), feature

    def __call__(self, texts: Sequence[str]) -> List[List[float]]:
        import time
        from services import guardrails, observability
        guardrails.check_budget(self.feature)
        texts, findings = guardrails.guard_inputs(texts)          # no personal data or secrets to OpenAI
        guardrails.report(self.feature, findings)
        started = time.monotonic()
        try:
            r = self.client.embeddings.create(model=self.model, input=list(texts), dimensions=self.dims)
        except Exception as exc:
            observability.record_ai(self.feature, self.model, ms=(time.monotonic() - started) * 1000, ok=False,
                                    error=f"{type(exc).__name__}: {exc}")
            raise
        usage = getattr(r, "usage", None)
        tokens = getattr(usage, "prompt_tokens", 0) or 0
        observability.record_ai(self.feature, self.model, prompt_tokens=tokens if isinstance(tokens, int) else 0,
                                ms=(time.monotonic() - started) * 1000)
        return [d.embedding for d in sorted(r.data, key=lambda d: d.index)]


# ------------------------------------------------------------------ agent-db (pgvector)

def schema_sql(dims: int) -> List[str]:
    return [
        "CREATE EXTENSION IF NOT EXISTS vector",
        f"""CREATE TABLE IF NOT EXISTS rag_chunks (
            id BIGSERIAL PRIMARY KEY,
            source VARCHAR(32) NOT NULL,
            source_id BIGINT NOT NULL,
            day DATE,
            user_id INTEGER,
            user_name VARCHAR(255),
            project_id INTEGER,
            project_name VARCHAR(255),
            task_name VARCHAR(255),
            seconds INTEGER,
            status VARCHAR(32),
            content TEXT NOT NULL,
            hash VARCHAR(40) NOT NULL,
            embedding vector({dims}) NOT NULL,
            indexed_at TIMESTAMP NOT NULL DEFAULT now(),
            UNIQUE (source, source_id))""",
        "CREATE INDEX IF NOT EXISTS rag_chunks_embedding ON rag_chunks USING hnsw (embedding vector_cosine_ops)",
        "CREATE INDEX IF NOT EXISTS rag_chunks_project_day ON rag_chunks (project_id, day)",
        "CREATE INDEX IF NOT EXISTS rag_chunks_user_day ON rag_chunks (user_id, day)",
    ]


def ensure_schema(session, dims: int = None) -> None:
    from sqlalchemy import text
    try:
        for sql in schema_sql(dims or dimensions()):
            session.execute(text(sql))
        session.commit()
    except Exception as exc:
        session.rollback()
        raise RagUnavailable(f"pgvector is not available in agent-db ({str(exc).splitlines()[0][:200]}); "
                             "rebuild agent-db from docker/agent-db") from exc


def _store():
    from database.agent_store import get_agent_session
    return get_agent_session()


# ------------------------------------------------------------------ indexing (rag-index)

def tasksprint_entries(start: date, end: date) -> List[Dict]:
    """Entries with a real description on projects (not Idle / Leave); every user, active or not. Read only."""
    from sqlalchemy import text
    from database.connection import get_db_session
    session = next(get_db_session())
    try:
        rows = session.execute(text("""
            SELECT t.id, t.createdById AS userId, u.name AS userName, t.projectId, p.name AS projectName,
                   k.name AS taskName, t.date, t.duration AS seconds, t.description, t.status
            FROM Timesheet t
            INNER JOIN User u ON u.id = t.createdById AND u.workspaceId = 3
            INNER JOIN Project p ON p.id = t.projectId AND p.workspaceId = 3
            LEFT JOIN Task k ON k.id = t.taskId AND k.workspaceId = 3
            WHERE t.workspaceId = 3 AND t.rejected = 0
              AND t.date >= :start AND t.date <= :end
              AND CHAR_LENGTH(TRIM(t.description)) >= :min_len
              AND p.name NOT LIKE 'Leave%' AND p.name NOT LIKE 'Idle%'
            ORDER BY t.id
        """), {"start": start, "end": end, "min_len": MIN_DESCRIPTION}).fetchall()
    finally:
        session.close()
    return [dict(r._mapping) for r in rows]


def index(full: bool = False, days: int = None, today: date = None, entries: Callable = None, embedder=None,
          store_factory: Callable = None) -> Dict:
    """Bring rag_chunks up to date with TaskSprint. Returns counts."""
    from sqlalchemy import text
    today = today or date.today()
    start = date(2020, 1, 1) if full else today - timedelta(days=days or window_days())
    current = (entries or tasksprint_entries)(start, today)
    embed = embedder or Embedder(feature="rag_index")
    store = (store_factory or _store)()
    try:
        ensure_schema(store)
        existing = dict(store.execute(text(
            "SELECT source_id, hash FROM rag_chunks WHERE source = 'timesheet' AND day >= :start AND day <= :end"),
            {"start": start, "end": today}).fetchall())
        todo, gone = plan_changes(existing, current)
        for i in range(0, len(todo), BATCH):
            batch = todo[i:i + BATCH]
            vectors = embed([entry_text(e) for e in batch])
            for e, v in zip(batch, vectors):
                store.execute(text("""
                    INSERT INTO rag_chunks (source, source_id, day, user_id, user_name, project_id, project_name,
                                            task_name, seconds, status, content, hash, embedding, indexed_at)
                    VALUES ('timesheet', :id, :day, :uid, :uname, :pid, :pname, :task, :secs, :status, :content,
                            :hash, CAST(:emb AS vector), now())
                    ON CONFLICT (source, source_id) DO UPDATE SET day = EXCLUDED.day, user_id = EXCLUDED.user_id,
                        user_name = EXCLUDED.user_name, project_id = EXCLUDED.project_id,
                        project_name = EXCLUDED.project_name, task_name = EXCLUDED.task_name,
                        seconds = EXCLUDED.seconds, status = EXCLUDED.status, content = EXCLUDED.content,
                        hash = EXCLUDED.hash, embedding = EXCLUDED.embedding, indexed_at = now()"""),
                    {"id": e["id"], "day": e["date"], "uid": e.get("userId"), "uname": e.get("userName"),
                     "pid": e.get("projectId"), "pname": e.get("projectName"), "task": e.get("taskName"),
                     "secs": int(e.get("seconds") or 0), "status": e.get("status"),
                     "content": " ".join((e.get("description") or "").split())[:MAX_TEXT_CHARS], "hash": e["hash"],
                     "emb": vector_literal(v)})
            store.commit()
            logger.info(f"rag-index: {min(i + BATCH, len(todo))} / {len(todo)} embedded")
        for i in range(0, len(gone), 1000):
            store.execute(text("DELETE FROM rag_chunks WHERE source = 'timesheet' AND source_id = ANY(:ids)"),
                          {"ids": gone[i:i + 1000]})
        store.commit()
        total = store.execute(text("SELECT COUNT(*) FROM rag_chunks")).scalar()
    finally:
        store.close()
    result = {"from": start.isoformat(), "checked": len(current), "embedded": len(todo), "removed": len(gone),
              "in_index": total}
    logger.info(f"rag-index: {result}")
    return result


# ------------------------------------------------------------------ search

@dataclass
class Scope:
    """What the asker may see: None = everything (management)."""
    project_ids: Optional[Iterable[int]] = None
    user_ids: Optional[Iterable[int]] = None
    hidden_user_ids: Iterable[int] = ()            # IGNORE_ID people


def where_clause(scope: Scope, projects: Optional[Iterable[int]], people: Optional[Iterable[int]],
                 start: Optional[date], end: Optional[date]) -> Tuple[str, Dict]:
    """SQL filters: the asker's scope AND what the question named (both must hold)."""
    parts, params = ["source = 'timesheet'"], {}
    if scope.project_ids is not None:
        parts.append("project_id = ANY(:scope_projects)")
        params["scope_projects"] = sorted(set(scope.project_ids)) or [-1]
    if projects:
        parts.append("project_id = ANY(:projects)")
        params["projects"] = sorted(set(projects))
    if people:
        parts.append("user_id = ANY(:people)")
        params["people"] = sorted(set(people))
    hidden = sorted(set(scope.hidden_user_ids or ()))
    if hidden:
        parts.append("NOT (user_id = ANY(:hidden))")
        params["hidden"] = hidden
    if start:
        parts.append("day >= :start")
        params["start"] = start
    if end:
        parts.append("day <= :end")
        params["end"] = end
    return " AND ".join(parts), params


def code_terms(query: str) -> List[str]:
    """Words worth matching as text too: ticket ids and other words with digits (3+ characters)."""
    return sorted({t for t in CODE.findall(query or "") if len(t) >= 3})[:5]


def search(query: str, scope: Scope, projects=None, people=None, start: date = None, end: date = None,
           limit: int = 25, embedder=None, store_factory: Callable = None) -> List[Dict]:
    """The entries most similar to the query (and exact matches of ticket-like words first), within the scope."""
    if not enabled():
        raise RagUnavailable("search by meaning is switched off (RAG=off)")
    from sqlalchemy import text
    where, params = where_clause(scope, projects, people, start, end)
    vector = (embedder or Embedder(feature="rag_search"))([query])[0]
    store = (store_factory or _store)()
    columns = "source_id, day, user_name, project_name, task_name, seconds, status, content"
    try:
        try:
            store.execute(text("SET LOCAL hnsw.ef_search = 200"))
            store.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))   # filtered searches find enough
            rows = store.execute(text(
                f"SELECT {columns}, 1 - (embedding <=> CAST(:q AS vector)) AS score FROM rag_chunks "
                f"WHERE {where} ORDER BY embedding <=> CAST(:q AS vector) LIMIT :limit"),
                {**params, "q": vector_literal(vector), "limit": int(limit)}).fetchall()
            exact = []
            for i, term in enumerate(code_terms(query)):
                exact += store.execute(text(
                    f"SELECT {columns}, 1.0 AS score FROM rag_chunks WHERE {where} AND (content ILIKE :t{i} "
                    f"OR task_name ILIKE :t{i} OR project_name ILIKE :t{i}) "
                    f"ORDER BY day DESC LIMIT 10"), {**params, f"t{i}": f"%{term}%"}).fetchall()
        except Exception as exc:
            store.rollback()
            raise RagUnavailable(f"search by meaning is not available ({str(exc).splitlines()[0][:160]})") from exc
    finally:
        store.close()
    out, seen = [], set()
    for r in list(exact) + list(rows):
        m = dict(r._mapping)
        if m["source_id"] in seen:
            continue
        seen.add(m["source_id"])
        out.append(m)
    return out[:limit]
