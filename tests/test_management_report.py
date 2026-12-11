import os
import tempfile
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from services import management_report as mr

MON, FRI = date(2026, 11, 30), date(2026, 12, 4)
DAYS = [MON + timedelta(days=i) for i in range(5)]


def entry(uid, name, pid, project, day, h, status="Approved", desc="Worked on the login module", task="Development"):
    return {"userId": uid, "userName": name, "projectId": pid, "projectName": project, "taskName": task, "date": day,
            "seconds": int(h * 3600), "description": desc, "status": status}


ENTRIES = (
    [entry(61, "Mayur", 1, "Protecta", d, 8) for d in DAYS]
    + [entry(62, "Poonam", 1, "Protecta", d, 4, status="Pending", desc="x") for d in DAYS]
    + [entry(62, "Poonam", None, "Idle", d, 4) for d in DAYS]
    + [entry(61, "Mayur", 1, "Protecta", d - timedelta(weeks=1), 6) for d in DAYS]
    + [entry(64, "Ignored PM", 1, "Protecta", MON, 8)]
)
PROJECTS = [
    {"id": 1, "name": "Protecta", "pmName": "Varad", "statusName": "Inprogress", "billable": 1,
     "estimatedTime": 100 * 3600, "loggedSeconds": 95 * 3600, "estimatedEndDate": date(2026, 12, 31)},
    {"id": 2, "name": "Acme", "pmName": "Rutuja", "statusName": "Halted", "billable": 1, "estimatedTime": 3600,
     "loggedSeconds": 0, "estimatedEndDate": date(2026, 12, 31)},
    {"id": 3, "name": "Apollo", "pmName": "Varad", "statusName": "Inprogress", "billable": 0, "estimatedTime": None,
     "loggedSeconds": 0, "estimatedEndDate": date(2026, 12, 8)},
]
HEALTH = {1: SimpleNamespace(risk_flags=[SimpleNamespace(severity="high", title="Effort over estimate",
                                                         evidence="95 h of 100 h")])}
TASKS = [{"id": 9, "name": "UAT", "projectId": 3, "estimatedEndDate": date(2026, 12, 7), "actualEndDate": None,
          "estimatedTime": 0, "loggedSeconds": 0, "assignees": "Poonam"}]
USERS = {61: "Mayur", 62: "Poonam", 63: "Rohan"}
TOTALS = [{"userId": u, "date": d, "seconds": 8 * 3600, "draftSeconds": 0} for u in (61, 62) for d in DAYS]


def build(previous=None, summaries=None):
    return mr.build_facts(MON, FRI, ENTRIES, PROJECTS, HEALTH, TASKS, USERS, TOTALS, {64},
                          lambda d: d.weekday() >= 5, lambda d, u: False, 1, previous=previous, summaries=summaries)


class FactTests(unittest.TestCase):
    def test_snapshot_numbers(self):
        r = build()
        s = r.snapshot
        self.assertEqual((s["hours_booked"], s["idle_hours"], s["billable_hours"], s["approved_billable_hours"]),
                         (80.0, 20.0, 60.0, 40.0))                 # the ignored PM's 8 h are left out
        self.assertEqual((s["active_projects"], s["on_track"], s["at_risk"], s["on_hold"]), (3, 1, 1, 1))
        self.assertEqual(r.previous["hours_booked"], 30.0)         # no snapshot: recomputed
        self.assertEqual(r.trend[-2:], [("23 Nov", 30.0), ("30 Nov", 80.0)])

    def test_project_status_rules(self):
        lines = {l.name: l for l in build().projects}
        self.assertEqual((lines["Protecta"].status, lines["Protecta"].budget_pct), ("At Risk", 95))
        self.assertIn("Effort over estimate", lines["Protecta"].reason)
        self.assertEqual(lines["Acme"].status, "On Hold")
        self.assertEqual(lines["Apollo"].status, "On Track")
        self.assertEqual((lines["Protecta"].hours, lines["Protecta"].prev_hours, lines["Protecta"].trend),
                         (60.0, 30.0, "↑"))
        self.assertEqual(build().projects[0].name, "Protecta")    # at risk first

    def test_utilisation(self):
        people = {p.name: p for p in build().people}
        self.assertEqual((people["Mayur"].available, people["Mayur"].utilisation), (40, 100))
        self.assertEqual((people["Poonam"].idle, people["Poonam"].utilisation), (20.0, 50))
        self.assertEqual((people["Rohan"].utilisation, people["Rohan"].observation), (0, "No timesheet this week"))

    def test_milestones_and_exceptions(self):
        r = build()
        self.assertEqual([(m.project, m.item, m.due) for m in r.milestones],
                         [("Apollo", "UAT", date(2026, 12, 7)), ("Apollo", "Project end date", date(2026, 12, 8))])
        text = "\n".join(r.exceptions)
        self.assertIn("No timesheet at all this week: Rohan", text)
        self.assertIn("Hours not approved yet: Protecta 20 h", text)
        self.assertIn("5 timesheet entries have no or a very short description", text)
        self.assertIn("No estimate in TaskSprint: Apollo", text)
        self.assertIn("Active but no hours booked this week: Apollo", text)

    def test_previous_snapshot_wins(self):
        r = build(previous={"hours_booked": 75.0, "at_risk": 2})
        self.assertEqual((r.previous["hours_booked"], r.previous["at_risk"]), (75.0, 2))

    def test_overall_health(self):
        self.assertEqual(mr.overall_health(build()), "Needs Attention")

    def test_change(self):
        self.assertEqual(mr.change(80, 30), "↑ +50 (+167%)")
        self.assertEqual(mr.change(30, 40), "↓ -10 (-25%)")
        self.assertEqual(mr.change(5, None), "–")


