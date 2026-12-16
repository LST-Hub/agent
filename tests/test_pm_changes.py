import unittest
from unittest import mock

from services import pm_changes as pc
from services.chat_intent import Intent
from services.tasksprint_api import TaskSprintClient, TaskSprintError
from tests import test_chat_allocations as tca
from tests.test_chat_allocations import TODAY, FakeIntents, FakeResponse


class Person:
    def __init__(self, uid, name):
        self.id, self.name, self.email = uid, name, f"u{uid}@x.com"


CLIENTS = [{"id": 1, "name": "Acme Corp"}, {"id": 2, "name": "Acme Labs"}, {"id": 3, "name": "Protecta Inc"}]
TYPES = [{"id": 1, "name": "Fixed billing"}, {"id": 2, "name": "Time and Material"}]
STATUSES = [{"id": 2, "name": "Not Started"}, {"id": 3, "name": "Inprogress"}]
PROJECTS = [{"id": 1, "name": "Protecta", "clientId": 3, "active": 1}]
USERS = [Person(60, "Sachin Ubale"), Person(61, "Mayur Malode"), Person(62, "Poonam Shah")]


class WordingTests(unittest.TestCase):
    def test_approve_replies(self):
        self.assertEqual(pc.approve_intent("add"), [])
        self.assertEqual(pc.approve_intent("Yes, add him"), [])
        self.assertEqual(pc.approve_intent("go ahead"), [])
        self.assertEqual(pc.approve_intent("add Sachin"), ["sachin"])
        self.assertEqual(pc.approve_intent("add sachin to testing"), ["sachin"])
        self.assertEqual(pc.approve_intent("please add Mayur and Poonam"), ["mayur", "poonam"])
        self.assertIsNone(pc.approve_intent("add me to Archival - Data Validation"))
        self.assertIsNone(pc.approve_intent("added him"))           # "done": the PM did it
        self.assertIsNone(pc.approve_intent("Protecta - Development - 2h"))

    def test_new_project_wording(self):
        self.assertEqual(pc.new_project_name("new project Acme Portal"), "Acme Portal")
        self.assertEqual(pc.new_project_name("Create a new project called SOC 2 Audit"), "SOC 2 Audit")
        self.assertEqual(pc.new_project_name("create new project as OPS AGENT TESTING"), "OPS AGENT TESTING")
        self.assertEqual(pc.new_project_name("new project with name Acme"), "Acme")
        self.assertEqual(pc.new_project_name("create project"), "")
        self.assertIsNone(pc.new_project_name("how is the project going"))

    def test_task_from_request_text(self):
        self.assertEqual(pc.task_from_what("add task 'SOC 2' in LST Activities for you"), "SOC 2")

    def test_pm_message_offers_add_only_when_the_agent_reads_their_chat(self):
        from services.chat_allocations import ANY_TASK, ASSIGN_TASK, PmRequest, pm_message_html
        req = PmRequest(ASSIGN_TASK, 1, "Protecta", task="Testing")
        self.assertIn("Reply <b>add</b> (or <b>add Poonam</b>)", pm_message_html("Asha K", "Poonam Shah", TODAY, req,
                                                                              can_reply=True))
        self.assertNotIn("Reply <b>add</b>", pm_message_html("Asha K", "Poonam Shah", TODAY, req))
        self.assertNotIn("Reply <b>add</b>", pm_message_html("Asha K", "Poonam Shah", TODAY,
                                                             PmRequest(ANY_TASK, 1, "Protecta"), can_reply=True))

    def test_keywords_route_pm_messages(self):
        from services.pm_commands import keyword_intent
        self.assertEqual(keyword_intent("add Sachin", True).intent, "approve")
        self.assertEqual(keyword_intent("add Sachin", True).people, ["sachin"])
        self.assertIsNone(keyword_intent("add Sachin", False))      # employees cannot approve
        k = keyword_intent("new project Acme Portal", True)
        self.assertEqual((k.intent, k.project), ("new_project", "Acme Portal"))
        self.assertEqual(keyword_intent("done", True).intent, "done")


class DraftTests(unittest.TestCase):
    def resolve(self, data):
        return pc.resolve(data, CLIENTS, USERS, TYPES, STATUSES, PROJECTS, TODAY)

    def test_merge_adds_and_replaces(self):
        dev, qa = {"name": "Dev", "people": ["Mayur"]}, {"name": "QA", "people": []}
        d = pc.merge({"name": "X", "members": ["Mayur"]}, {"client": "Acme Corp", "members": ["Poonam"],
                                                            "members_mode": "add", "tasks": [dev, qa],
                                                            "tasks_mode": "replace", "billable": False})
        self.assertEqual((d["client"], d["members"], d["tasks"], d["billable"]),
                         ("Acme Corp", ["Mayur", "Poonam"], [dev, qa], False))
        d = pc.merge(d, {"tasks": [{"name": "qa", "people": ["Poonam"]}], "tasks_mode": "add"})
        self.assertEqual(d["tasks"][1]["people"], ["Poonam"])                     # people added to QA
        d = pc.merge(d, {"tasks": [{"name": "Dev", "people": ["Poonam"]}], "tasks_mode": "update"})
        self.assertEqual(d["tasks"][0]["people"], ["Poonam"])                     # only Poonam on Dev now
        d = pc.merge(d, {"tasks": [{"name": "QA", "people": []}], "tasks_mode": "remove",
                         "members": [], "members_mode": "none"})
        self.assertEqual(([t["name"] for t in d["tasks"]], d["members"]), (["Dev"], ["Mayur", "Poonam"]))

    def test_each_task_needs_its_people(self):
        r = self.resolve({"name": "Acme Portal", "members": ["Mayur", "Poonam"],
                          "tasks": [{"name": "Development", "people": ["Mayur"]},
                                    {"name": "Meetings", "people": ["all"]}, {"name": "Testing", "people": []}]})
        self.assertEqual([u.name for u in r.task_people["Development"]], ["Mayur Malode"])
        self.assertEqual([u.name for u in r.task_people["Meetings"]], ["Mayur Malode", "Poonam Shah"])
        self.assertTrue(any("who works on Testing" in m for m in r.missing))
        self.assertIn("<b>Testing</b>: nobody yet", pc.summary_html(r))

    def test_missing_and_problems(self):
        r = self.resolve({"name": "Protecta", "client": "Acme", "pm": "Sachin"})
        self.assertIn("Members", r.missing)
        self.assertTrue(any("already exists" in p for p in r.problems))
        self.assertTrue(any("could be: Acme Corp, Acme Labs" in p for p in r.problems))
        self.assertFalse(r.ready)

    def test_ready_draft(self):
        r = self.resolve({"name": "Acme Portal", "client": "acme corp", "pm": "Sachin", "billable": True,
                          "project_type": "time and material", "start_date": "2026-12-01",
                          "members": ["Mayur"], "estimate_hours": 40,
                          "tasks": [{"name": "Development", "people": ["Mayur", "Poonam"]}]})
        self.assertTrue(r.ready, r.problems + r.missing)
        self.assertEqual((r.client["id"], r.pm.id, r.project_type["id"], r.status["name"]),
                         (1, 60, 2, "Not Started"))     # starts after TODAY
        self.assertIn("Reply yes to create it", pc.summary_html(r))
        self.assertEqual([m.name for m in r.members], ["Mayur Malode", "Poonam Shah"])   # task people are members


class ContextTests(unittest.TestCase):
    def test_whole_day_within_the_size_limit(self):
        from types import SimpleNamespace
        from services.chat_context import day_context
        msgs = [SimpleNamespace(sender="A", text=f"<p>message {i}</p>") for i in range(100)]
        self.assertEqual(len(day_context(msgs)), 100)                     # a normal day: everything
        kept = day_context(msgs, per_message=20, budget=100)
        self.assertEqual([t for _, t in kept][-1], "message 99")          # the newest are kept
        self.assertLess(len(kept), 100)


