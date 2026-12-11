import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.agent_store import AiUsage, Base, JobRun, OpsAlert
from services import observability as ob


def sqlite_store():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def response(model="gpt-4.1-mini-2025-04-14", prompt=1000, cached=200, completion=100):
    return SimpleNamespace(model=model, usage=SimpleNamespace(
        prompt_tokens=prompt, completion_tokens=completion,
        prompt_tokens_details=SimpleNamespace(cached_tokens=cached)))


class FakeOpenAI:
    def __init__(self, fail=False):
        self.fail = fail
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
        self.models = "models api"

    def create(self, **kw):
        if self.fail:
            raise TimeoutError("read timed out")
        return response()


class CostTests(unittest.TestCase):
    def test_price_by_longest_prefix(self):
        self.assertEqual(ob.price("gpt-4.1-mini-2025-04-14"), ob.PRICES["gpt-4.1-mini"])
        self.assertEqual(ob.price("gpt-4.1-2025-04-14"), ob.PRICES["gpt-4.1"])
        self.assertIsNone(ob.price("some-new-model"))

    def test_cost_counts_cached_tokens_cheaper(self):
        # 800 fresh * 0.40 + 200 cached * 0.10 + 100 out * 1.60 per 1M
        self.assertAlmostEqual(ob.cost("gpt-4.1-mini", 1000, 200, 100), (320 + 20 + 160) / 1_000_000)
        self.assertIsNone(ob.cost("unknown", 10, 0, 10))


class TrackedClientTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def record(self, *args, **kw):
        self.calls.append((args, kw))

    def test_records_tokens_model_and_time(self):
        client = ob.TrackedClient(FakeOpenAI(), "pm_assistant", record=self.record)
        out = client.chat.completions.create(model="gpt-4.1-mini", messages=[])
        self.assertEqual(out.model, "gpt-4.1-mini-2025-04-14")
        args, kw = self.calls[0]
        self.assertEqual(args, ("pm_assistant", "gpt-4.1-mini-2025-04-14", 1000, 200, 100))
        self.assertIn("ms", kw)
        self.assertEqual(client.models, "models api")            # everything else passes through

    def test_records_a_failed_call_and_raises(self):
        client = ob.TrackedClient(FakeOpenAI(fail=True), "intent", record=self.record)
        with self.assertRaises(TimeoutError):
            client.chat.completions.create(model="gpt-4.1-mini", messages=[])
        self.assertFalse(self.calls[0][1]["ok"])
        self.assertIn("read timed out", self.calls[0][1]["error"])

    def test_tracked_keeps_none_and_does_not_wrap_twice(self):
        self.assertIsNone(ob.tracked(None, "x"))
        once = ob.tracked(FakeOpenAI(), "x")
        self.assertIs(ob.tracked(once, "x"), once)

    def test_saved_with_cost(self):
        store = sqlite_store()
        ob.record_ai("chat_reply", "gpt-4.1", 1000, 0, 500, ms=812, session_factory=store)
        row = store().query(AiUsage).one()
        self.assertEqual((row.feature, row.ms, row.ok), ("chat_reply", 812, True))
        self.assertAlmostEqual(row.cost_usd, (1000 * 2 + 500 * 8) / 1_000_000)


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.store, self.sent = sqlite_store(), []

    def send(self, to, title, body, session):
        self.sent.append((to, title))

    def alert(self, key="job:daily", hours=6):
        with mock.patch.dict(os.environ, {"OPS_ALERT_TO": "me@x.com"}):
            return ob.alert(key, "daily failed", "boom", hours=hours, session_factory=self.store, send=self.send)

    def test_one_message_per_problem(self):
        self.assertTrue(self.alert())
        self.assertFalse(self.alert())                    # same problem within 6 h: no new message
        self.assertTrue(self.alert("job:forecast"))       # another problem: sent
        self.assertEqual(self.sent, [(["me@x.com"], "daily failed")] * 2)
        self.assertEqual(self.store().query(OpsAlert).filter_by(key="job:daily").one().count, 2)

    def test_again_after_the_quiet_time(self):
        self.alert()
        s = self.store()
        s.query(OpsAlert).one().last_at = ob._utcnow() - timedelta(hours=7)
        s.commit()
        self.assertTrue(self.alert())

    def test_nobody_to_tell(self):
        with mock.patch.dict(os.environ, {"OPS_ALERT_TO": ""}):
            self.assertFalse(ob.alert("k", "t", session_factory=self.store, send=self.send))
        self.assertEqual(self.sent, [])

    def test_failure_counter_alerts_after_the_limit(self):
        alerts = []
        counter = ob.FailureCounter("service:bot", "bot failing", limit=3, alert_fn=lambda *a: alerts.append(a))
        counter.failed(); counter.failed(); counter.ok(); counter.failed(); counter.failed()
        self.assertEqual(alerts, [])
        counter.failed(RuntimeError("401"))
        self.assertEqual(alerts[0][0], "service:bot")
        self.assertIn("401", alerts[0][2])


