"""
clinical/tests/test_rem_data_preflight.py
─────────────────────────────────────────
THE READ-ONLY DATA PREFLIGHT for migrations 0012 and 0013 (`clinical/migration_preflight.py`, surfaced by
`python -m clinical.migrate --preflight`). Founder ruling F4: if existing rows are invalid, STOP AND REPORT them for
authorised human review; NEVER repair them automatically.

WHAT IS PROVED, each against a real PostgreSQL:
  * STATIC: every statement is a lone SELECT; no write keyword anywhere; the detail queries name no personal field.
  * READ ONLY AT RUN TIME: the checks run in a READ ONLY transaction, so even a statement that tried to write would be
    refused by the server (a planted INSERT check raises ReadOnlySqlTransaction and the table is unchanged).
  * EACH CHECK FINDS WHAT IT IS FOR: a clean database at version 11 finds nothing; each planted violation (a doubled
    retraction, a forked chain, a first-amendment duplicate, and every one of the eleven actor columns, both as "no such
    user" and "user of another organisation") is found exactly once and attributed to the right check.
  * IT AGREES WITH THE MIGRATION: whatever the preflight flags is what the migration then refuses with, and the database is
    byte-identical before and after both.
  * NOTHING IS CHANGED by running it (a digest of the affected tables is unchanged), and the command line exits 5 with a
    STOP message and prints counts only; the identifier listing is a separate, explicit command.
"""

from __future__ import annotations

import re
import uuid

import pytest

from clinical import migrate, migration_preflight
from clinical.tests import test_dbp11_migration_0012_report_chain_uniqueness as t12
from clinical.tests import test_dbp32_migration_0013_actor_integrity_and_indexes as t13
from clinical.tests.migration_db import connect, require_psycopg, scratch_database

WRITE_WORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|TRUNCATE|DROP|ALTER|CREATE|GRANT|REVOKE|COPY|CALL|MERGE|LOCK|VACUUM|REINDEX|COMMENT)\b",
    re.I,
)
PERSONAL = re.compile(r"\b(name|dob|email|reason|note|password|hash|ip_address|details|gene|path|checksum)\b", re.I)


def _digest(connection):
    tables = (
        "report_retractions",
        "amendments",
        "reports",
        "orders",
        "samples",
        "consents",
        "tests",
        "test_genes",
        "role_assignments",
        "sessions",
        "users",
    )
    return {
        t: connection.execute(
            f"SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM {t} x"
        ).fetchone()[0]
        for t in tables
    }


def _results(connection, versions):
    connection.rollback()
    return {r.label: r for r in migration_preflight.run_data_preflight(connection, versions)}


def _only_nonzero(results):
    return {label: r.violations for label, r in results.items() if r.violations}


class TestStatic:
    def test_every_statement_is_a_lone_select_and_nothing_can_write(self):
        assert migration_preflight.CHECKS
        for check in migration_preflight.CHECKS:
            for sql in (check.count_sql, check.detail_sql):
                assert sql.lstrip().upper().startswith(("SELECT", "WITH")), sql
                assert ";" not in sql, sql
                assert not WRITE_WORDS.search(sql), (check.label, WRITE_WORDS.search(sql).group(0))

    def test_the_detail_queries_select_identifiers_and_counts_only(self):
        for check in migration_preflight.CHECKS:
            selected = check.detail_sql.split(" FROM ")[0]
            assert not PERSONAL.search(selected), (check.label, selected)

    def test_there_is_a_check_for_every_blocking_condition_of_both_migrations(self):
        labels12 = [c.label for c in migration_preflight.checks_for([12])]
        labels13 = [c.label for c in migration_preflight.checks_for([13])]
        assert len(labels12) == 3 and len(labels13) == 11
        for _table, _pk, col, _extra in t13.ACTORS:
            assert any(f".{col} " in label for label in labels13), col

    def test_every_execute_call_in_the_module_is_a_select_or_the_read_only_marker(self):
        """AST, not text: remedy messages the module PRINTS (for example 'DROP INDEX x, then build it again') are not
        statements it runs. What matters is what reaches `.execute(...)`."""
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(migration_preflight))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "execute"]
        assert len(calls) >= 6, "the scan must actually find the module's execute calls"
        for call in calls:
            first = call.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                text = first.value
            elif isinstance(first, ast.JoinedStr):
                text = "".join(v.value for v in first.values if isinstance(v, ast.Constant))
            else:
                continue  # a Name such as check.count_sql: those strings are covered by the CHECKS test above
            head = text.lstrip().upper()
            assert head.startswith(("SELECT", "WITH")) or head == "SET TRANSACTION READ ONLY", text