class SeqHttp:
    """TaskSprint session that answers the API calls in order (login is faked)."""

    def __init__(self, responses):
        self.cookies, self.calls, self.responses = {"__Secure-next-auth.session-token": "jwt"}, [], list(responses)

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.responses.pop(0)


class ClientChangeTests(unittest.TestCase):
    def client(self, responses):
        c = TaskSprintClient("https://ts.example", "agent@x.com", "pw", http=SeqHttp(responses))
        c.logged_in = True
        return c

    def test_add_task_users_sends_the_task_back_with_the_new_person(self):
        task = {"id": 13, "name": "Testing", "description": None, "priorityId": 2, "taskTypeId": None, "statusId": 3,
                "startDate": "2026-11-01T00:00:00.000Z", "estimatedEndDate": None, "actualEndDate": None,
                "estimatedTime": 3600, "billable": True, "active": True,
                "taskUsers": [{"user": {"id": 61, "name": "Mayur Malode"}}]}
        c = self.client([FakeResponse(200, {"success": True, "data": [task]}),
                         FakeResponse(200, {"success": True, "data": [task]})])
        with mock.patch("services.audit.record"):
            self.assertTrue(c.add_task_users(13, [62]))
        method, url, kw = c.http.calls[-1]
        self.assertEqual((method, url), ("PUT", "https://ts.example/api/v1/task/13"))
        body = kw["json"]
        self.assertEqual([u["value"] for u in body["assignedUsers"]], [61, 62])
        self.assertEqual((body["taskName"], body["statusId"], body["startDate"], body["estimatedTime"]),
                         ("Testing", 3, "2026-11-01T00:00:00.000Z", 3600))

    def test_nothing_to_add(self):
        task = {"id": 13, "name": "Testing", "taskUsers": [{"user": {"id": 62, "name": "Poonam"}}]}
        c = self.client([FakeResponse(200, {"success": True, "data": [task]})])
        self.assertFalse(c.add_task_users(13, [62]))
        self.assertEqual(len(c.http.calls), 1)          # no PUT

    def test_refused_edit(self):
        c = self.client([FakeResponse(403, {"success": False, "message": "You do not have access to view this task"})])
        with self.assertRaises(TaskSprintError) as cm:
            c.add_task_users(13, [62])
        self.assertTrue(pc.is_access_error(cm.exception))


class FakeChangeClient:
    def __init__(self, refuse=False):
        self.calls, self.refuse = [], refuse

    def _do(self, *call):
        if self.refuse:
            raise TaskSprintError("GET /task/13: 403 You do not have access to view this task")
        self.calls.append(call)
        return True

    def add_task_users(self, task_id, user_ids):
        return self._do("task", task_id, user_ids)

    def add_project_users(self, project_id, user_ids):
        return self._do("project", project_id, user_ids)

    def remove_task_users(self, task_id, user_ids):
        return self._do("remove_task", task_id, list(user_ids))

    def remove_project_users(self, project_id, user_ids):
        return self._do("remove_project", project_id, list(user_ids))

    def set_project_active(self, project_id, active):
        return self._do("activate" if active else "deactivate", project_id)

    project = {"name": "Protecta", "statusId": 4, "pmId": 60, "projectTypeId": 1, "estimatedTime": 0,
               "billable": False, "projectUsers": [{"user": {"id": 61}}]}

    def get_project(self, project_id):
        return dict(self.project)

    @staticmethod
    def project_body(p):
        from services.tasksprint_api import TaskSprintClient
        return TaskSprintClient.project_body(p)

    def update_project(self, project_id, changes):
        self._do("update_project", project_id, dict(changes))
        return {}

    def create_allocation(self, project_id, day, tasks, notify=True):
        self._do("allocate", project_id, day.isoformat(), [(t["employeeId"], t["taskId"], t["seconds"]) for t in tasks])

    def delete_allocation(self, allocation_id):
        return self._do("delete_allocation", allocation_id)

    def review_timesheets(self, ids, approve, note="", email_rows=()):
        return self._do("review", list(ids), approve, note, len(list(email_rows)))

    def get_user(self, user_id):
        return {"name": "Poonam Shah", "firstName": "Poonam", "lastName": "Shah", "designation": "Developer",
                "supervisorId": 60, "departmentId": 1, "roleId": 2, "type": "Employee", "active": True,
                "workCalendarId": 1, "billableCost": None, "billableRate": None, "image": None}

    @staticmethod
    def user_body(u):
        from services.tasksprint_api import TaskSprintClient
        return TaskSprintClient.user_body(u)

    def update_user(self, user_id, changes):
        self._do("update_user", user_id, dict(changes))
        return {}

    def create_client(self, name, email="", phone="", country="", address="", notes=""):
        self._do("create_client", name, email, phone, country)
        return {"id": 77}

    def set_client_active(self, client_id, active):
        return self._do("client_active", client_id, active)

    def get_task(self, task_id):
        return {"name": {11: "Development", 13: "Testing"}[task_id], "statusId": 3, "priorityId": None,
                "taskTypeId": None, "estimatedTime": 0, "billable": False, "active": True,
                "taskUsers": [{"user": {"id": 62}}]}

    @staticmethod
    def task_body(t):
        from services.tasksprint_api import TaskSprintClient
        return TaskSprintClient.task_body(t)

    def update_task(self, task_id, changes):
        self._do("update_task", task_id, dict(changes))
        return {}

    def create_task(self, project_id, name, status_id, user_ids, billable=None):
        self._do("create_task", project_id, name, status_id, tuple(user_ids))
        return {"id": 99}

    def create_project(self, name, client_id, pm_id, status_id, user_ids, billable, **kw):
        self._do("create_project", name, client_id, pm_id, status_id, tuple(user_ids), billable)
        return {"id": 500}


class FakeProjectExtractor:
    def __init__(self, *a, **kw):
        pass

    def extract(self, text, draft, today):
        return {"about_project": True, "name": None, "client": "Acme Corp", "pm": None, "billable": True,
                "project_type": "Fixed billing", "start_date": "2026-11-27", "end_date": None, "estimate_hours": 80,
                "description": None, "members": ["Mayur", "Poonam"], "members_mode": "replace",
                "tasks": [{"name": "Development", "people": ["Mayur", "Poonam"]},
                          {"name": "Testing", "people": ["Poonam"]}], "tasks_mode": "replace"}


