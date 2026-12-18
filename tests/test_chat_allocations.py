import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from services.allocation_extraction import RawAllocation
from services.allocation_matching import NameMatcher
from services.chat_allocations import (
    ADD_TO_PROJECT, ANY_TASK, ASSIGN_TASK, CREATE_TASK, build_plan, classify_reply, has_content, pick_task,
    pm_message_html, reply_html, requested_html,
)
from services.chat_intent import Intent
from services.tasksprint_api import TaskSprintClient, TaskSprintError
from services.teams_chat_service import ChatMessage
from services.teams_sender import SendResult

TODAY = date(2026, 11, 27)
PROJECTS = {1: "Protecta", 2: "Minimalist", 3: "Old Project", 4: "Apollo", 5: "LST NetSuite Data Archival Solution"}
ACTIVE = {1, 2, 4, 5}
MEMBER = {1, 2, 3, 5}
TASKS = {
    1: [{"id": 11, "name": "Development", "projectId": 1, "assigned": True},
        {"id": 12, "name": "Client Call", "projectId": 1, "assigned": True},
        {"id": 13, "name": "Testing", "projectId": 1, "assigned": False}],
    2: [{"id": 21, "name": "Support", "projectId": 2, "assigned": True}],
    5: [{"id": 51, "name": "Data Validation", "projectId": 5, "assigned": True},
        {"id": 52, "name": "POC of Archival", "projectId": 5, "assigned": True}],
}


def raw(project="Protecta", task="Development", hours=2.0, person="Sachin Ubale", day=TODAY, end=None,
        msg="m1", replaces=False):
    return RawAllocation(message_id=msg, person=person, project=project, start_date=day, end_date=end or day,
                         hours_per_day=hours, replaces_earlier=replaces, confidence="high",
                         evidence=f"{project} {task} {hours}", person_text=person, project_text=project, task=task)


def plan_for(rows, existing=()):
    return build_plan(rows, {"Sachin Ubale"}, TODAY, NameMatcher(PROJECTS, preferred=ACTIVE), ACTIVE, MEMBER,
                      TASKS, list(existing))


class PickTaskTests(unittest.TestCase):
    def pick(self, written, project_id=1):
        return pick_task(written, project_id, PROJECTS[project_id], TASKS.get(project_id, []))

    def test_written_task_matches_assigned_task(self):
        task, problem, _, request = self.pick("dev")
        self.assertEqual((task["id"], problem, request), (11, "", None))

    def test_text_starting_with_a_task_name(self):
        task, _, note, request = self.pick("Data Validation Testing (AP and AR TRANSACTION Record to be cross "
                                           "checked of Prajwal)", 5)
        self.assertEqual(task["id"], 51)
        self.assertIsNone(request)
        self.assertIn("read as task Data Validation", note)

    def test_task_the_person_is_not_on_goes_to_the_pm(self):
        task, _, _, request = self.pick("Testing")
        self.assertIsNone(task)
        self.assertEqual((request.kind, request.task), (ASSIGN_TASK, "Testing"))
        self.assertIn("not on task 'Testing'", request.problem())

    def test_unknown_task_goes_to_the_pm(self):
        task, _, _, request = self.pick("Design")
        self.assertIsNone(task)
        self.assertEqual((request.kind, request.task), (CREATE_TASK, "Design"))
        self.assertIn("Your tasks: Client Call, Development", request.problem())

    def test_only_task_is_used_when_none_written(self):
        task, _, note, _ = self.pick("", 2)
        self.assertEqual(task["id"], 21)
        self.assertIn("only task", note)

    def test_asks_which_task_when_several_and_none_written(self):
        task, problem, _, request = self.pick("")
        self.assertIsNone(task)
        self.assertIsNone(request)
        self.assertIn("which task", problem)

    def test_no_assigned_task(self):
        task, _, _, request = pick_task("", 9, "X", [{"id": 1, "name": "A", "projectId": 9, "assigned": False}])
        self.assertIsNone(task)
        self.assertEqual(request.kind, ANY_TASK)


class BuildPlanTests(unittest.TestCase):
    def test_plan_rows_and_same_task_added_up(self):
        p = plan_for([raw(hours=2), raw(task="Development", hours=1.5), raw("Minimalist", "", 4)])
        self.assertEqual([(r.project_id, r.task_id, r.seconds) for r in p.rows],
                         [(2, 21, 4 * 3600), (1, 11, int(3.5 * 3600))])
        self.assertEqual(p.problems, [])

    def test_rejects_other_people_dates_cancellations_and_missing_hours(self):
        p = plan_for([raw(person="Mayur"), raw(day=date(2026, 11, 30)), raw(hours=0), raw(project=None),
                      raw(hours=None)])
        self.assertEqual(p.rows, [])
        self.assertEqual(len(p.problems), 5)
        self.assertIn("only your own plan", p.problems[0])
        self.assertIn("only today's plan", p.problems[1])
        self.assertIn("not supported yet", p.problems[2])
        self.assertIn("how many hours", p.problems[4])

    def test_project_checks(self):
        p = plan_for([raw("Apollo"), raw("Apollo", "Design", 1), raw("Old Project"), raw("Nonexistent Thing")])
        self.assertEqual([(r.kind, r.project_id, r.posted) for r in p.requests],
                         [(ADD_TO_PROJECT, 4, ["Development, 2 h", "Design, 1 h"])])
        self.assertTrue(any("not active" in x for x in p.problems))
        self.assertTrue(any("not found" in x for x in p.problems))

    def test_already_allocated_rows_are_skipped(self):
        p = plan_for([raw(hours=2), raw(task="Client Call", hours=1)], existing=[{"projectId": 1, "taskId": 11}])
        self.assertEqual([r.task_id for r in p.rows], [12])
        self.assertEqual(len(p.skipped), 1)

    def test_no_plan_means_no_reply(self):
        self.assertFalse(has_content(plan_for([])))

    def test_reply_asks_for_yes_and_escapes(self):
        p = plan_for([raw(hours=9), raw("Apollo")])
        key = p.requests[0].key
        text = reply_html(TODAY, p, {key: "I have asked the PM, Asha <PM>, to add you to project Apollo."})
        self.assertIn("I read your plan for 27-11-2026", text)
        self.assertIn("Reply yes to save it", text)
        self.assertIn("Protecta / Development: 9 h", text)
        self.assertIn("more than 8 h", text)
        self.assertIn("Apollo: you are not a member of this project in TaskSprint. I have asked the PM, "
                      "Asha &lt;PM&gt;, to add you to project Apollo.", text)
        saved = reply_html(TODAY, p, state="saved")
        self.assertIn("Saved your plan", saved)
        self.assertNotIn("Reply yes", saved)

    def test_classify_reply(self):
        for text in ("yes", "Yes!", "ok", "Confirm", "haan", "\U0001F44D", "✅"):
            self.assertEqual(classify_reply(text), "yes", text)
        for text in ("no", "Cancel", "don't save"):
            self.assertEqual(classify_reply(text), "no", text)
        for text in ("Protecta - Development - 2h", "yes, but Protecta 3h", ""):
            self.assertEqual(classify_reply(text), "plan", text)

    def test_pm_messages(self):
        p = plan_for([raw("Apollo", "Design", 3), raw("Protecta", "Design", 1), raw("Protecta", "Testing", 2)])
        by_kind = {r.kind: r for r in p.requests}
        text = pm_message_html("Asha K", "Sachin Ubale", TODAY, by_kind[ADD_TO_PROJECT], intended_for="Asha K")
        self.assertIn("[TEST, meant for Asha K]", text)
        self.assertIn("Hi Asha, Sachin Ubale posted a work plan for today (Fri 27-11-2026) on <b>Apollo</b> "
                      "(Design, 3 h), but is not a member of this project", text)
        self.assertIn("has no task <b>Design</b>. Please create it",
                      pm_message_html("Asha K", "Sachin Ubale", TODAY, by_kind[CREATE_TASK]))
        self.assertIn("is not on the task <b>Testing</b>",
                      pm_message_html("Asha K", "Sachin Ubale", TODAY, by_kind[ASSIGN_TASK]))

    def test_classify_my_tasks(self):
        for text in ("my tasks", "My Projects", "tasks"):
            self.assertEqual(classify_reply(text), "my_tasks", text)

    def test_requested_html(self):
        self.assertIn("Tell me the project and the task", requested_html([]))

    def test_self_request_is_only_asking_to_be_added(self):
        from services.chat_allocations import self_request
        self.assertTrue(self_request("add me to Archival - Data Validation Testing"))
        self.assertTrue(self_request("please assign myself to CEMCO QA"))
        self.assertFalse(self_request("give me resource and there projects"))
        self.assertFalse(self_request("show me who is on Flatirons"))
        self.assertIn("Asha K: add you to project Apollo", requested_html([("Asha K", "add you to project Apollo")]))


