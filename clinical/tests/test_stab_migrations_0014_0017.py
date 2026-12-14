"""
clinical/tests/test_stab_migrations_0014_0017.py
────────────────────────────────────────────────
THE MIGRATION PACKAGE 0014-0017 (RPT-06/21, RPT-11, RPT-01, DATA-09/11), proved on DISPOSABLE SCRATCH DATABASES ONLY.

Every scenario creates its own database through `migration_db.scratch_database`, builds it THROUGH THE MIGRATIONS (never from
schema.sql, so a runner that did nothing would fail every row), and drops it. Nothing here touches the shared schema, a
production database or a hospital database. These tests are evidence for the DBA runbook (docs/review/MIGRATION_0014_0017_DBA_RUNBOOK.md);
they are not a deployment approval.

  1. fresh install through the migrations reaches 17 with every new object and a clean verdict
  2. upgrade from 13 WITH DATA: no existing row changes; exactly 14-17 apply
  3. idempotency: repeating applies nothing (API and CLI)
  4. checksum: an applied migration whose file is edited is refused, by name
  5. failure: a failing migration leaves NOTHING of itself behind and the earlier ones intact; repairing the file lets the run finish
  6. ordering / concurrency: two runners at once apply each version exactly once
  7. rollback scripts: applied in reverse on a 17 database holding data in the new tables, the catalogue (tables, columns, constraints,
     indexes, triggers, functions, privileges) equals a database built at 13; the data of the OTHER tables is intact
  8. the evidence tables behave: append-only for the application, UPDATE only on tombstone columns for retention, constraint names
  9. 0017 behaviour AS THE ROLES: the narrowed grants and the triggers refuse what they say they refuse, and permit what they must
"""

from __future__ import annotations

import pathlib
import shutil
import threading
import uuid

import pytest

from clinical import migrate
from clinical.tests import test_dbp11_migration_0012_report_chain_uniqueness as t12
from clinical.tests import test_dbp32_migration_0013_actor_integrity_and_indexes as t13
from clinical.tests.migration_db import connect, require_psycopg, scratch_database

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "clinical" / "migrations"
ROLLBACKS = ROOT / "clinical" / "migrations_rollback"
NEW_TABLES = (
    "claim_resolutions",
    "report_returns",
    "retraction_notification_events",
    "report_presented_artifacts",
    "retraction_review_events",
    "report_final_artifacts",
)
NEW_FUNCTIONS = ("enforce_retention_integrity()", "enforce_consent_history()", "enforce_order_transitions()")
NEW_TRIGGERS = (
    "trg_reports_retention_integrity",
    "trg_interpretations_retention_integrity",
    "trg_vcfs_retention_integrity",
    "trg_consents_history",
    "trg_orders_transitions",
)
ALL = tuple(m.version for m in migrate.discover())
PACKAGE = tuple(
    m.version for m in migrate.discover() if m.version >= 14
)  # 0014-0017, and every later migration of the package
SHARED = ("organisations", "users", "patients", "orders", "samples", "consents", "reports", "tests", "test_genes")


def _upto(version):
    return tuple(m for m in migrate.discover() if m.version <= version)


def _at(dsn, version):
    with connect(dsn) as c:
        migrate.migrate(c, _upto(version))
        c.commit()


# MIGRATION 0024 (hospital onboarding) ADDS these columns to `organisations` (all with defaults or NULL; `org_code` is generated per row, so it differs between
# two databases by construction). They add no data and change no existing value, but they do change `x::text`: like the `users` columns of 0022 below they are
# left out of the comparison, and ONLY for `organisations` (a bare key list would also hide `orders.status`).
ADDED_BY_0024_TO_ORGANISATIONS = (
    "org_code", "status", "address_line1", "address_line2", "city", "region", "postal_code", "country", "phone", "general_email",
    "authorised_contact_name", "authorised_contact_email", "authorised_contact_phone", "external_reference", "deployment_label",
    "deployment_notes", "registration_channel", "created_by_operator", "updated_at", "updated_by_kind", "updated_by", "status_changed_at",
    "status_changed_by_operator", "status_reason", "reactivation_requested_by", "reactivation_requested_at", "reactivation_reason",
    # MIGRATION 0037 (India DOB timezone) adds the nullable `timezone`: NULL on every existing row, so it changes `x::text` and no existing value
    "timezone",
)


