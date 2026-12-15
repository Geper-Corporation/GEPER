"""
Breach IMPACT identification: which people may have been affected by the acts of a compromised account, session or address.

Built on `audit_log` (which, since the audit-coverage work, records every read route; see clinical/tests/test_india_audit_coverage.py).
It REPLACES neither the runbook (docs/india_readiness/10) nor legal judgement: it produces the *scope* a person then reviews. Whether
anything is a notifiable breach, and who must be told, is decided by the Data Fiduciary and counsel.

DESIGN RULE: NOTHING IS DROPPED. Every audit row in scope lands in exactly one bucket, so "no affected record is omitted" is a property
of the code and is tested, not hoped for:

  * `patients_confirmed`  a patient resolved from a specific resource the account acted on (a patient, order, sample, consent,
                          report, interpretation, run, VCF, call set, exception ...) in the caller's organisation;
  * `patients_possible`   every patient of the organisation, when the account made a BULK read (a list, a worklist, an audit-trail
                          read) that returns many people without naming them: over-inclusive on purpose, to be narrowed by a person;
  * `staff_confirmed`     a staff account read or changed as a named resource;
  * `staff_possible`      every staff account of the organisation, when the account listed the directory;
  * `unmapped`            acts on a resource type this module does not know how to resolve. Never silently ignored: a test fails
                          when real traffic produces any, so a new audited resource must be taught here;
  * `denied_attempts`     refused acts: nothing was released, listed for the record.

Rows are matched by user id (staff), by patient-login id (recorded in `details.actor` for portal acts) and by source address.
Requires a connection that can read `audit_log` for the organisation (an operator/owner connection; not the application role).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from typing import Any, Iterable, Optional

# Resource types whose audit row carries a specific id that resolves to ONE patient through the given SQL (parameters: org, id).
_PATIENT_OF = {
    "patient": "SELECT patient_id FROM patients WHERE org_id = %(o)s AND patient_id = %(i)s",
    "order": "SELECT patient_id FROM orders WHERE org_id = %(o)s AND order_id = %(i)s",
    "consent": "SELECT patient_id FROM consents WHERE org_id = %(o)s AND consent_id = %(i)s",
    "sample": "SELECT o.patient_id FROM samples s JOIN orders o ON o.org_id = s.org_id AND o.order_id = s.order_id "
    "WHERE s.org_id = %(o)s AND s.sample_id = %(i)s",
    # an `exception` row names either the exception or (for the per-order read) the ORDER it was read for
    "exception": "SELECT o.patient_id FROM exceptions e JOIN orders o ON o.org_id = e.org_id AND o.order_id = e.order_id "
    "WHERE e.org_id = %(o)s AND e.id = %(i)s UNION SELECT patient_id FROM orders WHERE org_id = %(o)s AND order_id = %(i)s",
    "sequencing_run": "SELECT o.patient_id FROM sequencing_runs r JOIN samples s ON s.org_id = r.org_id AND s.sample_id = r.sample_id "
    "JOIN orders o ON o.org_id = s.org_id AND o.order_id = s.order_id WHERE r.org_id = %(o)s AND r.id = %(i)s",
    "call_set": "SELECT o.patient_id FROM call_sets c JOIN sequencing_runs r ON r.org_id = c.org_id AND r.id = c.sequencing_run_id "
    "JOIN samples s ON s.org_id = r.org_id AND s.sample_id = r.sample_id JOIN orders o ON o.org_id = s.org_id AND o.order_id = s.order_id "
    "WHERE c.org_id = %(o)s AND c.id = %(i)s",
    "vcf": "SELECT o.patient_id FROM vcfs v JOIN sequencing_runs r ON r.org_id = v.org_id AND r.id = v.sequencing_run_id "
    "JOIN samples s ON s.org_id = r.org_id AND s.sample_id = r.sample_id JOIN orders o ON o.org_id = s.org_id AND o.order_id = s.order_id "
    "WHERE v.org_id = %(o)s AND v.id = %(i)s",
    "interpretation": "SELECT o.patient_id FROM interpretations n JOIN vcfs v ON v.org_id = n.org_id AND v.id = n.vcf_id "
    "JOIN sequencing_runs r ON r.org_id = v.org_id AND r.id = v.sequencing_run_id "
    "JOIN samples s ON s.org_id = r.org_id AND s.sample_id = r.sample_id JOIN orders o ON o.org_id = s.org_id AND o.order_id = s.order_id "
    "WHERE n.org_id = %(o)s AND n.id = %(i)s",
    "report": "SELECT o.patient_id FROM reports p JOIN interpretations n ON n.org_id = p.org_id AND n.id = p.interpretation_id "
    "JOIN vcfs v ON v.org_id = n.org_id AND v.id = n.vcf_id JOIN sequencing_runs r ON r.org_id = v.org_id AND r.id = v.sequencing_run_id "
    "JOIN samples s ON s.org_id = r.org_id AND s.sample_id = r.sample_id JOIN orders o ON o.org_id = s.org_id AND o.order_id = s.order_id "
    "WHERE p.org_id = %(o)s AND p.id = %(i)s",
    "data_principal_request": "SELECT patient_id FROM data_principal_requests WHERE org_id = %(o)s AND request_id = %(i)s",
    "guardian": "SELECT patient_id FROM guardians WHERE org_id = %(o)s AND guardian_id = %(i)s",
    "guardian_authorisation": "SELECT patient_id FROM guardian_authorisations WHERE org_id = %(o)s AND authorisation_id = %(i)s",
    "patient_login": "SELECT patient_id FROM patient_logins WHERE org_id = %(o)s AND patient_login_id = %(i)s",
    # migration 0060 (India privacy): an approved erasure names one patient
    "patient_erasure": "SELECT patient_id FROM patient_erasures WHERE org_id = %(o)s AND erasure_id = %(i)s",
}
# Resource types naming ONE staff account.
_STAFF = {"user", "role_assignment", "staff_invitation"}
# Resource types that are not about a person at all (configuration, catalogue, service state): they widen nothing.
_NO_PERSON = {
    "organisation", "retention_policy", "test", "database", "caller_approval", "session", "totp", "role", "none", "submission",
    "fastq_set", "notification", "retraction_notification", "retraction", "legal_hold", "patient_session", "guardian_policy", "breach_incident", "breach_report",
    "system_update", "knowledge_document", "support_ticket", "staff_network_range", "staff_request", "staff_computer",
    "staff_alert", "data_contact",
}  # fmt: skip
# data_contact: the business contact a hospital publishes for questions about patients' data (migration 0060, Rule 9): a member of staff's
# published work contact, not a patient, and its audit rows carry no contact details.
# staff_alert: a member of staff's own reminder that something needs them (migration 0053); it names a kind and ids, never a patient.
# staff_request: a member of staff's question to their own Administrators (migration 0052) is about using the service, not a patient; the
# sender is told not to put patient data in it, and its audit rows carry ids, the category and statuses only.
# staff_network_range: a hospital's list of the networks its staff may sign in from (migration 0051) is configuration, not a person.
# staff_computer: a hospital's list of the computers its staff may use (migration 0058) is configuration, not a person; it holds names and key hashes only.
# support_ticket: a hospital's support ticket with GEPER (migration 0049) is about the service, not a patient; the hospital is told not to put
# patient data in it, and its audit rows carry ids, the category, the priority and statuses only.
# knowledge_document: Soma's hospital knowledge base (migration 0047) holds procedure and reference text, never a patient's record
# (see the migration's header), so uploading, approving, retiring, listing or searching a document affects no person.
# system_update: the admin version page (`GET /admin/system/update-status`) reads the installation's offline update status, no person.
# breach_incident / breach_report: the incident ledger. Its notice worklist lists patient IDENTIFIERS (no name, no contact, no clinical data) to a
# Legal and Privacy account that is itself recording who was affected; it is not a read of a patient's record.
# Resource types whose read, with no specific id, returns MANY people (a list, a worklist, a trail of identifiers).
_BULK_PATIENT = {
    "patient", "order", "sample", "consent", "report", "interpretation", "interpretations", "exception", "data_principal_request",
    "legal_hold", "retraction", "retraction_notification", "audit_log", "sequencing_run", "call_set", "vcf", "patient_erasure",
}  # fmt: skip
_BULK_STAFF = {"user", "audit_log", "staff_invitation", "role_assignment"}


@dataclasses.dataclass
class Impact:
    organisation: uuid.UUID
    window: tuple[dt.datetime, dt.datetime]
    patients_confirmed: set[uuid.UUID]
    patients_possible: set[uuid.UUID]
    staff_confirmed: set[uuid.UUID]
    staff_possible: set[uuid.UUID]
    unmapped: list[dict[str, Any]]
    denied_attempts: list[dict[str, Any]]
    acts_in_scope: int
    bulk_actions: list[str]

    def patients_to_review(self) -> set[uuid.UUID]:
        """Confirmed plus possible: the list a person reviews. Over-inclusive by construction."""
        return self.patients_confirmed | self.patients_possible

    def staff_to_review(self) -> set[uuid.UUID]:
        return self.staff_confirmed | self.staff_possible

    def summary(self) -> dict[str, Any]:
        """Counts only: no identifier, no name (safe to paste into a ticket)."""
        return {
            "acts_in_scope": self.acts_in_scope,
            "patients_confirmed": len(self.patients_confirmed),
            "patients_possible_only": len(self.patients_possible - self.patients_confirmed),
            "staff_confirmed": len(self.staff_confirmed),
            "staff_possible_only": len(self.staff_possible - self.staff_confirmed),
            "unmapped_acts": len(self.unmapped),
            "denied_attempts": len(self.denied_attempts),
            "bulk_actions": sorted(set(self.bulk_actions)),
        }


def _is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def _rows(conn: Any, sql: str, params: dict[str, Any]) -> list[tuple]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        out = cur.fetchall()
    conn.commit()
    return out


def identify(
    conn: Any,
    org_id: uuid.UUID,
    t0: dt.datetime,
    t1: dt.datetime,
    *,
    users: Iterable[uuid.UUID] = (),
    patient_logins: Iterable[uuid.UUID] = (),
    ips: Iterable[str] = (),
) -> Impact:
    """The scope of everything the named accounts / patient logins / addresses did in `org_id` between `t0` and `t1` (aware datetimes)."""
    if t0.tzinfo is None or t1.tzinfo is None:
        raise ValueError("t0 and t1 must be timezone-aware")
    users, logins, ips = list(users), [str(x) for x in patient_logins], list(ips)
    if not (users or logins or ips):
        raise ValueError("name at least one user, patient login or address: an unconstrained scope would be every act")
    acts = _rows(
        conn,
        'SELECT action, resource_type, resource_id, outcome, user_id, details FROM audit_log WHERE org_id = %(o)s '
        'AND "timestamp" >= %(t0)s AND "timestamp" <= %(t1)s AND ('
        "  user_id = ANY(%(u)s) OR host(ip_address) = ANY(%(ip)s) OR details->>'actor' = ANY(%(pl)s))",
        {"o": org_id, "t0": t0, "t1": t1, "u": users, "ip": ips, "pl": [f"patient_login:{x}" for x in logins]},
    )
    all_patients = {r[0] for r in _rows(conn, "SELECT patient_id FROM patients WHERE org_id = %(o)s", {"o": org_id})}
    all_staff = {r[0] for r in _rows(conn, "SELECT user_id FROM users WHERE org_id = %(o)s", {"o": org_id})}

    confirmed: set[uuid.UUID] = set()
    possible: set[uuid.UUID] = set()
    staff_c: set[uuid.UUID] = set()
    staff_p: set[uuid.UUID] = set()
    unmapped: list[dict[str, Any]] = []
    denied: list[dict[str, Any]] = []
    bulk: list[str] = []
    cache: dict[tuple[str, str], Optional[uuid.UUID]] = {}

    def patient_of(rtype: str, rid: str) -> Optional[uuid.UUID]:
        key = (rtype, rid)
        if key not in cache:
            try:
                uuid.UUID(rid)
            except ValueError:
                cache[key] = None
                return None
            found = _rows(conn, _PATIENT_OF[rtype], {"o": org_id, "i": rid})
            cache[key] = found[0][0] if found and found[0][0] is not None else None
        return cache[key]

    for action, rtype, rid, outcome, user_id, details in acts:
        record = {"action": action, "resource_type": rtype, "resource_id": rid, "outcome": outcome}
        if outcome != "success":
            denied.append(record)
            continue
        details = details or {}
        own = details.get("patient_id")
        if own:  # a portal act, or any act that names its patient in the details
            try:
                pid = uuid.UUID(str(own))
                if pid in all_patients:
                    confirmed.add(pid)
            except ValueError:
                pass
        specific = _is_uuid(rid)  # sentinels such as "list" or "<none>" mean a read with no single subject
        if rtype in _PATIENT_OF and specific:
            pid = patient_of(rtype, rid)
            if pid is not None:
                confirmed.add(pid)
            elif not own:
                unmapped.append({**record, "why": "the resource id resolves to no patient in this organisation"})
            continue
        if rtype in _STAFF and specific:
            if uuid.UUID(str(rid)) != user_id:  # an account acting on itself is not a second person affected
                staff_c.add(uuid.UUID(str(rid)))
            continue
        if own and not specific:
            continue  # a portal act on the patient's OWN record: that patient is confirmed above, nothing wider was read
        bulk_p, bulk_s = rtype in _BULK_PATIENT, rtype in _BULK_STAFF
        if bulk_p or bulk_s:
            if bulk_p:
                possible |= all_patients
            if bulk_s:
                staff_p |= all_staff
            bulk.append(action)
            continue
        if rtype in _NO_PERSON:
            continue
        unmapped.append({**record, "why": "a resource type this module does not resolve"})
    return Impact(
        organisation=org_id,
        window=(t0, t1),
        patients_confirmed=confirmed,
        patients_possible=possible,
        staff_confirmed=staff_c,
        staff_possible=staff_p,
        unmapped=unmapped,
        denied_attempts=denied,
        acts_in_scope=len(acts),
        bulk_actions=bulk,
    )


def main(argv: Optional[list[str]] = None) -> int:
    """
    `python -m scripts.compliance.breach_impact --org UUID --from ISO --to ISO [--user UUID]... [--patient-login UUID]... [--ip ADDR]... [--out FILE]`

    The connection string is read from the environment variable named by `--dsn-env` (default `CLINICAL_BREACH_DSN`), never from the command line.
    Prints COUNTS to stdout. The identifier lists go only to `--out` (JSON, mode 0600), because they are personal data.
    """
    import argparse
    import json
    import os

    parser = argparse.ArgumentParser(prog="breach_impact", description=main.__doc__)
    parser.add_argument("--org", required=True, type=uuid.UUID)
    parser.add_argument("--from", dest="t0", required=True, type=dt.datetime.fromisoformat)
    parser.add_argument("--to", dest="t1", required=True, type=dt.datetime.fromisoformat)
    parser.add_argument("--user", action="append", default=[], type=uuid.UUID)
    parser.add_argument("--patient-login", action="append", default=[], type=uuid.UUID)
    parser.add_argument("--ip", action="append", default=[])
    parser.add_argument("--dsn-env", default="CLINICAL_BREACH_DSN")
    parser.add_argument("--out")
    args = parser.parse_args(argv)
    dsn = os.environ.get(args.dsn_env)
    if not dsn:
        parser.error(f"set {args.dsn_env} to an operator connection string")
    import psycopg

    with psycopg.connect(dsn) as conn:
        impact = identify(conn, args.org, args.t0, args.t1, users=args.user, patient_logins=args.patient_login, ips=args.ip)
    print(json.dumps(impact.summary(), indent=2))
    if args.out:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(
                {
                    "patients_confirmed": sorted(map(str, impact.patients_confirmed)),
                    "patients_possible": sorted(map(str, impact.patients_possible)),
                    "staff_confirmed": sorted(map(str, impact.staff_confirmed)),
                    "staff_possible": sorted(map(str, impact.staff_possible)),
                    "unmapped": impact.unmapped,
                    "denied_attempts": impact.denied_attempts,
                },
                handle,
                indent=2,
            )
    return 1 if impact.unmapped else 0


if __name__ == "__main__":
    raise SystemExit(main())
