import unittest
from types import SimpleNamespace
from unittest import mock

from services import chat_timesheets as cts
from services.tasksprint_api import TaskSprintClient, TaskSprintError
import tests.test_chat_allocations as tca

TODAY = tca.TODAY
PLAN = [
    {"allocationId": 901, "projectId": 1, "projectName": "Protecta", "needsTicket": 0, "taskId": 11,
     "taskName": "Development", "seconds": 4 * 3600},
    {"allocationId": 902, "projectId": 2, "projectName": "Minimalist", "needsTicket": 0, "taskId": 21,
     "taskName": "Support", "seconds": 3 * 3600},
]


def upd(line=0, project="", task="", hours=None, description=None, ticket=None, remove=False):
    return {"line": line, "project": project, "task": task, "hours": hours, "description": description,
            "ticket": ticket, "remove": remove}


def no_new(project, task):
    return None, f"no {task}"


class LineTests(unittest.TestCase):
    def test_plan_lines_join_and_skip_what_is_in_the_timesheet(self):
        plan = PLAN + [dict(PLAN[0], allocationId=903, seconds=3600)]
        lines, skipped = cts.plan_lines(plan, done_task_ids=[21])
        self.assertEqual([(l.task_name, l.seconds, l.allocation_id) for l in lines], [("Development", 5 * 3600, 901)])
        self.assertEqual(skipped, ["Minimalist - Support"])

    def test_fill_request_days(self):
        from datetime import date
        today = date(2026, 12, 21)
        cases = {"timesheet": today, "Fill my timesheet": today, "timesheet please": today,
                 "timesheet yesterday": date(2026, 12, 20), "fill yesterday's timesheet": date(2026, 12, 20),
                 "fill Friday's timesheet": date(2026, 12, 18), "timesheet for 16 Dec": date(2026, 12, 16),
                 "log my timesheet of 16-12": date(2026, 12, 16), "submit timesheet 18/12": date(2026, 12, 18)}
        for text, day in cases.items():
            self.assertEqual(cts.fill_request(text, today), day, text)
        for text in ("timesheet last week", "what is a timesheet", "hello"):
            self.assertIsNone(cts.fill_request(text, today), text)

    def test_timesheet_request(self):
        for text in ("timesheet", "Fill my timesheet", "submit today's timesheet", "<p>timesheet please</p>",
                     "log my timesheet for today"):
            self.assertTrue(cts.timesheet_request(text), text)
        for text in ("who hasn't filled timesheet last week", "timesheet gaps of Mayur", "Protecta - Testing - 2h"):
            self.assertFalse(cts.timesheet_request(text), text)

    def test_what_is_still_needed(self):
        lines, _ = cts.plan_lines(PLAN, [])
        lines[0].description = "Login page fixes and review"
        lines[1].description = "calls"
        lines.append(cts.Line(5, "LST Archival", 51, "Data Validation", 0, "Checked the archive counts",
                              needs_ticket=True))
        todo = cts.problems(lines)
        self.assertEqual(len(todo), 3)
        self.assertIn("please write a little more than 'calls'", todo[0])
        self.assertIn("how many hours", todo[1])
        self.assertIn("needs a ticket number", todo[2])
        self.assertFalse(cts.ready(lines))

    def test_leave_and_idle_need_no_description(self):
        lines = [cts.Line(6, "Leave", 12, "Full - Day Leave", 8 * 3600),
                 cts.Line(7, "Idle", 15, "Idle", 3600, "bench"),
                 cts.Line(130, "Accounts", 802, "Idle", 1800),
                 cts.Line(30, "HR Activities", 119, "Employee leave", 3600, "x")]
        self.assertEqual([cts.time_off(l) for l in lines], ["leave", "idle", "idle", ""])
        self.assertEqual(cts.problems(lines), ["4. HR Activities - Employee leave: please write a little more than 'x'"])
        self.assertEqual([e["description"] for e in cts.entries(lines[:3])], ["Full - Day Leave", "bench", "Idle"])
        self.assertIn("Full - Day Leave - 8 h - <i>no description needed</i>", cts.summary_html(TODAY, lines[:1]))
        self.assertTrue(cts.ready(lines[:3]))

    def test_apply_by_number_name_order_and_changes(self):
        lines, _ = cts.plan_lines(PLAN, [])
        got = {"updates": [upd(1, description="Login page fixes"),
                           upd(0, "minimalist", "support", hours=2, description="Answered client tickets")]}
        out, notes = cts.apply(lines, got, no_new)
        self.assertEqual([(l.description, l.seconds) for l in out],
                         [("Login page fixes", 4 * 3600), ("Answered client tickets", 2 * 3600)])
        self.assertEqual(notes, [])
        self.assertEqual(lines[0].description, "")            # the input is not changed
        out, _ = cts.apply(out, {"updates": [upd(2, remove=True)]}, no_new)
        self.assertEqual([l.task_name for l in out], ["Development"])

    def test_same_task_in_two_projects_needs_the_project(self):
        lines = [cts.Line(1, "Protecta", 11, "Testing", 3600), cts.Line(2, "Minimalist", 22, "Testing", 3600)]
        out, notes = cts.apply(lines, {"updates": [upd(0, "", "Testing", description="Regression of login")]}, no_new)
        self.assertIn("more than one project", notes[0])
        out, notes = cts.apply(lines, {"updates": [upd(0, "Minimalist", "testing", description="Regression")]}, no_new)
        self.assertEqual((out[0].description, out[1].description), ("", "Regression"))

    def test_added_work_and_entries(self):
        lines, _ = cts.plan_lines(PLAN[:1], [])
        found = lambda p, t: (cts.Line(5, "LST Archival", 51, "Data Validation"), "")
        out, _ = cts.apply(lines, {"updates": [upd(0, "LST Archival", "Data Validation", 1.5, "Checked counts",
                                                   "AR-12")]}, found)
        self.assertEqual(cts.entries(out)[1], {"projectId": 5, "taskId": 51, "duration": 5400,
                                               "description": "Checked counts", "ticket": "AR-12"})
        self.assertEqual(cts.entries(out)[0]["resourceAllocationId"], 901)

    def test_refused_message_keeps_only_the_reason(self):
        html = cts.refused_html("POST /agent/timesheet: 400 Nothing saved: the person is not on task 'QA'")
        self.assertIn("the person is not on task 'QA'. Nothing was saved", html)


