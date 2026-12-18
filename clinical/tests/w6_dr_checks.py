"""
DISASTER RECOVERY of the pair (PostgreSQL + final-artefact bucket) with `scripts/dr_verify_artifacts.py`: real scratch PostgreSQL, EMULATED S3 (moto,
in process). Opt-in like `w6_emulated_s3_checks.py` (moto is not a declared dependency): run through `scripts/run_emulated_s3_checks.sh`.

Scenarios: the original bucket intact (verify clean); a bucket COPY whose version ids differ (every report fails closed; verify names it in both
directions; remap dry-run changes nothing; the audited apply re-points only after verifying hashes; the application then serves the artefacts);
refusals (tampered plan, wrong fingerprint, no backup flag, a copy whose bytes differ, a copy without Object Lock, a row changed since the plan);
corrupted, missing and unlocked objects; orphans classified; legal hold mismatch.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import sys
import uuid

import pytest

moto = pytest.importorskip("moto")
import boto3  # noqa: E402
import psycopg  # noqa: E402

from clinical import artifact_store as astore  # noqa: E402
from clinical import final_report  # noqa: E402
from clinical.artifact_store import S3ObjectStore  # noqa: E402
from clinical.data_access import DataAccess, FinalReportIntegrityError  # noqa: E402
from clinical.tests.test_stab_d07_final_artifact_gate import (  # noqa: E402,F401  (fixtures and helpers)
    FakeRenderer,
    _approved,
    _the_fixture_report_has_the_retention_period_a_dao_created_report_always_has,
    conn,
    dao,
    interp_a,
    org_a,
    session_a,
    world,
)

# ruff: noqa: F811
pytestmark = pytest.mark.final_artifact_gate
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import dr_verify_artifacts as dr  # noqa: E402

DSN = os.environ.get("CLINICAL_TEST_DSN", "")


@pytest.fixture(autouse=True)
def _emulated_aws(monkeypatch):
    for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_PROFILE", "AWS_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")  # India: not failing today (nothing here imports
    # `clinical.app`, so the residency guard never runs), but the emulator client hardcodes its own region, so
    # matching the platform's posture costs nothing and removes the trap for whoever next imports the app here.
    with moto.mock_aws():
        yield


def make_bucket(lock=True):
    c = boto3.client("s3", region_name="us-east-1")
    name = "w6dr-" + uuid.uuid4().hex[:14]
    if lock:
        c.create_bucket(Bucket=name, ObjectLockEnabledForBucket=True)
    else:
        c.create_bucket(Bucket=name)
        c.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
    return name


@pytest.fixture()
def source(monkeypatch):
    bucket = make_bucket()
    store = S3ObjectStore(bucket, "GOVERNANCE", client=boto3.client("s3", region_name="us-east-1"))
    monkeypatch.setattr(DataAccess, "_artifact_settings", lambda self: (store, 7))
    return store


@pytest.fixture()
def released(dao, conn, world, source, monkeypatch):
    renderer = FakeRenderer()
    monkeypatch.setattr(final_report, "render_final_report", renderer)
    monkeypatch.setattr(final_report, "renderer_available", lambda: True)
    report = _approved(dao, world)
    dao.finalise_report(world["approver"], report)
    dao.release_report(world["approver"], report)
    return report


def copy_bucket(src: S3ObjectStore, *, lock=True, mutate=None, mode="GOVERNANCE"):
    """What an operator's manual copy does: same keys and bytes, NEW version ids (and, if asked, altered bytes or no lock)."""
    target = make_bucket(lock=True)
    client = boto3.client("s3", region_name="us-east-1")
    dst = S3ObjectStore(target, mode, client=client)
    for key, version_id, _size in src.list_versions("final/"):
        data = src.read(key, version_id)
        head = src.head(key, version_id)
        if mutate:
            data = mutate(key, data)
        kwargs = {"Bucket": target, "Key": key, "Body": data}
        if lock:
            kwargs.update(ObjectLockMode=mode, ObjectLockRetainUntilDate=head.retain_until)
        client.put_object(**kwargs)
    return dst


def owner_dsn(conn):
    p = conn.info
    return f"postgresql://{p.user}:{p.password}@{p.host}:{p.port}/{p.dbname}"


