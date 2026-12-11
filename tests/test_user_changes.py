import unittest
from types import SimpleNamespace
from unittest import mock

from services import teams_cards as tc
from services import user_changes as uc
from services.tasksprint_api import TaskSprintError
from tests import test_chat_allocations as tca
from tests import test_pm_changes as tpc
from tests.test_teams_cards import CardTeams, inputs

ROLES = [{"id": 1, "name": "System Admin", "isAdmin": 1}, {"id": 2, "name": "Employee", "isAdmin": 0},
         {"id": 3, "name": "Project Admin", "isAdmin": 0}, {"id": 4, "name": "Project Manager", "isAdmin": 0}]
DEPARTMENTS = [{"id": 2, "name": "Development"}, {"id": 5, "name": "QA"}]
CALENDARS = [{"id": 1, "name": "Default Work Calendar"}]
SUPERVISORS = [SimpleNamespace(id=60, name="Sachin Ubale"), SimpleNamespace(id=65, name="Varad Kulkarni")]


def taken(email):
    return "TaskSprint already has Mayur Malode (user 61, active) with mayur@lstconsultancy.com." \
        if email == "mayur@lstconsultancy.com" else ""


LOOKUPS = (ROLES, DEPARTMENTS, CALENDARS, SUPERVISORS, taken)


class WordingTests(unittest.TestCase):
    def test_new_user_wordings(self):
        self.assertEqual(uc.new_user_intent("new user"), {})
        self.assertEqual(uc.new_user_intent("please onboard a new joiner"), {})
        self.assertEqual(uc.new_user_intent("add new employee Rohan Patil rohan.patil@lstconsultancy.com"),
                         {"email": "rohan.patil@lstconsultancy.com", "first_name": "Rohan", "last_name": "Patil"})
        self.assertEqual(uc.new_user_intent("create user account for neha sharma"),
                         {"first_name": "Neha", "last_name": "Sharma"})
        self.assertEqual(uc.new_user_intent("can you add a new resource in tasksprint named Amit Rao"),
                         {"first_name": "Amit", "last_name": "Rao"})

    def test_not_a_new_account(self):
        for text in ("add new user to Protecta", "add user Mayur", "how do I add a new user?",
                     "add new member to LST Activities", "create a new project Acme", "remove Mayur from Protecta"):
            self.assertIsNone(uc.new_user_intent(text), text)

    def test_keyword_intent_only_for_pms(self):
        from services import pm_commands as pmc
        self.assertEqual(pmc.keyword_intent("add a new user", True).intent, "new_user")
        self.assertNotEqual(getattr(pmc.keyword_intent("add a new user", False), "intent", None), "new_user")

    def test_key_value_lines(self):
        got = uc.parse_lines("First name: Rohan\nLast name: Patil\nEmail - rohan@lstconsultancy.com\n"
                             "Designation: Developer\nDepartment: QA\nJoining date: 15-12-2026\nBillable: yes\n"
                             "random text")
        self.assertEqual(got, {"first_name": "Rohan", "last_name": "Patil", "email": "rohan@lstconsultancy.com",
                               "designation": "Developer", "department": "QA", "hiring_date": "2026-12-15",
                               "billable": True})
        self.assertEqual(uc.parse_lines("Name: Kiran Joshi"), {"first_name": "Kiran", "last_name": "Joshi"})
        self.assertEqual(uc.parse_lines("how many hours did Mayur log"), {})