class ChatFlowTests(unittest.TestCase):
    """Sachin (60) is the PM of Protecta (1); the agent asked him about Poonam (62)."""
    test_to, ignore_ids, pm_ids = "", "64", ""
    pm_of = {1}
    run_agent, msg, setUp = tca.PmCommandTests.run_agent, tca.PmCommandTests.msg, tca.PmCommandTests.setUp

    change_ids = "60"

    def say(self, text, client, intent=None):
        from agents import chat_allocation_agent as ca
        self.count = getattr(self, "count", 0) + 1
        intents = FakeIntents({text: intent} if intent else {})
        lookups = (CLIENTS, TYPES, STATUSES, PROJECTS, self.people)
        with mock.patch.object(ca.ChatAllocationAgent, "_project_lookups", lambda s: lookups), \
                mock.patch.object(pc, "OpenAIProjectExtractor", FakeProjectExtractor), \
                mock.patch.object(ca.settings, "chat_change_pm_ids", self.change_ids):
            _, teams, _, _ = self.run_agent([self.msg(f"c{self.count}", text)], [], store=self.store,
                                            intents=intents, client=client)
        return teams

    def request(self, rid, key, what):
        from database.agent_store import ChatPmRequest
        self.store.add(ChatPmRequest(id=rid, user_id=62, work_date=TODAY, request_key=key, project_id=1, what=what,
                                     pm_id=60, pm_name="Sachin Ubale", recipients="pm1@x.com", success=True))

    def test_add_puts_the_person_on_the_task_and_tells_them_once(self):
        self.request(8, "assign:1:testing", "put you on task 'Testing' in Protecta")
        client = FakeChangeClient()
        teams = self.say("add Poonam", client)
        self.assertEqual(client.calls, [("task", 13, [62])])
        self.assertEqual(teams.sent[0][0], "u62@x.com")
        self.assertIn("approved your request", teams.sent[0][1])
        self.assertIn("Done in TaskSprint", teams.sent[1][1])
        again = self.say("add", FakeChangeClient())
        self.assertIn("no open request", again.sent[0][1])

    def test_add_creates_a_missing_task(self):
        self.request(9, "create:1:soc 2", "add task 'SOC 2' in Protecta for you")
        client = FakeChangeClient()
        self.say("yes add", client)
        self.assertEqual(client.calls, [("create_task", 1, "SOC 2", 3, (62,))])

    def test_refused_by_tasksprint_role(self):
        self.request(10, "assign:1:testing", "put you on task 'Testing' in Protecta")
        teams = self.say("add", FakeChangeClient(refuse=True))
        self.assertEqual(len(teams.sent), 1)                # the person is not told anything
        self.assertIn("did not let the agent account change it", teams.sent[0][1])

    def test_new_project_from_details_to_yes(self):
        client = FakeChangeClient()
        form = self.say("new project Acme Portal", client).sent[0][1]
        self.assertIn("Client:", form)
        self.assertIn("Fixed billing", form)
        summary = self.say("Client Acme Corp, billable, fixed billing, starts today, Mayur and Poonam, "
                           "tasks Development and Testing", client).sent[0][1]
        self.assertIn("Reply yes to create it", summary)
        self.assertEqual(client.calls, [])                  # nothing before yes
        done = self.say("yes", client).sent[0][1]
        self.assertEqual(client.calls[0], ("create_project", "Acme Portal", 1, 60, 3, (61, 62), True))
        self.assertEqual([c[2:] for c in client.calls[1:]], [("Development", 3, (61, 62)), ("Testing", 3, (62,))])
        self.assertIn("Created project <b>Acme Portal</b>", done)
        self.assertEqual(self.store.of("ChatProjectDraft")[0].status, "created")

    def test_only_switched_on_pms(self):
        self.change_ids = "4,65"
        self.request(11, "assign:1:testing", "put you on task 'Testing' in Protecta")
        client = FakeChangeClient()
        self.assertIn("not switched on", self.say("add", client).sent[0][1])
        self.assertIn("not switched on", self.say("new project Acme Portal", client).sent[0][1])
        self.assertEqual(client.calls, [])

    def test_questions_go_past_an_open_draft(self):
        self.assertTrue(pc.is_question("how all are working on aicvranker"))
        self.assertTrue(pc.is_question("all the resources working on aicvranker project"))
        self.assertTrue(pc.is_question("Protecta hours this week?"))
        self.assertFalse(pc.is_question("Client: Acme Corp"))
        self.assertFalse(pc.is_question("add Rohan too"))
        self.assertFalse(pc.is_question("billable, starts Monday"))
        client = FakeChangeClient()
        self.say("new project Acme Portal", client)
        reply = self.say("how all are working on aicvranker", client).sent[0][1]
        self.assertNotIn("New project so far", reply)
        self.assertIn("Your new project 'Acme Portal' is still open", reply)
        self.assertEqual(self.store.of("ChatProjectDraft")[0].status, "open")

    def test_remove_intent(self):
        self.assertEqual(pc.remove_intent("remove Mayur from Protecta"), (["Mayur"], "Protecta", ""))
        self.assertEqual(pc.remove_intent("please remove Mayur and Poonam from the Protecta project"),
                         (["Mayur", "Poonam"], "Protecta", ""))
        self.assertEqual(pc.remove_intent("remove Poonam from Protecta - Testing"), (["Poonam"], "Protecta", "Testing"))
        self.assertEqual(pc.remove_intent("take Poonam off from task Testing in AICVRanker"),
                         (["Poonam"], "AICVRanker", "Testing"))
        self.assertIsNone(pc.remove_intent("how is Protecta doing"))
        from services import pm_commands as pmc
        self.assertEqual(pmc.keyword_intent("remove Mayur from Protecta", True).intent, "remove")
        self.assertIsNone(pmc.keyword_intent("remove Mayur from Protecta", False))     # employees: not a command

    def remove_setup(self):
        from agents import chat_allocation_agent as ca
        tasks = [{"id": 11, "name": "Development", "active": True, "user_ids": [61, 62]},
                 {"id": 13, "name": "Testing", "active": True, "user_ids": [62]}]
        for p in (mock.patch.object(ca.ChatAllocationAgent, "_project_people", lambda s, pid: ({60, 61, 62}, tasks)),
                  mock.patch.object(ca.settings, "chat_manager_ids", "")):
            p.start()
            self.addCleanup(p.stop)

    def test_remove_from_project_after_yes(self):
        self.remove_setup()
        client = FakeChangeClient()
        ask = self.say("remove Poonam from Protecta", client).sent[0][1]
        self.assertIn("Remove <b>Poonam Shah</b> from project <b>Protecta</b> and its tasks they are on "
                      "(Development, Testing)", ask)
        self.assertEqual(client.calls, [])                  # nothing before yes
        done = self.say("yes", client).sent[0][1]
        self.assertEqual(client.calls, [("remove_task", 11, [62]), ("remove_task", 13, [62]),
                                        ("remove_project", 1, [62])])
        self.assertIn("Done in TaskSprint: Poonam Shah removed from project Protecta", done)
        self.assertEqual(self.store.of("ChatPendingChange")[0].status, "done")

    def test_remove_from_one_task_or_say_no(self):
        self.remove_setup()
        client = FakeChangeClient()
        self.assertIn("from task <b>Testing</b>", self.say("remove Poonam from Protecta - Testing", client).sent[0][1])
        self.assertIn("nothing was changed", self.say("no", client).sent[0][1])
        self.assertEqual(client.calls, [])

    def test_remove_inactive_accounts_even_on_ignore_id(self):
        """Old Member (99): account made inactive, on IGNORE_ID, still on Protecta and its Testing task."""
        from agents import chat_allocation_agent as ca
        tasks = [{"id": 13, "name": "Testing", "active": True, "user_ids": [62, 99]}]
        old = tca.Person(99, "Old Member")
        for p in (mock.patch.object(ca.ChatAllocationAgent, "_project_people",
                                    lambda s, pid: ({60, 61, 62, 99}, tasks)),
                  mock.patch.object(ca.settings, "chat_manager_ids", ""),
                  mock.patch.object(ca.settings, "ignore_ids", "64,99"),
                  mock.patch.object(ca.UserRepository, "get_inactive_users", lambda s: [old], create=True)):
            p.start()
            self.addCleanup(p.stop)
        self.assertTrue(pc.is_inactive_group("all the inactive resources"))
        self.assertFalse(pc.is_inactive_group("Mayur"))
        client = FakeChangeClient()
        ask = self.say("remove all the inactive resources from Protecta", client).sent[0][1]
        self.assertIn("Remove <b>Old Member</b> (inactive account) from project <b>Protecta</b>", ask)
        self.say("yes", client)
        self.assertEqual(client.calls, [("remove_task", 13, [99]), ("remove_project", 1, [99])])
        by_name = self.say("remove Old Member from Protecta", FakeChangeClient()).sent[0][1]
        self.assertIn("<b>Old Member</b> (inactive account)", by_name)

    def test_remove_limits(self):
        self.remove_setup()
        client = FakeChangeClient()
        self.assertIn("is the PM of Protecta", self.say("remove Sachin from Protecta", client).sent[0][1])
        self.assertIn("is not on task Development", self.say("remove Ravi from Protecta - Development",
                                                              client).sent[0][1])
        self.assertIn("not one of your projects", self.say("remove Poonam from Minimalist", client).sent[0][1])
        self.change_ids = "4"
        self.assertIn("not switched on", self.say("remove Poonam from Protecta", client).sent[0][1])
        self.assertEqual(client.calls, [])

    def test_several_remove_lines_in_one_message(self):
        """Varad pasted one remove line per project: one question, one yes, every project changed."""
        self.remove_setup()
        self.pm_of = {1, 2}
        self.assertEqual(len(pc.remove_intents("remove Poonam from Protecta,\nremove Mayur from Minimalist\n"
                                               "remove Ravi from Power BI - Protecta")), 3)
        client = FakeChangeClient()
        ask = self.say("remove Poonam from Protecta, \nremove Mayur from Minimalist\nremove Poonam from Old Project",
                       client).sent[0][1]
        self.assertIn("from 2 projects", ask)
        self.assertIn("Old Project is not one of your projects", ask)
        self.assertEqual(client.calls, [])
        done = self.say("yes", client).sent[0][1]
        self.assertIn(("remove_project", 1, [62]), client.calls)
        self.assertIn(("remove_project", 2, [61]), client.calls)
        self.assertIn("Poonam Shah removed from project Protecta", done)
        self.assertIn("Mayur Malode removed from project Minimalist", done)

    def test_remove_inactive_from_all_listed_projects(self):
        """'remove all the inactive users from the above listed projects': every project of theirs with one."""
        from agents import chat_allocation_agent as ca
        from database.repositories.projectuser_repo import ProjectUserRepository
        self.pm_of = {1, 2}
        tasks = [{"id": 13, "name": "Testing", "active": True, "user_ids": [62, 99]}]
        old = tca.Person(99, "Old Member")
        for p in (mock.patch.object(ca.ChatAllocationAgent, "_project_people",
                                    lambda s, pid: ({60, 62, 99}, tasks) if pid == 1 else ({61}, [])),
                  mock.patch.object(ca.settings, "chat_manager_ids", ""),
                  mock.patch.object(ProjectUserRepository, "get_project_members",
                                    lambda s, ids: [(1, 99), (1, 62), (2, 61), (4, 99)]),
                  mock.patch.object(ca.UserRepository, "get_inactive_users", lambda s: [old], create=True)):
            p.start()
            self.addCleanup(p.stop)
        self.assertTrue(pc.is_project_group("the above listed projects"))
        self.assertFalse(pc.is_project_group("Protecta"))
        client = FakeChangeClient()
        ask = self.say("i want you to remove all the inactive users from the above listed projects", client).sent[0][1]
        self.assertIn("Remove <b>Old Member</b> (inactive account) from project <b>Protecta</b>", ask)
        self.assertNotIn("Apollo", ask)                     # not their project (4)
        self.say("yes", client)
        self.assertEqual(client.calls, [("remove_task", 13, [99]), ("remove_project", 1, [99])])

    def test_project_action_wording(self):
        self.assertEqual(pc.project_action_intent("delete projects Drew, Daniel"), ("delete", ["Drew", "Daniel"]))
        self.assertEqual(pc.project_action_intent("please make Strikenow inactive"), ("deactivate", ["Strikenow"]))
        self.assertEqual(pc.project_action_intent("archive the above listed projects")[0], "deactivate")
        self.assertEqual(pc.project_action_intent("reactivate Drew"), ("activate", ["Drew"]))
        self.assertEqual(pc.project_action_intent("delete the following projects:\n- Drew\n- Daniel"),
                         ("delete", ["Drew", "Daniel"]))
        self.assertEqual(pc.project_action_intent("remove project Drew"), ("delete", ["Drew"]))
        for text in ("remove Mayur from Protecta", "remove all inactive users from Presales", "delete the draft",
                     "take Poonam off Protecta"):
            self.assertIsNone(pc.project_action_intent(text), text)
        self.assertTrue(pc.is_everyone_group("all the members"))
        self.assertFalse(pc.is_everyone_group("Mayur"))

    def project_setup(self):
        from agents import chat_allocation_agent as ca
        self.pm_of = {1, 2, 3}
        p = mock.patch.object(ca.settings, "chat_manager_ids", "")
        p.start()
        self.addCleanup(p.stop)

    def test_delete_projects_makes_them_inactive_never_deletes(self):
        """Protecta (1) and Minimalist (2) are theirs; Apollo (4) is not. Nothing is deleted for good."""
        self.project_setup()
        client = FakeChangeClient()
        ask = self.say("delete projects Protecta, Minimalist and Apollo", client).sent[0][1]
        self.assertIn("I don't delete projects from the chat", ask)
        self.assertIn("Make inactive", ask)
        self.assertIn("<li>Protecta</li>", ask)
        self.assertIn("<li>Minimalist</li>", ask)
        self.assertIn("Apollo is not one of your projects", ask)
        self.assertEqual(client.calls, [])                  # nothing before yes
        done = self.say("yes", client).sent[0][1]
        self.assertEqual(client.calls, [("deactivate", 1), ("deactivate", 2)])
        self.assertIn("Made inactive in TaskSprint: Protecta, Minimalist", done)
        self.assertIn("undo", done)
        self.assertEqual(self.store.of("ChatPendingChange")[-1].status, "done")
        back = self.say("undo", client).sent[0][1]          # the mistake is put right
        self.assertEqual(client.calls[2:], [("activate", 1), ("activate", 2)])
        self.assertIn("Protecta is active again", back)
        self.assertEqual(self.store.of("ChatPendingChange")[-1].status, "undone")

    def test_deactivate_and_reactivate_or_say_no(self):
        self.project_setup()
        client = FakeChangeClient()
        ask = self.say("make Protecta and Minimalist inactive", client).sent[0][1]
        self.assertIn("<li>Protecta</li>", ask)
        self.assertIn("<li>Minimalist</li>", ask)
        self.assertIn("nothing was changed", self.say("no", client).sent[0][1])
        self.assertEqual(client.calls, [])
        self.assertIn("already active", self.say("reactivate Protecta", client).sent[0][1])
        ask = self.say("reactivate Old Project", client).sent[0][1]     # 3 is inactive
        self.assertIn("Make active again", ask)
        self.say("yes", client)
        self.assertEqual(client.calls, [("activate", 3)])
        self.change_ids = "4"
        self.assertIn("not switched on", self.say("delete project Protecta", client).sent[0][1])

    def test_a_change_needs_a_clear_yes(self):
        """'ok' or a thumbs-up often means 'got it': for a TaskSprint change only a clear yes counts."""
        self.remove_setup()
        client = FakeChangeClient()
        self.say("remove Poonam from Protecta", client)
        for text in ("ok", "\U0001F44D", "correct"):
            self.assertIn("I need a clear <b>yes</b>", self.say(text, client).sent[0][1])
        self.assertEqual(client.calls, [])
        self.say("yes", client)
        self.assertIn(("remove_project", 1, [62]), client.calls)
        self.assertTrue(pc.is_undo("oops, please undo that"))
        self.assertTrue(pc.is_undo("revert the last change"))
        self.assertFalse(pc.is_undo("undo Mayur's timesheet entry from Monday and add 2h"))

    def test_undo_puts_removed_people_back(self):
        self.remove_setup()
        client = FakeChangeClient()
        self.say("remove Poonam from Protecta", client)
        self.say("yes", client)
        client.calls.clear()
        back = self.say("undo", client).sent[0][1]
        self.assertEqual(client.calls, [("project", 1, [62]), ("task", 11, [62]), ("task", 13, [62])])
        self.assertIn("Poonam Shah back on project Protecta and task(s) Development, Testing", back)
        self.assertIn("no change of yours", self.say("undo", client).sent[0][1])   # nothing more to undo
        self.change_ids = "4"                                    # not switched on: undo is just a message
        client.calls.clear()
        self.say("undo", client)
        self.assertEqual(client.calls, [])

    def test_add_intent(self):
        self.assertEqual(pc.add_intent("Hi please add Sakshi and Shubham to Plaid Project in task sprint"),
                         (["Sakshi", "Shubham"], "Plaid Project", ""))
        self.assertEqual(pc.add_intent("assign Poonam to task Testing in Protecta"), (["Poonam"], "Protecta", "Testing"))
        self.assertEqual(pc.add_intent("please add Mayur to Protecta - Testing"), (["Mayur"], "Protecta", "Testing"))
        for text in ("add me to Protecta", "add task SOC 2 to Protecta", "add Poonam", "add them to it",
                     "add 2h to Protecta", "add a description to my timesheet"):
            self.assertIsNone(pc.add_intent(text), text)
        self.assertEqual(pc.remove_intent("Hello agent, remove Mayur from Protecta"), (["Mayur"], "Protecta", ""))
        from services import pm_commands as pmc
        self.assertEqual(pmc.keyword_intent("Hi please add Ravi to Protecta", True).intent, "add_people")
        self.assertIsNone(pmc.keyword_intent("Hi please add Ravi to Protecta", False))  # employees: not a command
        self.assertEqual(pmc.keyword_intent("add Poonam", True).intent, "approve")      # a reply to the agent

    def test_add_to_project_after_yes_and_undo(self):
        self.remove_setup()                                     # Protecta members: 60, 61, 62
        client = FakeChangeClient()
        ask = self.say("Hi please add Ravi Patil and Poonam to Protecta Project in task sprint", client).sent[0][1]
        self.assertIn("Poonam Shah is already on Protecta", ask)
        self.assertIn("Add <b>Ravi Patil</b> to project <b>Protecta</b> in TaskSprint?", ask)
        self.assertEqual(client.calls, [])                      # nothing before yes
        self.assertIn("need a clear", self.say("ok", client).sent[0][1])
        done = self.say("yes", client).sent[0][1]
        self.assertEqual(client.calls, [("project", 1, [63])])
        self.assertIn("Ravi Patil added to project Protecta", done)
        client.calls.clear()
        back = self.say("undo", client).sent[0][1]
        self.assertEqual(client.calls, [("remove_project", 1, [63])])
        self.assertIn("Ravi Patil off project Protecta again", back)

    def test_add_to_a_task_and_limits(self):
        self.remove_setup()                                     # Testing: only Poonam (62)
        client = FakeChangeClient()
        ask = self.say("add Ravi and Mayur to Protecta - Testing", client).sent[0][1]
        self.assertIn("to task <b>Testing</b> in <b>Protecta</b>", ask)
        self.say("yes", client)
        self.assertEqual(client.calls, [("project", 1, [63]), ("task", 13, [63, 61])])
        client.calls.clear()
        self.assertIn("not one of your projects", self.say("add Ravi to Apollo", client).sent[0][1])
        self.pm_of = {1, 3}                                     # Old Project (3) is inactive
        self.assertIn("an inactive project", self.say("add Ravi to Old Project", client).sent[0][1])
        self.say("no", client)
        self.assertIn("could not find a project", self.say("add Ravi to Plaid", client).sent[0][1])
        self.change_ids = "4"
        self.assertIn("not switched on", self.say("add Ravi to Protecta", client).sent[0][1])
        self.assertEqual(client.calls, [])

    def brain(self, text, client, answer, cards=False):
        """One message on the PM_AGENT=tools path; answer: what the AI returns (an Action, text, or an exception)."""
        from agents import chat_allocation_agent as ca

        class Brain:
            calls = []

            def answer(self, question, earlier, data, actions=False):
                Brain.calls.append((question, actions))
                if isinstance(answer, Exception):
                    raise answer
                return answer
        self.count = getattr(self, "count", 0) + 1
        lookups = (CLIENTS, TYPES, STATUSES, PROJECTS, self.people)
        class CardTeams(tca.FakeTeams):
            supports_cards = True

            def __init__(self, messages):
                super().__init__(messages)
                self.cards = []

            def send_card(self, to, card, fallback):
                from services.teams_sender import SendResult
                self.cards.append((to, card, fallback))
                return SendResult(True)
        with mock.patch.dict("os.environ", {"PM_AGENT": "tools"}), \
                mock.patch.object(tca, "FakeTeams", CardTeams if cards else tca.FakeTeams), \
                mock.patch.object(ca.ChatAllocationAgent, "_project_lookups", lambda s: lookups), \
                mock.patch.object(ca.settings, "chat_change_pm_ids", self.change_ids), \
                mock.patch("services.lookup_cache.caching", lambda s: s):
            _, teams, _, _ = self.run_agent([self.msg(f"b{self.count}", text)], [], store=self.store,
                                            client=client, assistant=Brain())
        return teams, Brain.calls

    def test_ai_action_add_people_then_yes(self):
        from services.pm_assistant import Action
        self.remove_setup()
        client = FakeChangeClient()
        action = Action("add_people", {"items": [{"people": ["Ravi Patil"], "project": "Protecta Project", "task": ""}]})
        teams, calls = self.brain("Ravi should also be working on protecta from today", client, action)
        self.assertEqual(calls, [("Ravi should also be working on protecta from today", True)])
        self.assertIn("Add <b>Ravi Patil</b> to project <b>Protecta</b> in TaskSprint?", teams.sent[0][1])
        self.assertEqual(client.calls, [])
        self.say("yes", client)
        self.assertEqual(client.calls, [("project", 1, [63])])

    def test_ai_action_remove_inactive_and_projects(self):
        from services.pm_assistant import Action
        self.remove_setup()
        client = FakeChangeClient()
        action = Action("remove_people", {"items": [{"people": ["Poonam"], "project": "Protecta", "task": "Testing"}]})
        ask = self.brain("pls take poonam out of testing on protecta", client, action)[0].sent[0][1]
        self.assertIn("from task <b>Testing</b>", ask)
        self.say("no", client)
        ask = self.brain("close protecta for now", client,
                         Action("change_projects", {"action": "deactivate", "projects": ["Protecta"]}))[0].sent[0][1]
        self.assertIn("Protecta", ask)
        self.assertIn("yes", ask)
        self.assertEqual(client.calls, [])

    def test_ai_text_answer_and_fixed_replies(self):
        teams, calls = self.brain("how is the team doing", FakeChangeClient(), "<p>All good.</p>")
        self.assertIn("All good.", teams.sent[0][1])
        self.request(12, "assign:1:testing", "put you on task 'Testing' in Protecta")
        client = FakeChangeClient()
        teams, calls = self.brain("add Poonam", client, RuntimeError("the AI must not be asked"))
        self.assertEqual(calls, [])                                  # an exact reply needs no AI
        self.assertEqual(client.calls, [("task", 13, [62])])

    def test_ai_down_uses_the_fixed_rules(self):
        self.remove_setup()
        client = FakeChangeClient()
        ask = self.brain("remove Poonam from Protecta", client, RuntimeError("OpenAI down"))[0].sent[0][1]
        self.assertIn("Remove <b>Poonam Shah</b> from project <b>Protecta</b>", ask)

    def edit_lookups(self):
        from agents import chat_allocation_agent as ca
        from database.repositories.lookup_repo import LookupRepository
        from tests.test_project_edits import PRIORITIES, STATUSES, TYPES
        for p in (mock.patch.object(LookupRepository, "statuses", lambda s: STATUSES),
                  mock.patch.object(LookupRepository, "priorities", lambda s: PRIORITIES),
                  mock.patch.object(LookupRepository, "project_types", lambda s: TYPES),
                  mock.patch.object(LookupRepository, "task_types", lambda s: [{"id": 1, "name": "Bug"}]),
                  mock.patch.object(ca.settings, "chat_manager_ids", "")):
            p.start()
            self.addCleanup(p.stop)

    def test_ai_edit_project_yes_and_undo(self):
        from services.pm_assistant import Action
        self.edit_lookups()
        client = FakeChangeClient()
        action = Action("edit_project", {"project": "Protecta project", "changes": {
            "status": "in progress", "project_type": "T&M", "estimated_end_date": "2027-01-31"}})
        ask = self.brain("set protecta to in progress, it is T&M now, end date 31 Jan", client, action)[0].sent[0][1]
        self.assertIn("Change <b>Protecta</b> in TaskSprint?", ask)
        self.assertIn("Status: Completed \u2192 <b>Inprogress</b>", ask)
        self.assertIn("Project type: Fixed billing \u2192 <b>Time and Material</b>", ask)
        self.assertEqual(client.calls, [])
        self.assertIn("need a clear", self.say("ok", client).sent[0][1])
        done = self.say("yes", client).sent[0][1]
        self.assertEqual(client.calls, [("update_project", 1, {"statusId": 3, "projectTypeId": 2,
                                                                "estimatedEndDate": "2027-01-31"})])
        self.assertIn("Done in TaskSprint", done)
        client.calls.clear()
        back = self.say("undo", client).sent[0][1]
        self.assertEqual(client.calls, [("update_project", 1, {"statusId": 4, "projectTypeId": 1,
                                                                "estimatedEndDate": None})])
        self.assertIn("Status Completed", back)

    def test_ai_edit_project_limits(self):
        from services.pm_assistant import Action
        self.edit_lookups()
        client = FakeChangeClient()
        edit = lambda project: Action("edit_project", {"project": project, "changes": {"status": "on hold"}})
        self.assertIn("not one of your projects", self.brain("put apollo on hold", client, edit("Apollo"))[0].sent[0][1])
        self.assertIn("could not find a project", self.brain("put plaid on hold", client, edit("Plaid"))[0].sent[0][1])
        self.change_ids = "4"                                   # Sachin not switched on and not management
        self.assertIn("not switched on", self.brain("put protecta on hold", client, edit("Protecta"))[0].sent[0][1])
        self.assertEqual(client.calls, [])

    def test_ai_edit_tasks_yes_and_undo(self):
        from services.pm_assistant import Action
        self.edit_lookups()
        self.remove_setup()                                  # Protecta tasks: Development (11), Testing (13)
        client = FakeChangeClient()
        action = Action("edit_tasks", {"project": "Protecta", "tasks": ["testing", "Development"],
                                       "changes": {"status": "completed", "estimate_hours": 40}})
        ask = self.brain("close testing and development in protecta, 40h each", client, action)[0].sent[0][1]
        self.assertIn("Change 2 tasks in <b>Protecta</b> in TaskSprint?", ask)
        self.assertIn("<b>Testing</b>: Status Inprogress \u2192 <b>Completed</b>; Estimated time 0 h \u2192 <b>40 h</b>",
                      ask)
        self.assertIn("TaskSprint emails the people on a task", ask)
        self.say("yes", client)
        self.assertEqual(client.calls, [("update_task", 13, {"statusId": 4, "estimatedTime": 144000}),
                                        ("update_task", 11, {"statusId": 4, "estimatedTime": 144000})])
        client.calls.clear()
        self.assertIn("Testing in Protecta: Status Inprogress", self.say("undo", client).sent[0][1])
        self.assertEqual(client.calls, [("update_task", 13, {"statusId": 3, "estimatedTime": 0}),
                                        ("update_task", 11, {"statusId": 3, "estimatedTime": 0})])

    def test_ai_edit_tasks_unknown_task_and_rename(self):
        from services.pm_assistant import Action
        self.edit_lookups()
        self.remove_setup()
        client = FakeChangeClient()
        ask = self.brain("x", client, Action("edit_tasks", {"project": "Protecta", "tasks": ["Deploy"],
                                                            "changes": {"status": "done"}}))[0].sent[0][1]
        self.assertIn("Protecta has no task 'Deploy'. Its tasks: Development, Testing.", ask)
        ask = self.brain("x", client, Action("edit_tasks", {"project": "Protecta", "tasks": ["all"],
                                                            "changes": {"name": "QA", "active": False}}))[0].sent[0][1]
        self.assertIn("A new name is for one task at a time", ask)
        self.assertIn("Active yes \u2192 <b>no</b>", ask)
        self.assertEqual(client.calls, [])

    def test_ai_allocate_team_yes_and_undo(self):
        from agents import chat_allocation_agent as ca
        from services.pm_assistant import Action
        self.remove_setup()                     # Protecta: Development (Mayur 61, Poonam 62), Testing (Poonam)
        made = iter([set(), {501, 502}, set(), {503}])          # rows before / after each save
        stack = mock.patch.object(ca.ChatAllocationAgent, "_allocation_ids", lambda s, g, d: next(made))
        stack.start()
        self.addCleanup(stack.stop)
        client = FakeChangeClient()
        action = Action("allocate_team", {"items": [
            {"people": ["Mayur", "Poonam"], "project": "Protecta", "task": "Development", "hours": 4,
             "start_date": "2026-11-27", "end_date": "2026-11-30"},
            {"people": ["Mayur"], "project": "Protecta", "task": "Testing", "hours": 2, "start_date": "2026-11-27"}]})
        ask = self.brain("plan mayur and poonam 4h dev fri and mon, mayur 2h testing", client, action)[0].sent[0][1]
        self.assertIn("Allocate in TaskSprint (4 rows)?", ask)
        self.assertIn("<b>Mayur Malode</b>: Protecta - Development, 4 h on Fri 27 Nov, Mon 30 Nov", ask)
        self.assertIn("Mayur Malode is not on Protecta - Testing", ask)
        self.assertIn("TaskSprint emails each person", ask)
        self.assertEqual(client.calls, [])
        done = self.say("yes", client).sent[0][1]
        self.assertEqual(client.calls, [("allocate", 1, "2026-11-27", [(61, 11, 14400), (62, 11, 14400)]),
                                        ("allocate", 1, "2026-11-30", [(61, 11, 14400), (62, 11, 14400)])])
        self.assertIn("Allocated in TaskSprint: 4 rows", done)
        client.calls.clear()
        self.assertIn("3 allocation rows deleted", self.say("undo", client).sent[0][1])
        self.assertEqual(client.calls, [("delete_allocation", 501), ("delete_allocation", 502),
                                        ("delete_allocation", 503)])

    def test_ai_allocate_team_limits(self):
        from services.pm_assistant import Action
        self.remove_setup()
        client = FakeChangeClient()
        plan = lambda **kw: Action("allocate_team", {"items": [{"people": ["Poonam"], "project": "Protecta",
                                                                "task": "Testing", "hours": 4,
                                                                "start_date": "2026-11-27", **kw}]})
        self.assertIn("not possible", self.brain("x", client, plan(hours=14))[0].sent[0][1])
        self.assertIn("has no working day", self.brain("x", client, plan(start_date="2026-11-28",
                                                                         end_date="2026-11-29"))[0].sent[0][1])
        self.assertIn("not one of your projects", self.brain("x", client, Action("allocate_team", {"items": [
            {"people": ["Poonam"], "project": "Apollo", "task": "Dev", "hours": 2,
             "start_date": "2026-11-27"}]}))[0].sent[0][1])
        self.assertEqual(client.calls, [])

    def pending_setup(self):
        from datetime import date
        from agents import chat_allocation_agent as ca
        from database.repositories.timesheet_repo import TimesheetRepository
        e = lambda i, uid, name, pid, pname, pm, day, h: {
            "id": i, "date": date(2026, 11, day), "projectId": pid, "projectName": pname, "pmId": pm,
            "taskName": "Testing", "userId": uid, "userName": name, "seconds": h * 3600, "description": "work",
            "ticket": ""}
        self.pending = [e(1, 62, "Poonam Shah", 1, "Protecta", 60, 20, 4), e(2, 62, "Poonam Shah", 1, "Protecta", 60, 26, 3),
                        e(3, 60, "Sachin Ubale", 1, "Protecta", 60, 26, 8), e(4, 61, "Mayur Malode", 4, "Apollo", 74, 26, 8)]
        for p in (mock.patch.object(TimesheetRepository, "get_pending_entries", lambda s, a, b: list(self.pending)),
                  mock.patch.object(ca.settings, "chat_manager_ids", "")):
            p.start()
            self.addCleanup(p.stop)

    def test_ai_approve_pending_then_undo_says_no(self):
        from services.pm_assistant import Action
        self.pending_setup()
        client = FakeChangeClient()
        ask = self.brain("approve all pending", client, Action("review_timesheets", {"decision": "approve"}))[0].sent[0][1]
        self.assertIn("Approve 2 timesheet entries (7 h)?", ask)
        self.assertIn("<b>Poonam Shah</b> on Protecta: 7 h in 2 entries, from 20 Nov", ask)
        self.assertIn("Your own 1 entry are left out", ask)          # and Apollo (not his project) is not there
        self.assertIn("cannot be undone", ask)
        self.pending = self.pending[1:]                              # entry 1 approved in TaskSprint meanwhile
        done = self.say("yes", client).sent[0][1]
        self.assertEqual(client.calls, [("review", [2], True, "", 0)])
        self.assertIn("Approved 1 timesheet entry", done)
        self.assertIn("1 were no longer waiting", done)
        client.calls.clear()
        self.assertIn("cannot be undone from the chat", self.say("undo", client).sent[0][1])
        self.assertIn("no change of yours", self.say("undo", client).sent[0][1])
        self.assertEqual(client.calls, [])

    def test_ai_reject_needs_a_reason_and_filters(self):
        from services.pm_assistant import Action
        self.pending_setup()
        client = FakeChangeClient()
        ask = self.brain("reject poonam", client, Action("review_timesheets", {"decision": "reject",
                                                                             "people": ["Poonam"]}))[0].sent[0][1]
        self.assertIn("What reason should the people see", ask)
        ask = self.brain("x", client, Action("review_timesheets", {
            "decision": "reject", "people": ["Poonam"], "older_than_days": 3, "reason": "wrong task"}))[0].sent[0][1]
        self.assertIn("Reject 1 timesheet entry (4 h)?", ask)
        self.assertIn("wrong task", ask)
        self.say("yes", client)
        self.assertEqual(client.calls, [("review", [1], False, "wrong task", 1)])

    def user_setup(self, manager="60"):
        from types import SimpleNamespace
        from agents import chat_allocation_agent as ca
        from database.repositories.allocation_repo import ResourceAllocationRepository
        from database.repositories.lookup_repo import LookupRepository
        from database.repositories.timesheet_repo import TimesheetRepository
        roles = [{"id": 1, "name": "Admin", "isAdmin": 1}, {"id": 2, "name": "Employee", "isAdmin": 0},
                 {"id": 3, "name": "Project Manager", "isAdmin": 0}]
        departments = [{"id": 1, "name": "NetSuite"}, {"id": 2, "name": "Salesforce"}]
        sups = [SimpleNamespace(id=60, name="Sachin Ubale", email="s@x.com"),
                SimpleNamespace(id=61, name="Mayur Malode", email="m@x.com")]
        lookups = (roles, departments, [], sups, lambda e: False)
        for p in (mock.patch.object(ca.ChatAllocationAgent, "_new_user_lookups", lambda s: lookups),
                  mock.patch.object(ca.settings, "chat_manager_ids", manager),
                  mock.patch.object(ca.UserRepository, "get_inactive_users", lambda s: []),
                  mock.patch.object(LookupRepository, "user_project_ids", lambda s, u: [1]),
                  mock.patch.object(LookupRepository, "supervised_by", lambda s, u: [{"id": 63, "name": "Ravi Patil"}]),
                  mock.patch.object(ResourceAllocationRepository, "get_user_allocations_from",
                                    lambda s, u, d: [{"id": 801, "date": d, "seconds": 3600, "projectName": "Protecta"}]),
                  mock.patch.object(TimesheetRepository, "get_pending_entries", lambda s, a, b: [])):
            p.start()
            self.addCleanup(p.stop)

    def test_ai_edit_user_yes_and_undo(self):
        from services.pm_assistant import Action
        self.user_setup()
        client = FakeChangeClient()
        action = Action("edit_user", {"person": "Poonam", "changes": {"supervisor": "Mayur", "department": "salesforce",
                                                                      "role": "project manager"}})
        ask = self.brain("poonam reports to mayur now, salesforce team, make her a PM", client, action)[0].sent[0][1]
        self.assertIn("Change <b>Poonam Shah</b> in TaskSprint?", ask)
        self.assertIn("Supervisor: Sachin Ubale \u2192 <b>Mayur Malode</b>", ask)
        self.assertIn("Department: NetSuite \u2192 <b>Salesforce</b>", ask)
        self.assertIn("Role: Employee \u2192 <b>Project Manager</b>", ask)
        self.say("yes", client)
        self.assertEqual(client.calls, [("update_user", 62, {"supervisorId": 61, "departmentId": 2, "roleId": 3})])
        client.calls.clear()
        self.say("undo", client)
        self.assertEqual(client.calls, [("update_user", 62, {"supervisorId": 60, "departmentId": 1, "roleId": 2})])

    def test_ai_edit_user_only_management(self):
        from services.pm_assistant import Action
        self.user_setup(manager="")
        client = FakeChangeClient()
        ask = self.brain("x", client, Action("edit_user", {"person": "Poonam", "changes": {"designation": "Lead"}}))
        self.assertIn("for management only", ask[0].sent[0][1])
        ask = self.brain("x", client, Action("offboard_user", {"person": "Poonam"}))
        self.assertIn("for management only", ask[0].sent[0][1])
        self.assertEqual(client.calls, [])

    def test_ai_offboard_yes_and_undo(self):
        from services.pm_assistant import Action
        self.remove_setup()                         # Protecta: members 60, 61, 62; Development 61, 62; Testing 62
        self.user_setup()
        client = FakeChangeClient()
        ask = self.brain("Poonam has left, her last day was today", client,
                         Action("offboard_user", {"person": "Poonam", "last_day": "2026-11-27"}))[0].sent[0][1]
        self.assertIn("Offboard <b>Poonam Shah</b> (last day Fri 27 Nov)?", ask)
        self.assertIn("Take them off 1 project and their tasks: Protecta", ask)
        self.assertIn("Delete 1 allocation from Sat 28 Nov on", ask)
        self.assertIn("They supervise Ravi Patil", ask)
        self.assertEqual(client.calls, [])
        self.say("yes", client)
        self.assertEqual(client.calls, [("remove_task", 11, [62]), ("remove_task", 13, [62]),
                                        ("remove_project", 1, [62]), ("delete_allocation", 801),
                                        ("update_user", 62, {"active": False})])
        client.calls.clear()
        back = self.say("undo", client).sent[0][1]
        self.assertEqual(client.calls, [("update_user", 62, {"active": True}), ("project", 1, [62]),
                                        ("task", 11, [62]), ("task", 13, [62])])
        self.assertIn("account is active again", back)

    def test_ai_offboard_refuses_a_pm_and_yourself(self):
        from services.pm_assistant import Action
        self.user_setup()
        client = FakeChangeClient()
        self.assertIn("cannot offboard yourself", self.brain("x", client, Action("offboard_user", {
            "person": "Sachin"}))[0].sent[0][1])
        self.pm_of = set()                          # Protecta's PM is now 71: make Mayur (61) a PM elsewhere
        from agents import chat_allocation_agent as ca
        real = ca.ChatAllocationAgent._context

        def ctx(agent, user):
            c = real(agent, user)
            c["all_projects"][1]["pmId"] = 61
            return c
        with mock.patch.object(ca.ChatAllocationAgent, "_context", ctx):
            ask = self.brain("x", client, Action("offboard_user", {"person": "Mayur"}))[0].sent[0][1]
        self.assertIn("Mayur Malode is still the PM of Protecta", ask)
        self.assertEqual(client.calls, [])

    def test_ai_new_client_yes_and_undo(self):
        from database.repositories.lookup_repo import LookupRepository
        from services.pm_assistant import Action
        self.user_setup()                                       # Sachin is management
        stack = mock.patch.object(LookupRepository, "all_clients", lambda s: [
            {"id": 1, "name": "Acme Labs", "active": 1}, {"id": 3, "name": "Protecta Inc", "active": 1}])
        stack.start()
        self.addCleanup(stack.stop)
        client = FakeChangeClient()
        ask = self.brain("add client Acme Corp, contact ceo@acme.com, India", client,
                         Action("new_client", {"name": "Acme Corp", "country": "India"}))[0].sent[0][1]
        self.assertIn("Create the client <b>Acme Corp</b> in TaskSprint?", ask)
        self.assertIn("Email: ceo@acme.com", ask)                # taken from the message, not from the AI
        self.say("yes", client)
        self.assertEqual(client.calls, [("create_client", "Acme Corp", "ceo@acme.com", "", "India")])
        client.calls.clear()
        self.say("undo", client)
        self.assertEqual(client.calls, [("client_active", 77, False)])
        same = self.brain("x", client, Action("new_client", {"name": "protecta inc"}))[0].sent[0][1]
        self.assertIn("is already in TaskSprint", same)

    def test_ai_team_move_then_undo(self):
        from agents import chat_allocation_agent as ca
        from services.pm_assistant import Action
        self.user_setup()
        people = {1: ({60, 61, 62}, [{"id": 11, "name": "Development", "active": True, "user_ids": [61, 62]}]),
                  2: ({72, 62}, [{"id": 21, "name": "Support", "active": True, "user_ids": [72]}])}
        stack = mock.patch.object(ca.ChatAllocationAgent, "_project_people", lambda s, pid: people[pid])
        stack.start()
        self.addCleanup(stack.stop)
        client = FakeChangeClient()
        ask = self.brain("move everyone from protecta to minimalist support", client,
                         Action("team_move", {"mode": "move", "from_project": "Protecta",
                                              "to_project": "Minimalist", "to_task": "support"}))[0].sent[0][1]
        self.assertIn("Move the team from <b>Protecta</b> to <b>Minimalist</b>", ask)
        self.assertIn("Put 2 people on <b>Minimalist</b> - <b>Support</b>: Mayur Malode, Poonam Shah", ask)
        self.assertIn("Take them off <b>Protecta</b> and its tasks", ask)
        self.say("yes", client)
        self.assertEqual(client.calls, [("project", 2, [61]), ("task", 21, [61, 62]),
                                        ("remove_task", 11, [61, 62]), ("remove_project", 1, [61, 62])])
        client.calls.clear()
        self.say("undo", client)
        self.assertEqual(client.calls, [("project", 1, [61, 62]), ("task", 11, [61, 62]),
                                        ("remove_task", 21, [61, 62]), ("remove_project", 2, [61])])

    def test_change_card_yes_button(self):
        from services import teams_cards as tc
        from services.pm_assistant import Action
        self.remove_setup()
        client = FakeChangeClient()
        action = Action("add_people", {"items": [{"people": ["Ravi Patil"], "project": "Protecta", "task": ""}]})
        teams = self.brain("ravi should be on protecta", client, action, cards=True)[0]
        to, card, fallback = teams.cards[0]
        self.assertEqual(teams.sent, [])                                     # the card takes the place of the text
        self.assertIn("Add **Ravi Patil** to project **Protecta** in TaskSprint?", card["body"][0]["text"])
        yes = card["actions"][0]["data"]
        self.assertEqual(yes["action"], "change_yes")
        self.brain(tc.value_text(yes), client, RuntimeError("buttons need no AI"), cards=True)
        self.assertEqual(client.calls, [("project", 1, [63])])
        again = self.brain(tc.value_text(yes), client, RuntimeError("no AI"), cards=True)[0]
        self.assertIn("no longer waiting", again.sent[0][1])                # pressed twice: nothing more
        self.assertEqual(client.calls, [("project", 1, [63])])

    def test_command_lines(self):
        self.assertEqual(pc.command_lines("add", [{"people": ["Sakshi", "Shubham"], "project": "Plaid", "task": ""},
                                                  {"people": ["Ravi"], "project": "Protecta", "task": "Testing"}]),
                         "add Sakshi, Shubham to Plaid\nadd Ravi to Protecta - Testing")
        self.assertEqual(pc.command_lines("remove", [{"people": ["inactive"], "project": "Presales"}]),
                         "remove all inactive from Presales")
        self.assertEqual(pc.remove_intents("remove all inactive from Presales"), [(["all inactive"], "Presales", "")])
        self.assertEqual(pc.project_command("deactivate", ["Drew", "Daniel"]), "deactivate projects Drew, Daniel")
        self.assertEqual(pc.project_action_intent("deactivate projects Drew, Daniel"), ("deactivate", ["Drew", "Daniel"]))
        self.assertEqual(pc.fixed_reply_intent("add him").intent, "approve")
        self.assertEqual(pc.fixed_reply_intent("done").intent, "done")
        self.assertIsNone(pc.fixed_reply_intent("please add Sakshi to Plaid"))
        self.assertIsNone(pc.fixed_reply_intent("who is on Plaid"))
        self.assertIsNone(pc.fixed_reply_intent("approve all pending"))
        self.assertIsNone(pc.fixed_reply_intent("add client Acme Corp"))
        self.assertIsNone(pc.fixed_reply_intent("add new user Rohan"))
        self.assertIsNone(pc.fixed_reply_intent("approve Mayur's hours"))
        self.assertEqual(pc.fixed_reply_intent("approve").intent, "approve")

    def test_remove_everyone_from_several_projects_in_one_line(self):
        from agents import chat_allocation_agent as ca
        self.pm_of = {1, 2}
        people = {1: ({60, 61, 62}, [{"id": 13, "name": "Testing", "active": True, "user_ids": [62]}]),
                  2: ({60, 61}, [])}
        for p in (mock.patch.object(ca.ChatAllocationAgent, "_project_people", lambda s, pid: people[pid]),
                  mock.patch.object(ca.settings, "chat_manager_ids", "")):
            p.start()
            self.addCleanup(p.stop)
        client = FakeChangeClient()
        ask = self.say("remove everyone from Protecta and Minimalist", client).sent[0][1]
        self.assertIn("from 2 projects", ask)
        self.assertNotIn("<b>Sachin", ask)                  # the PM stays
        self.say("yes", client)
        self.assertIn(("remove_project", 1, [61, 62]), client.calls)
        self.assertIn(("remove_project", 2, [61]), client.calls)

    def test_above_listed_projects_come_from_the_agents_last_answer(self):
        from types import SimpleNamespace as NS
        from agents import chat_allocation_agent as ca
        agent = ca.ChatAllocationAgent.__new__(ca.ChatAllocationAgent)
        ctx = {"all_names": {1: "Protecta", 2: "Minimalist", 6: "Power BI - Protecta", 4: "Apollo"}}
        agent._person_name = "Sachin Ubale"
        agent._earlier = [NS(sender="LST Ops", text="<p>Apollo</p>"),
                          NS(sender="Sachin Ubale", text="list my inactive projects"),
                          NS(sender="LST Ops", text="<ul><li>Power BI - Protecta: Closed</li><li>Minimalist</li></ul>"),
                          NS(sender="Sachin Ubale", text="Protecta is fine")]
        self.assertEqual(agent._listed_projects(ctx), [6, 2])          # not Protecta inside "Power BI - Protecta"

    def test_cancel_new_project(self):
        client = FakeChangeClient()
        self.say("new project Acme Portal", client)
        self.assertIn("cancelled", self.say("cancel", client).sent[0][1])
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()