class TestRunsReadOnly:
    def test_a_check_that_tried_to_write_is_refused_by_the_server_and_the_table_is_unchanged(self, monkeypatch):
        psycopg = require_psycopg()
        evil = migration_preflight.DataCheck(
            12,
            "evil",
            ("organisations",),
            "INSERT INTO organisations (name, created_at) VALUES ('x', now()) RETURNING 1",
            "SELECT 1",
        )
        monkeypatch.setattr(migration_preflight, "CHECKS", (evil,))
        with scratch_database("rem_pre") as dsn:
            t12._at(dsn, 11)
            with connect(dsn) as c:
                before = c.execute("SELECT count(*) FROM organisations").fetchone()[0]
                with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                    migration_preflight.run_data_preflight(c, [12])
                c.rollback()
                assert c.execute("SELECT count(*) FROM organisations").fetchone()[0] == before

    def test_an_empty_database_reports_not_applicable_never_passed(self):
        with scratch_database("rem_pre") as dsn:
            with connect(dsn) as c:
                results = migration_preflight.run_data_preflight(c, [12, 13])
        assert results and all(r.violations is None and "absent" in r.note for r in results), results


class TestFindsWhatItIsFor:
    def test_a_clean_database_at_version_11_finds_nothing(self):
        with scratch_database("rem_pre") as dsn:
            t13._at(dsn, 11)
            with connect(dsn) as c:
                with c.cursor() as cur:
                    t13._world(cur, genes_have_org=False)
                    t12._world(cur, reports=3)
                c.commit()
                results = _results(c, [12, 13])
                assert len(results) == 14
                assert all(r.violations == 0 for r in results.values()), _only_nonzero(results)

    def test_each_report_chain_violation_is_found_once_and_attributed(self):
        with scratch_database("rem_pre") as dsn:
            t12._at(dsn, 11)
            with connect(dsn) as c:
                with c.cursor() as cur:
                    org, user, reps = t12._world(cur)
                    t12._retract(cur, org, user, reps[0])
                    t12._retract(cur, org, user, reps[0])  # doubled retraction
                    a1 = t12._amend(cur, org, user, reps[2])
                    t12._amend(cur, org, user, reps[2])  # a second FIRST amendment
                    t12._amend(cur, org, user, reps[3], supersedes=None)
                    b1 = t12._amend(cur, org, user, reps[3], supersedes=a1)
                    t12._amend(cur, org, user, reps[3], supersedes=a1)  # two successors of a1
                    del b1
                c.commit()
                found = _only_nonzero(_results(c, [12]))
        assert len(found) == 3, found
        assert any("retracted more than once" in k and v == 1 for k, v in found.items()), found
        assert any("more than one successor" in k or "superseded by more than one" in k for k in found), found
        assert any("more than one first amendment" in k for k in found), found

    @pytest.mark.parametrize("table, pk, col, extra", t13.ACTORS, ids=[f"{t}.{c}" for t, _, c, _ in t13.ACTORS])
    @pytest.mark.parametrize("kind", ["no_such_user", "user_of_another_organisation"])
    def test_each_actor_column_is_found_once_and_nothing_else_is(self, table, pk, col, extra, kind):
        with scratch_database("rem_pre") as dsn:
            t13._at(dsn, 12)
            with connect(dsn) as c:
                with c.cursor() as cur:
                    ids = t13._world(cur, genes_have_org=False)
                    cur.execute("SET session_replication_role = replica")
                    t13._set_actor(cur, table, pk, col, extra, uuid.uuid4() if kind == "no_such_user" else ids["ub"])
                    cur.execute("SET session_replication_role = DEFAULT")
                c.commit()
                found = _only_nonzero(_results(c, [13]))
                assert len(found) == 1 and list(found.values()) == [1], found
                assert f"{table}.{col} " in next(iter(found)), found
                # AGREES WITH THE MIGRATION: it refuses with exactly this column, and the database is untouched
                psycopg = require_psycopg()
                before = _digest(c)
                with pytest.raises(psycopg.errors.RaiseException) as info:
                    migrate.migrate(c, t13._upto(13))
                c.rollback()
                assert f"{table}.{col}=1" in str(info.value)
                assert "no rows are repaired automatically" in str(info.value)
                assert _digest(c) == before


