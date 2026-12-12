"""
clinical/migration_preflight.py
───────────────────────────────
READ-ONLY DATA PREFLIGHT for migrations that REFUSE when existing rows would violate a new key.

WHY THIS EXISTS. Migrations 0012 (report chain uniqueness) and 0013 (actor integrity) check the existing rows themselves
and refuse, changing nothing, if any would break the new constraint. That is the safe behaviour, but an operator should
learn it BEFORE a deployment window, not from a refused init job. `python -m clinical.migrate --preflight` runs the checks
below for every PENDING migration and reports how many groups would block it; this module's own command prints the
identifiers of those groups for an authorised reviewer.

WHAT THIS DOES NOT DO, ON PURPOSE (founder ruling, F4): it never repairs, deletes, re-attributes or rewrites a row, and it
contains no statement that could. Every statement is a single SELECT, and the connection is put in a READ ONLY
transaction first, so even a faulty statement could not write. A finding is reported for AUTHORISED HUMAN REVIEW (the
data owner or clinical governance); deciding which row stands is theirs.

WHAT IT REPORTS. `count_sql` yields one number per check (how many violating groups); the command line prints the number
and the label, never a row. `detail_sql` (used only by `python -m clinical.migration_preflight --details VERSION`) yields
identifiers and counts only: organisation, report, amendment, retraction and actor UUIDs. It selects no name, date of birth,
free text, reason, e-mail or any other patient or personal field.

A check whose table does not exist yet (a database older than the migration's dependencies) is reported as not applicable,
never as passed.

Every query here is also a CHECK ON ITSELF: `tests/test_rem_data_preflight.py` asserts that each statement is a lone SELECT
(or WITH ... SELECT), that the module contains no write keyword, and that each check finds a planted violation and finds
nothing in a clean database.
"""

from __future__ import annotations

import dataclasses
import os
import sys
from typing import Dict, List, Optional, Sequence, Tuple

__all__ = [
    "DataCheck",
    "CheckResult",
    "Prerequisite",
    "checks_for",
    "run_data_preflight",
    "prerequisite_findings",
    "detail_rows",
    "CHECKS",
]


@dataclasses.dataclass(frozen=True)
class DataCheck:
    version: int
    label: str
    tables: Tuple[str, ...]
    count_sql: str
    detail_sql: str
    unit: str = "group"  # what `count_sql` counts: "group" (a duplicated key) or "row" (offending rows)


@dataclasses.dataclass(frozen=True)
class CheckResult:
    version: int
    label: str
    violations: Optional[int]  # None = not applicable (a table it reads does not exist yet)
    note: str = ""
    unit: str = "group"


# ── 0012: report chain uniqueness (DBP-11) ───────────────────────────────────────────────────────────────────────────────
_RETRACTIONS = DataCheck(
    12,
    "reports retracted more than once (blocks report_retractions_one_per_report)",
    ("report_retractions",),
    "SELECT count(*) FROM (SELECT 1 FROM report_retractions GROUP BY org_id, report_id HAVING count(*) > 1) d",
    "SELECT org_id, report_id, count(*) AS retraction_rows, array_agg(id ORDER BY retracted_at, id) AS retraction_ids "
    "FROM report_retractions GROUP BY org_id, report_id HAVING count(*) > 1 ORDER BY org_id, report_id",
)
_FORKED_SUCCESSOR = DataCheck(
    12,
    "amendments superseded by more than one amendment: a forked chain (blocks amendments_one_successor)",
    ("amendments",),
    "SELECT count(*) FROM (SELECT 1 FROM amendments WHERE supersedes_amendment_id IS NOT NULL "
    "GROUP BY org_id, supersedes_amendment_id HAVING count(*) > 1) d",
    "SELECT org_id, supersedes_amendment_id AS superseded_amendment_id, count(*) AS successors, "
    "array_agg(id ORDER BY created_at, id) AS successor_ids FROM amendments WHERE supersedes_amendment_id IS NOT NULL "
    "GROUP BY org_id, supersedes_amendment_id HAVING count(*) > 1 ORDER BY org_id, supersedes_amendment_id",
)
_FORKED_FIRST = DataCheck(
    12,
    "originals with more than one first amendment (blocks amendments_one_first_per_original)",
    ("amendments",),
    "SELECT count(*) FROM (SELECT 1 FROM amendments WHERE supersedes_amendment_id IS NULL "
    "GROUP BY org_id, original_report_id HAVING count(*) > 1) d",
    "SELECT org_id, original_report_id, count(*) AS first_amendments, array_agg(id ORDER BY created_at, id) AS amendment_ids "
    "FROM amendments WHERE supersedes_amendment_id IS NULL GROUP BY org_id, original_report_id HAVING count(*) > 1 "
    "ORDER BY org_id, original_report_id",
)

