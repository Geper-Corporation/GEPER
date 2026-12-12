"""
THE RETENTION RUNNER (BE-003 / BE-013, contained). An operator command that applies the EXISTING retention purge (`clinical.retention.RetentionPrincipal`) to the
(organisation, artefact class) pairs an owner has CONFIGURED, and to no others.

    CLINICAL_RETENTION_DSN=... python -m clinical.retention_run            # DRY RUN: counts only, nothing is written
    CLINICAL_RETENTION_DSN=... python -m clinical.retention_run --apply    # the same, committed once per (organisation, class)

WHAT IT DOES NOT DO, ON PURPOSE.
  * It deletes nothing. The purge is a TOMBSTONE (human rulings D0(c) and D4: the application cannot delete; `tombstoned_at` / `tombstoned_by` are set and every other
    column is left as written). Whether a data principal's erasure request, or the end of a retention period, should go further (redact content, remove bytes, delete
    an object-store version) is the open legal ruling L-1 / L-2 and the object-lock mode decision. NO code here guesses that rule.
  * It chooses no period. It reads the organisations that have CONFIGURED a retention policy (`retention_policy_schedule()`): an organisation that has set none is NEVER touched
    by this command (although the library purge would apply the product floor if called directly), and with no row anywhere it reports "no retention policy is configured" and does nothing.
  * It does not bypass a legal hold, a live descendant (D6) or an unreleased report: those rules live in the purge it calls.
  * It prints counts, never a record identifier. Each tombstone is audited by the purge itself (`retention_purge`, one audit_log row per artefact, actor 'System').

The dry run executes the real purge and ROLLS BACK, so it reports exactly what `--apply` would do at that moment.
Exit: 0 done (or nothing to do), 1 a pair failed (it is rolled back; the others still ran), 2 unusable input / not configured.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from typing import Any, Dict, List, Mapping, Optional

from clinical import tenancy

DSN_ENV = "CLINICAL_RETENTION_DSN"
#: Descendants first: D6 blocks an ancestor that still has a live descendant, so reports are considered before their run documents, those before their VCFs.
ORDER = ("report", "run_document", "vcf", "call_set")


def run(principal: Any, connection: Any, *, apply: bool, only_org: Optional[uuid.UUID] = None) -> Dict[str, Any]:
    """Run the chain for every organisation that has CONFIGURED a retention policy. Returns counts only.

    The only class an owner can configure is `vcf` (`RETENTION_ARTEFACT_CLASSES`); every downstream artefact inherits that period (ruling D2), so a configured `vcf`
    policy is the organisation's opt-in, and the whole chain is then applied in `ORDER`. An organisation with no policy row is never touched."""
    configured = sorted({str(org) for org, _cls, _days in principal.list_configured_policies()})
    connection.rollback()  # the schedule read opened a transaction; start each pair clean
    orgs = [uuid.UUID(o) for o in configured if only_org is None or uuid.UUID(o) == only_org]
    report: Dict[str, Any] = {"mode": "apply" if apply else "dry_run", "organisations_configured": len(orgs), "results": [], "failed": 0}
    if not orgs:
        report["note"] = "no retention policy is configured" if not configured else "no configured organisation matches the filter"
        return report
    for org in orgs:
        for cls in ORDER:
            entry: Dict[str, Any] = {"organisation": str(org), "artefact_class": cls}
            try:
                result = principal.purge_expired(org, cls)
                entry["tombstoned"] = len(result.tombstoned_ids)
                entry["unresolved"] = len(result.unresolved_ids)
                if apply:
                    connection.commit()
                else:
                    connection.rollback()
            except ValueError as exc:  # no purge path, or no system principal for the organisation: reported, never guessed
                connection.rollback()
                entry["skipped"] = exc.__class__.__name__
            except Exception as exc:  # noqa: BLE001 -- the driver's message can quote SQL or data; report the type only
                connection.rollback()
                entry["failed"] = exc.__class__.__name__
                report["failed"] += 1
            report["results"].append(entry)
    return report


def main(argv: Optional[List[str]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    environ = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="clinical.retention_run", description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="commit the tombstones (default: dry run, nothing is written)")
    parser.add_argument("--org", help="only this organisation (UUID)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    only_org = None
    if args.org:
        try:
            only_org = uuid.UUID(args.org)
        except ValueError:
            print("clinical.retention_run: --org is not a UUID.", file=sys.stderr)
            return 2
    dsn = str(environ.get(DSN_ENV, "") or "").strip()  # an operator command that runs and exits, like bootstrap/migrate: taken from the environment
    if not dsn:
        print(f"clinical.retention_run: {DSN_ENV} is not set (the clinical_retention role's DSN).", file=sys.stderr)
        return 2
    import psycopg

    from clinical.retention import RetentionPrincipal

    try:
        connection = psycopg.connect(dsn, autocommit=False, connect_timeout=10)
    except Exception:  # noqa: BLE001 -- the driver's message can quote the DSN
        print("clinical.retention_run: could not connect.", file=sys.stderr)
        return 2
    with connection:
        principal = RetentionPrincipal(connection, tenant_mode="legacy" if tenancy.legacy_requested() else "bound")
        report = run(principal, connection, apply=args.apply, only_org=only_org)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else "\n".join(f"{k}: {v}" for k, v in sorted(report.items())))
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