class ClientTests(unittest.TestCase):
    def test_save_timesheet_body_and_audit(self):
        client = TaskSprintClient("https://ts.example", "agent@x.com", "pw")
        calls = []
        client._call = lambda method, path, **kw: calls.append((method, path, kw["json"])) or [
            {"ids": [5001], "status": "Pending"}]
        with mock.patch("services.audit.record") as record:
            got = client.save_timesheet(60, TODAY, [{"projectId": 1, "taskId": 11, "duration": 3600,
                                                     "description": "Login page fixes"}])
        self.assertEqual(got["ids"], [5001])
        self.assertEqual(calls[0][:2], ("POST", "/agent/timesheet"))
        self.assertEqual(calls[0][2]["userId"], 60)
        self.assertEqual(calls[0][2]["date"], "2026-11-27")
        self.assertTrue(calls[0][2]["submit"])
        self.assertEqual(record.call_args[0][0], "tasksprint_timesheet")


class FakeTsClient(tca.FakeClient):
    def __init__(self, refuse=""):
        super().__init__()
        self.saved, self.refuse = [], refuse

    def save_timesheet(self, user_id, day, entries, submit=True):
        if self.refuse:
            raise TaskSprintError(f"POST /agent/timesheet: 400 Nothing saved: {self.refuse}")
        self.saved.append((user_id, day, entries, submit))
        return {"ids": [7000 + i for i in range(len(entries))], "status": "Pending" if submit else "Draft"}


class FakeTsExtractor:
    """Answers by message text."""
    answers = {}

    def __init__(self, *a, **kw):
        pass

    def extract(self, text, lines, context=()):
        return self.answers.get(text, {"about_timesheet": False, "updates": []})


