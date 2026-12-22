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
import tests.test_pm_changes as tpc

TODAY = tca.TODAY


def inputs(card):
    found = []

    def walk(items):
        for i in items:
            if i.get("type", "").startswith("Input."):
                found.append(i)
            walk(i.get("items", []))
            walk(i.get("columns", []))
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
                                      lambda s, u, store=None, day=None: (*cts.plan_lines(tct.PLAN, []), [])):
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

    def test_earlier_day(self):
        from datetime import timedelta
        day = TODAY - timedelta(days=2)
        teams, _ = self.say_app(f"fill my timesheet for {day:%d-%m-%Y}")
        to, card, fallback = teams.cards[0]
        self.assertIn(f"{day:%d-%m-%Y}", card["body"][0]["text"])
        teams, client = self.say_app(tc.value_text({"action": "timesheet_submit", "date": day.isoformat(), "n": 2,
                                                    "hours_1": 4, "desc_1": "Login page fixes", "hours_2": 2,
                                                    "desc_2": "Answered client tickets"}))
        self.assertEqual(client.saved[0][1], day)                           # saved on that day, not today
        self.assertEqual(self.sheet().work_date, day)

    def test_too_old_or_future_day(self):
        from datetime import timedelta
        teams, _ = self.say_app(f"timesheet for {TODAY - timedelta(days=40):%d-%m-%Y}")
        self.assertIn("up to 7 days back", teams.sent[0][1])
        with mock.patch.dict("os.environ", {"TIMESHEET_CHAT_DAYS_BACK": "60"}):
            teams, _ = self.say_app(f"timesheet for {TODAY - timedelta(days=40):%d-%m-%Y}")
        self.assertEqual(teams.sent, [])                                    # the form came instead
        self.assertEqual(len(teams.cards), 1)
        teams, _ = self.say_app(f"timesheet for {TODAY + timedelta(days=3):%d-%m-%Y}")
        self.assertIn("not future days", teams.sent[0][1])

    def test_add_more_work_keeps_what_was_filled_in(self):
        self.say_app("timesheet")
        teams, client = self.say_app(tc.value_text({"action": "timesheet_more", "date": TODAY.isoformat(), "n": 2,
                                                    "hours_1": 3, "desc_1": "Login page fixes"}))
        self.assertEqual(client.saved, [])                                  # nothing saved yet
        card = teams.cards[0][1]
        self.assertEqual(inputs(card)["desc_1"]["value"], "Login page fixes")
        self.assertEqual(inputs(card)["hours_1"]["value"], 3)
        self.assertEqual(self.sheet().status, "open")

    def test_add_more_work_button(self):
        lines = [cts.Line(1, "Protecta", 11, "Development", 4 * 3600)]
        card = tc.timesheet_card(TODAY, lines, 7, picks=[("1:11", "Protecta – Development")])
        more = [a for a in card["actions"] if a["title"] == "Add more work"]
        self.assertEqual(more[0]["data"]["action"], "timesheet_more")
        self.assertEqual(more[0]["data"]["sheet"], 7)
        self.assertNotIn("Add more work", [a["title"] for a in tc.timesheet_card(TODAY, lines, 7)["actions"]])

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

    def test_reply_keeps_the_order_of_the_messages(self):
        """'my tasks' (a card) then a plan (text + Save card): sent in that order, not all text first."""
        order = []

        class OrderTeams(CardTeams):
            def send(self, to, html_text):
                order.append("text")
                return super().send(to, html_text)

            def send_card(self, to, card, fallback):
                order.append("card:" + card["body"][0]["text"][:10])
                return super().send_card(to, card, fallback)

        with mock.patch.object(tca, "FakeTeams", OrderTeams):
            self.run_agent([self.msg("o1", "my tasks"), self.msg("o2", "Protecta - Development - 2h", hour=11)],
                           [tca.raw(msg="o2")], store=self.store)
        self.assertEqual(order, ["card:Your proje", "text", "card:Your plan "])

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

    def test_manifest_links_to_tasksprint(self):
        from bot_server.package import manifest
        m = manifest(ttb.APP_ID, "1.1.1", tasksprint="https://app.tasksprint.app/")
        self.assertEqual(m["developer"]["websiteUrl"], "https://app.tasksprint.app")
        self.assertEqual(m["developer"]["name"], "LST Consultancy · TaskSprint")
        self.assertLessEqual(len(m["developer"]["name"]), 32)
        self.assertIn("Open TaskSprint: https://app.tasksprint.app", m["description"]["full"])
        self.assertTrue(m["developer"]["privacyUrl"].startswith("https://www.lstconsultancy.com"))
        plain = manifest(ttb.APP_ID, "1.1.1", tasksprint="")
        self.assertEqual(plain["developer"]["websiteUrl"], "https://www.lstconsultancy.com")

    def test_package_lists_the_prompts(self):
        from bot_server.package import manifest
        commands = [c["title"] for c in manifest(ttb.APP_ID, "1.0.0")["bots"][0]["commandLists"][0]["commands"]]
        self.assertIn("timesheet", commands)


