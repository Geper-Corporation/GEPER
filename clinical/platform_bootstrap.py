"""
clinical/platform_bootstrap.py
──────────────────────────────
THE TWO-PERSON BOOTSTRAP OF THE PLATFORM OPERATORS (hospital onboarding, work package WP2; decision D3, design 2a "Two-person bootstrap").

    python -m clinical.platform_bootstrap --email ada@example.org --display-name "Ada Example" \\
        --operating-context "Custodian 1, change ticket 123, from the bastion host" --yes

WHAT IT DOES. At install there is NO operator, NO password and NO shared secret anywhere. Each of TWO custodians runs this command ONCE, separately; each run
creates one `support_admin` (before migration 0054: `operator_admin`) in the state `pending_activation` (database function `platform_bootstrap_create_operator`) and prints that operator's ONE-TIME
ACTIVATION CODE ONCE, to standard error. The custodian then opens `POST /platform/auth/activate/begin` and `/complete` of the running platform service with
that code and chooses their OWN password and enrols their OWN authenticator: nobody but that custodian ever knows the password, and no password is a file the
bootstrapper holds. Every further operator is proposed by one support admin and approved by a different one (`POST /platform/operators`).

WHAT IT REFUSES. The database closes this door FOR GOOD once two bootstrap operators exist, even if one of them is later disabled (otherwise a disabled
custodian would re-open an unauthenticated way in): the command then exits 3 and writes nothing. Without `--yes` it prints what it would do and exits 2. Without
`CLINICAL_PLATFORM_DSN` it exits 2. It never prints the DSN, never writes the code to a file or to standard output, and the code is stored only as a bcrypt hash.

WHO RUNS IT, AND WITH WHAT. The `clinical_platform` role's DSN (`CLINICAL_PLATFORM_DSN`, or `CLINICAL_PLATFORM_DSN_FILE` through the container entrypoint): the role
has EXECUTE on the bootstrap function and nothing on any tenant table. The audit row names the operating context YOU type (who, why, from where) PLUS the operating
system user and host this process ran on; the actor is `PlatformBootstrap`, with no user id, because no operator exists yet.

EXIT CODES. 0 created; 1 database or connection error; 2 refused before any change (missing flag, DSN or confirmation); 3 the bootstrap is closed; 4 invalid input.

BREAK-GLASS: `reissue-code` (WP10; finding F-6). THE GAP IT CLOSES. Each bootstrap code is valid at most 72 hours (24 as issued). The bootstrap function is closed for
good once two bootstrap-origin operators exist, the e-mail address is unique, and re-issuing a code (`platform_operator_issue_activation`) needs an ACTIVE support admin.
So if a custodian loses the code, or both codes lapse before either custodian activates, no support admin exists to issue a new one and no software path remains.

    CLINICAL_BOOTSTRAP_DSN=... python -m clinical.platform_bootstrap reissue-code --email ada@example.org \\
        --operating-context "who runs this, from where, why (ticket)" \\
        --hospital-authoriser "Name" --hospital-authorisation-reference "REF" \\
        --geper-security-verifier "Other Name" --geper-security-verification-reference "REF" --yes

THE APPROVED PROCESS (the founder's, 2026-11-29): (1) HOSPITAL AUTHORISATION, (2) INDEPENDENT GEPER SECURITY VERIFICATION, (3) AUDITED RECOVERY. The command takes exactly ONE person in each
of those two ROLES, in separately named mandatory options, each with a reference to the record of what that person did; the same name in both slots, a missing role or a
missing reference is refused. WHAT SOFTWARE CANNOT DO, stated plainly: it cannot verify that a typed name is really an authorised hospital representative or really an
independent GEPER Security person. The command records, and FORCES, two separately named attestations; the real verification is the human procedure in
docs/onboarding/PLATFORM_OPERATOR_GUIDE.md ("Recovering a lapsed bootstrap code").

IT RE-ISSUES THE ACTIVATION CODE OF ONE BOOTSTRAP-ORIGIN OPERATOR WHO HAS NEVER ACTIVATED, and nothing else (it creates no operator, activates nobody, sets no password,
changes no role, reopens nothing: the bootstrap function stays closed). It REFUSES, and audits the refusal, unless: the operator exists, is not disabled, is
bootstrap-origin, is `pending_activation` and has never activated (no password, no authenticator, no session), NO active support admin exists (if one does, the normal
authenticated route `POST /platform/operators/{id}/activation-code` is the ONLY path), fewer than `MAX_REISSUES_PER_OPERATOR` (3) re-issues were already made for that
operator (then: escalate to the database administrator / the founder), `--operating-context` is 1..500 printable characters, and BOTH attestations are present (name 1..120
and reference 1..200 printable characters each) with DIFFERENT names (and different references). Without `--yes` it prints what it would do and exits 2.

WHO MAY RUN IT: ONLY the ADMINISTRATIVE / OWNER DSN (`CLINICAL_BOOTSTRAP_DSN`, the one `clinical.bootstrap` and `clinical.migrate` read; the database owner's, which can call the
internal audit helper). It REFUSES (exit 2, changes nothing) when connected as `clinical_platform` or any application role (`clinical_web`, `clinical_worker`, `clinical_auth`,
`clinical_app`, `clinical_retention`), and when the role lacks the privileges it needs. It is NOT a route: no HTTP surface, nothing in the platform app, and the
`clinical-platform-bootstrap` job (platform DSN only) cannot run it.

THE NEW CODE is generated like the bootstrap code (`secrets.token_urlsafe(32)`: 256 bits, 43 characters), printed ONCE on standard error, stored only as the bcrypt hash the
existing functions store, valid 24 hours (never more than 72); the old code stops working at the same instant (the hash is replaced in the same statement). THE AUDIT: in the
SAME transaction as the update, through the same internal helper the 0024 functions use (`_platform_audit`), one row `platform_bootstrap_code_reissued` (actor_role
`PlatformBootstrap`, no user id; details: operator id, the typed operating context, OS user and host, BOTH attestations (name and reference per role), the expiry, which re-issue this
is); every refusal writes `platform_bootstrap_reissue_refused` (reason, operator id when known, OS user and host). Neither ever holds the code or its hash. A failure of the audit
write rolls the update back: there is no re-issue without its audit row.

RESIDUAL, stated plainly: whoever holds the database OWNER credential can already do anything to this plane (it is the root of trust, like the provisioning CLI of decision D8);
this command is audited but not PREVENTABLE by software, and the two named attestations are typed text that nothing here can check against reality. What it adds is a record and a
rule (two separately named roles, references, a context, a bound), not a barrier.

EXIT CODES of `reissue-code`: 0 re-issued; 1 database or connection error (nothing changed); 2 refused before any change or any audit (no DSN, no `--yes`, wrong role or privilege);
3 refused by a rule and AUDITED (operator unknown / disabled / not bootstrap-origin / already activated / an active support admin exists / re-issue limit);
4 invalid input (attestations, context, e-mail) and AUDITED.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import secrets
import socket
import sys
from typing import Any, Dict, Optional, Sequence, Tuple

from clinical import tenancy
from clinical.platform_access import ACTIVATION_CODE_HOURS, PlatformAccess, PlatformError

_MAX_CONTEXT = 500

# ─── break-glass re-issue (WP10) ─────────────────────────────────────────────────────────────────────────────────────────────────

REISSUE_COMMAND = "reissue-code"
#: the ADMINISTRATIVE DSN, the same variable `clinical.bootstrap`, `clinical.migrate` and `clinical.maintenance` read (never the platform role's)
ADMIN_DSN_ENV = "CLINICAL_BOOTSTRAP_DSN"
#: a bounded number of break-glass re-issues per operator; after that the answer is "escalate to the database administrator / the founder"
MAX_REISSUES_PER_OPERATOR = 3
REISSUE_ACTION = "platform_bootstrap_code_reissued"
REISSUE_REFUSED_ACTION = "platform_bootstrap_reissue_refused"
_MAX_ATTESTER = 120
_MAX_REFERENCE = 200
#: every role the application runs as: none of them may run the break-glass (they cannot write the audit row anyway; this refuses them by name first)
_REFUSED_ROLES = frozenset(
    {"clinical_platform", "clinical_web", "clinical_worker", "clinical_auth", "clinical_app", "clinical_retention"}
)
_AUDIT_HELPER = "public._platform_audit(uuid,uuid,text,text,text,text,text,jsonb,inet)"


def _operating_context(typed: str) -> str:
    """The typed context plus the OS user and host this ran on, bounded to the database's limit (the typed part is shortened first)."""
    try:
        who = getpass.getuser()
    except Exception:  # noqa: BLE001
        who = "unknown"
    suffix = f" [os_user={who} host={socket.gethostname()}]"
    return typed.strip()[: _MAX_CONTEXT - len(suffix)] + suffix


