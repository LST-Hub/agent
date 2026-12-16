"""Summaries in Teams instead of email (services/summaries.py)."""

import unittest
from services import summaries

MD = "**3** expected, **1** not posted.\n**Not posted (1)**\n" + summaries.markdown_table(
    ["Person", "Teams reminder"], [["Mayur | Patil", "sent"]])


class FakeEmail:
    def __init__(self, ok=True):
        self.calls, self.ok = [], ok

    def __call__(self, **kw):
        self.calls.append(kw)
        return self.ok


class DeliverTests(unittest.TestCase):
    def run_deliver(self, via, test_to="", reached=None, email_ok=True, fallback=True):
        sent = []

        def teams(to, title, md):
            sent.append((list(to), title))
            return [t for t in to if reached is None or t in reached]
        email = FakeEmail(email_ok)
        out = summaries.deliver(["a@x.com", "b@x.com"], "Plan check", MD, "subj", "<p>x</p>", email,
                                via=via, test_recipient=test_to, teams=teams, fallback=fallback)
        return out, sent, email

    def test_teams_first_email_only_for_people_not_reached(self):
        out, sent, email = self.run_deliver("teams", reached={"a@x.com"})
        self.assertEqual(sent[0][0], ["a@x.com", "b@x.com"])
        self.assertEqual(out, {"teams": ["a@x.com"], "email": ["b@x.com"]})
        self.assertEqual(email.calls[0]["to_email"], ["b@x.com"])

    def test_everyone_reached_means_no_email(self):
        out, _, email = self.run_deliver("teams")
        self.assertEqual(email.calls, [])
        self.assertEqual(out["email"], [])

    def test_test_mode_teams_only_to_tester_and_real_people_keep_email(self):
        out, sent, email = self.run_deliver("teams", test_to="me@x.com")
        self.assertEqual(sent[0][0], ["me@x.com"])
        self.assertIn("[TEST, meant for a@x.com, b@x.com]", sent[0][1])
        self.assertEqual(email.calls[0]["to_email"], ["a@x.com", "b@x.com"])

    def test_fallback_off_never_emails_in_teams_mode(self):
        out, _, email = self.run_deliver("teams", reached={"a@x.com"}, fallback=False)
        self.assertEqual(out, {"teams": ["a@x.com"], "email": []})
        self.assertEqual(email.calls, [])
        out, sent, email = self.run_deliver("teams", test_to="me@x.com", fallback=False)
        self.assertEqual(sent[0][0], ["me@x.com"])
        self.assertEqual(email.calls, [])

    def test_email_mode_never_uses_teams(self):
        out, sent, email = self.run_deliver("email")
        self.assertEqual(sent, [])
        self.assertEqual(out["email"], ["a@x.com", "b@x.com"])

    def test_failed_email_raises(self):
        with self.assertRaises(RuntimeError):
            self.run_deliver("email", email_ok=False)


class RenderTests(unittest.TestCase):
    def test_card_has_title_and_table(self):
        card = summaries.to_card("Plan check", MD)
        self.assertEqual(card["body"][0]["text"], "Plan check")
        self.assertTrue(any(b.get("type") == "Table" for b in card["body"]))

    def test_html_escapes_and_keeps_table(self):
        out = summaries.to_html("Plan <check>", MD)
        self.assertIn("Plan &lt;check&gt;", out)
        self.assertIn("<table>", out)
        self.assertIn("<b>3</b>", out)
        self.assertIn("Mayur / Patil", out)


if __name__ == "__main__":
    unittest.main()
