"""The three Soma sign-in gaps left after PR 123. Synthetic data only; no network, model or GEPER needed.

1. A new sign-in never signs out somebody who is still using SOMA: SOMA says it is full instead.
2. In hospital mode only a GEPER Administrator can change the shared model.
3. All uploaded VCFs together have a server-wide cap on the variants held in memory.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

from fake_ollama import FakeOllama  # noqa: E402
from soma.llm import OllamaChat  # noqa: E402
from test_staff_sign_in import ALICE, HEADERS, AdoptingGeper, FakeCheck  # noqa: E402
from test_web import VCF, FakeGeper, answer  # noqa: E402

ONE_VARIANT_VCF = ("##fileformat=VCFv4.2\n##reference=GRCh38\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
                   "chr2\t200\t.\tC\tT\t.\t.\t.\n")


class FakeSession:
    def __init__(self):
        self.conversations = {}
        self.client = AdoptingGeper("x")


class StoreTests(unittest.TestCase):
    def store(self, limit=2):
        from soma.web.deps import WorkspaceStore
        return WorkspaceStore(FakeSession, idle_seconds=60, absolute_seconds=3600, limit=limit)

    def test_a_full_store_refuses_the_newcomer_and_keeps_everyone_signed_in(self):
        from soma.web.deps import SomaFull
        store = self.store()
        store.create("alice")
        store.create("bob")
        with self.assertRaises(SomaFull) as caught:
            store.create("carol")
        self.assertEqual(caught.exception.code, "soma_full")
        self.assertEqual(caught.exception.status, 503)
        self.assertIsNotNone(store.get("alice"))
        self.assertIsNotNone(store.get("bob"))
        self.assertIsNone(store.get("carol"))

    def test_an_expired_session_makes_room(self):
        store = self.store()
        _, alice = store.create("alice")
        store.create("bob")
        alice.seen -= 120   # idle past its 60 s
        store.create("carol")
        self.assertIsNone(store.get("alice"))
        self.assertIsNotNone(store.get("bob"))
        self.assertIsNotNone(store.get("carol"))


@unittest.skipUnless(TestClient, "fastapi and httpx are needed for the web tests")
class StaffNotPushedOutTests(unittest.TestCase):
    def test_a_second_staff_member_is_told_soma_is_full(self):
        from soma.web.app import create_app
        from soma.web.deps import Settings
        settings = Settings(staff_sign_in=True, public_hosts=["geper.example"], max_workspaces=1)
        app = create_app(settings, answer, client_factory=AdoptingGeper, session_check=FakeCheck())
        client = TestClient(app, base_url="https://geper.example")
        client.cookies.set("clinical_session", "alice-token")
        made = client.post("/api/conversations", json={"title": "Alice only"}, headers=HEADERS)
        self.assertEqual(made.status_code, 200, made.text)

        client.cookies.clear()
        client.cookies.set("clinical_session", "bob-token")
        refused = client.get("/api/bootstrap")
        self.assertEqual(refused.status_code, 503, refused.text)
        self.assertEqual(refused.json()["code"], "soma_full")

        client.cookies.clear()
        client.cookies.set("clinical_session", "alice-token")
        titles = [c["title"] for c in client.get("/api/conversations").json()["conversations"]]
        self.assertIn("Alice only", titles)
        self.assertEqual(app.state.store.get("alice-token").session.account, ALICE["user_id"])

    def test_settings_read_the_session_limit(self):
        import os
        from unittest import mock
        from soma.web.deps import Settings
        with mock.patch.dict(os.environ, {"SOMA_WEB_MAX_SESSIONS": "25", "SOMA_WEB_MAX_HELD_VARIANTS": "500000",
                                          "SOMA_REQUIRE_GEPER_SESSION": "0"}):
            settings = Settings.from_env()
        self.assertEqual(settings.max_workspaces, 25)
        self.assertEqual(settings.max_held_variants, 500000)


class RoleCheck(FakeCheck):
    """GEPER's GET /auth/me/roles as well as GET /auth/me."""

    def __init__(self):
        super().__init__()
        self.role_map = {"alice-token": ["Interpreter"], "bob-token": ["Administrator", "Auditor"]}

    def roles(self, token):
        return self.role_map.get(token, [])