# ── 0013: actor integrity (DBP-32) ───────────────────────────────────────────────────────────────────────────────────────
_ACTOR_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("orders", "ordered_by"),
    ("samples", "collected_by"),
    ("samples", "received_by"),
    ("samples", "qc_recorded_by"),
    ("consents", "recorded_by"),
    ("consents", "withdrawn_by"),
    ("tests", "approved_by"),
    ("role_assignments", "assigned_by"),
    ("role_assignments", "revoked_by"),
    ("sessions", "terminated_by"),
)


def _actor_check(table: str, column: str) -> DataCheck:
    return DataCheck(
        13,
        f"{table}.{column} names a user that does not exist in the row's own organisation (blocks {table}_{column}_user_fk)",
        (table, "users"),
        f"SELECT count(*) FROM {table} x WHERE x.{column} IS NOT NULL AND NOT EXISTS "
        f"(SELECT 1 FROM users u WHERE u.org_id = x.org_id AND u.user_id = x.{column})",
        f"SELECT x.org_id, x.{column} AS actor, count(*) AS rows, "
        f"EXISTS (SELECT 1 FROM users u2 WHERE u2.user_id = x.{column}) AS user_exists_in_another_organisation "
        f"FROM {table} x WHERE x.{column} IS NOT NULL AND NOT EXISTS "
        f"(SELECT 1 FROM users u WHERE u.org_id = x.org_id AND u.user_id = x.{column}) "
        f"GROUP BY x.org_id, x.{column} ORDER BY x.org_id, x.{column}",
        unit="row",
    )


# test_genes has no org_id until 0013 runs, so its organisation is the parent test's.
_TEST_GENES_ACTOR = DataCheck(
    13,
    "test_genes.added_by names a user that does not exist in the parent test's organisation (blocks test_genes_added_by_user_fk)",
    ("test_genes", "tests", "users"),
    "SELECT count(*) FROM test_genes g JOIN tests t ON t.test_id = g.test_id WHERE g.added_by IS NOT NULL AND NOT EXISTS "
    "(SELECT 1 FROM users u WHERE u.org_id = t.org_id AND u.user_id = g.added_by)",
    "SELECT t.org_id, g.added_by AS actor, count(*) AS rows, "
    "EXISTS (SELECT 1 FROM users u2 WHERE u2.user_id = g.added_by) AS user_exists_in_another_organisation "
    "FROM test_genes g JOIN tests t ON t.test_id = g.test_id WHERE g.added_by IS NOT NULL AND NOT EXISTS "
    "(SELECT 1 FROM users u WHERE u.org_id = t.org_id AND u.user_id = g.added_by) "
    "GROUP BY t.org_id, g.added_by ORDER BY t.org_id, g.added_by",
    unit="row",
)

# ── 0024: hospital onboarding (organisation-aware login needs one account per address within an organisation) ────────────────────────────────
# `users_org_email_unique` (0002) is case-sensitive, so `A@x.org` and `a@x.org` can both exist in one organisation today. 0024 creates the unique
# index `users_org_lower_email_unique` on (org_id, lower(email)) and REFUSES to run, changing nothing, if such a pair exists. Which account stands is
# the data owner's decision; the preflight reports organisation identifiers and counts only, never an address (system accounts are excluded, as in the index).
_CASE_ONLY_EMAIL_DUPLICATES = DataCheck(
    24,
    "accounts of one organisation whose e-mail differs only in letter case (blocks users_org_lower_email_unique)",
    ("users",),
    "SELECT count(*) FROM (SELECT 1 FROM users WHERE NOT is_system_account GROUP BY org_id, lower(email) HAVING count(*) > 1) d",
    "SELECT org_id, count(*) AS accounts, array_agg(user_id ORDER BY created_at, user_id) AS user_ids "
    "FROM users WHERE NOT is_system_account GROUP BY org_id, lower(email) HAVING count(*) > 1 ORDER BY org_id, lower(email)",
)

CHECKS: Tuple[DataCheck, ...] = (
    _RETRACTIONS,
    _FORKED_SUCCESSOR,
    _FORKED_FIRST,
    *(_actor_check(t, c) for t, c in _ACTOR_COLUMNS),
    _TEST_GENES_ACTOR,
    _CASE_ONLY_EMAIL_DUPLICATES,
)


def checks_for(versions: Sequence[int]) -> Tuple[DataCheck, ...]:
    wanted = set(versions)
    return tuple(c for c in CHECKS if c.version in wanted)


