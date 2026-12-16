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
        agent.save_cards = lambda r, cards: None
        return agent

    def run_on(self, agent, today=date(2026, 12, 7)):
        from agents import management_report_agent as ma
        with mock.patch.object(ma, "get_current_date", lambda: today), \
                mock.patch.object(ma.settings, "ignore_ids", "64"), \
                mock.patch.object(ma.settings, "management_report_to", "boss@x.com"), \
                mock.patch.object(ma.settings, "management_report_via", "email"):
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


def card_text(card) -> str:
    import json
    return json.dumps(card, ensure_ascii=False)


class TeamsCardTests(unittest.TestCase):
    def test_four_cards_with_all_sections(self):
        r = build(summaries={1: {"weekly_report": "Login module and payments."}})
        r.narrative = {"executive_summary": "Busy week.", "recommendations": [{"action": "Move Poonam",
                                                                               "reason": "idle"}]}
        cards = mr.teams_cards(r)
        self.assertEqual(len(cards), 4)
        everything = " ".join(card_text(c) for c, _ in cards)
        for n in range(1, 11):
            self.assertIn(f"{n}. ", everything)
        for text in ("Needs Attention", "Busy week.", "Login module and payments.", "Move Poonam – idle", "Protecta"):
            self.assertIn(text, everything)
        self.assertTrue(all(fallback.startswith("<p>") for _, fallback in cards))

    def test_big_portfolio_folds_and_fits_teams(self):
        r = build()
        r.narrative = mr.fallback_narrative(r)
        line = r.projects[0]
        r.projects = [mr.ProjectLine(**{**line.__dict__, "id": i, "name": f"Project {i}", "update": "x" * 400,
                                        "reason": "y" * 300, "status": "At Risk"}) for i in range(60)]
        r.people = [mr.PersonLine(f"Person {i}", 40, 38, 2, 0, 90, "z" * 200) for i in range(60)]
        r.exceptions = [f"Exception {i} " + "e" * 200 for i in range(80)]
        cards = mr.teams_cards(r)
        for card, _ in cards:
            self.assertLessEqual(len(card_text(card).encode("utf-8")), mr.CARD_LIMIT)
        self.assertIn("Show all", card_text(cards[1][0]))
        self.assertIn("and 40 more", card_text(cards[1][0]))              # the email still has every row

    def test_report_request_wording(self):
        for text in ("management report", "send me the weekly management report", "Management-Report please"):
            self.assertTrue(mr.is_report_request(text), text)
        for text in ("my tasks", "project report for Protecta", ""):
            self.assertFalse(mr.is_report_request(text), text)


class FakeApp:
    def __init__(self, installed):
        self.installed, self.cards = set(installed), []

    def has(self, email):
        return email in self.installed

    def send_card(self, email, card, fallback):
        self.cards.append(email)
        return SimpleNamespace(ok=True, error="")


@mock.patch.dict(os.environ, {"EMAIL_FALLBACK": "on"})
class TeamsDeliveryTests(AgentTests):
    def run_via(self, agent, via, to="boss@x.com,ceo@x.com"):
        from agents import management_report_agent as ma
        with mock.patch.object(ma, "get_current_date", lambda: date(2026, 12, 7)), \
                mock.patch.object(ma.settings, "ignore_ids", "64"), \
                mock.patch.object(ma.settings, "management_report_to", to), \
                mock.patch.object(ma.settings, "management_report_via", via), \
                mock.patch.object(ma.settings, "teams_dm_test_recipient", self.test_to):
            return agent.run()

    test_to = ""

    def test_teams_test_mode_sends_only_to_the_test_recipient(self):
        self.test_to = "me@x.com"
        app = FakeApp(["boss@x.com", "ceo@x.com", "me@x.com"])
        result = self.run_via(self.agent(app), "teams")
        self.assertEqual(result, {"teams": ["me@x.com"], "email": []})
        self.assertEqual(set(app.cards), {"me@x.com"})

    def agent(self, app=None, **kw):
        agent = super().agent(teams=app or FakeApp([]), **kw)
        self.cards_saved = []
        agent.save_cards = lambda r, cards: self.cards_saved.append(len(cards))
        return agent

    def test_teams_for_app_users_email_for_the_rest(self):
        app = FakeApp(["boss@x.com"])
        result = self.run_via(self.agent(app), "teams")
        self.assertEqual(result, {"teams": ["boss@x.com"], "email": ["ceo@x.com"]})
        self.assertEqual(app.cards, ["boss@x.com"] * 4)
        self.assertEqual(self.sent[0]["to_email"], ["ceo@x.com"])
        self.assertEqual((self.saved, self.cards_saved), ([MON], [4]))

    def test_teams_only_when_everyone_has_the_app(self):
        app = FakeApp(["boss@x.com", "ceo@x.com"])
        self.run_via(self.agent(app), "teams")
        self.assertEqual(self.sent, [])

    def test_both(self):
        app = FakeApp(["boss@x.com"])
        result = self.run_via(self.agent(app), "both")
        self.assertEqual(result["email"], ["boss@x.com", "ceo@x.com"])
        self.assertEqual(len(app.cards), 4)

    def test_dm_to_is_a_test_in_the_app_only(self):
        app = FakeApp(["me@x.com"])
        self.run_via(self.agent(app, dm_to="me@x.com"), "email")
        self.assertEqual(app.cards, ["me@x.com"] * 4)
        self.assertEqual((self.sent, self.saved, self.cards_saved), ([], [], []))

    def test_dm_to_without_the_app_fails(self):
        with self.assertRaises(RuntimeError):
            self.run_via(self.agent(FakeApp([]), dm_to="me@x.com"), "email")