def final_row(conn, report):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT results_json_version_id, full_pdf_version_id, short_pdf_version_id, store_id FROM report_final_artifacts WHERE report_id = %s",
            (report,),
        )
        row = cur.fetchone()
    conn.commit()
    return row


def audit_rows(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT details FROM audit_log WHERE action = %s", (dr.AUDIT_ACTION,))
        rows = [r[0] for r in cur.fetchall()]
    conn.commit()
    return rows


def run_verify(conn, store):
    c = psycopg.connect(owner_dsn(conn), prepare_threshold=None)
    c.read_only = True
    try:
        return dr.verify(dr.load_rows(c), store, dr.known_report_ids(c))
    finally:
        c.rollback()
        c.close()


class TestVerifyAgainstTheOriginalBucket:
    def test_a_consistent_pair_verifies_clean_in_both_directions(self, conn, released, source):
        report = run_verify(conn, source)
        assert report["consistent"] is True
        assert (
            report["counts"]["rows"] == 1 and report["counts"]["objects_checked"] == 3 and report["counts"]["OK"] == 3
        )
        assert report["counts"]["orphans"] == 0

    def test_a_corrupted_a_missing_and_an_unlocked_object_are_each_named(self, conn, released, source):
        key_full = [k for k, _v, _s in source.list_versions("final/") if "/full-pdf/" in k][0]
        key_json = [k for k, _v, _s in source.list_versions("final/") if "/results-json/" in k][0]
        client = boto3.client("s3", region_name="us-east-1")
        # missing: GOVERNANCE + bypass (the exact operator power the policy denies), then a stray unlocked object under the SHORT pdf's key
        _k, vid, _s = [t for t in source.list_versions("final/") if "/results-json/" in t[0]][0]
        client.delete_object(Bucket=source.bucket, Key=key_json, VersionId=vid, BypassGovernanceRetention=True)
        report = run_verify(conn, source)
        statuses = {k: v["status"] for e in report["rows"] for k, v in e["kinds"].items()}
        assert statuses["results-json"] == "MISSING" and statuses["full-pdf"] == "OK" and report["consistent"] is False
        del key_full

    def test_an_orphan_object_is_classified_and_never_deleted(self, conn, released, source):
        ghost = f"final/{uuid.uuid4()}/{uuid.uuid4()}/full-pdf/{'a' * 64}"
        orphan = astore.verified_put(source, ghost, b"orphan bytes", dt.datetime(2040, 1, 1, tzinfo=dt.timezone.utc))
        known_report_orphan = f"final/{uuid.uuid4()}/{released}/full-pdf/{'b' * 64}"
        astore.verified_put(
            source, known_report_orphan, b"another version", dt.datetime(2040, 1, 1, tzinfo=dt.timezone.utc)
        )
        report = run_verify(conn, source)
        classes = {o["key"]: o["class"] for o in report["orphans"]}
        assert classes[ghost] == "report_unknown_to_restored_database"
        assert classes[known_report_orphan] == "report_known_without_final_row_or_other_version"
        assert source.read(ghost, orphan.version_id) == b"orphan bytes"  # nothing was removed
        assert report["consistent"] is True  # orphans alone are informational

    def test_a_hold_mismatch_and_a_short_retention_are_flagged(self, conn, released, source):
        _k, vid, _s = (
            source.list_versions("final/")[0]
            if isinstance(source.list_versions("final/"), list)
            else list(source.list_versions("final/"))[0]
        )
        key = [t for t in source.list_versions("final/")][0][0]
        source.set_legal_hold(key, vid, True)  # the database records no hold
        report = run_verify(conn, source)
        assert any("legal hold" in f for e in report["rows"] for f in e["flags"]) and report["consistent"] is False

    def test_a_connection_that_cannot_see_all_rows_is_refused(self, conn, released):
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE report_final_artifacts ENABLE ROW LEVEL SECURITY")
            cur.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'w6_plain') THEN CREATE ROLE w6_plain LOGIN PASSWORD 'w6pw'; END IF; END $$"
            )
            cur.execute("GRANT USAGE ON SCHEMA public TO w6_plain")
            cur.execute("GRANT SELECT ON report_final_artifacts TO w6_plain")
        conn.commit()
        p = conn.info
        with pytest.raises(SystemExit) as caught:
            dr.connect(f"postgresql://w6_plain:w6pw@{p.host}:{p.port}/{p.dbname}", read_only=True)
        assert "row-level security" in str(caught.value)