def _read_only(connection) -> None:
    """End any open transaction and start a fresh READ ONLY one: nothing below can write, whatever it contains."""
    connection.rollback()
    connection.execute("SET TRANSACTION READ ONLY")


def run_data_preflight(connection, versions: Sequence[int]) -> List[CheckResult]:
    """Run the count query of every check for the given (pending) migration versions. Read-only; changes nothing."""
    results: List[CheckResult] = []
    for check in checks_for(versions):
        _read_only(connection)
        missing = [t for t in check.tables if connection.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is None]
        if missing:
            results.append(
                CheckResult(
                    check.version, check.label, None, f"not applicable yet: {', '.join(missing)} absent", check.unit
                )
            )
            continue
        count = int(connection.execute(check.count_sql).fetchone()[0])
        results.append(CheckResult(check.version, check.label, count, "", check.unit))
    connection.rollback()
    return results


@dataclasses.dataclass(frozen=True)
class Prerequisite:
    """Something that is NOT a data problem but would make a pending migration refuse or fail: an operator step not done, or
    an object already present under a name the migration will use. Names only; never data, never query text."""

    version: int
    severity: str  # "ACTION REQUIRED" (the operator can do it) or "CONFLICT" (an existing object is in the way)
    label: str
    remedy: str


_BUILT_INDEXES: Tuple[Tuple[str, str, str, bool], ...] = (
    ("orders_org_created", "orders", "(org_id, created_at DESC, order_id DESC)", False),
    ("fastq_sets_org_sample", "fastq_sets", "(org_id, sample_id)", False),
    ("fastq_sets_org_checksums", "fastq_sets", "(org_id, r1_checksum, r2_checksum)", False),
    ("audit_org_timestamp", "audit_log", '(org_id, "timestamp", log_id)', True),
)
_0012_INDEXES = (
    "report_retractions_one_per_report",
    "amendments_one_successor",
    "amendments_one_first_per_original",
)
_0013_CONSTRAINTS = tuple(f"{t}_{c}_user_fk" for t, c in _ACTOR_COLUMNS) + (
    "test_genes_added_by_user_fk",
    "test_genes_test_org_fk",
)
_INDEX_STATE_SQL = (
    "SELECT c.relkind, i.indrelid::regclass::text, i.indisvalid, i.indisready, i.indislive, i.indisunique, "
    "i.indisprimary, i.indisexclusion, i.indpred IS NULL, i.indexprs IS NULL, c.reloptions IS NULL, "
    "split_part(pg_get_indexdef(i.indexrelid), ' USING ', 2) "
    "FROM pg_class c LEFT JOIN pg_index i ON i.indexrelid = c.oid WHERE c.oid = to_regclass(%s)"
)


def _index_finding(connection, name: str, table: str, key_list: str):
    """None if the index is absent or exactly the agreed one; otherwise ('INVALID'|'CONFLICT', why). The test is the one
    migration 0013 itself applies when it adopts an existing index."""
    row = connection.execute(_INDEX_STATE_SQL, (name,)).fetchone()
    if row is None:
        return None
    relkind, on_table, valid, ready, live, unique, primary, exclusion, no_pred, no_expr, no_opts, definition = row
    if relkind != "i":
        return "CONFLICT", f"a relation named {name} exists and is not an index"
    agreed = (
        on_table == table
        and valid
        and ready
        and live
        and not unique
        and not primary
        and not exclusion
        and no_pred
        and no_expr
        and no_opts
        and definition == f"btree {key_list}"
    )
    if agreed:
        return None
    if not (valid and ready and live):
        return (
            "INVALID",
            f"index {name} exists but is not valid, ready and live (a failed concurrent build leaves this)",
        )
    return "CONFLICT", f"index {name} exists with a different definition than the agreed {table} {key_list}"