if __name__ == "__main__":
    unittest.main()


class PmCardTests(unittest.TestCase):
    def test_pm_request_card(self):
        card = tc.pm_request_card("Poonam posted a plan.", [("Person", "Poonam Shah"), ("Task", "")], 8, "Add them")
        self.assertEqual([a["data"] for a in card["actions"]],
                         [{"action": "pm_add", "request": 8}, {"action": "pm_done", "request": 8}])
        self.assertEqual(card["body"][2]["facts"], [{"title": "Person", "value": "Poonam Shah"}])   # empty left out
        only_done = tc.pm_request_card("x", [], 9)
        self.assertEqual([a["data"]["action"] for a in only_done["actions"]], ["pm_done"])

    def test_project_form_is_filled_from_the_draft(self):
        data = {"name": "Acme Portal", "pm": "Sachin Ubale", "billable": True, "members": ["Poonam Shah"],
                "tasks": [{"name": "Development", "people": ["Mayur", "Poonam"]}, {"name": "Docs", "people": []}],
                "start_date": "2026-11-27"}
        people = [(60, "Sachin Ubale"), (61, "Mayur Malode"), (62, "Poonam Shah")]
        card = tc.project_form_card(data, 5, ["Acme Corp"], ["Fixed billing"], people, ["Client: not given."])
        f = inputs(card)
        self.assertEqual((f["name"]["value"], f["pm"]["value"], f["members"]["value"], f["billable"]["value"]),
                         ("Acme Portal", "60", "62", "yes"))
        self.assertEqual(f["tasks"]["value"], "Development - Mayur, Poonam\nDocs")
        self.assertEqual(f["start_date"]["value"], "2026-11-27")
        self.assertNotIn("value", f["client"])
        self.assertIn("Please fix", card["body"][1]["text"])
        self.assertEqual([a["data"]["action"] for a in card["actions"]], ["project_submit", "project_cancel"])

    def test_form_values_to_draft(self):
        from services import pm_changes as pc
        out = pc.from_form({"name": "Old", "end_date": "2026-12-31"},
                           {"name": " Acme Portal ", "client": "Acme Corp", "pm": "61", "billable": "no",
                            "project_type": "Fixed billing", "start_date": "2026-11-27", "end_date": "",
                            "estimate_hours": "80", "members": "61,62,999",
                            "tasks": "Development - Mayur, Poonam\nTesting: Poonam\nMeetings - all"},
                           {60: "Sachin Ubale", 61: "Mayur Malode", 62: "Poonam Shah"})
        self.assertEqual((out["name"], out["pm"], out["billable"], out["estimate_hours"]),
                         ("Acme Portal", "Mayur Malode", False, 80.0))
        self.assertNotIn("end_date", out)                                  # cleared in the form
        self.assertEqual(out["members"], ["Mayur Malode", "Poonam Shah"])  # unknown id dropped
        self.assertEqual(out["tasks"], [{"name": "Development", "people": ["Mayur", "Poonam"]},
                                        {"name": "Testing", "people": ["Poonam"]},
                                        {"name": "Meetings", "people": ["all"]}])


class FakeApp:
    def __init__(self):
        self.cards = []

    def send_card(self, to, card, fallback):
        self.cards.append((to, card, fallback))
        return SendResult(True)


