"""
RPT-01 (founder decision): the FINAL signed report is generated SERVER-SIDE after sign-off, from the canonical content the server
holds; the exact bytes and their SHA-256 are stored; every presented or downloaded copy is those bytes; and the canonical
pre-sign-off document hash and the final-file hashes are two distinct, documented integrity records.

Real database and real roles. The renderer is substituted by a counting fake for the rules of the workflow, and run FOR REAL
(a separate process, real reportlab) in the last class.
"""

import hashlib

import pytest

from clinical import final_report
from clinical.data_access import (
    AuthorizationError,
    DataAccess,
    FinalReportIntegrityError,
    NotFoundError,
)
from clinical.final_report import FinalReportRendererUnavailable, RenderedFinalReport
from clinical.tests.panel_fixture import FIXTURE_PANEL_GENE
from clinical.tests.test_phase_6_approval_release import (  # noqa: F401  (fixtures)
    _make_interpretation,
    conn,
    dao,
    interp_a,
    org_a,
    session_a,
)
from clinical.tests.test_stab_founder_batch2_two_person import _prepared_report, _user_with


class FakeRenderer:
    """Counts its calls, remembers the payload it was given, and returns fixed bytes."""

    def __init__(self):
        self.calls = []

    def __call__(self, payload):
        self.calls.append(payload)
        n = len(self.calls)
        return RenderedFinalReport(
            results_json=b'{"review_status": "reviewed", "n": %d}' % n,
            full_pdf=b"%PDF-1.4 full " + bytes([n]),
            short_pdf=b"%PDF-1.4 short " + bytes([n]),
            content_hash="c" * 64,
            renderer_version="fake/1",
        )


@pytest.fixture()
def memory_store(monkeypatch):
    """D-07: the immutable object store the final artefacts are written to, injected for every DataAccess in this test (and for the
    ones the HTTP app builds per request) through the one resolver the data layer uses. NOT a real provider: see
    `artifact_store_contract.py` for what a provider must prove."""
    from clinical.artifact_store import InMemoryObjectStore

    store = InMemoryObjectStore()
    monkeypatch.setattr(DataAccess, "_artifact_settings", lambda self: (store, 7))
    return store


@pytest.fixture()
def fake(monkeypatch, memory_store):
    renderer = FakeRenderer()
    monkeypatch.setattr(final_report, "render_final_report", renderer)
    monkeypatch.setattr(final_report, "renderer_available", lambda: True)
    renderer.store = memory_store
    return renderer


# QA round 1: a 'disagree' claim must name, in the renderer's chrom:pos:ref>alt grammar, a variant the interpretation's
# document holds in the nested shape, with a classification to disagree with: the two the disagreement test below names.
REVIEWED_DOCUMENT = {
    "variants": [
        {
            "variant": {"chrom": "1", "pos": pos, "ref": ref, "alt": alt},
            "candidate_interpretation": {"acmg_classification": {"classification": "Uncertain significance"}},
            "interpretation_result": {"gene_symbol": FIXTURE_PANEL_GENE},  # owner rule: in the ordered panel
        }
        for pos, ref, alt in ((100, "A", "T"), (200, "C", "G"))
    ]
}


@pytest.fixture()
def interp_r(dao, conn, session_a):
    return _make_interpretation(dao, conn, session_a, run_document=REVIEWED_DOCUMENT)


@pytest.fixture()
def world(dao, conn, session_a, org_a, interp_r):
    interpreter = _user_with(dao, session_a, org_a, "interp-f@org-a.test", "Interpreter")
    approver = _user_with(dao, session_a, org_a, "approver-f@org-a.test", "Approver")
    other = _user_with(dao, session_a, org_a, "other-f@org-a.test", "Approver")
    auditor = _user_with(dao, session_a, org_a, "auditor-f@org-a.test", "Auditor")
    orderer = _user_with(dao, session_a, org_a, "orderer-f@org-a.test", "Orderer")
    dao.set_clinician_identity(session_a, approver.user_id, "Dr. Ada Approver", "REG-0001", "Test Hospital")
    report_id = _prepared_report(dao, conn, session_a, interpreter, interp_r)
    return dict(
        report=report_id,
        interpreter=interpreter,
        approver=approver,
        other=other,
        auditor=auditor,
        orderer=orderer,
        admin=session_a,
    )