class FakeResponse:
    def __init__(self, status, body, cookies=None):
        self.status_code, self._body, self.headers, self.text = status, body, {}, str(body)
        self._cookies = cookies or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeHttp:
    def __init__(self, login_ok=True, post_result=None):
        self.cookies, self.calls, self.login_ok = {}, [], login_ok
        self.post_result = post_result or FakeResponse(200, {"success": True, "data": [{"count": 1}]})

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        return FakeResponse(200, {"csrfToken": "abc"})

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        if self.login_ok:
            self.cookies["__Secure-next-auth.session-token"] = "jwt"
            return FakeResponse(200, {"url": "https://x/"})
        return FakeResponse(401, {"url": "https://x/api/auth/error?error=CredentialsSignin"})

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.post_result


class TaskSprintClientTests(unittest.TestCase):
    def test_login_and_create_allocation_body(self):
        http = FakeHttp()
        c = TaskSprintClient("https://ts.example/", "agent@x.com", "pw", http=http)
        c.create_allocation(7, TODAY, [{"employeeId": 60, "taskId": 11, "seconds": 7200}])
        login = http.calls[1]
        self.assertEqual(login[1], "https://ts.example/api/auth/callback/credentials")
        self.assertEqual(login[2]["data"]["csrfToken"], "abc")
        method, url, kw = http.calls[-1]
        self.assertEqual((method, url), ("POST", "https://ts.example/api/v1/resource-allocation"))
        self.assertEqual(kw["json"], {"projectId": 7, "date": "2026-11-27", "repetationType": "DontRepeat",
                                      "tasksData": [{"employeeId": 60, "taskId": 11, "duration": 7200}]})

    def test_own_plan_sends_notify_false(self):
        http = FakeHttp()
        c = TaskSprintClient("https://ts.example/", "agent@x.com", "pw", http=http)
        c.create_allocation(7, TODAY, [{"employeeId": 60, "taskId": 11, "seconds": 7200}], notify=False)
        self.assertIs(http.calls[-1][2]["json"]["notify"], False)

    def test_login_failure(self):
        c = TaskSprintClient("https://ts.example", "agent@x.com", "bad", http=FakeHttp(login_ok=False))
        with self.assertRaises(TaskSprintError):
            c.login()

    def test_refused_request(self):
        http = FakeHttp(post_result=FakeResponse(500, {"success": False, "message": "Some Internal Error"}))
        c = TaskSprintClient("https://ts.example", "agent@x.com", "pw", http=http)
        with self.assertRaises(TaskSprintError):
            c.create_allocation(7, TODAY, [{"employeeId": 60, "taskId": 11, "seconds": 3600}])

    def test_settings_required(self):
        with self.assertRaises(TaskSprintError):
            TaskSprintClient("", "a@x.com", "pw")


class FakeTeams:
    sender_id = "agent-id"

    def __init__(self, messages):
        self.messages, self.sent = messages, []

    def open_chat(self, email):
        return "chat-1"

    def read_chat(self, chat_id, since):
        return self.messages

    def send(self, to, html_text):
        self.sent.append((to, html_text))
        return SendResult(True)


class FakeExtractor:
    def __init__(self, rows):
        self.rows, self.seen = rows, []

    def extract(self, messages, people, projects, context=()):
        self.seen.append([m.id for m in messages])
        self.context = [m.text for m in context]
        return [r for r in self.rows if r.message_id in {m.id for m in messages}]


class FakeIntents:
    def __init__(self, by_text=None):
        self.by_text = by_text or {}

    def classify(self, text, context=(), role="employee", today=None):
        return self.by_text.get(text, Intent("plan"))


class FakeWriter:
    """Stands in for the AI reply writer; reply="" means the AI failed (fixed text is used)."""

    def __init__(self, reply=""):
        self.reply, self.calls = reply, []

    def write(self, text, context, facts):
        self.calls.append((text, facts))
        return self.reply


class FakeClient:
    def __init__(self, fail_projects=()):
        self.created, self.fail = [], set(fail_projects)

    def create_allocation(self, project_id, day, tasks, notify=True):
        if project_id in self.fail:
            raise TaskSprintError("POST /resource-allocation: 500")
        self.created.append((project_id, day, tasks))
        self.notify = notify


class FakeQuery:
    """Enough of a SQLAlchemy query for the agent: filter_by/order_by/first/all on a model, filter/all on a column."""

    def __init__(self, store, model, column=None, kw=None):
        self.store, self.model, self.column, self.kw = store, model, column, kw or {}

    def _rows(self):
        return [r for r in self.store.objects if type(r).__name__ == self.model
                and all(getattr(r, k) == v for k, v in self.kw.items())]

    def filter(self, *_):
        return self

    def filter_by(self, **kw):
        return FakeQuery(self.store, self.model, self.column, kw)

    def order_by(self, *_):
        return self      # the agent only orders by id descending: first() returns the newest

    def first(self):
        rows = self._rows()
        return rows[-1] if rows else None

    def all(self):
        rows = self._rows()
        return [(getattr(r, self.column),) for r in rows] if self.column else rows