class ResolveTests(unittest.TestCase):
    def resolve(self, manager=False, **data):
        base = {"first_name": "Rohan", "last_name": "Patil", "email": "rohan@lstconsultancy.com",
                "designation": "Developer"}
        return uc.resolve({**base, **data}, ROLES, DEPARTMENTS, SUPERVISORS, CALENDARS, taken, manager)

    def test_ready_with_defaults(self):
        r = self.resolve()
        self.assertTrue(r.ready)
        body = r.body()
        self.assertEqual(body["roleId"], 2)                       # Employee by default
        self.assertEqual(body["workCalendarId"], 1)
        self.assertEqual((body["billableCost"], body["billableRate"], body["type"]), (1, 1, "Employee"))
        self.assertFalse(body["canBePM"])

    def test_missing_and_wrong(self):
        r = uc.resolve({"first_name": "Rohan", "email": "not-an-email"}, ROLES, DEPARTMENTS, SUPERVISORS, CALENDARS,
                       taken, False)
        self.assertEqual(r.missing, ["Last name", "Designation"])
        self.assertIn("'not-an-email' is not a valid email.", r.problems)
        self.assertFalse(self.resolve(hiring_date="31-02-2026").ready)
        self.assertFalse(self.resolve(department="Finance").ready)

    def test_email_already_in_tasksprint(self):
        r = self.resolve(email="mayur@lstconsultancy.com")
        self.assertIn("already has Mayur Malode", r.problems[0])

    def test_other_domain_is_only_a_note(self):
        r = self.resolve(email="rohan@gmail.com")
        self.assertTrue(r.ready)
        self.assertIn("not an @lstconsultancy.com address", r.notes[0])

    def test_pm_cannot_give_admin_roles_management_can(self):
        r = self.resolve(role="System Admin")
        self.assertIn("Only management can give the System Admin role", r.problems[0])
        self.assertEqual(self.resolve(role="Project Manager").role["id"], 4)
        self.assertTrue(self.resolve(role="Project Manager").body()["canBePM"])
        self.assertEqual(self.resolve(manager=True, role="System Admin").role["id"], 1)

    def test_optional_fields(self):
        r = self.resolve(department="qa", supervisor="Varad", type="contractor", hiring_date="2026-12-15")
        body = r.body()
        self.assertEqual((body["departmentId"], body["supervisorId"], body["type"], body["hiringDate"]),
                         (5, 65, "Contractor", "2026-12-15"))


class InviteClient(tpc.FakeChangeClient):
    def __init__(self, refuse_with=None):
        super().__init__()
        self.refuse_with = refuse_with

    def invite_user(self, body):
        if self.refuse_with:
            raise TaskSprintError(f"POST /users/invite: 500 {self.refuse_with}")
        self.calls.append(("invite_user", body))
        return {"id": 130, "email": body["email"]}


