"""Contract test against GEPER's REAL HTTP routes, with a fake data layer.

It proves SOMA and GEPER agree on login, session, genome and report formats.
It does NOT exercise GEPER's database, roles, consent or audit.

Set SOMA_GEPER_SRC to a GEPER checkout (needs fastapi and uvicorn); otherwise
these tests are skipped. All data is synthetic.
"""
import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from soma import SomaError  # noqa: E402
from soma.backend import GeperClient  # noqa: E402
from soma.session import ChatSession  # noqa: E402

GEPER_SRC = os.environ.get("SOMA_GEPER_SRC", "").strip()
if GEPER_SRC:
    sys.path.insert(0, GEPER_SRC)

PATIENT = str(uuid.uuid4())
REVIEWED, DRAFT = str(uuid.uuid4()), str(uuid.uuid4())
REPORT = str(uuid.uuid4())


def run_document(*variants):
    return {
        "assembly": "GRCh38", "run_complete": True,
        "variants": [
            {"variant": {"chrom": c, "pos": p, "ref": r, "alt": a, "variant_type": "SNV"},
             "interpretation_result": {"gene_symbol": "GENE1", "acmg_classification": "Uncertain Significance"}}
            for c, p, r, a in variants
        ],
    }


def new_session_token():
    """A token in GEPER's own production format (not a UUID)."""
    from clinical.session_tokens import encode_token, new_token
    return encode_token(new_token())


class FakeData:
    """Stands in for GEPER's DataAccess behind the real route handlers."""

    def __init__(self):
        self.token = new_session_token()
        self.states = ["released"]
        self.report_state = "released"
        self.retracted = False
        self.corrupt_digest = False
        self.orders_forbidden = False
        self.logged_out = False
        self.results = json.dumps(run_document(("1", 100, "A", "G"), ("2", 200, "C", "T"))).encode()

    def login_resolving(self, email, password, org_id, totp_code, **_):
        from clinical.data_access import AuthenticationError
        if (email, password, totp_code) != ("tester@example.org", "synthetic-test-only", "000000"):
            raise AuthenticationError("no")
        return SimpleNamespace(token=self.token, session_id=self.token)

    def session_valid(self, session_id):
        from clinical.data_access import AuthenticationError
        if str(session_id) != self.token:
            raise AuthenticationError("no")
        return SimpleNamespace(user_id=uuid.uuid4(), org_id=uuid.uuid4(), session_id=session_id)

    def password_change_required(self, session):
        return False

    def list_patient_genome_analyses(self, session, patient_id):
        from clinical.data_access import NotFoundError
        if str(patient_id) != PATIENT:
            raise NotFoundError("no")
        now = datetime.now(timezone.utc)
        return [
            {"interpretation_id": REVIEWED, "created_at": now, "report_states": self.states,
             "released_to_patient": False,
             "run_document": run_document(("1", 100, "A", "G"), ("2", 200, "C", "T"))},
            {"interpretation_id": DRAFT, "created_at": now, "report_states": ["draft"],
             "released_to_patient": False, "run_document": run_document(("3", 300, "G", "A"))},
        ]

    def _patient_row(self):
        from datetime import date
        return {"patient_id": uuid.UUID(PATIENT), "name": "Synthetic Person", "dob": date(1990, 1, 1),
                "sex": "female", "created_at": datetime.now(timezone.utc), "disabled": False}

    def read_patient(self, session, patient_id):
        return self._patient_row() if str(patient_id) == PATIENT else None

    def list_patients(self, session, q=None, sex=None, disabled=None, limit=None, offset=None):
        # Today's GEPER has no MRN filter: it lists every patient (q matches the name).
        rows = [self._patient_row()]
        if q:
            rows = [r for r in rows if q.lower() in r["name"].lower()]
        return {"items": rows, "total": len(rows), "limit": 50, "offset": 0}

    def list_patient_consents(self, session, patient_id, scope=None, status=None, limit=None, offset=None):
        if str(patient_id) != PATIENT:
            return None
        row = {"consent_id": uuid.UUID(int=1), "patient_id": patient_id, "scope": "diagnostic", "status": "active",
               "recorded_at": datetime.now(timezone.utc), "withdrawn_at": None, "superseded_by": None}
        return {"items": [row], "total": 1, "limit": 50, "offset": 0}

    def list_orders(self, session, patient_id=None, **filters):
        if self.orders_forbidden:
            from clinical.data_access import AuthorizationError
            raise AuthorizationError("role")
        row = {"order_id": uuid.UUID(int=2), "patient_id": uuid.UUID(PATIENT), "test_id": uuid.UUID(int=3),
               "required_scope": "diagnostic", "consent_id": uuid.UUID(int=1), "priority": "routine", "state": "placed",
               "placed_at": datetime.now(timezone.utc), "cancelled_at": None, "created_at": datetime.now(timezone.utc),
               "ordered_by": None, "clinical_indication": None}
        return {"items": [row] if str(patient_id) == PATIENT else [], "total": 1, "limit": 50, "offset": 0}

    def read_own_signing_identity(self, session):
        return {"user_id": uuid.UUID(int=9), "full_name": "Dr Synthetic", "registration_number": "REG-9",
                "hospital": "Synthetic Hospital"}

    def terminate_my_session(self, session):
        self.logged_out = True
        self.token = new_session_token()
        return session.session_id

    def read_report_status(self, session, report_id):
        if str(report_id) != REPORT:
            return None
        return {"id": report_id, "interpretation_id": REVIEWED, "state": self.report_state,
                "is_retracted": self.retracted, "created_at": datetime.now(timezone.utc)}

    def get_final_report_artifact(self, session, report_id, kind):
        digest = hashlib.sha256(self.results).hexdigest()
        return self.results, ("0" * 64 if self.corrupt_digest else digest)


