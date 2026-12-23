import json
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from services import pm_assistant as pa
from services.allocation_matching import NameMatcher

TODAY = date(2026, 11, 30)
PROJECTS = {1: "Project Waypoint - Opportunity Portal", 2: "CEMCO", 7: "Idle", 9: "TrueCore",
            10: "TrueCore Website Development"}


class Person:
    def __init__(self, uid, name):
        self.id, self.name, self.email = uid, name, f"u{uid}@x.com"


PEOPLE = [Person(65, "Varad Khaire"), Person(61, "Sanket Lokhande"), Person(62, "Sanket Bute"),
          Person(63, "PV Vasanth"), Person(70, "Outside Person"), Person(64, "Igor Ignored")]


def row(uid, name, pid, task, day, hours):
    return {"userId": uid, "userName": name, "projectId": pid, "projectName": PROJECTS[pid], "taskName": task,
            "date": day, "seconds": int(hours * 3600)}


TASK_ROWS = [
    row(61, "Sanket Lokhande", 1, "FS - Development", date(2026, 11, 2), 3),
    row(61, "Sanket Lokhande", 1, "FS - Development", date(2026, 11, 26), 5.5),
    row(61, "Sanket Lokhande", 1, "Follow up with team", date(2026, 11, 3), 2.5),
    row(61, "Sanket Lokhande", 2, "QA/Review", date(2026, 11, 25), 6),        # not the PM's project
    row(61, "Sanket Lokhande", 7, "Idle", date(2026, 11, 4), 2),
    row(70, "Outside Person", 1, "FS - Development", date(2026, 11, 5), 1),   # on the PM's project
    row(70, "Outside Person", 2, "QA/Review", date(2026, 11, 5), 7),          # neither: hidden
    row(64, "Igor Ignored", 1, "FS - Development", date(2026, 11, 5), 8),     # IGNORE_ID
    row(63, "PV Vasanth", 10, "Development", date(2026, 8, 12), 7),           # the other TrueCore project
]