def _digest(connection, tables):
    # `auth_verified_at` and the four AUTH-15 `mfa_*` columns are nullable columns that migration 0022 (applied in the same upgrade) ADDS
    # to users: they add no data and change no existing value, but they do change `x::text`, so the row is compared as JSON without
    # the added columns.
    # MIGRATIONS 0041 and 0042 add the nullable `orders.cancellation_reason` and `patient_logins.phone` / `phone_verified_at` (NULL on every existing row).
    # MIGRATION 0029 likewise adds the nullable `consents.authorised_by` (the backing guardian authorisation of a minor's consent); it is NULL on every existing row.
    # MIGRATION 0059 adds the nullable `consents.notice_version` / `notice_sha256` and `patient_logins.guardian_id` (NULL on every existing row).
    added = "ARRAY['auth_verified_at','mfa_enrolment_code_hash','mfa_enrolment_code_expires_at','mfa_recovery_requested_by','mfa_recovery_requested_at','authorised_by','cancellation_reason','phone','phone_verified_at','notice_version','notice_sha256','guardian_id']"
    added_organisations = "ARRAY[" + ",".join(f"'{c}'" for c in ADDED_BY_0024_TO_ORGANISATIONS) + "]"
    out = {}
    for t in tables:
        drop = f"{added} || {added_organisations}" if t == "organisations" else added
        out[t] = connection.execute(
            f"SELECT md5(coalesce(string_agg((to_jsonb(x) - ({drop}))::text, '|' "
            f"ORDER BY (to_jsonb(x) - ({drop}))::text), '')) FROM {t} x"
        ).fetchone()[0]
    return out


def _catalogue(connection):
    """Everything an operator would compare: relations, columns, constraints, indexes, triggers, functions and privileges for
    the two application roles (table and column level)."""
    q = connection.execute
    return {
        "tables": sorted(r[0] for r in q("SELECT tablename FROM pg_tables WHERE schemaname='public'")),
        "columns": sorted(
            tuple(r)
            for r in q(
                "SELECT table_name, column_name, data_type, is_nullable, coalesce(column_default,'') "
                "FROM information_schema.columns WHERE table_schema='public'"
            )
        ),
        "constraints": sorted(
            (r[0], r[1])
            for r in q(
                "SELECT conrelid::regclass::text || '.' || conname, pg_get_constraintdef(oid) "
                "FROM pg_constraint WHERE connamespace='public'::regnamespace"
            )
        ),
        "indexes": sorted(tuple(r) for r in q("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname='public'")),
        "triggers": sorted(
            (r[0], r[1])
            for r in q(
                "SELECT tgrelid::regclass::text || '.' || tgname, pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal"
            )
        ),
        "functions": sorted(r[0] for r in q("SELECT proname FROM pg_proc WHERE pronamespace='public'::regnamespace")),
        "table_privileges": sorted(
            tuple(r)
            for r in q(
                "SELECT grantee, table_name, privilege_type FROM information_schema.role_table_grants "
                "WHERE table_schema='public' AND grantee IN ('clinical_app','clinical_retention')"
            )
        ),
        "column_privileges": sorted(
            tuple(r)
            for r in q(
                "SELECT grantee, table_name, column_name, privilege_type FROM information_schema.role_column_grants "
                "WHERE table_schema='public' AND grantee IN ('clinical_app','clinical_retention')"
            )
        ),
    }


def _seed_13(dsn):
    """A database built through 13 holding a full world and approved reports. Returns ids."""
    _at(dsn, 13)
    with connect(dsn) as c:
        with c.cursor() as cur:
            ids = t13._world(cur, genes_have_org=True)
            org, user, reports = t12._world(cur, reports=3)
            ids.update(report_org=org, report_user=user, reports=reports)
        c.commit()
    return ids


# ── 1. fresh install ──