def build_app(data):
    """GEPER's real login, session, genome and review routes over `data`."""
    sys.path.insert(0, GEPER_SRC)
    from fastapi import FastAPI

    from clinical import auth_endpoints, clinic_endpoints, endpoints, genome_endpoints, review_endpoints

    app = FastAPI()
    for router in (auth_endpoints.router, endpoints.session_router, clinic_endpoints.router,
                   genome_endpoints.clinic_genome_router, review_endpoints.router):
        app.include_router(router)
    app.dependency_overrides[auth_endpoints._get_auth_data_access] = lambda: data
    app.dependency_overrides[endpoints._get_data_access] = lambda: data
    app.dependency_overrides[auth_endpoints._rate_limit_login] = lambda: None

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    return app


@unittest.skipUnless(GEPER_SRC, "set SOMA_GEPER_SRC to run against GEPER's real routes")
class GeperContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import uvicorn

        cls.data = FakeData()
        app = build_app(cls.data)

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        cls.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical"))
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        deadline = time.time() + 20
        while not cls.server.started:
            if time.time() > deadline:
                raise RuntimeError("test server did not start")
            time.sleep(0.05)
        cls.url = f"http://127.0.0.1:{port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(10)

    def setUp(self):
        self.data.__init__()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.session = ChatSession(GeperClient(self.url), lambda q, h, f: ("ok", False), self.dir)

    def login(self):
        return self.session.login("tester@example.org", "synthetic-test-only", "000000")

    def load(self):
        path = self.dir / "s.vcf"
        path.write_text(
            "##fileformat=VCFv4.2\n##reference=GRCh38\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "chr1\t100\t.\tA\tG\t.\t.\t.\n"
            "chr3\t300\t.\tG\tA\t.\t.\t.\n",
            encoding="utf-8",
        )
        self.login()
        self.assertTrue(self.session.handle(f"/patient {PATIENT}").ok)
        self.assertTrue(self.session.handle(f"/upload {path}").ok)

    def test_bad_password_is_refused(self):
        with self.assertRaisesRegex(SomaError, "Sign-in failed"):
            self.session.login("tester@example.org", "wrong", "000000")

    def test_patient_identity_comes_from_geper(self):
        self.login()
        reply = self.session.handle(f"/patient {PATIENT}")
        self.assertTrue(reply.ok, reply.text)
        self.assertIn("Synthetic Person, born 1990-01-01", reply.text)

    def test_identity_records_search_and_sign_out(self):
        self.login()
        self.assertEqual(self.session.status()["geper"]["identity"]["full_name"], "Dr Synthetic")
        items, total = self.session.search_patients("synthetic")
        self.assertEqual((total, items[0]["patient_id"]), (1, PATIENT))
        self.assertTrue(self.session.handle(f"/patient {PATIENT}").ok)
        patient = self.session.current.context()["patient"]
        self.assertEqual(patient["consents"][0]["status"], "active")
        self.assertEqual(patient["orders"][0]["state"], "placed")
        self.session.logout()
        self.assertTrue(self.data.logged_out, "SOMA did not end the session on GEPER")

    def test_orders_hidden_by_role_are_not_shown_as_none(self):
        self.data.orders_forbidden = True
        self.login()
        self.assertTrue(self.session.handle(f"/patient {PATIENT}").ok)
        self.assertIsNone(self.session.current.context()["patient"]["orders"])

    def test_mrn_lookup_is_refused_until_geper_supports_it(self):
        self.login()
        reply = self.session.handle("/patient MRN-0001")
        self.assertFalse(reply.ok)
        self.assertIn("cannot look patients up by MRN yet", reply.text)
        self.assertIsNone(self.session.current.patient_id)

    def test_unknown_patient(self):
        self.login()
        reply = self.session.handle(f"/patient {uuid.uuid4()}")
        self.assertFalse(reply.ok)
        self.assertIn("no such record", reply.text)

    def test_compare_withholds_the_draft_analysis(self):
        self.load()
        reply = self.session.handle("/compare")
        self.assertTrue(reply.ok, reply.text)
        self.assertIn("DIFFERENCES FOUND", reply.text)
        self.assertIn("matched 1 | only in your file 1 | only in GEPER 1", reply.text)
        self.assertIn(f"{DRAFT}: WITHHELD (draft)", reply.text)
        saved = self.session.handle("/report")
        self.assertTrue(saved.ok, saved.text)
        report = next(self.dir.glob("soma-comparison-*.md")).read_text(encoding="utf-8")
        # The draft analysis's own variant list must never appear.
        self.assertNotIn(f"## Analysis {DRAFT}", report)

    def test_unreviewed_or_retracted_states_show_nothing(self):
        for states in (["under_review"], ["released", "retracted"], []):
            with self.subTest(states=states):
                self.data.states = states
                self.load()
                reply = self.session.handle("/compare")
                self.assertIn("Nothing was compared", reply.text)
                self.assertFalse(self.session.handle("/report").ok)

    def test_signed_report(self):
        self.load()
        reply = self.session.handle(f"/compare {REPORT}")
        self.assertTrue(reply.ok, reply.text)
        self.assertIn("matched 1 | only in your file 1 | only in GEPER 1", reply.text)
        self.session.handle("/report")
        report = next(self.dir.glob("soma-comparison-*.md")).read_text(encoding="utf-8")
        self.assertIn("Uncertain Significance", report)

    def test_signed_report_refusals(self):
        for attribute, value, message in (
            ("retracted", True, "retracted"),
            ("report_state", "draft", "Only approved or released"),
            ("corrupt_digest", True, "integrity check"),
        ):
            with self.subTest(attribute=attribute):
                self.data.__init__()
                self.load()
                setattr(self.data, attribute, value)
                reply = self.session.handle(f"/compare {REPORT}")
                self.assertFalse(reply.ok)
                self.assertIn(message, reply.text)

    def test_expired_session(self):
        self.load()
        self.data.token = new_session_token()
        reply = self.session.handle("/compare")
        self.assertIn("expired", reply.text)
        self.assertFalse(self.session.client.logged_in)


if __name__ == "__main__":
    unittest.main()
