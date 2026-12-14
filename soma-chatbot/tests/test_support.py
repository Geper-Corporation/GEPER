"""First-line help for hospital Administrators, and the support-ticket draft. Synthetic data only.

Soma's model only makes a draft; the Administrator raises it. These tests pin that,
the patient-data scrub, the help notes, and the one GEPER call. The route tests need
fastapi and httpx.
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

from soma import Busy, SomaError, support  # noqa: E402
from soma.session import ChatSession  # noqa: E402

HEADERS = {"X-SOMA": "1"}
ADMIN = {"user_id": "11111111-1111-1111-1111-111111111111", "org_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}
NURSE = {"user_id": "22222222-2222-2222-2222-222222222222", "org_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}

ASK = {"subject": "Reports page will not open for Patient Ravi Kumar",
       "category": "reports", "priority": "high",
       "problem": "MRN AB12345 (DOB 12/03/1980) shows an error on the report screen since 2026-12-10. "
                  "Call Mrs. Sunita Devi on 98765 43210.",
       "tried": "Signed out and in again as the help note said."}


class Raised:
    """Stands in for support.SupportClient and records each GEPER call."""

    calls = []

    def __init__(self, base_url, token):
        self.base_url, self.token = base_url, token

    def raise_ticket(self, ticket):
        Raised.calls.append((self.base_url, self.token, dict(ticket)))
        return {"ticket_id": "t-1", "reference": "GS-000001", "status": "open"}

    def roles(self):
        return []


class FakeClient:
    base_url = "http://127.0.0.1:1"
    logged_in = True

    def session_token(self):
        return "own-token"


def drafting_answer(question, history, follow_up, on_event=None, cancel=None):
    """A model turn that calls the draft tool, the way the real model does."""
    if question.startswith("help"):
        return support.search_geper_help(question) + " [H1] [H9]", False
    reply = support.draft_support_ticket(dict(ASK))
    return f"I drafted it. {reply}", False


class RedactionTests(unittest.TestCase):
    def check(self, text, gone, kept=()):
        cleaned, count = support.redact(text)
        for piece in gone:
            self.assertNotIn(piece, cleaned, cleaned)
        for piece in kept:
            self.assertIn(piece, cleaned, cleaned)
        return cleaned, count

    def test_names_mrns_and_dates_of_birth_go(self):
        _, count = self.check(
            "Patient Ravi Kumar, MRN AB12345, DOB 12/03/1980 cannot see the report",
            ["Ravi", "Kumar", "AB12345", "1980"], ["cannot see the report"])
        self.assertEqual(count, 3)
        self.check("the patient's name is Anil Sharma and UHID: 445566", ["Anil", "Sharma", "445566"])
        self.check("Born on 3 March 1975; date of birth 1975-03-03", ["1975", "March"])
        self.check("for Mrs. Sunita Devi and Shri Mohan Lal", ["Sunita", "Devi", "Mohan"])

    def test_numbers_ids_and_other_dates_go(self):
        self.check("phone +91 98765 43210, Aadhaar 1234 5678 9012", ["98765", "43210", "5678"])
        self.check("report e0b6d6a8-1234-4abc-8def-0123456789ab", ["e0b6d6a8"])
        self.check("since 5 Dec 2026 and 10/12/2026", ["Dec 2026", "10/12/2026"])

    def test_ordinary_text_stays(self):
        text = "Patient Portal login fails for staff user priya@hospital.in since this morning, version 1.2.3"
        cleaned, count = support.redact(text)
        self.assertEqual((cleaned, count), (text, 0))


class HelpNoteTests(unittest.TestCase):
    def setUp(self):
        self.drafts = support.load_help(include_drafts=True)

    def test_every_note_has_a_status_and_no_patient_data(self):
        self.assertGreaterEqual(len({p["file"] for p in self.drafts}), 10)
        for passage in self.drafts:
            self.assertIn(passage["status"], ("draft",) + support.APPROVED, passage["file"])
            self.assertEqual(support.redact(passage["text"])[1], 0, passage["text"])

    def test_only_approved_notes_reach_a_hospital(self):
        approved = support.load_help(include_drafts=False)
        self.assertTrue(all(p["status"] in support.APPROVED for p in approved))
        self.assertFalse(support.drafts_allowed({}))
        self.assertTrue(support.drafts_allowed({support.DRAFTS_ENV: "on"}))

    def test_search_finds_the_right_note(self):
        found = support.find_help("a staff member is locked out after a wrong password", self.drafts)
        self.assertIn("Locked out", found[0]["heading"])
        self.assertIn("support@geper.in", " ".join(p["text"] for p in support.find_help("support email phone", self.drafts)))
        self.assertEqual(support.find_help("the and of", self.drafts), [])

    def test_tool_numbers_passages_and_says_when_they_are_drafts(self):
        # The shipped notes are approved; mark copies as drafts to check the warning.
        as_drafts = [dict(p, status="draft") for p in self.drafts]
        with support.turn(False):
            text = support.search_geper_help("locked out password", as_drafts)
            numbered = support.turn_help()
        self.assertIn("[H1]", text)
        self.assertIn("DRAFTS", text)
        with support.turn(False):
            approved_text = support.search_geper_help("locked out password", support.load_help(include_drafts=False))
        self.assertIn("[H1]", approved_text)
        self.assertNotIn("DRAFTS", approved_text)
        self.assertIn("H1", numbered)
        self.assertEqual(support.validate_help_citations("Unlock it [H1] [H7].", numbered).split("\n")[0],
                         "Unlock it [H1].")

    def test_nothing_found_offers_a_ticket(self):
        self.assertIn("support ticket", support.search_geper_help("zzzz qqqq"))


class DraftToolTests(unittest.TestCase):
    def test_outside_the_web_page_there_is_no_draft(self):
        self.assertEqual(support.draft_support_ticket(dict(ASK)), support.NOT_AVAILABLE)

    def test_only_an_administrator_gets_a_draft(self):
        with support.turn(False) as state:
            self.assertEqual(support.draft_support_ticket(dict(ASK)), support.NOT_ADMINISTRATOR_TOOL)
        self.assertEqual(state["drafts"], [])

    def test_the_role_is_asked_once_and_only_when_needed(self):
        asked = []
        with support.turn(lambda: asked.append(1) or True):
            support.search_geper_help("locked out")
            self.assertEqual(asked, [])
            support.draft_support_ticket(dict(ASK))
            support.draft_support_ticket(dict(ASK))
        self.assertEqual(asked, [1])
        with support.turn(lambda: 1 / 0) as state:   # GEPER could not say: not an Administrator
            self.assertEqual(support.draft_support_ticket(dict(ASK)), support.NOT_ADMINISTRATOR_TOOL)
        self.assertEqual(state["drafts"], [])

    def test_the_draft_is_scrubbed_and_not_sent(self):
        with support.turn(True) as state:
            reply = support.draft_support_ticket(dict(ASK))
        self.assertIn("NOT been sent", reply)
        draft = state["drafts"][0]
        self.assertEqual(draft["status"], support.WAITING)
        self.assertEqual((draft["category"], draft["priority"]), ("reports", "high"))
        text = draft["subject"] + draft["description"]
        for piece in ("Ravi", "Kumar", "AB12345", "1980", "2026-12-10", "Sunita", "98765"):
            self.assertNotIn(piece, text)
        self.assertIn("Signed out and in again", draft["description"])
        self.assertGreaterEqual(draft["removed"], 6)

    def test_bad_values_fall_back_and_empty_fields_refuse(self):
        with support.turn(True) as state:
            support.draft_support_ticket({**ASK, "category": "billing", "priority": "now"})
            self.assertEqual((state["drafts"][0]["category"], state["drafts"][0]["priority"]), ("other", "normal"))
            self.assertIn("No draft", support.draft_support_ticket({**ASK, "problem": " "}))


class SessionTests(unittest.TestCase):
    def setUp(self):
        Raised.calls = []
        self.session = ChatSession(FakeClient(), drafting_answer)
        self.conversation = self.session.current

    def draft(self):
        with support.turn(True):
            message = self.session.chat(self.conversation, "It still fails")
        parts = [p for p in message["parts"] if p["type"] == "support_ticket_draft"]
        self.assertEqual(len(parts), 1)
        return parts[0]["data"]

    def test_the_draft_is_shown_and_nothing_is_raised(self):
        draft = self.draft()
        self.assertEqual(draft["status"], support.WAITING)
        self.assertEqual(Raised.calls, [])

    def test_raise_sends_once_with_the_admins_own_session(self):
        draft = self.draft()
        self.session.raise_support_draft(self.conversation, draft["draft_id"], "admin-token",
                                         {"subject": "Report screen error for Mr. Ravi Kumar"},
                                         client_factory=Raised)
        self.assertEqual(len(Raised.calls), 1)
        base_url, token, ticket = Raised.calls[0]
        self.assertEqual((base_url, token), ("http://127.0.0.1:1", "admin-token"))
        self.assertNotIn("Ravi", ticket["subject"])   # the Administrator's own edit is scrubbed too
        self.assertEqual((draft["status"], draft["reference"]), (support.RAISED, "GS-000001"))
        self.assertIn("GS-000001", json.dumps(self.conversation.messages[-1]))
        with self.assertRaises(Busy):
            self.session.raise_support_draft(self.conversation, draft["draft_id"], "admin-token", client_factory=Raised)
        self.assertEqual(len(Raised.calls), 1)

    def test_discard_and_replace(self):
        first = self.draft()
        second = self.draft()
        self.assertEqual(first["status"], support.REPLACED)
        with self.assertRaises(Busy):
            self.session.raise_support_draft(self.conversation, first["draft_id"], "t", client_factory=Raised)
        self.session.discard_support_draft(self.conversation, second["draft_id"])
        self.assertEqual(second["status"], support.DISCARDED)
        with self.assertRaises(Busy):
            self.session.raise_support_draft(self.conversation, second["draft_id"], "t", client_factory=Raised)
        with self.assertRaises(SomaError):
            self.session.discard_support_draft(self.conversation, "nope")
        self.assertEqual(Raised.calls, [])

    def test_an_edit_cannot_empty_or_misfile_the_ticket(self):
        draft = self.draft()
        for change in ({"subject": "  "}, {"description": ""}, {"category": "billing"}, {"priority": "now"}):
            with self.assertRaises(SomaError):
                self.session.raise_support_draft(self.conversation, draft["draft_id"], "t", change,
                                                 client_factory=Raised)
        self.assertEqual((Raised.calls, draft["status"]), ([], support.WAITING))


class Response:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class ClientTests(unittest.TestCase):
    def client(self, response):
        client = support.SupportClient("http://127.0.0.1:8000", "secret-token")
        client._http = mock.Mock()
        client._http.request.return_value = response
        return client

    def test_raise_posts_the_four_fields_with_the_bearer_session(self):
        client = self.client(Response(201, {"ticket_id": "t-9", "reference": "GS-000009", "status": "open"}))
        result = client.raise_ticket({"subject": "s", "category": "other", "priority": "normal",
                                      "description": "d", "removed": 0})
        self.assertEqual(result, {"ticket_id": "t-9", "reference": "GS-000009", "status": "open"})
        (method, url), kwargs = client._http.request.call_args
        self.assertEqual((method, url), ("POST", "http://127.0.0.1:8000/admin/support/tickets"))
        self.assertEqual(kwargs["json"], {"subject": "s", "category": "other", "priority": "normal", "description": "d"})
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer secret-token"})
        self.assertNotIn("secret-token", repr(client))

    def test_refusals_are_plain(self):
        with self.assertRaises(SomaError) as caught:
            self.client(Response(403)).raise_ticket({"subject": "s", "category": "other", "priority": "normal",
                                                     "description": "d"})
        self.assertEqual(caught.exception.code, "administrator_required")
        with self.assertRaises(SomaError) as caught:
            self.client(Response(400, {"detail": "A subject of 1 to 200 characters is required."})).raise_ticket(
                {"subject": "s", "category": "other", "priority": "normal", "description": "d"})
        self.assertIn("subject", str(caught.exception))

    def test_an_installation_with_tickets_off_is_told_plainly(self):
        with self.assertRaises(SomaError) as caught:
            self.client(Response(409, {"detail": "Tickets are turned off on this installation.", "code": "support_tickets_off"})).raise_ticket(
                {"subject": "s", "category": "other", "priority": "normal", "description": "d"})
        self.assertEqual(caught.exception.code, "support_tickets_off")
        self.assertIn("email", str(caught.exception))

    def test_a_remote_geper_must_use_https(self):
        with self.assertRaises(SomaError):
            support.SupportClient("http://geper.example", "t")


class AgentTests(unittest.TestCase):
    def test_tools_are_offered_in_hospital_mode_and_the_rules_are_in_the_prompt(self):
        import os
        import soma_agent
        with mock.patch.dict(os.environ, {"SOMA_LOCAL_ONLY": "1"}):
            names = soma_agent.active_tools().names()
        self.assertIn("search_geper_help", names)
        self.assertIn("draft_support_ticket", names)
        self.assertIn("GEPER SUPPORT RULES", soma_agent.SYSTEM_PROMPT)
        self.assertIn("Never say a ticket was raised", soma_agent.SYSTEM_PROMPT)


class RoleCheck:
    """GEPER's /auth/me and /auth/me/roles, for staff sign-in mode."""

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
        Raised.calls = []
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.check = RoleCheck()
        settings = Settings(staff_sign_in=True, usage_log=str(Path(self.folder.name) / "usage.jsonl"),
                            public_hosts=["geper.example"])
        self.app = create_app(settings, drafting_answer, client_factory=AdoptingGeper, session_check=self.check)
        self.client = TestClient(self.app, base_url="https://geper.example")
        patcher = mock.patch.object(support, "SupportClient", Raised)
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

    def test_administrator_gets_a_draft_and_raises_it_once(self):
        cid = self.as_("admin-token")
        message = self.chat(cid, "It still fails")
        draft = next(p["data"] for p in message["parts"] if p["type"] == "support_ticket_draft")
        self.assertEqual(Raised.calls, [])   # the answer itself raises nothing
        path = f"/api/conversations/{cid}/support-drafts/{draft['draft_id']}/raise"
        raised = self.client.post(path, json={"priority": "urgent"}, headers=HEADERS)
        self.assertEqual(raised.status_code, 200, raised.text)
        self.assertEqual(len(Raised.calls), 1)
        self.assertEqual(Raised.calls[0][1], "admin-token")
        self.assertEqual(Raised.calls[0][2]["priority"], "urgent")
        again = self.client.post(path, json={}, headers=HEADERS)
        self.assertEqual((again.status_code, again.json()["code"]), (409, "support_draft_closed"))
        self.assertEqual(len(Raised.calls), 1)

    def test_other_staff_get_no_draft_and_cannot_raise(self):
        cid = self.as_("nurse-token")
        message = self.chat(cid, "It still fails")
        self.assertFalse([p for p in message["parts"] if p["type"] == "support_ticket_draft"])
        self.assertIn("Only a hospital Administrator", message["parts"][0]["text"])
        refused = self.client.post(f"/api/conversations/{cid}/support-drafts/abc/raise", json={}, headers=HEADERS)
        self.assertEqual((refused.status_code, refused.json()["code"]), (403, "administrator_required"))

    def test_a_role_taken_away_stops_the_raise(self):
        cid = self.as_("admin-token")
        message = self.chat(cid, "It still fails")
        draft = next(p["data"] for p in message["parts"] if p["type"] == "support_ticket_draft")
        self.check.role_map["admin-token"] = []
        refused = self.client.post(f"/api/conversations/{cid}/support-drafts/{draft['draft_id']}/raise",
                                   json={}, headers=HEADERS)
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(Raised.calls, [])

    def test_discard(self):
        cid = self.as_("admin-token")
        message = self.chat(cid, "It still fails")
        draft = next(p["data"] for p in message["parts"] if p["type"] == "support_ticket_draft")
        done = self.client.post(f"/api/conversations/{cid}/support-drafts/{draft['draft_id']}/discard",
                                headers=HEADERS)
        self.assertEqual(done.status_code, 200, done.text)
        parts = [p for m in done.json()["conversation"]["messages"] for p in m["parts"]
                 if p["type"] == "support_ticket_draft"]
        self.assertEqual(parts[0]["data"]["status"], "discarded")
        self.assertEqual(Raised.calls, [])


if __name__ == "__main__":
    unittest.main()
