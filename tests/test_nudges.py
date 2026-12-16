"""Approval and description reminders (services/nudges.py, agents/nudge_agent.py)."""

import os
import unittest
from datetime import date
from unittest import mock

from services import nudges
from services.teams_sender import TeamsSignInError
from tests.test_timesheet_reminders import FakeEmail, FakeSender, FakeStore

TODAY = date(2026, 12, 7)


def pending(project, pm_id, pm, user_id, user, oldest, h, pm_active=1):
    return {"projectId": hash(project) % 100, "projectName": project, "pmId": pm_id, "pmName": pm,
            "pmEmail": f"pm{pm_id}@x.com", "pmActive": pm_active, "userId": user_id, "userName": user,
            "oldest": oldest, "entries": 3, "seconds": int(h * 3600)}


ROWS = [
    pending("12NYC", 65, "Varad Khaire", 61, "Sanket Lokhande", date(2026, 11, 3), 20),
    pending("12NYC", 65, "Varad Khaire", 63, "PV Vasanth", date(2026, 11, 10), 15.5),
    pending("TrueCore", 65, "Varad Khaire", 61, "Sanket Lokhande", date(2026, 11, 17), 8),
    pending("Protecta", 70, "Rutuja Lohokare", 62, "Rushikesh Sonawane", date(2026, 10, 1), 100),
    pending("Protecta", 70, "Rutuja Lohokare", 99, "Ignored Person", date(2026, 9, 1), 50),      # IGNORE_ID
    pending("Old", 71, "Left PM", 61, "Sanket Lokhande", date(2026, 11, 1), 5, pm_active=0),    # PM left
    pending("No PM", None, None, 61, "Sanket Lokhande", date(2026, 11, 1), 5),
    pending("Skipped", 72, "Skipped PM", 61, "Sanket Lokhande", date(2026, 11, 1), 5),
    pending("12NYC", 65, "Varad Khaire", 65, "Varad Khaire", date(2026, 9, 1), 19.5),             # own hours
]


def entry(uid, name, project, task, h, description, status="Pending"):
    return {"userId": uid, "userName": name, "projectName": project, "taskName": task, "seconds": int(h * 3600),
            "description": description, "status": status, "date": TODAY}


ENTRIES = [
    entry(61, "Sanket Lokhande", "12NYC", "Development", 3, ""),
    entry(61, "Sanket Lokhande", "12NYC", "Testing", 2, "done"),
    entry(61, "Sanket Lokhande", "TrueCore", "Development", 3, "NSPHASEII-49 fixed the invoice PDF layout"),
    entry(63, "PV Vasanth", "Leave", "Leave", 8, ""),                      # leave: no description needed
    entry(62, "Rushikesh Sonawane", "Protecta", "Support", 8, "Ticket 123: user access fixed and tested"),
    entry(99, "Ignored Person", "Protecta", "Support", 8, ""),             # IGNORE_ID
    entry(64, "Bench Person", "Idle", "Idle", 8, "idle"),                   # Idle: only with include_idle
]


