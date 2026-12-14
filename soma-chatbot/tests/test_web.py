"""Web interface API tests. Synthetic data only; no network, model or GEPER needed.

Needs fastapi and httpx (installed by setup.ps1).
"""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

from fake_ollama import FakeOllama  # noqa: E402
from soma import Cancelled, SomaError  # noqa: E402
from soma.backend import Analysis, Withheld  # noqa: E402
from soma.llm import OllamaChat  # noqa: E402

HEADERS = {"X-SOMA": "1"}
VCF = ("##fileformat=VCFv4.2\n##reference=GRCh38\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
       "chr1\t100\t.\tA\tG\t.\t.\t.\nchr3\t300\t.\tG\tA\t.\t.\t.\n")


class FakeGeper:
    base_url = "http://127.0.0.1:9"

    def __init__(self, url):
        self.logged_in = False

    def login(self, email, password, code, org_id=None):
        if password != "pw":
            raise SomaError("Sign-in failed.", code="geper_login_failed")
        self.logged_in = True

    def logout(self):
        self.logged_in = False

    def health(self):
        return {"ok": True, "url": self.base_url, "message": ""}

    def _check(self):
        if not self.logged_in:
            raise SomaError("You are not signed in to GEPER.", code="geper_login_required")

    def patient_overview(self, patient_id):
        self._check()
        return [{"interpretation_id": "i1", "report_states": ["released"], "reviewed": True},
                {"interpretation_id": "i2", "report_states": ["draft"], "reviewed": False}]

    def find_patient_by_mrn(self, mrn):
        self._check()
        from test_soma import find_by_mrn
        return find_by_mrn(mrn)

    def patient_profile(self, patient_id):
        self._check()
        from test_soma import profile_of
        return profile_of(patient_id)

    def signing_identity(self):
        return {"full_name": "Dr Test Clinician", "registration_number": "REG-1", "hospital": "Test Hospital"}

    def search_patients(self, query):
        self._check()
        from test_soma import FakeClient
        return FakeClient().search_patients(query)

    def patient_consents(self, patient_id):
        return [{"consent_id": "c1", "scope": "diagnostic", "status": "active"}]

    def patient_orders(self, patient_id):
        return []

    def reviewed_variants(self, patient_id):
        self._check()
        analysis = Analysis("i1", "GRCh38", ["released"], variants={("1", 100, "A", "G"), ("2", 200, "C", "T")})
        return [analysis], [Withheld("i2", ["draft"], "Its report has not passed review.")]


def answer(question, history, follow_up, on_event=None, cancel=None):
    if question == "fail":
        raise SomaError("Cannot reach Ollama.", code="ollama_unreachable")
    if question == "stop":
        on_event("delta", {"text": "partial"})
        for _ in range(200):
            if cancel():
                raise Cancelled(partial="partial")
            time.sleep(0.01)
    on_event("status", {"text": "Thinking"})
    for piece in ("Hello ", "there"):
        on_event("delta", {"text": piece})
    return "Hello there", False