from tests import test_chat_allocations as tca      # noqa: E402
from tests import test_pm_changes as tpc            # noqa: E402


class ChatCommandTests(unittest.TestCase):
    """'management report' in the Agent chat. The chat tests' today is Fri 27 Nov 2026, so the usual week is the
    running 23-27 Nov (built, never kept); last week is 16-20 Nov."""
    c = tpc.ChatFlowTests
    test_to, ignore_ids, pm_ids, pm_of, change_ids = c.test_to, c.ignore_ids, c.pm_ids, c.pm_of, ""
    run_agent, msg = c.run_agent, c.msg

    def setUp(self):
        tpc.ChatFlowTests.setUp(self)
        self.started = []
        from agents import chat_allocation_agent as ca
        patcher = mock.patch.object(ca.ChatAllocationAgent, "_start_report",
                                    lambda agent, monday, email, keep: self.started.append((monday, email, keep))
                                    or self.free)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.free = True

    def ask(self, text="management report", managers="60", app=True):
        from agents import chat_allocation_agent as ca
        from tests.test_teams_cards import CardTeams
        with mock.patch.object(ca.settings, "chat_manager_ids", managers), \
                mock.patch.object(ca.settings, "management_report_to", ""):
            if app:
                with mock.patch.object(tca, "FakeTeams", CardTeams):
                    return tpc.ChatFlowTests.say(self, text, None)
            return tpc.ChatFlowTests.say(self, text, None)

    def save(self, monday=date(2026, 11, 16)):
        import json
        from database.agent_store import ManagementReportCards
        r = build()
        r.narrative = mr.fallback_narrative(r)
        cards = mr.teams_cards(r)
        self.store.add(ManagementReportCards(week_start=monday, data=json.dumps(
            {"cards": [[c, f] for c, f in cards], "text": mr.text_summary_html(r)})))

    def test_saved_report_comes_at_once_as_cards(self):
        self.save()
        teams = self.ask("management report last week")
        self.assertEqual(len(teams.cards), 4)
        self.assertIn("Weekly Management Intelligence Report", card_text(teams.cards[0][1]))
        self.assertEqual(self.started, [])

    def test_text_chat_gets_the_summary(self):
        self.save()
        teams = self.ask("management report last week", app=False)
        self.assertIn("Portfolio health", teams.sent[0][1])
        self.assertIn("LST Ops app", teams.sent[0][1])

    def test_not_saved_is_prepared_in_the_background(self):
        reply = self.ask("management report last week", app=False).sent[0][1]
        self.assertIn("Preparing the Weekly Management Intelligence Report for <b>16 Nov", reply)
        self.assertEqual(self.started, [(date(2026, 11, 16), "sachin@x.com", True)])

    def test_a_named_week(self):
        self.ask("management report for the week of 9 Nov", app=False)
        self.ask("management report 2026-10-14", app=False)
        self.assertEqual([s[0] for s in self.started], [date(2026, 11, 9), date(2026, 10, 12)])

    def test_this_week_is_built_but_not_kept(self):
        self.save(date(2026, 11, 23))
        self.ask("management report", app=False)                     # the running week: built again, not kept
        self.assertEqual(self.started, [(date(2026, 11, 23), "sachin@x.com", False)])

    def test_refresh_builds_again(self):
        self.save()
        self.ask("management report last week refresh", app=False)
        self.assertEqual(len(self.started), 1)

    def test_already_preparing(self):
        self.free = False
        self.assertIn("already being prepared", self.ask(app=False).sent[0][1])

    def test_future_week(self):
        self.assertIn("has not started yet", self.ask("management report for 7 Dec 2026", app=False).sent[0][1])
        self.assertEqual(self.started, [])

    def test_not_management(self):
        self.save()
        teams = self.ask("management report last week", managers="", app=False)
        self.assertNotIn("Portfolio health", " ".join(t for _, t in teams.sent))
        self.assertEqual(self.started, [])