def _clean(text: Optional[str]) -> str:
    return " ".join((text or "").split())


def _attestation_problem(
    hospital_name: Optional[str], hospital_ref: Optional[str], geper_name: Optional[str], geper_ref: Optional[str]
) -> Optional[str]:
    """The two attestations are two ROLES: exactly ONE authorised hospital representative and exactly ONE independent GEPER Security verifier, each with a reference to the
    record of what they did. Returns the refusal reason, or None when both are present and plausible. SOFTWARE CANNOT VERIFY that a name is really that kind of person: this
    forces two separately named attestations and refuses the obvious failures (a missing role or reference, one person in both slots, one reference for both records)."""
    hospital_name, hospital_ref, geper_name, geper_ref = (_clean(v) for v in (hospital_name, hospital_ref, geper_name, geper_ref))
    if not hospital_name or not hospital_ref:
        return "hospital_authorisation_missing"
    if not geper_name or not geper_ref:
        return "geper_security_verification_missing"
    for name in (hospital_name, geper_name):
        if len(name) > _MAX_ATTESTER or not name.isprintable():
            return "invalid_attestation"
    for ref in (hospital_ref, geper_ref):
        if len(ref) > _MAX_REFERENCE or not ref.isprintable():
            return "invalid_attestation"
    if hospital_name.casefold() == geper_name.casefold():
        return "attesters_not_distinct"
    if hospital_ref.casefold() == geper_ref.casefold():
        return "attestation_references_not_distinct"
    return None