class TestCommandLine:
    def _env(self, monkeypatch, dsn):
        monkeypatch.setenv("CLINICAL_BOOTSTRAP_DSN", dsn)

    def test_preflight_exits_5_with_a_stop_message_counts_only_and_changes_nothing(self, monkeypatch, capsys):
        with scratch_database("rem_pre") as dsn:
            t12._at(dsn, 11)
            with connect(dsn) as c:
                with c.cursor() as cur:
                    org, user, reps = t12._world(cur)
                    t12._retract(cur, org, user, reps[0])
                    t12._retract(cur, org, user, reps[0])
                c.commit()
                before = _digest(c)
            self._env(monkeypatch, dsn)
            code = migrate.main(["--preflight"])
            out = capsys.readouterr().out
            assert code == 5, (code, out)
            assert "BLOCKS the migration: 1 group(s)" in out and "retracted more than once" in out, out
            assert (
                "STOP (data): existing rows would make a pending migration refuse" in out
                and "NOT repaired by any command" in out
            ), out
            assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out), (
                "no identifier in --preflight"
            )
            with connect(dsn) as c:
                assert _digest(c) == before
                assert c.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 11

    def test_a_clean_database_exits_0_and_says_none_would_block(self, monkeypatch, capsys):
        with scratch_database("rem_pre") as dsn:
            t12._at(dsn, 11)
            self._env(monkeypatch, dsn)
            code = migrate.main(["--preflight"])
            out = capsys.readouterr().out
        assert code == 0 and "none would block" in out and "pending migrations : 12, 13" in out, out

    def test_the_details_command_lists_identifiers_for_the_reviewer_and_repairs_nothing(self, monkeypatch, capsys):
        with scratch_database("rem_pre") as dsn:
            t12._at(dsn, 11)
            with connect(dsn) as c:
                with c.cursor() as cur:
                    org, user, reps = t12._world(cur)
                    t12._retract(cur, org, user, reps[0])
                    t12._retract(cur, org, user, reps[0])
                c.commit()
                before = _digest(c)
            self._env(monkeypatch, dsn)
            code = migration_preflight.main(["--details", "12"])
            captured = capsys.readouterr()
            assert code == 5, captured
            assert str(reps[0]) in captured.out and str(org) in captured.out, captured.out
            assert "Nothing listed here is repaired by any command" in captured.err
            with connect(dsn) as c:
                assert _digest(c) == before

    def test_the_details_command_exits_0_on_a_clean_database(self, monkeypatch, capsys):
        with scratch_database("rem_pre") as dsn:
            t12._at(dsn, 11)
            self._env(monkeypatch, dsn)
            assert migration_preflight.main(["--details", "13"]) == 0


# ─── review remediation: "not evaluated" is never a pass, units, and the operator prerequisites ──────────────────────────

AUDIT_BUILD = 'CREATE INDEX CONCURRENTLY audit_org_timestamp ON audit_log (org_id, "timestamp", log_id)'


def _v12_with_audit_row(dsn):
    t13._at(dsn, 12)
    with connect(dsn) as c:
        with c.cursor() as cur:
            t13._world(cur, genes_have_org=False)
            cur.execute("INSERT INTO audit_log (\"timestamp\", action) VALUES (now(), 'rem_probe')")
        c.commit()


def _findings(dsn, versions=(13,)):
    with connect(dsn) as c:
        return migration_preflight.prerequisite_findings(c, list(versions))


def _migrate_fails_or_refuses(dsn, upto=13):
    psycopg = require_psycopg()
    with connect(dsn) as c:
        with pytest.raises(psycopg.errors.Error) as info:
            migrate.migrate(c, t13._upto(upto))
        c.rollback()
        return info.value


