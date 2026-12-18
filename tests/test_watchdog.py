import os
import unittest
from unittest import mock

from services.watchdog import Watchdog


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.now = [0.0]
        self.exits = []
        self.dog = Watchdog("chat round", limit=100, exit_fn=self.exits.append, clock=lambda: self.now[0])
        self.dog._ensure_thread = lambda: None        # checked by hand here

    def test_quick_work_is_fine(self):
        with self.dog.busy():
            self.now[0] = 50
            self.assertFalse(self.dog.check())
        self.now[0] = 500
        self.assertFalse(self.dog.check())             # finished work never counts
        self.assertEqual(self.exits, [])

    def test_stuck_work_exits_the_process(self):
        with self.dog.busy("message for a@b"):
            self.now[0] = 101
            self.assertIn("message for a@b", self.dog.stuck())
            self.assertTrue(self.dog.check())
        self.assertEqual(self.exits, [1])

    def test_off_only_logs(self):
        with mock.patch.dict(os.environ, {"WATCHDOG": "off"}):
            with self.dog.busy():
                self.now[0] = 200
                self.assertTrue(self.dog.check())
        self.assertEqual(self.exits, [])

    def test_engine_options_fail_fast_on_postgres(self):
        from database.agent_store import engine_options
        pg = engine_options("postgresql://u:p@agent-db:5432/agent")
        self.assertEqual(pg["connect_args"]["connect_timeout"], 10)
        self.assertEqual(pg["connect_args"]["keepalives"], 1)
        self.assertIn("tcp_user_timeout", pg["connect_args"])
        self.assertEqual(engine_options("sqlite://"), {"pool_pre_ping": True})


if __name__ == "__main__":
    unittest.main()