def _validate_context(typed: Optional[str]) -> Optional[str]:
    """The typed operating context: 1..500 printable characters after trimming (never truncated: over-long is a refusal). None when invalid."""
    text = (typed or "").strip()
    if not 1 <= len(text) <= _MAX_CONTEXT or not text.isprintable():
        return None
    return text


def _who() -> Dict[str, str]:
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001
        user = "unknown"
    return {"os_user": user, "host": socket.gethostname()}


def _audit(connection: Any, action: str, outcome: str, operator_id: Optional[Any], details: Dict[str, Any]) -> None:
    """The ONE audit write of the break-glass: through the internal helper the 0024 functions use (`_platform_audit`), which refuses a detail key that names a secret.
    Actor role `PlatformBootstrap`, no user id, no organisation. Runs in the caller's transaction (never commits)."""
    from psycopg.types.json import Jsonb

    connection.execute(
        "SELECT public._platform_audit(NULL::uuid, NULL::uuid, %s, %s, %s, %s, %s, %s, NULL::inet)",
        (
            "PlatformBootstrap",
            action,
            "platform_operator",
            str(operator_id) if operator_id is not None else None,
            outcome,
            Jsonb({"actor_kind": "bootstrap_break_glass", **details}),
        ),
    )


def _active_admin_exists(connection: Any) -> bool:
    """True when ANY active support admin exists: then the authenticated route is the only path (a break-glass would be a bypass of it)."""
    row = connection.execute(
        "SELECT EXISTS (SELECT 1 FROM public.platform_operators WHERE status = 'active' AND role = 'support_admin')"
    ).fetchone()
    return bool(row[0])


def _reissue_count(connection: Any, operator_id: Any) -> int:
    """How many break-glass re-issues were already made for this operator, counted from the append-only audit trail."""
    row = connection.execute(
        "SELECT count(*) FROM public.audit_log WHERE action = %s AND outcome = 'success' AND resource_type = 'platform_operator' AND resource_id = %s",
        (REISSUE_ACTION, str(operator_id)),
    ).fetchone()
    return int(row[0])