class TestNotEvaluatedIsNeverAPass:
    def test_an_empty_database_says_nothing_could_be_evaluated_and_does_not_say_none_would_block(self):
        with scratch_database("rem_pre") as dsn, connect(dsn) as c:
            text, blocking = migrate.preflight_report(c)
        # 15 = the 14 checks of migrations 0012 and 0013 + 1 of MIGRATION 0024 (accounts whose e-mail differs only in letter case; hospital onboarding)
        assert "0 of 15 could be evaluated" in text and "NOT a pass" in text, text
        assert "none would block" not in text, text
        assert "NOT EVALUATED" in text and blocking == 0, (text, blocking)

    def test_a_database_where_every_check_runs_still_says_none_would_block(self):
        with scratch_database("rem_pre") as dsn:
            t12._at(dsn, 11)
            with connect(dsn) as c:
                text, blocking = migrate.preflight_report(c)
        assert "15 of 15 evaluated, none would block" in text and blocking == 0, text  # 14 + the 0024 check (see above)


class TestUnitsMatchWhatIsCounted:
    def test_report_chain_findings_are_groups_and_actor_findings_are_rows(self):
        with scratch_database("rem_pre") as dsn:
            t12._at(dsn, 11)
            with connect(dsn) as c:
                with c.cursor() as cur:
                    org, user, reps = t12._world(cur)
                    t12._retract(cur, org, user, reps[0])
                    t12._retract(cur, org, user, reps[0])
                    ids = t13._world(cur, genes_have_org=False)
                    cur.execute("SET session_replication_role = replica")
                    t13._set_actor(cur, "orders", "order_id", "ordered_by", "", uuid.uuid4())
                    cur.execute("SET session_replication_role = DEFAULT")
                    del ids
                c.commit()
                text, _ = migrate.preflight_report(c)
        assert "BLOCKS the migration: 1 group(s): reports retracted more than once" in text, text
        assert "BLOCKS the migration: 1 row(s): orders.ordered_by" in text, text


