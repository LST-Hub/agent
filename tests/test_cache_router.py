import json
import os
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from services import ai_router, lookup_cache
from services import observability as ob
from services import pm_assistant as pa
from tests.test_pm_assistant import FakeOpenAI, Person, TODAY


class FakeSession:
    def __init__(self):
        self.queries, self.closed = [], False

    def execute(self, statement, params=None):
        self.queries.append((str(statement), params))
        rows = [("row", len(self.queries))]
        return SimpleNamespace(fetchall=lambda: rows)

    def close(self):
        self.closed = True


class LookupCacheTests(unittest.TestCase):
    def setUp(self):
        lookup_cache.clear()
        self.env = mock.patch.dict(os.environ, {"LOOKUP_CACHE_SECONDS": "120"})
        self.env.start()
        self.clock = [1000.0]

    def tearDown(self):
        self.env.stop()
        lookup_cache.clear()

    def session(self, real):
        return lookup_cache.CachingSession(real, now=lambda: self.clock[0])

    def test_same_select_within_the_time_is_read_once(self):
        real = FakeSession()
        first = self.session(real).execute("SELECT * FROM Timesheet WHERE d >= :a", {"a": date(2026, 12, 1)}).fetchall()
        again = self.session(FakeSession()).execute("SELECT * FROM Timesheet WHERE d >= :a",
                                                    {"a": date(2026, 12, 1)}).fetchall()
        self.assertEqual(first, again)
        self.assertEqual(len(real.queries), 1)

    def test_other_parameters_and_expiry_read_again(self):
        real = FakeSession()
        s = self.session(real)
        s.execute("SELECT 1 WHERE x = :x", {"x": [1, 2]}).fetchall()
        s.execute("SELECT 1 WHERE x = :x", {"x": [1, 3]}).fetchall()
        self.clock[0] += 121
        s.execute("SELECT 1 WHERE x = :x", {"x": [1, 2]}).fetchall()
        self.assertEqual(len(real.queries), 3)

    def test_writes_and_off_are_not_cached(self):
        real = FakeSession()
        s = self.session(real)
        s.execute("UPDATE x SET y = 1")
        s.execute("UPDATE x SET y = 1")
        with mock.patch.dict(os.environ, {"LOOKUP_CACHE_SECONDS": "0"}):
            s.execute("SELECT 1").fetchall()
            s.execute("SELECT 1").fetchall()
        self.assertEqual(len(real.queries), 4)

    def test_cleared_when_the_agent_changes_tasksprint(self):
        real = FakeSession()
        self.session(real).execute("SELECT 1").fetchall()
        from services.tasksprint_api import TaskSprintClient
        client = TaskSprintClient.__new__(TaskSprintClient)
        client.base_url, client.timeout = "http://ts", 5
        client._ensure_login = lambda: None
        client.http = SimpleNamespace(request=lambda *a, **k: SimpleNamespace(
            status_code=200, json=lambda: {"success": True, "data": {}}))
        client._call("GET", "/project/1")
        self.session(real).execute("SELECT 1").fetchall()
        self.assertEqual(len(real.queries), 1)                 # a read keeps the cache
        client._call("PUT", "/project/1", json={})
        self.session(real).execute("SELECT 1").fetchall()
        self.assertEqual(len(real.queries), 2)                 # a change clears it

    def test_result_methods_and_passthrough(self):
        s = self.session(FakeSession())
        r = s.execute("SELECT 1")
        self.assertEqual((r.fetchone(), r.first(), r.scalar()), (("row", 1), ("row", 1), "row"))
        s.close()
        self.assertTrue(s._session.closed)


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"AI_ROUTER": "on", "OPENAI_SIMPLE_MODEL": "small",
                                                "OPENAI_FALLBACK_MODEL": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_simple_questions_go_to_the_small_model(self):
        for q in ("hours of Mayur last week", "who has not posted today?", "idle hours this month",
                  "members of Protecta"):
            self.assertEqual(ai_router.choose(q, "big"), "small", q)

    def test_harder_questions_stay_on_the_main_model(self):
        for q in ("why is Protecta over budget?", "summarise what Poonam worked on last week",
                  "compare billable hours of Varad's and Rutuja's projects",
                  "which project has the most idle time and what should we do about it this month?",
                  "hours of Mayur\nand Poonam"):
            self.assertEqual(ai_router.choose(q, "big"), "big", q)

    def test_off(self):
        with mock.patch.dict(os.environ, {"AI_ROUTER": "off"}):
            self.assertEqual(ai_router.choose("hours of Mayur", "big"), "big")

    def test_unsure(self):
        self.assertTrue(ai_router.unsure(""))
        self.assertTrue(ai_router.unsure("I couldn't find any hours for that project."))
        self.assertFalse(ai_router.unsure("Mayur logged 38 h last week."))

    def test_fallback_models(self):
        self.assertEqual(ai_router.fallback_for("gpt-5.5-2026-04-23"), "gpt-4.1")      # the other family
        self.assertEqual(ai_router.fallback_for("gpt-5.4-mini"), "gpt-4.1-mini")
        self.assertEqual(ai_router.fallback_for("gpt-4.1-mini"), "gpt-5.4-mini")
        with mock.patch.dict(os.environ, {"OPENAI_FALLBACK_MODEL": "gpt-4o"}):
            self.assertEqual(ai_router.fallback_for("gpt-4.1"), "gpt-4o")
            self.assertIsNone(ai_router.fallback_for("gpt-4o"))

    def test_retryable(self):
        class RateLimitError(Exception):
            status_code = 429
        class BadRequestError(Exception):
            status_code = 400
        self.assertTrue(ai_router.retryable(RateLimitError()))
        self.assertTrue(ai_router.retryable(TimeoutError()))
        self.assertFalse(ai_router.retryable(BadRequestError()))
        self.assertFalse(ai_router.retryable(ValueError()))