class FakeStore:
    def __init__(self):
        self.objects = []

    def query(self, what):
        if hasattr(what, "__tablename__"):
            return FakeQuery(self, what.__name__)
        return FakeQuery(self, what.class_.__name__, what.key)     # a column such as Model.message_id

    def add(self, row):
        if type(row).__name__ == "ChatAllocationMessage":    # like the real VARCHAR(16) column
            assert len(row.status) <= 16, f"status too long for the table: {row.status}"
        if hasattr(type(row), "__tablename__") and getattr(row, "id", 0) is None:
            row.id = 1000 + len(self.objects)          # like the database: an id once added
        self.objects.append(row)

    def commit(self):
        pass

    def of(self, model):
        return [r for r in self.objects if type(r).__name__ == model]


class User:
    id, name, email = 60, "Sachin Ubale", "sachin@x.com"


class AgentTests(unittest.TestCase):
    test_to = ""
    ignore_ids, pm_ids = "", ""      # never the real .env lists
    pm_of = set()                    # projects where the person (user 60) is the PM

    def run_agent(self, messages, rows, client=None, store=None, dry_run=False, intents=None, writer=None, ack=False,
                  remind=None, assistant=False):
        from agents import chat_allocation_agent as ca
        teams, client, store = FakeTeams(messages), client or FakeClient(), store or FakeStore()
        self.extractor = FakeExtractor(rows)
        agent = ca.ChatAllocationAgent(dry_run=dry_run, today=TODAY, teams=teams, client=client,
                                       extractor=self.extractor, store=store, intents=intents or FakeIntents(),
                                       writer=writer or FakeWriter(), ack=ack, remind=remind, assistant=assistant)
        session = mock.MagicMock()
        projects = [{"id": i, "name": n, "active": i in ACTIVE, "statusName": "In Progress",
                     "pmId": 60 if i in self.pm_of else 70 + i, "pmName": "Asha K", "pmEmail": f"pm{i}@x.com"} for i, n in PROJECTS.items()]
        with mock.patch.object(ca, "get_db_session", lambda: iter([session])), \
                mock.patch.object(ca.ProjectRepository, "get_projects_for_matching", lambda s: projects), \
                mock.patch.object(ca.ProjectUserRepository, "get_member_project_ids", lambda s, u: sorted(MEMBER)), \
                mock.patch.object(ca.TaskRepository, "get_active_tasks_in_projects",
                                  lambda s, p, u: [t for ts in TASKS.values() for t in ts]), \
                mock.patch.object(ca.ResourceAllocationRepository, "get_user_day_allocations", lambda s, u, d: []), \
                mock.patch.object(ca, "load_aliases", lambda: ({}, {})), \
                mock.patch.object(ca.settings, "chat_allocation_users", "sachin@x.com"), \
                mock.patch.object(ca.settings, "teams_dm_test_recipient", self.test_to), \
                mock.patch.object(ca.settings, "ignore_ids", self.ignore_ids), \
                mock.patch.object(ca.settings, "chat_pm_ids", self.pm_ids), \
                mock.patch.object(ca, "_id_to_email", lambda: {}), \
                mock.patch.object(ca.ChatAllocationAgent, "_load_people", lambda self, e: [("sachin@x.com", User())]):
            result = agent.run()
        return result, teams, client, store

    def msg(self, mid, text="Protecta - Development - 2h", sender_id="me", hour=10):
        return ChatMessage(mid, datetime(2026, 11, 27, hour, 0), "Sachin Ubale", text, sender_id=sender_id)

    @staticmethod
    def statuses(store):
        return [(r.message_id, r.status) for r in store.of("ChatAllocationMessage")]

    def test_plan_waits_for_yes_then_saves_once(self):
        store = FakeStore()
        rows = [raw(msg="m1"), raw("Minimalist", "", 3, msg="m1")]
        _, teams, client, _ = self.run_agent([self.msg("m1"), self.msg("r1", sender_id="agent-id")], rows, store=store)
        self.assertEqual(client.created, [])                      # nothing saved before yes
        self.assertIn("Reply yes to save it", teams.sent[0][1])
        self.assertEqual(self.statuses(store), [("m1", "pending")])

        # "yes" in the next run saves the waiting plan
        history = [self.msg("m1"), self.msg("y1", "yes", hour=11)]
        _, teams2, client2, _ = self.run_agent(history, rows, store=store)
        self.assertEqual(sorted(c[0] for c in client2.created), [1, 2])
        self.assertEqual(client2.created[0][2][0]["employeeId"], 60)
        self.assertIs(client2.notify, False)                      # own plan: TaskSprint sends no email
        self.assertIn("Saved your plan", teams2.sent[0][1])
        self.assertEqual(store.of("ChatPendingPlan")[0].status, "confirmed")

        # Nothing new: no reply, nothing saved again; a second yes finds nothing waiting
        _, teams3, client3, _ = self.run_agent(history, rows, store=store)
        self.assertEqual((teams3.sent, client3.created), ([], []))
        _, teams4, client4, _ = self.run_agent(history + [self.msg("y2", "ok", hour=12)], rows, store=store)
        self.assertEqual(client4.created, [])
        self.assertIn("no plan waiting", teams4.sent[0][1])

    def test_plan_and_yes_in_the_same_run(self):
        _, teams, client, _ = self.run_agent([self.msg("m1"), self.msg("y1", "\U0001F44D", hour=11)], [raw(msg="m1")])
        self.assertEqual([c[0] for c in client.created], [1])
        self.assertEqual(len(teams.sent), 1)
        self.assertIn("Reply yes to save it", teams.sent[0][1])
        self.assertIn("Saved your plan", teams.sent[0][1])

    def test_new_plan_replaces_the_waiting_one(self):
        store = FakeStore()
        self.run_agent([self.msg("m1")], [raw(hours=2, msg="m1")], store=store)
        self.run_agent([self.msg("m2", "Protecta - Development - 5h", hour=11)], [raw(hours=5, msg="m2")], store=store)
        _, _, client, _ = self.run_agent([self.msg("y1", "yes", hour=12)], [], store=store)
        self.assertEqual(client.created[0][2][0]["seconds"], 5 * 3600)
        self.assertEqual([p.status for p in store.of("ChatPendingPlan")], ["replaced", "confirmed"])

    def test_no_drops_the_waiting_plan(self):
        store = FakeStore()
        self.run_agent([self.msg("m1")], [raw(msg="m1")], store=store)
        _, teams, client, _ = self.run_agent([self.msg("n1", "no", hour=11)], [], store=store)
        self.assertEqual(client.created, [])
        self.assertIn("not saved", teams.sent[0][1])
        self.assertEqual(store.of("ChatPendingPlan")[0].status, "cancelled")

    def test_dry_run_saves_and_sends_nothing(self):
        store = FakeStore()
        result, teams, client, _ = self.run_agent([self.msg("m1")], [raw(msg="m1"), raw("Apollo", msg="m1")],
                                                  store=store, dry_run=True)
        self.assertEqual((client.created, teams.sent, store.objects), ([], [], []))
        self.assertIn("dry run", result[0]["reply"])
        self.assertIn("would be asked to add the person to project Apollo", result[0]["reply"])

    def test_refused_project_is_reported(self):
        store = FakeStore()
        rows = [raw(msg="m1"), raw("Minimalist", "", 3, msg="m1")]
        self.run_agent([self.msg("m1")], rows, store=store)
        _, teams, client, _ = self.run_agent([self.msg("y1", "yes", hour=11)], [], client=FakeClient(fail_projects={2}),
                                             store=store)
        self.assertEqual([c[0] for c in client.created], [1])
        self.assertIn("TaskSprint did not save it", teams.sent[0][1])
        self.assertEqual(store.of("ChatPendingPlan")[0].status, "partly")

    def test_every_other_message_gets_an_answer(self):
        store = FakeStore()
        intents = FakeIntents({"good morning": Intent("greeting"), "thanks": Intent("thanks"),
                               "how does this work?": Intent("question")})
        _, teams, _, _ = self.run_agent([self.msg("m1", "good morning"), self.msg("m2", "thanks", hour=11),
                                         self.msg("m3", "how does this work?", hour=12)], [], store=store,
                                        intents=intents)
        reply = teams.sent[0][1]
        self.assertIn("<p>Hi Sachin,</p><p>Post today's plan", reply)
        self.assertIn("You're welcome", reply)
        self.assertIn("I save your work plan for today", reply)
        self.assertEqual(self.statuses(store), [("m1", "greeting"), ("m2", "thanks"), ("m3", "question")])

    def test_pm_is_told_once_per_day_and_add_this_task_is_answered(self):
        store = FakeStore()
        _, teams, client, _ = self.run_agent([self.msg("m1")], [raw("Apollo", "Design", 3, msg="m1")], store=store)
        self.assertEqual(client.created, [])
        self.assertEqual([t for t, _ in teams.sent], ["pm4@x.com", "sachin@x.com"])
        self.assertIn("Sachin Ubale posted a work plan", teams.sent[0][1])
        self.assertIn("I have asked the PM, Asha K, to add you to project Apollo.", teams.sent[1][1])
        self.assertEqual(self.statuses(store), [("m1", "needs_fix")])
        self.assertEqual(store.of("ChatPendingPlan"), [])
        # The same request later the same day: the PM is not asked again
        _, teams2, _, _ = self.run_agent([self.msg("m2", hour=11)], [raw("Apollo", "Design", 2, msg="m2")], store=store)
        self.assertEqual([t for t, _ in teams2.sent], ["sachin@x.com"])
        self.assertIn("already asked the PM, Asha K, today", teams2.sent[0][1])
        # "add this new task to me" without naming it: the agent says what it already asked
        intents = FakeIntents({"add this new task to me": Intent("request")})
        _, teams3, _, _ = self.run_agent([self.msg("m3", "add this new task to me", hour=12)], [], store=store,
                                         intents=intents)
        self.assertIn("Asha K: add you to project Apollo", teams3.sent[0][1])

    def test_follow_up_adds_to_the_waiting_plan_and_sees_the_conversation(self):
        store = FakeStore()
        self.run_agent([self.msg("m1")], [raw(hours=2, msg="m1")], store=store)
        question = self.msg("a1", "Which project is the 3 h for?", sender_id="agent-id", hour=11)
        _, teams, _, _ = self.run_agent([self.msg("m1"), question, self.msg("m2", "Minimalist 3hr", hour=12)],
                                        [raw("Minimalist", "", 3, msg="m2")], store=store)
        self.assertEqual(self.extractor.context, ["Protecta - Development - 2h", "Which project is the 3 h for?"])
        self.assertIn("Protecta / Development: 2 h", teams.sent[0][1])
        self.assertIn("Minimalist / Support: 3 h", teams.sent[0][1])
        _, _, client, _ = self.run_agent([self.msg("y1", "yes", hour=13)], [], store=store)
        self.assertEqual(sorted(c[0] for c in client.created), [1, 2])

    def test_replacing_message_drops_the_waiting_rows(self):
        store = FakeStore()
        self.run_agent([self.msg("m1")], [raw(hours=2, msg="m1")], store=store)
        _, teams, _, _ = self.run_agent([self.msg("m2", "only Minimalist 3h", hour=11)],
                                        [raw("Minimalist", "", 3, msg="m2", replaces=True)], store=store)
        self.assertNotIn("Protecta", teams.sent[0][1])

    def test_hours_without_project_are_asked_about(self):
        _, teams, _, _ = self.run_agent([self.msg("m1", "2hr")], [raw(project=None, task="", hours=2, msg="m1")])
        self.assertIn("2 h: for which project and task?", teams.sent[0][1])
        self.assertNotIn("cancelling", teams.sent[0][1])

    def test_request_is_not_read_as_a_plan(self):
        text = "add me to archival data validation test"
        intents = FakeIntents({text: Intent("request", "archival", "data validation test")})
        _, teams, _, _ = self.run_agent([self.msg("m1", text)], [raw(hours=None, msg="m1")], intents=intents)
        self.assertEqual(self.extractor.seen, [])                  # never sent to the plan reader
        self.assertEqual([t for t, _ in teams.sent], ["pm5@x.com", "sachin@x.com"])
        self.assertIn("to add task 'data validation test' in LST NetSuite Data Archival Solution", teams.sent[1][1])

    def test_missing_task_goes_to_the_pm(self):
        _, teams, _, _ = self.run_agent([self.msg("m1")], [raw("Protecta", "Design", 3, msg="m1")])
        self.assertEqual([t for t, _ in teams.sent], ["pm1@x.com", "sachin@x.com"])
        self.assertIn("has no task <b>Design</b>", teams.sent[0][1])
        self.assertIn("there is no task 'Design'", teams.sent[1][1])
        self.assertIn("to add task 'Design' in Protecta for you", teams.sent[1][1])

    def test_request_naming_only_a_task(self):
        """'add me to testing project': no project 'testing', but Protecta has a task Testing he is not on."""
        intents = FakeIntents({"add me to testing project": Intent("request", "testing project")})
        _, teams, _, _ = self.run_agent([self.msg("m1", "add me to testing project")], [], intents=intents)
        self.assertEqual([t for t, _ in teams.sent], ["pm1@x.com", "sachin@x.com"])
        self.assertIn("to put you on task 'Testing' in Protecta", teams.sent[1][1])
        unknown = FakeIntents({"add me to Zeta": Intent("request", "Zeta")})
        _, teams2, _, _ = self.run_agent([self.msg("m2", "add me to Zeta")], [], intents=unknown)
        self.assertIn("could not find an active project or task 'Zeta'", teams2.sent[0][1])
        self.assertIn("Send <b>my tasks</b>", teams2.sent[0][1])

    def test_similar_names_are_suggested(self):
        from services.chat_allocations import suggest
        tasks = {1: TASKS[1], 5: TASKS[5]}
        self.assertEqual(suggest("Protekta app", PROJECTS, ACTIVE, MEMBER, tasks)[0], "Protecta")
        self.assertEqual(suggest("apolo project", PROJECTS, ACTIVE, MEMBER, tasks)[0], "Apollo")
        self.assertEqual(suggest("netsuite archival", PROJECTS, ACTIVE, MEMBER, tasks)[0],
                         "LST NetSuite Data Archival Solution")
        self.assertIn("Protecta - Client Call", suggest("client calls", PROJECTS, ACTIVE, MEMBER, tasks))
        self.assertNotIn("Old Project", suggest("old projct", PROJECTS, ACTIVE, MEMBER, tasks))   # not active
        self.assertEqual(suggest("zzqx", PROJECTS, ACTIVE, MEMBER, tasks), [])
        intents = FakeIntents({"add me to netsuit archive": Intent("request", "netsuit archive")})
        _, teams, _, _ = self.run_agent([self.msg("m3", "add me to netsuit archive")], [], intents=intents)
        self.assertIn("Did you mean: <b>LST NetSuite Data Archival Solution</b>", teams.sent[0][1])

    def test_plan_with_a_misspelled_project_gets_suggestions(self):
        _, teams, client, _ = self.run_agent([self.msg("m1", "Protekta app - Development - 2h")],
                                             [raw("Protekta app", "Development", 2, msg="m1")])
        self.assertEqual(client.created, [])
        self.assertIn("Project 'Protekta app' not found in TaskSprint. Did you mean: Protecta", teams.sent[0][1])

    def test_request_naming_project_and_task(self):
        intents = FakeIntents({"add me to Protecta testing": Intent("request", "Protecta", "Testing"),
                               "add me to Protecta development": Intent("request", "Protecta", "Development")})
        _, teams, _, _ = self.run_agent([self.msg("m1", "add me to Protecta testing")], [], intents=intents)
        self.assertEqual([t for t, _ in teams.sent], ["pm1@x.com", "sachin@x.com"])
        self.assertIn("to put you on task 'Testing' in Protecta", teams.sent[1][1])
        _, teams2, _, _ = self.run_agent([self.msg("m2", "add me to Protecta development")], [], intents=intents)
        self.assertIn("already on task Development", teams2.sent[0][1])

    def test_pm_message_goes_to_test_recipient(self):
        self.test_to = "tester@x.com"
        _, teams, _, _ = self.run_agent([self.msg("m1")], [raw("Apollo", "Design", 3, msg="m1")])
        self.assertEqual(teams.sent[0][0], "tester@x.com")
        self.assertIn("[TEST, meant for Asha K]", teams.sent[0][1])

    def test_pm_test_recipient_wins_for_pm_messages_only(self):
        from agents import chat_allocation_agent as ca
        self.test_to = "tester@x.com"
        with mock.patch.object(ca.settings, "chat_pm_test_recipient", "varad@x.com"):
            _, teams, _, _ = self.run_agent([self.msg("m1")], [raw("Apollo", "Design", 3, msg="m1")])
        self.assertEqual([t for t, _ in teams.sent], ["varad@x.com", "sachin@x.com"])   # the reply still goes to the person
        self.assertIn("[TEST, meant for Asha K]", teams.sent[0][1])

    def test_ignored_pm_only_messaged_when_in_pm_list(self):
        self.ignore_ids = "74"
        _, teams, _, _ = self.run_agent([self.msg("m1")], [raw("Apollo", "Design", 3, msg="m1")])
        self.assertEqual([t for t, _ in teams.sent], ["sachin@x.com"])
        self.assertIn("Ask the PM, Asha K.", teams.sent[0][1])
        self.pm_ids = "74"
        _, teams2, _, _ = self.run_agent([self.msg("m1")], [raw("Apollo", "Design", 3, msg="m1")])
        self.assertEqual([t for t, _ in teams2.sent], ["pm4@x.com", "sachin@x.com"])

    def test_my_tasks_lists_copy_ready_lines(self):
        store = FakeStore()
        intents = FakeIntents()
        _, teams, _, _ = self.run_agent([self.msg("m1", "my tasks")], [], store=store, intents=intents)
        reply = teams.sent[0][1]
        self.assertIn("Protecta - Client Call - _h<br>Protecta - Development - _h", reply)
        self.assertIn("LST NetSuite Data Archival Solution - Data Validation - _h", reply)
        self.assertNotIn("Testing", reply)                      # not on that task
        self.assertNotIn("Old Project", reply)                  # inactive
        self.assertEqual(self.statuses(store), [("m1", "my_tasks")])
        self.assertEqual(self.extractor.seen, [])

    def test_other_messages_are_answered_by_the_ai_from_facts(self):
        writer = FakeWriter("<p>Morning! Ready when you are.</p>")
        store = FakeStore()
        self.run_agent([self.msg("m1")], [raw(msg="m1")], store=store)          # a plan waiting for yes
        intents = FakeIntents({"good morning": Intent("greeting")})
        _, teams, _, _ = self.run_agent([self.msg("m2", "good morning", hour=11)], [], store=store, intents=intents,
                                        writer=writer)
        self.assertIn("Morning! Ready when you are.", teams.sent[0][1])
        text, facts = writer.calls[0]
        self.assertEqual(text, "good morning")
        self.assertEqual(facts["plan_waiting_for_yes"], ["Protecta - Development - 2h"])
        self.assertIn({"project": "Protecta", "tasks": ["Client Call", "Development"]}, facts["my_projects_and_tasks"])

    def test_one_moment_message_comes_first(self):
        _, teams, _, _ = self.run_agent([self.msg("m1")], [raw(msg="m1")], ack=True)
        self.assertEqual(len(teams.sent), 2)
        self.assertIn("One moment", teams.sent[0][1])
        self.assertIn("Reply yes to save it", teams.sent[1][1])

    def test_problems_show_the_format(self):
        _, teams, _, _ = self.run_agent([self.msg("m1", "2hr")], [raw(project=None, task="", hours=2, msg="m1")])
        self.assertIn("Format: <b>Project - Task - Hours</b>", teams.sent[0][1])
        self.assertIn("my tasks", teams.sent[0][1])


