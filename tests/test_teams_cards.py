"""Adaptive Cards in the Teams app: building them, reading a submitted form, and the chat agent's card replies."""

import json
import unittest
from unittest import mock

from services import chat_timesheets as cts
from services import teams_cards as tc
from services.chat_context import plain
from services.teams_sender import SendResult
import tests.test_chat_allocations as tca
import tests.test_chat_timesheets as tct
import tests.test_teams_bot as ttb

TODAY = tca.TODAY


def inputs(card):
    found = []

    def walk(items):
        for i in items:
            if i.get("type", "").startswith("Input."):
                found.append(i)
            walk(i.get("items", []))
    walk(card["body"])
    return {i["id"]: i for i in found}


class CardTests(unittest.TestCase):
    def test_submit_value_round_trip(self):
        text = tc.value_text({"action": "plan_yes"})
        self.assertEqual(tc.parse(text), {"action": "plan_yes"})
        self.assertIsNone(tc.parse("yes"))
        self.assertEqual(plain(text), "(pressed Save on the plan)")       # what the AI sees in the history

    def test_timesheet_card_fields(self):
        lines = [cts.Line(1, "Protecta", 11, "Development", 4 * 3600, "Login fixes"),
                 cts.Line(6, "Leave", 12, "Full - Day Leave", 8 * 3600),
                 cts.Line(9, "Acme", 91, "Support", 0, needs_ticket=True)]
        card = tc.timesheet_card(TODAY, lines, 42)
        fields = inputs(card)
        self.assertEqual(sorted(fields), ["desc_1", "desc_2", "desc_3", "hours_1", "hours_2", "hours_3", "ticket_3"])
        self.assertEqual((fields["hours_1"]["value"], fields["desc_1"]["value"]), (4, "Login fixes"))
        self.assertNotIn("value", fields["hours_3"])                       # no hours yet: empty box
        self.assertIn("Optional", fields["desc_2"]["placeholder"])         # leave: no description needed
        self.assertEqual(card["actions"][0]["data"], {"action": "timesheet_submit", "date": "2026-11-27", "n": 3,
                                                      "sheet": 42})
        self.assertEqual(card["actions"][0]["title"], "Submit timesheet")
        self.assertEqual(tc.timesheet_card(TODAY, lines, 1, mode="draft")["actions"][0]["title"], "Save as Draft")

    def test_plan_card(self):
        from services.chat_allocations import AllocationRow
        rows = [AllocationRow(1, "Protecta", 11, "Development", 7200, "")]
        card = tc.plan_card(TODAY, rows)
        self.assertEqual(card["body"][1]["facts"], [{"title": "Protecta", "value": "Development – 2 h"}])
        self.assertEqual([a["data"]["action"] for a in card["actions"]], ["plan_yes", "plan_no"])

    def test_form_fields_applied(self):
        lines = [cts.Line(1, "Protecta", 11, "Development", 4 * 3600), cts.Line(2, "Minimalist", 21, "Support", 3600)]
        out = cts.from_form(lines, {"hours_1": "2.5", "desc_1": " Login fixes ", "hours_2": 0, "desc_2": "x"})
        self.assertEqual([(l.task_name, l.seconds, l.description) for l in out], [("Development", 9000, "Login fixes")])


class CardTeams(tca.FakeTeams):
    supports_cards = True

    def __init__(self, messages):
        super().__init__(messages)
        self.cards = []

    def send_card(self, to, card, fallback):
        self.cards.append((to, card, fallback))
        return SendResult(True)