class ChatFlow(unittest.TestCase):
    """Sachin (60) is a PM switched on for changes; the new-user lookups are fixed."""
    c = tpc.ChatFlowTests
    test_to, ignore_ids, pm_ids, pm_of, change_ids = c.test_to, c.ignore_ids, c.pm_ids, c.pm_of, c.change_ids
    run_agent, msg, setUp = c.run_agent, c.msg, c.setUp
    managers = ""

    def say(self, text, client, app=False):
        from agents import chat_allocation_agent as ca
        with mock.patch.object(ca.ChatAllocationAgent, "_new_user_lookups", lambda s: LOOKUPS), \
                mock.patch.object(ca.settings, "chat_manager_ids", self.managers):
            if app:
                with mock.patch.object(tca, "FakeTeams", CardTeams):
                    return tpc.ChatFlowTests.say(self, text, client)
            return tpc.ChatFlowTests.say(self, text, client)

    def press(self, value, client):
        return self.say(tc.value_text(value), client, app=True)

    def test_text_chat_lines_then_yes(self):
        client = InviteClient()
        form = self.say("add new employee Rohan Patil", client).sent[0][1]
        self.assertIn("First name: Rohan", form)
        self.assertIn("Employee / Project Manager", form)         # a PM: only these roles
        self.assertNotIn("System Admin", form)
        summary = self.say("Email: rohan@lstconsultancy.com\nDesignation: Developer\nDepartment: QA", client).sent[0][1]
        self.assertIn("TaskSprint will email an invitation to <b>rohan@lstconsultancy.com</b>", summary)
        self.assertEqual(client.calls, [])                          # nothing before yes
        self.assertIn("clear <b>yes</b>", self.say("ok", client).sent[0][1])
        self.assertEqual(client.calls, [])
        done = self.say("yes", client).sent[0][1]
        body = client.calls[0][1]
        self.assertEqual((body["firstName"], body["lastName"], body["email"], body["roleId"], body["departmentId"]),
                         ("Rohan", "Patil", "rohan@lstconsultancy.com", 2, 5))
        self.assertIn("Created <b>Rohan Patil</b> in TaskSprint (user id 130)", done)
        draft = self.store.of("ChatUserDraft")[0]
        self.assertEqual((draft.status, draft.new_user_id), ("created", 130))
        self.assertNotIn("still open", self.say("yes", client).sent[0][1])
        self.assertEqual(len(client.calls), 1)                      # never twice

    def test_cancel(self):
        client = InviteClient()
        self.say("new user", client)
        self.assertIn("new user is cancelled", self.say("cancel", client).sent[0][1])
        self.assertEqual(self.store.of("ChatUserDraft")[0].status, "cancelled")
        self.assertEqual(client.calls, [])

    def test_only_switched_on_pms_and_management(self):
        self.change_ids = "4,65"
        client = InviteClient()
        self.assertIn("not switched on", self.say("new user", client).sent[0][1])
        self.assertEqual(self.store.of("ChatUserDraft"), [])
        self.managers = "60"                                        # management may, with any role
        form = self.say("new user", client).sent[0][1]
        self.assertIn("System Admin", form)

    def test_refused_by_tasksprint(self):
        client = InviteClient(refuse_with="This User already exists.")
        self.say("new user", client)
        self.say("Name: Rohan Patil\nEmail: rohan@lstconsultancy.com\nDesignation: Developer", client)
        reply = self.say("yes", client).sent[0][1]
        self.assertIn("did not create the user", reply)
        self.assertEqual(self.store.of("ChatUserDraft")[0].status, "open")

    def test_app_form_to_created(self):
        client = InviteClient()
        teams = self.say("new user", client, app=True)
        form = teams.cards[0][1]
        fields = inputs(form)
        self.assertEqual([c["value"] for c in fields["role"]["choices"]], ["Employee", "Project Manager"])
        self.assertEqual(fields["role"]["value"], "Employee")
        self.assertEqual([a["data"]["action"] for a in form["actions"]], ["user_submit", "user_cancel"])
        draft = self.store.of("ChatUserDraft")[0]
        half = self.press({"action": "user_submit", "draft": draft.id, "first_name": "Rohan", "last_name": "Patil",
                           "email": "mayur@lstconsultancy.com", "role": "Employee"}, client).cards[0][1]
        self.assertIn("already has Mayur Malode", half["body"][1]["text"])       # still a form: what to fix
        ready = self.press({"action": "user_submit", "draft": draft.id, "first_name": "Rohan", "last_name": "Patil",
                            "email": "rohan@lstconsultancy.com", "designation": "Developer", "role": "Project Manager",
                            "supervisor": "65", "type": "Employee", "billable": "yes"}, client).cards[0][1]
        self.assertEqual([a["data"]["action"] for a in ready["actions"]], ["user_create", "user_edit", "user_cancel"])
        self.assertEqual(client.calls, [])                                       # nothing before Create user
        created = self.press({"action": "user_create", "draft": draft.id}, client)
        body = client.calls[0][1]
        self.assertEqual((body["roleId"], body["supervisorId"], body["billable"], body["canBePM"]), (4, 65, True, True))
        self.assertIn("Created <b>Rohan Patil</b>", created.sent[-1][1])
        late = self.press({"action": "user_create", "draft": draft.id}, client)  # an old card pressed again
        self.assertIn("already created or cancelled", late.sent[-1][1])
        self.assertEqual(len(client.calls), 1)

    def test_cancel_button(self):
        client = InviteClient()
        self.say("new user", client, app=True)
        draft = self.store.of("ChatUserDraft")[0]
        reply = self.press({"action": "user_cancel", "draft": draft.id}, client)
        self.assertIn("new user is cancelled", reply.sent[-1][1])
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()