class FallbackTests(unittest.TestCase):
    def test_retries_once_on_the_fallback_model(self):
        class Overloaded(Exception):
            status_code = 503
        models, records = [], []

        def create(**kw):
            models.append(kw["model"])
            if kw["model"] == "gpt-5.5":
                raise Overloaded("busy")
            return SimpleNamespace(model=kw["model"], usage=None)

        client = ob.TrackedClient(SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
                                  "pm_assistant", record=lambda *a, **k: records.append((a, k)))
        with mock.patch.dict(os.environ, {"OPENAI_FALLBACK_MODEL": ""}):
            out = client.chat.completions.create(model="gpt-5.5", messages=[])
        self.assertEqual((models, out.model), (["gpt-5.5", "gpt-4.1"], "gpt-4.1"))
        self.assertEqual([k.get("ok", True) for _, k in records], [False, True])     # both tries recorded

    def test_bad_request_is_not_retried(self):
        class BadRequest(Exception):
            status_code = 400
        calls = []

        def create(**kw):
            calls.append(kw["model"])
            raise BadRequest("no")

        client = ob.TrackedClient(SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
                                  "x", record=lambda *a, **k: None)
        with self.assertRaises(BadRequest):
            client.chat.completions.create(model="gpt-4.1", messages=[])
        self.assertEqual(calls, ["gpt-4.1"])