@unittest.skipUnless(TestClient, "fastapi and httpx are needed for the web tests")
class ModelChoiceNeedsAdministratorTests(unittest.TestCase):
    def setUp(self):
        from soma.web.app import create_app
        from soma.web.deps import Settings
        self.ollama = FakeOllama()
        self.addCleanup(self.ollama.close)
        self.llm = OllamaChat(self.ollama.url, "test-model:latest")
        settings = Settings(staff_sign_in=True, public_hosts=["geper.example"])
        self.app = create_app(settings, answer, llm=self.llm, client_factory=AdoptingGeper, session_check=RoleCheck())
        self.client = TestClient(self.app, base_url="https://geper.example")

    def choose(self, token, model):
        self.client.cookies.clear()
        self.client.cookies.set("clinical_session", token)
        return self.client.put("/api/system/model", json={"model": model}, headers=HEADERS)

    def test_staff_who_are_not_administrators_cannot_change_the_model(self):
        before = self.llm.model
        refused = self.choose("alice-token", "test-model:latest")
        self.assertEqual(refused.status_code, 403, refused.text)
        self.assertEqual(refused.json()["code"], "administrator_required")
        self.assertEqual(self.llm.model, before)

    def test_an_administrator_can(self):
        chosen = self.choose("bob-token", "test-model:latest")
        self.assertEqual(chosen.status_code, 200, chosen.text)
        self.assertEqual(chosen.json()["model"], "test-model:latest")

    def test_roles_come_fresh_from_geper(self):
        from unittest import mock
        from soma.web.staff_sign_in import GeperSessionCheck
        check = GeperSessionCheck("http://127.0.0.1:9")
        response = mock.Mock(status_code=200)
        response.json.return_value = {"user_id": ALICE["user_id"], "org_id": ALICE["org_id"], "roles": ["Administrator"],
                                      "capabilities": []}
        with mock.patch.object(check._http, "get", return_value=response) as get:
            self.assertEqual(check.roles("tok"), ["Administrator"])
            self.assertEqual(check.roles("tok"), ["Administrator"])
        self.assertEqual(get.call_count, 2)
        self.assertTrue(get.call_args.args[0].endswith("/auth/me/roles"))
        refused = mock.Mock(status_code=401)
        with mock.patch.object(check._http, "get", return_value=refused):
            self.assertEqual(check.roles("tok"), [])
        self.assertEqual(check.roles(""), [])


@unittest.skipUnless(TestClient, "fastapi and httpx are needed for the web tests")
class HeldVariantsCapTests(unittest.TestCase):
    def setUp(self):
        from soma.web.app import create_app
        from soma.web.deps import Settings
        # VCF has two variants; the server holds at most three across everyone.
        self.app = create_app(Settings(max_held_variants=3), answer, client_factory=FakeGeper)

    def person(self):
        client = TestClient(self.app, base_url="http://127.0.0.1:8765")
        cid = client.get("/api/bootstrap").json()["current"]
        return client, cid

    @staticmethod
    def upload(client, cid, body=VCF):
        return client.post(f"/api/conversations/{cid}/file", content=body.encode(),
                           headers={**HEADERS, "X-File-Name": "sample.vcf", "Content-Type": "application/octet-stream"})

    def test_the_total_across_people_is_capped(self):
        first, first_cid = self.person()
        self.assertEqual(self.upload(first, first_cid).status_code, 200)
        second, second_cid = self.person()
        refused = self.upload(second, second_cid)
        self.assertEqual(refused.status_code, 507, refused.text)
        self.assertEqual(refused.json()["code"], "upload_memory_full")
        # The refused file was not kept.
        context = second.get(f"/api/conversations/{second_cid}").json()["conversation"]["context"]
        self.assertIsNone(context["file"])
        self.assertEqual(self.upload(second, second_cid, ONE_VARIANT_VCF).status_code, 200)
        self.assertEqual(self.app.state.store.held_variants(), 3)

    def test_replacing_a_file_counts_only_the_new_one(self):
        client, cid = self.person()
        self.assertEqual(self.upload(client, cid).status_code, 200)
        self.assertEqual(self.upload(client, cid).status_code, 200)
        self.assertEqual(self.app.state.store.held_variants(), 2)

    def test_closing_a_file_frees_its_room(self):
        client, cid = self.person()
        self.assertEqual(self.upload(client, cid).status_code, 200)
        other = client.post("/api/conversations", json={"title": "b"}, headers=HEADERS).json()["conversation"]["id"]
        self.assertEqual(self.upload(client, other).status_code, 507)
        client.delete(f"/api/conversations/{cid}", headers=HEADERS)
        self.assertEqual(self.upload(client, other).status_code, 200)


if __name__ == "__main__":
    unittest.main()
