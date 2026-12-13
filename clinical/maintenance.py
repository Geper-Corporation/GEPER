"""
clinical/maintenance.py
───────────────────────
DATA-11 cutover: the operator's maintenance commands for the tenant-binding bookkeeping. OWNER: the database administrator (the role that applied
the migrations); no application role can run any of this.

  python -m clinical.maintenance status           how many binding rows and worker jobs exist, how old the oldest binding is; exit 1 past a limit
  python -m clinical.maintenance purge-bindings   `purge_tenant_binding()` AND (migration 0024) `purge_operator_binding()`: removes the rows of backends that no
                                                  longer run, and anything over a day old, from `clinical_private.tenant_binding` and from the platform plane's
                                                  `clinical_private.operator_binding`
  python -m clinical.maintenance verify-reports   VF-23, READ-ONLY, the post-restore step: recomputes the approval seal of EVERY report (or of one organisation,
                                                  `--org UUID`) and re-checks the presented-artefact records; exit 1 on any failure, `--json` / `--json-out FILE` for machines

LIFECYCLE OF `clinical_private.tenant_binding`. A row is written for each transaction that binds a tenant. The binder removes its own backend's
earlier rows IN-BAND each time it binds (a backend runs one transaction at a time), so under normal operation the table holds about one row per
live connection and needs no cleaning. Rows survive only when a backend dies mid-transaction (crash, `pg_terminate_backend`, a killed worker);
`purge-bindings` removes those. A stale row can never bind anything: its key is (backend pid, transaction id) and transaction ids are never reused,
so cleaning is housekeeping, not a security control. SCHEDULE: daily, from cron / the platform scheduler / pg_cron, with the administrative DSN:

    CLINICAL_BOOTSTRAP_DSN=... python -m clinical.maintenance purge-bindings

and monitor `status` (exit 1 when the table has more rows than `--max-rows`, default 5000, or its oldest row is older than `--max-age-hours`, default 48).
`clinical_private.worker_jobs` records which organisation each worker job was bound to and is never rewritten; it grows by one row per job and may be
trimmed by the DBA once a job is long finished (`DELETE ... WHERE last_bound_at < now() - interval '90 days'`).

VERIFY-REPORTS (VF-23). After a restore the application's own seal check (`DataAccess.verify_report_integrity`) runs only when a report is finalised or released,
has no HTTP route and writes an audit row; this command is the bulk, read-only counterpart. For every report that carries an approval hash it recomputes the hash
with the SAME code the application used (`DataAccess._report_hash_digest` over the stored run document and reviewer claims; the canonical UTC form first, then the
previous time-zone form, exactly as `_classify_report_integrity` does), so `match` and `match_legacy_zone` pass and `no_match` fails; a report in the approved or
released state WITHOUT a hash fails; a report without a hash in any other state is only counted. For every non-tombstoned `report_presented_artifacts` record it checks
that the recorded `document_sha256` still equals the canonical hash of the stored run document and, where a final record (`report_final_artifacts`) exists, that the
three file hashes and the document hash equal it. (`DataAccess.verify_presented_artifacts` compares hashes a CALLER holds; there is no caller here, and the bytes
themselves are re-hashed by `scripts/dr_verify_artifacts.py verify`; this is the SQL-level equivalent.) It writes NOTHING (a read-only transaction, no audit row) and
prints no report content: only organisation and report identifiers, the name of the failed check and counts. A "no_match" is "does not verify", not proof of tampering.
Exit 0 = all verified (an empty database passes), 1 = at least one failure, 2 = refused (no DSN; a connection that row-level security would restrict; an unknown `--org`),
4 = database error. Use the table-owner or administrative DSN.

Nothing else here touches a clinical row. The DSN is read from the environment (`CLINICAL_BOOTSTRAP_DSN`), never from an argument, and is never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

DSN_ENV = "CLINICAL_BOOTSTRAP_DSN"
DEFAULT_MAX_ROWS = 5000
DEFAULT_MAX_AGE_HOURS = 48


def binding_status(connection) -> Tuple[int, Optional[float], int]:
    """(binding rows, age in seconds of the oldest, worker jobs)."""
    with connection.cursor() as cur:
        cur.execute("SELECT count(*), extract(epoch FROM now() - min(bound_at)) FROM clinical_private.tenant_binding")
        rows, age = cur.fetchone()
        cur.execute("SELECT count(*) FROM clinical_private.worker_jobs")
        jobs = cur.fetchone()[0]
    return int(rows), (float(age) if age is not None else None), int(jobs)


def purge_bindings(connection) -> int:
    """Remove the binding rows of finished backends and rows over a day old. Returns how many TENANT binding rows were removed. Commits.
    (The platform plane's operator bindings are purged by `purge_operator_bindings`, which `main` also calls.)"""
    with connection.cursor() as cur:
        cur.execute("SELECT public.purge_tenant_binding()")
        removed = cur.fetchone()[0]
    connection.commit()
    return int(removed)


def purge_operator_bindings(connection) -> Optional[int]:
    """MIGRATION 0024 (WP1 handover item): the same housekeeping for `clinical_private.operator_binding`, the twin of the tenant binding table
    (`purge_operator_binding()`: rows of backends that no longer run, and rows over a day old; no application role can execute it). Returns how many rows
    were removed, or None when the function does not exist (a database not yet migrated to 0024: the operator plane is not there, so there is nothing
    to purge and the tenant purge must still run). A stale row can never bind anything (its key is a transaction id, never reused), so this is
    housekeeping, not a security control. Commits."""
    with connection.cursor() as cur:
        cur.execute("SELECT to_regprocedure('public.purge_operator_binding()') IS NOT NULL")
        if not cur.fetchone()[0]:
            connection.rollback()
            return None
        cur.execute("SELECT public.purge_operator_binding()")
        removed = cur.fetchone()[0]
    connection.commit()
    return int(removed)


VERIFY_SCHEMA = "geper-verify-reports-v1"
_SEALED_STATES = ("approved", "released")


def _problem(problems: List[Dict[str, str]], org_id: Any, report_id: Any, check: str, detail: str) -> None:
    # Only identifiers and a fixed phrase: never a value read from a report.
    problems.append({"org_id": str(org_id), "report_id": str(report_id), "check": check, "detail": detail})


def verify_reports(connection, org_id: Optional[uuid.UUID] = None) -> Dict[str, Any]:
    """VF-23: the read-only bulk seal verification (see the module docstring). `connection` must see every organisation (the table owner)
    and should be in a read-only transaction; nothing is written here. Returns the machine-readable result."""
    from clinical.data_access import DataAccess, _claim_timestamp_utc
    from clinical.panel_scope import scope_run_document
    from clinical.report_binding import document_binding_sha256

    dao = DataAccess.__new__(DataAccess)  # only its static hashing helpers and the pure zone search are used: no connection, no state
    counts = {
        "reports": 0,
        "sealed": 0,
        "seal_match": 0,
        "seal_match_legacy_zone": 0,
        "seal_no_match": 0,
        "sealed_state_without_seal": 0,
        "unsealed_not_yet_approved": 0,
        "presented_recorded": 0,
        "presented_consistent": 0,
        "presented_inconsistent": 0,
        "approved_or_released_without_presented_record": 0,
        "unverifiable": 0,
    }
    problems: List[Dict[str, str]] = []
    where, params = ("WHERE r.org_id = %s", (org_id,)) if org_id is not None else ("", ())
    with connection.cursor() as cur:
        cur.execute(
            "SELECT r.org_id, r.id, r.state, r.content_hash, r.approved_at FROM reports r " + where + " ORDER BY r.org_id, r.id",  # noqa: S608 -- constant text
            params,
        )
        reports = cur.fetchall()
    for report_org, report_id, state, stored_hash, approved_at in reports:
        counts["reports"] += 1
        try:
            with connection.cursor() as cur:
                cur.execute(
                    "SELECT i.run_document, i.id FROM interpretations i JOIN reports r ON r.org_id = i.org_id AND r.interpretation_id = i.id "
                    "WHERE r.org_id = %s AND r.id = %s",
                    (report_org, report_id),
                )
                found = cur.fetchone()
                if found is None:
                    counts["unverifiable"] += 1
                    _problem(problems, report_org, report_id, "run_document", "the report's interpretation is missing")
                    continue
                run_document = found[0]
                if isinstance(run_document, (str, bytes)):
                    run_document = json.loads(run_document)
                cur.execute(dao._INTERPRETATION_PANEL_SQL, (report_org, found[1]))
                panel_row = cur.fetchone()
                cur.execute(
                    'SELECT claim_type, variant_key, classification, reason, actor_id, "timestamp", evidence_json, supersedes '
                    'FROM reviewer_claims WHERE org_id = %s AND report_id = %s ORDER BY "timestamp", id',
                    (report_org, report_id),
                )
                claim_rows = cur.fetchall()
                cur.execute(
                    "SELECT p.document_sha256, p.results_json_sha256, p.full_pdf_sha256, p.short_pdf_sha256, "
                    "f.document_sha256, f.results_json_sha256, f.full_pdf_sha256, f.short_pdf_sha256 "
                    "FROM report_presented_artifacts p "
                    "LEFT JOIN report_final_artifacts f ON f.org_id = p.org_id AND f.report_id = p.report_id AND f.tombstoned_at IS NULL "
                    "WHERE p.org_id = %s AND p.report_id = %s AND p.tombstoned_at IS NULL",
                    (report_org, report_id),
                )
                presented = cur.fetchone()
            # 1. the approval seal
            if stored_hash is None:
                if state in _SEALED_STATES:
                    counts["sealed_state_without_seal"] += 1
                    _problem(problems, report_org, report_id, "seal", f"state '{state}' but the report carries no approval hash")
                else:
                    counts["unsealed_not_yet_approved"] += 1
            else:
                counts["sealed"] += 1
                layers: list = []
                if approved_at is not None:
                    with connection.cursor() as cur:
                        cur.execute(dao.REPORT_GENOMIC_LAYERS_SQL, (report_org, report_id, approved_at, approved_at))
                        layers = dao._genomic_layer_entries(cur.fetchall())
                digest_args = (run_document, claim_rows, _claim_timestamp_utc)
                digest = dao._report_hash_digest(*digest_args, genomic_layers=layers) if layers else dao._report_hash_digest(*digest_args)
                if digest == stored_hash:
                    counts["seal_match"] += 1
                elif dao._legacy_zone_reproducing(run_document, claim_rows, stored_hash, layers) is not None:
                    counts["seal_match_legacy_zone"] += 1  # the stored hash was made by an approval in a non-UTC session; content unchanged
                else:
                    counts["seal_no_match"] += 1
                    _problem(
                        problems, report_org, report_id, "seal",
                        "the approval hash is not reproduced by the stored run document and reviewer claims (does not verify; investigate)",
                    )
            # 2. the presented-artefact record
            if presented is None:
                if state in _SEALED_STATES:
                    counts["approved_or_released_without_presented_record"] += 1  # informational: older reports never had one
            else:
                counts["presented_recorded"] += 1
                pdoc, prj, pfp, psp, fdoc, frj, ffp, fsp = presented
                broken = []
                # OWNER RULE (clinical/panel_scope.py): a sign-off binds the run document LIMITED TO THE ORDERED PANEL, which is the stored
                # document itself when every variant is in the panel. A record made before the rule (the whole stored document) is
                # accepted too: it is still the document the server held.
                accepted = {document_binding_sha256(run_document)}
                if panel_row is not None and list(panel_row[2] or []):
                    accepted.add(document_binding_sha256(dict(scope_run_document(run_document, panel_row[2])[0])))
                if pdoc not in accepted:
                    broken.append("the recorded document hash differs from the canonical hash of the stored run document")
                if fdoc is not None and (pdoc, prj, pfp, psp) != (fdoc, frj, ffp, fsp):
                    broken.append("the recorded presented-artefact hashes differ from the final record")
                if broken:
                    counts["presented_inconsistent"] += 1
                    for detail in broken:
                        _problem(problems, report_org, report_id, "presented_artifacts", detail)
                else:
                    counts["presented_consistent"] += 1
        except Exception as exc:  # noqa: BLE001 -- one unreadable report must be a reported failure, never an aborted run; the text is withheld
            counts["unverifiable"] += 1
            _problem(problems, report_org, report_id, "read", f"could not be verified ({type(exc).__name__})")
            connection.rollback()  # the read-only transaction is reusable after an error only once rolled back
    return {
        "schema": VERIFY_SCHEMA,
        "scope": {"org_id": str(org_id) if org_id is not None else "all organisations"},
        "counts": counts,
        "problems": problems,
        "consistent": not problems,
    }


def _refuse_if_row_level_security_would_hide_reports(connection) -> Optional[str]:
    """The same refusal `scripts/dr_verify_artifacts.py` makes: a role subject to row-level security would see only part of the data, and a
    verification over a part must not report success."""
    with connection.cursor() as cur:
        cur.execute(
            "SELECT relrowsecurity AND NOT (SELECT rolbypassrls OR rolsuper FROM pg_roles WHERE rolname = current_user) "
            "AND pg_get_userbyid(relowner) <> current_user FROM pg_class WHERE oid = 'reports'::regclass"
        )
        restricted = cur.fetchone()[0]
    if restricted:
        return "this database role is subject to row-level security on reports and would see only part of it; use the table-owner or administrative DSN"
    return None


def _print_verify_summary(result: Dict[str, Any]) -> None:
    c = result["counts"]
    print(f"verify-reports ({result['scope']['org_id']}): {c['reports']} report(s); sealed {c['sealed']} (match {c['seal_match']}, "
          f"match in a legacy zone {c['seal_match_legacy_zone']}, NO MATCH {c['seal_no_match']}); approved/released without a seal {c['sealed_state_without_seal']}; "
          f"not yet approved {c['unsealed_not_yet_approved']}")
    print(f"presented-artefact records: {c['presented_recorded']} (consistent {c['presented_consistent']}, INCONSISTENT {c['presented_inconsistent']}); "
          f"approved/released without one {c['approved_or_released_without_presented_record']} (informational); unverifiable {c['unverifiable']}")
    for problem in result["problems"]:
        print(f"  org {problem['org_id']} report {problem['report_id']}: {problem['check']}: {problem['detail']}")
    print("RESULT:", "CONSISTENT" if result["consistent"] else "INCONSISTENT")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m clinical.maintenance", description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("status", "purge-bindings", "verify-reports"))
    parser.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS)
    parser.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_HOURS)
    parser.add_argument("--org", type=uuid.UUID, default=None, help="verify-reports: only this organisation (default: every organisation)")
    parser.add_argument("--json", action="store_true", dest="json_stdout", help="verify-reports: print only the machine-readable JSON result")
    parser.add_argument("--json-out", default=None, help="verify-reports: also write the machine-readable JSON result to this file")
    args = parser.parse_args(argv)

    dsn = os.environ.get(DSN_ENV)
    if not dsn:
        print(f"clinical.maintenance: {DSN_ENV} is not set.", file=sys.stderr)
        return 2
    import psycopg

    try:
        with psycopg.connect(dsn, autocommit=False, connect_timeout=10) as connection:
            if args.command == "verify-reports":
                return _run_verify_reports(connection, args)
            if args.command == "purge-bindings":
                removed = purge_bindings(connection)
                operator_removed = purge_operator_bindings(connection)
                rows, age, jobs = binding_status(connection)
                operator_text = "operator plane not present" if operator_removed is None else f"{operator_removed} operator binding row(s) purged"
                print(f"purged {removed}; {rows} binding row(s) remain; {jobs} worker job(s) recorded; {operator_text}")
                return 0
            rows, age, jobs = binding_status(connection)
    except psycopg.Error as exc:
        print(f"clinical.maintenance: database error (SQLSTATE {exc.sqlstate or '?'}).", file=sys.stderr)
        return 4
    age_text = "none" if age is None else f"{age / 3600:.1f} h"
    print(f"binding rows: {rows}; oldest: {age_text}; worker jobs: {jobs}")
    if rows > args.max_rows or (age is not None and age > args.max_age_hours * 3600):
        print(
            "clinical.maintenance: the binding table is past its limit; run purge-bindings and check for dying backends.",
            file=sys.stderr,
        )
        return 1
    return 0


def _run_verify_reports(connection, args: argparse.Namespace) -> int:
    connection.read_only = True  # a read-only transaction: the database itself refuses a write from here
    refusal = _refuse_if_row_level_security_would_hide_reports(connection)
    if refusal:
        print(f"clinical.maintenance: REFUSED: {refusal}.", file=sys.stderr)
        return 2
    if args.org is not None:
        with connection.cursor() as cur:
            cur.execute("SELECT 1 FROM organisations WHERE org_id = %s", (args.org,))
            if cur.fetchone() is None:
                print("clinical.maintenance: REFUSED: no organisation with that id (a mistyped id must not look like a clean result).", file=sys.stderr)
                return 2
    result = verify_reports(connection, args.org)
    connection.rollback()
    if args.json_out:
        pathlib.Path(args.json_out).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.json_stdout:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        _print_verify_summary(result)
    return 0 if result["consistent"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