def _approved(dao, world):
    dao.approve_report(world["approver"], world["report"])
    return world["report"]


def _stored(conn, report_id):
    """The rows of report_final_artifacts for a report (references and hashes only: the table holds no bytes)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT results_json_key, results_json_version_id, results_json_sha256, "
            "       full_pdf_key, full_pdf_version_id, full_pdf_sha256, "
            "       short_pdf_key, short_pdf_version_id, short_pdf_sha256, document_sha256, content_hash "
            "FROM report_final_artifacts WHERE report_id = %s",
            (report_id,),
        )
        rows = cur.fetchall()
    conn.commit()
    return rows


class TestGenerationAfterSignOff:
    def test_nothing_can_be_generated_before_approval_and_only_by_the_approver_who_signed(self, dao, conn, world, fake):
        with pytest.raises(ValueError, match="after approval"):
            dao.finalise_report(world["approver"], world["report"])
        _approved(dao, world)
        for who in ("interpreter", "orderer", "auditor"):
            with pytest.raises(AuthorizationError):
                dao.finalise_report(world[who], world["report"])
        with pytest.raises(AuthorizationError, match="signed"):
            dao.finalise_report(world["other"], world["report"])  # an Approver, but not the one who signed
        assert fake.calls == [] and _stored(conn, world["report"]) == []

    def test_the_exact_bytes_and_their_hashes_are_stored_and_the_two_integrity_records_are_distinct(
        self, dao, conn, world, fake
    ):
        report = _approved(dao, world)
        record = dao.finalise_report(world["approver"], report)
        assert record["created"] is True
        ((rk, rv, h_results, fk, fv, h_full, sk, sv, h_short, doc_hash, sealed),) = _stored(conn, report)
        # D-07: the bytes are in the IMMUTABLE STORE, read back here by the recorded key and version id; the table holds none
        results, full, short = fake.store.read(rk, rv), fake.store.read(fk, fv), fake.store.read(sk, sv)
        assert (bytes(results), bytes(full), bytes(short)) == (
            b'{"review_status": "reviewed", "n": 1}',
            b"%PDF-1.4 full \x01",
            b"%PDF-1.4 short \x01",
        )
        assert h_full == hashlib.sha256(bytes(full)).hexdigest() == record["full_pdf_sha256"]
        assert (
            h_short == hashlib.sha256(bytes(short)).hexdigest()
            and h_results == hashlib.sha256(bytes(results)).hexdigest()
        )
        # the canonical PRE-sign-off hash is a different record from every final-file hash, and equals what the server computes
        assert doc_hash == dao.get_report_document_sha256(world["approver"], report) == record["document_sha256"]
        assert doc_hash not in (h_results, h_full, h_short)
        with conn.cursor() as cur:
            cur.execute("SELECT content_hash FROM reports WHERE id = %s", (report,))
            assert sealed == cur.fetchone()[0]
        conn.commit()

    def test_it_is_idempotent_the_stored_bytes_can_never_be_replaced(self, dao, conn, world, fake):
        report = _approved(dao, world)
        first = dao.finalise_report(world["approver"], report)
        again = dao.finalise_report(world["approver"], report)
        assert (first["created"], again["created"]) == (True, False)
        assert len(fake.calls) == 1, "a second call must not render again"
        assert again["full_pdf_sha256"] == first["full_pdf_sha256"]

    def test_the_renderer_is_given_only_what_the_server_holds_and_only_upheld_disagreements_become_overrides(
        self, dao, conn, world, fake
    ):
        report = world["report"]
        interp_id = dao._query_one("SELECT interpretation_id FROM reports WHERE id = %s", (report,))[0]
        # two disagreements by the interpreter: one the Approver upholds, one rejects
        upheld = dao.record_disagreement_claim(
            world["interpreter"], interp_id, report, "1:100:A>T", "Pathogenic", "evidence A"
        )
        rejected = dao.record_disagreement_claim(
            world["interpreter"], interp_id, report, "1:200:C>G", "Benign", "evidence B"
        )
        # (the report was submitted before the claims, so it is under_review and the approver may resolve them)
        for claim, outcome in ((upheld, "claim_upheld"), (rejected, "claim_rejected")):
            dao.acknowledge_disagreement(world["approver"], claim, "read")
            dao.resolve_disagreement(world["approver"], claim, outcome, "decided")
        dao.approve_report(world["approver"], report)
        dao.finalise_report(world["approver"], report)
        (payload,) = fake.calls
        assert [o["variant_key"] for o in payload["overrides"]] == ["1:100:A>T"]
        assert payload["overrides"][0]["new_classification"] == "Pathogenic"
        assert (
            payload["signer"]["full_name"] == "Dr. Ada Approver"
            and payload["signer"]["registration_number"] == "REG-0001"
        )
        # `report_scope` is the server's own statement of the ordered panel the report is limited to (owner rule)
        assert set(payload) == {"document", "overrides", "signer", "reviewed_at", "revision", "report_scope"}, (
            "nothing typed on a workstation goes in"
        )

    def test_a_retracted_report_cannot_be_finalised_afterwards(self, dao, conn, world, fake):
        report = _approved(dao, world)
        dao.release_report(world["approver"], report)
        dao.retract_report(world["approver"], report, "retracted before the final report was generated")
        with pytest.raises(ValueError, match="retracted"):
            dao.finalise_report(world["approver"], report)
        assert fake.calls == [] and _stored(conn, report) == []

    def test_a_tampered_report_is_not_finalised(self, dao, conn, world, fake):
        report = _approved(dao, world)
        with conn.cursor() as cur:
            cur.execute("SET session_replication_role = replica")
            cur.execute("UPDATE reports SET content_hash = %s WHERE id = %s", ("0" * 64, report))
            cur.execute("SET session_replication_role = DEFAULT")
        conn.commit()
        with pytest.raises(ValueError, match="seal"):
            dao.finalise_report(world["approver"], report)
        assert fake.calls == []


class TestRendererProblemsLeaveTheApprovalIntactAndRecoverable:
    def test_an_unavailable_renderer_stores_nothing_and_a_later_call_succeeds(
        self, dao, conn, world, fake, monkeypatch
    ):
        report = _approved(dao, world)
        monkeypatch.setattr(final_report, "renderer_available", lambda: False)
        assert dao.final_report_renderer_available(world["approver"]) is False

        def down(payload):
            raise FinalReportRendererUnavailable("no renderer here")

        monkeypatch.setattr(final_report, "render_final_report", down)
        with pytest.raises(FinalReportRendererUnavailable):
            dao.finalise_report(world["approver"], report)
        assert _stored(conn, report) == []
        assert dao.get_report(world["approver"], report)["state"] == "approved"  # approval stands
        monkeypatch.setattr(final_report, "render_final_report", fake)
        monkeypatch.setattr(final_report, "renderer_available", lambda: True)
        assert dao.finalise_report(world["approver"], report)["created"] is True

    def test_only_an_approver_may_ask_whether_the_renderer_is_available(self, dao, world, fake):
        assert dao.final_report_renderer_available(world["approver"]) is True
        with pytest.raises(AuthorizationError):
            dao.final_report_renderer_available(world["interpreter"])


class TestEveryCopyIsTheStoredCopy:
    def test_a_download_is_byte_for_byte_the_stored_artefact_and_is_audited(self, dao, conn, world, fake):
        report = _approved(dao, world)
        record = dao.finalise_report(world["approver"], report)
        for kind, key, expected in (
            ("full-pdf", "full_pdf_sha256", b"%PDF-1.4 full \x01"),
            ("short-pdf", "short_pdf_sha256", b"%PDF-1.4 short \x01"),
            ("results-json", "results_json_sha256", b'{"review_status": "reviewed", "n": 1}'),
        ):
            for who in ("auditor", "interpreter", "approver"):
                data, digest = dao.get_final_report_artifact(world[who], report, kind)
                assert data == expected and digest == record[key] == hashlib.sha256(expected).hexdigest()
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM audit_log WHERE action = 'final_report_downloaded'")
            assert cur.fetchone()[0] == 9
        conn.commit()
        with pytest.raises(AuthorizationError):
            dao.get_final_report_artifact(world["orderer"], report, "full-pdf")
        with pytest.raises(ValueError, match="kind must be"):
            dao.get_final_report_artifact(world["auditor"], report, "markdown")

    def test_a_corrupted_stored_artefact_is_never_served(self, dao, conn, world, fake):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        # simulate corruption in the store by an operator with storage-admin access (a real lock would forbid it; the data layer
        # must still DETECT it): replace the stored version's bytes and leave the recorded hash alone
        ((_rk, _rv, _hr, fk, fv, *_rest),) = _stored(conn, report)
        fake.store.tamper_for_test(fk, fv, b"%PDF-tampered")
        with pytest.raises(FinalReportIntegrityError):
            dao.get_final_report_artifact(world["auditor"], report, "full-pdf")
        data, _ = dao.get_final_report_artifact(world["auditor"], report, "short-pdf")  # the others still verify
        assert data.startswith(b"%PDF")

    def test_a_presented_hash_that_is_not_the_stored_file_is_refused(self, dao, conn, world, fake):
        report = _approved(dao, world)
        record = dao.finalise_report(world["approver"], report)
        doc = record["document_sha256"]
        with pytest.raises(ValueError, match="do not match the final artefacts"):
            dao.record_presented_artifacts(
                world["approver"],
                report,
                document_sha256=doc,
                results_json_sha256=record["results_json_sha256"],
                full_pdf_sha256="f" * 64,
                short_pdf_sha256=record["short_pdf_sha256"],
            )
        assert dao.record_presented_artifacts(
            world["approver"],
            report,
            document_sha256=doc,
            results_json_sha256=record["results_json_sha256"],
            full_pdf_sha256=record["full_pdf_sha256"],
            short_pdf_sha256=record["short_pdf_sha256"],
        )

    def test_the_record_route_data_never_carries_the_bytes_and_is_organisation_scoped(self, dao, conn, world, fake):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        record = dao.get_final_report_record(world["auditor"], report)
        assert not {"results_json", "full_pdf", "short_pdf"} & set(record)
        other_org = dao.create_organisation("Org Q")
        admin = dao.create_user(other_org, "admin@q.test", "password")
        with conn.cursor() as cur:
            for role in ("Administrator", "Approver"):
                cur.execute(
                    "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) "
                    "VALUES (%s, %s, %s, %s, now(), %s)",
                    (admin, other_org, role, admin, "licence" if role == "Approver" else None),
                )
        conn.commit()
        foreign = dao.login("admin@q.test", other_org, "password")
        assert dao.get_final_report_record(foreign, report) is None
        with pytest.raises(NotFoundError):
            dao.get_final_report_artifact(foreign, report, "full-pdf")


class TestTheDatabaseItself:
    def test_the_table_holds_no_bytes_only_references_and_the_application_cannot_edit_or_delete(self, dao, conn, world, fake):
        psycopg = pytest.importorskip("psycopg")
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        org, user = world["admin"].org_id, world["approver"].user_id
        with conn.cursor() as cur:
            cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'report_final_artifacts' "
                "AND data_type = 'bytea'"
            )
            assert cur.fetchall() == [], "D-07: the final artefacts are not stored in PostgreSQL"
        conn.commit()
        from clinical.tests import precutover

        precutover.apply(conn)  # DATA-11 cutover: this test is about the legacy application role's grants (see precutover.py)
        conn.commit()

        def attempt(sql, params, expected):
            with conn.cursor() as cur:
                cur.execute("SET ROLE clinical_app")
                with pytest.raises(expected):
                    cur.execute(sql, params)
            conn.rollback()

        h = hashlib.sha256(b"a").hexdigest()
        insert = (
            "INSERT INTO report_final_artifacts (org_id, report_id, document_sha256, content_hash, store_id, lock_mode, "
            "retain_until_initial, results_json_key, results_json_version_id, results_json_size, results_json_sha256, "
            "full_pdf_key, full_pdf_version_id, full_pdf_size, full_pdf_sha256, short_pdf_key, short_pdf_version_id, "
            "short_pdf_size, short_pdf_sha256, renderer_version, rendered_by, rendered_at, verified_at) "
            "VALUES (%s, %s, %s, 'x', 'memory:test', 'COMPLIANCE', now(), %s, 'v1', 1, %s, %s, 'v1', 1, %s, %s, 'v1', 1, %s, "
            "'v', %s, now(), now())"
        )

        def args(*, doc="a" * 64, keys=("k1", "k2", "k3"), hashes=(h, h, h)):
            return (org, report, doc, keys[0], hashes[0], keys[1], hashes[1], keys[2], hashes[2], user)

        attempt(insert, args(hashes=(h, "0" * 63, h)), psycopg.errors.CheckViolation)  # not a SHA-256
        attempt(insert, args(keys=("k", "k", "k3")), psycopg.errors.CheckViolation)  # three files must be three objects
        attempt(insert, args(), psycopg.errors.UniqueViolation)  # one per report (a row exists already)
        attempt("UPDATE report_final_artifacts SET full_pdf_key = %s", ("x",), psycopg.errors.InsufficientPrivilege)
        attempt("DELETE FROM report_final_artifacts", (), psycopg.errors.InsufficientPrivilege)


@pytest.mark.skipif(not final_report.renderer_available(), reason="the geper report tree is not available here")
class TestTheRealRenderer:
    def test_the_real_renderer_produces_real_pdfs_whose_stored_hashes_hold(self, dao, conn, world, memory_store):
        """No fake: a separate process, the real report stack, a minimal but real run document."""
        report = world["report"]
        interp_id = dao._query_one("SELECT interpretation_id FROM reports WHERE id = %s", (report,))[0]
        # the run document the fixtures stored is minimal; give the renderer a real-shaped one (same row, as the owner), BEFORE
        # approval: the seal covers the run document, so changing it afterwards is exactly what finalising refuses
        import pathlib
        import sys

        # the test-only helper comes from the repository checkout, NOT from the render root: the render root may be the trimmed
        # tree the slim image carries (which has no tests), and the renderer must be proven against exactly that
        checkout_geper = str(pathlib.Path(__file__).resolve().parents[2] / "geper")
        sys.path.insert(0, checkout_geper)
        try:
            from tests.test_signoff import _make_document

            document = _make_document()
        finally:
            sys.path.remove(checkout_geper)
        import json

        with conn.cursor() as cur:
            cur.execute("SET session_replication_role = replica")
            cur.execute("ALTER TABLE interpretations DISABLE TRIGGER USER")
            cur.execute(
                "UPDATE interpretations SET run_document = %s::jsonb WHERE id = %s", (json.dumps(document), interp_id)
            )
            cur.execute("ALTER TABLE interpretations ENABLE TRIGGER USER")
            cur.execute("SET session_replication_role = DEFAULT")
        conn.commit()
        _approved(dao, world)
        record = dao.finalise_report(world["approver"], report)
        data, digest = dao.get_final_report_artifact(world["auditor"], report, "full-pdf")
        assert data.startswith(b"%PDF") and hashlib.sha256(data).hexdigest() == digest == record["full_pdf_sha256"]
        results, _ = dao.get_final_report_artifact(world["auditor"], report, "results-json")
        signed = json.loads(results)
        assert signed["review_status"] == "reviewed" and signed["reviewed_by"].startswith(
            "Dr. Ada Approver, Reg. No. REG-0001"
        )
        assert signed["content_hash"] and signed["content_hash_version"] == 3  # RPT-20: version 3 binds the printed patient block


# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811