class PmRequestCardFlow(unittest.TestCase):
    test_to, ignore_ids, pm_ids, pm_of = "", "", "", set()
    run_agent, msg = tca.AgentTests.run_agent, tca.AgentTests.msg
    def test_request_goes_as_a_card_to_a_switched_on_pm_with_the_app(self):
        from agents import chat_allocation_agent as ca
        self.test_to = "sachin@x.com"            # test mode: the request comes to Sachin, whose chat is read
        app, store = FakeApp(), tca.FakeStore()
        with mock.patch.object(ca.settings, "chat_change_pm_ids", "74"), \
                mock.patch.object(ca.ChatAllocationAgent, "_app_sender", staticmethod(lambda s, e: app)):
            _, teams, _, _ = self.run_agent([self.msg("m1")], [tca.raw("Apollo", "Design", 3, msg="m1")], store=store)
        [row] = store.of("ChatPmRequest")
        to, card, fallback = app.cards[0]
        self.assertEqual(to, "sachin@x.com")
        self.assertEqual(card["actions"][0]["data"], {"action": "pm_add", "request": row.id})
        self.assertIn("[TEST, meant for Asha K]", card["body"][1]["text"])
        self.assertIn("Reply <b>add</b>", fallback)
        self.assertTrue(row.success)
        self.assertIn("I have asked the PM, Asha K", teams.sent[-1][1])

    def test_pm_not_switched_on_gets_text(self):
        from agents import chat_allocation_agent as ca
        app = FakeApp()
        with mock.patch.object(ca.ChatAllocationAgent, "_app_sender", staticmethod(lambda s, e: app)):
            _, teams, _, _ = self.run_agent([self.msg("m1")], [tca.raw("Apollo", "Design", 3, msg="m1")])
        self.assertEqual(app.cards, [])
        self.assertIn("posted a work plan", teams.sent[0][1])


class PmButtonsAndProjectForm(unittest.TestCase):
    c = tpc.ChatFlowTests
    test_to, ignore_ids, pm_ids, pm_of, change_ids = c.test_to, c.ignore_ids, c.pm_ids, c.pm_of, c.change_ids
    run_agent, msg, setUp, say, request = c.run_agent, c.msg, c.setUp, c.say, c.request
    def press(self, value, client):
        with mock.patch.object(tca, "FakeTeams", CardTeams):
            return self.say(tc.value_text(value), client)

    def test_add_them_button_does_only_that_request(self):
        self.request(8, "assign:1:testing", "put you on task 'Testing' in Protecta")
        self.request(9, "create:1:soc 2", "add task 'SOC 2' in Protecta for you")
        client = tpc.FakeChangeClient()
        teams = self.press({"action": "pm_add", "request": 8}, client)
        self.assertEqual(client.calls, [("task", 13, [62])])
        self.assertIn("Done in TaskSprint", teams.sent[-1][1])
        again = self.press({"action": "pm_add", "request": 8}, client)          # pressed twice
        self.assertEqual(len(client.calls), 1)
        self.assertIn("no open request", again.sent[-1][1])

    def test_done_button(self):
        self.request(8, "assign:1:development", "put you on task 'Development' in Protecta")
        teams = self.press({"action": "pm_done", "request": 8}, tpc.FakeChangeClient())
        self.assertTrue(teams.sent)

    def test_new_project_form_to_created(self):
        client = tpc.FakeChangeClient()
        with mock.patch.object(tca, "FakeTeams", CardTeams):
            teams = self.say("new project Acme Portal", client)
        form = teams.cards[0][1]
        self.assertEqual(inputs(form)["name"]["value"], "Acme Portal")
        draft = self.store.of("ChatProjectDraft")[0]
        half = self.press({"action": "project_submit", "draft": draft.id, "name": "Acme Portal", "pm": "60",
                           "members": "61"}, client)
        again = half.cards[0][1]
        self.assertIn("Please fix", again["body"][1]["text"])                  # still a form: what is missing
        self.assertEqual(inputs(again)["members"]["value"], "61")
        done = self.press({"action": "project_submit", "draft": draft.id, "name": "Acme Portal",
                           "client": "Acme Corp", "pm": "60", "billable": "yes", "project_type": "Fixed billing",
                           "start_date": "2026-11-27", "estimate_hours": "80", "members": "61,62",
                           "tasks": "Development - Mayur, Poonam\nTesting - Poonam"}, client)
        summary = done.cards[0][1]
        self.assertEqual([a["data"]["action"] for a in summary["actions"]],
                         ["project_create", "project_edit", "project_cancel"])
        self.assertEqual(client.calls, [])                                     # nothing before Create
        created = self.press({"action": "project_create", "draft": draft.id}, client)
        self.assertEqual(client.calls[0], ("create_project", "Acme Portal", 1, 60, 3, (61, 62), True))
        self.assertIn("Created project <b>Acme Portal</b>", created.sent[-1][1])
        late = self.press({"action": "project_create", "draft": draft.id}, client)  # an old card pressed again
        self.assertIn("already created or cancelled", late.sent[-1][1])
        self.assertEqual(len([c for c in client.calls if c[0] == "create_project"]), 1)