class ChatFlowTests(unittest.TestCase):
    """Sachin (60, sachin@x.com) fills today's timesheet in the Agent chat."""
    test_to, ignore_ids, pm_ids = "", "", ""
    pm_of = set()
    run_agent, msg = tca.AgentTests.run_agent, tca.AgentTests.msg
    users, mode = "sachin@x.com", "submit"

    def setUp(self):
        self.store = tca.FakeStore()
        FakeTsExtractor.answers = {
            "Protecta, Development, login page fixes. Minimalist support: answered client tickets, 2h": {
                "about_timesheet": True,
                "updates": [upd(1, "Protecta", "Development", None, "login page fixes"),
                            upd(2, "Minimalist", "Support", 2, "answered client tickets")]},
            "1. login page fixes": {"about_timesheet": True, "updates": [upd(1, description="login page fixes")]},
        }

    def say(self, text, client=None, hour=18):
        from agents import chat_allocation_agent as ca
        self.count = getattr(self, "count", 0) + 1
        client = client or FakeTsClient()
        with mock.patch.object(ca.settings, "timesheet_chat_users", self.users), \
                mock.patch.object(ca.settings, "timesheet_chat_mode", self.mode), \
                mock.patch.object(ca.settings, "tasksprint_url", "https://ts.example"), \
                mock.patch.object(cts, "OpenAITimesheetExtractor", FakeTsExtractor), \
                mock.patch.object(ca.ChatAllocationAgent, "_day_lines", lambda s, u, store=None, day=None: (*cts.plan_lines(PLAN, []), [])):
            _, teams, _, _ = self.run_agent([self.msg(f"t{self.count}", text, hour=hour)], [], client=client,
                                            store=self.store)
        return teams.sent[0][1] if teams.sent else "", client

    def sheet(self):
        return self.store.of("ChatTimesheetDraft")[-1]

    def test_timesheet_from_start_to_submitted(self):
        prompt, _ = self.say("timesheet")
        self.assertIn("<b>Protecta</b> - Development - 4 h", prompt)
        self.assertIn("Project, Task, description", prompt)
        summary, client = self.say("Protecta, Development, login page fixes. Minimalist support: answered client "
                                   "tickets, 2h")
        self.assertIn("Minimalist</b> - Support - 2 h - answered client tickets", summary)
        self.assertIn("Reply <b>yes</b> to submit these to TaskSprint for approval", summary)
        self.assertEqual(client.saved, [])                     # nothing before yes
        done, client = self.say("yes")
        user_id, day, entries, submit = client.saved[0]
        self.assertEqual((user_id, day, submit), (60, TODAY, True))
        self.assertEqual([(e["taskId"], e["duration"], e["description"]) for e in entries],
                         [(11, 4 * 3600, "login page fixes"), (21, 2 * 3600, "answered client tickets")])
        self.assertIn("Submitted for approval: 2 entries, 6 h", done)
        self.assertIn("https://ts.example/ws/timesheet", done)
        self.assertEqual((self.sheet().status, self.sheet().timesheet_ids), ("submitted", "[7000, 7001]"))
        again, client = self.say("yes")                        # a second yes saves nothing
        self.assertEqual(client.saved, [])

    def test_yes_before_everything_is_there_asks_for_it(self):
        self.say("timesheet")
        self.say("1. login page fixes")
        reply, client = self.say("yes")
        self.assertEqual(client.saved, [])
        self.assertIn("2. Minimalist - Support: what did you do?", reply)

    def test_refused_by_tasksprint_stays_open(self):
        self.say("timesheet")
        self.say("Protecta, Development, login page fixes. Minimalist support: answered client tickets, 2h")
        reply, _ = self.say("yes", FakeTsClient(refuse="the person is not on task 'Support'"))
        self.assertIn("TaskSprint did not save it: the person is not on task 'Support'", reply)
        self.assertEqual(self.sheet().status, "open")

    def test_cancel(self):
        self.say("timesheet")
        reply, client = self.say("cancel")
        self.assertIn("not saved", reply)
        self.assertEqual((self.sheet().status, client.saved), ("cancelled", []))

    def test_other_messages_are_answered_as_usual(self):
        self.say("timesheet")
        reply, _ = self.say("Protecta - Development - 2h")     # not about the timesheet: read as a plan as before
        self.assertNotIn("Your timesheet for", reply)
        self.assertEqual(self.sheet().status, "open")

    def test_draft_mode(self):
        self.mode = "draft"
        self.say("timesheet")
        summary, _ = self.say("Protecta, Development, login page fixes. Minimalist support: answered client "
                              "tickets, 2h")
        self.assertIn("save these as Draft", summary)
        done, client = self.say("yes")
        self.assertFalse(client.saved[0][3])
        self.assertIn("Saved as Draft", done)

    def test_only_switched_on_people(self):
        self.users = "someone@x.com"
        reply, _ = self.say("timesheet")
        self.assertNotIn("Let's fill your timesheet", reply)
        self.assertEqual(self.store.of("ChatTimesheetDraft"), [])


