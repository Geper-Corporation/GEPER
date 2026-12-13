"""
VF-23: the read-only BULK post-restore seal verification, `python -m clinical.maintenance verify-reports [--org UUID] [--json | --json-out F]`.

After a restore the approval seal (`reports.content_hash`, recomputed over the stored run document and reviewer claims) was checked only by the
application at finalise and release (`DataAccess.verify_report_integrity`: no HTTP route, no bulk command, and it writes an audit row). This command
is the operator's bulk counterpart. These tests run it against a REAL scratch PostgreSQL with data written through the application, then damage the
stored content through the owner connection (the way a bad restore or a tampering would look) and require that every kind of damage is reported, that
nothing is written, and that no report content is ever printed.

Not covered here (and said so in the runbook): the BYTES of the final artefacts (`scripts/dr_verify_artifacts.py verify`) and the final-record chain
(`... chain`); this command re-checks the seal and the presented-artefact records only.
"""

from __future__ import annotations

import ast
import json
import pathlib
import re
import uuid

import pytest

from clinical import maintenance
from clinical.data_access import DataAccess, _claim_timestamp_utc
from clinical.tests.test_stab_rpt01_final_report import (  # noqa: F401  (fixtures and helpers)
    FakeRenderer,
    _approved,
    conn,
    dao,
    fake,
    interp_a,
    interp_r,
    memory_store,
    org_a,
    session_a,
    world,
)

# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811

ROOT = pathlib.Path(__file__).resolve().parents[2]
CLAIM_TEXT = "Reviewed the findings and concur."  # the sole-signatory claim every prepared report in this suite carries


@pytest.fixture()
def owner_dsn(conn, monkeypatch):
    info = conn.info
    dsn = f"postgresql://{info.user}:{info.password}@{info.host}:{info.port}/{info.dbname}"
    monkeypatch.setenv("CLINICAL_BOOTSTRAP_DSN", dsn)
    return dsn


def _damage(conn, sql, params=()):
    """What a DBA-level edit looks like (triggers off): used to make the stored content differ from what was approved."""
    with conn.cursor() as cur:
        cur.execute("SET session_replication_role = replica")
        cur.execute(sql, params)
        cur.execute("SET session_replication_role = DEFAULT")
    conn.commit()