class TableAndButtonTests(unittest.TestCase):
    def test_cancel_skips_the_form_checks(self):
        card = tc.project_form_card({}, 5, [], [], [])
        cancel = card["actions"][1]
        self.assertEqual((cancel["data"]["action"], cancel["associatedInputs"]), ("project_cancel", "none"))
        self.assertNotIn("associatedInputs", card["actions"][0])           # Check details sends the fields
        ts = tc.timesheet_card(TODAY, [cts.Line(1, "Protecta", 11, "Development", 3600)], 1)
        self.assertEqual(ts["actions"][-1]["associatedInputs"], "none")

    def test_my_tasks_table(self):
        card = tc.my_tasks_card([("Protecta", ["Development", "Testing"]), ("Apollo", [])])
        self.assertEqual(card["version"], "1.5")
        rows = card["body"][1]["rows"]
        self.assertEqual([[c["items"][0]["text"] for c in r["cells"]] for r in rows],
                         [["Project", "Task"], ["Protecta", "Development"], ["Protecta", "Testing"],
                          ["Apollo", "(no task yet: ask your PM)"]])
        self.assertIsNone(tc.my_tasks_card([]))

    def test_answer_with_a_markdown_table(self):
        answer = ("Hours on Protecta, 01-11-2026 to 27-11-2026:\n| Person | Hours |\n|---|---:|\n"
                  "| Mayur Malode | 40.5 h |\n| **Total** | **40.5 h** |\nAsk for last month too.")
        card = tc.answer_card(answer)
        kinds = [b["type"] for b in card["body"]]
        self.assertEqual(kinds, ["TextBlock", "Table", "TextBlock"])
        tbl = card["body"][1]
        self.assertEqual(tbl["rows"][2]["cells"][1]["items"][0]["text"], "40.5 h")       # ** removed
        self.assertEqual(tbl["rows"][1]["cells"][1]["items"][0]["horizontalAlignment"], "Right")
        self.assertIsNone(tc.answer_card("Mayur logged **8 h**.\n- Protecta: 8 h"))      # no table: text only
        from services.pm_assistant import text_html
        html_text = text_html(answer)
        self.assertIn("<table><tr><th>Person</th><th>Hours</th></tr>", html_text)
        self.assertIn("<p>Ask for last month too.</p>", html_text)

    def test_remove_inactive_wordings(self):
        from services import pm_changes as pc
        self.assertEqual(pc.remove_intent("please remove the inactive users present in Presales project"),
                         (["the inactive users"], "Presales", ""))
        self.assertTrue(pc.is_inactive_group("the inactive users"))
        self.assertEqual(pc.remove_intent("remove inactive members of LST Training proojject")[1],
                         "LST Training proojject")
        self.assertEqual(pc._drop_project_word("LST Training proojject"), "LST Training")
        self.assertEqual(pc._drop_project_word("Presales"), "Presales")
        self.assertIsNone(pc.remove_intent("remove Mayur in Protecta"))     # "in" only for the inactive people


class LongAnswerTests(unittest.TestCase):
    def test_long_table_shows_ten_rows_and_folds_the_rest(self):
        answer = "62 projects\n| Project | Status |\n|---|---|\n" + "\n".join(f"| P{i} | Closed |" for i in range(30))
        body = tc.answer_card(answer)["body"]
        self.assertEqual([b["type"] for b in body], ["TextBlock", "Table", "Container", "ActionSet"])
        self.assertEqual(len(body[1]["rows"]), 11)                     # header + 10
        self.assertFalse(body[2]["isVisible"])
        self.assertEqual(len(body[2]["items"][0]["rows"]), 21)         # header + the other 20
        toggle = body[3]["actions"][0]
        self.assertEqual((toggle["type"], toggle["title"], toggle["targetElements"]),
                         ("Action.ToggleVisibility", "Show all 30", [body[2]["id"]]))

    def test_long_plain_list_is_folded_short_one_is_text(self):
        lines = ["All inactive projects:"] + [f"Project {i}: Inprogress" for i in range(40)] + ["Ask for more."]
        body = tc.answer_card("\n".join(lines))["body"]
        self.assertEqual(body[0]["text"], "All inactive projects:")
        self.assertEqual(body[-1]["text"], "Ask for more.")
        self.assertEqual(body[-2]["actions"][0]["title"], "Show all 40")
        bullets = "Projects:\n" + "\n".join(f"- P{i}" for i in range(20))
        self.assertEqual(tc.answer_card(bullets)["body"][-1]["actions"][0]["title"], "Show all 20")
        self.assertIsNone(tc.answer_card("Two projects:\n- A\n- B"))