class TeamsPlanTests(unittest.TestCase):
    """No TaskSprint allocation today: the plan Sachin posted in the Teams allocation chat is used."""

    def day_lines(self, posted, allocations=()):
        from agents import chat_allocation_agent as ca
        agent = ca.ChatAllocationAgent(today=TODAY, store=tca.FakeStore())
        ctx = {"member_ids": set(tca.MEMBER), "tasks": tca.TASKS}
        session = mock.MagicMock()
        with mock.patch.object(ca, "get_db_session", lambda: iter([session])), \
                mock.patch.object(ca.ResourceAllocationRepository, "get_user_day_plan", lambda s, u, d: list(allocations)), \
                mock.patch("database.repositories.timesheet_repo.TimesheetRepository.get_user_day_task_ids",
                           lambda s, u, d: []), \
                mock.patch("services.teams_plans.load_plans_safe", lambda a, b: posted), \
                mock.patch.object(ca.ChatAllocationAgent, "_context", lambda s, u: ctx):
            return agent._day_lines(tca.User())

    def test_teams_plan_tasks_matched_to_tasksprint(self):
        posted = [{"userId": 60, "projectId": 1, "projectName": "Protecta", "task": "development", "seconds": 5 * 3600},
                  {"userId": 60, "projectId": 2, "projectName": "Minimalist", "task": "", "seconds": 3600},
                  {"userId": 60, "projectId": 5, "projectName": "LST Archival", "task": "meetings", "seconds": 3600},
                  {"userId": 61, "projectId": 1, "projectName": "Protecta", "task": "", "seconds": 3600}]
        lines, skipped, unclear = self.day_lines(posted)
        self.assertEqual([(l.project_name, l.task_name, l.seconds) for l in lines],
                         [("Protecta", "Development", 5 * 3600), ("Minimalist", "Support", 3600)])
        self.assertEqual(unclear, ["LST Archival (meetings)"])
        html = cts.prompt_html(TODAY, lines, skipped, unclear)
        self.assertIn("could not tell the TaskSprint task: LST Archival (meetings)", html)

    def test_tasksprint_allocations_come_first(self):
        posted = [{"userId": 60, "projectId": 2, "projectName": "Minimalist", "task": "", "seconds": 3600}]
        lines, _, unclear = self.day_lines(posted, allocations=PLAN[:1])
        self.assertEqual(([l.task_name for l in lines], unclear), (["Development"], []))


class EveningPromptTests(unittest.TestCase):
    def run_prompt(self, store, dry_run=False, users="sachin@x.com", chat_users="sachin@x.com", plan=PLAN, done=()):
        from agents import chat_allocation_agent as ca
        teams = tca.FakeTeams([])
        agent = ca.ChatAllocationAgent(dry_run=dry_run, today=TODAY, teams=teams, store=store)
        with mock.patch.object(ca.settings, "timesheet_chat_users", users), \
                mock.patch.object(ca.settings, "chat_allocation_users", chat_users), \
                mock.patch.object(ca, "is_holiday", lambda d: False), \
                mock.patch.object(ca.ChatAllocationAgent, "_load_people",
                                  lambda s, e: [(x, tca.User()) for x in e]), \
                mock.patch.object(ca.ChatAllocationAgent, "_day_lines", lambda s, u, store=None, day=None: (*cts.plan_lines(plan, list(done)), [])):
            results = agent.prompt_timesheets()
        return results, teams

    def test_asks_once_a_day(self):
        store = tca.FakeStore()
        results, teams = self.run_prompt(store)
        self.assertEqual(teams.sent[0][0], "sachin@x.com")
        self.assertIn("Let's fill your timesheet for Fri 27-11-2026", teams.sent[0][1])
        self.assertEqual(store.of("ChatTimesheetDraft")[0].status, "open")
        _, teams2 = self.run_prompt(store)
        self.assertEqual(teams2.sent, [])

    def test_no_plan_still_asked_already_filled_not(self):
        store = tca.FakeStore()
        sent = self.run_prompt(store, plan=[])[1].sent
        self.assertEqual(len(sent), 1)
        self.assertIn("Send your work as", sent[0][1])
        task_ids = [r["taskId"] for r in PLAN]
        self.assertEqual(self.run_prompt(tca.FakeStore(), done=task_ids)[1].sent, [])

    def test_not_asked_dry_run_or_chat(self):
        store = tca.FakeStore()
        results, teams = self.run_prompt(store, dry_run=True)
        self.assertEqual((len(results), teams.sent, store.of("ChatTimesheetDraft")), (1, [], []))
        self.assertEqual(self.run_prompt(store, chat_users="other@x.com")[1].sent, [])


if __name__ == "__main__":
    unittest.main()