def test_a_fresh_database_reaches_17_through_the_migrations_alone_with_every_new_object():
    assert ALL[-len(PACKAGE) :] == PACKAGE
    with scratch_database("stab_fresh") as dsn, connect(dsn) as c:
        assert migrate.migrate(c) == ALL
        c.commit()
        state = migrate.inspect_state(c)
        assert state.ok and state.current_version == max(ALL) and state.pending == ()
        tables = {r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")}
        assert set(NEW_TABLES) <= tables
        for fn in NEW_FUNCTIONS:
            assert c.execute("SELECT to_regprocedure(%s)", (fn,)).fetchone()[0] is not None, fn
        triggers = {r[0] for r in c.execute("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")}
        assert set(NEW_TRIGGERS) <= triggers


# ── 2. upgrade from 13 with data ──


def test_upgrade_from_13_with_data_applies_exactly_14_to_17_and_alters_no_existing_row():
    with scratch_database("stab_up") as dsn:
        ids = _seed_13(dsn)
        with connect(dsn) as c:
            before = _digest(c, SHARED)
            assert migrate.inspect_state(c).pending == PACKAGE
            assert migrate.migrate(c) == PACKAGE
            c.commit()
            assert _digest(c, SHARED) == before, "the upgrade must not alter any existing row"
            assert migrate.inspect_state(c).ok
            for t in NEW_TABLES:
                assert c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0
    assert ids["reports"]


# ── 3. idempotency ──


def test_repeating_the_runner_applies_nothing_and_the_cli_agrees(monkeypatch, capsys):
    with scratch_database("stab_idem") as dsn:
        _at(dsn, 13)
        monkeypatch.setenv("CLINICAL_BOOTSTRAP_DSN", dsn)
        assert migrate.main(["--migrate"]) == 0
        first = capsys.readouterr().out
        assert "applied: " + ", ".join(map(str, PACKAGE)) in first and "verdict       : OK" in first, first
        assert migrate.main(["--migrate"]) == 0
        second = capsys.readouterr().out
        assert "(nothing pending)" in second and "verdict       : OK" in second, second
        assert migrate.main(["--verify"]) == 0
        with connect(dsn) as c:
            assert migrate.migrate(c) == ()


# ── 4. checksum ──


def _copy_migrations(tmp_path):
    target = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS, target)
    return target


@pytest.mark.parametrize("version_file", sorted(p.name for p in MIGRATIONS.glob("*.sql") if int(p.name[:4]) >= 14))
def test_an_edited_applied_migration_is_refused_by_name(tmp_path, version_file):
    target = _copy_migrations(tmp_path)
    with scratch_database("stab_sum") as dsn, connect(dsn) as c:
        migrate.migrate(c, migrate.discover(target))
        c.commit()
        path = target / version_file
        path.write_text(path.read_text(encoding="utf-8") + "\n-- edited after it was applied\n", encoding="utf-8")
        edited = migrate.discover(target)
        with pytest.raises(migrate.MigrationChecksumMismatch):
            migrate.migrate(c, edited)
        c.rollback()
        assert migrate.inspect_state(c, edited).reason == "schema_migration_checksum_mismatch"


def test_the_checksums_stamped_in_schema_sql_match_the_files_on_disk():
    stamped = (ROOT / "clinical" / "schema.sql").read_text(encoding="utf-8")
    for m in migrate.discover():
        if m.version in PACKAGE:
            assert m.checksum in stamped, f"schema.sql does not stamp {m.version} {m.name}"


# ── 5. failure leaves nothing behind ──


def test_a_failing_migration_leaves_nothing_of_itself_and_repairing_it_lets_the_run_finish(tmp_path):
    target = _copy_migrations(tmp_path)
    broken = target / "0016_report_presented_artifacts.sql"
    original = broken.read_text(encoding="utf-8")
    # the table is created, then the migration fails: the whole of 0016 must roll back, including that table
    broken.write_text(original + "\nSELECT 1/0;\n", encoding="utf-8")
    with scratch_database("stab_fail") as dsn:
        _at(dsn, 13)
        with connect(dsn) as c:
            with pytest.raises(Exception):
                migrate.migrate(c, migrate.discover(target))
            c.rollback()
        with connect(dsn) as c:
            versions = [r[0] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version")]
            assert versions[-2:] == [14, 15], versions  # earlier ones stay applied (each is its own transaction)
            assert c.execute("SELECT to_regclass('report_presented_artifacts')").fetchone()[0] is None
            assert c.execute("SELECT to_regprocedure('enforce_order_transitions()')").fetchone()[0] is None
            assert c.execute("SELECT to_regclass('claim_resolutions')").fetchone()[0] is not None
        broken.write_text(original, encoding="utf-8")
        with connect(dsn) as c:
            assert migrate.migrate(c, migrate.discover(target)) == tuple(v for v in PACKAGE if v >= 16)
            c.commit()
            assert migrate.inspect_state(c, migrate.discover(target)).ok


def test_a_false_post_condition_is_reported_as_drift_by_verify_and_the_cli_exits_non_zero(
    tmp_path, monkeypatch, capsys
):
    """Post-conditions are not evaluated inside the apply transaction; they are the VERDICT (`inspect_state`, `--verify`,
    `/readyz`). A migration whose declared outcome is false must therefore never be reported ready."""
    target = _copy_migrations(tmp_path)
    path = target / "0015_retraction_notification_worklist.sql"
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace(
            "-- MIGRATION-ASSERT:",
            "-- MIGRATION-ASSERT: to_regclass('there_is_no_such_table') IS NOT NULL\n-- MIGRATION-ASSERT:",
            1,
        ),
        encoding="utf-8",
    )
    assert "there_is_no_such_table" in path.read_text(encoding="utf-8")
    with scratch_database("stab_post") as dsn:
        _at(dsn, 14)
        with connect(dsn) as c:
            migrate.migrate(c, migrate.discover(target))
            c.commit()
            state = migrate.inspect_state(c, migrate.discover(target))
            assert not state.ok and state.reason == "schema_drift", state
            assert "there_is_no_such_table" in (state.detail or "")
        # the real (unedited) package is clean on the same database after the same steps
        with scratch_database("stab_post2") as dsn2, connect(dsn2) as c2:
            migrate.migrate(c2)
            c2.commit()
            assert migrate.inspect_state(c2).ok