class ApprovalTests(unittest.TestCase):
    def test_backlogs_per_pm(self):
        backlogs = nudges.pm_backlogs(ROWS, ignore_ids=[99], skip_pm_ids={72: 'x'})
        self.assertEqual([(b.pm_name, b.seconds / 3600, b.skipped) for b in backlogs],
                         [("Rutuja Lohokare", 100, ""), ("Varad Khaire", 43.5, ""), ("Skipped PM", 5, "x")])
        varad = backlogs[1]                                                 # his own 19.5 h not counted
        self.assertEqual(varad.oldest, date(2026, 11, 3))
        self.assertEqual(varad.projects["12NYC"]["seconds"] / 3600, 35.5)
        self.assertEqual(varad.projects["12NYC"]["oldest"], date(2026, 11, 3))

    def test_message(self):
        varad = nudges.pm_backlogs(ROWS, [99], {72: 'on IGNORE_ID'})[1]
        n = nudges.approval_nudges([varad], "https://ts/ws/approvals", {65: "varad@office.com"})[0]
        self.assertEqual(n.email, "varad@office.com")                      # active_emp.json wins
        self.assertIn("Hi Varad, <b>43.5 h</b>", n.html)
        self.assertIn("oldest from 03-11-2026", n.html)
        self.assertIn("12NYC: <b>35.5 h</b> since 03-11 (Sanket 20 h, PV 15.5 h)", n.html)
        self.assertIn('href="https://ts/ws/approvals"', n.html)
        self.assertLess(n.html.index("12NYC"), n.html.index("TrueCore"))   # largest project first
        self.assertEqual(n.summary, "43.5 h waiting, oldest 03-11-2026, 2 project(s)")

    def test_summary_email(self):
        backlogs = nudges.pm_backlogs(ROWS, [99], {72: 'on IGNORE_ID'})
        items = nudges.approval_nudges(backlogs, "", {})
        items[0].status = "Teams sent"
        self.assertEqual(len(items), 2)                                      # no message to the skipped PM
        body = nudges.approval_summary_html(backlogs, items, date(2026, 9, 8), date(2026, 12, 4))
        self.assertIn("<b>148.5 h</b> across 3 PM(s)", body)
        self.assertIn("not sent: on IGNORE_ID", body)
        self.assertIn("<td>Rutuja Lohokare</td><td align='right'>100</td>", body)
        self.assertIn("Teams sent", body)


class DescriptionTests(unittest.TestCase):
    def test_short_or_missing_only(self):
        by_user = nudges.short_entries(ENTRIES, ignore_ids=[99])
        self.assertEqual(list(by_user), [61])
        self.assertEqual([e["taskName"] for e in by_user[61]], ["Development", "Testing"])
        self.assertEqual(sorted(nudges.short_entries(ENTRIES, [99], include_idle=True)), [61, 64])

    def test_message(self):
        n = nudges.description_nudges(nudges.short_entries(ENTRIES, [99]), TODAY, {}, {61: "sanket@x.com"})[0]
        self.assertEqual((n.name, n.email), ("Sanket Lokhande", "sanket@x.com"))
        self.assertIn("for Mon 07-12-2026", n.html)
        self.assertIn("12NYC / Development, 3 h: no description", n.html)
        self.assertIn('12NYC / Testing, 2 h: only "done"', n.html)
        self.assertNotIn("TrueCore", n.html)
        self.assertEqual(n.summary, "2 entries, 5 h")


@mock.patch.dict(os.environ, {"EMAIL_FALLBACK": "on"})
class SendTests(unittest.TestCase):
    def items(self):
        return [nudges.Nudge(1, "A Person", "a@x.com", "<p>hi A</p>", subject="S"),
                nudges.Nudge(2, "B Person", "b@x.com", "<p>hi B</p>", subject="S"),
                nudges.Nudge(3, "C Person", "", "<p>hi C</p>", subject="S")]

    def send(self, items, store, sender=None, test="", email=None, error=None):
        def make(_):
            if error:
                raise error
            return sender
        return nudges.send(items, TODAY, "teams_x", test_recipient=test, email_service=email,
                           store_factory=lambda: store, sender_factory=make)

    def test_sends_once_per_day_and_emails_teams_failures(self):
        store, sender, email = FakeStore(), FakeSender(fail_for={"b@x.com"}), FakeEmail()
        items = self.items()
        self.send(items, store, sender, email=email)
        self.assertEqual([i.status for i in items],
                         ["Teams sent", "Teams failed (not found); email sent", "no email address"])
        self.assertEqual([to for to, _, _ in email.sent], ["b@x.com"])
        again = self.items()
        self.send(again, store, FakeSender(), email=FakeEmail())
        self.assertEqual(again[0].status, "already sent today")
        self.assertEqual(again[1].status, "Teams sent")                     # the failed one is tried again

    def test_test_mode_marks_and_limits(self):
        store, sender = FakeStore(), FakeSender()
        items = self.items() + [nudges.Nudge(4, "D", "d@x.com", "x")]
        note = self.send(items, store, sender, test="me@x.com")
        self.assertEqual([to for to, _ in sender.sent], ["me@x.com"] * 3)
        self.assertTrue(sender.sent[0][1].startswith("<b>[TEST, meant for A Person &lt;a@x.com&gt;]</b><br>"))
        self.assertIn("not sent (limit 3)", items[3].status)
        self.assertIn("TEST MODE", note)
        self.assertTrue(all(l.kind == "teams_x_test" for l in store.logs))  # real log untouched

    def test_login_problem(self):
        email = FakeEmail()
        items = self.items()
        self.send(items, FakeStore(), email=email, error=TeamsSignInError("expired"))
        self.assertEqual(items[0].status, "Teams login problem; email sent")
        test_items = self.items()
        self.send(test_items, FakeStore(), email=FakeEmail(), test="me@x.com", error=TeamsSignInError("expired"))
        self.assertEqual(test_items[0].status, "Teams login problem; test mode, nothing sent")

    def test_nothing_to_send(self):
        self.assertEqual(nudges.send([], TODAY, "teams_x"), "Nothing to send.")


