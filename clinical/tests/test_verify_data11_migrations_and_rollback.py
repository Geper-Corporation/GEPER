"""
DATA-11 independent-verification (V1): MIGRATIONS 0022 + 0023 AND THEIR ROLLBACKS, as CATALOGUE SNAPSHOT COMPARISONS on scratch databases.
(Extended for MIGRATION 0024, hospital onboarding, design docs/review/ONBOARDING_DESIGN.md 2b: the chain is now 0001..0024, the role set has six
members, and the rollback chain starts with 0024. 0024's own evidence -- fresh apply, upgrade, repeat, rollback and re-apply, privileges -- is in
`test_onb_db_migration.py`; this file keeps proving that the 0022 / 0023 evidence still holds with 0024 on top of them.)

The snapshot (`catalogue_snapshot`) covers relations (kind, owner, RLS flags, options, ACL), columns (type, nullability, default, generation,
identity, column ACL), constraints, indexes, triggers, policies, functions (signature, security mode, config, owner, ACL, md5 of the body),
sequences, schemas (owner, ACL), default privileges, extensions, role attributes and memberships of the five application roles. It is
the assessor's own query set (see docs/review/DATA11_INDEPENDENT_ASSESSMENT_PACKAGE.md). An object with no ACL (NULL) is compared as its
DEFAULT ACL (`acldefault`): after GRANT + REVOKE PostgreSQL stores the owner's own entry explicitly, which is the same privilege set.

Proved here:
  1. a database built by APPLYING 0001..0024 equals one built from schema.sql (catalogue and migration history, checksums included);
  2. the stored checksums are those of the files; every migration from 0014 has a rollback file;
  3. replay: nothing pending applies nothing; re-running 0022/0023 on a migrated database is refused and leaves the database as it was;
  4. a database HOLDING DATA at 0021 keeps every row unchanged through 0022 and 0023 (digest of the columns that existed at 0021);
  5. rollback 0023 returns the catalogue to the state after 0022, rollback 0022 returns it to the state after 0021 (full snapshot,
     privileges included); re-applying restores the state after 0023; data unchanged throughout;
  6. the migration runner's own drift check is clean after 0024.
"""

import hashlib
import pathlib
import re

import pytest

from clinical import migrate
from clinical.tests.verify_data11_support import ALL_ROLES, org_scoped_tables, seed_table_for

ROOT = pathlib.Path(__file__).resolve().parents[2]
ROLLBACKS = ROOT / "clinical" / "migrations_rollback"
APP_ROLES = list(ALL_ROLES)


