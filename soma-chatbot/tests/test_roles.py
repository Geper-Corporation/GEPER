"""Soma fitted to each staff member's GEPER roles (soma/roles.py). Synthetic data only.

Needs fastapi and httpx for the route tests.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

from soma import roles  # noqa: E402
from soma.web import staff_sign_in  # noqa: E402

HEADERS = {"X-SOMA": "1"}

# The capabilities GEPER grants each role (clinical/data_access.py, STAFF_CAPABILITIES), as far as Soma uses them.
INTERPRETER = ["analysis.read", "analysis.request", "knowledge.search", "order.read", "patient.read", "report.document.read",
               "report.list", "report.read", "sample.read"]
LAB_TECHNICIAN = ["analysis.read", "analysis.request", "knowledge.search", "order.read", "sample.qc", "sample.read",
                  "sample.receive"]
ORDERER = ["knowledge.search", "order.cancel", "order.create", "order.read", "patient.read", "report.corrected_notice.read",
           "report.read", "sample.read"]
ADMINISTRATOR = ["data_request.inbox", "knowledge.search", "knowledge.upload", "system.update_status.read", "user.roles.manage"]


class ProfileTests(unittest.TestCase):
    def test_interpreter_gets_the_case(self):
        profile = roles.profile(["Interpreter"], INTERPRETER)
        self.assertEqual(profile["features"]["hidden"], [])
        ids = [s["id"] for s in profile["starters"]]
        self.assertEqual(ids[0], "role-compare")
        self.assertIn("role-acmg", ids)
        self.assertIn("Interpreter", profile["greeting"]["text"])

    def test_lab_technician_has_no_case(self):
        profile = roles.profile(["Lab technician"], LAB_TECHNICIAN)
        self.assertEqual(profile["features"]["hidden"], ["compare", "geper", "reports"])
        ids = [s["id"] for s in profile["starters"]]
        self.assertNotIn("role-compare", ids)
        self.assertEqual(ids, ["role-qc", "role-reject"])

    def test_orderer_chooses_patients_but_does_not_compare(self):
        profile = roles.profile(["Orderer"], ORDERER)
        self.assertEqual(profile["features"]["allowed"], ["geper"])
        self.assertEqual(profile["features"]["hidden"], ["compare", "reports"])
        self.assertIn("role-consent", [s["id"] for s in profile["starters"]])

    def test_several_roles_are_merged_without_repeats(self):
        profile = roles.profile(["Approver", "Interpreter"], INTERPRETER + ["report.approve"])
        ids = [s["id"] for s in profile["starters"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(profile["roles"], ["Interpreter", "Approver"])
        self.assertLessEqual(len(ids), roles.MAX_STARTERS)

    def test_no_role(self):
        profile = roles.profile([], [])
        self.assertEqual(profile["starters"], [])
        self.assertIn("Administrator", profile["greeting"]["text"])

    def test_unknown_capabilities_hide_nothing(self):
        profile = roles.profile(["Lab technician"], None)
        self.assertEqual(profile["features"]["hidden"], [])
        self.assertIsNone(profile["capabilities"])

    def test_prompt_note_names_roles_only(self):
        note = roles.prompt_note(["Lab technician"], LAB_TECHNICIAN)
        self.assertIn("Lab technician", note)
        self.assertIn("do not offer to compare", note)
        self.assertNotIn("do not offer", roles.prompt_note(["Interpreter"], INTERPRETER))

    def test_turn_note_is_scoped(self):
        self.assertEqual(roles.current_note(), "")
        with roles.turn("NOTE"):
            self.assertEqual(roles.current_note(), "NOTE")
        self.assertEqual(roles.current_note(), "")

    def test_require(self):
        roles.require(None, "compare")
        roles.require(INTERPRETER, "compare")
        with self.assertRaises(Exception) as caught:
            roles.require(LAB_TECHNICIAN, "compare")
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.code, "role_not_permitted")


class AccessCheckTests(unittest.TestCase):
    def response(self, status, body):
        response = mock.Mock(status_code=status)
        response.json.return_value = body
        return response

    def test_reads_roles_and_capabilities(self):
        check = staff_sign_in.GeperSessionCheck("https://geper.example")
        body = {"user_id": "u", "org_id": "o", "roles": ["Orderer"], "capabilities": ORDERER}
        with mock.patch.object(check._http, "get", return_value=self.response(200, body)) as get:
            self.assertEqual(check.access("t"), {"roles": ["Orderer"], "capabilities": ORDERER})
            self.assertEqual(check.roles("t"), ["Orderer"])
        self.assertEqual(get.call_args.args[0], "https://geper.example/auth/me/roles")

    def test_odd_answers(self):
        check = staff_sign_in.GeperSessionCheck("https://geper.example")
        with mock.patch.object(check._http, "get", return_value=self.response(200, {"roles": ["Orderer"]})):
            self.assertEqual(check.access("t"), {"roles": ["Orderer"], "capabilities": None})
        for answer in (self.response(403, {}), self.response(200, {"roles": "Orderer"}), self.response(200, [])):
            with mock.patch.object(check._http, "get", return_value=answer):
                self.assertIsNone(check.access("t"))
                self.assertEqual(check.roles("t"), [])
        self.assertIsNone(check.access(""))


IDENTITY = {"user_id": "33333333-3333-3333-3333-333333333333", "org_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}


class RoleCheck:
    """GEPER's /auth/me and /auth/me/roles for three synthetic staff members."""

    people = {
        "interpreter-token": (["Interpreter"], INTERPRETER),
        "lab-token": (["Lab technician"], LAB_TECHNICIAN),
        "orderer-token": (["Orderer"], ORDERER),
    }

    def identity(self, token):
        return IDENTITY if token in self.people else None

    def access(self, token):
        roles_, caps = self.people.get(token, ([], []))
        return {"roles": roles_, "capabilities": caps}

    def roles(self, token):
        return self.access(token)["roles"]


