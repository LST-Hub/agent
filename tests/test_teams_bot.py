"""The LST Ops Teams app: request checks, installs, messages, sending and the app package."""

import io
import json
import time
import unittest
import zipfile
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from database.agent_store import BotConversation, BotMessage, get_agent_session
from services import teams_bot as tb
from services.teams_sender import SendResult, TeamsSignInError

APP_ID = "11111111-2222-3333-4444-555555555555"
TENANT = "tenant-1"
SERVICE = "https://smba.trafficmanager.net/in/"


def activity(kind="message", text="hi", conv="a:conv1", user="29:user1", mid="m1", tenant=TENANT, **extra):
    a = {"type": kind, "channelId": "msteams", "serviceUrl": SERVICE, "id": mid, "text": text,
         "timestamp": "2026-12-03T05:00:00Z", "from": {"id": user, "name": "Sachin Ubale | LST", "aadObjectId": "aad1"},
         "recipient": {"id": "28:bot"}, "conversation": {"id": conv, "conversationType": "personal", "tenantId": tenant}}
    a.update(extra)
    return a


class FakeConnector:
    def __init__(self, email="sachin@lst.com"):
        self.sent, self.email = [], email

    def member(self, service_url, conversation_id, member_id):
        return {"id": member_id, "name": "Sachin Ubale", "email": self.email, "userPrincipalName": self.email,
                "aadObjectId": "aad1", "tenantId": TENANT}

    def send(self, service_url, conversation_id, act):
        self.sent.append((conversation_id, act))
        return SendResult(True)

    def texts(self):
        return [a["text"] for _, a in self.sent if a["type"] == "message"]


class FakeWorker:
    def __init__(self):
        self.jobs = []

    def put(self, kind, email):
        self.jobs.append((kind, email))