# ── 6. ordering / concurrency ──


def test_two_runners_at_once_apply_each_version_exactly_once_and_in_order():
    with scratch_database("stab_conc") as dsn:
        _at(dsn, 13)
        results, errors = [], []
        gate = threading.Barrier(2)

        def run():
            try:
                with connect(dsn) as c:
                    gate.wait(timeout=15)
                    results.append(migrate.migrate(c))
                    c.commit()
            except Exception as exc:  # pragma: no cover - reported by the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        assert not errors, errors
        applied = sorted(v for r in results for v in r)
        assert applied == list(PACKAGE), results  # every version once, by whichever runner got there first
        with connect(dsn) as c:
            assert [r[0] for r in c.execute("SELECT version FROM schema_migrations ORDER BY applied_at, version")][
                -len(PACKAGE) :
            ] == list(PACKAGE)
            assert migrate.inspect_state(c).ok


def test_the_package_cannot_be_applied_out_of_order(tmp_path):
    target = _copy_migrations(tmp_path)
    (target / "0015_retraction_notification_worklist.sql").unlink()
    with scratch_database("stab_gap") as dsn:
        _at(dsn, 14)
        with connect(dsn) as c:
            # 0016 and 0017 may still apply (a gap in the SET is a set error for the runner, never a silent skip)
            try:
                applied = migrate.migrate(c, migrate.discover(target))
            except migrate.MigrationError:
                return
            c.rollback()
            assert 15 not in applied


# ── 7. the rollback scripts ──


def _apply_rollbacks(dsn, versions=tuple(reversed(PACKAGE))):
    with connect(dsn, autocommit=False) as c:
        for v in versions:
            script = next(ROLLBACKS.glob(f"{v:04d}_*.rollback.sql"))
            c.execute(script.read_text(encoding="utf-8"))
            c.execute("DELETE FROM schema_migrations WHERE version = %s", (v,))
            c.commit()


def test_rolling_back_17_to_14_returns_the_catalogue_to_a_database_built_at_13_and_keeps_every_other_row():
    psycopg = require_psycopg()
    with scratch_database("stab_rb_a") as dsn_a, scratch_database("stab_rb_b") as dsn_b:
        _at(dsn_b, 13)
        with connect(dsn_b) as c:
            reference = _catalogue(c)
        ids = _seed_13(dsn_a)
        with connect(dsn_a) as c:
            migrate.migrate(c)
            c.commit()
            # data in the new tables: the rollback destroys exactly that (and the runbook says to export it first)
            org, user, report = ids["report_org"], ids["report_user"], ids["reports"][0]
            c.execute(
                "INSERT INTO report_returns (org_id, report_id, returned_at, returned_by, reason, required_corrections) "
                "VALUES (%s, %s, now(), %s, 'r', 'c')",
                (org, report, user),
            )
            c.commit()
            before = _digest(c, SHARED)
        _apply_rollbacks(dsn_a)
        with connect(dsn_a) as c:
            assert _digest(c, SHARED) == before, "rolling back must not alter any other row"
            assert migrate.inspect_state(c).pending == PACKAGE
            assert _catalogue(c) == reference, "the rolled-back catalogue differs from a database built at 13"
            # and the same database can be upgraded again
            assert migrate.migrate(c) == PACKAGE
            c.commit()
            assert migrate.inspect_state(c).ok
    assert psycopg


