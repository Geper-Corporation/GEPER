"""
clinical/data_provenance.py
───────────────────────────
Where a record came from: VERIFIED by a person, or SYNTHETIC. A hospital directory listing (0044) is shown as
synthetic when its organisation has a `synthetic` record here. (The old branch also required verified records before a patient
report could be approved; patient-facing reports are not ported yet, so that check is not part of this module.)

NOTHING IS VERIFIED BY DEFAULT, and no application database role can write these records (`record_provenance`, migration
0045): they are written by an operator with the administrative DSN. Rules, newest record first:

  * any `synthetic` record, ever, makes the subject synthetic for good;
  * otherwise the newest record must be `verified`;
  * a verification covers the facts as they were: if the name, date of birth, registration number, hospital or letterhead
    changes afterwards, approval needs a new verification.

USAGE (administrative; it records who checked, how, and where the evidence is, never the evidence itself)::

    export CLINICAL_BOOTSTRAP_DSN=postgresql://...
    python -m clinical.data_provenance verify --org-id <uuid> --subject patient --id <uuid> \\
        --method "photo identity seen" --reference "OPS-123" --by "A. Person, records office"
    python -m clinical.data_provenance mark-synthetic --org-id <uuid> --subject organisation --id <uuid> ...
    python -m clinical.data_provenance revoke ...
    python -m clinical.data_provenance status --org-id <uuid> --subject patient --id <uuid>

For `organisation` the --id is the organisation id.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from typing import Any, List, Optional, Sequence

SUBJECTS = ("organisation", "clinician", "patient")  # the table also allows "laboratory" for the letterhead of patient reports (not ported yet)

SUBJECT_NAMES = {
    "organisation": "The organisation",
    "clinician": "The signing clinician",
    "patient": "The patient",
}

# The facts a verification covers. Parameters: (org_id, subject_id).
FACTS_SQL = {
    "organisation": "SELECT name FROM organisations WHERE org_id = %s AND org_id = %s",
    "clinician": "SELECT full_name, registration_number, hospital FROM users WHERE org_id = %s AND user_id = %s",
    "patient": "SELECT name, dob FROM patients WHERE org_id = %s AND patient_id = %s",
}

# Parameters: (org_id, subject_type, subject_id).
HISTORY_SQL = (
    "SELECT provenance, facts_sha256 FROM record_provenance "
    "WHERE org_id = %s AND subject_type = %s AND subject_id = %s ORDER BY recorded_at DESC, id DESC"
)


def facts_sha256(facts: Sequence[Any]) -> str:
    return hashlib.sha256(json.dumps([str(f) for f in facts], ensure_ascii=False).encode("utf-8")).hexdigest()


def problem_with(history: Sequence[Sequence[Any]], current_sha256: Optional[str] = None) -> Optional[str]:
    """
    Why this subject is not eligible, or None. `history` is HISTORY_SQL's rows. With `current_sha256` the verification must
    also cover the facts as they are now.
    """
    if any(row[0] == "synthetic" for row in history):
        return "is recorded as synthetic data"
    if not history:
        return "has not been verified"
    if history[0][0] != "verified":
        return "has had its verification revoked"
    if current_sha256 is not None and history[0][1] != current_sha256:
        return "has changed since it was verified"
    return None


def record(
    connection: Any,
    *,
    org_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
    provenance: str,
    method: str,
    reference: str,
    recorded_by: str,
) -> None:
    """Add one record, on an ADMINISTRATIVE connection. The caller commits."""
    if subject_type not in SUBJECTS or provenance not in ("verified", "synthetic", "revoked"):
        raise ValueError("Unknown subject or provenance.")
    for value, name, limit in ((method, "method", 200), (reference, "reference", 200), (recorded_by, "by", 120)):
        if not value or not value.strip() or len(value) > limit:
            raise ValueError(f"'{name}' is required, at most {limit} characters.")
    with connection.cursor() as cur:
        cur.execute(FACTS_SQL[subject_type], (org_id, subject_id))
        facts = cur.fetchone()
        if facts is None:
            raise ValueError("There is no such record in this organisation.")
        digest = None
        if provenance == "verified":
            for kind, key in (("organisation", org_id), (subject_type, subject_id)):
                cur.execute(HISTORY_SQL, (org_id, kind, key))
                if any(row[0] == "synthetic" for row in cur.fetchall()):
                    raise ValueError("A synthetic record, or a record of a synthetic organisation, can never be verified.")
            if any(value is None or not str(value).strip() for value in facts):
                raise ValueError("The record is incomplete and cannot be verified.")
            digest = facts_sha256(facts)
        cur.execute(
            "INSERT INTO record_provenance (org_id, subject_type, subject_id, provenance, facts_sha256, method, reference, "
            "recorded_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (org_id, subject_type, subject_id, provenance, digest, method.strip(), reference.strip(), recorded_by.strip()),
        )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m clinical.data_provenance", description="Record where a record came from.")
    parser.add_argument("action", choices=("verify", "mark-synthetic", "revoke", "status"))
    parser.add_argument("--org-id", type=uuid.UUID, required=True)
    parser.add_argument("--subject", choices=SUBJECTS, required=True)
    parser.add_argument("--id", type=uuid.UUID, required=True, dest="subject_id")
    parser.add_argument("--method")
    parser.add_argument("--reference")
    parser.add_argument("--by", dest="recorded_by")
    args = parser.parse_args(argv)

    dsn = os.environ.get("CLINICAL_BOOTSTRAP_DSN")
    if not dsn:
        print("clinical.data_provenance: CLINICAL_BOOTSTRAP_DSN (the administrative DSN) is not set.", file=sys.stderr)
        return 2

    import psycopg

    with psycopg.connect(dsn, connect_timeout=10) as connection:
        if args.action == "status":
            with connection.cursor() as cur:
                cur.execute(FACTS_SQL[args.subject], (args.org_id, args.subject_id))
                facts = cur.fetchone()
                cur.execute(HISTORY_SQL, (args.org_id, args.subject, args.subject_id))
                history = cur.fetchall()
            if facts is None:
                print("no such record")
                return 1
            problem = problem_with(history, facts_sha256(facts))
            print("eligible: verified" if problem is None else f"not eligible: {problem}")
            return 0 if problem is None else 1
        provenance = {"verify": "verified", "mark-synthetic": "synthetic", "revoke": "revoked"}[args.action]
        try:
            record(
                connection,
                org_id=args.org_id,
                subject_type=args.subject,
                subject_id=args.subject_id,
                provenance=provenance,
                method=args.method or "",
                reference=args.reference or "",
                recorded_by=args.recorded_by or "",
            )
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        connection.commit()
    print(f"recorded: {args.subject} {provenance}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