class ReplyOrderAndLockTests(unittest.TestCase):
    def test_report_facts_become_a_fact_list(self):
        answer = ("Project report for Protecta:\n- PM: Rutuja Lohokare\n- Status: Inprogress\n- Billable: Yes\n"
                  "- Members: Mayur Malode, Sakshi Kardak\n| Task | Hours |\n|---|---|\n| Development | 2040.9 h |\n"
                  "Ask for a breakdown.")
        body = tc.answer_card(answer)["body"]
        self.assertEqual([b["type"] for b in body], ["TextBlock", "FactSet", "Table", "TextBlock"])
        self.assertEqual(body[1]["facts"][0], {"title": "PM", "value": "Rutuja Lohokare"})

    def test_greeting_from_the_model_is_dropped(self):
        from services.chat_reply import to_html
        self.assertEqual(to_html("Hey Sachin! How can I help with your plan?"), "<p>How can I help with your plan?</p>")
        self.assertEqual(to_html("Hi"), "<p>Hi</p>")

    def test_lock_is_held_on_its_own_connection(self):
        from agents import chat_allocation_agent as ca

        class Conn:
            def __init__(self, log):
                self.log, self.closed = log, False

            def execute(self, sql, params):
                self.log.append((id(self), str(sql).split("(")[0].split()[-1]))
                return mock.Mock(scalar=lambda: True)

            def close(self):
                self.closed = True

        log, conns = [], []

        class Bind:
            dialect = mock.Mock()
            dialect.name = "postgresql"

            def connect(self):
                conns.append(Conn(log))
                return conns[-1]

        store = mock.Mock(bind=Bind())
        agent = ca.ChatAllocationAgent(today=TODAY, teams=object(), client=object(), store=store)
        self.assertTrue(agent._lock(store))
        store.commit()                                   # the session's own connection may change: not the lock's
        self.assertTrue(agent._lock(store, take=False))
        self.assertEqual(len(conns), 1)
        self.assertEqual([c for c, _ in log], [id(conns[0])] * 2)   # lock and unlock on the same connection
        self.assertEqual([s for _, s in log], ["pg_try_advisory_lock", "pg_advisory_unlock"])
        self.assertTrue(conns[0].closed)



class TimesheetPickTests(unittest.TestCase):
    PICKS = [("2:21", "Minimalist – Development"), ("2:22", "Minimalist – Testing"), ("9:90", "Leave – Full - Day Leave")]

    def test_card_without_plan_offers_three_pick_rows_and_submit(self):
        from datetime import date
        from services import teams_cards as tc
        card = tc.timesheet_card(date(2026, 12, 16), [], 5, picks=self.PICKS)
        ids = [i["id"] for c in card["body"] if c.get("type") == "Container" for i in c["items"] if "id" in i]
        self.assertIn("pick_3", ids)
        self.assertEqual(card["actions"][0]["title"], "Submit timesheet")
        choice = next(i for c in card["body"] if c.get("type") == "Container" for i in c["items"]
                      if i.get("id") == "pick_1")
        self.assertEqual(choice["style"], "filtered")

    def test_long_task_list_means_fewer_rows(self):
        from datetime import date
        from services import teams_cards as tc
        import json
        picks = [(f"{i}:{i}", f"Project number {i} – A rather long task name {i}") for i in range(400)]
        card = tc.timesheet_card(date(2026, 12, 16), [], 5, picks=picks)
        self.assertLess(len(json.dumps(card)), 28000)

    def test_picked_rows_become_lines(self):
        from services import chat_timesheets as cts
        picks = {"2:21": cts.Line(2, "Minimalist", 21, "Development"),
                 "2:22": cts.Line(2, "Minimalist", 22, "Testing", needs_ticket=True)}
        lines = cts.add_from_form([cts.Line(2, "Minimalist", 21, "Development", 3600)], {
            "pick_1": "2:21", "newhours_1": "2", "newdesc_1": "built the export screen",
            "pick_2": "2:22", "newhours_2": "3", "newdesc_2": "regression tests", "newticket_2": "MIN-12",
            "pick_3": "9:99", "newhours_3": "1"}, picks)
        self.assertEqual([(l.task_name, l.seconds) for l in lines], [("Development", 7200), ("Testing", 10800)])
        self.assertEqual(lines[1].ticket, "MIN-12")
        self.assertTrue(cts.ready(lines))
