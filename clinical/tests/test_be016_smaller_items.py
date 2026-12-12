"""Smaller backend items: rollback scripts for the older migrations that can be undone safely, the roll-forward-only policy for the rest, a log-retention check that
chooses no number, and a bundle-signing interface with no key."""

import datetime as dt
import hashlib
import hmac
import json
import pathlib

import pytest

from clinical import bundle_signing, log_retention_check, migrate

ROOT = pathlib.Path(__file__).resolve().parents[2]
ROLLBACKS = ROOT / "clinical" / "migrations_rollback"

# Migrations below 0014 with NO rollback script, and why. Restoring the pre-migration backup is the rollback for each (docs/india_readiness/42_ROLLBACK_AND_SMALLER_ITEMS.md).
ROLL_FORWARD_ONLY = {
    1: "creates the migration history table itself",
    2: "the baseline schema; undoing it drops every clinical table",
    3: "creates the report retraction tables; undoing it deletes retraction records, which are clinical evidence",
    4: "adds a unique constraint and a foreign key that later migrations and the application reference",
    5: "replaces a vocabulary check constraint; the previous one would reject rows written since",
    7: "adds a unique constraint that later composite foreign keys depend on; it cannot be dropped once they exist",
    10: "creates the call set tables and functions; undoing it deletes submitted genomic call sets",
    13: "adds org_id columns and composite keys across the schema; later objects depend on them and undoing it is not a safe script",
}
WITH_ROLLBACK = {6: "totp_last_used_step", 8: "tests_org_active_name_unique", 9: "release_events_portal_once", 11: "consents_patient_scope_latest", 12: "report_retractions_one_per_report"}


class TestRollbackPolicy:
    def test_every_older_migration_has_a_rollback_or_a_stated_reason_and_never_both(self):
        for m in migrate.discover():
            if m.version >= 14:
                continue
            has = (ROLLBACKS / f"{m.path.stem}.rollback.sql").is_file()
            assert has != (m.version in ROLL_FORWARD_ONLY), (m.name, has)
            assert has == (m.version in WITH_ROLLBACK), m.name
        assert all(len(reason) >= 20 for reason in ROLL_FORWARD_ONLY.values())

    def test_a_rollback_changes_no_row_and_only_drops_what_its_migration_added(self):
        for version in WITH_ROLLBACK:
            text = next(ROLLBACKS.glob(f"{version:04d}_*.rollback.sql")).read_text(encoding="utf-8")
            statements = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("--")]
            assert statements and all(ln.upper().startswith(("DROP INDEX IF EXISTS", "ALTER TABLE USERS DROP COLUMN IF EXISTS")) for ln in statements), version
            for banned in ("DELETE", "TRUNCATE", "UPDATE", "DROP TABLE", "CASCADE"):
                assert banned not in " ".join(statements).upper(), (version, banned)

    def test_on_a_real_database_each_rollback_removes_what_it_says_and_a_repeat_is_harmless(self):
        from clinical.tests.migration_db import connect, scratch_database

        def present(conn, name):
            return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{name}",)).fetchone()[0]

        with scratch_database("be016_rb") as dsn, connect(dsn) as conn:
            migrate.migrate(conn)
            conn.commit()
            assert conn.execute("SELECT count(*) FROM pg_attribute WHERE attrelid = 'public.users'::regclass AND attname = 'totp_last_used_step' AND NOT attisdropped").fetchone()[0] == 1
            for version, marker in WITH_ROLLBACK.items():
                if version != 6:
                    assert present(conn, marker), marker
            for version in WITH_ROLLBACK:
                script = next(ROLLBACKS.glob(f"{version:04d}_*.rollback.sql")).read_text(encoding="utf-8")
                conn.execute(script)
                conn.commit()
                conn.execute(script)  # IF EXISTS: a repeat does nothing
                conn.commit()
            assert conn.execute("SELECT count(*) FROM pg_attribute WHERE attrelid = 'public.users'::regclass AND attname = 'totp_last_used_step' AND NOT attisdropped").fetchone()[0] == 0
            for version, marker in WITH_ROLLBACK.items():
                if version != 6:
                    assert not present(conn, marker), marker
            for still_there in ("amendments_one_successor", "amendments_one_first_per_original"):
                assert not present(conn, still_there)  # 0012 dropped all three