def _refusal_reason(connection: Any, email: str) -> Tuple[Optional[Any], Optional[str]]:
    """(operator id or None, the reason this operator may not be re-issued a code, or None when it may). Runs under the table lock of the caller."""
    row = connection.execute(
        "SELECT o.operator_id, o.status, o.bootstrap_origin, o.password_hash IS NOT NULL, o.totp_secret IS NOT NULL OR o.totp_enrolled_at IS NOT NULL, "
        "       EXISTS (SELECT 1 FROM public.platform_sessions s WHERE s.operator_id = o.operator_id) "
        "FROM public.platform_operators o WHERE o.email = %s",
        (email,),
    ).fetchone()
    if row is None:
        return None, "operator_not_found"
    operator_id, status, bootstrap_origin, has_password, has_factor, has_session = row
    if status == "disabled":
        return operator_id, "operator_disabled"
    if not bootstrap_origin:
        return operator_id, "operator_not_bootstrap_origin"
    if status != "pending_activation" or has_password or has_factor or has_session:
        return operator_id, "operator_already_activated"
    if _active_admin_exists(connection):
        return operator_id, "active_operator_admin_exists"
    if _reissue_count(connection, operator_id) >= MAX_REISSUES_PER_OPERATOR:
        return operator_id, "reissue_limit_reached"
    return operator_id, None


_REFUSAL_TEXT = {
    "operator_not_found": "no such operator.",
    "operator_disabled": "that operator is disabled.",
    "operator_not_bootstrap_origin": "that operator was not created by the two-custodian bootstrap (use the authenticated route).",
    "operator_already_activated": "that operator has already activated (or is not waiting for a first activation).",
    "active_operator_admin_exists": (
        "an ACTIVE support admin exists. Use the normal authenticated route: POST /platform/operators/{operator_id}/activation-code "
        "(a support admin signed in with a fresh authenticator code). This command is only for the case where no support admin can sign in."
    ),
    "reissue_limit_reached": (
        f"the limit of {MAX_REISSUES_PER_OPERATOR} break-glass re-issues for this operator is reached. Escalate to the database administrator and the founder: "
        "this is a repair of the database, not another run of this command."
    ),
    "hospital_authorisation_missing": "--hospital-authoriser and --hospital-authorisation-reference are both required: the hospital's authorisation is step 1 of the recovery.",
    "geper_security_verification_missing": (
        "--geper-security-verifier and --geper-security-verification-reference are both required: the independent GEPER Security verification is step 2 of the recovery."
    ),
    "attesters_not_distinct": "the hospital authoriser and the GEPER Security verifier must be two DIFFERENT people (the same name was given in both slots).",
    "attestation_references_not_distinct": "the two references must name two different records (the same reference was given in both slots).",
    "invalid_attestation": f"a name is 1 to {_MAX_ATTESTER} and a reference 1 to {_MAX_REFERENCE} printable characters.",
    "invalid_operating_context": f"--operating-context must say who runs this, from where and why (1 to {_MAX_CONTEXT} printable characters).",
    "invalid_email": "--email must be the e-mail address of the operator.",
}


def _record_refusal(connection: Any, reason: str, operator_id: Optional[Any]) -> None:
    """Audit one refusal in its own transaction (reason only; never an attestation, a context or a code) and commit. If this write fails the exception
    propagates and the command exits 1: a refusal that cannot be recorded is reported as a failure, never as a clean refusal."""
    connection.rollback()
    _audit(connection, REISSUE_REFUSED_ACTION, "denied", operator_id, {"reason": reason, **_who()})
    connection.commit()