class Person:
    def __init__(self, uid, name, email=""):
        self.id, self.name, self.email, self.firstName = uid, name, email or f"u{uid}@x.com", name.split()[0]


class PmCommandTests(unittest.TestCase):
    """Sachin (60) is the PM of Protecta (1). Members: Mayur (allocated), Poonam (nothing), Ravi (waiting chat plan),
    Igor (on IGNORE_ID)."""
    test_to, ignore_ids, pm_ids = "", "64", ""
    pm_of = {1}
    run_agent, msg = AgentTests.run_agent, AgentTests.msg

    def setUp(self):
        from contextlib import ExitStack
        from agents import chat_allocation_agent as ca
        from mcp_server import tools
        self.people = [Person(60, "Sachin Ubale"), Person(61, "Mayur Malode"), Person(62, "Poonam Shah"),
                       Person(63, "Ravi Patil"), Person(64, "Igor Ignored")]
        self.tools_calls = []
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(ca.UserRepository, "get_active_users", lambda s: self.people))
        stack.enter_context(mock.patch.object(ca.ProjectUserRepository, "get_project_members",
                                              lambda s, ids: [(1, 60), (1, 61), (1, 62), (1, 63), (1, 64)]))
        stack.enter_context(mock.patch.object(ca.ResourceAllocationRepository, "get_user_project_day_allocations",
                                              lambda s, a, b: [{"userId": 61, "projectName": "Protecta", "seconds": 4 * 3600}]))
        stack.enter_context(mock.patch("services.teams_plans.load_plans_safe", lambda a, b: []))
        stack.enter_context(mock.patch("utils.date_utils.is_floater_holiday", lambda d, u: False))
        stack.enter_context(mock.patch.object(tools, "project_health", lambda **kw: self.tools_calls.append(kw) or {
            "projects": [{"project": "Protecta", "worst_risk": "high",
                          "flags": [{"issue": "Past end date", "severity": "high"}]}],
            "with_delivery_risk": 1, "with_data_quality_issues": 0}))
        stack.enter_context(mock.patch.object(tools, "logged_hours", lambda *a, **kw: self.tools_calls.append((a, kw)) or {
            "from": "2026-11-23", "to": "2026-11-27", "total_hours": 12,
            "groups": [{"person": "Mayur Malode", "hours": 12}]}))
        self.store = FakeStore()
        from database.agent_store import ChatPendingPlan
        self.store.add(ChatPendingPlan(user_id=63, work_date=TODAY, status="pending",
                                       rows='[{"project_id": 1, "project_name": "Protecta", "task_id": 11, '
                                            '"task_name": "Development", "seconds": 7200, "note": ""}]'))

    def say(self, text, intent, **kw):
        intents = FakeIntents({text: intent})
        self.count = getattr(self, "count", 0) + 1
        _, teams, _, _ = self.run_agent([self.msg(f"p{self.count}", text)], [], store=self.store, intents=intents, **kw)
        return teams

    def test_who_has_not_posted_and_team_today(self):
        reply = self.say("who hasn't posted", Intent("not_posted")).sent[0][1]
        self.assertIn("Poonam Shah", reply)
        self.assertNotIn("Mayur", reply)
        self.assertNotIn("Igor", reply)            # IGNORE_ID
        team = self.say("team today", Intent("team_today")).sent[0][1]
        self.assertIn("<b>Mayur Malode</b>: Protecta 4 h (TaskSprint)", team)
        self.assertIn("<b>Ravi Patil</b>: Protecta 2 h (waiting for yes)", team)
        self.assertIn("No plan yet (1): Poonam Shah", team)

    def test_remind_everyone_who_has_not_posted(self):
        calls = []

        def remind(names, asker, users=None, sender_factory=None):
            calls.append((names, asker, sorted(u.id for u in users)))
            return {"test_mode": False, "results": [{"person": n, "status": "sent"} for n in names]}
        teams = self.say("remind everyone who hasn't posted", Intent("remind", everyone_not_posted=True), remind=remind)
        self.assertEqual(calls, [(["Poonam Shah"], "sachin@x.com", [61, 62, 63])])
        self.assertIn("Poonam Shah: sent", teams.sent[0][1])

    def test_not_a_pm(self):
        self.pm_of = set()
        self.assertIn("for project managers", self.say("team today", Intent("team_today")).sent[0][1])

    def test_done_tells_the_person_once(self):
        from database.agent_store import ChatPmRequest
        self.store.add(ChatPmRequest(id=7, user_id=61, work_date=TODAY, request_key="project:1:", project_id=1,
                                     what="add you to project Protecta", pm_id=60, pm_name="Sachin Ubale",
                                     recipients="x", success=True))
        teams = self.say("done", Intent("done"))
        self.assertEqual(teams.sent[0][0], "u61@x.com")
        self.assertIn("Good news: Sachin Ubale has updated TaskSprint", teams.sent[0][1])
        self.assertIn("Mayur Malode: add Mayur to project Protecta", teams.sent[1][1])
        again = self.say("done", Intent("done"))
        self.assertEqual(len(again.sent), 1)
        self.assertIn("no open requests", again.sent[0][1])

    def test_health_and_hours_stay_within_own_projects(self):
        self.assertIn("is not one of your projects", self.say("how is Apollo", Intent("project_health", "Apollo")).sent[0][1])
        reply = self.say("project health", Intent("project_health")).sent[0][1]
        self.assertIn("<b>Protecta</b> (high): Past end date (high)", reply)
        self.assertEqual(self.tools_calls[-1], {"pm": "Sachin Ubale"})
        hours = self.say("hours on protecta this week", Intent("logged_hours", "protecta", period="this_week")).sent[0][1]
        self.assertIn("Hours on Protecta this week", hours)
        self.assertIn("Mayur Malode: 12 h", hours)
        self.assertEqual(self.tools_calls[-1], (("2026-11-23", "2026-11-27"),
                                                {"person": None, "project": "Protecta", "group_by": "person", "task": None}))

    def test_common_wordings_need_no_ai(self):
        from services.pm_commands import keyword_intent
        self.assertEqual(keyword_intent("who hasn't posted", True).intent, "not_posted")
        self.assertEqual(keyword_intent("Who has not posted today?", True).intent, "not_posted")
        self.assertEqual(keyword_intent("team today", True).intent, "team_today")
        self.assertTrue(keyword_intent("remind everyone who hasn't posted", True).everyone_not_posted)
        self.assertIsNone(keyword_intent("remind Mayur", True))
        self.assertIsNone(keyword_intent("remind Rohit Ballal", True))
        self.assertTrue(keyword_intent("remind all", True).everyone_not_posted)
        self.assertEqual(keyword_intent("done", True).intent, "done")
        self.assertIsNone(keyword_intent("done", False))
        self.assertIsNone(keyword_intent("Protecta - Development - 2h", True))
        # the AI is not even asked for these
        intents = FakeIntents({"who hasn't posted": Intent("question")})
        _, teams, _, _ = self.run_agent([self.msg("k1", "who hasn't posted")], [], store=self.store, intents=intents)
        self.assertIn("Poonam Shah", teams.sent[0][1])

    def test_idle_and_timesheet_wordings(self):
        from services.pm_commands import keyword_intent, period_from_text
        i = keyword_intent("who haven't filled timsheet for last week", True)
        self.assertEqual((i.intent, i.period), ("missing_timesheet", "last_week"))
        self.assertEqual(keyword_intent("pending timesheets", True).intent, "missing_timesheet")
        i = keyword_intent("let me know who is idle for last week and for how many hours", True)
        self.assertEqual((i.intent, i.period), ("idle_hours", "last_week"))
        self.assertEqual(keyword_intent("give me idle hours per person", True).intent, "idle_hours")
        self.assertIsNone(keyword_intent("Idle - Idle - 2h", True))           # a plan line
        self.assertIsNone(keyword_intent("idle 2 h today", True))
        self.assertIsNone(keyword_intent("who is idle last week", False))     # employees: the AI decides
        self.assertEqual(period_from_text("idle hours of vasanth for last work week"), "last_week")
        self.assertEqual(period_from_text("for sachin"), None)

    def test_questions_about_someones_work_are_not_requests(self):
        from services.pm_commands import keyword_intent
        for text in ("get the description he added for ai ml traning", "in LST-training what he did?",
                     "okay can you summaries it and tell me on what topic", "rohans last month logget hours"):
            self.assertEqual(keyword_intent(text, True).intent, "logged_hours", text)
            self.assertIsNone(keyword_intent(text, False), text)       # employees: the AI decides
        self.assertIsNone(keyword_intent("add me to Archival - Data Validation", True))

    def test_follow_up_keeps_the_period(self):
        intents = FakeIntents({"hours of Mayur last week": Intent("logged_hours", people=["Mayur"], period="last_week"),
                               "for poonam": Intent("logged_hours", people=["Poonam"])})
        self.run_agent([self.msg("f1", "hours of Mayur last week"), self.msg("f2", "for poonam")], [],
                       store=self.store, intents=intents)
        self.assertEqual(self.tools_calls[-1], (("2026-11-16", "2026-11-22"),
                                                {"person": "Poonam Shah", "project": None, "group_by": "project", "task": None}))

    def test_member_hours_show_idle_and_other_projects(self):
        from mcp_server import tools
        with mock.patch.object(tools, "logged_hours", lambda *a, **kw: {
                "from": "2026-11-16", "to": "2026-11-22", "total_hours": 40,
                "groups": [{"project": "Protecta", "hours": 20}, {"project": "Idle", "hours": 12},
                           {"project": "Apollo", "hours": 8}]}):
            reply = self.say("hours of Mayur last week", Intent("logged_hours", people=["Mayur"], period="last_week")).sent[0][1]
        self.assertIn("Protecta: 20 h", reply)
        self.assertIn("Idle: 12 h", reply)
        self.assertIn("Other projects: 8 h", reply)
        self.assertNotIn("Apollo", reply)

    def _timesheet_rows(self):
        from database.repositories.timesheet_repo import TimesheetRepository
        project_rows = [{"userId": 61, "userName": "Mayur Malode", "projectName": "Protecta", "seconds": 30 * 3600},
                        {"userId": 61, "userName": "Mayur Malode", "projectName": "Idle", "seconds": 10 * 3600},
                        {"userId": 62, "userName": "Poonam Shah", "projectName": "Idle", "seconds": 3 * 3600},
                        {"userId": 70, "userName": "Not Mine", "projectName": "Idle", "seconds": 40 * 3600}]
        days = [date(2026, 11, 16) + timedelta(days=i) for i in range(5)]
        day_rows = ([{"userId": 61, "date": d, "seconds": 8 * 3600, "draftSeconds": 0} for d in days]
                    + [{"userId": 62, "date": days[0], "seconds": 8 * 3600, "draftSeconds": 8 * 3600},
                       {"userId": 62, "date": days[1], "seconds": 5 * 3600, "draftSeconds": 0}]
                    + [{"userId": 63, "date": d, "seconds": 9 * 3600, "draftSeconds": 0} for d in days])
        return (mock.patch.object(TimesheetRepository, "get_user_project_day_totals", lambda s, a, b: project_rows),
                mock.patch.object(TimesheetRepository, "get_user_day_submitted_totals", lambda s, a, b: day_rows))

    def test_idle_hours_of_the_team(self):
        a, b = self._timesheet_rows()
        with a, b:
            reply = self.say("idle hours per person", Intent("idle_hours", period="last_week")).sent[0][1]
        self.assertIn("Mayur Malode</li>", reply.replace(": <b>10 h</b> idle of 40 h logged", "</li>"))
        self.assertIn("Poonam Shah: <b>3 h</b> idle of 3 h logged", reply)
        self.assertNotIn("Not Mine", reply)                  # not on the PM's projects
        self.assertIn("16-11-2026 to 22-11-2026", reply)

    def test_who_has_not_filled_timesheets(self):
        a, b = self._timesheet_rows()
        with a, b, mock.patch("utils.date_utils.is_holiday", lambda d: False):
            reply = self.say("who haven't filled timesheet last week",
                             Intent("missing_timesheet", period="last_week")).sent[0][1]
        self.assertIn("<b>Poonam Shah</b>: nothing logged Wed 18-11, Thu 19-11, Fri 20-11; "
                      "in Draft, not submitted Mon 16-11; short Tue 17-11 (3 h to log)", reply)
        self.assertNotIn("Mayur", reply)
        self.assertNotIn("Ravi", reply)
        self.assertNotIn("Igor", reply)                      # IGNORE_ID

    def test_a_failing_message_is_answered_once_not_retried(self):
        from agents import chat_allocation_agent as ca
        with mock.patch.object(ca.ChatAllocationAgent, "_pm_team_today", side_effect=RuntimeError("boom")):
            teams = self.say("team today", Intent("team_today"))
        self.assertIn("something went wrong", teams.sent[-1][1])
        self.assertIn(("p1", "error"), AgentTests.statuses(self.store))
        _, again, _, _ = self.run_agent([self.msg("p1", "team today")], [], store=self.store,
                                        intents=FakeIntents({"team today": Intent("team_today")}))
        self.assertEqual(again.sent, [])                      # handled: no second ack or reply

    def test_pm_questions_go_to_the_assistant(self):
        class FakeAssistant:
            def __init__(self, fail=False):
                self.asked, self.fail = [], fail

            def answer(self, question, context, data):
                if self.fail:
                    raise RuntimeError("OpenAI down")
                self.asked.append((question, sorted(data.ctx["managed"])))
                return "<p>Sanket Lokhande, FS - Development: <b>8.5 h</b></p>"

        a = FakeAssistant()
        reply = self.say("hours of sanket on FS-Development", Intent("logged_hours"), assistant=a).sent[0][1]
        self.assertIn("<b>8.5 h</b>", reply)
        self.assertEqual(a.asked, [("hours of sanket on FS-Development", [1])])
        self.assertIn(("p1", "pm_question"), AgentTests.statuses(self.store))
        self.say("how many people worked on Protecta and for how long?", Intent("question"), assistant=a)
        self.assertEqual(len(a.asked), 2)                    # any question from a PM
        self.say("get the description he added for ai ml traning", Intent("request"), assistant=a)
        self.assertEqual(len(a.asked), 3)                    # misread as a request, still a question
        self.say("anything odd in the data?", Intent("other"), assistant=a)
        self.assertEqual(len(a.asked), 4)
        # actions stay fixed commands
        self.say("done", Intent("done"), assistant=a)
        self.say("add me to Apollo - Testing", Intent("request", "Apollo", "Testing"), assistant=a)
        self.assertEqual(len(a.asked), 4)
        # free text the AI read as "my tasks" (Varad: "list of all project where i m pm"): the assistant answers it
        self.say("give me list of all project where i m pm", Intent("my_tasks"), assistant=a)
        self.assertEqual(len(a.asked), 5)
        reply = self.say("my tasks", Intent("my_tasks"), assistant=a).sent[0][1]     # the fixed words: the list
        self.assertEqual(len(a.asked), 5)
        self.assertIn("Your projects and tasks", reply)
        # OpenAI down: the fixed answer for the command
        reply = self.say("team today", Intent("team_today"), assistant=FakeAssistant(fail=True)).sent[0][1]
        self.assertIn("No plan yet (1): Poonam Shah", reply)
        # an employee never reaches it
        self.pm_of = set()
        self.say("which tasks do I have", Intent("question"), assistant=a)
        self.assertEqual(len(a.asked), 5)

    def test_dates_named_in_the_question(self):
        from services.chat_intent import parse_intent
        base = {"intent": "logged_hours", "project": "CEMCO", "task": None, "people": ["Sanket"],
                "everyone_not_posted": False, "period": "this_month"}
        i = parse_intent({**base, "start_date": "2026-11-01", "end_date": "2026-11-07"})
        self.assertEqual((i.start_date, i.end_date, i.period), (date(2026, 11, 1), date(2026, 11, 7), None))
        i = parse_intent({**base, "start_date": "2026-11-12", "end_date": None})       # one day
        self.assertEqual((i.start_date, i.end_date), (date(2026, 11, 12), date(2026, 11, 12)))
        i = parse_intent({**base, "start_date": "nonsense", "end_date": "2026-11-07"})  # bad dates: use the period
        self.assertEqual((i.start_date, i.period), (None, "this_month"))
        i = parse_intent({**base, "start_date": "2026-11-09", "end_date": "2026-11-02"})
        self.assertEqual((i.start_date, i.period), (None, "this_month"))
        hours = self.say("hours of Mayur on protecta in the 1st week of this month",
                         Intent("logged_hours", "protecta", people=["Mayur"],
                                start_date=date(2026, 11, 1), end_date=date(2026, 11, 7))).sent[0][1]
        self.assertEqual(self.tools_calls[-1][0], ("2026-11-01", "2026-11-07"))
        self.assertIn("between the dates asked", hours)

    def test_period_dates(self):
        from services.pm_commands import period_dates
        self.assertEqual(period_dates("last_week", TODAY)[:2], (date(2026, 11, 16), date(2026, 11, 22)))
        self.assertEqual(period_dates("last_month", TODAY)[:2], (date(2026, 10, 1), date(2026, 10, 31)))
        self.assertEqual(period_dates(None, TODAY)[2], "this week")