class TestLogRetentionCheck:
    NOW = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)

    def test_no_number_is_chosen_by_the_code(self):
        assert log_retention_check.configured_days({}) is None and log_retention_check.configured_days({"CLINICAL_LOG_RETENTION_DAYS": " "}) is None
        report = log_retention_check.evaluate(None, self.NOW - dt.timedelta(days=900), [], self.NOW)
        assert report["status"] == "not_configured" and report["configured_days"] is None and log_retention_check.exit_code(report) == 2

    @pytest.mark.parametrize("bad", ["0", "-5", "abc", "1.5", "99999", "180 days"])
    def test_a_set_but_unusable_value_is_an_error_not_silently_unset(self, bad):
        with pytest.raises(ValueError):
            log_retention_check.configured_days({"CLINICAL_LOG_RETENTION_DAYS": bad})

    def test_the_states(self):
        young = log_retention_check.evaluate(100, self.NOW - dt.timedelta(days=10), [], self.NOW)
        assert young["status"] == "configured_unproven" and young["holds_full_period"] is None and log_retention_check.exit_code(young) == 0
        old = log_retention_check.evaluate(100, self.NOW - dt.timedelta(days=150), [], self.NOW)
        assert old["status"] == "configured_holds" and old["holds_full_period"] is True
        empty = log_retention_check.evaluate(100, None, [], self.NOW)
        assert empty["status"] == "configured_unproven" and empty["oldest_entry_age_days"] is None
        deletable = log_retention_check.evaluate(100, self.NOW - dt.timedelta(days=150), ["clinical_retention"], self.NOW)
        assert deletable["status"] == "deletable" and log_retention_check.exit_code(deletable) == 1 and deletable["roles_that_can_delete_audit_log"] == ["clinical_retention"]

    def test_on_a_real_database_no_application_role_can_delete_the_audit_log(self):
        from clinical.tests.migration_db import connect, scratch_database

        with scratch_database("be016_log") as dsn, connect(dsn) as conn:
            migrate.migrate(conn)
            conn.commit()
            oldest, roles = log_retention_check.collect(conn)
            assert roles == [], roles
            assert oldest is None or oldest.tzinfo is not None

    def test_the_command_refuses_without_a_dsn_and_never_prints_the_value(self, capsys):
        assert log_retention_check.main([], env={"CLINICAL_LOG_RETENTION_DAYS": "180"}) == 2
        assert log_retention_check.main([], env={"CLINICAL_LOG_RETENTION_DAYS": "x", "CLINICAL_BOOTSTRAP_DSN": "postgresql://u:topsecret@h/d"}) == 2
        out = capsys.readouterr()
        assert "topsecret" not in out.out + out.err
        assert log_retention_check.main([], env={"CLINICAL_BOOTSTRAP_DSN": "postgresql://u:topsecret@127.0.0.1:1/d"}) == 2
        assert "topsecret" not in capsys.readouterr().err


class _TestOnlyHmacSigner:
    """TEST ONLY. A throwaway HMAC with a made-up key, to prove the interface; it is not a signing scheme anyone should use."""

    key_id, algorithm = "test-only", "hmac-sha256"

    def sign(self, digest: bytes) -> bytes:
        return hmac.new(b"not-a-real-key", digest, hashlib.sha256).digest()


class TestBundleSigningInterface:
    BASE = {"bundle": {"a": 1}, "sha256": hashlib.sha256(b"x").hexdigest()}

    def test_with_no_signer_the_bundle_is_unsigned_and_says_why(self):
        out = bundle_signing.apply(self.BASE, None)
        assert out["signed"] is False and out["signature"] is None and out["unsigned_reason"] and out["sha256"] == self.BASE["sha256"]

    def test_a_signer_adds_a_signature_over_the_digest_only(self):
        out = bundle_signing.apply(self.BASE, _TestOnlyHmacSigner())
        assert out["signed"] is True and out["signature"]["key_id"] == "test-only" and "unsigned_reason" not in out
        import base64

        expected = hmac.new(b"not-a-real-key", bytes.fromhex(self.BASE["sha256"]), hashlib.sha256).digest()
        assert base64.b64decode(out["signature"]["value_b64"]) == expected

    @pytest.mark.parametrize("failure", ["raises", "empty"])
    def test_a_failing_signer_leaves_the_bundle_unsigned_never_half_signed(self, failure):
        class Bad(_TestOnlyHmacSigner):
            def sign(self, digest):
                if failure == "raises":
                    raise RuntimeError("kms down: secret-detail")
                return b""

        out = bundle_signing.apply(self.BASE, Bad())
        assert out["signed"] is False and out["signature"] is None and "secret-detail" not in json.dumps(out)

    def test_nothing_in_the_application_constructs_a_signer_or_reads_a_key_for_it(self):
        text = (ROOT / "clinical" / "bundle_signing.py").read_text(encoding="utf-8")
        for banned in ("os.environ", "open(", "getenv", "boto3", "hvac"):
            assert banned not in text.split('"""', 2)[2], banned
        route = (ROOT / "clinical" / "review_endpoints.py").read_text(encoding="utf-8")
        assert "dao.export_breach_evidence_bundle(session, _target(incident_id))" in route  # the route passes no signer
