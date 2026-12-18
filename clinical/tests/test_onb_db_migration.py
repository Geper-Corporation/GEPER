"""
HOSPITAL ONBOARDING, migration 0024 (work package WP1): THE MIGRATION ITSELF, on scratch databases of their own (`migration_db.scratch_database`;
nothing here touches the shared schema, and every upgrade test plants data that a drop-and-recreate could not carry across).

  1. FRESH     0001..0024 applied in order give the ledger the design demands (a row and a SHA-256 per file), equal to what `schema.sql` stamps;
               the runner's own post-conditions (the MIGRATION-ASSERT lines) are all true, and are NOT vacuous (breaking a privilege makes them fail).
  2. UPGRADE   from a database AT 0023 holding data: exactly one migration applies (24); every pre-existing value of every pre-existing column is
               unchanged; an organisation that was disabled becomes `suspended`, an active one `active`, every one `legacy` with a unique `org_code`.
  3. REPEAT    a second run applies nothing; forcing it (ledger row removed) is REFUSED by the database and leaves the catalogue exactly as it was.
  4. ROLLBACK  the rollback returns the catalogue to the state after 0023, privileges included (a full catalogue snapshot comparison), keeps every
               pre-existing row, and the migration can be applied again to the same catalogue (with the NEW tables' data discarded, as documented).
  5. PREFLIGHT the unique lower(email) index REFUSES a database holding case-only duplicate addresses in one organisation, changes nothing, and the
               read-only data preflight reports it by organisation and count (never by address); different organisations may share an address.
  6. FILES     the migration and rollback exist, the rollback header says it is destructive for the new tables, no PostgreSQL-16-only syntax is used.
"""

import hashlib
import pathlib
import re

import pytest

from clinical import migrate, migration_preflight
from clinical.tests.test_verify_data11_migrations_and_rollback import (
    _columns_now,
    catalogue_snapshot,
    data_digest,
    diff,
    history,
)
from clinical.tests.verify_data11_support import org_scoped_tables, seed_table_for

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "clinical" / "migrations" / "0024_platform_operators_and_onboarding.sql"
MIGRATION_25 = (
    ROOT / "clinical" / "migrations" / "0025_platform_credential_verifier_and_onboarding_audit.sql"
)  # ONB-41 + ONB-51 (own tests: test_onb41_onb51_migration_0025.py)
ROLLBACK = ROOT / "clinical" / "migrations_rollback" / "0024_platform_operators_and_onboarding.rollback.sql"
SCHEMA = ROOT / "clinical" / "schema.sql"

# the columns 0024 adds to `organisations`: a digest of the PRE-EXISTING columns must not move, so these are excluded from the columns compared
ADDED_TO_ORGANISATIONS = {
    "org_code", "status", "address_line1", "address_line2", "city", "region", "postal_code", "country", "phone", "general_email",
    "authorised_contact_name", "authorised_contact_email", "authorised_contact_phone", "external_reference", "deployment_label", "deployment_notes",
    "registration_channel", "created_by_operator", "updated_at", "updated_by_kind", "updated_by", "status_changed_at", "status_changed_by_operator",
    "status_reason", "reactivation_requested_by", "reactivation_requested_at", "reactivation_reason",
}  # fmt: skip
NEW_TABLES = ("staff_invitations", "platform_operators", "platform_operator_backup_codes", "platform_sessions")


def _upto(version):
    return tuple(m for m in migrate.discover() if m.version <= version)


def _world_at_0023(c):
    """A database at 0023 holding two organisations (one DISABLED) with real users through the application's own code, and a row in every
    organisation table for both."""
    from clinical.data_access import BcryptHasher, DataAccess

    dao = DataAccess(c, password_hasher=BcryptHasher(rounds=4))
    active = dao.create_organisation("Active Hospital")
    disabled = dao.create_organisation("Closed Hospital")
    dao.create_user(active, "Admin@Active.test", "password")
    dao.create_user(disabled, "admin@closed.test", "password")
    dao.create_user(disabled, "Admin@Active.test", "password")  # another organisation may hold the same address
    c.execute("UPDATE organisations SET disabled = true WHERE org_id = %s", (disabled,))
    c.commit()
    c.execute("SET session_replication_role = replica")
    for org in (active, disabled):
        for table in org_scoped_tables(c):
            if c.execute(f"SELECT count(*) FROM {table} WHERE org_id = %s", (org,)).fetchone()[0] == 0:  # noqa: S608
                seed_table_for(c, table, org)
    c.execute("SET session_replication_role = origin")
    c.commit()
    return active, disabled


