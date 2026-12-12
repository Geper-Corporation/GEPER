"""Staff sign-in mode: Soma uses the staff app's GEPER session. Synthetic data only.

Needs fastapi and httpx for the route tests.
"""
import json
import os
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

from soma.backend import GeperClient  # noqa: E402
from soma.web import staff_sign_in  # noqa: E402

HEADERS = {"X-SOMA": "1"}
ALICE = {"user_id": "11111111-1111-1111-1111-111111111111", "org_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}
BOB = {"user_id": "22222222-2222-2222-2222-222222222222", "org_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"}


class FakeCheck:
    """Stands in for GEPER's GET /auth/me."""

    def __init__(self):
        self.sessions = {"alice-token": ALICE, "bob-token": BOB}
        self.asked = []

    def identity(self, token):
        self.asked.append(token)
        return self.sessions.get(token)


@unittest.skipUnless(TestClient, "fastapi is needed to load the web settings")
class SettingsTests(unittest.TestCase):
    def test_on_by_default_in_hospital_mode(self):
        from soma.web.deps import Settings
        with mock.patch.dict(os.environ, {"SOMA_LOCAL_ONLY": "1", "SOMA_REQUIRE_GEPER_SESSION": ""}):
            self.assertTrue(Settings.from_env().staff_sign_in)
        with mock.patch.dict(os.environ, {"SOMA_LOCAL_ONLY": "", "SOMA_REQUIRE_GEPER_SESSION": ""}):
            self.assertFalse(Settings.from_env().staff_sign_in)
        with mock.patch.dict(os.environ, {"SOMA_LOCAL_ONLY": "1", "SOMA_REQUIRE_GEPER_SESSION": "0"}):
            self.assertFalse(Settings.from_env().staff_sign_in)

    def test_bad_value_refused(self):
        with mock.patch.dict(os.environ, {"SOMA_REQUIRE_GEPER_SESSION": "yes"}):
            with self.assertRaises(SystemExit):
                staff_sign_in.required_from_env()


class CookieTests(unittest.TestCase):
    def test_reads_only_the_staff_cookie(self):
        self.assertEqual(staff_sign_in.staff_cookie({"cookie": "soma_session=x; clinical_session=abc"}), "abc")
        self.assertEqual(staff_sign_in.staff_cookie({"cookie": "patient_session=abc"}), "")
        self.assertEqual(staff_sign_in.staff_cookie({}), "")


class SessionCheckTests(unittest.TestCase):
    def response(self, status, body):
        response = mock.Mock(status_code=status)
        response.json.return_value = body
        return response

    def test_live_session_and_cache(self):
        check = staff_sign_in.GeperSessionCheck("https://geper.example")
        with mock.patch.object(check._http, "get", return_value=self.response(200, ALICE)) as get:
            self.assertEqual(check.identity("t"), ALICE)
            self.assertEqual(check.identity("t"), ALICE)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.kwargs["headers"], {"Authorization": "Bearer t"})
        self.assertEqual(get.call_args.args[0], "https://geper.example/auth/me")

    def test_ended_or_odd_answers_are_refused(self):
        check = staff_sign_in.GeperSessionCheck("https://geper.example")
        for answer in (self.response(401, {}), self.response(200, {"user_id": "x", "org_id": "y"}),
                       self.response(200, {})):
            with mock.patch.object(check._http, "get", return_value=answer):
                self.assertIsNone(check.identity("t"))
        self.assertIsNone(check.identity(""))


class AdoptedClientTests(unittest.TestCase):
    def test_soma_never_ends_the_staff_session(self):
        client = GeperClient("https://geper.example")
        client.adopt("alice-token")
        self.assertTrue(client.logged_in)
        with mock.patch.object(client._http, "request") as request:
            self.assertFalse(client.logout())
        request.assert_not_called()
        self.assertFalse(client.logged_in)


class UsageLogTests(unittest.TestCase):
    def test_one_line_per_request_without_query(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "logs", "usage.jsonl")
            log = staff_sign_in.UsageLog(path)
            log.write(ALICE, "POST", "/api/conversations/c1/messages", 200)
            log.write(None, "GET", "/api/bootstrap", 401)
            lines = [json.loads(x) for x in Path(path).read_text().splitlines()]
            self.assertEqual(lines[0]["user_id"], ALICE["user_id"])
            self.assertEqual(lines[0]["org_id"], ALICE["org_id"])
            self.assertEqual(lines[0]["path"], "/api/conversations/c1/messages")
            self.assertIsNone(lines[1]["user_id"])
            if os.name == "posix":
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


