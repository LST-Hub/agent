import json
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from services import sharepoint_workbook as sw
from services import weekly_status as ws

# The header row of the PM's sheet, as exported (note the odd character between "Rejected" and "in")
THEIR_HEADERS = ["Project Name", "Weekly Report", "Comments", "Rahul Remarks", "Pro. Type", "PM", "Technical Architect",
                 "All Hours Approved/Rejected�in TaskSprint?", "Current Status", "Approved Billable hours",
                 "No of hours booked in TS", "Deliverables completed", "Blockers", "next milestone dates"]


class FakeGraph:
    """Answers Graph calls from a dict of sheets {name: header row}; records every call."""

    def __init__(self, sheets):
        self.sheets, self.calls = dict(sheets), []

    def request(self, method, url, headers=None, json=None, timeout=None):
        self.calls.append((method, url, json))
        path = url.replace(sw.GRAPH, "")
        if path.startswith("/shares/"):
            body = {"id": "ITEM", "name": "Weekly_Project_Status_Report.xlsx", "webUrl": "https://sp/book",
                    "parentReference": {"driveId": "DRIVE"}}
        elif path.endswith("/worksheets?$select=name,position"):
            body = {"value": [{"name": n, "position": i} for i, n in enumerate(self.sheets)]}
        elif "/usedRange" in path:
            name = path.split("/worksheets/")[1].split("/")[0]
            from urllib.parse import unquote
            body = {"values": [self.sheets.get(unquote(name)) or []]}
        elif path.endswith("/worksheets/add"):
            self.sheets[json["name"]] = []
            body = {"name": json["name"]}
        else:
            body = {}
        return SimpleNamespace(status_code=200, content=b"x", json=lambda: body)


class WorkbookTests(unittest.TestCase):
    def test_names(self):
        self.assertEqual(sw.share_id("https://x"), "u!aHR0cHM6Ly94")
        self.assertEqual(sw.tab_name("16Nov / 20Nov: [draft]"), "16Nov - 20Nov- -draft-")
        self.assertEqual(sw.col_letter(15), "O")
        self.assertEqual(ws.week_tab(date(2026, 11, 16), date(2026, 11, 20)), "16Nov - 20Nov")
        self.assertEqual(ws.week_tab(date(2026, 11, 30), date(2026, 12, 4)), "30Nov - 4Dec")

    def test_columns_follow_their_sheet(self):
        cols = sw.align_to_headers(ws.COLUMNS, THEIR_HEADERS)
        self.assertEqual(cols[:14], [c if c != "All Hours Approved/Rejected�in TaskSprint?" else
                                     "All Hours Approved/Rejected in TaskSprint?" for c in THEIR_HEADERS])
        self.assertEqual(cols[14:], ["Agent checks"])
        self.assertEqual(sw.align_to_headers(ws.COLUMNS, []), ws.COLUMNS)

    def test_adds_a_tab_once_and_never_overwrites(self):
        fake = FakeGraph({"12 Oct - 16 Oct": THEIR_HEADERS, "16Nov - 20Nov": THEIR_HEADERS, "Hours Summary": ["Name"]})
        book = sw.WorkbookClient("https://sp/link", lambda: "TOKEN", http=fake).open()
        self.assertEqual(book.latest_headers(), THEIR_HEADERS)
        self.assertEqual(book.add_tab("16Nov - 20Nov", ["A"], [["x"]]), "exists")
        self.assertFalse([c for c in fake.calls if c[0] in ("POST", "PATCH")])        # nothing written
        self.assertEqual(book.add_tab("23Nov - 27Nov", ["Project Name", "Hours"], [["Flatirons", 1.5], ["X", None]]),
                         "added")
        writes = [c for c in fake.calls if c[0] in ("POST", "PATCH")]
        self.assertEqual(writes[0], ("POST", sw.GRAPH + "/drives/DRIVE/items/ITEM/workbook/worksheets/add",
                                     {"name": "23Nov - 27Nov"}))
        self.assertTrue(writes[1][1].endswith("/worksheets/23Nov%20-%2027Nov"))
        self.assertEqual(writes[1][2], {"position": 2})                 # after "16Nov - 20Nov", before summaries
        self.assertIn("range(address='A1:B3')", writes[2][1])
        self.assertEqual(writes[2][2], {"values": [["Project Name", "Hours"], ["Flatirons", 1.5], ["X", ""]]})

    def test_graph_errors_are_readable(self):
        http = SimpleNamespace(request=lambda *a, **k: SimpleNamespace(status_code=403, content=b"", json=dict))
        with self.assertRaisesRegex(sw.WorkbookError, "no write access"):
            sw.WorkbookClient("https://sp/link", lambda: "T", http=http).open()


class AgentWorkbookTests(unittest.TestCase):
    def run_agent(self, book):
        from agents import weekly_status_agent as wa
        rows = ws.build_rows([{"id": 1, "name": "Flatirons", "billable": 1, "projectType": "T&M", "active": 1,
                               "statusName": "Inprogress", "pmName": "Varad Khaire"}],
                             {1: [{"projectId": 1, "userId": 61, "seconds": 5400, "status": "Approved",
                                   "description": "", "date": date(2026, 11, 17)}]}, {}, {}, date(2026, 11, 20))
        sent = []
        agent = wa.WeeklyStatusAgent(open_workbook=book)
        with mock.patch.object(wa.WeeklyStatusAgent, "build", lambda s, t: (rows, date(2026, 11, 23), date(2026, 11, 27))), \
                mock.patch.object(wa.settings, "weekly_status_workbook_url", "https://sp/link"), \
                mock.patch.object(wa.settings, "get_weekly_status_to", lambda: ["varad@x.com"]), \
                mock.patch.object(wa.EmailService, "__init__", lambda s: None), \
                mock.patch.object(wa.EmailService, "send_alert", lambda s, **kw: sent.append(kw) or True):
            agent.run()
        return sent[0]

    def test_tab_added_email_links_to_it(self):
        fake = FakeGraph({"16Nov - 20Nov": THEIR_HEADERS})
        mail = self.run_agent(lambda: sw.WorkbookClient("https://sp/link", lambda: "T", http=fake).open())
        self.assertIn("23Nov - 27Nov", fake.sheets)
        self.assertIn("new tab <b>23Nov - 27Nov</b>", mail["body"])
        self.assertIsNone(mail["attachments"])
        values = [c for c in fake.calls if c[0] == "PATCH" and "range(" in c[1]][0][2]["values"]
        self.assertEqual(values[0][7], "All Hours Approved/Rejected in TaskSprint?")   # their column order
        self.assertEqual(values[1][0], "Flatirons")

    def test_existing_tab_or_failure_falls_back_to_the_attachment(self):
        fake = FakeGraph({"23Nov - 27Nov": THEIR_HEADERS})
        mail = self.run_agent(lambda: sw.WorkbookClient("https://sp/link", lambda: "T", http=fake).open())
        self.assertIn("already exists", mail["body"])
        self.assertEqual(len(mail["attachments"]), 1)

        def broken():
            raise sw.WorkbookError("Graph GET failed: 403 the app has no write access to this file")
        mail = self.run_agent(broken)
        self.assertIn("could not be added", mail["body"])
        self.assertEqual(len(mail["attachments"]), 1)


if __name__ == "__main__":
    unittest.main()
