"""
clinical/kms_reencrypt.py
─────────────────────────
QA audit BE-002: the operator's tool for moving stored secrets onto the configured key-management provider (clinical/kms.py). OWNER: the database
administrator (the table-owner DSN, like `clinical.maintenance`); no application role can run it.

  python -m clinical.kms_reencrypt status             READ-ONLY. Counts the stored secrets by kind: not set / legacy (Fernet, two-share design) / envelope, and for
                                                      envelopes by provider and key reference. Exit 1 when any value is not under the configured current key.
  python -m clinical.kms_reencrypt reencrypt          DRY RUN (the default): says how many values WOULD be rewritten, changes nothing.
  python -m clinical.kms_reencrypt reencrypt --apply  Rewrites each value that is not under the current provider key: decrypt, encrypt under the current key,
                                                      decrypt the result again and compare, then `UPDATE ... WHERE <column> = <the value read>`. A row someone
                                                      changed in between (a user re-enrolling) is skipped, never overwritten; run it again.

It prints COUNTS ONLY: never a value, a plaintext, a user id or an email. Which values are touched is decided by the ciphertext's own header, so the tool is safe to
re-run and safe to interrupt (each row is its own transaction).

WHAT "CURRENT" MEANS. A value is current when it is an envelope written by the configured provider under the provider's current key reference. For AWS that
reference is the key ARN. AWS's automatic rotation keeps the ARN and keeps every earlier key version, so rotation needs no re-encryption; pointing
`CLINICAL_KMS_KEY_ID` at a DIFFERENT key does, and this tool is how that move is completed before the old key is scheduled for deletion.

The provider and its key are the ones the application would use (`CLINICAL_KMS_PROVIDER`, `CLINICAL_KMS_KEY_ID`, ...); with no provider configured the tool
refuses, because there is nothing to move values onto. It never needs, and is never given, production credentials by this repository.
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

from clinical import kms

DSN_ENV = "CLINICAL_BOOTSTRAP_DSN"
DEFAULT_BATCH = 200


@dataclass(frozen=True)
class SecretColumn:
    table: str
    key_column: str
    column: str


# Every column that holds a value produced by the application's secret cipher. Adding a column here is the whole change needed to bring it under the tool.
TARGETS: Tuple[SecretColumn, ...] = (
    SecretColumn("users", "user_id", "totp_secret"),
    SecretColumn("platform_operators", "operator_id", "totp_secret"),
)


def classify(value: Optional[str], cipher: kms.EnvelopeSecretCipher, key_ref: str) -> str:
    """'unset' | 'current' | 'envelope-other-key' | 'legacy' (anything not an envelope)."""
    if value is None or value == "":
        return "unset"
    info = kms.describe_ciphertext(value)
    if info is None:
        return "legacy"
    return "current" if cipher.is_current(value, key_ref) else "envelope-other-key"


def _table_present(cur, table: str) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",))
    return bool(cur.fetchone()[0])


def _refuse_if_row_level_security_would_hide_rows(connection) -> Optional[str]:
    with connection.cursor() as cur:
        cur.execute("SELECT rolbypassrls OR rolsuper FROM pg_roles WHERE rolname = current_user")
        bypass = bool(cur.fetchone()[0])
        if bypass:
            return None
        for target in TARGETS:
            if not _table_present(cur, target.table):
                continue
            cur.execute(
                "SELECT relrowsecurity AND pg_get_userbyid(relowner) <> current_user FROM pg_class WHERE oid = %s::regclass",
                (f"public.{target.table}",),
            )
            if cur.fetchone()[0]:
                return f"this database role is subject to row-level security on {target.table} and would see only part of it; use the table-owner or administrative DSN"
    return None


def _build_cipher(environ: Optional[Dict[str, str]] = None) -> Tuple[kms.EnvelopeSecretCipher, str]:
    """The cipher the application itself would use, so the tool and the service can never disagree about format, purpose or legacy handling."""
    from clinical import data_access

    provider = kms.provider_from_environment(environ)
    if provider is None:
        raise kms.KmsConfigurationError("no key-management provider is configured (CLINICAL_KMS_PROVIDER); there is nothing to move values onto")
    cipher = data_access.default_secret_cipher()
    if not isinstance(cipher, kms.EnvelopeSecretCipher):  # defensive: default_secret_cipher() returned something else with a provider set
        raise kms.KmsConfigurationError("the application's secret cipher is not the envelope cipher; refusing to continue")
    return cipher, cipher.current_key_ref()


def status(connection, cipher: kms.EnvelopeSecretCipher, key_ref: str) -> Dict[str, Any]:
    """Counts only. Reads each value solely to look at its header; nothing is decrypted."""
    result: Dict[str, Any] = {"current_key_ref": key_ref, "tables": {}}
    with connection.cursor() as cur:
        for target in TARGETS:
            if not _table_present(cur, target.table):
                result["tables"][target.table] = None
                continue
            counts: Counter = Counter()
            cur.execute(f"SELECT {target.column} FROM {target.table}")  # identifiers come from the constant TARGETS, not from input
            for (value,) in cur.fetchall():
                counts[classify(value, cipher, key_ref)] += 1
            result["tables"][target.table] = {k: counts.get(k, 0) for k in ("unset", "current", "envelope-other-key", "legacy")}
    result["needs_reencryption"] = sum(
        t["legacy"] + t["envelope-other-key"] for t in result["tables"].values() if t is not None
    )
    return result


def reencrypt(connection, cipher: kms.EnvelopeSecretCipher, key_ref: str, apply: bool, batch: int = DEFAULT_BATCH) -> Dict[str, Any]:
    """
    Rewrites every value that is not current. Per row: decrypt -> encrypt under the current key -> decrypt the new value and require it to equal the old
    plaintext -> compare-and-swap UPDATE. A failure on one row is counted (never described) and does not stop the others.
    """
    summary: Dict[str, Any] = {"apply": apply, "current_key_ref": key_ref, "tables": {}}
    for target in TARGETS:
        with connection.cursor() as cur:
            if not _table_present(cur, target.table):
                summary["tables"][target.table] = None
                continue
            cur.execute(
                f"SELECT {target.key_column}, {target.column} FROM {target.table} WHERE {target.column} IS NOT NULL AND {target.column} <> '' "
                f"ORDER BY {target.key_column}"
            )
            rows = cur.fetchall()
        connection.rollback()
        counts = {"already_current": 0, "would_rewrite": 0, "rewritten": 0, "changed_meanwhile": 0, "failed": 0}
        for key, value in rows:
            if classify(value, cipher, key_ref) == "current":
                counts["already_current"] += 1
                continue
            if not apply:
                counts["would_rewrite"] += 1
                continue
            try:
                plaintext = cipher.decrypt(value)
                fresh = cipher.encrypt(plaintext)
                if cipher.decrypt(fresh) != plaintext or not cipher.is_current(fresh, key_ref):
                    raise kms.KmsError("verification of the re-encrypted value failed")
            except kms.KmsError:
                counts["failed"] += 1
                continue
            with connection.cursor() as cur:
                cur.execute(
                    f"UPDATE {target.table} SET {target.column} = %s WHERE {target.key_column} = %s AND {target.column} = %s",
                    (fresh, key, value),
                )
                changed = cur.rowcount
            connection.commit()
            counts["rewritten" if changed == 1 else "changed_meanwhile"] += 1
        summary["tables"][target.table] = counts
    summary["failed"] = sum(c["failed"] for c in summary["tables"].values() if c)
    summary["changed_meanwhile"] = sum(c["changed_meanwhile"] for c in summary["tables"].values() if c)
    return summary


def _print_status(result: Dict[str, Any]) -> None:
    print(f"current key reference: {result['current_key_ref']}")
    for table, counts in result["tables"].items():
        if counts is None:
            print(f"  {table}: table not present")
        else:
            print(f"  {table}: unset {counts['unset']}, current {counts['current']}, under another key {counts['envelope-other-key']}, legacy (Fernet) {counts['legacy']}")
    print(f"values needing re-encryption: {result['needs_reencryption']}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m clinical.kms_reencrypt", description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("status", "reencrypt"))
    parser.add_argument("--apply", action="store_true", help="reencrypt: actually rewrite (the default is a dry run)")
    args = parser.parse_args(argv)

    dsn = os.environ.get(DSN_ENV)
    if not dsn:
        print(f"clinical.kms_reencrypt: {DSN_ENV} is not set.", file=sys.stderr)
        return 2
    try:
        cipher, key_ref = _build_cipher()
    except kms.KmsError as exc:
        print(f"clinical.kms_reencrypt: REFUSED: {exc}.", file=sys.stderr)
        return 2
    except Exception as exc:  # ConfigurationError from the application's own cipher factory
        print(f"clinical.kms_reencrypt: REFUSED: {exc}.", file=sys.stderr)
        return 2
    import psycopg

    try:
        with psycopg.connect(dsn, autocommit=False, connect_timeout=10) as connection:
            refusal = _refuse_if_row_level_security_would_hide_rows(connection)
            if refusal:
                print(f"clinical.kms_reencrypt: REFUSED: {refusal}.", file=sys.stderr)
                return 2
            if args.command == "status":
                connection.read_only = True
                result = status(connection, cipher, key_ref)
                connection.rollback()
                _print_status(result)
                return 1 if result["needs_reencryption"] else 0
            summary = reencrypt(connection, cipher, key_ref, apply=args.apply)
    except psycopg.Error as exc:
        print(f"clinical.kms_reencrypt: database error (SQLSTATE {exc.sqlstate or '?'}).", file=sys.stderr)
        return 4
    except kms.KmsError as exc:
        print(f"clinical.kms_reencrypt: the key provider refused: {exc}.", file=sys.stderr)
        return 3
    for table, counts in summary["tables"].items():
        print(f"  {table}: " + ("table not present" if counts is None else ", ".join(f"{k} {v}" for k, v in counts.items())))
    print("mode:", "APPLIED" if summary["apply"] else "DRY RUN (nothing changed; pass --apply to rewrite)")
    return 1 if (summary["failed"] or summary["changed_meanwhile"]) else 0


if __name__ == "__main__":
    sys.exit(main())
