"""
clinical/provision.py
─────────────────────
The operator CLI for hospital onboarding: one organisation and its first
Administrator, created by ``DataAccess.provision_organisation`` and nothing else.

THIS FILE IS A WRAPPER, NOT A MECHANISM. The w128 ruling and the w153 tests
own the behaviour: organisation, first user and the 'Administrator' role in ONE
transaction, one ``organisation_provisioned`` audit row (or its ``_failed`` /
``_denied`` twin), the password hashed with bcrypt and absent from the audit
details. This module adds only what a command line needs: a way to supply a
password that is not ``argv``, a required statement of who ran it and why, a
refusal to run against a database that is not at the expected schema version,
and a confirmation step.

IT IS ON NO SERVED SURFACE. No route imports it and none may
(``test_w153_first_administrator_bootstrap`` scans every route module, and
``test_w165_provision_cli`` scans for an import of this module). There is no
HTTP registration of administrators.

USAGE::

    export CLINICAL_DSN=postgresql://clinical_app:...@host:5432/clinical
    export CLINICAL_FIRST_ADMIN_PASSWORD=...        # or omit to be prompted
    python -m clinical.provision \\
        --org-name "St Example Hospital" \\
        --admin-email admin@example.org \\
        --operating-context "Initial onboarding, ticket OPS-123"

It connects as ``clinical_app`` (``CLINICAL_DSN``). Since migration 0023 that legacy role is RETIRED TO THIS ONE JOB: it holds INSERT -- and
no SELECT, UPDATE or DELETE -- on exactly ``organisations``, ``users``, ``role_assignments`` and ``audit_log``, so a leaked provisioning
credential can add rows but can read and change no tenant's data. (Requests use ``clinical_web``; this is not that role.) On success it prints the new ``org_id`` -- the value ``login`` needs --
and nothing secret. A second run creates a SECOND organisation with its own
administrator (spec 4.2 multi-organisation tenancy); it cannot address an
existing one, so it is not a way to add an administrator to an organisation
that already has one.

THE ACTOR IS NOT A DATABASE PRINCIPAL. The audit row carries no user, so the
operating context is the only accountability; this CLI appends the operating
system user and host to it so the row names who ran the command.
"""

from __future__ import annotations

import argparse
import getpass
import re
import secrets
import socket
import sys
from typing import List, Optional

from clinical import secret_files

_DSN_ENV = "CLINICAL_DSN"
_PASSWORD_ENV = "CLINICAL_FIRST_ADMIN_PASSWORD"

MIN_PASSWORD_LENGTH = 12  # AUTH-14: the same minimum the service enforces (code points after NFKC; see clinical.password_policy)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ProvisionError(Exception):
    """A refusal with a message that is safe to print (never contains a secret)."""


def validate_password(password: str, *, email: Optional[str] = None, org_name: Optional[str] = None) -> None:
    """
    AUTH-14: the first Administrator's password follows the SAME policy as every other path (`clinical.password_policy`: 12 code points
    after NFKC, local common/compromised-password blocklist, not the e-mail address or the organisation name, up to 1024 bytes; long
    passphrases are stored under the versioned pre-hash). The operator-only rule that it must not begin or end with whitespace is kept
    (a terminal paste artefact is far more likely than an intended space). Fixed texts; the password is never echoed.
    """
    from clinical import password_policy

    if not isinstance(password, str) or password == "":
        raise ProvisionError(password_policy.MESSAGE_EMPTY)
    if len(password.encode("utf-8")) > password_policy.MAX_PASSWORD_BYTES:
        raise ProvisionError(password_policy.MESSAGE_TOO_LONG)
    if password_policy.code_point_count(password) < MIN_PASSWORD_LENGTH:  # unconditional here, as it always was for the CLI
        raise ProvisionError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    if password.strip() != password:
        raise ProvisionError("password must not begin or end with whitespace")
    try:
        password_policy.check_password(password, email=email, org_name=org_name)
    except password_policy.InvalidPasswordError as exc:
        raise ProvisionError(str(exc)) from None


def validate_email(email: str) -> str:
    cleaned = email.strip()
    if not _EMAIL.match(cleaned):
        raise ProvisionError("admin email is not a valid address")
    return cleaned