class AdoptingGeper:
    """A GEPER client that records the session Soma adopted."""

    base_url = "http://127.0.0.1:9"

    def __init__(self, url):
        self.token = None

    @property
    def logged_in(self):
        return self.token is not None

    def adopt(self, token):
        self.token = token

    def login(self, *args, **kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("Soma's own sign-in must not run in staff sign-in mode")

    def logout(self):
        self.token = None

    def health(self):
        return {"ok": True, "url": self.base_url, "message": ""}

    def signing_identity(self):
        return {"full_name": "Dr Test", "registration_number": "REG-1", "hospital": "Test Hospital"}

    def search_patients(self, query):
        return [], 0


@unittest.skipUnless(TestClient, "fastapi and httpx are needed for the web tests")
class StaffSignInRouteTests(unittest.TestCase):
    def setUp(self):
        from test_web import answer
        from soma.web.app import create_app
        from soma.web.deps import Settings
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.log_path = os.path.join(self.folder.name, "usage.jsonl")
        self.check = FakeCheck()
        settings = Settings(staff_sign_in=True, usage_log=self.log_path, public_hosts=["geper.example"])
        self.app = create_app(settings, answer, client_factory=AdoptingGeper, session_check=self.check)
        self.client = TestClient(self.app, base_url="https://geper.example")

    def as_(self, token):
        self.client.cookies.clear()
        if token:
            self.client.cookies.set("clinical_session", token)

    def log_lines(self):
        if not os.path.exists(self.log_path):
            return []
        return [json.loads(x) for x in Path(self.log_path).read_text().splitlines()]

    def test_no_session_no_soma(self):
        self.as_(None)
        for method, path in (("GET", "/api/bootstrap"), ("GET", "/api/voice/status"), ("POST", "/api/voice/listen"),
                             ("POST", "/api/voice/speak"), ("PUT", "/api/system/model"),
                             ("POST", "/api/conversations")):
            response = self.client.request(method, path, headers=HEADERS)
            self.assertEqual(response.status_code, 401, path)
            self.assertEqual(response.json()["code"], "geper_sign_in_required")
        self.as_("ended-token")
        self.assertEqual(self.client.get("/api/bootstrap").status_code, 401)

    def test_page_itself_loads_at_root_and_soma(self):
        self.as_(None)
        self.assertEqual(self.client.get("/soma").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_signed_in_staff_get_their_own_workspace(self):
        self.as_("alice-token")
        boot = self.client.get("/api/bootstrap")
        self.assertEqual(boot.status_code, 200, boot.text)
        self.assertNotIn("soma_session", boot.headers.get("set-cookie", ""))
        made = self.client.post("/api/conversations", json={"title": "Alice only"}, headers=HEADERS)
        self.assertEqual(made.status_code, 200, made.text)
        alice_titles = [c["title"] for c in self.client.get("/api/conversations").json()["conversations"]]
        self.assertIn("Alice only", alice_titles)

        self.as_("bob-token")
        bob_titles = [c["title"] for c in self.client.get("/api/conversations").json()["conversations"]]
        self.assertNotIn("Alice only", bob_titles)

        workspace = self.app.state.store.get("alice-token")
        self.assertEqual(workspace.session.client.token, "alice-token")
        self.assertEqual(workspace.session.account, ALICE["user_id"])

    def test_own_sign_in_is_off(self):
        self.as_("alice-token")
        for path in ("/api/geper/login", "/api/geper/logout"):
            response = self.client.post(path, json={"email": "a@example.org", "password": "pw", "totp_code": "1"},
                                        headers=HEADERS)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["code"], "sign_in_through_staff_app")

    def test_usage_is_logged_without_text(self):
        self.as_(None)
        self.client.get("/api/bootstrap")
        self.as_("alice-token")
        self.client.get("/api/geper/patients?q=Secret%20Name")
        self.client.post("/api/conversations", json={"title": "Private title"}, headers=HEADERS)
        lines = self.log_lines()
        self.assertEqual([(x["user_id"], x["status"]) for x in lines][0], (None, 401))
        self.assertEqual(lines[1]["user_id"], ALICE["user_id"])
        self.assertEqual(lines[1]["path"], "/api/geper/patients")
        self.assertEqual(lines[2]["method"], "POST")
        text = Path(self.log_path).read_text()
        self.assertNotIn("Secret", text)
        self.assertNotIn("Private title", text)
        self.assertNotIn("alice-token", text)

    def test_writes_still_need_soma_header(self):
        self.as_("alice-token")
        self.assertEqual(self.client.post("/api/conversations", json={}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
