import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from database.agent_store import ChatAllocationMessage
from services import misreads
from services import observability as ob
from tests.test_observability import sqlite_store

T0 = datetime(2026, 12, 14, 15, 10)


def row(mid, text, reply, minutes=0, user=4, status="pm_question"):
    return ChatAllocationMessage(message_id=mid, user_id=user, work_date=date(2026, 12, 14), status=status,
                                 reply=reply, text=text, sent_at=T0 + timedelta(minutes=minutes),
                                 processed_at=T0 + timedelta(minutes=minutes))


class FindTests(unittest.TestCase):
    def test_no_help_repeated_and_error(self):
        rows = [row("a", "Hi please add Sakshi and Shubham to Plaid Project",
                    "<p>There is no open request from me to you that I can do.</p>"),
                row("b", "Hi please add Sakshi and Shubham to Plaid Project in task sprint",
                    "<p>Add <b>Sakshi</b>? Reply yes.</p>", minutes=1),
                row("c", "who is on Protecta", "<p>Poonam, Mayur</p>", minutes=30),
                row("d", "hours of mayur", "<p>Mayur: 40 h</p>", minutes=40),
                row("e", "hours of mayur last week", "<p>Mayur: 38 h</p>", minutes=42),   # a new question
                row("f", "status of protecta", "<p>Sorry, something went wrong</p>", minutes=50, status="error"),
                row("g", "yes", "<p>Done.</p>", minutes=60), row("h", "yes", "<p>Done.</p>", minutes=61),
                row("i", "", "<p>I could not find an answer to that.</p>", minutes=70)]        # old row: no text
        got = misreads.find(rows, {4: "Rutuja Lohokare"})
        self.assertEqual([(g["text"][:20], g["why"]) for g in got],
                         [("status of protecta", "error"), ("Hi please add Sakshi", "no_help")])
        self.assertEqual(got[1]["who"], "Rutuja Lohokare")

    def test_asked_again_without_a_no_help_reply(self):
        rows = [row("a", "remove inactive people from presales", "<p>Presales has 12 members.</p>"),
                row("b", "remove the inactive people from presales project", "<p>Remove 3 people? yes</p>",
                    minutes=2),
                row("c", "remove inactive people from LST Training", "<p>ok</p>", minutes=20)]
        got = misreads.find(rows)
        self.assertEqual([(g["text"], g["why"]) for g in got], [("remove inactive people from presales", "repeated")])
        self.assertEqual(got[0]["who"], "user 4")

    def test_in_the_weekly_summary(self):
        store = sqlite_store()
        s = store()
        s.add_all([row("a", "please add Sakshi to Plaid", "<p>There is no open request from me to you.</p>")])
        s.commit()
        with mock.patch("utils.date_utils.is_holiday", lambda d: False):
            data = ob.collect(7, T0 + timedelta(hours=1), session_factory=store)
        self.assertEqual(len(data["misread"]), 1)
        self.assertIn("Possibly misunderstood chat messages: 1", ob.status_text(data))
        self.assertIn("please add Sakshi to Plaid", ob.status_html(data))
        empty = ob.status_html(ob.collect(7, T0 - timedelta(days=30), session_factory=sqlite_store()))
        self.assertIn("none this week", empty)


if __name__ == "__main__":
    unittest.main()