def _q(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()


def catalogue_snapshot(conn) -> dict[str, list[str]]:
    """Everything an assessor would diff, as sorted text per section."""
    ns = "('public', 'clinical_private')"
    sections = {
        "relations": f"""
            SELECT n.nspname || '.' || c.relname || ' kind=' || c.relkind::text || ' owner=' || c.relowner::regrole::text
                   || ' rls=' || c.relrowsecurity || ' force=' || c.relforcerowsecurity || ' opts=' || coalesce(c.reloptions::text, '')
                   || ' acl=' || coalesce((SELECT string_agg(a, ',' ORDER BY a) FROM unnest(coalesce(c.relacl, acldefault((CASE c.relkind WHEN 'S' THEN 's' ELSE 'r' END)::"char", c.relowner))::text[]) a), '')
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname IN {ns} AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')""",
        "columns": f"""
            SELECT n.nspname || '.' || c.relname || '.' || a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
                   || ' notnull=' || a.attnotnull || ' default=' || coalesce(pg_get_expr(d.adbin, d.adrelid), '')
                   || ' gen=' || a.attgenerated::text || ' ident=' || a.attidentity::text
                   || ' acl=' || coalesce((SELECT string_agg(x, ',' ORDER BY x) FROM unnest(a.attacl::text[]) x), '')
              FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
              LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
             WHERE n.nspname IN {ns} AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped""",
        "constraints": f"""
            SELECT n.nspname || '.' || c.relname || ' ' || k.conname || ' ' || k.contype::text || ' ' || pg_get_constraintdef(k.oid)
              FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname IN {ns}""",
        "indexes": "SELECT schemaname || '.' || indexname || ' ' || indexdef FROM pg_indexes WHERE schemaname IN ('public', 'clinical_private')",
        "triggers": f"""
            SELECT n.nspname || '.' || c.relname || ' ' || pg_get_triggerdef(t.oid) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
              JOIN pg_namespace n ON n.oid = c.relnamespace WHERE NOT t.tgisinternal AND n.nspname IN {ns}""",
        "policies": """
            SELECT schemaname || '.' || tablename || ' ' || policyname || ' ' || permissive || ' ' || roles::text || ' ' || cmd
                   || ' using=' || coalesce(qual, '') || ' check=' || coalesce(with_check, '') FROM pg_policies""",
        "functions": f"""
            SELECT n.nspname || '.' || p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ') secdef=' || p.prosecdef
                   || ' vol=' || p.provolatile::text || ' lang=' || p.prolang::regclass::text || ' owner=' || p.proowner::regrole::text
                   || ' config=' || coalesce(p.proconfig::text, '') || ' ret=' || p.prorettype::regtype::text
                   || ' acl=' || coalesce((SELECT string_agg(x, ',' ORDER BY x) FROM unnest(coalesce(p.proacl, acldefault('f'::"char", p.proowner))::text[]) x), '')
                   || ' body=' || md5(p.prosrc)
              FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname IN {ns}""",
        "schemas": """SELECT nspname || ' owner=' || nspowner::regrole::text || ' acl=' || coalesce(nspacl, acldefault('n'::"char", nspowner))::text FROM pg_namespace WHERE nspname IN ('public', 'clinical_private')""",
        "default_privileges": "SELECT defaclrole::regrole::text || ' ' || coalesce(defaclnamespace::regnamespace::text, '') || ' ' || defaclobjtype::text || ' ' || defaclacl::text FROM pg_default_acl",
        "extensions": "SELECT extname FROM pg_extension",
        "roles": """
            SELECT rolname || ' super=' || rolsuper || ' login=' || rolcanlogin || ' bypassrls=' || rolbypassrls || ' createrole=' || rolcreaterole
              FROM pg_roles WHERE rolname = ANY(%s)""",
        "memberships": "SELECT r.rolname || ' in ' || g.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member JOIN pg_roles g ON g.oid = m.roleid WHERE r.rolname = ANY(%s)",
    }
    out = {}
    for name, sql in sections.items():
        params = (APP_ROLES,) if "%s" in sql else ()
        out[name] = sorted(r[0] for r in conn.execute(sql, params).fetchall())
    return out


def diff(left: dict, right: dict, ignore: tuple = ()) -> dict[str, tuple[list, list]]:
    result = {}
    for section in left:
        if section in ignore:
            continue
        only_left = sorted(set(left[section]) - set(right[section]))
        only_right = sorted(set(right[section]) - set(left[section]))
        if only_left or only_right:
            result[section] = (only_left[:6], only_right[:6])
    return result


def history(conn):
    return [tuple(r) for r in conn.execute("SELECT version, name, checksum FROM schema_migrations ORDER BY version")]


def data_digest(conn, columns_by_table: dict[str, list[str]]) -> dict[str, str]:
    out = {}
    for table, cols in columns_by_table.items():
        listed = ", ".join(f'"{c}"' for c in cols)
        out[table] = conn.execute(
            f"SELECT coalesce(md5(string_agg(row({listed})::text, '|' ORDER BY row({listed})::text)), 'empty') FROM {table}"
        ).fetchone()[0]  # noqa: S608
    return out


def _columns_now(conn):
    cols: dict[str, list[str]] = {}
    for table, column in conn.execute(
        "SELECT c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid WHERE c.relnamespace = 'public'::regnamespace "
        "AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped ORDER BY 1, a.attnum"
    ):
        if table != "schema_migrations":  # the history gains rows by design
            cols.setdefault(table, []).append(column)
    return cols


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 1 + 2. FRESH APPLY == schema.sql; CHECKSUMS
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestFreshApplyEqualsSchemaSql:
    def test_every_migration_has_its_checksum_stamped_in_schema_sql_and_a_rollback_from_0014(self):
        migrations = migrate.discover()
        assert (
            [m.version for m in migrations] == list(range(1, 62))
        )  # 0061 (a login may be reached by a mobile number) follows 0060; 0060 (India privacy defaults) follows 0059; 0059: support desk; 0058: staff computers; 0057: pipeline runs; 0056: staff alerts; 0055: hospital setup for support admins; 0054: support team roles; 0053: safe fixes by GEPER support; 0052: staff requests; 0051: staff network ranges; 0050: support ticket files for offline hospitals; 0049: GEPER support tickets; 0048: patient detail changes; 0047: knowledge base for Soma; 0046: analysis requests (staff UI route 4); 0045: record provenance; 0044: hospital directory; 0043: report list sort index; 0040: patient report summaries (option B1); 0033: BE-011 incident fields; 0032: BE-008 shared rate limits; 0028: audit-log anchoring (QA-FINDING-003); 0029-0031: INDIA COMPLIANCE ENGINEERING (guardian consent, request periods, breach ledger); 0025: ONB-41 + ONB-51 (24 -> 25); 0026: genomic result documents (26); 0027: DPDP Data Principal requests (27); 0034-0037 (QA-OBS-004 client context, QA-BUG-010 failed QC final, QA-BUG-002 duplicate decisions, India DOB timezone) follow 0033; 0038 (BE-019 idempotency keys) follows 0037; 0039 (patient order-cancellation requests) follows 0038
        schema = re.sub(
            r"\s+", " ", (ROOT / "clinical" / "schema.sql").read_text(encoding="utf-8")
        )  # the stamp block is column-aligned
        for m in migrations:
            assert f"({m.version}, '{m.name}', '{m.checksum}')" in schema, m.name
            assert m.checksum == hashlib.sha256(m.path.read_bytes()).hexdigest() or m.checksum == migrate.checksum_of(
                m.path.read_bytes()
            )
        for m in migrations:
            if m.version >= 14:
                assert (ROLLBACKS / f"{m.path.stem}.rollback.sql").is_file(), m.name

    def test_the_catalogue_of_a_migrated_database_equals_the_catalogue_built_from_schema_sql(self):
        from clinical.tests.migration_db import connect, scratch_database

        with scratch_database("v1_schema") as schema_dsn, connect(schema_dsn) as conn_schema:
            conn_schema.execute(
                (ROOT / "clinical" / "schema.sql").read_text(encoding="utf-8")
            )  # a fresh database, exactly as bootstrap does
            conn_schema.commit()
            snap_schema = catalogue_snapshot(conn_schema)
            hist_schema = history(conn_schema)
        with scratch_database("v1_fresh") as dsn, connect(dsn) as c:
            applied = migrate.migrate(c)
            c.commit()
            assert applied == tuple(range(1, 62)), (
                applied
            )  # 0061 (a login may be reached by a mobile number) follows 0060; 0060 (India privacy defaults) follows 0059; 0059 (support desk) follows 0058; 0058 (staff computers) follows 0057; 0057 (pipeline runs) follows 0056; 0056 (staff alerts) follows 0055; 0055 (hospital setup for support admins) follows 0054; 0054 (support team roles) follows 0053; 0053 (support actions) follows 0052; 0052 (staff requests) follows 0051; 0051 (staff network ranges) follows 0050; 0050 (support ticket files) follows 0049; 0049 (GEPER support tickets) follows 0048; 0048 (patient detail changes) follows 0047; 0047 (knowledge base) follows 0046; 0046 (analysis requests) follows 0045; 0045 (record provenance) follows 0044 (hospital directory), which follows 0043 (report list index) and 0042; 0041 (cancellation reason) and 0042 (sign-in phone) follow 0040; 0040 (patient report summaries) follows 0039; 0038 (BE-019 idempotency keys) follows 0037; 0039 (patient order-cancellation requests) follows 0038
            snap_migrated = catalogue_snapshot(c)
            hist_migrated = history(c)
            differences = diff(snap_schema, snap_migrated)
            assert differences == {}, differences
            assert (
                hist_schema == hist_migrated and len(hist_migrated) == 61
            )  # 0061 (a login may be reached by a mobile number) follows 0060; 0060 (India privacy defaults) follows 0059; 0059 (support desk); 0058 (staff computers); 0057 (pipeline runs); 0056 (staff alerts); 0055 (hospital setup for support admins); 0054 (support team roles); 0053 (support actions); 0052 (staff requests); 0051 (staff network ranges); 0050 (support ticket files); 0049 (GEPER support tickets); 0048 (patient detail changes); 0047 (knowledge base); 0046 (analysis requests); 0045 (record provenance); 0044 (hospital directory); 0043 (report list index); 0041 (cancellation reason) and 0042 (sign-in phone) follow 0040; 0040 (patient report summaries) follows 0039; 0038 (BE-019 idempotency keys) follows 0037; 0039 (patient order-cancellation requests) follows 0038
            assert [(v, n, ck) for v, n, ck in hist_migrated] == [
                (m.version, m.name, m.checksum) for m in migrate.discover()
            ]
            # the runner's own drift check, as the request role's readiness probe uses it
            state = migrate.inspect_state(c)
            assert not getattr(state, "drift", None) and not getattr(state, "pending", ()), state
            assert migrate.migrate(c) == ()  # a repeat applies nothing
            c.commit()
            assert diff(snap_migrated, catalogue_snapshot(c)) == {}

    def test_rerunning_0022_and_0023_on_a_migrated_database_is_refused_and_changes_nothing(self):
        from clinical.tests.migration_db import connect, scratch_database

        with scratch_database("v1_replay") as dsn, connect(dsn) as c:
            migrate.migrate(c)
            c.commit()
            before, hist = catalogue_snapshot(c), history(c)
            c.execute("DELETE FROM schema_migrations WHERE version IN (22, 23)")
            c.commit()
            with pytest.raises(Exception) as caught:  # noqa: PT011  (a duplicate-object error from the second CREATE; the runner may wrap it)
                migrate.migrate(c)
            c.rollback()
            assert "already exists" in str(caught.value) or caught.type.__name__.startswith(
                ("Migration", "Duplicate")
            ), repr(caught.value)
            # DDL is transactional: the failed run changed nothing (restore the two history rows, then compare)
            with connect(dsn) as c2:
                assert diff(before, catalogue_snapshot(c2)) == {}
                assert [h for h in history(c2) if h[0] < 22] == [h for h in hist if h[0] < 22]


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 4 + 5. A DATABASE HOLDING DATA; ROLLBACK; RE-APPLY
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestDataSurvivesAndTheRollbackRestoresTheCatalogue:
    def test_data_is_unchanged_through_0022_0023_both_rollbacks_and_the_reapply_and_every_catalogue_state_matches(self):

        from clinical.data_access import BcryptHasher, DataAccess
        from clinical.tests.migration_db import connect, scratch_database

        rollback_22 = (ROLLBACKS / "0022_database_authenticated_tenant_isolation.rollback.sql").read_text(
            encoding="utf-8"
        )
        rollback_23 = (ROLLBACKS / "0023_application_cutover_legacy_role_retirement.rollback.sql").read_text(
            encoding="utf-8"
        )
        rollback_24 = (ROLLBACKS / "0024_platform_operators_and_onboarding.rollback.sql").read_text(encoding="utf-8")
        all_migrations = migrate.discover()
        with scratch_database("v1_data") as dsn, connect(dsn) as c:
            migrate.migrate(c, tuple(m for m in all_migrations if m.version <= 21))
            c.commit()
            snap21 = catalogue_snapshot(c)
            # DATA at 0021: two organisations with real users (through the application's own code) and a row in every organisation table
            dao = DataAccess(c, password_hasher=BcryptHasher(rounds=4))
            orgs = [dao.create_organisation("Org A"), dao.create_organisation("Org B")]
            for i, org in enumerate(orgs):
                dao.create_user(org, f"u{i}@org.test", "password")
            c.commit()
            c.execute("SET session_replication_role = replica")
            tables = org_scoped_tables(c)
            for org in orgs:
                for table in tables:
                    if c.execute(f"SELECT count(*) FROM {table} WHERE org_id = %s", (org,)).fetchone()[0] == 0:  # noqa: S608
                        seed_table_for(c, table, org)
            c.execute("SET session_replication_role = origin")
            c.commit()
            columns_21 = _columns_now(c)
            digest_21 = data_digest(c, columns_21)
            assert sum(1 for v in digest_21.values() if v != "empty") >= 38, "the data set must be non-trivial"

            migrate.migrate(c, tuple(m for m in all_migrations if m.version <= 22))
            c.commit()
            snap22 = catalogue_snapshot(c)
            assert data_digest(c, columns_21) == digest_21, "0022 changed data"

            # 0023 ALONE (0024 is staged below: its rollback comes first on the way back down)
            migrate.migrate(c, tuple(m for m in all_migrations if m.version <= 23))
            c.commit()
            snap23, hist23 = catalogue_snapshot(c), history(c)
            assert data_digest(c, columns_21) == digest_21, "0023 changed data"
            assert snap22 != snap23 and snap21 != snap22 and hist23[-1][0] == 23
            assert [t for t in org_scoped_tables(c)] == tables  # and the new tables are not organisation-scoped tables

            # 0024 on top: nothing of the 0021 data changes, and its rollback returns EXACTLY the state after 0023 (privileges included)
            assert migrate.migrate(c, tuple(m for m in all_migrations if m.version <= 24)) == (24,)
            c.commit()
            snap24, hist24 = catalogue_snapshot(c), history(c)
            assert snap24 != snap23 and hist24[-1][0] == 24 and len(hist24) == 24
            assert data_digest(c, columns_21) == digest_21, "0024 changed data"
            c.execute(rollback_24)
            c.commit()
            assert diff(snap23, catalogue_snapshot(c)) == {}, (
                "rollback of 0024 does not return the catalogue to the state after 0023"
            )
            assert data_digest(c, columns_21) == digest_21, "the rollback of 0024 changed data"

            c.execute(rollback_23)
            c.commit()
            assert diff(snap22, catalogue_snapshot(c)) == {}, (
                "rollback of 0023 does not return the catalogue to the state after 0022"
            )
            assert data_digest(c, columns_21) == digest_21
            c.execute(rollback_22)
            c.commit()
            assert diff(snap21, catalogue_snapshot(c)) == {}, (
                "rollback of 0022 does not return the catalogue to the state after 0021"
            )
            assert data_digest(c, columns_21) == digest_21, "the rollbacks changed data"
            # the history is the operator's to reconcile: the rollback files do not touch it
            assert history(c) == hist24

            c.execute("DELETE FROM schema_migrations WHERE version IN (22, 23, 24)")
            c.commit()
            assert migrate.migrate(c, tuple(m for m in all_migrations if m.version <= 24)) == (22, 23, 24)
            c.commit()
            assert diff(snap24, catalogue_snapshot(c)) == {}, "re-applying does not reproduce the state after 0024"
            assert data_digest(c, columns_21) == digest_21
            assert history(c) == hist24

    def test_the_rollback_of_0023_reopens_the_legacy_bypass_exactly_as_documented(self):
        """The rollback is only for restoring the pre-cutover application: it must give clinical_app its old reach back (SELECT on tenant
        tables, with no tenant policy). Asserting it keeps the documentation honest."""
        from clinical.tests.migration_db import connect, scratch_database

        rollback_23 = (ROLLBACKS / "0023_application_cutover_legacy_role_retirement.rollback.sql").read_text(
            encoding="utf-8"
        )
        rollback_24 = (ROLLBACKS / "0024_platform_operators_and_onboarding.rollback.sql").read_text(encoding="utf-8")
        with scratch_database("v1_rb") as dsn, connect(dsn) as c:
            migrate.migrate(c)
            c.commit()
            assert not c.execute("SELECT has_table_privilege('clinical_app', 'samples', 'SELECT')").fetchone()[0]
            c.execute((ROLLBACKS / "0059_support_desk.rollback.sql").read_text(encoding="utf-8"))  # the newest first
            c.execute((ROLLBACKS / "0056_staff_alerts.rollback.sql").read_text(encoding="utf-8"))  # the newest but one
            c.execute(
                (ROLLBACKS / "0055_hospital_setup_support_admins.rollback.sql").read_text(encoding="utf-8")
            )  # replaces 0054's permission table
            c.execute(
                (ROLLBACKS / "0054_support_team_roles.rollback.sql").read_text(encoding="utf-8")
            )  # redefines 0024-0053 functions
            c.execute(
                (ROLLBACKS / "0053_support_access_actions.rollback.sql").read_text(encoding="utf-8")
            )  # references support_tickets
            c.execute(
                (ROLLBACKS / "0052_staff_requests.rollback.sql").read_text(encoding="utf-8")
            )  # references support_tickets
            c.execute(
                (ROLLBACKS / "0049_support_tickets.rollback.sql").read_text(encoding="utf-8")
            )  # 0049 references `platform_operators` (0024): it is rolled back first
            c.execute((ROLLBACKS / "0045_record_provenance.rollback.sql").read_text(encoding="utf-8"))
            c.execute(
                (ROLLBACKS / "0044_hospital_directory.rollback.sql").read_text(encoding="utf-8")
            )  # 0044 references `platform_operators` (0024): it is rolled back before 0024
            c.execute(
                (ROLLBACKS / "0028_audit_log_anchoring.rollback.sql").read_text(encoding="utf-8")
            )  # 0028 is the newest: it is rolled back first
            c.execute(
                (ROLLBACKS / "0026_genomic_result_documents.rollback.sql").read_text(encoding="utf-8")
            )  # 0026 sits under it: rolled back next
            c.execute(
                (ROLLBACKS / "0025_platform_credential_verifier_and_onboarding_audit.rollback.sql").read_text(
                    encoding="utf-8"
                )
            )  # 0025 sits on top of 0024: it is rolled back next
            c.execute(
                rollback_24
            )  # 0024 sits on top of 0023: it is rolled back next (the reverse order of the migrations)
            c.execute(rollback_23)
            c.commit()
            assert c.execute("SELECT has_table_privilege('clinical_app', 'samples', 'SELECT')").fetchone()[0]
            assert c.execute("SELECT count(*) FROM pg_policies WHERE policyname = 'legacy_app'").fetchone()[0] > 0