class RenderTests(unittest.TestCase):
    def test_all_sections_and_ai_parts(self):
        r = build(summaries={1: {"weekly_report": "Login module and payments."}})
        r.narrative = {"executive_summary": "Busy week.", "attention": [
            {"priority": "Critical", "project": "Protecta", "action": "Agree extra budget", "owner": "Varad",
             "target": "Next week"}], "client_dependencies": [
            {"project": "Protecta", "item": "UAT sign-off", "since": "2026-12-02", "impact": "Release waits",
             "next_action": "Follow up"}], "recommendations": [{"action": "Move Poonam to Apollo",
                                                                "reason": "20 h idle"}]}
        r.ai_used = True
        out = mr.render_html(r)
        for n in range(1, 11):
            self.assertIn(f">{n}. ", out)
        self.assertIn("Needs Attention", out)
        self.assertIn("Agree extra budget", out)
        self.assertIn("UAT sign-off", out)
        self.assertIn("Login module and payments.", out)
        self.assertIn("Move Poonam to Apollo – 20 h idle", out)
        self.assertNotIn("AI was not available", out)

    def test_without_ai(self):
        r = build()
        r.narrative = mr.fallback_narrative(r)
        out = mr.render_html(r)
        self.assertIn("3 active projects: 1 on track", out)
        self.assertIn("Protecta", out)                       # the at-risk project still needs attention
        self.assertIn("No client dependencies were found", out)
        self.assertIn("AI was not available", out)


class FakeWriter:
    def __init__(self):
        self.facts = None

    def project(self, name, entries):
        return {"weekly_report": f"{name} notes", "completed": "", "pending": "", "blockers": "",
                "client_waiting": [{"item": "UAT sign-off", "since": "2026-12-02"}] if name == "Protecta" else []}

    def narrative(self, facts):
        self.facts = facts
        return {"executive_summary": "AI summary.", "highlights": [], "concerns": [], "attention": [],
                "hours_observation": "", "developments": [], "client_dependencies": [], "client_observation": "",
                "utilisation_observations": [], "milestone_risks": "", "recommendations": [], "priorities": [],
                "overall_assessment": "Fine."}


class AgentTests(unittest.TestCase):
    def agent(self, **kw):
        from agents import management_report_agent as ma
        data = {"entries": ENTRIES, "projects": PROJECTS, "tasks": TASKS, "health": HEALTH,
                "users": {**USERS, 64: "Ignored PM", 115: "LST Operations Manager"}, "day_totals": TOTALS}
        self.sent = []
        agent = ma.ManagementReportAgent(writer=FakeWriter(), load=lambda m, f: data,
                                         send=lambda **k: self.sent.append(k) or True, **kw)
        agent.previous_snapshot = lambda monday: {}
        self.saved = []
        agent.save_snapshot = lambda r: self.saved.append(r.monday)
        return agent

    def run_on(self, agent, today=date(2026, 12, 7)):
        from agents import management_report_agent as ma
        with mock.patch.object(ma, "get_current_date", lambda: today), \
                mock.patch.object(ma.settings, "ignore_ids", "64"), \
                mock.patch.object(ma.settings, "management_report_to", "boss@x.com"):
            return agent.run()

    def test_monday_sends_last_week_and_saves_snapshot(self):
        agent = self.agent()
        self.assertEqual(self.run_on(agent), ["boss@x.com"])
        self.assertIn("(30 Nov - 04 Dec 2026)", self.sent[0]["subject"])
        self.assertIn("AI summary.", self.sent[0]["body"])
        self.assertEqual(self.saved, [MON])
        facts = agent._writer.facts
        self.assertEqual(facts["projects"][0]["client_waiting"], [{"item": "UAT sign-off", "since": "2026-12-02"}])
        self.assertNotIn("LST Operations Manager", [p["person"] for p in facts["utilisation"]])   # system account
        self.assertNotIn("Ignored PM", [p["person"] for p in facts["utilisation"]])

    def test_test_send_does_not_save_the_snapshot(self):
        self.run_on(self.agent(email_to="me@x.com"))
        self.assertEqual(self.sent[0]["to_email"], ["me@x.com"])
        self.assertEqual(self.saved, [])

    def test_dry_run_writes_html_only(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"REPORT_DIR": folder}):
            path = self.run_on(self.agent(dry_run=True))
            with open(path, encoding="utf-8") as f:
                self.assertIn("Weekly Management Intelligence Report", f.read())
        self.assertEqual((self.sent, self.saved), ([], []))


if __name__ == "__main__":
    unittest.main()