class Gpt5SettingsTests(unittest.TestCase):
    """What the models accepted when tried (Dec 2026): GPT-5 has no max_tokens and takes temperature only
    without reasoning; gpt-4.1 has no reasoning_effort."""

    def test_gpt5_without_reasoning_keeps_temperature(self):
        with mock.patch.dict(os.environ, {"OPENAI_REASONING_EFFORT": ""}):
            kw = ai_router.adapt({"model": "gpt-5.4-mini", "temperature": 0.7, "max_tokens": 300})
        self.assertEqual(kw, {"model": "gpt-5.4-mini", "temperature": 0.7, "max_completion_tokens": 300,
                              "reasoning_effort": "none"})

    def test_gpt5_with_reasoning_drops_temperature_and_adds_room(self):
        kw = ai_router.adapt({"model": "gpt-5.5", "temperature": 0, "max_tokens": 300, "reasoning_effort": "low"})
        self.assertEqual(kw, {"model": "gpt-5.5", "reasoning_effort": "low",
                              "max_completion_tokens": 300 + ai_router.REASONING_HEADROOM})

    def test_older_models_get_no_reasoning_effort(self):
        self.assertEqual(ai_router.adapt({"model": "gpt-4.1", "temperature": 0, "reasoning_effort": "low"}),
                         {"model": "gpt-4.1", "temperature": 0})

    def test_refused_setting_is_dropped_once(self):
        class BadRequest(Exception):
            status_code = 400
        sent = []

        def create(**kw):
            sent.append(dict(kw))
            if "temperature" in kw:
                raise BadRequest("Unsupported value: 'temperature' does not support 0 with this model.")
            return SimpleNamespace(model=kw["model"], usage=None)

        client = ob.TrackedClient(SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
                                  "x", record=lambda *a, **k: None)
        client.chat.completions.create(model="some-new-model", temperature=0, messages=[])
        self.assertEqual([("temperature" in k) for k in sent], [True, False])

    def test_tools_only_without_reasoning(self):
        kw = ai_router.adapt({"model": "gpt-5.5", "temperature": 0, "tools": [{"type": "function"}],
                              "reasoning_effort": "low"})
        self.assertEqual((kw["reasoning_effort"], kw["temperature"]), ("none", 0))

    def test_prices(self):
        self.assertAlmostEqual(ob.cost("gpt-5.5-2026-04-23", 1_000_000, 0, 0), 5.0)
        self.assertAlmostEqual(ob.cost("gpt-5.4-mini-2026-03-17", 0, 0, 1_000_000), 4.5)


class AssistantRoutingTests(unittest.TestCase):
    def data(self):
        data = mock.MagicMock()
        data.user, data.today = Person(65, "Varad Khaire"), TODAY
        data.ctx = {"manager": True, "names": {}, "managed": set(), "tasks": {}}
        data.calls = []
        return data

    def ask(self, question, replies):
        client = FakeOpenAI(replies)
        models = []
        create = client.chat.completions.create
        client.chat.completions.create = lambda **kw: models.append(kw["model"]) or create(**kw)
        with mock.patch.dict(os.environ, {"AI_ROUTER": "on", "OPENAI_SIMPLE_MODEL": "small"}):
            assistant = pa.OpenAIPmAssistant("", "big", client=client)
            out = assistant.answer(question, [], self.data())
        return out, models, assistant

    def test_simple_question_on_the_small_model(self):
        out, models, a = self.ask("hours of Mayur last week", [SimpleNamespace(content="Mayur: **38 h**",
                                                                              tool_calls=None)])
        self.assertEqual((models, a.last_model), (["small"], "small"))
        self.assertIn("38 h", out)

    def test_unsure_small_answer_is_asked_again_on_the_main_model(self):
        out, models, a = self.ask("hours of Mayur last week", [
            SimpleNamespace(content="I couldn't find that.", tool_calls=None),
            SimpleNamespace(content="Mayur: **38 h**", tool_calls=None)])
        self.assertEqual((models, a.last_model), (["small", "big"], "big"))
        self.assertIn("38 h", out)

    def test_hard_question_on_the_main_model(self):
        _, models, _ = self.ask("why is Protecta over budget?", [SimpleNamespace(content="Because ...",
                                                                                 tool_calls=None)])
        self.assertEqual(models, ["big"])


class PromptCacheTests(unittest.TestCase):
    def test_fixed_part_is_the_same_for_every_asker_and_day(self):
        pm = {"manager": False, "names": {1: "Protecta"}, "managed": {1}, "tasks": {}, "all_names": {},
              "own_any": set(), "member_ids": set()}
        a = pa.system_prompt(Person(65, "Varad Khaire"), {"manager": True, "names": {}, "tasks": {}}, TODAY)
        b = pa.system_prompt(Person(4, "Rutuja"), pm, date(2027, 1, 5))
        self.assertTrue(a.startswith(pa.SYSTEM_PROMPT) and b.startswith(pa.SYSTEM_PROMPT))
        self.assertGreater(len(pa.SYSTEM_PROMPT), 4500)          # well over OpenAI's 1024-token cache minimum
        self.assertNotIn("2026-11-30", pa.SYSTEM_PROMPT)
        self.assertIn("TODAY: 2026-11-30 (Monday). The asker: Varad Khaire (management)", a)
        self.assertIn("- last week: 2026-11-23 to 2026-11-29", a)
        self.assertIn("Projects where they are the PM: Protecta", b)


if __name__ == "__main__":
    unittest.main()