def read_password(*, interactive: bool) -> str:
    """Environment first, then a no-echo prompt (twice). Never ``argv``."""
    try:
        supplied = secret_files.read(_PASSWORD_ENV)  # BE-015: from the variable, or from the file the entrypoint no longer copies into the environment
    except secret_files.SecretFileError as exc:
        raise ProvisionError(str(exc)) from None
    if supplied:
        return supplied
    if not interactive:
        raise ProvisionError(f"{_PASSWORD_ENV} is not set and there is no terminal to prompt on")
    first = getpass.getpass("First administrator password: ")
    if getpass.getpass("Repeat password: ") != first:
        raise ProvisionError("passwords do not match")
    return first


def operating_context(statement: str) -> str:
    statement = statement.strip()
    if not statement:
        raise ProvisionError("--operating-context must say who is doing this and why")
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 -- no user database entry is not a reason to refuse
        user = "unknown"
    return f"{statement} [os-user={user} host={socket.gethostname()}]"


def provision(
    connection,
    *,
    org_name: str,
    admin_email: str,
    admin_password: str,
    context: str,
    full_name: Optional[str] = None,
    registration_number: Optional[str] = None,
    hospital: Optional[str] = None,
    data_access=None,
    enrolment_code: Optional[str] = None,
):
    """Validate, then call the one audited domain method. Returns the org_id. `enrolment_code` (AUTH-15) is the one-time code
    the first Administrator needs to enrol their second factor; only its hash is stored."""
    if not org_name.strip():
        raise ProvisionError("--org-name must not be blank")
    email = validate_email(admin_email)
    validate_password(admin_password, email=email, org_name=org_name.strip())

    if data_access is None:
        from clinical.data_access import DataAccess

        data_access = DataAccess(connection, tenant_mode="provision")  # DATA-11: INSERT-only role, nothing is bound
    return data_access.provision_organisation(
        name=org_name.strip(),
        admin_email=email,
        admin_password=admin_password,
        operating_context=context,
        full_name=full_name,
        registration_number=registration_number,
        hospital=hospital,
        enrolment_code=enrolment_code,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m clinical.provision",
        description="Create a hospital organisation and its first Administrator (operator-run, audited).",
    )
    parser.add_argument("--org-name", required=True)
    parser.add_argument("--admin-email", required=True)
    parser.add_argument("--operating-context", required=True, help="who is running this and why (audited)")
    parser.add_argument("--full-name")
    parser.add_argument("--registration-number")
    parser.add_argument("--hospital")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    interactive = sys.stdin.isatty()

    try:
        dsn = secret_files.read(_DSN_ENV)  # BE-015: the entrypoint no longer copies the file into the environment
    except secret_files.SecretFileError as exc:
        print(f"clinical.provision: {exc}", file=sys.stderr)
        return 1
    if not dsn:
        print(f"clinical.provision: {_DSN_ENV} is not set.", file=sys.stderr)
        return 1

    try:
        context = operating_context(args.operating_context)
        email = validate_email(args.admin_email)
        password = read_password(interactive=interactive)
        validate_password(password, email=email, org_name=args.org_name.strip())

        if not args.yes:
            if not interactive:
                raise ProvisionError("not a terminal: pass --yes to confirm non-interactively")
            answer = input(f"Create organisation {args.org_name!r} with administrator {email}? [y/N] ")
            if answer.strip().lower() not in {"y", "yes"}:
                print("clinical.provision: cancelled.", file=sys.stderr)
                return 1

        import psycopg

        from clinical import migrate

        with psycopg.connect(dsn, autocommit=False, connect_timeout=10) as connection:
            state = migrate.inspect_state(connection)
            connection.rollback()
            if not state.ok:
                raise ProvisionError(
                    f"database is not at the expected schema version ({state.reason}); run clinical.migrate"
                )
            # AUTH-15: a second factor is mandatory, so the first Administrator needs a one-time enrolment code; it is printed ONCE below
            enrolment_code = secrets.token_urlsafe(18)
            org_id = provision(
                connection,
                enrolment_code=enrolment_code,
                org_name=args.org_name,
                admin_email=email,
                admin_password=password,
                context=context,
                full_name=args.full_name,
                registration_number=args.registration_number,
                hospital=args.hospital,
            )
    except ProvisionError as exc:
        print(f"clinical.provision: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 -- report the type only; a message may echo a value
        print(
            f"clinical.provision: failed ({type(exc).__name__}); see the audit log for the _failed row.",
            file=sys.stderr,
        )
        return 3

    print(f"org_id={org_id}")
    # a one-time SECRET, so it goes to stderr (stdout stays the machine-readable `org_id=...` line that scripts parse)
    print(
        f"enrolment_code={enrolment_code}  (shown once; valid 24 hours; hand it to the administrator out of band)",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