class CardFlowTests(tct.ChatFlowTests):
    """The same timesheet flow, in the Teams app: forms instead of typed replies."""

    def say_app(self, text, client=None):
        with mock.patch.object(tca, "FakeTeams", CardTeams):
            from agents import chat_allocation_agent as ca
            self.count = getattr(self, "count", 0) + 1
            client = client or tct.FakeTsClient()
            with mock.patch.object(ca.settings, "timesheet_chat_users", self.users), \
                    mock.patch.object(ca.settings, "timesheet_chat_mode", self.mode), \
                    mock.patch.object(ca.settings, "tasksprint_url", "https://ts.example"), \
                    mock.patch.object(ca.ChatAllocationAgent, "_day_lines",
                                      lambda s, u: (*cts.plan_lines(tct.PLAN, []), [])):
                _, teams, _, _ = self.run_agent([self.msg(f"a{self.count}", text)], [tca.raw(msg=f"a{self.count}")],
                                                client=client, store=self.store)
        return teams, client

    def form(self, **fields):
        return tc.value_text({"action": "timesheet_submit", "date": TODAY.isoformat(), "n": 2, **fields})

    def test_timesheet_form_from_start_to_submitted(self):
        teams, _ = self.say_app("timesheet")
        self.assertEqual(teams.sent, [])                                   # the form takes the place of the text
        to, card, fallback = teams.cards[0]
        self.assertIn("desc_2", inputs(card))
        self.assertIn("Let's fill your timesheet", fallback)
        teams, client = self.say_app(self.form(hours_1=4, desc_1="Login page fixes", hours_2=2,
                                               desc_2="Answered client tickets"))
        self.assertEqual([(e["taskId"], e["duration"]) for e in client.saved[0][2]], [(11, 4 * 3600), (21, 2 * 3600)])
        self.assertIn("Submitted for approval: 2 entries, 6 h", teams.sent[0][1])
        again, client = self.say_app(self.form(desc_1="again"))           # an old form pressed again
        self.assertEqual(client.saved, [])
        self.assertIn("already saved or cancelled", again.sent[0][1])

    def test_incomplete_form_comes_back(self):
        self.say_app("timesheet")
        teams, client = self.say_app(self.form(desc_1="Login page fixes", desc_2="calls"))
        self.assertEqual(client.saved, [])
        card = teams.cards[0][1]
        self.assertTrue(any("Still needed" in b.get("text", "") for b in card["body"]))
        self.assertEqual(inputs(card)["desc_1"]["value"], "Login page fixes")    # what they typed is kept

    def test_old_form_and_cancel(self):
        self.say_app("timesheet")
        teams, _ = self.say_app(tc.value_text({"action": "timesheet_submit", "date": "2026-11-26"}))
        self.assertIn("out of date", teams.sent[0][1])
        teams, _ = self.say_app(tc.value_text({"action": "timesheet_cancel"}))
        self.assertIn("not saved", teams.sent[0][1])
        self.assertEqual(self.sheet().status, "cancelled")

    def test_plan_save_button(self):
        teams, _ = self.say_app("Protecta - Development - 2h")
        self.assertIn("Reply yes to save it", teams.sent[0][1])           # the text with notes stays
        self.assertEqual([a["data"]["action"] for a in teams.cards[0][1]["actions"]], ["plan_yes", "plan_no"])
        with mock.patch.object(tca, "FakeTeams", CardTeams):
            _, teams2, client, _ = self.run_agent([self.msg("s1", tc.value_text({"action": "plan_yes"}))], [],
                                                  store=self.store)
        self.assertEqual([c[0] for c in client.created], [1])
        self.assertIn("Saved your plan", teams2.sent[0][1])

    def test_chat_without_cards_keeps_text(self):
        reply, _ = self.say("timesheet")                                   # the signed-in account's chat
        self.assertIn("Let's fill your timesheet", reply)


class BotCardTests(ttb.Base):
    def test_card_submit_is_stored_as_a_marked_message(self):
        from bot_server.app import handle_activity
        from database.agent_store import BotMessage
        worker = ttb.FakeWorker()
        act = ttb.activity(text="", value={"action": "plan_yes"})
        handle_activity(act, self.factory, self.connector, worker)
        [m] = self.session.query(BotMessage).all()
        self.assertEqual(tc.parse(m.text), {"action": "plan_yes"})
        self.assertEqual(worker.jobs, [("message", "sachin@lst.com")])

    def test_send_card_and_fallback(self):
        from database.agent_store import BotMessage
        self.install()
        bot = ttb.tb.BotSender(self.session, self.connector)
        self.assertTrue(bot.send_card("sachin@lst.com", tc.card([tc.text("hi")]), "<p>Your timesheet</p>").ok)
        _, act = self.connector.sent[0]
        self.assertEqual(act["attachments"][0]["contentType"], tc.CONTENT_TYPE)
        self.assertEqual(self.session.query(BotMessage).one().text, "Your timesheet")
        user = mock.Mock()
        user.send.return_value = SendResult(True)
        routed = ttb.tb.RoutedSender(self.session, bot=bot, user_factory=lambda s: user)
        routed.send_card("other@lst.com", tc.card([]), "<p>text</p>")       # no app: the text instead
        user.send.assert_called_once_with("other@lst.com", "<p>text</p>")

    def test_package_lists_the_prompts(self):
        from bot_server.package import manifest
        commands = [c["title"] for c in manifest(ttb.APP_ID, "1.0.0")["bots"][0]["commandLists"][0]["commands"]]
        self.assertIn("timesheet", commands)


if __name__ == "__main__":
    unittest.main()