class WatchTests(unittest.TestCase):
    def test_office_hours(self):
        from agents.chat_allocation_agent import in_office_hours
        self.assertTrue(in_office_hours(datetime(2026, 11, 27, 8, 30)))
        self.assertFalse(in_office_hours(datetime(2026, 11, 27, 20, 30)))
        self.assertFalse(in_office_hours(datetime(2026, 11, 28, 12, 0)))   # Saturday

    def test_watch_runs_in_office_hours_and_survives_errors(self):
        from agents import chat_allocation_agent as ca
        times = iter([datetime(2026, 11, 27, 7, 0), datetime(2026, 11, 27, 10, 0), datetime(2026, 11, 27, 10, 1)])
        sleeps, runs = [], []

        def fake_run(agent):
            runs.append(agent)
            if len(runs) == 1:
                raise RuntimeError("Graph hiccup")
            return []

        with mock.patch.object(ca.ChatAllocationAgent, "run", fake_run), \
                mock.patch.object(ca.ChatAllocationAgent, "_make_teams", staticmethod(lambda store: FakeTeams([]))), \
                mock.patch("database.agent_store.get_agent_session", lambda: mock.MagicMock()):
            ca.watch(interval=20, sleep=sleeps.append, now=lambda: next(times), rounds=3)
        self.assertEqual(sleeps, [300, 20, 20])
        self.assertEqual(len(runs), 2)