class PmDataTests(unittest.TestCase):
    def setUp(self):
        from database.repositories.projectuser_repo import ProjectUserRepository
        from database.repositories.timesheet_repo import TimesheetRepository
        from database.repositories.user_repo import UserRepository
        patches = [
            mock.patch.object(UserRepository, "get_active_users", lambda s: PEOPLE),
            mock.patch.object(ProjectUserRepository, "get_project_members",
                              lambda s, ids: [(1, 61), (1, 62), (9, 63), (1, 64)]),
            mock.patch.object(TimesheetRepository, "get_user_project_task_day_totals",
                              lambda s, a, b: [r for r in TASK_ROWS if a <= r["date"] <= b]),   # like the SQL
            mock.patch.object(pa.settings, "get_ignore_id_list", lambda: [64]),
            mock.patch.object(pa.settings, "get_teams_plan_ignore_ids", lambda: []),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def data(self, manager=False):
        ctx = {"manager": manager, "managed": {1, 9, 10} if not manager else set(PROJECTS),
               "names": PROJECTS, "matcher": NameMatcher(PROJECTS)}
        return pa.PmData(Person(65, "Varad Khaire"), ctx, TODAY, lambda: mock.MagicMock())

    def test_completed_projects_can_be_named(self):
        """A Completed project is not in the open-project list but can be asked about by name."""
        every = {**PROJECTS, 77: "AICVRanker"}
        ctx = {"manager": False, "managed": {1, 9, 10}, "names": PROJECTS, "matcher": NameMatcher(PROJECTS),
               "all_matcher": NameMatcher(every), "own_any": {1, 9, 10, 77}}
        data = pa.PmData(Person(65, "Varad Khaire"), ctx, TODAY, lambda: mock.MagicMock())
        self.assertEqual(data._projects(["aicvranker"]), {77: "AICVRanker"})
        ctx["own_any"] = {1, 9, 10}                    # someone else's Completed project: still refused
        with self.assertRaises(ValueError):
            data._projects(["aicvranker"])

    def test_pm_reads_own_inactive_projects(self):
        """A PM's inactive / Completed projects are readable and listed in their scope; others' are not."""
        every = {**PROJECTS, 77: "AICVRanker", 78: "Someone Else Old"}
        ctx = {"manager": False, "managed": {1, 9, 10}, "names": PROJECTS, "matcher": NameMatcher(PROJECTS),
               "all_names": every, "all_matcher": NameMatcher(every), "own_any": {1, 9, 10, 77}}
        data = pa.PmData(Person(65, "Varad Khaire"), ctx, TODAY, lambda: mock.MagicMock())
        self.assertEqual(data.readable, {1, 9, 10, 77})
        self.assertEqual(data.managed, {1, 9, 10})          # commands stay on active projects
        prompt = pa.system_prompt(Person(65, "Varad Khaire"), ctx, TODAY)
        self.assertIn("AICVRanker (inactive / Completed)", prompt)
        self.assertNotIn("Someone Else Old", prompt)

    def test_inactive_people_are_only_deactivated_accounts(self):
        """'give me all the inactive users': the deactivated accounts, never the active people list."""
        from database.repositories.projectuser_repo import ProjectUserRepository
        from database.repositories.user_repo import UserRepository
        gone = [Person(99, "Old Member"), Person(98, "Left Early")]
        with mock.patch.object(UserRepository, "get_inactive_users", lambda s: gone, create=True), \
                mock.patch.object(ProjectUserRepository, "get_project_members",
                                  lambda s, ids: [(1, 99), (9, 61), (10, 99), (77, 98)]):
            every = {**PROJECTS, 77: "Elsewhere"}
            ctx = {"manager": True, "managed": set(PROJECTS), "names": PROJECTS, "all_names": every,
                   "matcher": NameMatcher(PROJECTS), "all_matcher": NameMatcher(every)}
            mgr = pa.PmData(Person(4, "Rutuja"), ctx, TODAY, lambda: mock.MagicMock()).inactive_people()
            self.assertEqual([r["person"] for r in mgr["inactive_people"]], ["Left Early", "Old Member"])
            self.assertEqual(mgr["still_on_a_project"], 2)
            pm = self.data().inactive_people()                  # Varad: projects 1, 9, 10 only
            self.assertEqual(pm["inactive_people"], [{"person": "Old Member", "still_on_projects": sorted(
                [PROJECTS[1], PROJECTS[10]])}])
        self.assertIn("inactive_people", [t["function"]["name"] for t in pa.TOOLS])

    def test_hours_of_one_task(self):
        r = self.data().hours("2026-11-01", "2026-11-30", people=["sanket lokhande"],
                              projects=["opportunity portal"], tasks=["FS-Development"])
        self.assertEqual(r["total_hours"], 8.5)
        self.assertEqual(r["tasks_counted"], ["Project Waypoint - Opportunity Portal / FS - Development"])
        self.assertEqual(r["filters"]["people"], ["Sanket Lokhande"])

    def test_status_pm_and_billable_groups(self):
        extra = [{**TASK_ROWS[0], "status": "Pending", "billable": 1, "pmName": "Varad Khaire"},
                 {**TASK_ROWS[3], "status": "Approved", "billable": 1, "pmName": "Vinod Mahale"},
                 {**TASK_ROWS[4], "status": "Draft", "billable": None, "pmName": None}]
        from database.repositories.timesheet_repo import TimesheetRepository
        with mock.patch.object(TimesheetRepository, "get_user_project_task_day_totals", lambda s, a, b: extra):
            r = self.data(manager=True).hours("2026-11-01", "2026-11-30", group_by=["pm", "status"])
            self.assertEqual({(g["pm"], g["status"]): g["hours"] for g in r["groups"]},
                             {("Varad Khaire", "Pending"): 3, ("Vinod Mahale", "Approved"): 6, ("-", "Draft"): 2})
            r = self.data(manager=True).hours("2026-11-01", "2026-11-30", group_by=["billable"])
            self.assertEqual({g["billable"]: g["hours"] for g in r["groups"]}, {"billable": 9, "idle": 2})
            r = self.data(manager=True).hours("2026-11-01", "2026-11-30", group_by=["person", "billable"])
            self.assertEqual(r["billable_share"], [{"person": "Sanket Lokhande", "billable_hours": 9, "idle_hours": 2,
                                                    "total_hours": 11, "billable_percent": 82}])
            r = self.data().hours("2026-11-01", "2026-11-30", group_by=["pm"])        # a PM: other PMs hidden
            self.assertEqual({g["pm"]: g["hours"] for g in r["groups"]}, {"Varad Khaire": 3, "-": 8})

    def test_dates_limit_the_rows(self):
        r = self.data().hours("2026-11-01", "2026-11-07", people=["Sanket Lokhande"], group_by=["project"])
        self.assertEqual({g["project"]: g["hours"] for g in r["groups"]},
                         {"Project Waypoint - Opportunity Portal": 5.5, "Idle": 2})

    def test_a_pm_sees_members_other_work_only_as_one_line(self):
        r = self.data().hours("2026-11-01", "2026-11-30", group_by=["person", "project"])
        got = {(g["person"], g["project"]): g["hours"] for g in r["groups"]}
        self.assertEqual(got[("Sanket Lokhande", pa.OTHER)], 6)          # CEMCO grouped as "Other projects"
        self.assertEqual(got[("Sanket Lokhande", "Idle")], 2)
        self.assertEqual(got[("Outside Person", "Project Waypoint - Opportunity Portal")], 1)
        self.assertNotIn(("Outside Person", "CEMCO"), got)
        # ...the PM is told the time exists, per person, without the project
        self.assertEqual(r["other_projects"], [{"person": "Sanket Lokhande", "hours": 6.0}])
        self.assertNotIn("CEMCO", json.dumps(r))
        self.assertNotIn("QA/Review", json.dumps(r))
        self.assertNotIn("Igor", json.dumps(r))
        everything = self.data(manager=True).hours("2026-11-01", "2026-11-30", group_by=["project"])
        self.assertIn("CEMCO", [g["project"] for g in everything["groups"]])

    def test_leave_of_members_is_shown_not_hidden(self):
        from database.repositories.timesheet_repo import TimesheetRepository
        rows = [{**TASK_ROWS[4], "projectId": 30, "projectName": "Leave", "taskName": "Leave"}]
        with mock.patch.object(TimesheetRepository, "get_user_project_task_day_totals", lambda s, a, b: rows):
            r = self.data().hours("2026-11-01", "2026-11-30", group_by=["person", "project"])
        self.assertEqual(r["groups"], [{"person": "Sanket Lokhande", "project": "Leave", "hours": 2.0}])
        self.assertNotIn("other_projects", r)

    def test_any_pm_may_ask_idle_time_of_their_members(self):
        r = self.data().hours("2026-11-01", "2026-11-30", projects=["Idle"])
        self.assertEqual(r["groups"], [{"person": "Sanket Lokhande", "hours": 2.0}])

    def test_timesheet_entries_with_descriptions(self):
        from database.repositories.timesheet_repo import TimesheetRepository
        entries = [dict(r, description=f"note {i}", status="Approved") for i, r in enumerate(TASK_ROWS)]
        calls = []

        def get_entries(s, a, b, user_ids=None, project_ids=None, limit=0):
            calls.append((user_ids, project_ids))
            return [r for r in entries if (not user_ids or r["userId"] in user_ids)
                    and (not project_ids or r["projectId"] in project_ids)]
        with mock.patch.object(TimesheetRepository, "get_entries", get_entries):
            r = self.data().timesheet_entries("2026-11-01", "2026-11-30", people=["Sanket Lokhande"])
            self.assertEqual([(e["project"], e["description"]) for e in r["entries"]],
                             [("Project Waypoint - Opportunity Portal", "note 0"),
                              ("Project Waypoint - Opportunity Portal", "note 1"),
                              ("Project Waypoint - Opportunity Portal", "note 2"), ("Idle", "note 4")])
            self.assertEqual((r["not_shown"]["entries"], r["not_shown"]["hours"]), (1, 6.0))   # CEMCO: no description
            self.assertEqual(r["not_shown"]["by_person"], [{"person": "Sanket Lokhande", "hours": 6.0}])
            self.assertNotIn("CEMCO", json.dumps(r))
            self.assertNotIn("note 3", json.dumps(r))
            self.assertEqual(r["total_hours_including_not_shown"], r["total_hours"] + 6.0)
            self.assertNotIn("CEMCO", json.dumps(r["entries"]))
            one = self.data().timesheet_entries("2026-11-01", "2026-11-30", people=["Sanket Lokhande"],
                                                tasks=["follow up"])
            self.assertEqual([e["description"] for e in one["entries"]], ["note 2"])
            everything = self.data(manager=True).timesheet_entries("2026-11-01", "2026-11-30",
                                                                   people=["Sanket Lokhande"])
            self.assertIn("CEMCO", [e["project"] for e in everything["entries"]])
            self.assertIn("at most 14 days",                       # everyone: a month is too much
                          self.data().call("timesheet_entries", {"start_date": "2026-11-01",
                                                                 "end_date": "2026-11-30"})["error"])
            week = self.data().timesheet_entries("2026-11-01", "2026-11-14")
            self.assertEqual(calls[-1], (None, None))
            self.assertNotIn("note 3", json.dumps(week["entries"]))  # still only what this PM may see
            self.assertNotIn("CEMCO", json.dumps(week["entries"]))

    def test_allocations_use_the_same_limits_as_hours(self):
        from database.repositories.allocation_repo import ResourceAllocationRepository
        alloc = [{"userId": 61, "userName": "Sanket Lokhande", "projectId": 1, "projectName": PROJECTS[1],
                  "date": date(2026, 12, 2), "seconds": 4 * 3600},
                 {"userId": 61, "userName": "Sanket Lokhande", "projectId": 2, "projectName": "CEMCO",
                  "date": date(2026, 12, 2), "seconds": 4 * 3600},
                 {"userId": 70, "userName": "Outside Person", "projectId": 2, "projectName": "CEMCO",
                  "date": date(2026, 12, 2), "seconds": 8 * 3600}]
        with mock.patch.object(ResourceAllocationRepository, "get_user_project_day_allocations", lambda s, a, b: alloc):
            r = self.data().allocations("2026-12-01", "2026-12-05", group_by=["person", "project"])
        self.assertEqual({(g["person"], g["project"]): g["hours"] for g in r["groups"]},
                         {("Sanket Lokhande", PROJECTS[1]): 4, ("Sanket Lokhande", pa.OTHER): 4})

    def test_clients(self):
        from database.repositories.lookup_repo import LookupRepository
        from database.repositories.project_repo import ProjectRepository
        clients = [{"id": 90, "name": "Ryan  Trueblood", "active": 1, "country": "United States", "address": None,
                    "notes": ""},
                   {"id": 9, "name": "Ray Burns", "active": 0, "country": None, "address": None, "notes": None},
                   {"id": 5, "name": "Acme", "active": 1, "country": None, "address": None, "notes": None}]
        projects = [{"id": 2, "name": "CEMCO", "clientId": 90, "active": 1},
                    {"id": 9, "name": "TrueCore", "clientId": 90, "active": 1},
                    {"id": 1, "name": PROJECTS[1], "clientId": 9, "active": 1}]
        detail = lambda s, ids: [{"id": i, "pmName": "Vinod Mahale", "statusName": "Inprogress"} for i in ids]
        with mock.patch.object(LookupRepository, "client_details", lambda s: clients), \
                mock.patch.object(LookupRepository, "project_names", lambda s: projects), \
                mock.patch.object(ProjectRepository, "get_project_details", detail):
            boss = self.data(manager=True)
            r = boss.call("clients", {"clients": ["Ryan Trueblood"]})
            self.assertEqual([c["client"] for c in r["clients"]], ["Ryan  Trueblood"])
            self.assertEqual([p["project"] for p in r["clients"][0]["projects"]], ["CEMCO", "TrueCore"])
            self.assertEqual(r["clients"][0]["projects"][0]["pm"], "Vinod Mahale")
            self.assertEqual(r["clients"][0]["country"], "United States")
            self.assertNotIn("notes", r["clients"][0])                       # empty fields left out
            self.assertEqual(boss.clients(["cemco"])["clients"][0]["client"], "Ryan  Trueblood")  # by project
            self.assertEqual({c["client"] for c in boss.clients()["clients"]}, {"Ryan  Trueblood", "Acme"})
            self.assertEqual(len(boss.clients(include_inactive=True)["clients"]), 3)
            self.assertEqual(boss.clients(["Nobody Here"])["clients"], [])
            pm = self.data()                                                   # PM of 1, 9, 10
            seen = pm.clients(include_inactive=True)["clients"]
            self.assertEqual({c["client"] for c in seen}, {"Ryan  Trueblood", "Ray Burns"})
            ryan = next(c for c in seen if c["client"] == "Ryan  Trueblood")
            self.assertEqual([p["project"] for p in ryan["projects"]], ["TrueCore"])  # CEMCO is not theirs
            self.assertEqual(pm.clients(["Acme"])["clients"], [])

    def test_projects_and_people(self):
        from database.repositories.project_repo import ProjectRepository
        from database.repositories.task_repo import TaskRepository
        detail = {"id": 1, "name": PROJECTS[1], "active": 1, "billable": 1, "pmName": "Varad Khaire",
                  "statusName": "Inprogress", "startDate": date(2026, 1, 5), "estimatedTime": 360000,
                  "estimatedEndDate": date(2026, 6, 30), "actualEndDate": None, "loggedSeconds": 450000,
                  "firstLog": date(2026, 1, 6), "lastLog": date(2026, 11, 26)}
        task = {"id": 5, "name": "FS - Development", "projectId": 1, "active": 1, "estimatedTime": 36000,
                "estimatedEndDate": None, "actualEndDate": None, "loggedSeconds": 30600, "assignees": "Sanket Lokhande"}
        with mock.patch.object(ProjectRepository, "get_project_details", lambda s, ids: [detail] if 1 in ids else []),                 mock.patch.object(TaskRepository, "get_project_tasks", lambda s, ids: [task]),                 mock.patch.object(pa.settings, "estimated_time_unit", "seconds"):
            r = self.data().projects(["opportunity portal"])
            self.assertIn("not one of your projects", self.data().call("projects", {"projects": ["CEMCO"]})["error"])
        p = r["projects"][0]
        self.assertEqual((p["estimate_hours"], p["logged_hours_all_time"], p["estimated_end"]), (100.0, 125.0, "2026-06-30"))
        self.assertEqual(p["members"], ["Sanket Bute", "Sanket Lokhande"])            # Igor (IGNORE_ID) left out
        self.assertEqual(p["inactive_members"], [])
        from database.repositories.projectuser_repo import ProjectUserRepository
        from database.repositories.user_repo import UserRepository
        with mock.patch.object(ProjectRepository, "get_project_details", lambda s, ids: [detail]), \
                mock.patch.object(TaskRepository, "get_project_tasks", lambda s, ids: []), \
                mock.patch.object(ProjectUserRepository, "get_project_members",
                                  lambda s, ids: [(1, 61), (1, 62), (1, 64), (1, 99)]), \
                mock.patch.object(pa.settings, "get_ignore_id_list", lambda: [64, 99]), \
                mock.patch.object(UserRepository, "get_inactive_users", lambda s: [Person(99, "Old Member")]):
            q = self.data().projects(["opportunity portal"])["projects"][0]
        # an inactive account is shown even on IGNORE_ID; an active IGNORE_ID person (64) stays out of members
        self.assertEqual((q["members"], q["inactive_members"]), (["Sanket Bute", "Sanket Lokhande"], ["Old Member"]))
        self.assertEqual(p["tasks"][0]["logged_hours"], 8.5)
        people = self.data().people(projects=["opportunity portal"])
        self.assertEqual([x["person"] for x in people["people"]], ["Sanket Lokhande", "Sanket Bute"])
        self.assertEqual(people["people"][0]["member_of"], [PROJECTS[1]])

    def test_people_list_billable_projects(self):
        d = self.data(manager=True)
        d.ctx["projects"] = {1: {"name": PROJECTS[1], "billable": 1, "pmName": "Varad Khaire"},
                             9: {"name": PROJECTS[9], "billable": 0, "pmName": "Varad Khaire"}}
        r = d.people(projects=["opportunity portal", "TrueCore"])
        by = {x["person"]: x for x in r["people"]}
        self.assertEqual(by["Sanket Lokhande"]["billable_projects"], [PROJECTS[1]])
        self.assertEqual(by["PV Vasanth"]["billable_projects"], [])
        self.assertNotIn("billable_resource", by["PV Vasanth"])          # LST does not mark people as billable

    def test_pm_finds_themselves_by_name_but_is_not_added_to_lists(self):
        """Varad is the PM, not a member of his projects: "my role" works, "everyone" lists stay members only."""
        d = self.data()
        d.ctx["projects"] = {1: {"name": PROJECTS[1], "billable": 1, "pmName": "Varad Khaire"}}
        me = d.people(people=["varad  khaire"])["people"]
        self.assertEqual([(x["person"], x["pm_of"]) for x in me], [("Varad Khaire", [PROJECTS[1]])])
        self.assertNotIn("Varad Khaire", [x["person"] for x in d.people()["people"]])
        with self.assertRaises(ValueError):
            d.people(people=["Outside Person"])                           # others still only members

    def test_forecast_keeps_a_pm_to_their_people_and_projects(self):
        from mcp_server import tools
        fake = {"per_person": [
            {"person": "Sanket Lokhande", "capacity_hours": 120, "confirmed_hours": 40, "projected_hours": 20,
             "free_hours": 60, "projects_hours": {PROJECTS[1]: 30, "CEMCO": 30}},
            {"person": "Outside Person", "capacity_hours": 120, "confirmed_hours": 0, "projected_hours": 0,
             "free_hours": 120, "projects_hours": {}}]}
        with mock.patch.object(tools, "resource_forecast", lambda skill=None: json.loads(json.dumps(fake))):
            r = self.data().forecast()
        self.assertEqual([p["person"] for p in r["per_person"]], ["Sanket Lokhande"])
        self.assertEqual(r["per_person"][0]["projects_hours"], {PROJECTS[1]: 30, pa.OTHER: 30})
        self.assertEqual((r["capacity_hours"], r["free_hours"], r["utilisation_pct"]), (120, 60, 50))

    def test_similar_project_names_are_reported_not_counted(self):
        r = self.data().hours("2026-08-01", "2026-11-30", people=["Vasanth"], projects=["TrueCore"])
        self.assertEqual(r["total_hours"], 0)
        self.assertEqual(r["similar_projects_not_counted"], {"TrueCore Website Development": 7.0})
        both = self.data().hours("2026-08-01", "2026-11-30", people=["Vasanth"],
                                 projects=["TrueCore", "TrueCore Website Development"])
        self.assertEqual(both["total_hours"], 7.0)
        self.assertNotIn("similar_projects_not_counted", both)

    def test_date_ranges_are_worked_out_in_code(self):
        text = pa.date_ranges(TODAY)
        self.assertIn("- last quarter: 2026-07-01 to 2026-09-30", text)
        self.assertIn("- this quarter: 2026-10-01 to 2026-11-30", text)
        self.assertIn("- last quarter: 2025-10-01 to 2025-12-31", pa.date_ranges(date(2026, 1, 5)))
        self.assertIn("- last week: 2025-12-29 to 2026-01-04", pa.date_ranges(date(2026, 1, 5)))

    def test_names_outside_the_scope_or_ambiguous_are_errors(self):
        d = self.data()
        self.assertIn("not one of your projects", d.call("hours", {"start_date": "2026-11-01",
                                                                   "end_date": "2026-11-30",
                                                                   "projects": ["CEMCO"]})["error"])
        self.assertIn("matches several people", d.call("hours", {"start_date": "2026-11-01",
                                                                 "end_date": "2026-11-30",
                                                                 "people": ["sanket"]})["error"])
        self.assertIn("No member of your projects", d.call("hours", {"start_date": "2026-11-01",
                                                                     "end_date": "2026-11-30",
                                                                     "people": ["Outside"]})["error"])
        self.assertIn("at most", d.call("hours", {"start_date": "2025-01-01", "end_date": "2026-11-30"})["error"])
        self.assertNotIn("error", d.call("hours", {"start_date": "2026-08-01", "end_date": "2026-11-30"}))
        self.assertIn("YYYY-MM-DD", d.call("hours", {"start_date": "1st Nov"})["error"])

    def test_timesheet_gaps(self):
        from database.repositories.timesheet_repo import TimesheetRepository
        day_rows = [{"userId": 61, "date": date(2026, 11, 23), "seconds": 8 * 3600, "draftSeconds": 0}]
        with mock.patch.object(TimesheetRepository, "get_user_day_submitted_totals", lambda s, a, b: day_rows), \
                mock.patch("utils.date_utils.is_holiday", lambda d: False), \
                mock.patch("utils.date_utils.is_floater_holiday", lambda d, u: False):
            r = self.data().timesheet_gaps("2026-11-23", "2026-11-30", people=["Sanket Lokhande"])
        self.assertEqual((r["from"], r["to"]), ("2026-11-23", "2026-11-27"))     # today not counted
        self.assertEqual(r["people"][0]["nothing_logged"],
                         ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"])

    def test_timesheet_gaps_include_the_asker(self):
        """'missing timesheets last week': the PM asking is checked too, marked (you)."""
        from database.repositories.timesheet_repo import TimesheetRepository
        with mock.patch.object(TimesheetRepository, "get_user_day_submitted_totals", lambda s, a, b: []), \
                mock.patch("utils.date_utils.is_holiday", lambda d: False), \
                mock.patch("utils.date_utils.is_floater_holiday", lambda d, u: False):
            d = self.data()
            r = d.timesheet_gaps("2026-11-23", "2026-11-27")
        self.assertIn(f"{d.user.name} (you)", [p["person"] for p in r["people"]])

    def test_plans(self):
        from database.repositories.allocation_repo import ResourceAllocationRepository
        alloc = [{"userId": 61, "projectId": 1, "projectName": "Project Waypoint - Opportunity Portal", "seconds": 4 * 3600}]
        with mock.patch.object(ResourceAllocationRepository, "get_user_project_day_allocations", lambda s, a, b: alloc), \
                mock.patch("services.teams_plans.load_plans_safe", lambda a, b: []), \
                mock.patch("utils.date_utils.is_floater_holiday", lambda d, u: False):
            r = self.data().plans()
        self.assertEqual(r["planned"], [{"person": "Sanket Lokhande",
                                         "plan": ["Project Waypoint - Opportunity Portal 4 h (TaskSprint)"]}])
        self.assertEqual(r["not_posted"], ["PV Vasanth", "Sanket Bute"])


def tool_call(cid, name, args):
    return SimpleNamespace(id=cid, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


class FakeOpenAI:
    """Answers with the queued messages, one per completions.create call."""

    def __init__(self, replies):
        self.replies, self.requests = list(replies), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.requests.append(json.loads(json.dumps(kw["messages"], default=str)))
        return SimpleNamespace(choices=[SimpleNamespace(message=self.replies.pop(0))])


class AssistantLoopTests(unittest.TestCase):
    def test_calls_lookups_then_answers_from_their_result(self):
        data = mock.MagicMock()
        data.user, data.today = Person(65, "Varad Khaire"), TODAY
        data.ctx = {"manager": False, "managed": {1}, "names": PROJECTS}
        data.call.return_value = {"total_hours": 8.5}
        client = FakeOpenAI([
            SimpleNamespace(content=None, tool_calls=[tool_call("c1", "hours", {"start_date": "2026-11-01",
                                                                               "end_date": "2026-11-07",
                                                                               "tasks": ["FS-Development"]})]),
            SimpleNamespace(content="Sanket Lokhande, FS - Development, 01-11-2026 to 07-11-2026: **8.5 h**\n"
                                    "- 02-11: 3 h <script>", tool_calls=None),
        ])
        context = [SimpleNamespace(sender="Varad Khaire", text="hours of sanket last week"),
                   SimpleNamespace(sender="Agent", text="<p>Hours ... 11 h</p>")]
        out = pa.OpenAIPmAssistant("", "m", client=client).answer("only FS-Development, 1st week", context, data)
        data.call.assert_called_once_with("hours", {"start_date": "2026-11-01", "end_date": "2026-11-07",
                                                    "tasks": ["FS-Development"]})
        self.assertIn("<b>8.5 h</b>", out)
        self.assertIn("<li>02-11: 3 h &lt;script&gt;</li>", out)               # escaped
        second = client.requests[1]
        self.assertEqual(second[-1], {"role": "tool", "tool_call_id": "c1", "content": '{"total_hours": 8.5}'})
        self.assertEqual([m["role"] for m in second[1:3]], ["user", "assistant"])   # the earlier chat as context
        self.assertIn("TODAY: 2026-11-30 (Monday)", second[0]["content"])
        self.assertIn("Projects where they are the PM: Project Waypoint - Opportunity Portal.", second[0]["content"])

    def test_text_html(self):
        self.assertEqual(pa.text_html("Total **5 h**\n- A: 3 h\n- B: 2 h\nThat is all."),
                         "<p>Total <b>5 h</b></p><ul><li>A: 3 h</li><li>B: 2 h</li></ul><p>That is all.</p>")
        self.assertIn("could not find", pa.text_html(""))
        self.assertEqual(pa.text_html("Hi Sachin,\nHi Sachin,\nRohan logged **50 h**."),
                         "<p>Rohan logged <b>50 h</b>.</p>")
        self.assertEqual(pa.text_html("Hi Sachin, Rohan logged 50 h."), "<p>Rohan logged 50 h.</p>")
        self.assertEqual(pa.text_html("Highlights: 5 h"), "<p>Highlights: 5 h</p>")


if __name__ == "__main__":
    unittest.main()


class TeamNotSelfTests(unittest.TestCase):
    def test_my_team_drops_the_asker(self):
        from services.pm_assistant import team_not_self
        a = {"people": ["Varad Khaire"], "projects": ["X"]}
        self.assertEqual(team_not_self("Which of my projects burned the most hours?", a, "Varad Khaire")["people"], [])
        self.assertEqual(team_not_self("who on my team was idle", {"people": ["Varad", "Neha"]}, "Varad Khaire")["people"],
                         ["Neha"])
        self.assertEqual(team_not_self("my hours on my projects", a, "Varad Khaire"), a)        # their own time
        self.assertEqual(team_not_self("what did Varad log", a, "Varad Khaire"), a)            # no "my projects"