class JobTests(unittest.TestCase):
    def setUp(self):
        self.store = sqlite_store()

    def test_success_and_failure_are_saved_and_failure_alerts(self):
        with ob.job("forecast", "--dry-run", session_factory=self.store):
            pass
        with mock.patch.object(ob, "alert") as alert:
            with self.assertRaises(ValueError):
                with ob.job("daily", session_factory=self.store):
                    raise ValueError("DB down")
        rows = self.store().query(JobRun).order_by(JobRun.id).all()
        self.assertEqual([(r.command, r.ok) for r in rows], [("forecast", True), ("daily", False)])
        self.assertIn("DB down", rows[1].error)
        self.assertEqual(alert.call_args[0][:2], ("job:daily", "daily failed"))


class MissedJobTests(unittest.TestCase):
    MON_10 = datetime(2026, 12, 7, 10, 0)       # Monday 10:00 UTC

    def test_last_due(self):
        self.assertEqual(ob.last_due((0, 1, 2, 3, 4), "04:30", self.MON_10), datetime(2026, 12, 7, 4, 30))
        # before today's time + grace: the previous working day (Friday)
        self.assertEqual(ob.last_due((0, 1, 2, 3, 4), "09:30", self.MON_10), datetime(2026, 12, 4, 9, 30))
        self.assertEqual(ob.last_due((4,), "13:00", self.MON_10), datetime(2026, 12, 4, 13, 0))

    def test_missed_only_for_jobs_seen_before(self):
        last_ok = {"daily": datetime(2026, 12, 4, 4, 31), "daily-ops": datetime(2026, 12, 7, 6, 1)}
        missed = ob.missed_jobs(self.MON_10, last_ok, {"daily", "daily-ops"})
        self.assertEqual([m["command"] for m in missed], ["daily"])     # Friday's run is not today's

    def test_holiday_is_not_missed(self):
        missed = ob.missed_jobs(self.MON_10, {}, {"daily"}, is_holiday=lambda d: d == self.MON_10.date())
        self.assertEqual(missed, [])


class StatusTests(unittest.TestCase):
    def test_collect_and_text(self):
        store = sqlite_store()
        now = datetime(2026, 12, 7, 10, 0)
        s = store()
        s.add_all([JobRun(command="daily", started_at=now - timedelta(hours=5, minutes=29), seconds=12, ok=True),
                   JobRun(command="forecast", started_at=now - timedelta(hours=3), seconds=3, ok=False,
                          error="ValueError: DB down"),
                   AiUsage(at=now - timedelta(hours=1), feature="pm_assistant", model="gpt-4.1", actor="varad@x.com",
                           prompt_tokens=3000, completion_tokens=500, cost_usd=0.01, ms=2400, ok=True),
                   AiUsage(at=now - timedelta(hours=1), feature="intent", model="gpt-4.1-mini", actor="varad@x.com",
                           prompt_tokens=800, completion_tokens=20, cost_usd=0.0004, ms=600, ok=False, error="x")])
        s.commit()
        with mock.patch("utils.date_utils.is_holiday", lambda d: False):
            data = ob.collect(7, now, session_factory=store)
        self.assertEqual(data["total"]["calls"], 2)
        self.assertAlmostEqual(data["total"]["cost"], 0.0104)
        self.assertEqual(data["features"][0]["feature"], "pm_assistant")
        self.assertEqual([m["command"] for m in data["missed"]], ["forecast"])   # failed run is not a good run
        text = ob.status_text(data)
        self.assertIn("MISSED  forecast", text)
        self.assertIn("ValueError: DB down", text)
        self.assertIn("about $0.01", text)
        html = ob.status_html(data)
        self.assertIn("Missed scheduled jobs", html)
        self.assertIn("varad@x.com", html)


if __name__ == "__main__":
    unittest.main()
