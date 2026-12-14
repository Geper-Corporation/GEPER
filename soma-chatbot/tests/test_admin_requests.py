"""Ask an Administrator from Soma: the draft request for staff who are not Administrators. Synthetic data only.

Soma's model only makes a draft; the person sends it with their own button, through GEPER's
`POST /help/requests`. These tests pin that, the patient-data scrub, and the one GEPER call.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

from soma import Busy, NotFound, SomaError, support  # noqa: E402
from soma.session import ChatSession  # noqa: E402
from test_support import ADMIN, NURSE, FakeClient, Response  # noqa: E402

HEADERS = {"X-SOMA": "1"}
ASK = {"subject": "Need report access for Patient Ravi Kumar", "category": "access",
       "message": "I cannot open the report for MRN AB12345 (DOB 12/03/1980). Call me on 98765 43210."}


class Sent:
    """Stands in for support.SupportClient and records each GEPER call."""

    calls = []

    def __init__(self, base_url, token):
        self.base_url, self.token = base_url, token

    def send_staff_request(self, request):
        Sent.calls.append((self.base_url, self.token, dict(request)))
        return {"request_id": "r-1", "reference": "REQ-0000AA11", "status": "open"}

    def raise_ticket(self, ticket):  # pragma: no cover - must not be called for a request
        raise AssertionError("a request draft must never raise a ticket")

    def roles(self):
        return []


def asking_answer(question, history, follow_up, on_event=None, cancel=None):
    reply = support.draft_admin_request(dict(ASK))
    return f"I drafted it. {reply}", False


class DraftTests(unittest.TestCase):
    def test_outside_the_web_page_there_is_no_draft(self):
        self.assertEqual(support.draft_admin_request(dict(ASK)), support.NOT_AVAILABLE)

    def test_an_administrator_gets_no_request_draft(self):
        with support.turn(True) as state:
            self.assertEqual(support.draft_admin_request(dict(ASK)), support.IS_ADMINISTRATOR_TOOL)
        self.assertEqual(state["drafts"], [])

    def test_the_ticket_tool_points_staff_to_the_request(self):
        with support.turn(False):
            reply = support.draft_support_ticket({"subject": "s", "category": "other", "problem": "p"})
        self.assertIn("draft_admin_request", reply)

    def test_the_draft_is_scrubbed_and_not_sent(self):
        with support.turn(False) as state:
            reply = support.draft_admin_request(dict(ASK))
        self.assertIn("NOT been sent", reply)
        draft = state["drafts"][0]
        self.assertEqual((draft["kind"], draft["status"], draft["category"]), (support.ADMIN_REQUEST, support.WAITING, "access"))
        text = draft["subject"] + draft["body"]
        for piece in ("Ravi", "Kumar", "AB12345", "1980", "98765"):
            self.assertNotIn(piece, text)
        self.assertGreaterEqual(draft["removed"], 4)

    def test_bad_values_fall_back_and_empty_fields_refuse(self):
        with support.turn(False) as state:
            support.draft_admin_request({**ASK, "category": "billing"})
            self.assertEqual(state["drafts"][0]["category"], "other")
            self.assertIn("No draft", support.draft_admin_request({**ASK, "message": " "}))
        with self.assertRaises(SomaError):
            support.edited_request(state["drafts"][0], {"category": "billing"})


class SessionTests(unittest.TestCase):
    def setUp(self):
        Sent.calls = []
        self.session = ChatSession(FakeClient(), asking_answer)
        self.conversation = self.session.current

    def draft(self):
        with support.turn(False):
            message = self.session.chat(self.conversation, "I need access")
        parts = [p for p in message["parts"] if p["type"] == "admin_request_draft"]
        self.assertEqual(len(parts), 1)
        return parts[0]["data"]

    def test_send_once_with_the_persons_own_session(self):
        draft = self.draft()
        self.assertEqual(Sent.calls, [])
        self.session.send_admin_request_draft(self.conversation, draft["draft_id"], "nurse-token",
                                              {"subject": "Access for Mr. Ravi Kumar"}, client_factory=Sent)
        base_url, token, request = Sent.calls[0]
        self.assertEqual((base_url, token), ("http://127.0.0.1:1", "nurse-token"))
        self.assertEqual(set(request), {"subject", "category", "body", "removed"})
        self.assertNotIn("Ravi", request["subject"])
        self.assertEqual((draft["status"], draft["reference"]), (support.SENT, "REQ-0000AA11"))
        self.assertIn("REQ-0000AA11", json.dumps(self.conversation.messages[-1]))
        with self.assertRaises(Busy):
            self.session.send_admin_request_draft(self.conversation, draft["draft_id"], "nurse-token", client_factory=Sent)
        self.assertEqual(len(Sent.calls), 1)

    def test_a_request_draft_cannot_be_raised_as_a_ticket(self):
        draft = self.draft()
        with self.assertRaises(NotFound):
            self.session.raise_support_draft(self.conversation, draft["draft_id"], "t", client_factory=Sent)


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.client = support.SupportClient("http://127.0.0.1:8000", "secret-token")

    def test_send_posts_the_three_fields_with_the_bearer_session(self):
        view = {"request_id": "r-9", "reference": "REQ-1", "status": "open", "body": "x"}
        with mock.patch.object(self.client._http, "request", return_value=Response(201, view)) as sent:
            out = self.client.send_staff_request({"subject": "s", "category": "access", "body": "b", "removed": 0})
        self.assertEqual(out, {"request_id": "r-9", "reference": "REQ-1", "status": "open"})
        args, kwargs = sent.call_args
        self.assertEqual(args, ("POST", "http://127.0.0.1:8000/help/requests"))
        self.assertEqual(kwargs["json"], {"subject": "s", "category": "access", "body": "b"})
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer secret-token"})

    def test_refusals_are_plain(self):
        cases = ((401, {}, "geper_session_expired"), (409, {"code": "no_administrator"}, "no_administrator"),
                 (400, {"code": "invalid_request_body"}, "request_refused"))
        for status, body, code in cases:
            with mock.patch.object(self.client._http, "request", return_value=Response(status, body)):
                with self.assertRaises(SomaError) as caught:
                    self.client.send_staff_request({"subject": "s", "category": "access", "body": "b"})
            self.assertEqual(caught.exception.code, code)


class RoleCheck:
    def __init__(self):
        self.sessions = {"admin-token": ADMIN, "nurse-token": NURSE}
        self.role_map = {"admin-token": ["Administrator"], "nurse-token": ["Orderer"]}

    def identity(self, token):
        return self.sessions.get(token)

    def roles(self, token):
        return self.role_map.get(token, [])


@unittest.skipUnless(TestClient, "fastapi and httpx are needed for the web tests")
class RouteTests(unittest.TestCase):
    def setUp(self):
        from soma.web.app import create_app
        from soma.web.deps import Settings
        from test_staff_sign_in import AdoptingGeper
        Sent.calls = []
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        settings = Settings(staff_sign_in=True, usage_log=str(Path(self.folder.name) / "usage.jsonl"),
                            public_hosts=["geper.example"])
        self.app = create_app(settings, asking_answer, client_factory=AdoptingGeper, session_check=RoleCheck())
        self.client = TestClient(self.app, base_url="https://geper.example")
        patcher = mock.patch.object(support, "SupportClient", Sent)
        patcher.start()
        self.addCleanup(patcher.stop)

    def as_(self, token):
        self.client.cookies.clear()
        self.client.cookies.set("clinical_session", token)
        return self.client.get("/api/bootstrap").json()["current"]

    def chat(self, cid, text):
        response = self.client.post(f"/api/conversations/{cid}/messages", json={"text": text}, headers=HEADERS)
        self.assertEqual(response.status_code, 200, response.text)
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        return next(e["message"] for e in events if e["type"] == "message")

    def test_staff_get_a_draft_and_send_it_once(self):
        cid = self.as_("nurse-token")
        message = self.chat(cid, "I need access")
        draft = next(p["data"] for p in message["parts"] if p["type"] == "admin_request_draft")
        self.assertEqual(Sent.calls, [])
        path = f"/api/conversations/{cid}/support-drafts/{draft['draft_id']}/send-request"
        sent = self.client.post(path, json={"category": "change"}, headers=HEADERS)
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertEqual((Sent.calls[0][1], Sent.calls[0][2]["category"]), ("nurse-token", "change"))
        again = self.client.post(path, json={}, headers=HEADERS)
        self.assertEqual((again.status_code, again.json()["code"]), (409, "support_draft_closed"))
        self.assertEqual(len(Sent.calls), 1)

    def test_an_administrator_gets_no_request_draft(self):
        cid = self.as_("admin-token")
        message = self.chat(cid, "I need access")
        self.assertFalse([p for p in message["parts"] if p["type"] == "admin_request_draft"])

    def test_extra_fields_are_refused(self):
        cid = self.as_("nurse-token")
        message = self.chat(cid, "I need access")
        draft = next(p["data"] for p in message["parts"] if p["type"] == "admin_request_draft")
        bad = self.client.post(f"/api/conversations/{cid}/support-drafts/{draft['draft_id']}/send-request",
                               json={"org_id": "x"}, headers=HEADERS)
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(Sent.calls, [])


if __name__ == "__main__":
    unittest.main()