if __name__ == "__main__":
    unittest.main()


class ChatUsersOnIgnoreIdTests(unittest.TestCase):
    def test_listed_people_use_the_chat_even_on_ignore_id(self):
        from agents import chat_allocation_agent as ca
        tester, gone = Person(59, "Sanket Bute"), Person(70, "Old")
        tester.email, gone.email = "sanket@x.com", "old@x.com"
        with mock.patch.object(ca, "get_db_session", lambda: iter([mock.MagicMock()])), \
                mock.patch.object(ca.UserRepository, "get_active_users", lambda s: [tester]), \
                mock.patch.object(ca, "_email_maps", lambda: {}), \
                mock.patch.object(ca.settings, "ignore_ids", "59"):
            people = ca.ChatAllocationAgent(dry_run=True, today=TODAY)._load_people(["sanket@x.com", "old@x.com"])
        self.assertEqual([(e, u.id) for e, u in people], [("sanket@x.com", 59)])     # not active: skipped


class PersonAlertTests(unittest.TestCase):
    def test_alert_only_after_three_failed_rounds_in_a_row(self):
        from agents import chat_allocation_agent as ca
        ca.PERSON_FAILS.clear()
        agent = ca.ChatAllocationAgent(teams=FakeTeams([]), store=FakeStore(), today=TODAY)
        sent = []
        with mock.patch.object(ca.ChatAllocationAgent, "_handle_person", side_effect=RuntimeError("504 Gateway Timeout")), \
                mock.patch.object(ca.ChatAllocationAgent, "_lock", lambda s, st, take=True: True), \
                mock.patch("services.observability.alert", lambda key, title, body, **kw: sent.append(title)):
            for _ in range(2):
                agent.run(people=[("varad@x.com", User())])
            self.assertEqual(sent, [])
            agent.run(people=[("varad@x.com", User())])
            self.assertEqual(len(sent), 1)
        with mock.patch.object(ca.ChatAllocationAgent, "_handle_person", return_value=None), \
                mock.patch.object(ca.ChatAllocationAgent, "_lock", lambda s, st, take=True: True):
            agent.run(people=[("varad@x.com", User())])
        self.assertNotIn("varad@x.com", ca.PERSON_FAILS)