@unittest.skipUnless(TestClient, "fastapi and httpx are needed for the web tests")
class WebTests(unittest.TestCase):
    def setUp(self):
        from soma.web.app import create_app
        from soma.web.deps import Settings
        self.ollama = FakeOllama()
        self.addCleanup(self.ollama.close)
        self.settings = Settings(max_upload_mb=1)
        self.app = create_app(self.settings, answer, llm=OllamaChat(self.ollama.url, "test-model:latest"),
                              client_factory=FakeGeper)
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8765")
        self.boot = self.client.get("/api/bootstrap").json()
        self.cid = self.boot["current"]

    def post(self, path, **kwargs):
        return self.client.post(path, headers={**HEADERS, **kwargs.pop("headers", {})}, **kwargs)

    def chat(self, text, **extra):
        response = self.post(f"/api/conversations/{self.cid}/messages", json={"text": text, **extra})
        self.assertEqual(response.status_code, 200, response.text)
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    def sign_in(self):
        return self.post("/api/geper/login", json={"email": "a@example.org", "password": "pw", "totp_code": "000000"})

    def upload(self, body=VCF, name="sample.vcf", cid=None):
        return self.post(f"/api/conversations/{cid or self.cid}/file", content=body.encode(),
                         headers={"X-File-Name": name, "Content-Type": "application/octet-stream"})

    # --- security -----------------------------------------------------

    def test_security_headers_and_cookie(self):
        response = self.client.get("/api/status")
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        fresh = TestClient(self.app, base_url="http://127.0.0.1:8765").get("/api/status")
        cookie = fresh.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)

    def test_foreign_hosts_and_origins_are_refused(self):
        self.assertEqual(self.client.get("/api/status", headers={"Host": "evil.example"}).status_code, 400)
        self.assertEqual(self.client.post("/api/conversations", json={}).status_code, 403)
        refused = self.post("/api/conversations", json={}, headers={"Origin": "https://evil.example"})
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(self.post("/api/conversations", json={}, headers={"Origin": "http://localhost:8765"}).status_code, 200)

    def test_expired_session_is_flagged(self):
        response = TestClient(self.app, base_url="http://127.0.0.1:8765", cookies={"soma_session": "old"}).get("/api/status")
        self.assertEqual(response.headers.get("x-soma-session"), "new")

    def test_static_files_have_the_right_types(self):
        index = self.client.get("/")
        self.assertEqual(index.status_code, 200)
        self.assertIn("text/html", index.headers["content-type"])
        for path in ("/static/js/main.js", "/static/js/features/geper.js"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn("javascript", response.headers["content-type"])

    # --- conversations ----------------------------------------------------

    def test_manifest_lists_features(self):
        ids = [f["id"] for f in self.boot["features"]]
        self.assertEqual(ids, ["system", "geper", "files", "compare", "reports", "voice", "support"])
        self.assertFalse(self.boot["status"]["geper"]["signed_in"])

    def test_conversation_lifecycle(self):
        created = self.post("/api/conversations", json={"title": "Case A"}).json()["conversation"]
        renamed = self.client.patch(f"/api/conversations/{created['id']}", json={"title": "Case B"}, headers=HEADERS)
        self.assertEqual(renamed.json()["conversation"]["title"], "Case B")
        titles = [c["title"] for c in self.client.get("/api/conversations").json()["conversations"]]
        self.assertIn("Case B", titles)
        self.client.delete(f"/api/conversations/{created['id']}", headers=HEADERS)
        missing = self.client.get(f"/api/conversations/{created['id']}")
        self.assertEqual((missing.status_code, missing.json()["code"]), (404, "conversation_not_found"))

    def test_chat_streams_and_is_saved(self):
        events = self.chat("Hi SOMA")
        kinds = [e["type"] for e in events]
        self.assertEqual(kinds[0], "user")
        self.assertIn("status", kinds)
        self.assertEqual("".join(e["text"] for e in events if e["type"] == "delta"), "Hello there")
        self.assertEqual(kinds[-2:], ["message", "done"])
        saved = self.client.get(f"/api/conversations/{self.cid}").json()["conversation"]
        self.assertEqual(saved["title"], "Hi SOMA")
        self.assertEqual([m["role"] for m in saved["messages"]], ["user", "assistant"])

    def test_chat_errors_are_messages_that_can_be_retried(self):
        failed = [e for e in self.chat("fail") if e["type"] == "message"][0]["message"]
        self.assertEqual(failed["status"], "error")
        self.assertIn("Ollama", failed["parts"][0]["text"])
        empty = self.post(f"/api/conversations/{self.cid}/messages", json={"text": "  "})
        self.assertEqual(empty.json()["detail"], "Type a message first.")

    def test_stop_ends_the_answer(self):
        import threading
        stopper = threading.Timer(0.3, lambda: self.post(f"/api/conversations/{self.cid}/stop"))
        stopper.start()
        events = self.chat("stop")
        stopper.join()
        message = [e for e in events if e["type"] == "message"][0]["message"]
        self.assertEqual((message["status"], message["parts"][0]["text"]), ("stopped", "partial"))

    # --- case workflow -----------------------------------------------------

    def test_full_case_workflow(self):
        self.assertEqual(self.post(f"/api/conversations/{self.cid}/patient", json={"patient_id": "P1"}).json()["code"],
                         "geper_login_required")
        self.assertEqual(self.sign_in().json()["status"]["signed_in"], True)
        patient = self.post(f"/api/conversations/{self.cid}/patient", json={"patient_id": "P1"}).json()
        context = patient["conversation"]["context"]["patient"]
        self.assertEqual((context["mrn"], context["name"]), ("P1", "Test One"))
        self.assertEqual(patient["conversation"]["patient_mrn"], "P1")
        self.assertEqual(self.post(f"/api/conversations/{self.cid}/compare", json={}).json()["code"], "file_required")
        loaded = self.upload().json()["conversation"]
        self.assertEqual(loaded["context"]["file"]["name"], "sample.vcf")
        self.assertEqual(loaded["context"]["file"]["variants"], 2)
        result = self.post(f"/api/conversations/{self.cid}/compare", json={}).json()["conversation"]
        card = result["messages"][-1]["parts"][0]
        self.assertEqual(card["type"], "comparison")
        analysis = card["data"]["analyses"][0]
        self.assertEqual((analysis["verdict"], analysis["counts"]["matched"]), ("differences", 1))
        self.assertEqual(card["data"]["withheld"][0]["interpretation_id"], "i2")
        preview = self.client.get(f"/api/conversations/{self.cid}/report").json()
        self.assertIn("DIFFERENCES FOUND", preview["markdown"])
        download = self.client.get(f"/api/conversations/{self.cid}/report?download=1")
        self.assertIn("attachment", download.headers["content-disposition"])
        self.assertIn("text/markdown", download.headers["content-type"])

    def test_one_patient_per_conversation(self):
        self.sign_in()
        self.post(f"/api/conversations/{self.cid}/patient", json={"patient_id": "P1"})
        other = self.post(f"/api/conversations/{self.cid}/patient", json={"patient_id": "P2"})
        self.assertEqual((other.status_code, other.json()["code"]), (400, "other_patient"))

    def test_name_search_and_identity(self):
        self.assertEqual(self.client.get("/api/geper/patients?q=test").json()["code"], "geper_login_required")
        status = self.sign_in().json()["status"]
        self.assertEqual(status["identity"]["hospital"], "Test Hospital")
        found = self.client.get("/api/geper/patients?q=test%20one").json()
        self.assertEqual([p["mrn"] for p in found["items"]], ["P1"])
        patient = self.post(f"/api/conversations/{self.cid}/patient", json={"patient_id": "P1"}).json()
        records = patient["conversation"]["context"]["patient"]
        self.assertEqual((records["consents"][0]["scope"], records["orders"]), ("diagnostic", []))

    def test_duplicate_mrn_returns_the_matching_records(self):
        self.sign_in()
        response = self.post(f"/api/conversations/{self.cid}/patient", json={"patient_id": "DUP"})
        body = response.json()
        self.assertEqual((response.status_code, body["code"]), (400, "duplicate_mrn"))
        self.assertEqual(len(body["matches"]), 2)
        conversation = self.client.get(f"/api/conversations/{self.cid}").json()["conversation"]
        self.assertIsNone(conversation["context"]["patient"])

    def test_upload_checks(self):
        self.assertEqual(self.upload(name="notes.txt").json()["code"], "file_type")
        self.assertEqual(self.upload(body="").json()["code"], "file_empty")
        self.assertEqual(self.upload(body="x" * (1024 * 1024 + 1)).status_code, 413)
        bad = self.upload(body="not a vcf\n")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("VCF", bad.json()["detail"])
        self.assertEqual(self.upload(name="..\\..\\dir\\sample.vcf").json()["conversation"]["context"]["file"]["name"],
                         "sample.vcf")

    def test_report_needs_a_comparison(self):
        self.assertEqual(self.client.get(f"/api/conversations/{self.cid}/report").json()["code"], "comparison_required")

    def test_sign_out_clears_patient_data(self):
        self.sign_in()
        self.post(f"/api/conversations/{self.cid}/patient", json={"patient_id": "P1"})
        self.upload()
        result = self.post("/api/geper/logout").json()
        self.assertFalse(result["status"]["signed_in"])
        self.assertEqual(len(result["conversations"]), 1)
        fresh = self.client.get(f"/api/conversations/{result['current']}").json()["conversation"]
        self.assertEqual((fresh["context"]["patient"], fresh["context"]["file"]), (None, None))

    def test_validation_errors_are_readable(self):
        response = self.post("/api/geper/login", json={"email": "a@example.org"})
        self.assertEqual(response.status_code, 422)
        self.assertTrue(response.json()["detail"].startswith("Invalid"))

    # --- system ------------------------------------------------------------

    def test_health_and_model_choice(self):
        health = self.client.get("/api/system/health").json()
        self.assertTrue(health["model"]["ok"])
        self.assertTrue(health["geper"]["ok"])
        refused = self.client.put("/api/system/model", json={"model": "absent"}, headers=HEADERS)
        self.assertEqual(refused.json()["code"], "model_missing")
        chosen = self.client.put("/api/system/model", json={"model": "test-model:latest"}, headers=HEADERS)
        self.assertEqual(chosen.json()["model"], "test-model:latest")

    def test_features_can_be_switched_off(self):
        from soma.web.app import create_app
        from soma.web.deps import Settings
        app = create_app(Settings(features=["system"]), answer, client_factory=FakeGeper)
        client = TestClient(app, base_url="http://127.0.0.1:8765")
        self.assertEqual([f["id"] for f in client.get("/api/bootstrap").json()["features"]], ["system"])
        self.assertEqual(client.post("/api/geper/login", headers=HEADERS, json={}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