class AgentTests(unittest.TestCase):
    def test_approval_agent_skips_and_summarises(self):
        from agents import nudge_agent as na
        sent, email = [], FakeEmail()
        with mock.patch.object(na.TimesheetRepository, "get_pending_approval_totals",
                               lambda s, a, b: sent.append((a, b)) or ROWS), \
                mock.patch.object(na, "get_db_session", lambda: iter([mock.MagicMock()])), \
                mock.patch.object(na.settings, "get_ignore_id_list", lambda: [99, 70]), \
                mock.patch.object(na.settings, "get_chat_pm_ids", lambda: [70]), \
                mock.patch.object(na.settings, "get_followup_ignore_pm_ids", lambda: [72]), \
                mock.patch.object(na.settings, "get_pm_email", lambda: ["boss@x.com"]), \
                mock.patch.object(na.settings, "tasksprint_url", "https://ts/"), \
                mock.patch.object(na.nudges, "load_active_emp", lambda: {}):
            def fake_send(items, today, kind, test_recipient, email_service):
                for i in items:
                    i.status = "Teams sent"
                return "ok"
            items = na.ApprovalReminderAgent(dm_to="", today=TODAY, email_service=email, send=fake_send).run()
        self.assertEqual(sent, [(date(2026, 9, 8), date(2026, 12, 4))])    # 90 days back, last 2 days left out
        self.assertEqual([i.name for i in items], ["Rutuja Lohokare", "Varad Khaire"])  # 70 on IGNORE_ID but CHAT_PM_IDS
        self.assertIn('href="https://ts/ws/approvals"', items[0].html)
        self.assertEqual(email.sent[0][0], ["boss@x.com"])
        self.assertIn("not sent: in FOLLOWUP_IGNORE_PM_IDS", email.sent[0][2])   # Skipped PM still in the summary

    def test_description_agent_dry_run(self):
        from agents import nudge_agent as na
        users = [mock.Mock(id=61, email="sanket@x.com")]
        with mock.patch.object(na.TimesheetRepository, "get_entries", lambda s, a, b, limit: ENTRIES), \
                mock.patch("database.repositories.user_repo.UserRepository.get_active_users", lambda s: users), \
                mock.patch.object(na, "get_db_session", lambda: iter([mock.MagicMock()])), \
                mock.patch.object(na.settings, "get_ignore_id_list", lambda: [99]), \
                mock.patch.object(na.nudges, "load_active_emp", lambda: {}), \
                mock.patch("builtins.print"):
            items = na.DescriptionReminderAgent(dry_run=True, day=TODAY).run()
        self.assertEqual([(i.name, i.email) for i in items], [("Sanket Lokhande", "sanket@x.com")])


if __name__ == "__main__":
    unittest.main()