def _preexisting_columns(c):
    out = {}
    for table, columns in _columns_now(c).items():
        out[table] = [x for x in columns if not (table == "organisations" and x in ADDED_TO_ORGANISATIONS)]
    return out


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 1. FRESH APPLY AND THE CHECKSUM LEDGER
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestFreshApplyAndTheLedger:
    def test_the_chain_applies_in_order_and_the_ledger_has_one_row_and_one_checksum_per_file(self):
        from clinical.tests.migration_db import connect, scratch_database

        with scratch_database("onb_fresh") as dsn, connect(dsn) as c:
            assert (
                migrate.migrate(c) == tuple(range(1, 62))
            )  # 0061 (a login may be reached by a mobile number) follows 0060; 0060 (India privacy defaults) follows 0059; 0059 (support desk) follows 0058; 0058 (staff computers) follows 0057; 0057 (pipeline runs) follows 0056; 0056 (staff alerts) follows 0055; 0055 (hospital setup for support admins) follows 0054; 0054 (support team roles) follows 0053; 0053 (support actions) follows 0052; 0052 (staff requests) follows 0051; 0051 (staff network ranges) follows 0050; 0050 (support ticket files) follows 0049; 0049 (GEPER support tickets) follows 0048; 0048 (patient detail changes) follows 0047; 0047 (knowledge base for Soma) follows 0046; 0046 (analysis requests, staff UI route 4) follows 0045; 0045 (record provenance) follows 0044 (hospital directory), which follows 0043 (report list index) and 0042; 0033 (BE-011 incident fields) and 0032 (BE-008 shared rate limits) follows 0031; 0028 (audit-log anchoring), 0029 (guardian consent), 0030 (request periods) and 0031 (breach ledger) follow 0027; 0025 (ONB-41 + ONB-51) is the 25th; 0026 (genomic result documents) the 26th; 0027 (DPDP Data Principal requests) the 27th; 0034-0037 (QA-OBS-004 client context, QA-BUG-010 failed QC final, QA-BUG-002 duplicate decisions, India DOB timezone) follow 0033; 0038 (BE-019 idempotency keys) follows 0037; 0039 (patient order-cancellation requests) follows 0038
            c.commit()
            ledger = history(c)
            files = migrate.discover()
            assert [(m.version, m.name, m.checksum) for m in files] == ledger
            # indexed by version (the ledger is in version order), so a later migration does not move these
            assert ledger[23][:2] == (24, "platform_operators_and_onboarding")
            assert ledger[24][:2] == (25, "platform_credential_verifier_and_onboarding_audit")
            assert ledger[25][:2] == (26, "genomic_result_documents")  # migration 0026
            assert ledger[26][:2] == (27, "data_principal_requests")  # migration 0027
            assert ledger[27][:2] == (28, "audit_log_anchoring")  # migration 0028
            assert ledger[28][:2] == (29, "guardian_consent")
            assert ledger[29][:2] == (30, "data_principal_request_periods")
            assert ledger[30][:2] == (31, "breach_reporting_workflow")
            # the checksum is the LF-normalised SHA-256 of the file's bytes
            raw = MIGRATION.read_bytes()
            assert ledger[23][2] == hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() == migrate.checksum_of(raw)
            state = migrate.inspect_state(c)
            assert state.ok and not state.pending and state.current_version == max(m.version for m in files), (
                state
            )  # (and the ledger's last row is 0024, asserted above)

    def test_schema_sql_stamps_the_checksum_of_the_file_and_carries_its_block(self):
        text = SCHEMA.read_text(encoding="utf-8")
        m24 = next(m for m in migrate.discover() if m.version == 24)
        assert re.search(rf"\(24, '{m24.name}',\s*'{m24.checksum}'\)[;,]", text), (
            "the stamp of 0024 in schema.sql is not the checksum of the file"
        )
        assert "-- ── from 0024_platform_operators_and_onboarding.sql ──" in text
        # the block is the file's DDL: a statement that is in the migration and not in schema.sql would make a fresh database differ from an upgraded one
        for needle in (
            "CREATE TABLE platform_operators", "CREATE TABLE staff_invitations", "CREATE FUNCTION public.platform_bind_session",
            "CREATE FUNCTION public.auth_invitation_activate", "CREATE UNIQUE INDEX users_org_lower_email_unique",
            "CREATE TRIGGER trg_role_assignments_no_self_approver",
        ):  # fmt: skip
            assert needle in MIGRATION.read_text(encoding="utf-8") and needle in text, needle

    def test_the_post_conditions_are_declared_numerous_and_all_true_on_a_fresh_chain(self):
        from clinical.tests.migration_db import connect, scratch_database

        m24 = next(m for m in migrate.discover() if m.version == 24)
        conditions = migrate.post_conditions(m24)
        assert len(conditions) >= 25
        with scratch_database("onb_post") as dsn, connect(dsn) as c:
            migrate.migrate(c)
            c.commit()
            assert migrate._failed_assertions(c, m24) == ()

    def test_a_post_condition_is_not_vacuous_breaking_a_privilege_makes_the_runner_report_drift(self):
        from clinical.tests.migration_db import connect, scratch_database

        m24 = next(m for m in migrate.discover() if m.version == 24)
        with scratch_database("onb_post_neg") as dsn, connect(dsn) as c:
            migrate.migrate(c)
            c.commit()
            c.execute("GRANT SELECT ON patients TO clinical_platform")  # the design's forbidden reach
            c.commit()
            failed = migrate._failed_assertions(c, m24)
            assert failed and any("patients" in f for f in failed), failed
            assert not migrate.inspect_state(c).ok
            c.execute("REVOKE SELECT ON patients FROM clinical_platform")
            c.execute("GRANT INSERT ON organisations TO clinical_web")  # the V1-class trap the migration closes
            c.commit()
            assert any("clinical_web" in f and "organisations" in f for f in migrate._failed_assertions(c, m24))

    def test_the_wp1b_read_policy_post_conditions_are_not_vacuous(self):
        """WP1b: loosening one of the three platform read policies back to the pre-WP1b `true`, or letting a tenant role execute the predicate, makes the
        runner report drift (and `inspect_state` not ok)."""
        from clinical.tests.migration_db import connect, scratch_database

        m24 = next(m for m in migrate.discover() if m.version == 24)
        with scratch_database("onb_post_wp1b") as dsn, connect(dsn) as c:
            migrate.migrate(c)
            c.commit()
            assert migrate._failed_assertions(c, m24) == ()
            c.execute("ALTER POLICY platform_read ON organisations USING (true)")  # the pre-WP1b policy
            c.commit()
            failed = migrate._failed_assertions(c, m24)
            assert failed and any("platform_operator_is_bound" in f and "pg_policies" in f for f in failed), failed
            assert not migrate.inspect_state(c).ok
            c.execute(
                "ALTER POLICY platform_read ON organisations USING ((SELECT public.platform_operator_is_bound()))"
            )
            c.execute("GRANT EXECUTE ON FUNCTION public.platform_operator_is_bound() TO clinical_web")
            c.commit()
            assert any(
                "platform_operator_is_bound()" in f and "clinical_web" in f for f in migrate._failed_assertions(c, m24)
            )

    def test_the_sql_uses_no_syntax_that_only_postgresql_16_has(self):
        text = MIGRATION.read_text(encoding="utf-8") + ROLLBACK.read_text(encoding="utf-8")
        for forbidden in (
            "NULLS NOT DISTINCT",
            "MERGE INTO",
            "pg_input_is_valid",
            "JSON_TABLE",
            "ANY_VALUE(",
            "SECURITY INVOKER ",
            "GRANT ... WITH INHERIT",
        ):
            assert forbidden not in text, forbidden
        # ... and it does not use `EXECUTE` inside a function body (dynamic SQL), which the definer census forbids
        for body in re.findall(r"AS \$\$(.*?)\$\$;", MIGRATION.read_text(encoding="utf-8"), re.S):
            assert not re.search(r"\bEXECUTE\b|\bFORMAT\s*\(", body, re.I)

    def test_the_rollback_file_says_it_is_destructive_for_the_new_tables(self):
        head = ROLLBACK.read_text(encoding="utf-8").split("\n\n")[0]
        assert "DESTRUCTIVE FOR THE NEW TABLES" in head
        for t in ("platform_operators", "staff_invitations", "platform_sessions", "operator_binding"):
            assert t in head
        assert "0023 must still be applied" in head


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 2. UPGRADE FROM 0023, WITH DATA
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestUpgradeFromTheStateAfter0023:
    def test_exactly_0024_applies_no_existing_value_changes_and_organisations_get_their_defaults(self):
        from clinical.tests.migration_db import connect, scratch_database

        with scratch_database("onb_upgrade") as dsn, connect(dsn) as c:
            migrate.migrate(c, _upto(23))
            c.commit()
            assert (
                migrate.inspect_state(c).pending
                == (
                    24,
                    25,
                    26,
                    27,
                    28,
                    29,
                    30,
                    31,
                    32,
                    33,
                    34,
                    35,
                    36,
                    37,
                    38,
                    39,
                    40,
                    41,
                    42,
                    43,
                    44,
                    45,
                    46,
                    47,
                    48,
                    49,
                    50,
                    51,
                    52,
                    53,
                    54,
                    55,
                    56,
                    57,
                    58,
                    59,
                    60,
                    61,
                )
            )  # 0061 (a login may be reached by a mobile number) follows 0060; 0060 (India privacy defaults) follows 0059; 0059_support_desk; 0058 (staff computers); 0057 (pipeline runs); 0056 (staff alerts); 0055 (hospital setup for support admins); 0054 (support team roles); 0053 (support actions); 0052 (staff requests); 0051 (staff network ranges); 0050 (support ticket files); 0049 (GEPER support tickets); 0048 (patient detail changes); 0047 (knowledge base); 0046 (analysis requests) follows 0045; 0045 (record provenance) follows 0044 (hospital directory), which follows 0043 (report list index) and 0042; 0040 (patient report summaries) follows 0039; 0038 (BE-019 idempotency keys) follows 0037; 0039 (patient order-cancellation requests) follows 0038
            active, disabled = _world_at_0023(c)
            columns = _preexisting_columns(c)
            before = data_digest(c, columns)
            assert sum(1 for v in before.values() if v != "empty") >= 38
            ledger_before = history(c)
            assert migrate.migrate(c, _upto(24)) == (24,)
            c.commit()
            assert data_digest(c, columns) == before, "0024 changed an existing value"
            assert history(c)[:-1] == ledger_before and history(c)[-1][0] == 24
            rows = {
                r[0]: r[1:]
                for r in c.execute(
                    "SELECT org_id, name, status, disabled, registration_channel, org_code, updated_at = created_at, created_by_operator IS NULL, "
                    "deployment_notes IS NULL FROM organisations"
                )
            }
            assert rows[active][1:5] == ("active", False, "legacy", rows[active][4]) and rows[active][5:] == (
                True,
                True,
                True,
            ), rows[active]
            assert rows[disabled][1:3] == ("suspended", True) and rows[disabled][3] == "legacy"
            codes = [r[4] for r in rows.values()]
            assert len(set(codes)) == 2 and all(re.fullmatch(r"org-[0-9a-f]{12}", code) for code in codes), codes
            for table in NEW_TABLES:
                assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0  # noqa: S608
            assert [t for t in org_scoped_tables(c) if t not in columns] == ["staff_invitations"]

    def test_a_pending_or_suspended_organisation_can_have_no_new_session_and_an_active_one_can(self):
        from clinical.tests.migration_db import connect, scratch_database

        with scratch_database("onb_up_sessions") as dsn, connect(dsn) as c:
            migrate.migrate(c, _upto(23))
            c.commit()
            active, disabled = _world_at_0023(c)
            migrate.migrate(c)
            c.commit()
            user_active = c.execute("SELECT user_id FROM users WHERE org_id = %s LIMIT 1", (active,)).fetchone()[0]
            user_disabled = c.execute("SELECT user_id FROM users WHERE org_id = %s LIMIT 1", (disabled,)).fetchone()[0]
            insert = (
                "INSERT INTO sessions (user_id, org_id, created_at, expires_at, last_activity_at, idle_timeout_minutes, token_hash) "
                "VALUES (%s, %s, now(), now() + interval '1 hour', now(), 30, decode(repeat('ab', 32), 'hex'))"
            )
            c.execute(insert, (user_active, active))
            psycopg = pytest.importorskip("psycopg")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(insert.replace("'ab'", "'cd'"), (user_disabled, disabled))
            c.rollback()


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 3. REPEAT / IDEMPOTENCY
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestRepeat:
    def test_a_second_run_applies_nothing_and_forcing_the_file_again_is_refused_and_changes_nothing(self):
        from clinical.tests.migration_db import connect, scratch_database

        with scratch_database("onb_repeat") as dsn, connect(dsn) as c:
            migrate.migrate(c)
            c.commit()
            before, ledger = catalogue_snapshot(c), history(c)
            assert migrate.migrate(c) == ()
            c.commit()
            assert diff(before, catalogue_snapshot(c)) == {} and history(c) == ledger
            c.execute("DELETE FROM schema_migrations WHERE version >= 24")
            c.commit()
            with pytest.raises(Exception) as caught:  # noqa: PT011  (a duplicate-object error from the first CREATE; the runner may wrap it)
                migrate.migrate(c)
            c.rollback()
            assert "already exists" in str(caught.value) or caught.type.__name__.startswith(
                ("Migration", "Duplicate")
            ), repr(caught.value)
            with connect(dsn) as c2:  # DDL is transactional: the refused run changed nothing
                assert diff(before, catalogue_snapshot(c2)) == {}
                assert [h for h in history(c2)] == [h for h in ledger if h[0] < 24]


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 4. ROLLBACK THEN REAPPLY
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestRollbackThenReapply:
    def test_the_rollback_restores_the_catalogue_after_0023_keeps_every_row_and_the_migration_applies_again(self):
        from clinical.tests.migration_db import connect, scratch_database

        rollback = ROLLBACK.read_text(encoding="utf-8")
        with scratch_database("onb_rollback") as dsn, connect(dsn) as c:
            migrate.migrate(c, _upto(23))
            c.commit()
            snap23 = catalogue_snapshot(c)
            active, disabled = _world_at_0023(c)
            columns = _preexisting_columns(c)
            digest = data_digest(c, columns)
            migrate.migrate(c, _upto(24))
            c.commit()
            snap24 = catalogue_snapshot(c)
            assert snap24 != snap23
            # DATA IN THE NEW TABLES AND COLUMNS: the rollback discards exactly that (stated in its header)
            c.execute(
                "INSERT INTO platform_operators (email, display_name, role, status, bootstrap_origin) VALUES ('o@p.test', 'O', 'operator_admin', 'pending_activation', true)"
            )
            c.execute(
                "UPDATE organisations SET deployment_notes = 'x', address_line1 = 'y' WHERE org_id = %s", (active,)
            )
            c.commit()
            c.execute(rollback)
            c.commit()
            assert diff(snap23, catalogue_snapshot(c)) == {}, (
                "the rollback of 0024 does not return the catalogue to the state after 0023"
            )
            assert data_digest(c, columns) == digest, "the rollback changed a row that existed before 0024"
            assert c.execute(
                "SELECT to_regclass('public.platform_operators') IS NULL AND to_regclass('public.staff_invitations') IS NULL"
            ).fetchone()[0]
            assert (
                c.execute(
                    "SELECT count(*) FROM information_schema.columns WHERE table_name = 'organisations' AND column_name = 'status'"
                ).fetchone()[0]
                == 0
            )
            assert (
                history(c)[-1][0] == 24
            )  # the history is the operator's to reconcile: the rollback files do not touch it
            c.execute("DELETE FROM schema_migrations WHERE version = 24")
            c.commit()
            assert migrate.migrate(c, _upto(24)) == (24,)
            c.commit()
            assert diff(snap24, catalogue_snapshot(c)) == {}, "re-applying does not reproduce the state after 0024"
            assert data_digest(c, columns) == digest
            # a rolled-back and re-applied database is as good as a fresh one: its organisations are all legacy / active or suspended again
            assert {r[0] for r in c.execute("SELECT status FROM organisations")} == {"active", "suspended"}

    def test_the_rollback_restores_web_and_worker_their_table_wide_privileges_on_organisations(self):
        from clinical.tests.migration_db import connect, scratch_database

        with scratch_database("onb_rb_grants") as dsn, connect(dsn) as c:
            migrate.migrate(c)
            c.commit()
            for role in ("clinical_web", "clinical_worker"):
                assert not c.execute("SELECT has_table_privilege(%s, 'organisations', 'INSERT')", (role,)).fetchone()[0]
            # 0044 (hospital directory) references `platform_operators`, so it is rolled back before 0024
            # 0049 (support tickets) references `platform_operators` too, so it goes first
            c.execute(
                (ROLLBACK.parent / "0059_support_desk.rollback.sql").read_text(encoding="utf-8")
            )  # the newest first
            c.execute(
                (ROLLBACK.parent / "0056_staff_alerts.rollback.sql").read_text(encoding="utf-8")
            )  # the newest but one
            c.execute(
                (ROLLBACK.parent / "0055_hospital_setup_support_admins.rollback.sql").read_text(encoding="utf-8")
            )  # replaces 0054's permission table
            c.execute(
                (ROLLBACK.parent / "0054_support_team_roles.rollback.sql").read_text(encoding="utf-8")
            )  # redefines 0024-0053 functions
            c.execute(
                (ROLLBACK.parent / "0053_support_access_actions.rollback.sql").read_text(encoding="utf-8")
            )  # references support_tickets
            c.execute(
                (ROLLBACK.parent / "0052_staff_requests.rollback.sql").read_text(encoding="utf-8")
            )  # references support_tickets
            c.execute((ROLLBACK.parent / "0049_support_tickets.rollback.sql").read_text(encoding="utf-8"))
            c.execute((ROLLBACK.parent / "0045_record_provenance.rollback.sql").read_text(encoding="utf-8"))
            c.execute((ROLLBACK.parent / "0044_hospital_directory.rollback.sql").read_text(encoding="utf-8"))
            c.execute(ROLLBACK.read_text(encoding="utf-8"))
            c.commit()
            for role in ("clinical_web", "clinical_worker"):
                for privilege in ("SELECT", "INSERT", "UPDATE"):
                    assert c.execute(
                        "SELECT has_table_privilege(%s, 'organisations', %s)", (role, privilege)
                    ).fetchone()[0], (role, privilege)
            # and the sixth role keeps nothing at all
            assert not any(
                c.execute("SELECT has_any_column_privilege('clinical_platform', %s, 'SELECT')", (t,)).fetchone()[0]
                for t in ("organisations", "audit_log", "users", "patients")
            )
            # (PUBLIC holds USAGE on schema public by PostgreSQL's default; what must be gone is the role's OWN entry in the schema ACL)
            assert (
                "clinical_platform"
                not in (
                    c.execute(
                        "SELECT coalesce(nspacl::text, '') FROM pg_namespace WHERE nspname = 'public'"
                    ).fetchone()[0]
                )
            )


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 5. THE lower(email) INDEX AND ITS DATA PREFLIGHT
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestTheLowerEmailIndexAndItsPreflight:
    def _two_cases(self, c):
        from clinical.data_access import BcryptHasher, DataAccess

        dao = DataAccess(c, password_hasher=BcryptHasher(rounds=4))
        org = dao.create_organisation("Dirty Hospital")
        other = dao.create_organisation("Other Hospital")
        dao.create_user(org, "Ann@Dirty.test", "password")
        dao.create_user(org, "ann@dirty.test", "password")  # allowed before 0024: the old unique key is case-sensitive
        dao.create_user(other, "ANN@dirty.test", "password")  # another organisation: never a conflict
        c.commit()
        return org, other

    def test_case_only_duplicates_in_one_organisation_refuse_the_migration_and_change_nothing(self):
        from clinical.tests.migration_db import connect, scratch_database

        psycopg = pytest.importorskip("psycopg")
        with scratch_database("onb_dup") as dsn, connect(dsn) as c:
            migrate.migrate(c, _upto(23))
            c.commit()
            org, _other = self._two_cases(c)
            snap, ledger = catalogue_snapshot(c), history(c)
            # the read-only preflight reports the group by organisation and count, and never an address
            found = {r.label: r for r in migration_preflight.run_data_preflight(c, [24])}
            assert len(found) == 1 and next(iter(found.values())).violations == 1, found
            details = migration_preflight.detail_rows(c, 24)
            flat = repr(details)
            assert str(org) in flat and "dirty.test" not in flat.lower(), flat
            c.rollback()
            with pytest.raises((psycopg.errors.UniqueViolation, migrate.MigrationError)) as caught:
                migrate.migrate(c)
            assert (
                "differs only in letter case" in str(caught.value)
                or "0024 refused" in str(caught.value)
                or isinstance(caught.value, migrate.MigrationError)
            )
            c.rollback()
            with connect(dsn) as c2:
                assert diff(snap, catalogue_snapshot(c2)) == {} and history(c2) == ledger
                assert c2.execute("SELECT to_regclass('public.platform_operators')").fetchone()[0] is None

    def test_resolving_the_duplicate_lets_it_apply_and_the_index_then_enforces_it(self):
        from clinical.tests.migration_db import connect, scratch_database

        psycopg = pytest.importorskip("psycopg")
        with scratch_database("onb_dup_fixed") as dsn, connect(dsn) as c:
            migrate.migrate(c, _upto(23))
            c.commit()
            org, other = self._two_cases(c)
            c.execute("DELETE FROM users WHERE org_id = %s AND email = 'ann@dirty.test'", (org,))
            c.commit()
            assert [r.violations for r in migration_preflight.run_data_preflight(c, [24])] == [0]
            c.rollback()
            assert migrate.migrate(c, _upto(24)) == (24,)
            c.commit()
            # the lookup index exists, is partial on non-system accounts, and the unique one refuses a case-only duplicate from now on
            indexes = {
                r[0]: r[1] for r in c.execute("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'users'")
            }
            assert (
                "lower(email)" in indexes["users_lower_email"]
                and "WHERE (NOT is_system_account)" in indexes["users_lower_email"]
            )
            assert (
                "UNIQUE" in indexes["users_org_lower_email_unique"]
                and "(org_id, lower(email))" in indexes["users_org_lower_email_unique"]
            )
            from clinical.data_access import BcryptHasher, DataAccess

            dao = DataAccess(c, password_hasher=BcryptHasher(rounds=4))
            with pytest.raises(psycopg.errors.UniqueViolation):
                dao.create_user(org, "ANN@DIRTY.TEST", "password")
            c.rollback()
            dao.create_user(other, "someone.else@dirty.test", "password")  # an unrelated address is fine
            c.commit()

    def test_the_preflight_check_is_a_lone_select_that_reads_nothing_personal(self):
        check = next(x for x in migration_preflight.CHECKS if x.version == 24)
        for statement in (check.count_sql, check.detail_sql):
            assert statement.lstrip().upper().startswith("SELECT")
            assert not re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE)\b", statement, re.I)
        assert (
            "email" not in check.detail_sql.split("FROM")[0].lower()
        )  # the identifiers it returns are organisation and user ids, never an address