def _count(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        value = cur.fetchone()[0]
    conn.commit()
    return value


def _run(capsys, *argv):
    code = maintenance.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _json(capsys, *extra):
    code, out, err = _run(capsys, "verify-reports", "--json", *extra)
    return code, json.loads(out), err


@pytest.fixture()
def finalised(dao, conn, world, fake):
    """An approved, finalised report whose presented-artefact hashes are recorded: the full chain the command checks."""
    report = _approved(dao, world)
    record = dao.finalise_report(world["approver"], report)
    dao.record_presented_artifacts(
        world["approver"],
        report,
        document_sha256=record["document_sha256"],
        results_json_sha256=record["results_json_sha256"],
        full_pdf_sha256=record["full_pdf_sha256"],
        short_pdf_sha256=record["short_pdf_sha256"],
    )
    return report


class TestCleanData:
    def test_clean_data_passes_and_the_summary_counts_what_was_checked(self, conn, owner_dsn, finalised, capsys):
        code, out, err = _run(capsys, "verify-reports")
        assert code == 0, out + err
        assert "RESULT: CONSISTENT" in out
        assert "1 report(s); sealed 1 (match 1, match in a legacy zone 0, NO MATCH 0)" in out
        assert "presented-artefact records: 1 (consistent 1, INCONSISTENT 0)" in out

    def test_json_output_is_machine_readable_and_complete(self, conn, owner_dsn, finalised, capsys, tmp_path):
        code, doc, _ = _json(capsys)
        assert code == 0
        assert doc["schema"] == "geper-verify-reports-v1" and doc["consistent"] is True and doc["problems"] == []
        assert doc["scope"] == {"org_id": "all organisations"}
        assert doc["counts"]["reports"] == 1 and doc["counts"]["seal_match"] == 1 and doc["counts"]["presented_consistent"] == 1
        target = tmp_path / "verify.json"
        code, out, _ = _run(capsys, "verify-reports", "--json-out", str(target))
        assert code == 0 and "RESULT: CONSISTENT" in out  # --json-out keeps the human summary on stdout
        assert json.loads(target.read_text(encoding="utf-8")) == doc

    def test_a_report_that_is_not_yet_approved_is_counted_not_failed(self, conn, owner_dsn, world, capsys):
        code, doc, _ = _json(capsys)
        assert code == 0
        assert doc["counts"]["reports"] == 1 and doc["counts"]["sealed"] == 0 and doc["counts"]["unsealed_not_yet_approved"] == 1

    def test_an_empty_database_passes(self, conn, owner_dsn, capsys):
        code, doc, _ = _json(capsys)
        assert code == 0 and doc["consistent"] is True and doc["counts"]["reports"] == 0
        code, out, _ = _run(capsys, "verify-reports")
        assert code == 0 and "0 report(s)" in out and "RESULT: CONSISTENT" in out

    def test_the_command_agrees_with_the_application_check_on_clean_data(self, dao, conn, owner_dsn, world, finalised, capsys):
        assert _run(capsys, "verify-reports")[0] == 0
        assert dao.verify_report_integrity(world["auditor"], finalised) is True

    def test_a_hash_made_by_an_approval_in_a_non_utc_session_is_recognised_like_the_application_does(
        self, dao, conn, owner_dsn, world, finalised, capsys
    ):
        with conn.cursor() as cur:
            cur.execute("SELECT i.run_document FROM interpretations i JOIN reports r ON r.interpretation_id = i.id WHERE r.id = %s", (finalised,))
            run_document = cur.fetchone()[0]
            cur.execute(
                'SELECT claim_type, variant_key, classification, reason, actor_id, "timestamp", evidence_json, supersedes '
                'FROM reviewer_claims WHERE report_id = %s ORDER BY "timestamp", id',
                (finalised,),
            )
            claims = cur.fetchall()
        conn.commit()
        import zoneinfo

        zone = zoneinfo.ZoneInfo("Asia/Kolkata")
        legacy = DataAccess._report_hash_digest(run_document, claims, lambda ts: ts.astimezone(zone).isoformat())
        assert legacy != DataAccess._report_hash_digest(run_document, claims, _claim_timestamp_utc)
        _damage(conn, "UPDATE reports SET content_hash = %s WHERE id = %s", (legacy, finalised))
        _damage(conn, "UPDATE report_final_artifacts SET content_hash = %s WHERE report_id = %s", (legacy, finalised))
        code, doc, _ = _json(capsys)
        assert code == 0 and doc["counts"]["seal_match_legacy_zone"] == 1 and doc["counts"]["seal_no_match"] == 0
        assert dao.verify_report_integrity(world["auditor"], finalised) is True  # the application's verdict is the same


class TestDamageIsReported:
    @pytest.mark.parametrize(
        "damage, params, check",
        [
            # the stored run document no longer matches what was approved
            (
                "UPDATE interpretations SET run_document = run_document || '{\"zz_marker\": \"TAMPER-MARKER-9f3a\"}'::jsonb "
                "WHERE id = (SELECT interpretation_id FROM reports WHERE id = %s)",
                "report",
                "seal",
            ),
            # a reviewer claim altered after approval
            ("UPDATE reviewer_claims SET reason = 'ALTERED-REASON-7c1e' WHERE report_id = %s", "report", "seal"),
            # the stored seal itself replaced
            ("UPDATE reports SET content_hash = repeat('e', 64) WHERE id = %s", "report", "seal"),
        ],
        ids=["run-document-altered", "claim-altered", "seal-replaced"],
    )
    def test_each_kind_of_stored_content_damage_is_reported_with_a_non_zero_exit(
        self, dao, conn, owner_dsn, world, finalised, capsys, damage, params, check
    ):
        assert _run(capsys, "verify-reports")[0] == 0  # control: the same data before the damage passes
        _damage(conn, damage, (finalised,))
        code, out, err = _run(capsys, "verify-reports")
        assert code == 1, out + err
        assert "RESULT: INCONSISTENT" in out and "NO MATCH 1" in out
        assert str(finalised) in out and f"{check}:" in out
        _, doc, _ = _json(capsys)
        assert doc["consistent"] is False and doc["counts"]["seal_no_match"] == 1
        assert [(p["report_id"], p["check"]) for p in doc["problems"] if p["check"] == "seal"] == [(str(finalised), "seal")]
        # the application's own check says the same
        assert dao.verify_report_integrity(world["auditor"], finalised) is False

    def test_an_approved_report_that_lost_its_seal_is_a_failure_not_a_skip(self, conn, owner_dsn, finalised, capsys):
        # A truncated restore can leave data without its constraints (`clinical.migrate --verify` reports that as schema drift). Model it in the
        # scratch database: drop the CHECK that forbids an approved report without a hash, then lose the hash.
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE reports DROP CONSTRAINT reports_approval_complete")
        conn.commit()
        _damage(conn, "UPDATE reports SET content_hash = NULL WHERE id = %s", (finalised,))
        code, doc, _ = _json(capsys)
        assert code == 1
        assert doc["counts"]["sealed_state_without_seal"] == 1 and doc["counts"]["sealed"] == 0
        assert [(p["check"], p["report_id"]) for p in doc["problems"]] == [("seal", str(finalised))]

    def test_a_presented_artefact_record_that_no_longer_matches_the_document_or_the_final_record_is_reported(
        self, conn, owner_dsn, finalised, capsys
    ):
        _damage(conn, "UPDATE report_presented_artifacts SET document_sha256 = repeat('f', 64) WHERE report_id = %s", (finalised,))
        code, doc, _ = _json(capsys)
        assert code == 1 and doc["counts"]["presented_inconsistent"] == 1 and doc["counts"]["seal_no_match"] == 0
        details = [p["detail"] for p in doc["problems"]]
        assert any("canonical hash of the stored run document" in d for d in details)
        assert any("differ from the final record" in d for d in details)
        # restore the document hash, break only the file hash: the final-record comparison alone reports it
        _damage(
            conn,
            "UPDATE report_presented_artifacts SET document_sha256 = (SELECT document_sha256 FROM report_final_artifacts WHERE report_id = %s), "
            "full_pdf_sha256 = repeat('a', 64) WHERE report_id = %s",
            (finalised, finalised),
        )
        code, doc, _ = _json(capsys)
        assert code == 1 and [p["check"] for p in doc["problems"]] == ["presented_artifacts"]
        assert "differ from the final record" in doc["problems"][0]["detail"]

    def test_a_tombstoned_presented_record_is_ignored_like_the_application_ignores_it(self, conn, owner_dsn, finalised, world, capsys):
        _damage(
            conn,
            "UPDATE report_presented_artifacts SET document_sha256 = repeat('f', 64), tombstoned_at = now(), tombstoned_by = %s WHERE report_id = %s",
            (world["approver"].user_id, finalised),
        )
        code, doc, _ = _json(capsys)
        assert code == 0 and doc["counts"]["presented_recorded"] == 0

    def test_one_unreadable_report_is_a_reported_failure_not_an_aborted_run(self, conn, owner_dsn, finalised, capsys, monkeypatch):
        calls = {"n": 0}
        original = DataAccess._report_hash_digest

        def explode(run_document, claim_rows, render_timestamp):
            calls["n"] += 1
            raise RuntimeError("boom-secret-text-4411")

        monkeypatch.setattr(DataAccess, "_report_hash_digest", staticmethod(explode))
        code, out, err = _run(capsys, "verify-reports")
        monkeypatch.setattr(DataAccess, "_report_hash_digest", staticmethod(original))
        assert code == 1 and calls["n"] == 1
        assert "could not be verified (RuntimeError)" in out
        assert "boom-secret-text-4411" not in out + err  # the exception text is withheld


class TestTheDocumentedInvocation:
    def test_python_dash_m_runs_it_and_the_exit_status_is_the_verdict(self, conn, owner_dsn, finalised):
        import os
        import subprocess
        import sys

        env = {**os.environ, "CLINICAL_BOOTSTRAP_DSN": owner_dsn, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
        cmd = [sys.executable, "-m", "clinical.maintenance", "verify-reports", "--json"]
        clean = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        assert clean.returncode == 0, clean.stderr
        assert json.loads(clean.stdout)["consistent"] is True
        _damage(conn, "UPDATE reports SET content_hash = repeat('e', 64) WHERE id = %s", (finalised,))
        broken = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        assert broken.returncode == 1, broken.stderr
        assert json.loads(broken.stdout)["counts"]["seal_no_match"] == 1


class TestScopeAndRefusals:
    def test_org_scopes_the_run_and_an_unknown_org_is_refused(self, dao, conn, owner_dsn, org_a, finalised, capsys):
        other = dao.create_organisation("Org Q")
        _damage(conn, "UPDATE reports SET content_hash = repeat('e', 64) WHERE id = %s", (finalised,))
        # the damaged organisation fails; the other organisation, which holds no report, is unaffected; "all" fails because of the first
        code, doc, _ = _json(capsys, "--org", str(org_a))
        assert code == 1 and doc["scope"] == {"org_id": str(org_a)} and doc["counts"]["seal_no_match"] == 1
        code, doc, _ = _json(capsys, "--org", str(other))
        assert code == 0 and doc["counts"]["reports"] == 0
        code, doc, _ = _json(capsys)
        assert code == 1
        # a mistyped organisation id must not look like a clean result
        code, out, err = _run(capsys, "verify-reports", "--org", str(uuid.uuid4()))
        assert code == 2 and "REFUSED" in err and "RESULT" not in out

    def test_a_malformed_org_is_refused_by_the_argument_parser(self, conn, owner_dsn, capsys):
        with pytest.raises(SystemExit) as excinfo:
            maintenance.main(["verify-reports", "--org", "not-a-uuid"])
        assert excinfo.value.code == 2

    def test_without_a_dsn_nothing_runs(self, conn, monkeypatch, capsys):
        monkeypatch.delenv("CLINICAL_BOOTSTRAP_DSN", raising=False)
        code, out, err = _run(capsys, "verify-reports")
        assert code == 2 and "CLINICAL_BOOTSTRAP_DSN is not set" in err and out == ""

    def test_a_role_that_row_level_security_restricts_is_refused_not_given_a_partial_pass(self, conn, owner_dsn, finalised, capsys):
        from clinical.maintenance import _refuse_if_row_level_security_would_hide_reports

        assert _refuse_if_row_level_security_would_hide_reports(conn) is None  # the owner sees everything
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT relrowsecurity FROM pg_class WHERE oid = 'reports'::regclass")
            rls_enabled = cur.fetchone()[0]
            cur.execute("SET ROLE clinical_app")
            cur.execute("SELECT current_user")
            assert cur.fetchone()[0] == "clinical_app"
        try:
            refusal = _refuse_if_row_level_security_would_hide_reports(conn)
        finally:
            conn.rollback()
        assert rls_enabled is True
        assert refusal is not None and "row-level security" in refusal


class TestItWritesNothingAndPrintsNoContent:
    def test_no_row_is_written_and_no_audit_row_is_made(self, conn, owner_dsn, finalised, capsys):
        before = {
            "audit": _count(conn, "SELECT count(*) FROM audit_log"),
            "reports": _count(conn, "SELECT md5(string_agg(r::text, '|' ORDER BY id)) FROM reports r"),
            "claims": _count(conn, "SELECT md5(string_agg(c::text, '|' ORDER BY id)) FROM reviewer_claims c"),
            "xid": _count(conn, "SELECT count(*) FROM pg_stat_activity WHERE state = 'idle in transaction'"),
        }
        before_integrity_rows = _count(conn, "SELECT count(*) FROM audit_log WHERE action = 'report_integrity_verified'")
        _run(capsys, "verify-reports")
        _run(capsys, "verify-reports", "--json")
        after = {
            "audit": _count(conn, "SELECT count(*) FROM audit_log"),
            "reports": _count(conn, "SELECT md5(string_agg(r::text, '|' ORDER BY id)) FROM reports r"),
            "claims": _count(conn, "SELECT md5(string_agg(c::text, '|' ORDER BY id)) FROM reviewer_claims c"),
            "xid": _count(conn, "SELECT count(*) FROM pg_stat_activity WHERE state = 'idle in transaction'"),
        }
        assert after == before  # (finalising the fixture report itself wrote a report_integrity_verified row; the command added none)
        assert _count(conn, "SELECT count(*) FROM audit_log WHERE action = 'report_integrity_verified'") == before_integrity_rows

    def test_the_connection_is_a_read_only_transaction_the_database_itself_refuses_a_write(
        self, conn, owner_dsn, finalised, monkeypatch, capsys
    ):

        def sneaky(connection, org_id=None):
            connection.execute("UPDATE reports SET retention_days = 1 WHERE id = %s", (finalised,))
            return {"consistent": True, "problems": [], "counts": {}, "scope": {"org_id": "x"}, "schema": "x"}

        monkeypatch.setattr(maintenance, "verify_reports", sneaky)
        code, _, err = _run(capsys, "verify-reports")
        assert code == 4 and "SQLSTATE 25006" in err  # 25006 = read_only_sql_transaction: refused by the database, reported as a database error
        assert _count(conn, "SELECT count(*) FROM reports WHERE retention_days = 1") == 0

    def test_no_report_content_is_printed_even_when_everything_is_damaged(self, conn, owner_dsn, finalised, capsys, tmp_path):
        _damage(
            conn,
            "UPDATE interpretations SET run_document = run_document || '{\"zz_marker\": \"TAMPER-MARKER-9f3a\"}'::jsonb "
            "WHERE id = (SELECT interpretation_id FROM reports WHERE id = %s)",
            (finalised,),
        )
        _damage(conn, "UPDATE reviewer_claims SET reason = 'ALTERED-REASON-7c1e' WHERE report_id = %s", (finalised,))
        target = tmp_path / "out.json"
        outputs = []
        for argv in (("verify-reports",), ("verify-reports", "--json"), ("verify-reports", "--json-out", str(target))):
            code, out, err = _run(capsys, *argv)
            assert code == 1
            outputs.append(out + err)
        outputs.append(target.read_text(encoding="utf-8"))
        with conn.cursor() as cur:
            cur.execute("SELECT run_document::text FROM interpretations LIMIT 1")
            document_text = cur.fetchone()[0]
        conn.commit()
        for text in outputs:
            for forbidden in ("TAMPER-MARKER-9f3a", "ALTERED-REASON-7c1e", CLAIM_TEXT, document_text[:60]):
                assert forbidden not in text
            # what IS printed: identifiers (uuid), fixed phrases and counts
            assert str(finalised) in text
        assert not re.search(r"postgresql://|password", "".join(outputs), re.IGNORECASE)

    def test_the_verify_path_in_the_source_has_no_write_and_no_commit(self):
        tree = ast.parse((ROOT / "clinical" / "maintenance.py").read_text(encoding="utf-8"))
        source = (ROOT / "clinical" / "maintenance.py").read_text(encoding="utf-8")
        for name in ("verify_reports", "_run_verify_reports", "_refuse_if_row_level_security_would_hide_reports", "_print_verify_summary"):
            fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
            text = ast.get_source_segment(source, fn) or ""
            assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE|ALTER|DROP|CREATE)\b", text.upper()), name
            assert ".commit()" not in text, name
            assert "verify_report_integrity" not in text  # the audited application call is deliberately not used
        assert "connection.read_only = True" in source


class TestDocumented:
    def test_the_runbook_names_the_command_as_the_post_restore_step(self):
        text = (ROOT / "docs" / "review" / "DISASTER_RECOVERY_RUNBOOK.md").read_text(encoding="utf-8")
        assert "python -m clinical.maintenance verify-reports" in text
        assert "--json-out" in text and "CLINICAL_BOOTSTRAP_DSN" in text