class TestOperatorPrerequisitesAreReportedBeforeTheWindow:
    def test_a_populated_audit_log_with_no_index_is_action_required_and_the_migration_agrees(self):
        psycopg = require_psycopg()
        with scratch_database("rem_pre") as dsn:
            _v12_with_audit_row(dsn)
            found = _findings(dsn)
            assert [(f.version, f.severity) for f in found] == [(13, "ACTION REQUIRED")], found
            assert AUDIT_BUILD in found[0].remedy.replace(";", ""), found[0].remedy
            error = _migrate_fails_or_refuses(dsn)
            assert isinstance(error, psycopg.errors.RaiseException) and "has not been built" in str(error)
            with connect(dsn, autocommit=True) as c:
                c.execute(AUDIT_BUILD)
            assert _findings(dsn) == [], "after the operator builds it there is nothing outstanding"
            with connect(dsn) as c:
                assert migrate.migrate(c, t13._upto(13)) == (13,)

    def test_an_invalid_index_is_action_required_drop_and_rebuild(self):
        with scratch_database("rem_pre") as dsn:
            _v12_with_audit_row(dsn)
            with connect(dsn, autocommit=True) as c:
                c.execute(AUDIT_BUILD)
                c.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'audit_org_timestamp'::regclass")
            found = _findings(dsn)
            assert (
                len(found) == 1
                and found[0].severity == "ACTION REQUIRED"
                and "DROP INDEX audit_org_timestamp" in found[0].remedy
            )
            assert "not valid, ready and live" in found[0].label
            assert "agreed index" in str(_migrate_fails_or_refuses(dsn))

    @pytest.mark.parametrize(
        "name, table, ddl",
        [
            ("audit_org_timestamp", "audit_log", "CREATE INDEX audit_org_timestamp ON audit_log (org_id, log_id)"),
            ("orders_org_created", "orders", "CREATE INDEX orders_org_created ON orders (org_id, created_at)"),
            (
                "fastq_sets_org_sample",
                "fastq_sets",
                "CREATE UNIQUE INDEX fastq_sets_org_sample ON fastq_sets (org_id, sample_id)",
            ),
        ],
    )
    def test_an_index_of_the_same_name_and_another_definition_is_a_conflict_and_the_migration_agrees(
        self, name, table, ddl
    ):
        with scratch_database("rem_pre") as dsn:
            t13._at(dsn, 12)
            with connect(dsn, autocommit=True) as c:
                c.execute(ddl)
            found = _findings(dsn)
            assert len(found) == 1 and found[0].severity == "CONFLICT" and name in found[0].label, found
            assert "not the agreed index" in str(_migrate_fails_or_refuses(dsn))

    def test_a_table_squatting_on_the_index_name_is_a_conflict(self):
        with scratch_database("rem_pre") as dsn:
            t13._at(dsn, 12)
            with connect(dsn, autocommit=True) as c:
                c.execute("CREATE TABLE audit_org_timestamp (x int)")
            found = _findings(dsn)
            assert len(found) == 1 and "is not an index" in found[0].label, found
            assert "not the agreed index" in str(_migrate_fails_or_refuses(dsn))

    def test_an_existing_constraint_or_column_the_migration_would_add_is_a_conflict(self):
        with scratch_database("rem_pre") as dsn:
            t13._at(dsn, 12)
            with connect(dsn, autocommit=True) as c:
                c.execute("ALTER TABLE test_genes ADD COLUMN org_id UUID")
                c.execute("ALTER TABLE orders ADD CONSTRAINT orders_ordered_by_user_fk CHECK (true)")
            labels = " | ".join(f.label for f in _findings(dsn))
            assert "constraint orders_ordered_by_user_fk already exists on orders" in labels, labels
            assert "test_genes.org_id already exists" in labels, labels
            _migrate_fails_or_refuses(dsn)

    def test_a_stray_unique_index_with_a_0012_name_is_a_conflict(self):
        with scratch_database("rem_pre") as dsn:
            t12._at(dsn, 11)
            with connect(dsn, autocommit=True) as c:
                c.execute(
                    "CREATE UNIQUE INDEX report_retractions_one_per_report ON report_retractions (org_id, report_id)"
                )
            found = _findings(dsn, (12,))
            assert len(found) == 1 and found[0].version == 12 and found[0].severity == "CONFLICT", found
            _migrate_fails_or_refuses(dsn, upto=12)

    def test_the_prerequisite_report_is_read_only_prints_names_only_and_exits_5(self, monkeypatch, capsys):
        with scratch_database("rem_pre") as dsn:
            _v12_with_audit_row(dsn)
            with connect(dsn) as c:
                c.execute(
                    'INSERT INTO audit_log ("timestamp", action, details) VALUES (now(), \'x\', \'{"name": "patient-secret-literal"}\')'
                )
                c.commit()
                before = _digest(c)
            monkeypatch.setenv("CLINICAL_BOOTSTRAP_DSN", dsn)
            code = migrate.main(["--preflight"])
            out = capsys.readouterr().out
            assert code == 5, (code, out)
            assert "prerequisite 0013: ACTION REQUIRED" in out and "STOP (operator)" in out, out
            assert "CREATE INDEX CONCURRENTLY audit_org_timestamp ON audit_log" in out, out
            assert "patient-secret-literal" not in out and not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}", out), (
                out
            )
            with connect(dsn) as c:
                assert _digest(c) == before
                assert c.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 12
            assert migration_preflight.main(["--details", "13"]) == 5
            assert "prerequisite 0013: ACTION REQUIRED" in capsys.readouterr().out


class TestMigration0026Prerequisites:
    """0026 creates `genomic_result_documents` and its trigger function; a stray copy of either is a CONFLICT learned before the
    window, never adopted. Nothing is reported for a database where 0026 is not pending or nothing stands in its way."""

    def test_a_stray_table_or_function_is_a_conflict_and_a_clean_database_has_none(self):
        with scratch_database("rem_pre") as dsn:
            assert _findings(dsn, (26,)) == []
            with connect(dsn) as c:
                c.execute("CREATE TABLE public.genomic_result_documents (x int)")
                c.execute(
                    "CREATE FUNCTION public.genomic_result_documents_immutable() RETURNS trigger LANGUAGE plpgsql "
                    "AS $$ BEGIN RETURN NULL; END $$"
                )
                c.commit()
            found = _findings(dsn, (26,))
            assert [(f.version, f.severity) for f in found] == [(26, "CONFLICT"), (26, "CONFLICT")], found
            assert "genomic_result_documents already exists" in found[0].label
            assert "genomic_result_documents_immutable() already exists" in found[1].label
            assert _findings(dsn, (13,)) == [], "only a pending 0026 reports it"
