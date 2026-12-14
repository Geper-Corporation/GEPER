"""
clinical/platform_access.py
───────────────────────────
THE PLATFORM PLANE'S DATA LAYER (hospital onboarding, work package WP2; design docs/review/ONBOARDING_DESIGN.md 2a, 2d, 2e/2f, 7).

WHO THIS IS FOR. A GEPER platform OPERATOR: a person employed by the platform (not by any hospital) who registers hospitals, suspends and
reactivates them and hands each hospital's first administrator an invitation. An operator is NOT a `users` row of any organisation, holds no
tenant role and can reach no tenant clinical data. The identity lives in its own tables (`platform_operators`, `platform_operator_backup_codes`,
`platform_sessions`; migration 0024), is read and written through its own database role (`clinical_platform`) and is served by its own process
(`clinical/platform_app.py`).

THE THREE RULES THIS FILE EXISTS TO KEEP

  1. THE ACTOR IS DERIVED BY THE DATABASE, NEVER SUPPLIED. Every platform request is ONE transaction whose FIRST statement is
     `platform_bind_session(sha256(cookie token))`; that function writes the operator into `clinical_private.operator_binding` keyed by
     (backend pid, transaction id), and every `platform_*` mutator reads the operator from there (`_platform_operator()`), so a call in an
     unbound transaction, or for an operator who is no longer active, raises SQLSTATE 42501 and writes nothing. No method in this module takes an
     operator id from a caller as the ACTOR: the only operator ids that appear as arguments are TARGETS (approve THIS operator, disable THAT one),
     and the acting operator is whoever the bound transaction says. `PlatformSession` is the proof that a transaction is bound; it can only be
     obtained from `operator_transaction`, and every method checks that it is the session of the transaction open right now (a second layer
     over the database's own refusal; both are tested).

  2. A SECRET IS SHOWN ONCE AND STORED AS A HASH. Every token (session cookie, invitation, activation code) is generated HERE from the operating
     system's CSPRNG (>= 256 bits for session and invitation tokens), only its SHA-256 (or, for the human-typed activation code, a bcrypt hash) is
     sent to the database, and the raw value is returned to the authorised operator once, in the return value of the call that created it. It is
     never logged, never audited (the database refuses an audit detail whose key names a secret) and cannot be read back: the platform role has no
     privilege on `token_hash`.

  3. EVERY REFUSAL IS UNIFORM WHERE IT MATTERS. An unauthenticated, unbound, expired, disabled-operator or other-plane request is the same
     `PlatformAuthenticationError`; an unknown operator and a wrong password cost the same bcrypt work (one verification) and give the same answer.
     No database message ever reaches a caller: `PlatformError` carries a code from a FIXED vocabulary.

WHAT AN OPERATOR CAN DO TO A HOSPITAL, AND WHAT NOT. Register it (status `pending`, no staff), edit its operator fields, suspend it (ends every
live staff and patient session of that hospital in the same transaction), reactivate it (D4: a REQUEST by one operator and the act by a DIFFERENT
one), invite its first administrator (the token is returned once to the inviter: the "handover" delivery of decision D2; the residual that the
inviter could activate that account is stated in the design 2d and is detectable in the audit trail) and revoke or resend that invitation. The
platform role has NO privilege on `patients`, `users`, `sessions`, `role_assignments` or any other clinical table, no EXECUTE on any `tenant_*`,
`auth_*`, `bind_tenant*` or `mint_session` function (migration 0024, tested over a real connection).

THE SECOND FACTOR IS MANDATORY AND NOT SWITCHABLE. An operator without a verified authenticator has no session (`platform_mint_session`
refuses). There is no module constant, environment variable or test pin that turns it off.

ADDED SAFEGUARDS BEYOND THE DATABASE'S: acts with a wide blast radius (suspend, reactivate, invite, resend, issue an activation code, approve or
disable an operator, MFA recovery) need a fresh authenticator code in the request (`_step_up`: single use per 30-second step, counted against the
lockout like a wrong login code), so a stolen session cookie alone cannot perform them.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

from clinical import password_policy
from clinical.data_access import (
    BACKUP_CODE_COUNT,
    ENROLMENT_TICKET_MINUTES,
    IDENTITY_VERIFICATION_METHODS,
    LOCKOUT_MINUTES,
    MAX_FAILED_LOGIN_ATTEMPTS,
    BcryptHasher,
    ConfigurationError,
    PasswordHasher,
    PyOtpVerifier,
    SecretCipher,
    TotpVerifier,
    default_secret_cipher,
    generate_totp_secret,
)
from clinical.session_tokens import MalformedToken, encode_token, new_token, parse_token, token_hash

_LOG = logging.getLogger("clinical.platform")

# ─── constants (module-level and NOT readable from the environment or any setting: no switch weakens a control) ──────────────────────

#: Operator session, tighter than staff (24 h / 30 min): the blast radius is every hospital. The database also bounds both (<= 8 h, 1..60 min).
OPERATOR_SESSION_LIFETIME = _dt.timedelta(hours=8)
OPERATOR_SESSION_IDLE_MINUTES = 15
#: How long a freshly issued operator activation code lives (the database allows at most 72 hours).
ACTIVATION_CODE_HOURS = 24
#: Default and maximum lifetime of an initial-administrator invitation (the database refuses more than 14 days).
INVITATION_DEFAULT_HOURS = 72
INVITATION_MAX_HOURS = 14 * 24
#: A recovery request is valid 24 hours (the database enforces it); a reactivation request 72 hours (likewise).
#: GEPER's support team (migration 0054). The database holds the same table (`_platform_role_allows`); a test keeps the two equal.
#:   support_admin   runs the team (propose, approve, disable, recover members; the two-person rule), sets up hospitals (migration 0055: register, edit,
#:                   listing, first-Administrator invitation, suspend, reactivate) and everything a lead may do;
#:   support_lead    assigns any ticket, closes and reopens tickets, takes a hospital's allowed safe fixes, and everything an agent may do;
#:   support_agent   works tickets (reply, status short of closed, pick up a free ticket, read a hospital through its grant, import a file);
#:   support_viewer  reads only.
SUPPORT_ROLES = ("support_admin", "support_lead", "support_agent", "support_viewer")
#: kept as the name the rest of the code and the API models use
OPERATOR_ROLES = SUPPORT_ROLES
PERMISSIONS = ("ticket_read", "ticket_work", "hospital_manage", "ticket_assign", "ticket_close", "support_fix", "staff_manage")
ROLE_PERMISSIONS: Dict[str, frozenset] = {
    "support_admin": frozenset(PERMISSIONS),
    "support_lead": frozenset(PERMISSIONS) - {"staff_manage", "hospital_manage"},
    "support_agent": frozenset({"ticket_read", "ticket_work"}),
    "support_viewer": frozenset({"ticket_read"}),
}


def role_allows(role: Optional[str], permission: str) -> bool:
    """The application's copy of the database's `_platform_role_allows` (migration 0054)."""
    return permission in ROLE_PERMISSIONS.get(role or "", frozenset())
ORGANISATION_STATUSES = ("pending", "active", "suspended")

#: The organisation fields an operator may set at registration / edit afterwards. `name` is editable (not at registration: it is the argument).
PROFILE_FIELDS = (
    "address_line1",
    "address_line2",
    "city",
    "region",
    "postal_code",
    "country",
    "phone",
    "general_email",
    "authorised_contact_name",
    "authorised_contact_email",
    "authorised_contact_phone",
    "external_reference",
    "deployment_label",
    "deployment_notes",
)

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+[.][^@\s]+$")
_UNISSUED_PREFIX = "unissued$"


# ─── errors: a FIXED vocabulary, never a database message ────────────────────────────────────────────────────────────────────────


class PlatformError(Exception):
    """Base of every error this layer raises on purpose. `status` is the HTTP status it maps to, `code` the stable token a client may read."""

    status = 500
    code = "internal_error"

    def __init__(self, code: Optional[str] = None) -> None:
        super().__init__(code or self.code)
        if code:
            self.code = code


class PlatformAuthenticationError(PlatformError):
    """THE one refusal: no / malformed / unknown / expired / ended session, an operator who is disabled or no longer active, a wrong password, an
    unknown operator, a transaction that is not bound. Maps to the same 401 whatever the cause."""

    status = 401
    code = "authentication_failed"


class PlatformSecondFactorEnrolmentRequiredError(PlatformAuthenticationError):
    """Raised only AFTER the password verified (so it tells nothing to anyone who does not hold it): the operator has no authenticator (a recovery
    cleared it) and must finish activation."""

    status = 403
    code = "second_factor_enrolment_required"


class PlatformNotAllowedError(PlatformError):
    status = 403
    code = "forbidden"


class PlatformStepUpError(PlatformNotAllowedError):
    """The fresh authenticator code a sensitive act needs was missing, wrong, replayed or the account is locked. One text for every cause."""

    code = "step_up_failed"


class PlatformNotFoundError(PlatformError):
    status = 404
    code = "not_found"


class PlatformConflictError(PlatformError):
    status = 409
    code = "conflict"


class PlatformInvalidError(PlatformError):
    status = 422
    code = "invalid_request"


class PlatformThrottledError(PlatformError):
    status = 429
    code = "too_many_requests"


class PlatformUnavailableError(PlatformError):
    status = 503
    code = "service_unavailable"


#: The reason tokens the database puts at the start of a message (section 7.1) that a client may be told. Anything else is mapped to the generic
#: code of its status: a message that is not on this list is never echoed.
_REASONS = frozenset(
    {
        "invalid_email",
        "invalid_name",
        "invalid_display_name",
        "invalid_role",
        "invalid_reason",
        "invalid_expiry",
        "invalid_token_hash",
        "invalid_activation_code",
        "invalid_identity_verification",
        "invalid_operating_context",
        "approver_basis_required",
        "approver_basis_not_applicable",
        "field_not_editable",
        "field_patch_invalid",
        "organisation_suspended",
        "organisation_not_active",
        "organisation_not_suspended",
        "organisation_has_administrator",
        "organisation_status_unchanged",
        "invitation_not_open",
        "operator_not_awaiting_approval",
        "operator_not_awaiting_activation",
        "operator_not_active",
        "operator_already_disabled",
        "operator_not_disabled",
        "no_open_recovery_request",
        "user_not_resettable",
        "invitation_already_pending",
        "user_email_in_use",
        "stale_organisation",
        "two_person_rule",
        "reactivation_needs_request",
        "bootstrap_closed",
        # migration 0044: the hospital directory
        "stale_listing",
        "invalid_listing",
        "invalid_logo",
        "listing_incomplete",
        "consent_reference_required",
        "synthetic_organisation",
        # migration 0049: GEPER support tickets
        "invalid_support_status",
        "invalid_support_reply",
        "invalid_assignee",
        "support_ticket_closed",
        "support_status_unchanged",
        "support_assignment_unchanged",
        "support_access_not_granted",
        # migration 0053: safe fixes under a "read and fix" grant
        "support_actions_not_allowed",
        # migration 0054: the four support team roles
        "role_not_permitted",
        "support_action_unchanged",
        "support_action_target_not_allowed",
        # tickets from hospitals without a live link (clinical/support_exchange.py)
        "invalid_support_file",
        "support_file_signature_invalid",
        "support_file_wrong_direction",
        "support_file_unknown_hospital",
        "support_file_conflict",
        "support_exchange_not_set_up",
        "support_ticket_not_imported",
        "support_ticket_not_solved",
        # migration 0057: search, response-time targets and internal notes
        "invalid_support_sla",
        "invalid_support_query",
        "invalid_support_note",
    }
)
#: constraint name -> the reason a 23505 is reported as
_UNIQUE_REASONS = {
    "organisations_platform_name_unique": "organisation_name_in_use",
    "organisations_org_code_unique": "organisation_code_in_use",
    "platform_operators_email_unique": "operator_email_in_use",
    "staff_invitations_one_pending_per_email": "invitation_already_pending",
    "staff_invitations_token_hash_unique": "invitation_already_pending",
    "users_org_lower_email_unique": "user_email_in_use",
}


def _message_reason(message: str) -> Optional[str]:
    token = re.split(r"[:\s]", message.strip(), maxsplit=1)[0] if message else ""
    return token if token in _REASONS else None


def translate_database_error(exc: BaseException) -> PlatformError:
    """The ONE place a psycopg error becomes an application error (the mapping of design 7.7). The database message is read to pick a reason token
    from the fixed vocabulary and is then DROPPED: it is never put into the returned error."""
    sqlstate = getattr(exc, "sqlstate", None) or ""
    diag = getattr(exc, "diag", None)
    message = (getattr(diag, "message_primary", None) or "") if diag is not None else ""
    reason = _message_reason(message)
    if sqlstate == "28000":
        return PlatformAuthenticationError()
    if sqlstate == "42501":
        # not bound / operator no longer active: the bind failed, so it is the generic 401; everything else (not a support admin or a role without the permission, two-person rule,
        # bootstrap closed, reactivation needs a request) is a 403
        if message.startswith(
            (
                "this transaction is not bound",
                "the bound platform operator is not active",
                "this transaction is already bound",
            )
        ):
            return PlatformAuthenticationError()
        return PlatformNotAllowedError(reason or "forbidden")
    if sqlstate == "22023":
        return PlatformInvalidError(reason or "invalid_request")
    if sqlstate == "23514":
        return PlatformInvalidError("invalid_request")
    if sqlstate == "23505":
        constraint = getattr(diag, "constraint_name", None) if diag is not None else None
        return PlatformConflictError(_UNIQUE_REASONS.get(constraint or "", reason or "conflict"))
    if sqlstate == "P0002":
        return PlatformNotFoundError()
    if sqlstate == "55000":
        return PlatformConflictError(reason or "conflict")
    if sqlstate == "40001":
        return PlatformConflictError("stale_organisation")
    if sqlstate == "54000":
        return PlatformThrottledError()
    return PlatformUnavailableError()


# ─── values ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class PlatformSession:
    """PROOF THAT A TRANSACTION IS BOUND TO AN OPERATOR. Obtained only from `PlatformAccess.operator_transaction`. It carries who the DATABASE said
    the operator is (never a caller's claim) and the hash of the session token (so logout can end exactly this session)."""

    operator_id: uuid.UUID
    role: str
    session_id: uuid.UUID
    token_hash: bytes = dataclasses.field(repr=False)


@dataclasses.dataclass(frozen=True)
class IssuedSession:
    """A freshly minted operator session. `token` is the cookie value: returned ONCE, to be set in the cookie and nowhere else."""

    token: str = dataclasses.field(repr=False)
    session_id: uuid.UUID
    operator_id: uuid.UUID


@dataclasses.dataclass(frozen=True)
class OneTimeToken:
    """A secret handed to an authorised operator once (an invitation token or an activation code). `token` is never stored, logged or audited."""

    token: str = dataclasses.field(repr=False)
    expires_at: _dt.datetime
    id: Optional[uuid.UUID] = None


@dataclasses.dataclass(frozen=True)
class ActivationBegin:
    """Step 1 of an operator's activation: the authenticator secret, its provisioning URI and the backup codes, shown ONCE, and a sealed ticket."""

    secret: str = dataclasses.field(repr=False)
    provisioning_uri: str = dataclasses.field(repr=False)
    backup_codes: List[str] = dataclasses.field(repr=False)
    ticket: str = dataclasses.field(repr=False)


def new_invitation_token() -> Tuple[str, bytes]:
    """(the raw invitation token as the text a person is handed, its SHA-256 as the database stores it). The text is `session_tokens.encode_token`
    of 32 CSPRNG bytes (43 URL-safe characters = 256 bits) and the hash is `session_tokens.token_hash` of THOSE BYTES, so the activation endpoint
    that receives the text computes `token_hash(parse_token(text))` and nothing else."""
    raw = new_token()
    return encode_token(raw), token_hash(raw)


def _db_secret(value: Any) -> str:
    """A credential as the bind parameter of a database-side comparison. A text parameter cannot hold NUL (and bcrypt never accepted one): such a value
    can match nothing, so it is replaced by a string no stored hash was made from. A non-string is the same."""
    if not isinstance(value, str) or "\x00" in value:
        return "\ufffd-not-a-credential"
    return value


def _email_key(email: str) -> str:
    return email.strip().lower()


def _valid_email(email: str) -> bool:
    return bool(_EMAIL.match(email)) and len(email) <= 320


def _ip(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


_DUMMY_HASHES: Dict[int, str] = {}


def _dummy_hash_for(hasher: PasswordHasher) -> str:
    """A bcrypt hash of a random value at the SAME cost as the hasher in use, so an unknown operator costs exactly what a wrong password costs.
    Computed once per cost per process (a per-request recomputation would double every login's work)."""
    rounds = int(getattr(hasher, "_rounds", 12))
    cached = _DUMMY_HASHES.get(rounds)
    if cached is None:
        cached = hasher.hash(secrets.token_urlsafe(24))
        _DUMMY_HASHES[rounds] = cached
    return cached


class _Clock:
    def now(self) -> _dt.datetime:
        return _dt.datetime.now(_dt.timezone.utc)


# ─── the SQL (every statement names a platform_* table or function, or reads a column set the platform role was granted) ──────────

_ORG_SELECT = (
    "SELECT o.org_id, o.name, o.org_code, o.status, o.disabled, o.created_at, o.updated_at, o.registration_channel, "
    "o.address_line1, o.address_line2, o.city, o.region, o.postal_code, o.country, o.timezone, o.phone, o.general_email, "
    "o.authorised_contact_name, o.authorised_contact_email, o.authorised_contact_phone, o.external_reference, "
    "o.deployment_label, o.deployment_notes, o.status_changed_at, o.status_reason, o.reactivation_requested_at, o.reactivation_reason, "
    "c.email AS created_by_operator_email, "
    "(SELECT i.status FROM staff_invitations i WHERE i.org_id = o.org_id AND i.purpose = 'initial_administrator' "
    "  ORDER BY i.created_at DESC LIMIT 1) AS initial_administrator_invitation_status, "
    "(SELECT i.expires_at FROM staff_invitations i WHERE i.org_id = o.org_id AND i.purpose = 'initial_administrator' "
    "  ORDER BY i.created_at DESC LIMIT 1) AS initial_administrator_invitation_expires_at "
    "FROM organisations o LEFT JOIN platform_operators c ON c.operator_id = o.created_by_operator "
)

_INVITATION_SELECT = (
    "SELECT i.invitation_id, i.org_id, i.email, i.purpose, i.proposed_roles, i.status, i.created_at, i.expires_at, i.last_sent_at, "
    "i.resend_count, i.accepted_at, i.revoked_at, c.email AS created_by_operator_email "
    "FROM staff_invitations i LEFT JOIN platform_operators c ON c.operator_id = i.created_by_operator "
)

_AUDIT_SELECT = (
    'SELECT a.log_id, a.org_id, a.user_id, a."timestamp", a.actor_role, a.action, a.resource_type, a.resource_id, a.outcome, a.details, '
    "a.ip_address, p.email AS operator_email "
    "FROM audit_log a LEFT JOIN platform_operators p ON p.operator_id = a.user_id "
)

_OPERATOR_SELECT = (
    "SELECT o.operator_id, o.email, o.display_name, o.role, o.status, o.created_at, o.bootstrap_origin, o.created_by, o.approved_by, o.approved_at, "
    "o.disabled_at, o.disabled_reason, (o.totp_enrolled_at IS NOT NULL) AS second_factor_enrolled, o.locked_until, "
    "(o.activation_code_set AND o.activation_code_expires_at > now()) AS activation_code_open "
    "FROM platform_operators o "
)


def _like(text: str) -> str:
    """A LIKE pattern matching `text` anywhere, with the wildcards of the input escaped."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class PlatformAccess:
    """
    One platform request's data access. Built per request around a connection of the `clinical_platform` role (`clinical.tenancy.dsn_for('platform')`),
    which the caller closes. Methods that act for an operator take the `PlatformSession` yielded by `operator_transaction`; the few that
    authenticate (`login`, `activation_begin`, `activation_complete`) and the bootstrap CLI's `bootstrap_create_operator` open their own transaction.
    """

    def __init__(
        self,
        connection: Any,
        *,
        hasher: Optional[PasswordHasher] = None,
        totp: Optional[TotpVerifier] = None,
        cipher: Optional[SecretCipher] = None,
        clock: Optional[Any] = None,
    ) -> None:
        self._conn = connection
        self._hasher: PasswordHasher = hasher if hasher is not None else BcryptHasher()  # cost 12, as for staff
        self._totp: TotpVerifier = totp if totp is not None else PyOtpVerifier()
        self._cipher_value: Optional[SecretCipher] = cipher
        self._clock = clock if clock is not None else _Clock()
        self._active: Optional[PlatformSession] = None  # the session of the transaction that is open RIGHT NOW

    # ── plumbing ────────────────────────────────────────────────────────────────────────────────────────────────────────────────

    def _now(self) -> _dt.datetime:
        value = self._clock.now()
        assert isinstance(value, _dt.datetime)
        return value

    def _cipher(self) -> SecretCipher:
        if self._cipher_value is None:
            cipher = default_secret_cipher()
            if cipher is None:
                raise ConfigurationError("the TOTP key is not configured")
            self._cipher_value = cipher
        return self._cipher_value

    def close(self) -> None:
        """End the request: roll back anything open (a broken connection must not turn the answer into an error) and close the connection."""
        try:
            self._conn.rollback()
        except Exception:  # noqa: BLE001 -- a lost connection cannot be rolled back; closing it is all that is left to do
            pass
        finally:
            self._conn.close()

    def _exec(self, sql: str, params: Optional[Sequence[Any]] = None) -> Any:
        """One statement; a psycopg error becomes a `PlatformError` (the database message is dropped)."""
        import psycopg

        try:
            return self._conn.execute(sql, params)
        except psycopg.Error as exc:
            raise translate_database_error(exc) from None

    def _one(self, sql: str, params: Optional[Sequence[Any]] = None) -> Optional[Tuple[Any, ...]]:
        cursor = self._exec(sql, params)
        row = cursor.fetchone() if cursor.description else None
        return tuple(row) if row is not None else None

    def _value(self, sql: str, params: Optional[Sequence[Any]] = None) -> Any:
        row = self._one(sql, params)
        return row[0] if row else None

    def _dicts(self, sql: str, params: Optional[Sequence[Any]] = None) -> List[Dict[str, Any]]:
        cursor = self._exec(sql, params)
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def _rowcount(self, sql: str, params: Optional[Sequence[Any]] = None) -> int:
        cursor = self._exec(sql, params)
        return int(cursor.rowcount)

    # ── the bound transaction ───────────────────────────────────────────────────────────────────────────────────────────────────

    @contextmanager
    def operator_transaction(self, token_text: Optional[str]) -> Iterator[PlatformSession]:
        """
        ONE PLATFORM REQUEST = ONE TRANSACTION, AND ITS FIRST STATEMENT BINDS IT. Yields the `PlatformSession` the DATABASE derived from the presented
        cookie token; commits when the block ends normally, rolls back (nothing is written) on any exception. A token that is missing, malformed,
        unknown, of the other plane, expired, idle, ended, or whose operator is no longer active is the same `PlatformAuthenticationError`.
        """
        try:
            raw = parse_token(token_text)
        except MalformedToken:
            raise PlatformAuthenticationError() from None
        hashed = token_hash(raw)
        if self._active is not None:
            raise RuntimeError("a platform transaction is already open on this connection")
        self._conn.rollback()  # the bind must be the FIRST statement of a fresh transaction (a pooled connection may carry an old one)
        try:
            row = self._one("SELECT operator_id, role, session_id FROM platform_bind_session(%s)", (hashed,))
            if row is None:
                raise PlatformAuthenticationError()
            session = PlatformSession(operator_id=row[0], role=row[1], session_id=row[2], token_hash=hashed)
            if not self._value("SELECT platform_session_touch(%s)", (hashed,)):
                raise PlatformAuthenticationError()
            self._active = session
            yield session
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise
        finally:
            self._active = None

    def _bound(self, op: PlatformSession) -> PlatformSession:
        """Refuse (before any statement) a session that is not the one of the transaction open now: a forged, stale or foreign `PlatformSession`.
        The database refuses an unbound transaction independently (42501), so this is the second layer, not the only one."""
        if not isinstance(op, PlatformSession) or self._active is None or op is not self._active:
            raise PlatformAuthenticationError()
        return op

    def _nothing_found(self) -> PlatformError:
        """The error for a read that returned no row. Since migration 0024 was amended (WP1b) the platform role's row policies on `organisations`,
        `audit_log` and `staff_invitations` show NOTHING outside a transaction bound to an active operator, so "no row" in an unbound transaction is an
        authentication failure (the one 401), not a missing resource (404): ask the database. In a bound transaction it is an honest not_found."""
        if not self._value("SELECT platform_operator_is_bound()"):
            return PlatformAuthenticationError()
        return PlatformNotFoundError()

    def _admin(self, op: PlatformSession) -> PlatformSession:
        """Application-side support-admin check for READS (the database enforces it for every mutator)."""
        return self._may(op, "staff_manage")

    def require(self, op: PlatformSession, permission: str) -> PlatformSession:
        """For an endpoint that must refuse a role before it touches anything outside the database (the link inbox)."""
        return self._may(op, permission)

    def _may(self, op: PlatformSession, permission: str) -> PlatformSession:
        """Application-side role check (migration 0054). It refuses early with the same 403 the database gives; the database's own gate
        (`_platform_operator_may`) still holds every function that changes something, so this check is never the only one."""
        self._bound(op)
        if not role_allows(op.role, permission):
            raise PlatformNotAllowedError("role_not_permitted")
        return op

    def _commit_then(self, error: PlatformError) -> PlatformError:
        """Persist what was written so far (a failure counter) and hand back the error to raise; the surrounding transaction block rolls back
        nothing further."""
        self._conn.commit()
        return error

    # ── failure accounting and the second factor ────────────────────────────────────────────────────────────────────────────────

    def _bump(self, operator_id: uuid.UUID) -> None:
        # ONB-41 (migration 0025): the counter is written by a definer function; this role holds no UPDATE on the column
        self._exec(
            "SELECT platform_cred_bump_failure(%s, %s, %s)",
            (operator_id, MAX_FAILED_LOGIN_ATTEMPTS, self._now() + _dt.timedelta(minutes=LOCKOUT_MINUTES)),
        )

    def _audit_failure(self, operator_id: Optional[uuid.UUID], reason: str, ip: Optional[str]) -> None:
        self._exec("SELECT platform_audit_login_failure(%s, %s, %s::inet)", (operator_id, reason, _ip(ip)))

    def _refusal(
        self, reason: str, operator_id: Optional[uuid.UUID], ip: Optional[str], *, count: bool = False
    ) -> PlatformAuthenticationError:
        """Record a refused authentication (and, for a wrong credential, count it toward the lockout), COMMIT, and hand back the one generic error."""
        if count and operator_id is not None:
            self._bump(operator_id)
        self._audit_failure(operator_id, reason, ip)
        self._conn.commit()
        return PlatformAuthenticationError()

    def _spend_step(self, operator_id: uuid.UUID, step: int) -> bool:
        """Compare-and-set of the single-use rule (RFC 6238 5.2): the step is accepted only if newer than the last one accepted FOR THIS OPERATOR."""
        return bool(self._value("SELECT platform_cred_spend_totp_step(%s, %s)", (operator_id, step)))

    def _totp_step(self, secret_enc: str, code: Optional[str]) -> Optional[int]:
        """The step an authenticator code belongs to, or None. A missing key RAISES `ConfigurationError` (an operator fault, never counted against an
        operator); a secret that will not decrypt or a verifier that fails is a refusal, never an admission."""
        if not code or not isinstance(code, str):
            return None
        cipher = self._cipher()
        try:
            return self._totp.matching_step(cipher.decrypt(secret_enc), code, self._now())
        except Exception:  # noqa: BLE001
            return None

    def _verify_login_factor(self, operator_id: uuid.UUID, secret_enc: str, code: Optional[str]) -> bool:
        """A current authenticator code (single use) or an unused backup code (single use). Backup codes are all verified (the same work whichever
        matches) so the response time does not say how many are left."""
        step = self._totp_step(secret_enc, code)
        if step is not None:
            return self._spend_step(operator_id, step)
        if not code or not isinstance(code, str):
            return False
        # ONB-41 (migration 0025): the database compares every unused backup code (the same work whichever matches) and consumes the match
        return bool(self._value("SELECT platform_cred_consume_backup_code(%s, %s)", (operator_id, _db_secret(code))))

    def _step_up(self, op: PlatformSession, code: Optional[str]) -> None:
        """A FRESH authenticator code for a sensitive act. Missing / wrong / replayed / account locked -> `PlatformStepUpError` (one text); a wrong
        code is counted toward the lockout and COMMITTED before the error (the surrounding transaction would otherwise discard the count)."""
        self._bound(op)
        secret_enc = self._value("SELECT platform_cred_step_up_secret(%s)", (self._now(),))
        if secret_enc is None:  # not active, not enrolled or locked
            raise PlatformStepUpError()
        step = self._totp_step(secret_enc, code)
        if step is None:
            self._bump(op.operator_id)
            raise self._commit_then(PlatformStepUpError())
        if not self._spend_step(op.operator_id, step):
            raise PlatformStepUpError()

    # ── session minting ─────────────────────────────────────────────────────────────────────────────────────────────────────────

    def _mint(self, operator_id: uuid.UUID, ip: Optional[str], user_agent: Optional[str]) -> IssuedSession:
        """Mark this operator freshly verified (the database refuses to mint without that single-use mark), mint, and return the raw token ONCE."""
        raw = new_token()
        self._exec("SELECT platform_cred_mark_verified(%s)", (operator_id,))
        session_id = self._value(
            "SELECT platform_mint_session(%s, %s, %s, %s, %s::inet, %s)",
            (
                operator_id,
                token_hash(raw),
                OPERATOR_SESSION_LIFETIME,
                OPERATOR_SESSION_IDLE_MINUTES,
                _ip(ip),
                (user_agent or "")[:300] or None,
            ),
        )
        if session_id is None:
            raise PlatformAuthenticationError()
        return IssuedSession(token=encode_token(raw), session_id=session_id, operator_id=operator_id)

    # ── login ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────

    def _refuse_if_parameters_would_be_logged(self) -> None:
        """ONB-41: a candidate secret is a bind parameter of a database function call; refuse BEFORE sending it when the settings in force for this
        connection would write parameters to the server log (clinical/parameter_logging_guard.py). Logs setting NAMES only."""
        from clinical import parameter_logging_guard as _guard

        exposed = _guard.require_safe(self._conn)
        if exposed:
            _LOG.critical(
                "platform credential check refused: the database would log bind parameters (%s). Pin log_parameter_max_length=0 for the platform role "
                "(docs/onboarding/ONB41_PARAMETER_LOGGING_VERIFICATION.md) or set CLINICAL_PLATFORM_ALLOW_PARAMETER_LOGGING=1 for development only.",
                ", ".join(exposed),
            )
            raise PlatformUnavailableError()

    def login(
        self,
        email: str,
        password: str,
        totp_code: Optional[str],
        *,
        ip: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> IssuedSession:
        """
        Password AND a second factor, both verified HERE, then a session minted by the database. Every refusal is `PlatformAuthenticationError`
        (the one generic 401) except the one that follows a correct password and tells the operator to finish enrolment. An unknown address, a
        locked or not-yet-active operator and a wrong password each spend exactly ONE bcrypt verification before answering. Failures are audited
        by the database (`platform_login_failed`) and counted toward the lockout (5 wrong in a row lock the account for 30 minutes), in a transaction
        that is committed BEFORE the refusal is raised.
        """
        self._conn.rollback()
        self._refuse_if_parameters_would_be_logged()
        try:
            # ONB-41 (migration 0025): the database verifies the password (one bcrypt comparison on every path) and hands back facts, never a hash;
            # the ENCRYPTED authenticator secret is released only for a verified password on an active, unlocked operator
            rows = self._dicts(
                "SELECT * FROM platform_cred_password_check(%s, %s, %s)",
                (_email_key(email) if isinstance(email, str) else "", _db_secret(password), self._now()),
            )
            row = rows[0] if rows else None
            if row is None:
                raise self._refusal("invalid_credentials", None, ip)
            operator_id = row["operator_id"]
            locked = row["locked_until"]
            if locked is not None and locked > self._now():
                raise self._refusal("locked", operator_id, ip)
            if not row["has_password"]:
                raise self._refusal("operator_not_active", operator_id, ip)
            if not row["password_ok"]:
                raise self._refusal("invalid_credentials", operator_id, ip, count=True)
            if row["status"] == "disabled":
                raise self._refusal("operator_disabled", operator_id, ip)
            if row["status"] != "active":
                raise self._refusal("operator_not_active", operator_id, ip)
            if not row["second_factor_enrolled"] or row["totp_secret"] is None:
                self._audit_failure(operator_id, "second_factor_enrolment_required", ip)
                self._conn.commit()
                raise PlatformSecondFactorEnrolmentRequiredError()
            try:
                factor_ok = self._verify_login_factor(operator_id, row["totp_secret"], totp_code)
            except ConfigurationError:
                # an operator fault (no usable key): the same generic refusal, and NOT counted against the operator
                _LOG.error("platform login: the second-factor key is not usable")
                self._conn.rollback()
                raise PlatformAuthenticationError() from None
            if not factor_ok:
                raise self._refusal("invalid_second_factor", operator_id, ip, count=True)
            try:
                issued = self._mint(operator_id, ip, user_agent)
            except PlatformThrottledError:
                self._conn.rollback()
                raise
            except PlatformAuthenticationError:
                self._conn.rollback()
                raise self._refusal("operator_not_active", operator_id, ip) from None
            self._conn.commit()
            return issued
        except BaseException:
            self._conn.rollback()
            raise

    # ── operator activation (the code issued by a custodian; also finishes an MFA recovery) ───────────────────────────────────────

    def _activation_candidate(self, email: str, code: str, ip: Optional[str]) -> Dict[str, Any]:
        """Verify the activation code of the operator named by `email`. Every failure is the one generic refusal, counted toward the lockout when
        the code was wrong; an unknown address costs the same one bcrypt verification."""
        # ONB-41 (migration 0025): eligibility (not locked, activatable status, a live code) and the bcrypt comparison are the database's; one
        # comparison on every path. `fingerprint` (SHA-256 of the stored hash) is what the sealed enrolment ticket binds to.
        rows = self._dicts(
            "SELECT * FROM platform_cred_activation_check(%s, %s, %s)",
            (_email_key(email) if isinstance(email, str) else "", _db_secret(code), self._now()),
        )
        row = rows[0] if rows else None
        if row is None:
            raise self._refusal("activation_failed", None, ip)
        if not row["eligible"]:
            raise self._refusal("activation_failed", row["operator_id"], ip)
        if not row["code_ok"]:
            raise self._refusal("activation_failed", row["operator_id"], ip, count=True)
        return row

    def _check_new_password(self, password: str, email: str) -> None:
        try:
            password_policy.check_password(password, email=email)
        except password_policy.InvalidPasswordError:
            raise PlatformInvalidError("password_policy_refused") from None

    def activation_begin(
        self, email: str, activation_code: str, password: str, *, ip: Optional[str] = None
    ) -> ActivationBegin:
        """Step 1: the activation code and the CHOSEN password are checked (password policy of AUTH-14), then the authenticator secret and backup
        codes are generated and returned ONCE with a sealed ticket. NOTHING is written (an abandoned activation leaves the operator as it was)."""
        self._conn.rollback()
        self._refuse_if_parameters_would_be_logged()
        try:
            row = self._activation_candidate(email, activation_code, ip)
            self._check_new_password(password, row["email"])
            cipher = self._cipher()
            secret = generate_totp_secret()
            codes = [secrets.token_hex(5) for _ in range(BACKUP_CODE_COUNT)]
            ticket = cipher.encrypt(
                json.dumps(
                    {
                        "v": 1,
                        "o": str(row["operator_id"]),
                        "s": secret,
                        "b": codes,
                        "c": row["fingerprint"],
                        "x": (self._now() + _dt.timedelta(minutes=ENROLMENT_TICKET_MINUTES)).isoformat(),
                    },
                    separators=(",", ":"),
                )
            )
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise
        uri = f"otpauth://totp/GEPER%20Platform:{quote(row['email'], safe='@')}?secret={secret}&issuer=GEPER%20Platform"
        return ActivationBegin(secret=secret, provisioning_uri=uri, backup_codes=codes, ticket=ticket)

    def activation_complete(
        self,
        email: str,
        activation_code: str,
        password: str,
        ticket: str,
        totp_code: str,
        *,
        ip: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> IssuedSession:
        """Step 2: the code, the password, the ticket AND the FIRST authenticator code. Only then, in one transaction, the password hash, the encrypted
        secret and the hashed backup codes are stored (`platform_operator_activate`, which also consumes the activation code) and a session opens."""
        self._conn.rollback()
        self._refuse_if_parameters_would_be_logged()
        try:
            row = self._activation_candidate(email, activation_code, ip)
            operator_id = row["operator_id"]
            self._check_new_password(password, row["email"])
            cipher = self._cipher()
            try:
                payload = json.loads(cipher.decrypt(ticket if isinstance(ticket, str) else ""))
                secret = payload["s"]
                backup_codes = payload["b"]
                valid = (
                    payload["v"] == 1
                    and payload["o"] == str(operator_id)
                    and payload["c"] == row["fingerprint"]
                    and _dt.datetime.fromisoformat(payload["x"]) > self._now()
                    and isinstance(secret, str)
                    and isinstance(backup_codes, list)
                    and len(backup_codes) == BACKUP_CODE_COUNT
                    and all(isinstance(c, str) for c in backup_codes)
                )
            except Exception:  # noqa: BLE001 -- a ticket that does not decrypt, parse or match is a refusal whatever the reason
                valid = False
            if not valid:
                raise self._refusal("activation_failed", operator_id, ip, count=True)
            step = None
            try:
                step = (
                    self._totp.matching_step(secret, totp_code, self._now())
                    if isinstance(totp_code, str) and totp_code
                    else None
                )
            except Exception:  # noqa: BLE001
                step = None
            if step is None:
                raise self._refusal("activation_failed", operator_id, ip, count=True)
            # the database refuses to activate unless this operator was JUST verified (the activation code and the first authenticator code)
            self._exec("SELECT platform_cred_mark_verified(%s)", (operator_id,))
            self._exec(
                "SELECT platform_operator_activate(%s, %s, %s, %s, %s::text[], %s::inet)",
                (
                    operator_id,
                    self._hasher.hash(password),
                    cipher.encrypt(secret),
                    step,
                    [self._hasher.hash(c) for c in backup_codes],
                    _ip(ip),
                ),
            )
            issued = self._mint(operator_id, ip, user_agent)
            self._conn.commit()
            return issued
        except PlatformAuthenticationError:
            self._conn.rollback()
            raise
        except BaseException:
            self._conn.rollback()
            raise

    # ── the bootstrap CLI's one call (no operator exists yet, so no binding) ─────────────────────────────────────────────────────

    def bootstrap_create_operator(
        self, email: str, display_name: str, operating_context: str
    ) -> Tuple[uuid.UUID, OneTimeToken]:
        """Create one of the first two support admins. Returns (operator id, the activation code, shown ONCE). The database refuses (42501
        `bootstrap_closed`) once two bootstrap operators exist, and audits the act with the operating context."""
        email = _email_key(email)
        if not _valid_email(email):
            raise PlatformInvalidError("invalid_email")
        code = secrets.token_urlsafe(24)
        expires = self._now() + _dt.timedelta(hours=ACTIVATION_CODE_HOURS)
        self._conn.rollback()
        try:
            operator_id = self._value(
                "SELECT platform_bootstrap_create_operator(%s, %s, %s, %s, %s)",
                (email, display_name, self._hasher.hash(code), expires, operating_context),
            )
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise
        return operator_id, OneTimeToken(token=code, expires_at=expires, id=operator_id)

    # ── readiness (no operator) ─────────────────────────────────────────────────────────────────────────────────────────────────

    def ping(self) -> None:
        self._conn.rollback()
        self._exec("SELECT 1").fetchone()
        self._conn.rollback()

    # ── the operator's own account ──────────────────────────────────────────────────────────────────────────────────────────────

    def me(self, op: PlatformSession) -> Dict[str, Any]:
        self._bound(op)
        rows = self._dicts(
            "SELECT operator_id, email, display_name, role FROM platform_operators WHERE operator_id = %s AND status = 'active'",
            (op.operator_id,),
        )
        if not rows:
            raise PlatformAuthenticationError()
        me = rows[0]
        # what this person may do (the console shows or hides its buttons by it; the database still decides every act)
        me["permissions"] = sorted(ROLE_PERMISSIONS.get(me["role"], ()))
        return me

    def end_session(self, op: PlatformSession) -> bool:
        """Logout: end exactly the session this transaction was bound through."""
        self._bound(op)
        return bool(self._value("SELECT platform_session_end(%s)", (op.token_hash,)))

    def change_password(self, op: PlatformSession, current_password: str, new_password: str) -> int:
        """The operator's own new password (AUTH-14 policy). Every OTHER session of theirs ends; this one continues. A wrong current password is
        counted toward the lockout. Returns how many sessions ended."""
        self._bound(op)
        self._refuse_if_parameters_would_be_logged()
        row = self._one("SELECT email FROM platform_operators WHERE operator_id = %s", (op.operator_id,))
        if row is None:
            raise PlatformAuthenticationError()
        if not self._value("SELECT platform_cred_current_password_ok(%s)", (_db_secret(current_password),)):
            self._bump(op.operator_id)
            raise self._commit_then(PlatformNotAllowedError("invalid_current_password"))
        self._check_new_password(new_password, row[0])
        if new_password == current_password:
            raise PlatformInvalidError("password_unchanged")
        ended = self._value(
            "SELECT platform_operator_change_password(%s, %s)", (self._hasher.hash(new_password), op.session_id)
        )
        return int(ended or 0)

    # ── team members (support admin; two-person rule enforced by the database) ──────────────────────────────────────────────────────

    def list_operators(self, op: PlatformSession) -> List[Dict[str, Any]]:
        self._admin(op)
        return self._dicts(_OPERATOR_SELECT + "ORDER BY o.created_at, o.operator_id")

    def propose_operator(
        self, op: PlatformSession, email: str, display_name: str, role: str, totp_code: Optional[str]
    ) -> uuid.UUID:
        """PROPOSE an operator. NO activation code is returned or known to anyone: a placeholder that cannot verify is stored, and a code is issued
        (`issue_activation_code`) only AFTER a different support admin approved, so the proposer alone can never activate the account."""
        self._admin(op)
        self._step_up(op, totp_code)
        email = _email_key(email)
        if not _valid_email(email):
            raise PlatformInvalidError("invalid_email")
        if role not in OPERATOR_ROLES:
            raise PlatformInvalidError("invalid_role")
        placeholder = _UNISSUED_PREFIX + hashlib.sha256(secrets.token_bytes(32)).hexdigest()
        expires = self._now() + _dt.timedelta(hours=ACTIVATION_CODE_HOURS)
        operator_id: uuid.UUID = self._value(
            "SELECT platform_operator_propose(%s, %s, %s, %s, %s)", (email, display_name, role, placeholder, expires)
        )
        return operator_id

    def approve_operator(self, op: PlatformSession, operator_id: uuid.UUID, totp_code: Optional[str]) -> None:
        self._admin(op)
        self._step_up(op, totp_code)
        self._exec("SELECT platform_operator_approve(%s)", (operator_id,))

    def issue_activation_code(
        self, op: PlatformSession, operator_id: uuid.UUID, totp_code: Optional[str]
    ) -> OneTimeToken:
        """A new activation code for an approved (or bootstrap) operator who has not activated. Returned ONCE to the issuing support admin.

        ONB-55 (application rule; migration 0024 is frozen): the support admin who PROPOSED an operator cannot be the one who issues, and so
        holds, that operator's activation code (`two_person_rule`, 403, after the fresh second factor): proposing, approving and receiving the
        code are then at least two different people even when the approver is absent and a third support admin issues. A bootstrap operator has
        no proposer (`created_by` IS NULL) and is unaffected. The refusal changes nothing; it is NOT an audit row (the database offers no function
        that writes a denial of this kind, and `platform_audit_login_failure` takes only login reasons), but the audit trail already allows the
        after-the-fact check: the `platform_operator_approved` row names `proposed_by`, and `platform_operator_activation_reissued` names the issuer."""
        self._admin(op)
        self._step_up(op, totp_code)
        proposer = self._value(
            "SELECT created_by FROM platform_operators WHERE operator_id = %s AND status = 'pending_activation'", (operator_id,)
        )
        if proposer is not None and proposer == op.operator_id:
            raise PlatformNotAllowedError("two_person_rule")
        code = secrets.token_urlsafe(24)
        expires = self._now() + _dt.timedelta(hours=ACTIVATION_CODE_HOURS)
        self._exec(
            "SELECT platform_operator_issue_activation(%s, %s, %s)", (operator_id, self._hasher.hash(code), expires)
        )
        return OneTimeToken(token=code, expires_at=expires, id=operator_id)

    def set_operator_disabled(
        self, op: PlatformSession, operator_id: uuid.UUID, disabled: bool, reason: str, totp_code: Optional[str]
    ) -> int:
        """Disable (ends the operator's sessions) or re-enable another operator. Returns the sessions ended."""
        self._admin(op)
        self._step_up(op, totp_code)
        return int(
            self._value("SELECT platform_operator_set_disabled(%s, %s, %s)", (operator_id, disabled, reason)) or 0
        )

    @staticmethod
    def _identity_args(method: str, reference: str, verified_by: str) -> Tuple[str, str, str]:
        if method not in IDENTITY_VERIFICATION_METHODS:
            raise PlatformInvalidError("invalid_identity_verification")
        return method, reference, verified_by

    def request_mfa_recovery(
        self,
        op: PlatformSession,
        operator_id: uuid.UUID,
        method: str,
        reference: str,
        verified_by: str,
        totp_code: Optional[str],
    ) -> None:
        """D-09 custodian 1 (operator second-factor recovery): attests HOW the identity of the person was verified."""
        self._admin(op)
        self._step_up(op, totp_code)
        self._exec(
            "SELECT platform_operator_recovery_request(%s, %s, %s, %s)",
            (operator_id, *self._identity_args(method, reference, verified_by)),
        )

    def approve_mfa_recovery(
        self,
        op: PlatformSession,
        operator_id: uuid.UUID,
        method: str,
        reference: str,
        verified_by: str,
        totp_code: Optional[str],
    ) -> OneTimeToken:
        """D-09 custodian 2 (a DIFFERENT support admin): clears the factor, ends the operator's sessions, issues a one-time activation code
        (returned ONCE) with which the operator enrols a new authenticator."""
        self._admin(op)
        self._step_up(op, totp_code)
        code = secrets.token_urlsafe(24)
        expires = self._now() + _dt.timedelta(hours=ACTIVATION_CODE_HOURS)
        self._exec(
            "SELECT platform_operator_recovery_approve(%s, %s, %s, %s, %s, %s)",
            (operator_id, *self._identity_args(method, reference, verified_by), self._hasher.hash(code), expires),
        )
        return OneTimeToken(token=code, expires_at=expires, id=operator_id)

    # ── organisations ───────────────────────────────────────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _profile_json(profile: Mapping[str, Optional[str]]) -> Any:
        from psycopg.types.json import Jsonb

        return Jsonb(dict(profile))

    def register_organisation(
        self, op: PlatformSession, name: str, org_code: Optional[str], profile: Mapping[str, Optional[str]]
    ) -> Dict[str, Any]:
        """REGISTER A HOSPITAL: status `pending`, `registration_channel = platform_operator`, `created_by_operator` = the bound operator (derived by
        the database). No staff, no administrator. Duplicate name or code -> 409 (`organisation_name_in_use` / `organisation_code_in_use`)."""
        self._may(op, "hospital_manage")
        org_id = self._value(
            "SELECT platform_register_organisation(%s, %s, %s)", (name, org_code, self._profile_json(profile))
        )
        return self.get_organisation(op, org_id)

    def update_organisation(
        self,
        op: PlatformSession,
        org_id: uuid.UUID,
        patch: Mapping[str, Optional[str]],
        expected_updated_at: _dt.datetime,
    ) -> Dict[str, Any]:
        """Edit operator-editable fields with optimistic concurrency (`expected_updated_at` must equal the row's: else 409 `stale_organisation`)."""
        self._may(op, "hospital_manage")
        self._exec(
            "SELECT platform_update_organisation(%s, %s, %s)", (org_id, self._profile_json(patch), expected_updated_at)
        )
        return self.get_organisation(op, org_id)

    def set_organisation_timezone(self, op: PlatformSession, org_id: uuid.UUID, timezone: Optional[str]) -> Dict[str, Any]:
        """Set (or, with None, clear) an organisation's IANA timezone, the zone whose local date the date-of-birth "not in the future" check uses once
        `CLINICAL_DOB_USE_ORG_TIMEZONE` is on. Operator-only and audited (`organisation_timezone_set`). An unknown zone name is `field_patch_invalid`."""
        from clinical.data_access import valid_timezone_name

        self._may(op, "hospital_manage")
        if timezone is not None and not valid_timezone_name(timezone.strip() if isinstance(timezone, str) else timezone):
            raise PlatformInvalidError("field_patch_invalid")
        self._exec("SELECT platform_set_organisation_timezone(%s, %s)", (org_id, timezone))
        return self.get_organisation(op, org_id)

    def get_organisation(self, op: PlatformSession, org_id: uuid.UUID) -> Dict[str, Any]:
        self._bound(op)
        rows = self._dicts(_ORG_SELECT + "WHERE o.org_id = %s", (org_id,))
        if not rows:
            raise self._nothing_found()
        return rows[0]

    def list_organisations(
        self,
        op: PlatformSession,
        *,
        q: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        self._bound(op)
        if status is not None and status not in ORGANISATION_STATUSES:
            raise PlatformInvalidError("invalid_status")
        pattern = _like(q) if q else None
        return self._dicts(
            _ORG_SELECT
            + "WHERE (%s::text IS NULL OR o.status = %s::text) "
            + "AND (%s::text IS NULL OR o.name ILIKE %s::text OR o.org_code ILIKE %s::text) "
            + "ORDER BY o.created_at DESC, o.org_id LIMIT %s OFFSET %s",
            (status, status, pattern, pattern, pattern, max(1, min(limit, 200)), max(0, offset)),
        )


    # ── the hospital directory (migration 0044). Every call is a definer function that requires the bound operator and writes the audit row ──

    def get_listing(self, op: PlatformSession, org_id: uuid.UUID) -> Dict[str, Any]:
        self._bound(op)
        return self._value("SELECT platform_directory_get(%s)", (org_id,))

    def save_listing(
        self,
        op: PlatformSession,
        org_id: uuid.UUID,
        fields: Mapping[str, Any],
        expected_updated_at: Optional[_dt.datetime],
    ) -> Dict[str, Any]:
        """Create or replace the DRAFT (`expected_updated_at` is None only for a new listing)."""
        self._may(op, "hospital_manage")
        return self._value(
            "SELECT platform_directory_save(%s, %s, %s)", (org_id, self._profile_json(fields), expected_updated_at)
        )

    def set_listing_logo(
        self, op: PlatformSession, org_id: uuid.UUID, logo: Optional[bytes], expected_updated_at: _dt.datetime
    ) -> Dict[str, Any]:
        self._may(op, "hospital_manage")
        return self._value("SELECT platform_directory_set_logo(%s, %s::bytea, %s)", (org_id, logo, expected_updated_at))

    def publish_listing(
        self, op: PlatformSession, org_id: uuid.UUID, consent_reference: str, expected_updated_at: _dt.datetime
    ) -> Dict[str, Any]:
        self._may(op, "hospital_manage")
        return self._value(
            "SELECT platform_directory_publish(%s, %s, %s)", (org_id, consent_reference, expected_updated_at)
        )

    def withdraw_listing(self, op: PlatformSession, org_id: uuid.UUID, reason: str) -> Dict[str, Any]:
        self._may(op, "hospital_manage")
        return self._value("SELECT platform_directory_withdraw(%s, %s)", (org_id, reason))

    # ── GEPER support tickets (migration 0049). Any ACTIVE operator works them; every call but the assignee list is a definer function that
    # requires the bound operator, touches only the support tables and writes its own audit row (no ticket text in it) ──────────────────

    def list_support_tickets(
        self,
        op: PlatformSession,
        status: Optional[str] = None,
        org_id: Optional[uuid.UUID] = None,
        assignee_id: Optional[uuid.UUID] = None,
        unassigned: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """Tickets of EVERY hospital, most recently changed first (a list read: no audit row; opening one writes one)."""
        self._may(op, "ticket_read")
        return self._value(
            "SELECT platform_support_list(%s, %s, %s, %s, %s, %s)", (status, org_id, assignee_id, bool(unassigned), limit, offset)
        ) or []

    def search_support_tickets(
        self,
        op: PlatformSession,
        status: Optional[str] = None,
        org_id: Optional[uuid.UUID] = None,
        assignee_id: Optional[uuid.UUID] = None,
        unassigned: bool = False,
        query: Optional[str] = None,
        sla: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """The queue (migration 0057): `list_support_tickets` plus a text query (subject, description, replies, internal notes, hospital,
        reference), a response-time filter (overdue | due_soon | at_risk) and each ticket's response-time state (`sla`), measured against
        the application's targets (clinical/support_tickets.py `sla_targets`). A list read: no audit row."""
        from clinical import support_tickets as st

        self._may(op, "ticket_read")
        return self._value(
            "SELECT platform_support_search(%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)",
            (status, org_id, assignee_id, bool(unassigned), query, sla, json.dumps(st.sla_targets()), limit, offset),
        ) or []

    def support_metrics(self, op: PlatformSession, days: int = 30) -> Dict[str, Any]:
        """Counts and medians of the support desk over the last `days` days and right now (migration 0057). Aggregates only."""
        from clinical import support_tickets as st

        self._may(op, "ticket_read")
        targets = st.sla_targets()
        result = self._value("SELECT platform_support_metrics(%s, %s::jsonb)", (days, json.dumps(targets))) or {}
        return {**result, "targets": targets}

    def support_notes(self, op: PlatformSession, ticket_id: uuid.UUID) -> List[Dict[str, Any]]:
        """GEPER's internal notes on a ticket (migration 0057). Never shown to the hospital, emailed, or put in a reply file."""
        self._may(op, "ticket_read")
        return self._value("SELECT platform_support_notes(%s)", (ticket_id,)) or []

    def add_support_note(self, op: PlatformSession, ticket_id: uuid.UUID, body: str) -> List[Dict[str, Any]]:
        """Add an internal note (a support agent, lead or admin). Audited with the ticket, never the text. Returns the ticket's notes."""
        self._may(op, "ticket_work")
        return self._value("SELECT platform_support_note_add(%s, %s)", (ticket_id, body)) or []

    def get_support_ticket(self, op: PlatformSession, ticket_id: uuid.UUID) -> Dict[str, Any]:
        self._may(op, "ticket_read")
        return self._value("SELECT platform_support_get(%s)", (ticket_id,))

    def get_support_attachment(self, op: PlatformSession, ticket_id: uuid.UUID) -> Dict[str, Any]:
        self._may(op, "ticket_read")
        row = self._one("SELECT file_name, content_type, content FROM platform_support_attachment(%s)", (ticket_id,))
        if row is None:
            raise PlatformNotFoundError()
        return {"file_name": row[0], "content_type": row[1], "content": bytes(row[2])}

    def assign_support_ticket(self, op: PlatformSession, ticket_id: uuid.UUID, assignee_id: Optional[uuid.UUID]) -> Dict[str, Any]:
        self._may(op, "ticket_work")
        return self._value("SELECT platform_support_assign(%s, %s)", (ticket_id, assignee_id))

    def reply_support_ticket(self, op: PlatformSession, ticket_id: uuid.UUID, body: str) -> Dict[str, Any]:
        self._may(op, "ticket_work")
        return self._value("SELECT platform_support_reply(%s, %s)", (ticket_id, body))

    def set_support_status(self, op: PlatformSession, ticket_id: uuid.UUID, status: str) -> Dict[str, Any]:
        self._may(op, "ticket_work")
        return self._value("SELECT platform_support_set_status(%s, %s)", (ticket_id, status))

    # ── support access (migration 0049): READ ONLY, and only while the hospital's Administrator has allowed it on this ticket. Without a
    # live grant each call is `support_access_not_granted` (403). None of them can reach patient records, reports or samples, and each
    # writes a row to THAT hospital's audit trail with the ticket, the grant and the operator ─────────────────────────────────────────

    def support_access_settings(self, op: PlatformSession, ticket_id: uuid.UUID) -> Dict[str, Any]:
        self._may(op, "ticket_work")
        return self._value("SELECT platform_support_access_settings(%s)", (ticket_id,))

    def support_access_users(self, op: PlatformSession, ticket_id: uuid.UUID) -> List[Dict[str, Any]]:
        self._may(op, "ticket_work")
        return self._value("SELECT platform_support_access_users(%s)", (ticket_id,)) or []

    def support_access_errors(self, op: PlatformSession, ticket_id: uuid.UUID, days: int = 7, limit: int = 100) -> List[Dict[str, Any]]:
        self._may(op, "ticket_work")
        return self._value("SELECT platform_support_access_errors(%s, %s, %s)", (ticket_id, days, limit)) or []

    # ── safe fixes (migration 0053): only while the hospital's live grant on THIS ticket allows them ("read and fix"), each with a FRESH
    # authenticator code (`_step_up`), each in that hospital's audit trail and on the ticket. Never patient records, reports, samples or sign-off;
    # never a password: a sign-in reset sends the person their own link (clinical/support_actions.py) and the operator never sees it ───────────

    def support_action_unlock(
        self, op: PlatformSession, ticket_id: uuid.UUID, user_id: uuid.UUID, totp_code: Optional[str]
    ) -> Dict[str, Any]:
        self._may(op, "support_fix")
        self._step_up(op, totp_code)
        return self._value("SELECT platform_support_action_unlock(%s, %s)", (ticket_id, user_id))

    def support_action_reset_sign_in(
        self, op: PlatformSession, ticket_id: uuid.UUID, user_id: uuid.UUID, totp_code: Optional[str]
    ) -> Tuple[Dict[str, Any], str]:
        """(the answer, the raw link token). The token goes ONLY into the email to the person (the caller sends it after the commit); it is
        never answered to the operator, logged or audited, and the database keeps its SHA-256 only."""
        from clinical import support_actions

        self._may(op, "support_fix")
        if not support_actions.can_send_reset():
            raise PlatformConflictError(support_actions.NEEDS_MAIL)
        self._step_up(op, totp_code)
        raw, digest = new_invitation_token()
        result = self._value("SELECT platform_support_action_reset_sign_in(%s, %s, %s)", (ticket_id, user_id, digest))
        return result, raw

    def support_action_set_setting(
        self, op: PlatformSession, ticket_id: uuid.UUID, setting: str, value: Optional[str], totp_code: Optional[str]
    ) -> Dict[str, Any]:
        self._may(op, "support_fix")
        self._step_up(op, totp_code)
        return self._value("SELECT platform_support_action_set_setting(%s, %s, %s)", (ticket_id, setting, value))

    # ── tickets from hospitals on their own servers (clinical/support_exchange.py): the operator imports the hospital's signed file, and
    # downloads GEPER's signed reply file for it. The signature is checked HERE, with that hospital's key derived from the master key
    # (the database cannot hold the key); `platform_support_import` then writes, as the bound operator, with its own audit row ──────────

    def import_support_ticket(self, op: PlatformSession, file: Any) -> Dict[str, Any]:
        from clinical import support_exchange as sx

        self._may(op, "ticket_work")
        try:
            data = sx.parse(file)
            sx.verify(data, sx.geper_key_for(data["org_id"]), sx.TO_GEPER)
            ticket, messages = sx.import_rows(data)
        except sx.SupportExchangeError as exc:
            if exc.code == sx.NOT_SET_UP:
                raise PlatformConflictError(exc.code) from None
            raise PlatformInvalidError(exc.code if exc.code != sx.WRONG_HOSPITAL else sx.BAD_SIGNATURE) from None
        return self._value(
            "SELECT platform_support_import(%s::jsonb, %s::jsonb)", (json.dumps(ticket), json.dumps(messages))
        )

    def support_reply_file(self, op: PlatformSession, ticket_id: uuid.UUID) -> Dict[str, Any]:
        """GEPER's signed answer on an imported ticket (an audited read of the ticket). Refused on a ticket raised on GEPER's servers."""
        from clinical import support_exchange as sx

        self._may(op, "ticket_work")
        view = self.get_support_ticket(op, ticket_id)
        if not view.get("imported_at"):
            raise PlatformConflictError("support_ticket_not_imported")
        key = sx.geper_key_for(view["org_id"])
        if key is None:
            raise PlatformConflictError(sx.NOT_SET_UP)
        return sx.reply_file(view, key)

    def support_help_note_draft(self, op: PlatformSession, ticket_id: uuid.UUID) -> str:
        """A draft help note for Soma from a resolved or closed ticket (an audited read of the ticket)."""
        from clinical import support_tickets as st

        self._may(op, "ticket_work")
        view = self.get_support_ticket(op, ticket_id)
        if view.get("status") not in st.SOLVED:
            raise PlatformConflictError("support_ticket_not_solved")
        return st.help_note_draft(view)

    def list_support_assignees(self, op: PlatformSession) -> List[Dict[str, Any]]:
        """The ACTIVE team members a ticket can be assigned to: those who work tickets (id, display name and role; never a viewer)."""
        self._may(op, "ticket_read")
        return self._dicts(
            "SELECT o.operator_id, o.display_name, o.role FROM platform_operators o WHERE o.status = 'active' "
            "AND o.role = ANY(%s) ORDER BY o.display_name, o.operator_id",
            ([r for r in SUPPORT_ROLES if role_allows(r, "ticket_work")],),
        )

    def suspend_organisation(
        self, op: PlatformSession, org_id: uuid.UUID, reason: str, totp_code: Optional[str]
    ) -> int:
        """Suspend: every live staff and patient session of the hospital ends in the same transaction. Returns how many."""
        self._may(op, "hospital_manage")
        self._step_up(op, totp_code)
        return int(self._value("SELECT platform_set_organisation_status(%s, 'suspended', %s)", (org_id, reason)) or 0)

    def request_reactivation(
        self, op: PlatformSession, org_id: uuid.UUID, reason: str, totp_code: Optional[str]
    ) -> None:
        """D4, step 1: ONE operator records the request. The act is another operator's."""
        self._may(op, "hospital_manage")
        self._step_up(op, totp_code)
        self._exec("SELECT platform_organisation_request_reactivation(%s, %s)", (org_id, reason))

    def reactivate_organisation(
        self, op: PlatformSession, org_id: uuid.UUID, reason: str, totp_code: Optional[str]
    ) -> Dict[str, Any]:
        """D4, step 2: a DIFFERENT operator than the requester, within 72 hours of the request (the database enforces both)."""
        self._may(op, "hospital_manage")
        self._step_up(op, totp_code)
        self._exec("SELECT platform_set_organisation_status(%s, 'active', %s)", (org_id, reason))
        return self.get_organisation(op, org_id)

    # ── initial-administrator invitations ───────────────────────────────────────────────────────────────────────────────────────

    def _invitation_expiry(self, hours: Optional[int]) -> _dt.datetime:
        h = INVITATION_DEFAULT_HOURS if hours is None else hours
        if not 1 <= h <= INVITATION_MAX_HOURS:
            raise PlatformInvalidError("invalid_expiry")
        return self._now() + _dt.timedelta(hours=h)

    def invite_initial_administrator(
        self,
        op: PlatformSession,
        org_id: uuid.UUID,
        email: str,
        expires_in_hours: Optional[int],
        totp_code: Optional[str],
    ) -> OneTimeToken:
        """Invite the hospital's first administrator. The raw token is generated here, only its SHA-256 goes to the database, and the token is
        returned ONCE (handover delivery, decision D2). It is not stored, logged or audited and cannot be read back."""
        self._may(op, "hospital_manage")
        self._step_up(op, totp_code)
        email = email.strip()
        if not _valid_email(email):
            raise PlatformInvalidError("invalid_email")
        expires = self._invitation_expiry(expires_in_hours)
        text, hashed = new_invitation_token()
        invitation_id = self._value(
            "SELECT platform_invite_initial_administrator(%s, %s, %s, %s)", (org_id, email, hashed, expires)
        )
        return OneTimeToken(token=text, expires_at=expires, id=invitation_id)

    def list_invitations(self, op: PlatformSession, org_id: uuid.UUID) -> List[Dict[str, Any]]:
        """Initial-administrator invitations of one hospital: state only (never a token or a hash: the platform role has no privilege on them)."""
        self._bound(op)
        self.get_organisation(op, org_id)
        rows = self._dicts(
            _INVITATION_SELECT
            + "WHERE i.org_id = %s AND i.purpose = 'initial_administrator' ORDER BY i.created_at DESC",
            (org_id,),
        )
        now = self._now()
        for row in rows:
            row["state"] = "expired" if row["status"] == "pending" and row["expires_at"] <= now else row["status"]
        return rows

    def _invitation_of(self, op: PlatformSession, org_id: uuid.UUID, invitation_id: uuid.UUID) -> None:
        rows = self._dicts(
            _INVITATION_SELECT + "WHERE i.org_id = %s AND i.invitation_id = %s AND i.purpose = 'initial_administrator'",
            (org_id, invitation_id),
        )
        if not rows:
            raise self._nothing_found()

    def revoke_invitation(self, op: PlatformSession, org_id: uuid.UUID, invitation_id: uuid.UUID) -> None:
        """Revoke a PENDING invitation: its token stops working. An invitation that is not pending (accepted, revoked or expired) is 409
        `invitation_not_open`."""
        self._may(op, "hospital_manage")
        self._invitation_of(op, org_id, invitation_id)
        if not self._value("SELECT platform_revoke_invitation(%s)", (invitation_id,)):
            raise PlatformConflictError("invitation_not_open")

    def resend_invitation(
        self,
        op: PlatformSession,
        org_id: uuid.UUID,
        invitation_id: uuid.UUID,
        expires_in_hours: Optional[int],
        totp_code: Optional[str],
    ) -> OneTimeToken:
        """Resend = ROTATE: a new token replaces the old (the old one dies), returned ONCE."""
        self._may(op, "hospital_manage")
        self._step_up(op, totp_code)
        self._invitation_of(op, org_id, invitation_id)
        expires = self._invitation_expiry(expires_in_hours)
        text, hashed = new_invitation_token()
        new_expiry = self._value("SELECT platform_rotate_invitation(%s, %s, %s)", (invitation_id, hashed, expires))
        return OneTimeToken(token=text, expires_at=new_expiry or expires, id=invitation_id)

    # ── audit ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────

    def read_audit(
        self,
        op: PlatformSession,
        *,
        action: Optional[str] = None,
        org_id: Optional[uuid.UUID] = None,
        before_log_id: Optional[int] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Operator-origin audit rows (`actor_role` PlatformOperator / PlatformBootstrap; the database's row policy admits nothing else), newest first."""
        self._bound(op)
        rows = self._dicts(
            _AUDIT_SELECT
            + "WHERE (%s::text IS NULL OR a.action = %s::text) AND (%s::uuid IS NULL OR a.org_id = %s::uuid) "
            + "AND (%s::bigint IS NULL OR a.log_id < %s::bigint) ORDER BY a.log_id DESC LIMIT %s",
            (action, action, org_id, org_id, before_log_id, before_log_id, max(1, min(limit, 500))),
        )
        for row in rows:
            if row.get("ip_address") is not None:
                row["ip_address"] = str(row["ip_address"])
            if isinstance(row.get("details"), str):
                row["details"] = json.loads(row["details"])
        return rows

    def read_initial_admin_acceptances(
        self, op: PlatformSession, *, org_id: Optional[uuid.UUID] = None, before_log_id: Optional[int] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        """ONB-51: acceptances of INITIAL-ADMINISTRATOR invitations only, columns (log_id, org_id, timestamp, invitation_id, outcome). The accepter's
        `user_id` and `ip_address` are deliberately not returned by the database function (data minimisation)."""
        self._bound(op)
        return self._dicts(
            'SELECT log_id, org_id, "timestamp", invitation_id, outcome FROM platform_initial_admin_acceptances(%s::uuid, %s::bigint, %s::integer)',
            (org_id, before_log_id, max(1, min(limit, 500))),
        )

    # ── readiness of the schema (the platform's own view) ───────────────────────────────────────────────────────────────────────

    def schema_state(self) -> Any:
        """The migration verdict as the platform role sees it (`schema_migrations` is readable by it for exactly this)."""
        from clinical import migrate

        self._conn.rollback()
        try:
            return migrate.inspect_state(self._conn)
        finally:
            self._conn.rollback()
