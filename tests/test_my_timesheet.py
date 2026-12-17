import json
import unittest
from datetime import date
from unittest import mock

from services import my_timesheet as mts

TODAY = date(2026, 12, 17)                 # a Thursday


def row(day, project="Protecta", task="Development", hours=4, desc="Built the GST invoice mapping",
        status="Pending", rejected=0):
    return {"date": day, "projectName": project, "taskName": task, "seconds": int(hours * 3600),
            "description": desc, "status": status, "rejected": rejected}


class ViewRequestTests(unittest.TestCase):
    def period(self, text):
        p = mts.view_request(text, TODAY)
        return (p.first, p.last) if p else None

    def test_this_week_by_default(self):
        for text in ("my timesheet", "My Timesheet", "show my timesheet", "<p>my timesheets</p>", "my hours",
                     "what is my timesheet?", "view my timesheet please", "my time sheet"):
            self.assertEqual(self.period(text), (date(2026, 12, 14), TODAY), text)

    def test_named_periods(self):
        self.assertEqual(self.period("my timesheet yesterday"), (date(2026, 12, 16),) * 2)
        self.assertEqual(self.period("my timesheet for today"), (TODAY, TODAY))
        self.assertEqual(self.period("what is my timesheet from last week?"), (date(2026, 12, 7), date(2026, 12, 13)))
        self.assertEqual(self.period("my hours this month"), (date(2026, 12, 1), TODAY))
        self.assertEqual(self.period("show me my timesheet last month"), (date(2026, 11, 1), date(2026, 11, 30)))
        self.assertEqual(self.period("what did I log yesterday"), (date(2026, 12, 16),) * 2)

    def test_period_before_the_word_timesheet(self):
        for text in ("what was my yesterdays timesheet", "what was my yesterday's timesheet", "my yesterday timesheet"):
            self.assertEqual(self.period(text), (date(2026, 12, 16),) * 2, text)
        self.assertEqual(self.period("show my last week timesheet"), (date(2026, 12, 7), date(2026, 12, 13)))
        self.assertEqual(self.period("my last week's hours"), (date(2026, 12, 7), date(2026, 12, 13)))
        self.assertEqual(self.period("my monday's timesheet"), (date(2026, 12, 14),) * 2)
        self.assertIsNone(mts.view_request("my project timesheet", TODAY))

    def test_weekdays_and_dates(self):
        self.assertEqual(self.period("my timesheet from last Thursday"), (date(2026, 12, 10),) * 2)
        self.assertEqual(self.period("my timesheet monday"), (date(2026, 12, 14),) * 2)
        self.assertEqual(self.period("my timesheet 16 Dec"), (date(2026, 12, 16),) * 2)
        self.assertEqual(self.period("my timesheet on 16-12"), (date(2026, 12, 16),) * 2)
        self.assertEqual(self.period("my timesheet 2026-12-03"), (date(2026, 12, 3),) * 2)
        self.assertEqual(self.period("my timesheet 20 dec"), (date(2025, 12, 20),) * 2)   # not yet: last year

    def test_not_a_view_request(self):
        for text in ("timesheet", "fill my timesheet", "submit today's timesheet", "log my timesheet for today",
                     "my tasks", "Protecta - Development - 2h", "my hours on Protecta last week",
                     "my timesheet was rejected why", "Mayur's timesheet last week", "my timesheet 31-02"):
            self.assertIsNone(mts.view_request(text, TODAY), text)

    def test_fill_trigger_still_works(self):
        from services import chat_timesheets as cts
        for text in ("timesheet", "fill my timesheet", "submit today's timesheet"):
            self.assertTrue(cts.timesheet_request(text))
            self.assertIsNone(mts.view_request(text, TODAY))


class CollectTests(unittest.TestCase):
    def test_totals_missing_days_and_rejected(self):
        period = mts.view_request("my timesheet", TODAY)
        rows = [row(date(2026, 12, 14), hours=8, status="Approved"),
                row(date(2026, 12, 16), hours=5),
                row(date(2026, 12, 16), "Plaid", "Testing", 3, "Bank feed retest", "Pending", rejected=1)]
        with mock.patch("utils.date_utils.is_holiday", lambda d: False), \
                mock.patch("utils.date_utils.is_floater_holiday", lambda d, u: False):
            sheet = mts.collect(rows, period, TODAY, 60)
        self.assertEqual(sheet.missing, [date(2026, 12, 15)])        # today is not counted as missing
        self.assertEqual(mts.totals(sheet), [("Approved", 8 * 3600), ("Pending", 5 * 3600), ("Rejected", 3 * 3600)])
        html = mts.to_html(sheet)
        self.assertIn("Total: 13 h", html)
        self.assertIn("Nothing logged on: Tue 15 Dec", html)
        self.assertIn("Rejected", html)
        self.assertIn("Bank feed retest", html)
        card = mts.to_card(sheet)
        self.assertIn("Project - Task", json.dumps(card))

    def test_no_entries(self):
        period = mts.view_request("my timesheet yesterday", TODAY)
        sheet = mts.collect([], period, TODAY, 60)
        self.assertIn("No entries", mts.to_html(sheet))
        self.assertIsNone(mts.to_card(sheet))

    def test_long_period_card_stays_small(self):
        period = mts.view_request("my timesheet last month", TODAY)
        rows = [row(date(2026, 11, d), task=f"Task {i}", hours=2, desc="x" * 200)
                for d in range(1, 31) for i in range(4)]
        sheet = mts.collect(rows, period, TODAY, 60)
        card = mts.to_card(sheet)
        self.assertLessEqual(len(json.dumps(card)), mts.CARD_BUDGET)
        self.assertIn("One row per day", json.dumps(card))
        self.assertIn("One line per day", mts.to_html(sheet))


class AgentMyTimesheetTests(unittest.TestCase):
    def test_reply_reads_only_own_entries(self):
        from tests.test_chat_allocations import AgentTests
        from agents import chat_allocation_agent as ca
        from database.repositories.timesheet_repo import TimesheetRepository
        calls = []

        def entries(self_, user_id, first, last, limit=500):
            calls.append((user_id, first, last))
            return [row(first, hours=8)]

        t = AgentTests("test_plan_and_yes_in_the_same_run")
        with mock.patch.object(TimesheetRepository, "get_user_entries", entries):
            _, teams, client, store = t.run_agent([t.msg("m1", "my timesheet yesterday")], [])
        self.assertEqual(calls, [(60, date(2026, 11, 26), date(2026, 11, 26))])   # TODAY there is 27 Nov
        self.assertIn("Your timesheet yesterday", teams.sent[0][1])
        self.assertIn("Protecta - Development, 8 h", teams.sent[0][1])
        self.assertEqual(client.created, [])
        self.assertEqual([r.status for r in store.of("ChatAllocationMessage")], ["my_timesheet"])


if __name__ == "__main__":
    unittest.main()
