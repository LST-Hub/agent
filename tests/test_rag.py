import os
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from services import pm_assistant as pa
from services import rag


def entry(i, desc="Built the SSO login with Azure AD", project="Protecta", task="Development", day=date(2026, 12, 1)):
    return {"id": i, "userId": 61, "userName": "Mayur", "projectId": 1, "projectName": project, "taskName": task,
            "date": day, "seconds": 7200, "description": desc, "status": "Approved"}


class Row:
    def __init__(self, **kw):
        self._mapping = kw


class FakeStore:
    """Records SQL; answers the existing-hash query, COUNT and search queries from canned rows."""

    def __init__(self, existing=(), search_rows=(), exact_rows=(), fail_on=None):
        self.sql, self.params, self.commits = [], [], 0
        self.existing, self.search_rows, self.exact_rows, self.fail_on = existing, search_rows, exact_rows, fail_on

    def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError(f'extension "vector" is not available')
        self.sql.append(sql)
        self.params.append(params or {})
        rows = []
        if sql.startswith("SELECT source_id, hash"):
            rows = list(self.existing)
        elif "ILIKE" in sql:
            rows = list(self.exact_rows)
        elif sql.startswith("SELECT source_id, day"):
            rows = list(self.search_rows)
        return SimpleNamespace(fetchall=lambda: rows, scalar=lambda: 42)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


def fake_embedder(texts):
    return [[0.1, 0.2, 0.3] for _ in texts]


class IndexTests(unittest.TestCase):
    def test_text_gives_project_and_task_context(self):
        self.assertEqual(rag.entry_text(entry(1, desc="  Fixed   the   PDF export ")),
                         "Protecta / Development: Fixed the PDF export")

    def test_plan_changes(self):
        same, changed = entry(1), entry(2)
        existing = {1: rag.content_hash(rag.entry_text(same)), 2: "old", 3: "gone"}
        todo, gone = rag.plan_changes(existing, [same, changed, entry(4)])
        self.assertEqual([e["id"] for e in todo], [2, 4])
        self.assertEqual(gone, [3])

    def test_index_embeds_new_and_removes_deleted(self):
        store = FakeStore(existing=[(1, rag.content_hash(rag.entry_text(entry(1)))), (9, "x")])
        texts = []
        result = rag.index(today=date(2026, 12, 14), entries=lambda a, b: [entry(1), entry(2, desc="NSPHASEII-239 fix")],
                           embedder=lambda t: texts.extend(t) or fake_embedder(t), store_factory=lambda: store)
        self.assertEqual(texts, ["Protecta / Development: NSPHASEII-239 fix"])      # only the new one
        self.assertEqual((result["embedded"], result["removed"], result["in_index"]), (1, 1, 42))
        self.assertEqual(result["from"], "2026-10-15")                                # the 60-day window
        insert = next(p for s, p in zip(store.sql, store.params) if s.startswith("INSERT INTO rag_chunks"))
        self.assertEqual((insert["id"], insert["emb"]), (2, "[0.100000,0.200000,0.300000]"))
        delete = next(p for s, p in zip(store.sql, store.params) if s.startswith("DELETE"))
        self.assertEqual(delete["ids"], [9])
        self.assertTrue(any("CREATE EXTENSION IF NOT EXISTS vector" in s for s in store.sql))

    def test_full_index_starts_at_the_beginning(self):
        seen = []
        rag.index(full=True, today=date(2026, 12, 14), entries=lambda a, b: seen.append(a) or [],
                  embedder=fake_embedder, store_factory=lambda: FakeStore())
        self.assertEqual(seen, [date(2020, 1, 1)])

    def test_no_pgvector_is_a_clear_error(self):
        with self.assertRaises(rag.RagUnavailable):
            rag.index(entries=lambda a, b: [], embedder=fake_embedder,
                      store_factory=lambda: FakeStore(fail_on="CREATE EXTENSION"))

    def test_embedder_records_usage(self):
        client = SimpleNamespace(embeddings=SimpleNamespace(create=lambda **kw: SimpleNamespace(
            data=[SimpleNamespace(index=1, embedding=[2.0]), SimpleNamespace(index=0, embedding=[1.0])],
            usage=SimpleNamespace(prompt_tokens=12))))
        with mock.patch("services.observability.record_ai") as record:
            out = rag.Embedder(client=client, model="text-embedding-3-small", dims=1)(["a", "b"])
        self.assertEqual(out, [[1.0], [2.0]])                                         # in input order
        self.assertEqual(record.call_args[1]["prompt_tokens"], 12)