class RequestedWeekTests(unittest.TestCase):
    TODAY = date(2026, 12, 14)

    def week(self, text):
        return mr.requested_week(text, self.TODAY)

    def test_wordings(self):
        for text, monday in (("management report", None), ("management report last week", date(2026, 12, 7)),
                             ("management report this week", date(2026, 12, 14)),
                             ("management report for the week of 30 Nov", date(2026, 11, 30)),
                             ("management report nov 18", date(2026, 11, 16)),
                             ("management report 1st December", date(2026, 11, 30)),
                             ("management report 30/11/2026", date(2026, 11, 30)),
                             ("management report 2026-10-14", date(2026, 10, 12)),
                             ("management report 20 Dec", date(2025, 12, 15))):     # not yet this year: last year
            self.assertEqual(self.week(text), (monday, ""), text)

    def test_out_of_range(self):
        self.assertIn("not started", self.week("management report 2026-12-21")[1])
        self.assertIn("no timesheets", self.week("management report 2022-05-02")[1])

    def test_refresh_words(self):
        self.assertTrue(mr.wants_refresh("management report again"))
        self.assertFalse(mr.wants_refresh("management report for last week"))


class OnRequestBuildTests(unittest.TestCase):
    class App:
        def __init__(self, installed):
            self.installed, self.cards, self.texts = installed, [], []

        def has(self, email):
            return self.installed

        def send_card(self, email, card, fallback):
            self.cards.append(email)
            return SimpleNamespace(ok=True, error="")

        def send(self, email, text):
            self.texts.append(text)
            return SimpleNamespace(ok=True, error="")

    def run_build(self, installed, keep=True, fail=False):
        from agents import management_report_agent as ma
        app = self.App(installed)
        saved = []
        agent = SimpleNamespace(build=lambda today: (_ for _ in ()).throw(ValueError("db down")) if fail else
                                self.report(), save_cards=lambda r, cards: saved.append(len(cards)))
        with mock.patch("services.audit.record"):
            ma._building.add(MON)
            ma._build_and_send(MON, "boss@x.com", date(2026, 12, 7), keep, agent=agent,
                               sender_factory=lambda: (app, app))
        self.assertNotIn(MON, ma._building)                     # free for the next request
        return app, saved

    def report(self):
        r = build()
        r.narrative = mr.fallback_narrative(r)
        return r

    def test_cards_in_the_app_and_kept(self):
        app, saved = self.run_build(True)
        self.assertEqual((app.cards, app.texts, saved), (["boss@x.com"] * 4, [], [4]))

    def test_text_without_the_app(self):
        app, saved = self.run_build(False, keep=False)
        self.assertEqual((app.cards, saved), ([], []))
        self.assertIn("Portfolio health", app.texts[0])

    def test_failure_is_told(self):
        app, saved = self.run_build(True, fail=True)
        self.assertIn("could not be prepared", app.texts[0])

    def test_only_one_build_per_week(self):
        from agents import management_report_agent as ma
        runs = []
        ma._building.discard(MON)
        self.assertTrue(ma.start_on_request(MON, "a@x.com", MON, True, starter=lambda fn: runs.append(fn)))
        self.assertFalse(ma.start_on_request(MON, "b@x.com", MON, True, starter=lambda fn: runs.append(fn)))
        self.assertEqual(len(runs), 1)
        ma._building.discard(MON)

if __name__ == "__main__":
    unittest.main()