def prerequisite_findings(connection, versions: Sequence[int]) -> List[Prerequisite]:
    """READ ONLY. What an operator must do or resolve BEFORE the pending migrations in `versions` can apply. Mirrors the
    refusals inside migrations 0012 and 0013 so they are learned before a deployment window, not during it."""
    found: List[Prerequisite] = []
    wanted = set(versions)
    _read_only(connection)
    if 12 in wanted:
        for name in _0012_INDEXES:
            if connection.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0] is not None:
                found.append(
                    Prerequisite(
                        12,
                        "CONFLICT",
                        f"a relation named {name} already exists; 0012 creates it and never adopts, repairs or drops",
                        f"resolve it with the data owner (DROP INDEX {name} if it is a stray copy), then run again",
                    )
                )
    if 13 in wanted:
        for name, table, key_list, prebuild in _BUILT_INDEXES:
            if connection.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is None:
                continue
            finding = _index_finding(connection, name, table, key_list)
            if finding is not None:
                severity, why = finding
                remedy = (
                    f"DROP INDEX {name}, then build it again"
                    if severity == "INVALID"
                    else "resolve it with the data owner; 0013 never repairs, rebuilds or drops an index"
                )
                found.append(Prerequisite(13, "ACTION REQUIRED" if severity == "INVALID" else "CONFLICT", why, remedy))
            elif (
                prebuild
                and connection.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0] is None
                and connection.execute(f"SELECT EXISTS (SELECT 1 FROM {table})").fetchone()[0]
            ):
                found.append(
                    Prerequisite(
                        13,
                        "ACTION REQUIRED",
                        f"table {table} holds rows and index {name} has not been built; 0013 refuses until the operator "
                        "builds it without blocking writers",
                        f"CREATE INDEX CONCURRENTLY {name} ON {table} {key_list};",
                    )
                )
        clashes = connection.execute(
            "SELECT conrelid::regclass::text, conname FROM pg_constraint WHERE conname = ANY(%s) ORDER BY 1, 2",
            (list(_0013_CONSTRAINTS),),
        ).fetchall()
        for table, name in clashes:
            found.append(
                Prerequisite(
                    13,
                    "CONFLICT",
                    f"constraint {name} already exists on {table}; 0013 adds it",
                    "resolve it with the data owner before the migration",
                )
            )
        if connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('test_genes') AND attname = 'org_id' "
            "AND attnum > 0 AND NOT attisdropped)"
        ).fetchone()[0]:
            found.append(
                Prerequisite(
                    13,
                    "CONFLICT",
                    "test_genes.org_id already exists; 0013 adds it",
                    "resolve it with the data owner before the migration",
                )
            )
    if 26 in wanted:
        # 0026 creates `genomic_result_documents` and its trigger function: its own preflight block refuses an existing table, and
        # CREATE FUNCTION fails on an existing function. Either way the deployment window is lost, so both are learned here first.
        for name, kind, probe in (
            ("genomic_result_documents", "relation", "SELECT to_regclass('public.genomic_result_documents') IS NOT NULL"),
            (
                "genomic_result_documents_immutable()",
                "function",
                "SELECT to_regprocedure('public.genomic_result_documents_immutable()') IS NOT NULL",
            ),
        ):
            if connection.execute(probe).fetchone()[0]:
                found.append(
                    Prerequisite(
                        26,
                        "CONFLICT",
                        f"a {kind} named {name} already exists; 0026 creates it and never adopts, repairs or drops",
                        "resolve it with the data owner (it is not a half-applied 0026: the migration is one transaction), then run again",
                    )
                )
    connection.rollback()
    return found


def detail_rows(connection, version: int) -> Dict[str, List[tuple]]:
    """Identifier-and-count rows for every check of one migration, for an AUTHORISED reviewer. Read-only."""
    out: Dict[str, List[tuple]] = {}
    for check in checks_for([version]):
        _read_only(connection)
        if any(connection.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is None for t in check.tables):
            out[check.label] = []
            continue
        out[check.label] = connection.execute(check.detail_sql).fetchall()
    connection.rollback()
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m clinical.migration_preflight",
        description="Print the identifiers (never names or free text) of rows that would make a pending migration refuse. "
        "READ ONLY. Nothing is repaired.",
    )
    parser.add_argument(
        "--details", type=int, required=True, metavar="VERSION", help="migration version, e.g. 12 or 13"
    )
    args = parser.parse_args(argv)
    dsn = os.environ.get("CLINICAL_BOOTSTRAP_DSN")
    if not dsn:
        print(
            "clinical.migration_preflight: CLINICAL_BOOTSTRAP_DSN is not set (the administrative DSN).", file=sys.stderr
        )
        return 1
    import psycopg

    with psycopg.connect(dsn, autocommit=False, prepare_threshold=None) as connection:
        found = 0
        for label, rows in detail_rows(connection, args.details).items():
            print(f"{label}: {len(rows)} group(s)")
            for row in rows:
                print("   ", *row)
            found += len(rows)
        for item in prerequisite_findings(connection, [args.details]):
            print(f"prerequisite {item.version:04d}: {item.severity}: {item.label}. Remedy: {item.remedy}")
            found += 1
    if found:
        print(
            "\nNothing listed here is repaired by any command. Rows: give the list to the authorised data owner / clinical "
            "governance for review. Prerequisites: the operator completes or resolves them (none involves editing rows). "
            "The migration refuses until both are resolved.",
            file=sys.stderr,
        )
        return 5
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
