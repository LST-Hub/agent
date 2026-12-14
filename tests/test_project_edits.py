import unittest
from types import SimpleNamespace

from mcp_server import tools
from services import project_edits as pe

STATUSES = [{"id": 1, "name": "Open"}, {"id": 2, "name": "Not Started"}, {"id": 3, "name": "Inprogress"},
            {"id": 4, "name": "Completed"}, {"id": 5, "name": "Halted"}, {"id": 6, "name": "Closed"},
            {"id": 7, "name": "Cancelled"}]
PRIORITIES = [{"id": 1, "name": "High"}, {"id": 2, "name": "Medium"}, {"id": 3, "name": "Low"},
              {"id": 4, "name": "Urgent"}]
TYPES = [{"id": 1, "name": "Fixed billing"}, {"id": 2, "name": "Time and Material"},
         {"id": 3, "name": "Retainer/Dedicated Support"}, {"id": 4, "name": "Internal NS Product"},
         {"id": 5, "name": "Internal SF Product"}, {"id": 6, "name": "AI ML"}]
USERS = [SimpleNamespace(id=4, name="Rutuja Lohokare", email="rutuja@x.com"),
         SimpleNamespace(id=65, name="Varad Khaire", email="varad@x.com")]
BODY = {"projectName": "NetSuite - Plaid Integration", "statusId": 4, "priorityId": None, "pmId": 4,
        "projectTypeId": 4, "startDate": None, "estimatedEndDate": "2025-10-30T00:00:00.000Z", "actualEndDate": None,
        "estimatedTime": 0, "billable": False, "ticket": False, "description": None,
        "canSupervisorApproveTime": False}


def resolve(changes):
    return pe.resolve(changes, BODY, STATUSES, PRIORITIES, TYPES, USERS, tools.resolve_person)


class ResolveTests(unittest.TestCase):
    def test_names_as_people_say_them(self):
        for said, want in [("in progress", "Inprogress"), ("In-Progress", "Inprogress"), ("on hold", "Halted"),
                           ("done", "Completed"), ("not started", "Not Started"), ("canceled", "Cancelled")]:
            self.assertEqual(pe.match_name(said, STATUSES)["name"], want, said)
        for said, want in [("T&M", "Time and Material"), ("time and materials", "Time and Material"),
                           ("fixed price", "Fixed billing"), ("retainer", "Retainer/Dedicated Support"),
                           ("AI/ML", "AI ML"), ("internal sf product", "Internal SF Product")]:
            self.assertEqual(pe.match_name(said, TYPES)["name"], want, said)
        self.assertIsNone(pe.match_name("purple", STATUSES))

    def test_many_fields(self):
        new, lines, notes = resolve({"status": "in progress", "project_type": "T&M", "pm": "Varad",
                                     "estimated_end_date": "2027-01-31", "estimate_hours": 120, "billable": True,
                                     "priority": "high", "name": "NetSuite Plaid Connector"})
        self.assertEqual(new, {"statusId": 3, "projectTypeId": 2, "pmId": 65, "estimatedEndDate": "2027-01-31",
                               "estimatedTime": 432000, "billable": True, "priorityId": 1,
                               "projectName": "NetSuite Plaid Connector"})
        self.assertIn(("Status", "Completed", "Inprogress"), lines)
        self.assertIn(("Project manager", "Rutuja Lohokare", "Varad Khaire"), lines)
        self.assertIn(("Estimated end date", "2025-10-30", "2027-01-31"), lines)
        self.assertEqual(notes, [])

    def test_same_value_bad_value_and_warnings(self):
        new, lines, notes = resolve({"status": "completed", "project_type": "purple", "start_date": "next week",
                                     "billable": "maybe", "estimated_end_date": "none"})
        self.assertEqual(new, {"estimatedEndDate": None})
        self.assertIn("Status is already Completed.", notes)
        self.assertTrue(any("Project type 'purple' is not one of" in n for n in notes))
        self.assertTrue(any("is not a date" in n for n in notes))
        self.assertIn("Billable: say yes or no.", notes)
        _, _, notes = resolve({"status": "Closed"})
        self.assertEqual(notes, [])
        new, _, notes = pe.resolve({"status": "done"}, {**BODY, "statusId": 3}, STATUSES, PRIORITIES, TYPES,
                                   USERS, tools.resolve_person)
        self.assertTrue(any("not shown in the TaskSprint timesheet" in n for n in notes))


if __name__ == "__main__":
    unittest.main()
