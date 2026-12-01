import io
import unittest
from datetime import date

from services import weekly_status as ws


def project(pid, name, billable=1, ptype="Time and Material", active=1, status="Inprogress", pm="Varad Khaire"):
    return {"id": pid, "name": name, "billable": billable, "projectType": ptype, "active": active,
            "statusName": status, "pmName": pm}


def entry(pid, hours, status="Pending", description="", task="Development", day=date(2026, 11, 17)):
    return {"projectId": pid, "userId": 61, "userName": "Sanket Lokhande", "taskName": task, "date": day,
            "seconds": int(hours * 3600), "status": status, "description": description}


class WeeklyStatusTests(unittest.TestCase):
    def test_report_week(self):
        self.assertEqual(ws.report_week(date(2026, 11, 20)), (date(2026, 11, 16), date(2026, 11, 20)))   # Friday
        self.assertEqual(ws.report_week(date(2026, 11, 23)), (date(2026, 11, 16), date(2026, 11, 20)))   # Monday
        self.assertEqual(ws.report_week(date(2026, 12, 1), date(2026, 11, 18)),
                         (date(2026, 11, 16), date(2026, 11, 20)))

    def test_pick_projects(self):
        details = [project(1, "Flatirons"), project(2, "LST Activities", billable=0, ptype=None),
                   project(3, "LST NetSuite Data Archival Solution", billable=0, ptype="Internal NS Product"),
                   project(4, "Boveda", status="Completed"), project(5, "Plative", status="Completed"),
                   project(6, "Energy Expert"), project(7, "Old Client", active=0), project(8, "Dropped")]
        booked = {1: 1.5, 2: 115, 3: 125, 5: 2}
        picked = ws.pick_projects(details, booked, {"include": ["LST NetSuite Data Archival Solution"],
                                                     "exclude": ["dropped"]})
        self.assertEqual([p["name"] for p in picked],
                         ["Energy Expert", "Flatirons", "LST NetSuite Data Archival Solution", "Plative"])
        # internal without include: out; completed with no hours: out; completed with hours: in; inactive quiet: out

    def test_approval_status_and_milestones(self):
        self.assertEqual(ws.approval_text([]), "no hours")
        self.assertEqual(ws.approval_text([entry(1, 2, "Approved")]), "yes")
        self.assertEqual(ws.approval_text([entry(1, 2), entry(1, 1, "Draft"), entry(1, 1, "Approved")]),
                         "no (1 pending, 1 in draft)")
        self.assertEqual(ws.current_status("On Hold", None), "On Hold")
        self.assertEqual(ws.current_status("Completed", {"worst_risk": "high"}), "Completed")
        self.assertEqual(ws.current_status("Inprogress", {"worst_risk": "high"}), "At Risk")
        self.assertEqual(ws.current_status("Open", {"worst_risk": "medium"}), "On Track")
        tasks = [{"name": "TICKET-263", "estimatedEndDate": date(2026, 11, 27), "actualEndDate": None},
                 {"name": "Done one", "estimatedEndDate": date(2026, 11, 25), "actualEndDate": date(2026, 11, 24)},
                 {"name": "Far away", "estimatedEndDate": date(2027, 3, 1), "actualEndDate": None},
                 {"name": "Past", "estimatedEndDate": date(2026, 11, 10), "actualEndDate": None}]
        self.assertEqual(ws.milestones(tasks, date(2026, 11, 20)), "TICKET-263 (27-11-2026)")

    def test_rows_and_excel(self):
        projects = [project(1, "Flatirons"), project(9, "Power BI - Protecta", billable=0, ptype=None)]
        entries = {1: [entry(1, 1, "Approved", "TICKET-216 moved to production"), entry(1, 0.5, "Pending", "Call")]}
        asked = []

        def summarise(name, rows):
            asked.append((name, len(rows)))
            return {"weekly_report": "Ticket work.", "deliverables": "TICKET-216 in production", "blockers": ""}
        rows = ws.build_rows(projects, entries, {}, {"Flatirons": {"worst_risk": "medium",
                                                                    "flags": [{"issue": "4 overdue task(s)"}]}},
                             date(2026, 11, 20), summarise)
        flat, power = rows[0].values, rows[1].values
        self.assertEqual(asked, [("Flatirons", 2)])                       # no AI call for a project without hours
        self.assertEqual((flat["No of hours booked in TS"], flat["Approved Billable hours"]), (1.5, 1.0))
        self.assertEqual(flat["All Hours Approved/Rejected in TaskSprint?"], "no (1 pending)")
        self.assertEqual(flat["Deliverables completed"], "Draft: TICKET-216 in production")
        self.assertEqual(flat["Blockers"], "")
        self.assertEqual(flat["Agent checks"], "1 timesheet entries not approved yet; 4 overdue task(s)")
        self.assertEqual((power["No of hours booked in TS"], power["Approved Billable hours"]), (0, ""))
        self.assertIn("no project type", power["Agent checks"])

        from openpyxl import load_workbook
        sheet = load_workbook(io.BytesIO(ws.to_excel(rows, "t"))).active
        self.assertEqual([c.value for c in sheet[1]], ws.COLUMNS)
        self.assertEqual(sheet["A2"].value, "Flatirons")

    def test_email_body(self):
        from agents.weekly_status_agent import email_body
        rows = ws.build_rows([project(1, "12NYC"), project(2, "Flatirons")],
                             {1: [entry(1, 16)], 2: [entry(2, 1.5, "Approved")]}, {},
                             {"12NYC": {"worst_risk": "high", "flags": []}}, date(2026, 11, 20))
        body = email_body(rows, "16 Nov - 20 Nov 2026")
        self.assertIn("2 projects, 17.5 h booked", body)
        self.assertIn("<b>Hours not approved yet</b> (1): 12NYC", body)
        self.assertIn("<b>At risk</b> (over estimate or past end date): 12NYC", body)


if __name__ == "__main__":
    unittest.main()