def _role_gate(connection: Any) -> Optional[str]:
    """None when this connection may run the break-glass; otherwise a fixed text. Refuses the application roles by NAME and any role that cannot do the work."""
    import psycopg

    not_owner = "this role cannot call the internal audit helper or change platform_operators: use the database OWNER's administrative DSN (CLINICAL_BOOTSTRAP_DSN)."
    try:
        row = connection.execute(
            "SELECT current_user, session_user, "
            "       has_function_privilege(current_user, %s, 'EXECUTE'), "
            "       has_table_privilege(current_user, 'public.platform_operators', 'UPDATE'), "
            "       has_table_privilege(current_user, 'public.audit_log', 'SELECT') AND has_table_privilege(current_user, 'public.platform_sessions', 'SELECT'), "
            # the decision reads rows that row-level security hides from an ordinary role (a missing row would read as "no active administrator, no earlier
            # re-issue": FAIL OPEN). So the role must be exempt from the policies: a superuser, a BYPASSRLS role, or the OWNER of the three tables (RLS not forced).
            "       COALESCE((SELECT r.rolsuper OR r.rolbypassrls FROM pg_catalog.pg_roles r WHERE r.rolname = current_user), false) "
            "       OR COALESCE((SELECT bool_and(pg_catalog.pg_get_userbyid(c.relowner) = current_user AND NOT c.relforcerowsecurity) FROM pg_catalog.pg_class c "
            "                     WHERE c.oid IN ('public.platform_operators'::regclass, 'public.audit_log'::regclass, 'public.platform_sessions'::regclass)), false)",
            (_AUDIT_HELPER,),
        ).fetchone()
    except psycopg.errors.InsufficientPrivilege:  # a role without USAGE on schema public cannot even name the helper
        connection.rollback()
        return not_owner
    connection.rollback()
    current, session, can_audit, can_update, can_read_audit, sees_every_row = row
    if current in _REFUSED_ROLES or session in _REFUSED_ROLES:
        return (
            "this DSN is an application role's. The break-glass runs ONLY with the administrative / owner DSN (CLINICAL_BOOTSTRAP_DSN), "
            "never as clinical_platform or any application role."
        )
    if not (can_audit and can_update and can_read_audit and sees_every_row):
        return not_owner
    return None


def _new_code() -> str:
    """256 bits, URL-safe, 43 characters: the bootstrap code's alphabet with the length the break-glass is asked for."""
    return secrets.token_urlsafe(32)


def _reissue_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"python -m clinical.platform_bootstrap {REISSUE_COMMAND}",
        description=(
            "BREAK-GLASS: re-issue the activation code of a bootstrap operator who has NEVER activated, when no support admin can sign in. "
            "Needs a hospital authorisation and an independent GEPER Security verification (each: a name and a reference). Administrative / owner DSN only "
            "(CLINICAL_BOOTSTRAP_DSN). Audited. Prints the new code ONCE, to standard error."
        ),
    )
    parser.add_argument("--email", help="the e-mail address of the bootstrap operator who never activated")
    parser.add_argument(
        "--operating-context",
        help=f"who is running this, from where and why (1 to {_MAX_CONTEXT} characters; recorded in the audit trail)",
    )
    parser.add_argument("--hospital-authoriser", metavar="NAME", help="ROLE 1: the authorised representative of the hospital who authorised this recovery (recorded)")
    parser.add_argument(
        "--hospital-authorisation-reference", metavar="REF", help="where the hospital's written authorisation is kept (ticket, letter, document id; recorded)"
    )
    parser.add_argument(
        "--geper-security-verifier",
        metavar="NAME",
        help="ROLE 2: the independent GEPER Security person who verified the request (not the person running this command, not the operator being recovered; recorded)",
    )
    parser.add_argument(
        "--geper-security-verification-reference", metavar="REF", help="where the GEPER Security verification record is kept (recorded)"
    )
    parser.add_argument("--yes", action="store_true", help="confirm; without it nothing is changed")
    return parser