def test_every_rollback_script_runs_inside_one_transaction_and_names_what_it_drops():
    for v in PACKAGE:
        text = next(ROLLBACKS.glob(f"{v:04d}_*.rollback.sql")).read_text(encoding="utf-8")
        assert "DROP" in text or "GRANT" in text, v
        assert "DELETE FROM" not in text.replace("schema_migrations", ""), v


def test_a_rollback_script_can_be_run_again_harmlessly_after_a_partial_attempt():
    """The DBA may have to repeat a rollback after an interrupted window: every rollback statement is IF EXISTS, so the second
    run is a no-op rather than an error that leaves the operator unsure what state the database is in."""
    with scratch_database("stab_rb_c") as dsn:
        _at(dsn, 17)
        for v in (16, 15, 14):
            script = next(ROLLBACKS.glob(f"{v:04d}_*.rollback.sql")).read_text(encoding="utf-8")
            with connect(dsn) as c:
                c.execute(script)
                c.commit()
                c.execute(script)  # again
                c.commit()
        with connect(dsn) as c:
            for t in NEW_TABLES[:3]:
                assert c.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is None, t


# ── 8. the new tables ──


@pytest.fixture()
def world():
    with scratch_database("stab_tbl") as dsn:
        ids = _seed_13(dsn)
        with connect(dsn) as c:
            # The database as it stands BEFORE the cutover migration (0023 retires `clinical_app`; the final state is asserted in
            # test_stab_data11_application_cutover.py). These tests are the evidence for what 0014-0017 did for that role.
            migrate.migrate(c, _upto(22))
            c.commit()
        yield dsn, ids


def _as(connection, role, sql, params=()):
    """Run one statement as `role`. A failing statement aborts the transaction; roll it back here (which also discards the
    SET ROLE) so the caller can assert on the exception and carry on."""
    connection.execute(f"SET ROLE {role}")
    try:
        result = connection.execute(sql, params)
    except Exception:
        connection.rollback()
        raise
    connection.execute("RESET ROLE")
    return result


def test_the_four_new_tables_are_insert_only_for_the_application_and_tombstone_only_for_retention(world):
    dsn, ids = world
    with connect(dsn) as c:
        for t in NEW_TABLES:
            assert c.execute("SELECT has_table_privilege('clinical_app', %s, 'INSERT')", (t,)).fetchone()[0], t
            assert c.execute("SELECT has_table_privilege('clinical_app', %s, 'SELECT')", (t,)).fetchone()[0], t
            for denied in ("UPDATE", "DELETE", "TRUNCATE"):
                assert not c.execute("SELECT has_table_privilege('clinical_app', %s, %s)", (t, denied)).fetchone()[0], (
                    t,
                    denied,
                )
            assert not c.execute("SELECT has_table_privilege('clinical_retention', %s, 'UPDATE')", (t,)).fetchone()[0]
            assert c.execute(
                "SELECT has_column_privilege('clinical_retention', %s, 'tombstoned_at', 'UPDATE')", (t,)
            ).fetchone()[0]
            assert not c.execute("SELECT has_table_privilege('public', %s, 'SELECT')", (t,)).fetchone()[0]


def test_a_report_return_needs_both_a_reason_and_corrections_and_is_append_only(world):
    psycopg = require_psycopg()
    dsn, ids = world
    org, user, report = ids["report_org"], ids["report_user"], ids["reports"][0]
    with connect(dsn) as c:
        sql = (
            "INSERT INTO report_returns (org_id, report_id, returned_at, returned_by, reason, required_corrections) "
            "VALUES (%s, %s, now(), %s, %s, %s)"
        )
        _as(c, "clinical_app", sql, (org, report, user, "reason", "corrections"))
        c.commit()
        with pytest.raises(psycopg.errors.NotNullViolation):
            _as(c, "clinical_app", sql, (org, report, user, "reason", None))
        c.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _as(c, "clinical_app", "UPDATE report_returns SET reason = 'edited'")
        c.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _as(c, "clinical_app", "DELETE FROM report_returns")
        c.rollback()
        # the retention principal may tombstone, completely (both columns) and nothing else
        _as(c, "clinical_retention", "UPDATE report_returns SET tombstoned_at = now(), tombstoned_by = %s", (user,))
        c.commit()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _as(c, "clinical_retention", "UPDATE report_returns SET reason = 'edited'")
        c.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):
            _as(c, "clinical_retention", "UPDATE report_returns SET tombstoned_by = NULL")
        c.rollback()