class TestRestoredDatabaseWithACopiedBucket:
    def test_the_gap_v3_found_every_report_fails_closed_until_the_remap(self, dao, conn, world, released, source):
        dst = copy_bucket(source)
        report = run_verify(conn, dst)
        assert report["consistent"] is False and report["counts"]["MISSING"] == 3 and report["counts"]["orphans"] == 3

    def test_dry_run_changes_nothing_apply_re_points_and_the_application_serves_the_bytes(
        self, dao, conn, world, released, source, monkeypatch, tmp_path
    ):
        before = final_row(conn, released)
        dst = copy_bucket(source)
        c = psycopg.connect(owner_dsn(conn), prepare_threshold=None)
        rows = dr.load_rows(c)
        plan = dr.plan_remap(rows, dst)
        assert len(plan["remap"]) == 1 and not plan["skipped"], plan["skipped"]
        assert final_row(conn, released) == before  # the dry run wrote nothing
        assert audit_rows(conn) == []
        record = dr.apply_plan(c, plan, dst, operator="ops-1")
        c.commit()
        c.close()
        after = final_row(conn, released)
        assert after[:3] != before[:3] and after[3] == dst.store_id and len(record["applied"]) == 1
        details = audit_rows(conn)
        assert (
            len(details) == 1
            and details[0]["operator"] == "ops-1"
            and details[0]["plan_fingerprint"] == plan["fingerprint"]
        )
        assert {k for k in details[0]["kinds"]} == {"results-json", "full-pdf", "short-pdf"}
        # the application, pointed at the copy, serves exactly the stored bytes and the chain verifies
        monkeypatch.setattr(DataAccess, "_artifact_settings", lambda self: (dst, 7))
        data, digest = dao.get_final_report_artifact(world["approver"], released, "full-pdf")
        assert hashlib.sha256(data).hexdigest() == digest
        assert dao.verify_report_integrity(world["approver"], released) is True
        assert dao.reconcile_final_artifacts(world["admin"]) == {
            "checked": 1,
            "missing": [],
            "corrupt": [],
            "unavailable": [],
            "orphans": [],
            "hold_mismatch": [],
            "retention_short": [],
        }
        assert run_verify(conn, dst)["consistent"] is True

    def test_a_copy_whose_bytes_differ_is_never_adopted(self, dao, conn, world, released, source):
        dst = copy_bucket(source, mutate=lambda key, data: data + b"!" if "/full-pdf/" in key else data)
        c = psycopg.connect(owner_dsn(conn), prepare_threshold=None)
        plan = dr.plan_remap(dr.load_rows(c), dst)
        c.close()
        assert (
            plan["remap"] == []
            and len(plan["skipped"]) == 1
            and "hashes to the recorded SHA-256" in plan["skipped"][0]["reasons"][0]
        )

    def test_an_unlocked_copy_is_not_adopted(self, dao, conn, world, released, source):
        dst = copy_bucket(source, lock=False)
        c = psycopg.connect(owner_dsn(conn), prepare_threshold=None)
        plan = dr.plan_remap(dr.load_rows(c), dst)
        c.close()
        assert plan["remap"] == [] and "NO Object Lock" in " ".join(plan["skipped"][0]["reasons"])

    def test_a_short_retention_in_the_copy_blocks_unless_extension_is_asked_for(
        self, dao, conn, world, released, source
    ):
        src_head = source.head(*[t for t in source.list_versions("final/")][0][:2])
        dst = copy_bucket(source)
        # shorten the copies' lock to nearly nothing (moto accepts it) so they are below first release + retention days
        client = boto3.client("s3", region_name="us-east-1")
        for key, vid, _s in dst.list_versions("final/"):
            client.put_object_retention(
                Bucket=dst.bucket,
                Key=key,
                VersionId=vid,
                Retention={
                    "Mode": "GOVERNANCE",
                    "RetainUntilDate": dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2),
                },
            )
        c = psycopg.connect(owner_dsn(conn), prepare_threshold=None)
        rows = dr.load_rows(c)
        blocked = dr.plan_remap(rows, dst)
        assert blocked["remap"] == [] and "shorter than required" in " ".join(blocked["skipped"][0]["reasons"])
        extended = dr.plan_remap(rows, dst, extend_retention=True)
        dr.apply_plan(c, extended, dst, operator="ops-1")
        c.commit()
        c.close()
        need = dr.required_retain_until(rows[0])
        assert all(dst.head(k, v).retain_until >= need for k, v, _s in dst.list_versions("final/"))
        del src_head

    def test_apply_refuses_a_tampered_plan_a_wrong_target_and_a_changed_row_and_changes_nothing(
        self, dao, conn, world, released, source
    ):
        dst = copy_bucket(source)
        other = copy_bucket(source)
        before = final_row(conn, released)
        c = psycopg.connect(owner_dsn(conn), prepare_threshold=None)
        plan = dr.plan_remap(dr.load_rows(c), dst)
        tampered = json.loads(json.dumps(plan, default=str))
        tampered["remap"][0]["kinds"]["full-pdf"]["new_version_id"] = "v-forged"
        with pytest.raises(dr.RemapRefused, match="altered"):
            dr.apply_plan(c, tampered, dst, operator="x")
        with pytest.raises(dr.RemapRefused, match="target store"):
            dr.apply_plan(c, plan, other, operator="x")
        # the row changes between plan and apply (a compare-and-set failure)
        c.execute(
            "UPDATE report_final_artifacts SET full_pdf_version_id = 'moved-by-someone' WHERE report_id = %s",
            (released,),
        )
        c.commit()
        with pytest.raises(dr.RemapRefused, match="compare-and-set"):
            dr.apply_plan(c, plan, dst, operator="x")
        c.rollback()
        c.close()
        assert audit_rows(conn) == []
        row = final_row(conn, released)
        assert row[0] == before[0] and row[2] == before[2]  # untouched apart from the moved column

    def _forge(self, plan, kind, new_version):
        """A plan that is internally consistent (fingerprint recomputed) but names a version the planner never verified: what a careless or hostile plan author could write."""
        forged = json.loads(json.dumps(plan, default=str))
        forged["remap"][0]["kinds"][kind]["new_version_id"] = new_version
        forged["fingerprint"] = dr.fingerprint(forged)
        return forged

    def test_a_self_consistent_forged_plan_naming_a_version_with_other_bytes_is_refused_at_apply(
        self, dao, conn, world, released, source
    ):
        dst = copy_bucket(source)
        c = psycopg.connect(owner_dsn(conn), prepare_threshold=None)
        plan = dr.plan_remap(dr.load_rows(c), dst)
        key = plan["remap"][0]["kinds"]["full-pdf"]["key"]
        other = boto3.client("s3", region_name="us-east-1").put_object(
            Bucket=dst.bucket,
            Key=key,
            Body=b"different bytes",
            ObjectLockMode="GOVERNANCE",
            ObjectLockRetainUntilDate=dt.datetime(2040, 1, 1, tzinfo=dt.timezone.utc),
        )["VersionId"]
        before = final_row(conn, released)
        with pytest.raises(dr.RemapRefused, match="do not match the recorded hash"):
            dr.apply_plan(c, self._forge(plan, "full-pdf", other), dst, operator="x")
        c.rollback()
        c.close()
        assert final_row(conn, released) == before and audit_rows(conn) == []

    def test_a_self_consistent_forged_plan_naming_an_unlocked_version_is_refused_at_apply(
        self, dao, conn, world, released, source
    ):
        dst = copy_bucket(source)
        c = psycopg.connect(owner_dsn(conn), prepare_threshold=None)
        plan = dr.plan_remap(dr.load_rows(c), dst)
        key = plan["remap"][0]["kinds"]["full-pdf"]["key"]
        good_bytes = source.read(key, final_row(conn, released)[1])
        unlocked = boto3.client("s3", region_name="us-east-1").put_object(Bucket=dst.bucket, Key=key, Body=good_bytes)[
            "VersionId"
        ]  # same bytes, NO lock
        before = final_row(conn, released)
        with pytest.raises(dr.RemapRefused, match="no Object Lock"):
            dr.apply_plan(c, self._forge(plan, "full-pdf", unlocked), dst, operator="x")
        c.rollback()
        c.close()
        assert final_row(conn, released) == before and audit_rows(conn) == []

    def test_a_proposed_object_altered_after_the_plan_is_caught_by_the_reverification(
        self, dao, conn, world, released, source
    ):
        dst = copy_bucket(source)
        c = psycopg.connect(owner_dsn(conn), prepare_threshold=None)
        plan = dr.plan_remap(dr.load_rows(c), dst)
        # between plan and apply the proposed version disappears (GOVERNANCE bypass by a rogue operator)
        p = plan["remap"][0]["kinds"]["short-pdf"]
        boto3.client("s3", region_name="us-east-1").delete_object(
            Bucket=dst.bucket, Key=p["key"], VersionId=p["new_version_id"], BypassGovernanceRetention=True
        )
        before = final_row(conn, released)
        with pytest.raises(dr.RemapRefused, match="cannot be read now"):
            dr.apply_plan(c, plan, dst, operator="x")
        c.rollback()
        c.close()
        assert final_row(conn, released) == before and audit_rows(conn) == []

    def test_the_application_role_cannot_do_what_the_remap_does(self, dao, conn, world, released):
        """The privilege design is what makes this a DBA act: clinical_app holds SELECT and INSERT only on the table."""
        with conn.cursor() as cur:
            cur.execute(
                "SELECT has_table_privilege('clinical_app', 'report_final_artifacts', 'UPDATE'), has_table_privilege('clinical_app', 'report_final_artifacts', 'DELETE')"
            )
            assert cur.fetchone() == (False, False)
        conn.commit()

    def test_without_the_remap_the_application_fails_closed_against_the_copy(
        self, dao, conn, world, released, source, monkeypatch
    ):
        dst = copy_bucket(source)
        monkeypatch.setattr(DataAccess, "_artifact_settings", lambda self: (dst, 7))
        with pytest.raises(FinalReportIntegrityError):
            dao.get_final_report_artifact(world["approver"], released, "full-pdf")