def reissue_main(argv: Sequence[str]) -> int:
    """The break-glass `reissue-code` subcommand (see the module docstring)."""
    args = _reissue_parser().parse_args(list(argv))
    dsn = os.environ.get(ADMIN_DSN_ENV)
    if not dsn:
        print(
            f"clinical.platform_bootstrap {REISSUE_COMMAND}: {ADMIN_DSN_ENV} is not set. The break-glass needs the ADMINISTRATIVE (owner) DSN; "
            "the platform role's DSN cannot run it.",
            file=sys.stderr,
        )
        return 2
    if not args.yes:
        print(
            f"clinical.platform_bootstrap {REISSUE_COMMAND}: would re-issue the activation code of the bootstrap operator {args.email!r} (never activated) "
            "and print it once. Nothing was changed: run again with --yes.",
            file=sys.stderr,
        )
        return 2

    import psycopg

    # the secret is made BEFORE the transaction (bcrypt is slow; the table lock is not held for it) and is discarded unprinted on any refusal or failure
    code = _new_code()
    from clinical.data_access import BcryptHasher

    code_hash = BcryptHasher().hash(code)
    email = (args.email or "").strip().lower()
    try:
        with psycopg.connect(dsn, connect_timeout=10, prepare_threshold=None) as connection:
            refused = _role_gate(connection)
            if refused is not None:
                print(f"clinical.platform_bootstrap {REISSUE_COMMAND}: REFUSED: {refused} Nothing was changed.", file=sys.stderr)
                return 2
            if not connection.execute("SELECT to_regprocedure(%s) IS NOT NULL", (_AUDIT_HELPER,)).fetchone()[0]:
                connection.rollback()
                print(f"clinical.platform_bootstrap {REISSUE_COMMAND}: the database is not at migration 0024. Nothing was changed.", file=sys.stderr)
                return 1
            connection.rollback()

            problem = _attestation_problem(
                args.hospital_authoriser,
                args.hospital_authorisation_reference,
                args.geper_security_verifier,
                args.geper_security_verification_reference,
            )
            context = _validate_context(args.operating_context)
            invalid = (
                problem
                if problem is not None
                else "invalid_operating_context"
                if context is None
                else "invalid_email"
                if not 3 <= len(email) <= 320 or not re.match(r"^[^@\s]+@[^@\s]+[.][^@\s]+$", email)
                else None
            )
            if invalid is not None:
                _record_refusal(connection, invalid, None)
                print(f"clinical.platform_bootstrap {REISSUE_COMMAND}: REFUSED: {_REFUSAL_TEXT[invalid]} Nothing was changed.", file=sys.stderr)
                return 4
            assert context is not None

            # ONE transaction: lock, decide, replace the code, write the audit row. The lock keeps an operator from activating, or another
            # administrator from appearing, between the decision and the update (the bootstrap function takes the same lock).
            connection.execute("SET LOCAL lock_timeout = '15s'")
            connection.execute("LOCK TABLE public.platform_operators IN SHARE ROW EXCLUSIVE MODE")
            operator_id, reason = _refusal_reason(connection, email)
            if reason is not None:
                _record_refusal(connection, reason, operator_id)
                print(f"clinical.platform_bootstrap {REISSUE_COMMAND}: REFUSED: {_REFUSAL_TEXT[reason]} Nothing was changed.", file=sys.stderr)
                return 3
            if not 0 < ACTIVATION_CODE_HOURS <= 72:
                raise RuntimeError("the activation code lifetime is out of bounds")
            expires = connection.execute(
                "UPDATE public.platform_operators SET activation_code_hash = %s, "
                "       activation_code_expires_at = pg_catalog.now() + pg_catalog.make_interval(hours => %s), auth_verified_at = NULL, updated_at = pg_catalog.now() "
                "WHERE operator_id = %s AND status = 'pending_activation' AND bootstrap_origin RETURNING activation_code_expires_at",
                (code_hash, ACTIVATION_CODE_HOURS, operator_id),
            ).fetchone()
            if expires is None:
                raise RuntimeError("the operator row changed under the lock")
            _audit(
                connection,
                REISSUE_ACTION,
                "success",
                operator_id,
                {
                    "operator_id": str(operator_id),
                    "operating_context": context,
                    "hospital_authoriser": _clean(args.hospital_authoriser),
                    "hospital_authorisation_reference": _clean(args.hospital_authorisation_reference),
                    "geper_security_verifier": _clean(args.geper_security_verifier),
                    "geper_security_verification_reference": _clean(args.geper_security_verification_reference),
                    "expires_at": expires[0].isoformat(),
                    "reissue_number": _reissue_count(connection, operator_id) + 1,
                    **_who(),
                },
            )
            connection.commit()
            expires_at = expires[0]
    except psycopg.Error as exc:
        print(
            f"clinical.platform_bootstrap {REISSUE_COMMAND}: database error (SQLSTATE {exc.sqlstate or '?'}). Nothing was changed.",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # noqa: BLE001 -- the type only: a message could echo a value
        print(f"clinical.platform_bootstrap {REISSUE_COMMAND}: failed ({type(exc).__name__}). Nothing was changed.", file=sys.stderr)
        return 1

    print(operator_id)
    print(
        f"NEW ACTIVATION CODE for {email} (shown ONCE, valid until {expires_at.isoformat()}; the previous code no longer works; it is not stored anywhere in readable form):\n"
        f"    {code}\n"
        "Give it to that person only. They activate with POST /platform/auth/activate/begin and /complete: they choose their own password and enrol their "
        "own authenticator. The re-issue is recorded in the audit trail (platform_bootstrap_code_reissued).",
        file=sys.stderr,
    )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == REISSUE_COMMAND:
        return reissue_main(arguments[1:])
    parser = argparse.ArgumentParser(
        prog="python -m clinical.platform_bootstrap",
        description="Create one of the first two platform support admins; prints a one-time activation code ONCE, to standard error.",
        epilog=(
            f"BREAK-GLASS (administrative DSN only; see the module documentation): `{REISSUE_COMMAND}` re-issues the activation code of a bootstrap operator "
            "who never activated, when no support admin can sign in. It is not part of this command line."
        ),
    )
    parser.add_argument("--email", required=True, help="the operator's e-mail address (their login name)")
    parser.add_argument("--display-name", required=True, help="the operator's name as shown in the audit trail")
    parser.add_argument(
        "--role",
        default="support_admin",
        # `operator_admin` is the name before migration 0054 and is accepted for old runbooks: the database creates a support admin either way
        choices=("support_admin", "operator_admin"),
        help="the bootstrap creates support admins only (the default)",
    )
    parser.add_argument(
        "--operating-context",
        required=True,
        help="who is running this, why and from where (1 to ~400 characters; recorded in the audit trail)",
    )
    parser.add_argument("--yes", action="store_true", help="confirm; without it nothing is changed")
    args = parser.parse_args(arguments)

    dsn = tenancy.dsn_for("platform")
    if not dsn:
        print(f"clinical.platform_bootstrap: {tenancy.dsn_env_name('platform')} is not set.", file=sys.stderr)
        return 2
    if not args.yes:
        print(
            f"clinical.platform_bootstrap: would create the support admin {args.email!r} (pending activation) and print its activation code once. "
            "Nothing was changed: run again with --yes.",
            file=sys.stderr,
        )
        return 2

    import psycopg

    try:
        with psycopg.connect(dsn, connect_timeout=10, prepare_threshold=None) as connection:
            access = PlatformAccess(connection)
            try:
                operator_id, code = access.bootstrap_create_operator(
                    args.email, args.display_name, _operating_context(args.operating_context)
                )
            except PlatformError as exc:
                if exc.code == "bootstrap_closed":
                    print(
                        "clinical.platform_bootstrap: REFUSED: the bootstrap is closed (two bootstrap operators already exist). Further operators are "
                        "proposed by one support admin and approved by another (POST /platform/operators).",
                        file=sys.stderr,
                    )
                    return 3
                if exc.status in (409, 422):
                    print(f"clinical.platform_bootstrap: REFUSED: {exc.code}. Nothing was created.", file=sys.stderr)
                    return 4
                print(f"clinical.platform_bootstrap: refused ({exc.code}). Nothing was created.", file=sys.stderr)
                return 1
    except psycopg.Error as exc:
        print(
            f"clinical.platform_bootstrap: database error (SQLSTATE {exc.sqlstate or '?'}). Nothing was created.",
            file=sys.stderr,
        )
        return 1

    print(operator_id)
    print(
        f"ACTIVATION CODE for {args.email} (shown ONCE, valid until {code.expires_at.isoformat()}; it is not stored anywhere in readable form):\n"
        f"    {code.token}\n"
        "Give it to that person only. They activate with POST /platform/auth/activate/begin and /complete: they choose their own password and enrol their "
        "own authenticator.\n"
        "NEXT STEP (ONB-42): while BOTH custodians are active, propose and approve a THIRD support admin (one custodian proposes, the other approves, "
        "a different support admin than the proposer issues the code): with only two, a custodian who loses their authenticator cannot be recovered. "
        "See docs/onboarding/PLATFORM_OPERATOR_GUIDE.md section 5.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