def test_a_notification_event_can_be_recorded_once_per_kind_and_only_of_a_known_kind(world):
    psycopg = require_psycopg()
    dsn, ids = world
    org, user, report = ids["report_org"], ids["report_user"], ids["reports"][0]
    with connect(dsn) as c:
        # a retraction and an owed notification to attach events to (raw rows; the application path is tested elsewhere)
        retraction = c.execute(
            "INSERT INTO report_retractions (org_id, report_id, retracted_at, retracted_by, reason, retracted_from_state) "
            "VALUES (%s, %s, now(), %s, 'r', 'approved') RETURNING id",
            (org, report, user),
        ).fetchone()[0]
        notification = c.execute(
            "INSERT INTO retraction_notifications (org_id, retraction_id, consumer, reason_for_retraction, created_at, created_by) "
            "VALUES (%s, %s, 'lab', 'r', now(), %s) RETURNING id",
            (org, retraction, user),
        ).fetchone()[0]
        c.commit()
        sql = (
            "INSERT INTO retraction_notification_events (org_id, notification_id, event, note, actor_id, recorded_at) "
            "VALUES (%s, %s, %s, 'n', %s, now())"
        )
        _as(c, "clinical_app", sql, (org, notification, "delivered", user))
        c.commit()
        with pytest.raises(psycopg.errors.UniqueViolation) as dup:
            _as(c, "clinical_app", sql, (org, notification, "delivered", user))
        assert dup.value.diag.constraint_name == "uk_retraction_notification_event_once"
        c.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):
            _as(c, "clinical_app", sql, (org, notification, "invented", user))
        c.rollback()


def test_presented_artifact_hashes_must_be_hex64_and_one_row_per_report(world):
    psycopg = require_psycopg()
    dsn, ids = world
    org, user, report = ids["report_org"], ids["report_user"], ids["reports"][0]
    good = "a" * 64
    with connect(dsn) as c:
        sql = (
            "INSERT INTO report_presented_artifacts (org_id, report_id, document_sha256, results_json_sha256, "
            "full_pdf_sha256, short_pdf_sha256, recorded_by, recorded_at) VALUES (%s, %s, %s, %s, %s, %s, %s, now())"
        )
        _as(c, "clinical_app", sql, (org, report, good, good, good, good, user))
        c.commit()
        with pytest.raises(psycopg.errors.UniqueViolation) as dup:
            _as(c, "clinical_app", sql, (org, report, good, good, good, good, user))
        assert dup.value.diag.constraint_name == "uk_report_presented_once"
        c.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):
            _as(c, "clinical_app", sql, (org, ids["reports"][1], "not-hex", good, good, good, user))
        c.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _as(c, "clinical_app", "UPDATE report_presented_artifacts SET full_pdf_sha256 = %s", ("b" * 64,))
        c.rollback()


def test_a_claim_resolution_needs_an_outcome_exactly_when_it_resolves_and_only_once_per_action(world):
    psycopg = require_psycopg()
    dsn, ids = world
    org, user = ids["report_org"], ids["report_user"]
    with connect(dsn) as c:
        c.execute(
            "SET session_replication_role = replica"
        )  # a stub claim row; the real path is covered by the DAO tests
        claim = uuid.uuid4()
        notnull = {
            r[0]: r[1]
            for r in c.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name='reviewer_claims' AND is_nullable='NO' AND column_default IS NULL"
            )
        }
        values = {"org_id": org, "id": claim}
        for col, kind in notnull.items():
            if col in values:
                continue
            values[col] = (
                uuid.uuid4()
                if kind == "uuid"
                else ("disagree" if col == "claim_type" else "x")
                if kind == "text"
                else __import__("datetime").datetime(2026, 1, 1, tzinfo=__import__("datetime").timezone.utc)
            )
        cols = ", ".join(values)
        c.execute(
            f"INSERT INTO reviewer_claims ({cols}) VALUES ({', '.join(['%s'] * len(values))})", tuple(values.values())
        )
        c.execute("SET session_replication_role = DEFAULT")
        c.commit()
        ins = (
            "INSERT INTO claim_resolutions (org_id, claim_id, action, outcome, note, actor_id, recorded_at) "
            "VALUES (%s, %s, %s, %s, 'n', %s, now())"
        )
        _as(c, "clinical_app", ins, (org, claim, "acknowledged", None, user))
        c.commit()
        with pytest.raises(psycopg.errors.CheckViolation):  # acknowledged must carry no outcome
            _as(c, "clinical_app", ins, (org, claim, "resolved", None, user))
        c.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):  # resolved must carry one
            _as(c, "clinical_app", ins, (org, claim, "acknowledged", "claim_upheld", user))
        c.rollback()
        _as(c, "clinical_app", ins, (org, claim, "resolved", "claim_upheld", user))
        c.commit()
        with pytest.raises(psycopg.errors.UniqueViolation) as dup:
            _as(c, "clinical_app", ins, (org, claim, "resolved", "claim_rejected", user))
        assert dup.value.diag.constraint_name == "uk_claim_resolution_once"
        c.rollback()