class SearchTests(unittest.TestCase):
    def test_scope_and_question_filters_both_apply(self):
        where, params = rag.where_clause(rag.Scope(project_ids=[3, 1], hidden_user_ids=[64]), [1], [61],
                                         date(2026, 10, 1), None)
        self.assertIn("project_id = ANY(:scope_projects)", where)
        self.assertIn("project_id = ANY(:projects)", where)
        self.assertIn("NOT (user_id = ANY(:hidden))", where)
        self.assertEqual((params["scope_projects"], params["projects"], params["people"], params["hidden"]),
                         ([1, 3], [1], [61], [64]))
        self.assertNotIn("end", params)

    def test_pm_without_projects_sees_nothing(self):
        _, params = rag.where_clause(rag.Scope(project_ids=[]), None, None, None, None)
        self.assertEqual(params["scope_projects"], [-1])

    def test_management_has_no_project_limit(self):
        where, _ = rag.where_clause(rag.Scope(), None, None, None, None)
        self.assertEqual(where, "source = 'timesheet'")

    def test_code_terms(self):
        self.assertEqual(rag.code_terms("who fixed NSPHASEII-239 and the v2 export?"), ["NSPHASEII-239"])
        self.assertEqual(rag.code_terms("who worked on SSO"), [])

    def test_exact_ticket_matches_come_first_without_duplicates(self):
        hit = dict(source_id=5, day=date(2026, 11, 3), user_name="Mayur", project_name="Flatirons",
                   task_name="NSPHASEII-239", seconds=3600, status="Approved", content="NSPHASEII-239 fix", score=1.0)
        near = dict(hit, source_id=6, content="similar fix", score=0.61)
        store = FakeStore(search_rows=[Row(**near), Row(**dict(hit, score=0.7))], exact_rows=[Row(**hit)])
        with mock.patch.dict(os.environ, {"RAG": "on"}):
            out = rag.search("NSPHASEII-239", rag.Scope(), embedder=fake_embedder, store_factory=lambda: store)
        self.assertEqual([r["source_id"] for r in out], [5, 6])
        self.assertTrue(any("hnsw.iterative_scan" in s for s in store.sql))

    def test_off(self):
        with mock.patch.dict(os.environ, {"RAG": "off"}), self.assertRaises(rag.RagUnavailable):
            rag.search("x", rag.Scope(), embedder=fake_embedder, store_factory=FakeStore)


class LookupTests(unittest.TestCase):
    def data(self, manager):
        ctx = {"manager": manager, "managed": {1}, "own_any": {7}, "names": {1: "Protecta"}, "all_names": {}}
        return pa.PmData(SimpleNamespace(id=65, name="Varad"), ctx, date(2026, 12, 14), lambda: None)

    def run_search(self, manager, **kw):
        found = []

        def search(query, scope, **filters):
            found.append((query, scope, filters))
            return [{"source_id": 5, "day": date(2026, 11, 3), "user_name": "Mayur", "project_name": "Protecta",
                     "task_name": "SSO", "seconds": 5400, "status": "Approved", "content": "Azure AD SSO login",
                     "score": 0.72}]

        with mock.patch.object(rag, "search", search), mock.patch.object(pa.settings, "ignore_ids", "64"):
            result = self.data(manager).call("search_work", {"query": "SSO", **kw})
        return result, found

    def test_pm_searches_only_their_projects(self):
        result, found = self.run_search(False, start_date="2026-10-01")
        _, scope, filters = found[0]
        self.assertEqual((sorted(scope.project_ids), list(scope.hidden_user_ids)), ([1, 7], [64]))
        self.assertEqual(filters["start"], date(2026, 10, 1))
        self.assertEqual(result["matches"][0], {"date": "2026-11-03", "person": "Mayur", "project": "Protecta",
                                                "task": "SSO", "hours": 1.5, "status": "Approved",
                                                "description": "Azure AD SSO login", "relevance": 0.72})
        self.assertEqual(result["matched_hours_by_person"], {"Mayur": 1.5})

    def test_management_searches_everything(self):
        _, found = self.run_search(True)
        self.assertIsNone(found[0][1].project_ids)

    def test_not_available_points_to_the_other_lookup(self):
        def broken(*a, **k):
            raise rag.RagUnavailable("search by meaning is not available")
        with mock.patch.object(rag, "search", broken):
            result = self.data(True).call("search_work", {"query": "SSO"})
        self.assertIn("timesheet_entries", result["error"])

    def test_the_ai_can_pick_it(self):
        self.assertIn("search_work", [t["function"]["name"] for t in pa.TOOLS])
        self.assertIn("search_work", pa.SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