class Base(unittest.TestCase):
    def setUp(self):
        self.session = get_agent_session("sqlite://")
        self.factory = lambda: get_agent_session()
        self.connector = FakeConnector()
        self.env = mock.patch.dict("os.environ", {"BOT_APP_ID": APP_ID, "BOT_APP_PASSWORD": "pw",
                                                  "BOT_TENANT_ID": TENANT, "TEAMS_SEND_VIA": "auto"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.session.close()

    def install(self, email="sachin@lst.com"):
        self.connector.email = email
        row, _ = tb.remember_conversation(self.session, activity("installationUpdate", action="add"),
                                          self.connector.member(SERVICE, "a:conv1", "29:user1"))
        return row


class TokenTests(unittest.TestCase):
    def setUp(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.verifier = tb.TokenVerifier(APP_ID, TENANT, key_for=lambda token, issuer: self.key.public_key())

    def token(self, **claims):
        body = {"iss": tb.BOTFRAMEWORK_ISSUER, "aud": APP_ID, "exp": int(time.time()) + 600, "serviceurl": SERVICE}
        body.update(claims)
        return "Bearer " + jwt.encode({k: v for k, v in body.items() if v is not None}, self.key, algorithm="RS256")

    def test_valid_token(self):
        self.assertEqual(self.verifier.verify(self.token(), SERVICE)["aud"], APP_ID)

    def test_refused(self):
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        forged = "Bearer " + jwt.encode({"iss": tb.BOTFRAMEWORK_ISSUER, "aud": APP_ID, "exp": int(time.time()) + 600,
                                         "serviceurl": SERVICE}, other, algorithm="RS256")
        cases = {
            "no token": "",
            "wrong audience": self.token(aud="someone-else"),
            "expired": self.token(exp=int(time.time()) - 3600),
            "unknown issuer": self.token(iss="https://evil.example.com"),
            "no serviceUrl": self.token(serviceurl=None),
            "forged": forged,
        }
        for why, header in cases.items():
            with self.subTest(why), self.assertRaises(tb.BotAuthError):
                self.verifier.verify(header, SERVICE)
        with self.assertRaises(tb.BotAuthError):                       # token for another service URL
            self.verifier.verify(self.token(), "https://smba.trafficmanager.net/other/")

    def test_tenant_token(self):
        iss = f"https://login.microsoftonline.com/{TENANT}/v2.0"
        self.assertTrue(self.verifier.verify(self.token(iss=iss, serviceurl=None, tid=TENANT), SERVICE))
        with self.assertRaises(tb.BotAuthError):
            self.verifier.verify(self.token(iss=iss, serviceurl=None, tid="other"), SERVICE)


class AcceptTests(unittest.TestCase):
    def test_only_our_tenant_and_1to1(self):
        self.assertIsNone(tb.accepted(activity(), TENANT))
        self.assertIn("tenant", tb.accepted(activity(tenant="other"), TENANT))
        group = activity()
        group["conversation"]["conversationType"] = "groupChat"
        self.assertIn("groupChat", tb.accepted(group, TENANT))
        self.assertIn("service URL", tb.accepted(activity(serviceUrl="https://evil.example.com/"), TENANT))

    def test_safe_service_url(self):
        self.assertTrue(tb.safe_service_url("https://smba.trafficmanager.net/amer/"))
        self.assertFalse(tb.safe_service_url("http://smba.trafficmanager.net/amer/"))
        self.assertFalse(tb.safe_service_url("https://smba.trafficmanager.net.evil.com/"))

    def test_message_text(self):
        self.assertEqual(tb.message_text(activity(text="<p>Protecta - Dev - 2h</p><p>Idle - 1h</p>")),
                         "Protecta - Dev - 2h\nIdle - 1h")


class ActivityTests(Base):
    def handle(self, act, worker=None):
        from bot_server.app import handle_activity
        return handle_activity(act, self.factory, self.connector, worker or FakeWorker())

    def test_install_remembers_and_welcomes_once(self):
        worker = FakeWorker()
        self.assertIn("installed by sachin@lst.com", self.handle(activity("installationUpdate", action="add"), worker))
        self.handle(activity("conversationUpdate"), worker)            # Teams sends both; welcome once
        self.assertEqual(worker.jobs, [("welcome", "sachin@lst.com")])
        row = self.session.query(BotConversation).one()
        self.assertEqual((row.conversation_id, row.service_url, row.active), ("a:conv1", SERVICE, True))

    def test_message_saved_once_and_queued(self):
        worker = FakeWorker()
        self.handle(activity(text="Protecta - Dev - 2h"), worker)
        self.handle(activity(text="Protecta - Dev - 2h"), worker)      # Teams delivered it twice
        self.assertEqual(worker.jobs, [("message", "sachin@lst.com")])
        [m] = self.session.query(BotMessage).all()
        self.assertEqual((m.message_id, m.incoming, m.sender, m.text), ("bot:m1", True, "Sachin Ubale",
                                                                         "Protecta - Dev - 2h"))

    def test_remove_stops_messages(self):
        self.install()
        self.assertIn("removed", self.handle(activity("installationUpdate", action="remove")))
        self.assertFalse(tb.BotSender(self.session, self.connector).has("sachin@lst.com"))
        self.assertIn("not installed", tb.BotSender(self.session, self.connector).send("sachin@lst.com", "x").error)

    def test_other_tenant_ignored(self):
        worker = FakeWorker()
        self.assertIn("ignored", self.handle(activity(tenant="other"), worker))
        self.assertEqual((worker.jobs, self.session.query(BotConversation).count()), ([], 0))


class SendTests(Base):
    def test_bot_sender_sends_and_keeps_the_message(self):
        self.install()
        result = tb.BotSender(self.session, self.connector).send("SACHIN@lst.com", "<p>Please post your plan</p>")
        self.assertTrue(result.ok)
        conv, act = self.connector.sent[0]
        self.assertEqual((conv, act["textFormat"], act["text"]), ("a:conv1", "xml", "<p>Please post your plan</p>"))
        out = self.session.query(BotMessage).one()
        self.assertEqual((out.incoming, out.text), (False, "Please post your plan"))

    def test_routed_sender(self):
        self.install()
        user = mock.Mock()
        user.send.return_value = SendResult(True)
        routed = tb.RoutedSender(self.session, bot=tb.BotSender(self.session, self.connector),
                                 user_factory=lambda s: user)
        self.assertTrue(routed.send("sachin@lst.com", "a").ok)          # installed: the app
        self.assertTrue(routed.send("rohan@lst.com", "b").ok)           # not installed: the signed-in account
        self.assertEqual(len(self.connector.sent), 1)
        user.send.assert_called_once_with("rohan@lst.com", "b")

        bot_only = tb.RoutedSender(self.session, fallback=False, bot=tb.BotSender(self.session, self.connector))
        self.assertIn("not installed", bot_only.send("rohan@lst.com", "c").error)

    def test_routed_without_signed_in_account(self):
        def no_login(s):
            raise TeamsSignInError("Nobody is signed in")
        routed = tb.RoutedSender(self.session, bot=tb.BotSender(self.session, self.connector), user_factory=no_login)
        self.assertIn("Nobody is signed in", routed.send("rohan@lst.com", "x").error)

    def test_make_sender(self):
        with mock.patch("services.teams_sender.TeamsSender") as user:
            with mock.patch.dict("os.environ", {"TEAMS_SEND_VIA": "user"}):
                self.assertIs(tb.make_sender(self.session), user.return_value)
            with mock.patch.dict("os.environ", {"BOT_APP_ID": ""}):      # auto, app not set up: as before
                self.assertIs(tb.make_sender(self.session), user.return_value)
        self.assertIsInstance(tb.make_sender(self.session), tb.RoutedSender)
        with mock.patch.dict("os.environ", {"TEAMS_SEND_VIA": "bot"}):
            self.assertFalse(tb.make_sender(self.session).fallback)

    def test_bot_chat_reads_both_sides_in_office_time(self):
        self.install()
        tb.save_message(self.session, "bot:1", "sachin@lst.com", True, "Sachin", "plan",
                        datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc))
        tb.save_message(self.session, "out:2", "sachin@lst.com", False, "LST Ops", "I read",
                        datetime(2026, 12, 3, 5, 1, tzinfo=timezone.utc))
        tb.save_message(self.session, "bot:0", "sachin@lst.com", True, "Sachin", "yesterday",
                        datetime(2026, 12, 2, 5, 0, tzinfo=timezone.utc))
        chat = tb.BotChat(self.session, None)
        msgs = chat.read_chat(chat.open_chat("Sachin@lst.com"), datetime(2026, 12, 3))
        row = self.session.query(BotConversation).one()
        row.upn = "sachin.u@lst.onmicrosoft.com"
        self.session.commit()
        self.assertEqual(chat.open_chat("sachin.u@lst.onmicrosoft.com"), "sachin@lst.com")   # known by UPN
        self.assertEqual([(m.text, m.sent_at.hour, m.sender_id == chat.sender_id) for m in msgs],
                         [("plan", 10, False), ("I read", 10, True)])


class WorkerTests(Base):
    def worker(self, agent_factory=None, today=date(2026, 12, 3)):
        from bot_server.app import Worker
        return Worker(self.factory, self.connector, agent_factory=agent_factory, today=lambda: today)

    def test_welcome(self):
        self.install()
        with mock.patch("config.settings.settings.chat_allocation_users", "sachin@lst.com"):
            self.worker(agent_factory=lambda **kw: object()).handle("welcome", "sachin@lst.com")
        self.assertIn("Project - Task - Hours", self.connector.texts()[0])

    def test_welcome_card_with_the_persons_menu_and_quick_replies(self):
        self.install()
        quick = [{"type": "imBack", "title": "Menu", "value": "menu"}]

        class FakeAgent:
            def __init__(self, **kw):
                pass

            def welcome(self, email):
                return {"type": "AdaptiveCard", "body": []}, "<p>Hi Sachin, I am LST Ops</p>", quick

        with mock.patch("config.settings.settings.chat_allocation_users", "sachin@lst.com"):
            self.worker(agent_factory=FakeAgent).handle("welcome", "sachin@lst.com")
        (_, act), = self.connector.sent
        self.assertEqual(act["attachments"][0]["content"]["type"], "AdaptiveCard")
        self.assertEqual(act["suggestedActions"]["actions"], quick)

    def test_welcome_falls_back_to_text_when_the_card_fails(self):
        self.install()

        class Broken:
            def __init__(self, **kw):
                pass

            def welcome(self, email):
                raise RuntimeError("db down")

        with mock.patch("config.settings.settings.chat_allocation_users", "sachin@lst.com"):
            self.worker(agent_factory=Broken).handle("welcome", "sachin@lst.com")
        self.assertIn("Project - Task - Hours", self.connector.texts()[0])

    def test_not_listed_gets_the_short_welcome(self):
        self.install()
        with mock.patch("config.settings.settings.chat_allocation_users", "someone@lst.com"):
            self.worker(agent_factory=lambda **kw: self.fail("no agent needed")).handle("welcome", "sachin@lst.com")
        self.assertNotIn("Project - Task - Hours", self.connector.texts()[0])

    def test_quick_replies_go_with_every_message_to_that_person_only(self):
        self.connector.email = "rohan@lst.com"
        tb.remember_conversation(self.session, activity("installationUpdate", action="add", conv="a:conv2",
                                                        user="29:user2"),
                                 self.connector.member(SERVICE, "a:conv2", "29:user2"))
        self.install()
        bot = tb.BotSender(self.session, self.connector)
        quick = [{"type": "imBack", "title": "Menu", "value": "menu"}]
        bot.suggest("sachin@lst.com", quick)
        bot.send("sachin@lst.com", "a")
        bot.send_card("sachin@lst.com", {"type": "AdaptiveCard"}, "<p>b</p>")
        bot.send("rohan@lst.com", "c")
        acts = [a for _, a in self.connector.sent]
        self.assertEqual([a.get("suggestedActions", {}).get("actions") for a in acts], [quick, quick, None])
        bot.suggest("sachin@lst.com", [])
        bot.send("sachin@lst.com", "d")
        self.assertNotIn("suggestedActions", self.connector.sent[-1][1])

    def test_not_enabled(self):
        self.install()
        with mock.patch("config.settings.settings.chat_allocation_users", "someone@lst.com"):
            self.worker().handle("message", "sachin@lst.com")
        self.assertEqual(self.connector.texts(), [tb.NOT_ENABLED_HTML])

    def test_day_off(self):
        self.install()
        with mock.patch("config.settings.settings.chat_allocation_users", "sachin@lst.com"):
            self.worker(today=date(2026, 12, 5)).handle("message", "sachin@lst.com")     # Saturday
        self.assertEqual(self.connector.texts(), [tb.DAY_OFF_HTML])

    def test_message_runs_the_chat_agent_for_that_person(self):
        self.install()
        runs = []

        class FakeAgent:
            def __init__(self, **kw):
                self.kw, self._client = kw, "client"

            def _load_people(self, emails):
                return [(emails[0], mock.Mock(id=60))]

            def run(self, people):
                runs.append((people[0][0], self.kw["lock_key"], self.kw["ack"]))
                self.kw["teams"].send("sachin@lst.com", "<p>I read: Protecta / Dev 2 h. Reply yes to save.</p>")

        with mock.patch("config.settings.settings.chat_allocation_users", "sachin@lst.com"):
            w = self.worker(agent_factory=FakeAgent)
            w.handle("message", "sachin@lst.com")
        self.assertEqual(runs, [("sachin@lst.com", 7310_0002, False)])
        self.assertEqual(self.connector.sent[0][1], {"type": "typing"})
        self.assertIn("Reply yes", self.connector.texts()[0])
        self.assertEqual(w._client, "client")                          # TaskSprint login kept for the next message


class ConnectorTests(unittest.TestCase):
    def test_token_tenant(self):
        http = mock.Mock()
        http.post.return_value = mock.Mock(status_code=200, json=lambda: {"access_token": "t", "expires_in": 3600})
        for kind, tenant in (("", TENANT), ("SingleTenant", TENANT), ("MultiTenant", "botframework.com")):
            with self.subTest(kind), mock.patch.dict("os.environ", {"BOT_APP_ID": APP_ID, "BOT_APP_PASSWORD": "pw",
                                                                   "BOT_TENANT_ID": TENANT, "BOT_APP_TYPE": kind}):
                self.assertEqual(tb.BotConnector(http=http).token(), "t")
                self.assertIn(f"/{tenant}/oauth2", http.post.call_args[0][0])


class AppTests(Base):
    def setUp(self):
        import os
        import tempfile
        super().setUp()
        self.session.close()
        self.tmp = tempfile.TemporaryDirectory()
        self.session = get_agent_session("sqlite:///" + os.path.join(self.tmp.name, "agent.db"))  # shared by threads

    def tearDown(self):
        super().tearDown()
        self.session.get_bind().dispose()
        self.tmp.cleanup()

    def test_endpoint(self):
        from starlette.testclient import TestClient
        from bot_server.app import create_app

        class Verifier:
            def verify(self, header, service_url):
                if header != "Bearer good":
                    raise tb.BotAuthError("bad")

        worker = FakeWorker()
        app = create_app(Verifier(), self.factory, self.connector, worker, start_worker=False)
        with TestClient(app) as client:
            self.assertEqual(client.get("/health").text, "ok")
            self.assertEqual(client.post("/api/messages", json=activity()).status_code, 401)
            self.assertEqual(client.post("/api/messages", json=activity(),
                                         headers={"Authorization": "Bearer good"}).status_code, 200)
        self.assertEqual(worker.jobs, [("message", "sachin@lst.com")])


class PackageTests(unittest.TestCase):
    def test_package(self):
        import os
        import tempfile
        from bot_server.package import build
        with tempfile.TemporaryDirectory() as d:
            path = build(out=os.path.join(d, "app.zip"), version="1.0.1", app_id=APP_ID)
            with zipfile.ZipFile(path) as z:
                self.assertEqual(sorted(z.namelist()), ["color.png", "manifest.json", "outline.png"])
                m = json.loads(z.read("manifest.json"))
                self.assertEqual((m["id"], m["bots"][0]["botId"], m["bots"][0]["scopes"], m["version"]),
                                 (APP_ID, APP_ID, ["personal"], "1.0.1"))
                self.assertLessEqual(len(m["description"]["short"]), 80)
                for name, size in (("color.png", 192), ("outline.png", 32)):
                    png = z.read(name)
                    self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
                    self.assertEqual(int.from_bytes(png[16:20], "big"), size)


if __name__ == "__main__":
    unittest.main()