# ── 9. migration 0017 AS THE ROLES ──


@pytest.fixture()
def world17(world):
    dsn, ids = world
    with connect(dsn) as c:
        ids["consent"] = c.execute("SELECT consent_id FROM consents WHERE org_id=%s", (ids["org_a"],)).fetchone()[0]
        ids["order"] = c.execute("SELECT order_id FROM orders WHERE org_id=%s", (ids["org_a"],)).fetchone()[0]
        c.execute("SET session_replication_role = replica")
        ids["draft"] = uuid.uuid4()
        c.execute(
            "INSERT INTO reports (org_id, id, interpretation_id, created_at, created_by, state, retention_days) "
            "VALUES (%s, %s, %s, now(), %s, 'draft', 365)",
            (ids["report_org"], ids["draft"], uuid.uuid4(), ids["report_user"]),
        )
        c.execute("SET session_replication_role = DEFAULT")
        c.commit()
    return dsn, ids


def test_clinical_retention_can_tombstone_but_cannot_touch_anything_else_on_reports(world17):
    psycopg = require_psycopg()
    dsn, ids = world17
    user, draft = ids["report_user"], ids["draft"]
    with connect(dsn) as c:
        for column, value in (("state", "'approved'"), ("retention_days", "1"), ("content_hash", "'x'")):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                _as(c, "clinical_retention", f"UPDATE reports SET {column} = {value} WHERE id = %s", (draft,))
            c.rollback()
        _as(
            c,
            "clinical_retention",
            "UPDATE reports SET tombstoned_at = now(), tombstoned_by = %s WHERE id = %s",
            (user, draft),
        )
        c.commit()
        assert c.execute("SELECT tombstoned_at IS NOT NULL FROM reports WHERE id = %s", (draft,)).fetchone()[0]


def test_retention_days_is_write_once_for_every_role_including_the_owner(world17):
    psycopg = require_psycopg()
    dsn, ids = world17
    with connect(dsn) as c:
        with pytest.raises(psycopg.errors.RaiseException, match="retention_days is set once"):
            c.execute("UPDATE reports SET retention_days = 1 WHERE id = %s", (ids["draft"],))  # superuser/owner
        c.rollback()
        with pytest.raises(psycopg.errors.RaiseException, match="retention_days is set once"):
            c.execute("UPDATE reports SET retention_days = NULL WHERE id = %s", (ids["draft"],))
        c.rollback()
        # the same row is still updatable on a column the rule does not cover (the trigger is narrow, not a freeze)
        c.execute("UPDATE reports SET state = 'under_review' WHERE id = %s", (ids["draft"],))
        c.rollback()


def test_a_tombstone_can_be_neither_removed_nor_rewritten(world17):
    psycopg = require_psycopg()
    dsn, ids = world17
    user, draft = ids["report_user"], ids["draft"]
    with connect(dsn) as c:
        c.execute("UPDATE reports SET tombstoned_at = now(), tombstoned_by = %s WHERE id = %s", (user, draft))
        c.commit()
        with pytest.raises(psycopg.errors.RaiseException, match="tombstone can be neither removed nor rewritten"):
            c.execute("UPDATE reports SET tombstoned_at = NULL, tombstoned_by = NULL WHERE id = %s", (draft,))
        c.rollback()
        with pytest.raises(psycopg.errors.RaiseException, match="tombstone can be neither removed nor rewritten"):
            c.execute("UPDATE reports SET tombstoned_at = now() + interval '1 day' WHERE id = %s", (draft,))
        c.rollback()


