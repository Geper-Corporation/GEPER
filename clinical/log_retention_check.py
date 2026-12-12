"""
A LOG-RETENTION CHECK (BE-016 follow-up). It reports facts; it decides nothing.

    CLINICAL_LOG_RETENTION_DAYS=<n> CLINICAL_BOOTSTRAP_DSN=... python -m clinical.log_retention_check [--json]

HOW MANY DAYS logs must be kept is a legal question for the owner and counsel. THIS CODE CHOOSES NO NUMBER: until `CLINICAL_LOG_RETENTION_DAYS` is set to a positive
whole number the answer is `not_configured` (exit 2). It reads the configured period and reports, from the database:
  * the age of the oldest `audit_log` entry, and whether the database holds a full period of entries (`holds_full_period`: true / false, or null when the system is
    younger than the period, which proves nothing either way);
  * which database roles hold the DELETE or TRUNCATE privilege on `audit_log` (there should be none): an entry that cannot be deleted by any application role cannot be
    lost to retention-style cleanup.
It does not look at log files outside the database (application and proxy logs), at backups, or at whether the period satisfies any law. Output never contains a row.

Exit: 0 configured, nobody can delete, and no shortfall shown; 1 a role can delete from audit_log, or the database shows a shortfall; 2 not configured or unusable input.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from typing import Any, Dict, List, Mapping, Optional

ENV = "CLINICAL_LOG_RETENTION_DAYS"
DSN_ENV = "CLINICAL_BOOTSTRAP_DSN"
_ROLES = ("clinical_app", "clinical_web", "clinical_worker", "clinical_auth", "clinical_platform", "clinical_retention")
_MAX_DAYS = 36500


def configured_days(env: Mapping[str, str]) -> Optional[int]:
    """The configured period, or None when unset. A set-but-unusable value is an error, never silently 'not configured'."""
    raw = str(env.get(ENV, "") or "").strip()
    if not raw:
        return None
    if not raw.isdigit() or not (1 <= int(raw) <= _MAX_DAYS):
        raise ValueError(f"{ENV} must be a whole number of days between 1 and {_MAX_DAYS}")
    return int(raw)


def evaluate(days: Optional[int], oldest: Optional[dt.datetime], delete_roles: List[str], now: dt.datetime) -> Dict[str, Any]:
    report: Dict[str, Any] = {"configured_days": days, "roles_that_can_delete_audit_log": sorted(delete_roles), "checked_at": now.isoformat()}
    age = None if oldest is None else max(0, (now - oldest).days)
    report["oldest_entry_age_days"] = age
    if days is None:
        report.update(status="not_configured", holds_full_period=None, note=f"{ENV} is not set; no retention period has been chosen, so nothing is checked against one.")
        return report
    holds: Optional[bool] = None
    if age is not None and age >= days:
        holds = True
    report["holds_full_period"] = holds
    if delete_roles:
        report.update(status="deletable", note="at least one database role can delete or truncate audit_log; that is a gap whatever the period.")
    elif holds is None:
        report.update(status="configured_unproven", note="no role can delete audit_log; the system is younger than the period, so a full period cannot be shown yet.")
    else:
        report.update(status="configured_holds", note="no role can delete audit_log and the oldest entry is at least as old as the period.")
    return report


def exit_code(report: Mapping[str, Any]) -> int:
    return {"not_configured": 2, "deletable": 1}.get(str(report["status"]), 0)


def collect(conn: Any) -> tuple:
    oldest = conn.execute('SELECT min("timestamp") FROM audit_log').fetchone()[0]
    roles = []
    for role in _ROLES:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        if exists and conn.execute(
            "SELECT has_table_privilege(%s, 'public.audit_log', 'DELETE') OR has_table_privilege(%s, 'public.audit_log', 'TRUNCATE')", (role, role)
        ).fetchone()[0]:
            roles.append(role)
    return oldest, roles


def main(argv: Optional[List[str]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="clinical.log_retention_check", description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    try:
        days = configured_days(env)
    except ValueError as exc:
        print(f"clinical.log_retention_check: {exc}", file=sys.stderr)
        return 2
    dsn = str(env.get(DSN_ENV, "") or "").strip()
    if not dsn:
        print(f"clinical.log_retention_check: {DSN_ENV} is not set.", file=sys.stderr)
        return 2
    import psycopg

    try:
        with psycopg.connect(dsn) as conn:
            oldest, roles = collect(conn)
    except Exception:  # noqa: BLE001 -- the driver's message can quote the DSN
        print("clinical.log_retention_check: could not read audit_log (connection or permission problem).", file=sys.stderr)
        return 2
    report = evaluate(days, oldest, roles, dt.datetime.now(dt.timezone.utc))
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else "\n".join(f"{k}: {v}" for k, v in sorted(report.items())))
    return exit_code(report)


if __name__ == "__main__":
    sys.exit(main())