@unittest.skipUnless(TestClient, "fastapi and httpx are needed for the web tests")
class RoleRouteTests(unittest.TestCase):
    def setUp(self):
        from test_staff_sign_in import AdoptingGeper
        from soma.web.app import create_app
        from soma.web.deps import Settings
        self.seen = []

        def answer(question, history, follow_up=False, on_event=None, cancel=None, **_):
            self.seen.append(roles.current_note())
            return "ok", False

        settings = Settings(staff_sign_in=True, public_hosts=["geper.example"])
        self.app = create_app(settings, answer, client_factory=AdoptingGeper, session_check=RoleCheck())
        self.client = TestClient(self.app, base_url="https://geper.example")

    def as_(self, token):
        self.client.cookies.clear()
        self.client.cookies.set("clinical_session", token)

    def test_bootstrap_carries_the_profile(self):
        self.as_("lab-token")
        access = self.client.get("/api/bootstrap").json()["access"]
        self.assertEqual(access["roles"], ["Lab technician"])
        self.assertIn("compare", access["features"]["hidden"])
        self.as_("interpreter-token")
        access = self.client.get("/api/bootstrap").json()["access"]
        self.assertEqual(access["features"]["hidden"], [])

    def test_case_routes_refuse_roles_without_them(self):
        self.as_("lab-token")
        cid = self.client.post("/api/conversations", json={}, headers=HEADERS).json()["conversation"]["id"]
        for method, path in (("POST", f"/api/conversations/{cid}/compare"), ("GET", "/api/geper/patients?q=x"),
                             ("POST", f"/api/conversations/{cid}/patient"), ("GET", f"/api/conversations/{cid}/report")):
            response = self.client.request(method, path, json={"patient_id": "x"}, headers=HEADERS)
            self.assertEqual(response.status_code, 403, path)
            self.assertEqual(response.json()["code"], "role_not_permitted")
        self.as_("orderer-token")
        self.assertEqual(self.client.get("/api/geper/patients?q=x").status_code, 200)
        cid = self.client.post("/api/conversations", json={}, headers=HEADERS).json()["conversation"]["id"]
        self.assertEqual(self.client.post(f"/api/conversations/{cid}/compare", json={}, headers=HEADERS).status_code, 403)

    def test_the_model_is_told_the_roles(self):
        self.as_("lab-token")
        cid = self.client.post("/api/conversations", json={}, headers=HEADERS).json()["conversation"]["id"]
        with self.client.stream("POST", f"/api/conversations/{cid}/messages", json={"text": "hello"},
                                headers=HEADERS) as response:
            "".join(response.iter_text())
        self.assertEqual(len(self.seen), 1)
        self.assertIn("Lab technician", self.seen[0])


class PersonalSomaTests(unittest.TestCase):
    @unittest.skipUnless(TestClient, "fastapi and httpx are needed for the web tests")
    def test_no_profile_outside_hospital_mode(self):
        from test_web import answer
        from test_staff_sign_in import AdoptingGeper
        from soma.web.app import create_app
        from soma.web.deps import Settings
        app = create_app(Settings(), answer, client_factory=AdoptingGeper)
        client = TestClient(app, base_url="http://127.0.0.1")
        self.assertIsNone(client.get("/api/bootstrap").json()["access"])


if __name__ == "__main__":
    unittest.main()