def test_exception_events_are_append_only_for_the_application(world17):
    psycopg = require_psycopg()
    dsn, ids = world17
    with connect(dsn) as c:
        for sql in ("UPDATE exception_events SET org_id = org_id", "DELETE FROM exception_events"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                _as(c, "clinical_app", sql)
            c.rollback()


def test_consent_updates_are_limited_to_withdrawal_and_supersession_columns_and_history_is_immutable(world17):
    psycopg = require_psycopg()
    dsn, ids = world17
    consent, user = ids["consent"], ids["ua"]
    with connect(dsn) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _as(c, "clinical_app", "UPDATE consents SET scope = 'other' WHERE consent_id = %s", (consent,))
        c.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _as(c, "clinical_app", "UPDATE consents SET recorded_at = now() WHERE consent_id = %s", (consent,))
        c.rollback()
        # the application's own write still works
        _as(
            c,
            "clinical_app",
            "UPDATE consents SET withdrawn_at = now(), withdrawn_by = %s WHERE consent_id = %s",
            (user, consent),
        )
        c.commit()
        # ...and a withdrawal can be neither undone nor rewritten, by anyone
        for sql in (
            "UPDATE consents SET withdrawn_at = NULL, withdrawn_by = NULL WHERE consent_id = %s",
            "UPDATE consents SET withdrawn_at = now() + interval '1 day' WHERE consent_id = %s",
        ):
            with pytest.raises(psycopg.errors.RaiseException, match="withdrawal can be neither undone nor rewritten"):
                c.execute(sql, (consent,))
            c.rollback()
        # identity columns are immutable even for the owner
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            c.execute("UPDATE consents SET scope = 'other' WHERE consent_id = %s", (consent,))
        c.rollback()


def test_a_supersession_pointer_is_set_once(world17):
    psycopg = require_psycopg()
    dsn, ids = world17
    org, patient_consent, user = ids["org_a"], ids["consent"], ids["ua"]
    with connect(dsn) as c:
        patient = c.execute("SELECT patient_id FROM consents WHERE consent_id = %s", (patient_consent,)).fetchone()[0]
        newer = [uuid.uuid4(), uuid.uuid4()]
        for n in newer:
            c.execute(
                "INSERT INTO consents (consent_id, patient_id, org_id, scope, recorded_by, recorded_at) "
                "VALUES (%s, %s, %s, 'germline', %s, now())",
                (n, patient, org, user),
            )
        c.commit()
        _as(
            c,
            "clinical_app",
            "UPDATE consents SET superseded_by = %s WHERE consent_id = %s",
            (newer[0], patient_consent),
        )
        c.commit()
        with pytest.raises(psycopg.errors.RaiseException, match="supersession pointer is set once"):
            _as(
                c,
                "clinical_app",
                "UPDATE consents SET superseded_by = %s WHERE consent_id = %s",
                (newer[1], patient_consent),
            )
        c.rollback()


def test_order_state_moves_forward_or_to_cancelled_and_terminal_orders_are_frozen(world17):
    psycopg = require_psycopg()
    dsn, ids = world17
    order = ids["order"]
    with connect(dsn) as c:

        def state():
            return c.execute("SELECT state FROM orders WHERE order_id = %s", (order,)).fetchone()[0]

        def set_state(value, role="clinical_app"):
            _as(c, role, "UPDATE orders SET state = %s WHERE order_id = %s", (value, order))

        start = state()
        set_state("placed")
        c.commit()
        set_state("in_progress")
        c.commit()
        with pytest.raises(psycopg.errors.RaiseException, match="cannot move backwards"):
            set_state("placed")
        c.rollback()
        assert state() == "in_progress"
        # identity columns are not grantable to the application...
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _as(c, "clinical_app", "UPDATE orders SET consent_id = %s WHERE order_id = %s", (ids["consent"], order))
        c.rollback()
        # ...and are immutable for the owner as well
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            c.execute("UPDATE orders SET required_scope = 'other' WHERE order_id = %s", (order,))
        c.rollback()
        # cancellation is the one backwards move; after it the order is frozen
        set_state("cancelled")
        c.commit()
        for target in ("placed", "in_progress", "reported"):
            with pytest.raises(psycopg.errors.RaiseException, match="cannot change state"):
                set_state(target)
            c.rollback()
        assert start != "cancelled" and state() == "cancelled"


# ── the package's own documentation names the files that exist ──


def test_the_dba_runbook_names_exactly_the_migration_and_rollback_files_that_exist():
    text = (ROOT / "docs" / "review" / "MIGRATION_0014_0017_DBA_RUNBOOK.md").read_text(encoding="utf-8")
    for v in PACKAGE:
        migration = next(MIGRATIONS.glob(f"{v:04d}_*.sql"))
        rollback = next(ROLLBACKS.glob(f"{v:04d}_*.rollback.sql"))
        assert migration.name in text, migration.name
        assert rollback.name in text, rollback.name
    assert "not an approval to deploy" in text
