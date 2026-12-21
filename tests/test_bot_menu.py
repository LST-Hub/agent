import json
import unittest
from unittest import mock

from services import bot_menu as bm
from tests import test_chat_allocations as tca
from tests import test_pm_changes as tpc
from tests.test_teams_cards import CardTeams


def commands(card) -> list:
    return [a["data"]["msteams"]["value"] for b in card["body"] if b.get("type") == "ActionSet" for a in b["actions"]]


class MenuTests(unittest.TestCase):
    def test_menu_words(self):
        for text in ("menu", "Menu", "help", "HELP!", "commands", "what can you do?", "show me the menu", "options"):
            self.assertTrue(bm.is_menu_request(text), text)
        for text in ("my tasks", "help me fill my timesheet", "Protecta - Testing - 4h", "menu for Plaid", ""):
            self.assertFalse(bm.is_menu_request(text), text)

    def test_each_role_gets_its_own_buttons(self):
        employee = bm.for_person("Rohan Shinde", "employee", True, False, False)[0]
        pm = bm.for_person("Pranali Pawar", "pm", True, True, True)[0]
        manager = bm.for_person("Rahul X", "manager", False, False, True)[0]
        self.assertEqual(commands(employee), ["my tasks", "timesheet", "timesheet yesterday", "my timesheet",
                                             "my timesheet last week"])
        self.assertIn("team today", commands(pm))
        self.assertIn("pending approvals on my projects", commands(pm))
        self.assertIn("new project", commands(pm))
        self.assertNotIn("management report", commands(pm))
        self.assertEqual(commands(manager)[0], "management report")
        self.assertNotIn("timesheet", commands(manager))           # not a TIMESHEET_CHAT_USERS person
        self.assertNotIn("timesheet yesterday", commands(manager))
        self.assertIn("new user", commands(manager))
        self.assertNotIn("new project", commands(manager))          # not a CHAT_CHANGE_PM_IDS PM

    def test_buttons_send_the_command_as_the_person(self):
        card = bm.for_person("Rohan", "employee", False, False, False)[0]
        button = next(b for b in card["body"] if b.get("type") == "ActionSet")["actions"][0]
        self.assertEqual(button, {"type": "Action.Submit", "title": "My tasks",
                                  "data": {"msteams": {"type": "imBack", "value": "my tasks"}}})

    def test_open_tasksprint(self):
        with mock.patch.object(bm, "tasksprint_link", lambda: "https://ts.example"):
            card, text = bm.for_person("Rohan", "employee", False, False, False)
        self.assertEqual(card["actions"], [{"type": "Action.OpenUrl", "title": "Open TaskSprint",
                                            "url": "https://ts.example"}])
        self.assertIn('href="https://ts.example"', text)
        with mock.patch.object(bm, "tasksprint_link", lambda: ""):
            self.assertNotIn("actions", bm.for_person("Rohan", "employee", False, False, False)[0])

    def test_quick_replies_are_three_and_end_with_menu(self):
        for role in bm.ROLES:
            quick = bm.suggestions(role)
            self.assertLessEqual(len(quick), 3)
            self.assertEqual(quick[-1]["value"], "menu")
            self.assertTrue(all(a["type"] == "imBack" for a in quick))
        self.assertEqual(bm.suggestions("manager")[0]["value"], "management report")

    def test_quick_replies_can_be_turned_off(self):
        with mock.patch.dict("os.environ", {"BOT_SUGGESTIONS": "off"}):
            self.assertFalse(bm.suggestions_on())
        self.assertTrue(bm.suggestions_on())


class SuggestTeams(CardTeams):
    def __init__(self, messages):
        super().__init__(messages)
        self.suggested = []

    def suggest(self, to, actions):
        self.suggested.append((to, [a["value"] for a in actions]))


class AppFlowTests(unittest.TestCase):
    """Sachin (60) is the PM of Protecta and a CHAT_CHANGE_PM_IDS PM (the PM-changes chat tests' setup)."""
    c = tpc.ChatFlowTests
    test_to, ignore_ids, pm_ids, pm_of, change_ids = c.test_to, c.ignore_ids, c.pm_ids, c.pm_of, c.change_ids
    run_agent, msg = c.run_agent, c.msg

    def setUp(self):
        tpc.ChatFlowTests.setUp(self)

    def say(self, text, teams_class=SuggestTeams):
        with mock.patch.object(tca, "FakeTeams", teams_class):
            return tpc.ChatFlowTests.say(self, text, None)

    def test_menu_in_the_app_is_the_pm_card(self):
        teams = self.say("menu")
        (_, card, fallback), = teams.cards
        self.assertIn("team today", commands(card))
        self.assertIn("new project", commands(card))
        self.assertIn("team today", fallback)
        self.assertEqual(teams.sent, [])                            # only the card (it says the same)
        self.assertEqual(teams.suggested, [("sachin@x.com", ["team today", "pending approvals on my projects",
                                                             "menu"])])

    def test_every_app_reply_carries_the_quick_replies(self):
        teams = self.say("thanks")
        self.assertEqual(teams.suggested[0][1][-1], "menu")

    def test_chat_without_cards_keeps_the_text_help(self):
        teams = self.say("menu", teams_class=tca.FakeTeams)
        self.assertNotIn("Tap a button", " ".join(t for _, t in teams.sent))


if __name__ == "__main__":
    unittest.main()


class GreetingTests(unittest.TestCase):
    def test_hi_and_hello_open_the_menu(self):
        for text in ("hi", "Hi!", "hello", "Hey", "good morning", "hi LST Ops"):
            self.assertTrue(bm.is_menu_request(text), text)
        for text in ("hi please add Sachin to Plaid", "hiring plan", "hello, what is my plan today"):
            self.assertFalse(bm.is_menu_request(text), text)

    def test_second_greeting_is_dropped(self):
        from services.chat_allocations import drop_greeting
        self.assertEqual(drop_greeting("<p>Hi Sachin \u2014 I can help with TaskSprint.</p>"),
                         "<p>I can help with TaskSprint.</p>")
        self.assertEqual(drop_greeting("<p>Hi Sachin,</p><p>Your plan</p>"), "<p>Your plan</p>")
        self.assertEqual(drop_greeting("Hello Rutuja, here it is"), "Here it is")
        for text in ("<p>Highlights of the week</p>", "<p>Here is your plan</p>", ""):
            self.assertEqual(drop_greeting(text), text)