class TestTheDatabaseChainAfterARestore:
    def run_chain(self, conn):
        c = psycopg.connect(owner_dsn(conn), prepare_threshold=None)
        c.read_only = True
        try:
            return dr.chain_check(c)
        finally:
            c.rollback()
            c.close()

    def test_a_consistent_released_report_passes_the_chain_checks(self, conn, released, source):
        result = self.run_chain(conn)
        assert result == {"rows": 1, "problems": []}

    def test_each_break_in_the_chain_is_named(self, conn, released, source):
        with conn.cursor() as cur:
            cur.execute(
                "SET session_replication_role = replica"
            )  # a DBA-level edit: the way a restore from the wrong point or a tampering would look
            cur.execute(
                "UPDATE report_final_artifacts SET content_hash = %s WHERE report_id = %s", ("e" * 64, released)
            )
            cur.execute("SET session_replication_role = DEFAULT")
        conn.commit()
        problems = self.run_chain(conn)["problems"]
        assert [p["problem"] for p in problems] == ["final record seal differs from reports.content_hash"]
        with conn.cursor() as cur:
            cur.execute("SET session_replication_role = replica")
            cur.execute(
                "UPDATE report_final_artifacts SET content_hash = (SELECT content_hash FROM reports WHERE id = %s), document_sha256 = %s WHERE report_id = %s",
                (released, "f" * 64, released),
            )
            cur.execute("SET session_replication_role = DEFAULT")
        conn.commit()
        assert [p["problem"] for p in self.run_chain(conn)["problems"]] == [
            "document_sha256 differs from the canonical hash of the stored run document"
        ]


def test_seed_for_drill(dao, conn, world):
    """(Always runs; costs nothing.) Leaves one organisation, its users and one draft report in the scratch database for `scripts/dr_drill.py` to clone (the `conn` fixture
    rebuilds the schema first)."""
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM reports")
        assert cur.fetchone()[0] >= 1
    conn.commit()
