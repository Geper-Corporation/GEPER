"""
clinical/platform_endpoints.py
──────────────────────────────
THE PLATFORM PLANE'S HTTP SURFACE (hospital onboarding, work package WP2; design docs/review/ONBOARDING_DESIGN.md 2g, 7.7). Served ONLY by
`clinical/platform_app.py`; no tenant route lives here and the tenant app mounts nothing from this module (census-tested both ways).

WHAT AN OPERATOR REQUEST IS. Cookie `__Host-platform_session` -> ONE database transaction on the `clinical_platform` connection whose first
statement is `platform_bind_session` (see `PlatformAccess.operator_transaction`) -> the act -> commit, all BEFORE the response is built, so a client
never sees a success that is not committed. The actor is whoever the database bound: there is NO field in any request body that names an operator
or an actor (every body forbids unknown fields, and a census test reads the models), and no path parameter is an actor.

ONE REFUSAL. A missing, malformed, unknown, expired, ended, other-plane (a tenant cookie or token) or disabled-operator credential, a transaction
that could not be bound and a database that cannot be reached for a caller who has not yet authenticated are ALL `401 {"detail": "Authentication
failed."}` (the tenant app's own refusal object, `clinical.endpoints._anonymous_refusal`). Role and step-up refusals are 403, an id that does not
exist 404, duplicates and wrong states 409, invalid input 422 (always a code from a fixed vocabulary, never a database message), throttling 429.

THE COOKIE. `__Host-platform_session`: `Secure`, `HttpOnly`, `SameSite=Strict`, `Path=/`, no `Domain` (the `__Host-` prefix makes a browser refuse
any other shape), set and cleared by the SAME helpers as the tenant cookies (`auth_endpoints._set_session_cookie`, `endpoints._clear_session_cookie`:
one cookie policy in the repository). It is valid for at most 8 hours and 15 idle minutes, enforced by the database. The credential is accepted
ONLY from this cookie (no `Authorization` header and no query string): a tenant bearer token or cookie is never read here.

CSRF. Like the tenant app the protection is `SameSite=Strict` plus the `__Host-` prefix; in addition (the tenant app has no origin ruling, this
plane does) every state-changing request that carries an `Origin` header must carry the SAME HOST the request was sent to (or an entry of
`CLINICAL_PLATFORM_ALLOWED_ORIGINS`, an allow-list that can only ADD an origin), and a browser's `Sec-Fetch-Site: cross-site|same-site` is refused. It is a
route dependency, not middleware (the service adds none: AUTH-11).
"""

from __future__ import annotations

import base64
import datetime as _dt
import logging
import os
import re
import uuid
from contextlib import contextmanager
from typing import Annotated, Any, Dict, Iterator, List, Literal, Optional, Tuple, Union
from urllib.parse import urlsplit

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from clinical import support_mail, support_soma, tenancy
from clinical import shared_throttle as _shared_throttle
from clinical.auth_endpoints import _client_ip, _InProcessLoginThrottle, _int_env, _set_session_cookie, _throttle_source
from clinical.data_access import ConfigurationError
from clinical.endpoints import (
    _anonymous_refusal,
    _busy_refusal,
    _clear_session_cookie,
    _ConnectionGate,
    _positive_int_env,
)
from clinical.route_classes import NoEchoRoute
from clinical.platform_access import (
    PlatformAccess,
    PlatformError,
    PlatformSession,
)

_LOG = logging.getLogger("clinical.platform")

#: The operator session cookie. `__Host-` makes a conforming browser refuse it unless `Secure`, `Path=/` and with no `Domain`.
PLATFORM_COOKIE = "__Host-platform_session"
PLATFORM_COOKIE_PATH = "/"
#: The one environment variable that can ADD an allowed origin (never remove a check): a comma-separated list of exact origins.
ALLOWED_ORIGINS_ENV = "CLINICAL_PLATFORM_ALLOWED_ORIGINS"
_CONNECTIONS_ENV = "CLINICAL_PLATFORM_MAX_CONNECTIONS"
_DEFAULT_MAX_CONNECTIONS = 16
_CONNECT_TIMEOUT_SECONDS = 5
_CONNECTION_WAIT_SECONDS = 2.0

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# ─── the request bodies: unknown fields forbidden, every string bounded, no NUL, NO FIELD NAMES AN ACTOR ───────────────────────────


class _Body(BaseModel):
    """Base of every request body. `extra="forbid"`: a field the contract does not name (an `operator_id`, `actor`, `created_by`, `org_id`...) is a
    422, never silently ignored. A NUL byte in any string is a 422 (a NUL cannot be stored and must not become a 500)."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _no_nul(self) -> "_Body":
        for name, value in self.__dict__.items():
            if isinstance(value, str) and "\x00" in value:
                raise ValueError(f"{name} contains a NUL character")
        return self


class LoginRequest(_Body):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)
    totp_code: str = Field(min_length=1, max_length=32)


class ActivateBeginRequest(_Body):
    email: str = Field(min_length=3, max_length=320)
    activation_code: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=1, max_length=1024)


class ActivateCompleteRequest(ActivateBeginRequest):
    ticket: str = Field(min_length=1, max_length=4096)
    totp_code: str = Field(min_length=1, max_length=32)


class ChangePasswordRequest(_Body):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=1, max_length=1024)


class StepUp(_Body):
    """A body that only carries the fresh authenticator code a sensitive act needs."""

    totp_code: str = Field(min_length=1, max_length=32)


class ProposeOperatorRequest(StepUp):
    email: str = Field(min_length=3, max_length=320)
    display_name: str = Field(min_length=1, max_length=200)
    #: GEPER support team roles (migration 0054): support_admin runs the team, support_lead assigns and closes tickets, support_agent works
    #: tickets, support_viewer reads only
    role: Literal["support_admin", "support_lead", "support_agent", "support_viewer"]


class OperatorDisabledRequest(StepUp):
    disabled: bool
    reason: str = Field(min_length=1, max_length=500)


class IdentityVerificationRequest(StepUp):
    """How a custodian verified the identity of the operator whose authenticator is being replaced (D-09)."""

    method: Literal["in_person_id_check", "video_id_check", "hospital_hr_confirmation"]
    reference: str = Field(min_length=1, max_length=200)
    verified_by: str = Field(min_length=1, max_length=120)


class AuthorisedContact(_Body):
    name: Optional[str] = Field(default=None, max_length=200)
    email: Optional[str] = Field(default=None, max_length=320)
    phone: Optional[str] = Field(default=None, max_length=40)


class Deployment(_Body):
    label: Optional[str] = Field(default=None, max_length=100)
    notes: Optional[str] = Field(default=None, max_length=2000)


class _ProfileFields(_Body):
    address_line1: Optional[str] = Field(default=None, max_length=200)
    address_line2: Optional[str] = Field(default=None, max_length=200)
    city: Optional[str] = Field(default=None, max_length=100)
    region: Optional[str] = Field(default=None, max_length=100)
    postal_code: Optional[str] = Field(default=None, max_length=20)
    country: Optional[str] = Field(default=None, max_length=2, pattern=r"^[A-Z]{2}$")
    phone: Optional[str] = Field(default=None, max_length=40)
    general_email: Optional[str] = Field(default=None, max_length=320)
    external_reference: Optional[str] = Field(default=None, max_length=200)
    authorised_contact: Optional[AuthorisedContact] = None
    deployment: Optional[Deployment] = None

    def profile(self) -> Dict[str, Optional[str]]:
        """The flat `organisations` keys of the fields the caller SENT (an explicit null clears a field; an absent field is left alone)."""
        sent = self.model_fields_set
        out: Dict[str, Optional[str]] = {}
        for key in (
            "address_line1",
            "address_line2",
            "city",
            "region",
            "postal_code",
            "country",
            "phone",
            "general_email",
            "external_reference",
        ):
            if key in sent:
                out[key] = getattr(self, key)
        if self.authorised_contact is not None:
            for key in self.authorised_contact.model_fields_set:
                out[f"authorised_contact_{key}"] = getattr(self.authorised_contact, key)
        if self.deployment is not None:
            for key in self.deployment.model_fields_set:
                out[f"deployment_{'label' if key == 'label' else 'notes'}"] = getattr(self.deployment, key)
        return out


_ORG_CODE_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"


class RegisterOrganisationRequest(_ProfileFields):
    name: str = Field(min_length=2, max_length=200)
    org_code: Optional[str] = Field(default=None, min_length=3, max_length=64, pattern=_ORG_CODE_PATTERN)


class UpdateOrganisationRequest(_ProfileFields):
    """Only the fields present are changed; an explicit null clears one. `expected_updated_at` (the `updated_at` the caller read) is REQUIRED:
    a stale write is a 409. `org_id`, `org_code`, `status` and the registration provenance cannot be set here."""

    name: Optional[str] = Field(default=None, min_length=2, max_length=200)
    expected_updated_at: _dt.datetime


class StatusChangeRequest(StepUp):
    reason: str = Field(min_length=1, max_length=500)


class InviteRequest(StepUp):
    email: str = Field(min_length=3, max_length=320)
    expires_in_hours: Optional[int] = Field(default=None, ge=1, le=14 * 24)


class ResendRequest(StepUp):
    expires_in_hours: Optional[int] = Field(default=None, ge=1, le=14 * 24)


# ─── the response bodies (the documented contract) ───────────────────────────────────────────────────────────────────────────────


class OperatorMe(BaseModel):
    operator_id: uuid.UUID
    email: str
    display_name: str
    #: support_admin, support_lead, support_agent or support_viewer (migration 0054)
    role: str
    #: what this role may do (ticket_read, ticket_work, hospital_manage, ticket_assign, ticket_close, support_fix, staff_manage). The console
    #: shows its buttons by it; the database still decides every act.
    permissions: List[str] = []


class ActivateBeginResponse(BaseModel):
    """Shown ONCE. Nothing is stored until `complete`."""

    secret: str
    provisioning_uri: str
    backup_codes: List[str]
    ticket: str


class InvitationState(BaseModel):
    status: str
    expires_at: Optional[_dt.datetime] = None


class OrganisationOut(BaseModel):
    org_id: uuid.UUID
    name: str
    org_code: str
    status: Literal["pending", "active", "suspended"]
    created_at: _dt.datetime
    updated_at: _dt.datetime
    registration_channel: str
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    region: Optional[str] = None
    postal_code: Optional[str] = None
    country: Optional[str] = None
    phone: Optional[str] = None
    general_email: Optional[str] = None
    external_reference: Optional[str] = None
    authorised_contact: AuthorisedContact = AuthorisedContact()
    deployment: Deployment = Deployment()
    status_changed_at: Optional[_dt.datetime] = None
    status_reason: Optional[str] = None
    reactivation_requested_at: Optional[_dt.datetime] = None
    reactivation_reason: Optional[str] = None
    created_by_operator_email: Optional[str] = None
    initial_administrator_invitation: Optional[InvitationState] = None


class OrganisationList(BaseModel):
    items: List[OrganisationOut]
    limit: int
    offset: int


class IssuedInvitation(BaseModel):
    """The ONLY response that carries a raw invitation token, once. It cannot be read back (no route returns it, the database does not hold it)."""

    invitation_id: uuid.UUID
    expires_at: _dt.datetime
    activation_token: str


class IssuedActivationCode(BaseModel):
    """The ONLY response that carries a raw operator activation code, once."""

    operator_id: uuid.UUID
    expires_at: _dt.datetime
    activation_code: str


class InvitationOut(BaseModel):
    invitation_id: uuid.UUID
    org_id: uuid.UUID
    email: str
    purpose: str
    proposed_roles: List[str]
    status: str
    state: str
    created_at: _dt.datetime
    expires_at: _dt.datetime
    last_sent_at: _dt.datetime
    resend_count: int
    accepted_at: Optional[_dt.datetime] = None
    revoked_at: Optional[_dt.datetime] = None
    created_by_operator_email: Optional[str] = None


class SessionsEnded(BaseModel):
    sessions_terminated: int


class OperatorOut(BaseModel):
    operator_id: uuid.UUID
    email: str
    display_name: str
    role: str
    status: str
    created_at: _dt.datetime
    bootstrap_origin: bool
    created_by: Optional[uuid.UUID] = None
    approved_by: Optional[uuid.UUID] = None
    approved_at: Optional[_dt.datetime] = None
    disabled_at: Optional[_dt.datetime] = None
    disabled_reason: Optional[str] = None
    second_factor_enrolled: bool
    locked_until: Optional[_dt.datetime] = None
    activation_code_open: Optional[bool] = None


class OperatorProposed(BaseModel):
    operator_id: uuid.UUID
    status: Literal["pending_activation"]


class AuditRow(BaseModel):
    log_id: int
    org_id: Optional[uuid.UUID] = None
    user_id: Optional[uuid.UUID] = None
    timestamp: _dt.datetime
    actor_role: Optional[str] = None
    action: str
    resource_type: Optional[str] = None
    resource_id: Optional[str] = None
    outcome: Optional[str] = None
    details: Dict[str, Any] = {}
    ip_address: Optional[str] = None
    operator_email: Optional[str] = None


class AuditPage(BaseModel):
    items: List[AuditRow]
    next_before_log_id: Optional[int] = None


class InitialAdminAcceptanceRow(BaseModel):
    """ONB-51, data-minimised: NO user_id, NO ip_address, NO details. `log_id` lets the hospital's auditor find the full row."""

    log_id: int
    org_id: uuid.UUID
    timestamp: _dt.datetime
    invitation_id: uuid.UUID
    outcome: Optional[str] = None


class InitialAdminAcceptancePage(BaseModel):
    items: List[InitialAdminAcceptanceRow]
    next_before_log_id: Optional[int] = None


# ─── plumbing ────────────────────────────────────────────────────────────────────────────────────────────────────────────────


# `route_class=NoEchoRoute`: a malformed request (a missing `totp_code`, say) is answered WITHOUT pydantic's `input` echo, which for a missing field is the
# WHOLE body, password and codes included (found by the Docker scenario run, WP6b F-2). Per-router, no handler, no middleware.
router = APIRouter(prefix="/platform", tags=["platform"], route_class=NoEchoRoute)


def _allowed_origins() -> frozenset:
    raw = os.environ.get(ALLOWED_ORIGINS_ENV, "")
    return frozenset(part.strip().lower().rstrip("/") for part in raw.split(",") if part.strip())


def _require_same_origin(request: Request) -> None:
    """CSRF defence in depth for every state-changing request (see the module docstring). A request with no `Origin` and no `Sec-Fetch-Site` (a
    non-browser client) passes: such a client holds the cookie only if it logged in itself, and the cookie is `SameSite=Strict`."""
    if request.method in _SAFE_METHODS:
        return
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site.lower() not in ("same-origin", "none"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden_origin")
    origin = request.headers.get("origin")
    if origin is None:
        return
    if origin.strip().lower().rstrip("/") in _allowed_origins():
        return
    host = request.headers.get("host")
    parts = urlsplit(origin)
    if not host or parts.scheme not in ("http", "https") or parts.netloc.lower() != host.lower():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden_origin")


router.dependencies.append(Depends(_require_same_origin))


_NO_STORE = {"Cache-Control": "no-store"}


def _no_store(response: Response) -> None:
    """Every platform response is `Cache-Control: no-store` (as every tenant response that carries a one-time secret is): the activation codes, initial
    administrator tokens and session answers must never sit in a browser, proxy or CDN cache. Set as a router dependency so no route can forget it."""
    response.headers.update(_NO_STORE)


router.dependencies.append(Depends(_no_store))

_PLATFORM_MAX_ATTEMPTS = _int_env("CLINICAL_PLATFORM_LOGIN_MAX_ATTEMPTS_PER_WINDOW", 10)
_PLATFORM_WINDOW_SECONDS = _int_env("CLINICAL_PLATFORM_LOGIN_WINDOW_SECONDS", 60)
# BE-008: in-process first, then the shared counter in the database (migration 0032), as the tenant login does. The platform service connects
# as its own role.
_LOGIN_THROTTLE = _shared_throttle.SharedThrottle(
    "platform_login",
    _InProcessLoginThrottle(_PLATFORM_MAX_ATTEMPTS, _PLATFORM_WINDOW_SECONDS, _int_env("CLINICAL_PLATFORM_LOGIN_MAX_TRACKED_SOURCES", 4096)),
    max_attempts=_PLATFORM_MAX_ATTEMPTS,
    window_seconds=_PLATFORM_WINDOW_SECONDS,
    role="platform",
)


def _rate_limit_login(request: Request) -> None:
    """Declared FIRST on the three unauthenticated routes: a refused request opens no connection and costs no bcrypt. 429 (not the generic 401)
    discloses only what the source already knows."""
    retry_after = _LOGIN_THROTTLE.check(_throttle_source(request))
    if retry_after is None:
        return
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many attempts. Try again shortly.",
        headers={"Retry-After": str(retry_after)},
    )


_GATE: Optional[_ConnectionGate] = None


def _gate() -> _ConnectionGate:
    global _GATE
    if _GATE is None:
        _GATE = _ConnectionGate(_positive_int_env(_CONNECTIONS_ENV, _DEFAULT_MAX_CONNECTIONS))
    return _GATE


def _reset_gate() -> None:
    """For tests (the size is read from the environment when the gate is first built)."""
    global _GATE
    _GATE = None


def _new_access(connection: Any) -> PlatformAccess:
    """The `PlatformAccess` of one request. A function, so a test can substitute a cheaper hasher or a controlled clock; production wiring is the
    default (bcrypt cost 12, the system clock, the TOTP key from the custody shares)."""
    return PlatformAccess(connection)


def _http_error(exc: PlatformError) -> HTTPException:
    if exc.status == status.HTTP_401_UNAUTHORIZED:
        return _anonymous_refusal()
    headers = {"Retry-After": "60"} if exc.status == status.HTTP_429_TOO_MANY_REQUESTS else None
    return HTTPException(status_code=exc.status, detail=exc.code, headers=headers)


@contextmanager
def _connection() -> Iterator[PlatformAccess]:
    """One connection of the `clinical_platform` role and one `PlatformAccess` for one request, closed afterwards. A platform DSN that is not
    configured or a database that cannot be reached is the generic 401 (the tenant app's rule: no status oracle on the state of the database); `/readyz`
    reports it by name."""
    dsn = tenancy.dsn_for("platform")
    if not dsn:
        raise _anonymous_refusal()
    gate = _gate()
    if not gate.acquire(_CONNECTION_WAIT_SECONDS):
        raise _busy_refusal()
    try:
        import psycopg

        connection = psycopg.connect(
            dsn, autocommit=False, connect_timeout=_CONNECT_TIMEOUT_SECONDS, prepare_threshold=None
        )
    except Exception:  # noqa: BLE001 -- the failure to OBTAIN a connection is one refusal, as for the tenant routes
        gate.release()
        raise _anonymous_refusal() from None
    access = _new_access(connection)
    try:
        yield access
    except PlatformError as exc:
        raise _http_error(exc) from None
    except ConfigurationError:
        _LOG.error("platform: the TOTP key is not usable")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="service_unavailable") from None
    finally:
        try:
            access.close()
        finally:
            gate.release()


@contextmanager
def _operator(token: Optional[str]) -> Iterator[Tuple[PlatformAccess, PlatformSession]]:
    """THE operator request: connection -> bound transaction -> the block -> commit. Leaving the block by an exception writes nothing."""
    with _connection() as access:
        with access.operator_transaction(token) as op:
            yield access, op


def _cookie(platform_session: Optional[str] = Cookie(default=None, alias=PLATFORM_COOKIE)) -> Optional[str]:
    return platform_session


def _issue(response: Response, token: str) -> None:
    _set_session_cookie(response, PLATFORM_COOKIE, token, path=PLATFORM_COOKIE_PATH)


# ─── authentication ──────────────────────────────────────────────────────────────────────────────────────────────────────────


@router.post(
    "/auth/login",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Operator login: password AND authenticator (or backup) code; opens a platform session",
    responses={
        204: {"description": "Authenticated; the `__Host-platform_session` cookie is set. The body is empty."},
        401: {
            "description": "Authentication failed (any reason: one generic answer, same cost for an unknown operator and a wrong password)"
        },
        403: {
            "description": "`second_factor_enrolment_required`: the password was right but the operator has no authenticator (finish activation)"
        },
        422: {"description": "Malformed body"},
        429: {"description": "Too many attempts from this source"},
    },
)
def login(payload: LoginRequest, request: Request, _throttle: None = Depends(_rate_limit_login)) -> Response:
    with _connection() as access:
        issued = access.login(
            payload.email,
            payload.password,
            payload.totp_code,
            ip=_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    response = Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)
    _issue(response, issued.token)
    return response


@router.post(
    "/auth/activate/begin",
    response_model=ActivateBeginResponse,
    summary="Begin an operator's activation (or the re-enrolment after an MFA recovery): activation code + chosen password",
    responses={
        200: {
            "description": "The authenticator secret, provisioning URI, backup codes and sealed ticket, shown once. Nothing is stored yet."
        },
        401: {"description": "Authentication failed (any reason)"},
        422: {
            "description": "`password_policy_refused` (12+ characters, not a common password, not based on the e-mail address)"
        },
        429: {"description": "Too many attempts from this source"},
    },
)
def activate_begin(
    payload: ActivateBeginRequest, request: Request, _throttle: None = Depends(_rate_limit_login)
) -> ActivateBeginResponse:
    with _connection() as access:
        begun = access.activation_begin(
            payload.email, payload.activation_code, payload.password, ip=_client_ip(request)
        )
    return ActivateBeginResponse(
        secret=begun.secret,
        provisioning_uri=begun.provisioning_uri,
        backup_codes=begun.backup_codes,
        ticket=begun.ticket,
    )


@router.post(
    "/auth/activate/complete",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Complete the activation with the first authenticator code; stores the password and factor and opens the session",
    responses={
        204: {"description": "Activated; the session cookie is set"},
        401: {"description": "Authentication failed (any reason: wrong code, bad ticket, wrong first code)"},
        422: {"description": "`password_policy_refused`"},
        429: {"description": "Too many attempts from this source"},
    },
)
def activate_complete(
    payload: ActivateCompleteRequest, request: Request, _throttle: None = Depends(_rate_limit_login)
) -> Response:
    with _connection() as access:
        issued = access.activation_complete(
            payload.email,
            payload.activation_code,
            payload.password,
            payload.ticket,
            payload.totp_code,
            ip=_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    response = Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)
    _issue(response, issued.token)
    return response


@router.post(
    "/auth/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="End this operator session",
    responses={204: {"description": "Ended; the cookie is cleared"}, 401: {"description": "Authentication failed"}},
)
def logout(token: Optional[str] = Depends(_cookie)) -> Response:
    with _operator(token) as (access, op):
        access.end_session(op)
    response = Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)
    _clear_session_cookie(response, PLATFORM_COOKIE, path=PLATFORM_COOKIE_PATH)
    return response


@router.get(
    "/auth/me",
    response_model=OperatorMe,
    summary="Who this operator session belongs to",
    responses={401: {"description": "Authentication failed"}},
)
def me(token: Optional[str] = Depends(_cookie)) -> OperatorMe:
    with _operator(token) as (access, op):
        row = access.me(op)
    return OperatorMe(**row)


@router.post(
    "/auth/password",
    response_model=SessionsEnded,
    summary="Change the operator's own password (every OTHER session of theirs ends)",
    responses={
        200: {"description": "Changed; `sessions_terminated` other sessions ended"},
        401: {"description": "Authentication failed"},
        403: {"description": "`invalid_current_password` (counted toward the lockout)"},
        422: {"description": "`password_policy_refused` or `password_unchanged`"},
    },
)
def change_password(payload: ChangePasswordRequest, token: Optional[str] = Depends(_cookie)) -> SessionsEnded:
    with _operator(token) as (access, op):
        ended = access.change_password(op, payload.current_password, payload.new_password)
    return SessionsEnded(sessions_terminated=ended)


# ─── team members (support admin; approval by a DIFFERENT support admin) ──────────────────────────────────────────────────────────


@router.get(
    "/operators",
    response_model=List[OperatorOut],
    summary="List operators (support admin)",
    responses={403: {"description": "Not a support admin"}},
)
def list_operators(token: Optional[str] = Depends(_cookie)) -> List[OperatorOut]:
    with _operator(token) as (access, op):
        rows = access.list_operators(op)
    return [OperatorOut(**row) for row in rows]


@router.post(
    "/operators",
    status_code=status.HTTP_201_CREATED,
    response_model=OperatorProposed,
    summary="Propose an operator (support admin + fresh authenticator code); a DIFFERENT support admin must approve",
    responses={
        403: {"description": "Not a support admin / `step_up_failed`"},
        409: {"description": "`operator_email_in_use`"},
        422: {"description": "invalid e-mail / role"},
    },
)
def propose_operator(payload: ProposeOperatorRequest, token: Optional[str] = Depends(_cookie)) -> OperatorProposed:
    with _operator(token) as (access, op):
        operator_id = access.propose_operator(op, payload.email, payload.display_name, payload.role, payload.totp_code)
    return OperatorProposed(operator_id=operator_id, status="pending_activation")


@router.post(
    "/operators/{operator_id}/approval",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Approve a proposed operator (a DIFFERENT support admin than the proposer; fresh authenticator code)",
    responses={
        403: {"description": "`two_person_rule` / not a support admin / `step_up_failed`"},
        404: {"description": "No such operator"},
        409: {"description": "`operator_not_awaiting_approval`"},
    },
)
def approve_operator(operator_id: uuid.UUID, payload: StepUp, token: Optional[str] = Depends(_cookie)) -> Response:
    with _operator(token) as (access, op):
        access.approve_operator(op, operator_id, payload.totp_code)
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)


@router.post(
    "/operators/{operator_id}/activation-code",
    status_code=status.HTTP_201_CREATED,
    response_model=IssuedActivationCode,
    summary="Issue a one-time activation code to an approved (or bootstrap) operator who has not activated; returned ONCE",
    responses={
        403: {"description": "Not a support admin / `step_up_failed`"},
        404: {"description": "No such operator"},
        409: {"description": "`operator_not_awaiting_activation`"},
    },
)
def issue_activation_code(
    operator_id: uuid.UUID, payload: StepUp, token: Optional[str] = Depends(_cookie)
) -> IssuedActivationCode:
    with _operator(token) as (access, op):
        issued = access.issue_activation_code(op, operator_id, payload.totp_code)
    return IssuedActivationCode(operator_id=operator_id, expires_at=issued.expires_at, activation_code=issued.token)


@router.post(
    "/operators/{operator_id}/disabled",
    response_model=SessionsEnded,
    summary="Disable or re-enable ANOTHER operator (support admin; disabling ends their sessions; fresh authenticator code)",
    responses={
        403: {"description": "Not a support admin / self / `step_up_failed`"},
        404: {"description": "No such operator"},
        409: {"description": "`operator_already_disabled` / `operator_not_disabled`"},
    },
)
def set_operator_disabled(
    operator_id: uuid.UUID, payload: OperatorDisabledRequest, token: Optional[str] = Depends(_cookie)
) -> SessionsEnded:
    with _operator(token) as (access, op):
        ended = access.set_operator_disabled(op, operator_id, payload.disabled, payload.reason, payload.totp_code)
    return SessionsEnded(sessions_terminated=ended)


@router.post(
    "/operators/{operator_id}/mfa-recovery/request",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="D-09 recovery of an operator's authenticator, custodian 1: attest how the person's identity was verified",
    responses={
        403: {"description": "Not a support admin / own factor / `step_up_failed`"},
        404: {"description": "No such operator"},
        409: {"description": "`operator_not_active`"},
        422: {"description": "`invalid_identity_verification`"},
    },
)
def request_mfa_recovery(
    operator_id: uuid.UUID, payload: IdentityVerificationRequest, token: Optional[str] = Depends(_cookie)
) -> Response:
    with _operator(token) as (access, op):
        access.request_mfa_recovery(
            op, operator_id, payload.method, payload.reference, payload.verified_by, payload.totp_code
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)


@router.post(
    "/operators/{operator_id}/mfa-recovery/approval",
    status_code=status.HTTP_201_CREATED,
    response_model=IssuedActivationCode,
    summary="D-09 recovery, custodian 2 (a DIFFERENT support admin): clears the factor and issues a one-time activation code, returned ONCE",
    responses={
        403: {"description": "`two_person_rule` / not a support admin / `step_up_failed`"},
        404: {"description": "No such operator"},
        409: {"description": "`no_open_recovery_request`"},
        422: {"description": "`invalid_identity_verification`"},
    },
)
def approve_mfa_recovery(
    operator_id: uuid.UUID, payload: IdentityVerificationRequest, token: Optional[str] = Depends(_cookie)
) -> IssuedActivationCode:
    with _operator(token) as (access, op):
        issued = access.approve_mfa_recovery(
            op, operator_id, payload.method, payload.reference, payload.verified_by, payload.totp_code
        )
    return IssuedActivationCode(operator_id=operator_id, expires_at=issued.expires_at, activation_code=issued.token)


# ─── organisations ───────────────────────────────────────────────────────────────────────────────────────────────────────────


def _organisation_view(row: Dict[str, Any]) -> OrganisationOut:
    state = None
    status_value = row.get("initial_administrator_invitation_status")
    if status_value is not None:
        expires = row.get("initial_administrator_invitation_expires_at")
        if status_value == "pending" and expires is not None and expires <= _dt.datetime.now(_dt.timezone.utc):
            status_value = "expired"
        state = InvitationState(status=status_value, expires_at=expires)
    return OrganisationOut(
        **{
            k: row[k]
            for k in OrganisationOut.model_fields
            if k in row and k not in ("authorised_contact", "deployment")
        },
        authorised_contact=AuthorisedContact(
            name=row["authorised_contact_name"],
            email=row["authorised_contact_email"],
            phone=row["authorised_contact_phone"],
        ),
        deployment=Deployment(label=row["deployment_label"], notes=row["deployment_notes"]),
        initial_administrator_invitation=state,
    )


@router.post(
    "/organisations",
    status_code=status.HTTP_201_CREATED,
    response_model=OrganisationOut,
    summary="Register a hospital (status `pending`; no staff; the registering operator is recorded by the database)",
    responses={
        401: {"description": "Authentication failed"},
        409: {"description": "`organisation_name_in_use` / `organisation_code_in_use`"},
        422: {"description": "Invalid input (`invalid_name`, `invalid_request`, `field_not_editable` ...)"},
    },
)
def register_organisation(
    payload: RegisterOrganisationRequest, token: Optional[str] = Depends(_cookie)
) -> OrganisationOut:
    with _operator(token) as (access, op):
        row = access.register_organisation(op, payload.name, payload.org_code, payload.profile())
    return _organisation_view(row)


@router.get(
    "/organisations",
    response_model=OrganisationList,
    summary="List organisations (profile and status only: no staff, no patients)",
    responses={401: {"description": "Authentication failed"}},
)
def list_organisations(
    token: Optional[str] = Depends(_cookie),
    q: Optional[str] = Query(default=None, max_length=100),
    org_status: Optional[Literal["pending", "active", "suspended"]] = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
) -> OrganisationList:
    if q is not None and "\x00" in q:
        raise HTTPException(status_code=422, detail="invalid_request")
    with _operator(token) as (access, op):
        rows = access.list_organisations(op, q=q, status=org_status, limit=limit, offset=offset)
    return OrganisationList(items=[_organisation_view(r) for r in rows], limit=limit, offset=offset)


@router.get(
    "/organisations/{org_id}",
    response_model=OrganisationOut,
    summary="One organisation: profile, status and the state of its initial-administrator invitation",
    responses={401: {"description": "Authentication failed"}, 404: {"description": "No such organisation"}},
)
def get_organisation(org_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> OrganisationOut:
    with _operator(token) as (access, op):
        row = access.get_organisation(op, org_id)
    return _organisation_view(row)


@router.patch(
    "/organisations/{org_id}",
    response_model=OrganisationOut,
    summary="Edit operator-editable organisation fields (optimistic concurrency on `expected_updated_at`)",
    responses={
        401: {"description": "Authentication failed"},
        404: {"description": "No such organisation"},
        409: {"description": "`stale_organisation` / `organisation_name_in_use`"},
        422: {"description": "Invalid input"},
    },
)
def update_organisation(
    org_id: uuid.UUID, payload: UpdateOrganisationRequest, token: Optional[str] = Depends(_cookie)
) -> OrganisationOut:
    patch = payload.profile()
    if "name" in payload.model_fields_set:
        if payload.name is None:
            raise HTTPException(status_code=422, detail="invalid_name")
        patch["name"] = payload.name
    with _operator(token) as (access, op):
        row = access.update_organisation(op, org_id, patch, payload.expected_updated_at)
    return _organisation_view(row)


@router.post(
    "/organisations/{org_id}/suspension",
    response_model=SessionsEnded,
    summary="Suspend a hospital (ends every live staff and patient session of it; fresh authenticator code)",
    responses={
        403: {"description": "`step_up_failed`"},
        404: {"description": "No such organisation"},
        409: {"description": "`organisation_status_unchanged`"},
    },
)
def suspend_organisation(
    org_id: uuid.UUID, payload: StatusChangeRequest, token: Optional[str] = Depends(_cookie)
) -> SessionsEnded:
    with _operator(token) as (access, op):
        ended = access.suspend_organisation(op, org_id, payload.reason, payload.totp_code)
    return SessionsEnded(sessions_terminated=ended)


@router.post(
    "/organisations/{org_id}/reactivation-requests",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="D4 step 1: record a request to reactivate a suspended hospital (the act is a DIFFERENT operator's)",
    responses={
        403: {"description": "`step_up_failed`"},
        404: {"description": "No such organisation"},
        409: {"description": "`organisation_not_suspended`"},
    },
)
def request_reactivation(
    org_id: uuid.UUID, payload: StatusChangeRequest, token: Optional[str] = Depends(_cookie)
) -> Response:
    with _operator(token) as (access, op):
        access.request_reactivation(op, org_id, payload.reason, payload.totp_code)
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)


@router.post(
    "/organisations/{org_id}/reactivation",
    response_model=OrganisationOut,
    summary="D4 step 2: reactivate a suspended hospital (a DIFFERENT operator than the requester, within 72 hours of the request)",
    responses={
        403: {"description": "`reactivation_needs_request` / `two_person_rule` / `step_up_failed`"},
        404: {"description": "No such organisation"},
        409: {"description": "`organisation_not_suspended`"},
    },
)
def reactivate_organisation(
    org_id: uuid.UUID, payload: StatusChangeRequest, token: Optional[str] = Depends(_cookie)
) -> OrganisationOut:
    with _operator(token) as (access, op):
        row = access.reactivate_organisation(op, org_id, payload.reason, payload.totp_code)
    return _organisation_view(row)


# ─── initial-administrator invitations ─────────────────────────────────────────────────────────────────────────────────────────


@router.post(
    "/organisations/{org_id}/initial-administrator-invitations",
    status_code=status.HTTP_201_CREATED,
    response_model=IssuedInvitation,
    summary="Invite the hospital's first administrator (fresh authenticator code). The raw token is in THIS response ONLY, once.",
    responses={
        403: {"description": "`step_up_failed`"},
        404: {"description": "No such organisation"},
        409: {
            "description": "`invitation_already_pending` / `user_email_in_use` / `organisation_has_administrator` / `organisation_suspended`"
        },
        422: {"description": "`invalid_email` / `invalid_expiry`"},
    },
)
def invite_initial_administrator(
    org_id: uuid.UUID, payload: InviteRequest, token: Optional[str] = Depends(_cookie)
) -> IssuedInvitation:
    with _operator(token) as (access, op):
        issued = access.invite_initial_administrator(
            op, org_id, payload.email, payload.expires_in_hours, payload.totp_code
        )
    assert issued.id is not None
    return IssuedInvitation(invitation_id=issued.id, expires_at=issued.expires_at, activation_token=issued.token)


@router.get(
    "/organisations/{org_id}/initial-administrator-invitations",
    response_model=List[InvitationOut],
    summary="The state of the hospital's initial-administrator invitations (never a token)",
    responses={401: {"description": "Authentication failed"}, 404: {"description": "No such organisation"}},
)
def list_invitations(org_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> List[InvitationOut]:
    with _operator(token) as (access, op):
        rows = access.list_invitations(op, org_id)
    return [InvitationOut(**row) for row in rows]


@router.post(
    "/organisations/{org_id}/initial-administrator-invitations/{invitation_id}/revocation",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a pending initial-administrator invitation (its token stops working)",
    responses={
        401: {"description": "Authentication failed"},
        404: {"description": "No such invitation of this organisation"},
        409: {"description": "`invitation_not_open`: not pending any more (accepted, revoked or expired)"},
    },
)
def revoke_invitation(org_id: uuid.UUID, invitation_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> Response:
    with _operator(token) as (access, op):
        access.revoke_invitation(op, org_id, invitation_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)


@router.post(
    "/organisations/{org_id}/initial-administrator-invitations/{invitation_id}/resend",
    response_model=IssuedInvitation,
    summary="Resend = rotate: a NEW token replaces the old one (which dies), returned ONCE (fresh authenticator code)",
    responses={
        403: {"description": "`step_up_failed`"},
        404: {"description": "No such invitation of this organisation"},
        409: {"description": "`invitation_not_open` (accepted or revoked) / `organisation_suspended`"},
    },
)
def resend_invitation(
    org_id: uuid.UUID, invitation_id: uuid.UUID, payload: ResendRequest, token: Optional[str] = Depends(_cookie)
) -> IssuedInvitation:
    with _operator(token) as (access, op):
        issued = access.resend_invitation(op, org_id, invitation_id, payload.expires_in_hours, payload.totp_code)
    return IssuedInvitation(invitation_id=invitation_id, expires_at=issued.expires_at, activation_token=issued.token)


# ─── audit ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────


_ACTION = re.compile(r"^[a-z_]{1,100}$")


@router.get(
    "/audit",
    response_model=AuditPage,
    summary="Operator-origin audit rows (newest first); never a secret, a token or a hash",
    responses={401: {"description": "Authentication failed"}},
)
def read_audit(
    token: Optional[str] = Depends(_cookie),
    action: Optional[str] = Query(default=None, max_length=100),
    org_id: Optional[uuid.UUID] = Query(default=None),
    before_log_id: Optional[int] = Query(default=None, ge=1),
    limit: int = Query(default=100, ge=1, le=500),
) -> AuditPage:
    if action is not None and not _ACTION.match(action):
        raise HTTPException(status_code=422, detail="invalid_request")
    with _operator(token) as (access, op):
        rows = access.read_audit(op, action=action, org_id=org_id, before_log_id=before_log_id, limit=limit)
    items = [AuditRow(**{**row, "details": row.get("details") or {}}) for row in rows]
    return AuditPage(items=items, next_before_log_id=items[-1].log_id if len(items) == limit else None)


@router.get(
    "/audit/initial-administrator-acceptances",
    response_model=InitialAdminAcceptancePage,
    summary="Acceptances of initial-administrator invitations (newest first); no user or address of the accepter",
    responses={401: {"description": "Authentication failed"}},
)
def read_initial_admin_acceptances(
    token: Optional[str] = Depends(_cookie),
    org_id: Optional[uuid.UUID] = Query(default=None),
    before_log_id: Optional[int] = Query(default=None, ge=1),
    limit: int = Query(default=100, ge=1, le=500),
) -> InitialAdminAcceptancePage:
    with _operator(token) as (access, op):
        rows = access.read_initial_admin_acceptances(op, org_id=org_id, before_log_id=before_log_id, limit=limit)
    items = [InitialAdminAcceptanceRow(**row) for row in rows]
    return InitialAdminAcceptancePage(items=items, next_before_log_id=items[-1].log_id if len(items) == limit else None)


# ─── the hospital directory listing (migration 0044; docs: the public service is `clinical/directory_app.py`) ──────────────────────


class ListingRequest(_Body):
    """The WHOLE draft: a field left out is cleared. `expected_updated_at` is null only when there is no listing yet."""

    display_name: str = Field(min_length=2, max_length=200)
    address_line1: Optional[str] = Field(default=None, max_length=200)
    address_line2: Optional[str] = Field(default=None, max_length=200)
    city: Optional[str] = Field(default=None, max_length=100)
    region: Optional[str] = Field(default=None, max_length=100)
    postal_code: Optional[str] = Field(default=None, max_length=20)
    country: Optional[str] = Field(default=None, max_length=2, pattern=r"^[A-Z]{2}$")
    phone: Optional[str] = Field(default=None, max_length=40)
    email: Optional[str] = Field(default=None, max_length=320, pattern=r"^[^@\s?&#]+@[^@\s?&#]+\.[^@\s?&#]+$")
    website: Optional[str] = Field(default=None, max_length=300, pattern=r"^https://[^\s/?#@]+([/?#]\S*)?$")
    services: List[Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[^\x00]*$")]] = Field(
        default_factory=list, max_length=12
    )
    expected_updated_at: Optional[_dt.datetime] = None


class ListingLogoRequest(_Body):
    #: a PNG of at most 256 KB in base64, or null to remove the logo
    png_base64: Optional[str] = Field(max_length=349_528)
    expected_updated_at: _dt.datetime


class ListingPublicationRequest(_Body):
    consent_reference: str = Field(min_length=1, max_length=200)
    expected_updated_at: _dt.datetime


class ListingWithdrawalRequest(_Body):
    reason: str = Field(min_length=1, max_length=500)


class ListingOut(BaseModel):
    org_id: uuid.UUID
    listing_id: uuid.UUID
    display_name: str
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    region: Optional[str] = None
    postal_code: Optional[str] = None
    country: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    services: List[str]
    has_logo: bool
    synthetic: bool
    consent_reference: Optional[str] = None
    confirmed_at: Optional[_dt.datetime] = None
    confirmed_by: Optional[uuid.UUID] = None
    published_at: Optional[_dt.datetime] = None
    withdrawn_at: Optional[_dt.datetime] = None
    updated_at: _dt.datetime


_LISTING_REFUSALS: Dict[Union[int, str], Dict[str, Any]] = {
    401: {"description": "Authentication failed"},
    404: {"description": "No such organisation or listing"},
    409: {"description": "`stale_listing` / `organisation_not_active` / `synthetic_organisation`"},
    422: {"description": "Invalid input"},
}


@router.get(
    "/organisations/{org_id}/listing",
    response_model=ListingOut,
    summary="The hospital's directory listing, published or not",
    responses=_LISTING_REFUSALS,
)
def get_listing(org_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> ListingOut:
    with _operator(token) as (access, op):
        row = access.get_listing(op, org_id)
    return ListingOut(**row)


@router.put(
    "/organisations/{org_id}/listing",
    response_model=ListingOut,
    summary="Create or replace the draft listing (a published listing leaves the public until published again)",
    responses=_LISTING_REFUSALS,
)
def save_listing(org_id: uuid.UUID, payload: ListingRequest, token: Optional[str] = Depends(_cookie)) -> ListingOut:
    fields = payload.model_dump(exclude={"expected_updated_at"})
    with _operator(token) as (access, op):
        row = access.save_listing(op, org_id, fields, payload.expected_updated_at)
    return ListingOut(**row)


@router.put(
    "/organisations/{org_id}/listing/logo",
    response_model=ListingOut,
    summary="Set or remove the listing's logo (PNG only); the listing becomes a draft",
    responses=_LISTING_REFUSALS,
)
def set_listing_logo(
    org_id: uuid.UUID, payload: ListingLogoRequest, token: Optional[str] = Depends(_cookie)
) -> ListingOut:
    logo = None
    if payload.png_base64 is not None:
        try:
            logo = base64.b64decode(payload.png_base64, validate=True)
        except ValueError:
            raise HTTPException(status_code=422, detail="invalid_logo") from None
    with _operator(token) as (access, op):
        row = access.set_listing_logo(op, org_id, logo, payload.expected_updated_at)
    return ListingOut(**row)


@router.post(
    "/organisations/{org_id}/listing/publication",
    response_model=ListingOut,
    summary="Publish the listing, recording where the hospital's agreement is held",
    responses=_LISTING_REFUSALS,
)
def publish_listing(
    org_id: uuid.UUID, payload: ListingPublicationRequest, token: Optional[str] = Depends(_cookie)
) -> ListingOut:
    with _operator(token) as (access, op):
        row = access.publish_listing(op, org_id, payload.consent_reference, payload.expected_updated_at)
    return ListingOut(**row)


@router.post(
    "/organisations/{org_id}/listing/withdrawal",
    response_model=ListingOut,
    summary="Take the listing off the public directory at once",
    responses=_LISTING_REFUSALS,
)
def withdraw_listing(
    org_id: uuid.UUID, payload: ListingWithdrawalRequest, token: Optional[str] = Depends(_cookie)
) -> ListingOut:
    with _operator(token) as (access, op):
        row = access.withdraw_listing(op, org_id, payload.reason)
    return ListingOut(**row)


# ─── GEPER support tickets (migration 0049; the hospital side is `/admin/support/*` on the tenant app) ─────────────────────────────
#
# Any ACTIVE operator works the tickets of every hospital: list, open, assign to an operator (or to nobody), reply, set any status (closing
# included). Each act is one `platform_support_*` definer function that touches the support tables only and writes its own audit row in the
# hospital's audit trail (actor_role `PlatformOperator`; no ticket text in it). Working a ticket opens no patient, order, sample or report.


class SupportAssignmentRequest(_Body):
    #: the operator to assign the ticket to (an ACTIVE operator, else 422 `invalid_assignee`), or null to unassign
    assignee_id: Optional[uuid.UUID] = None


class SupportReplyRequest(_Body):
    body: str = Field(min_length=1, max_length=10000)


class SupportStatusRequest(_Body):
    #: open | in_progress | waiting_on_hospital | resolved | closed
    status: str = Field(min_length=1, max_length=32)


class SupportAttachmentOut(BaseModel):
    file_name: str
    content_type: str
    size_bytes: int
    uploaded_at: _dt.datetime


class SupportMessageOut(BaseModel):
    message_id: uuid.UUID
    kind: str  # reply | status_change
    body: Optional[str] = None
    from_status: Optional[str] = None
    to_status: Optional[str] = None
    author_kind: str  # hospital | geper
    author_operator_id: Optional[uuid.UUID] = None
    author_name: Optional[str] = None
    created_at: _dt.datetime
    #: copied in from the hospital's signed file (a hospital on its own servers): the author is known by name only
    imported: bool = False


class SupportTicketSummaryOut(BaseModel):
    ticket_id: uuid.UUID
    reference: str
    org_id: uuid.UUID
    organisation_name: str
    subject: str
    category: str
    priority: str
    status: str
    created_by_name: Optional[str] = None
    created_at: _dt.datetime
    updated_at: _dt.datetime
    status_changed_at: _dt.datetime
    assigned_operator_id: Optional[uuid.UUID] = None
    assigned_name: Optional[str] = None
    has_attachment: bool
    reply_count: int
    #: when the ticket was first imported from an offline hospital's file, or null for a ticket raised on GEPER's servers
    imported_at: Optional[_dt.datetime] = None
    #: GEPER's internal notes on the ticket (migration 0059); never shown to the hospital
    note_count: Optional[int] = None
    #: the response-time state against GEPER's targets (migration 0059)
    sla: Optional["SupportSlaOut"] = None


class SupportSlaOut(BaseModel):
    first_response_at: Optional[_dt.datetime] = None
    first_response_due_at: Optional[_dt.datetime] = None
    resolution_due_at: Optional[_dt.datetime] = None
    resolved_at: Optional[_dt.datetime] = None
    #: first_response (no GEPER reply yet), resolution, or done (resolved or closed)
    stage: str
    due_at: Optional[_dt.datetime] = None
    #: on_track | due_soon | overdue | paused (waiting on the hospital) | met | missed | none (no target for the priority)
    state: str


SupportTicketSummaryOut.model_rebuild()


class SupportTicketListOut(BaseModel):
    tickets: List[SupportTicketSummaryOut]


class SupportTicketOut(BaseModel):
    ticket_id: uuid.UUID
    reference: str
    org_id: uuid.UUID
    organisation_name: str
    subject: str
    category: str
    priority: str
    description: str
    status: str
    created_by_name: Optional[str] = None
    created_at: _dt.datetime
    updated_at: _dt.datetime
    status_changed_at: _dt.datetime
    assigned_operator_id: Optional[uuid.UUID] = None
    assigned_name: Optional[str] = None
    assigned_at: Optional[_dt.datetime] = None
    #: when the ticket was first imported from an offline hospital's file (answer it with a reply file), or null
    imported_at: Optional[_dt.datetime] = None
    attachment: Optional[SupportAttachmentOut] = None
    messages: List[SupportMessageOut]
    #: the hospital's live grant of read access on this ticket, or null (then the `/access/*` reads are 403 `support_access_not_granted`)
    support_access: Optional["SupportAccessOut"] = None
    #: the fixes GEPER support made on this ticket under a "read and fix" grant, oldest first
    support_actions: List["SupportActionRecordOut"] = Field(default_factory=list)


class SupportAccessOut(BaseModel):
    grant_id: uuid.UUID
    granted_by_name: Optional[str] = None
    granted_at: _dt.datetime
    expires_at: _dt.datetime
    #: true when the hospital chose "read and fix": the `/actions/*` routes may then be used while this grant is live (migration 0053)
    allows_actions: bool = False


class SupportActionRecordOut(BaseModel):
    """One fix GEPER support made on this ticket under the hospital's permission (migration 0053)."""

    action_id: uuid.UUID
    #: staff_unlocked | staff_sign_in_reset | setting_changed
    action: str
    grant_id: uuid.UUID
    operator_id: uuid.UUID
    operator_name: Optional[str] = None
    target_user_id: Optional[uuid.UUID] = None
    target_name: Optional[str] = None
    setting: Optional[str] = None
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    created_at: _dt.datetime


class SupportAccessSettingsOut(BaseModel):
    org_id: uuid.UUID
    name: str
    org_code: Optional[str] = None
    status: str
    timezone: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    region: Optional[str] = None
    postal_code: Optional[str] = None
    country: Optional[str] = None
    general_email: Optional[str] = None
    deployment_label: Optional[str] = None
    deployment_notes: Optional[str] = None
    created_at: _dt.datetime
    updated_at: Optional[_dt.datetime] = None


class SupportAccessUserOut(BaseModel):
    user_id: uuid.UUID
    email: str
    full_name: Optional[str] = None
    disabled: bool
    is_system_account: bool
    locked: bool
    locked_until: Optional[_dt.datetime] = None
    failed_login_attempts: Optional[int] = None
    mfa_enrolled: bool
    password_reset_required: bool
    created_at: _dt.datetime
    roles: List[str]


class SupportAccessUserListOut(BaseModel):
    users: List[SupportAccessUserOut]


class SupportAccessErrorOut(BaseModel):
    timestamp: _dt.datetime
    action: str
    resource_type: Optional[str] = None
    outcome: Optional[str] = None
    actor_role: Optional[str] = None


class SupportAccessErrorListOut(BaseModel):
    errors: List[SupportAccessErrorOut]


SupportTicketOut.model_rebuild()


class SupportAssigneeOut(BaseModel):
    operator_id: uuid.UUID
    display_name: str
    role: Optional[str] = None


class SupportAssigneeListOut(BaseModel):
    assignees: List[SupportAssigneeOut]


def _support_reference(ticket_id: Any) -> str:
    return "GS-" + str(ticket_id).replace("-", "")[:8].upper()


def _support_ticket(row: Dict[str, Any], notice: Optional[str] = None) -> SupportTicketOut:
    """The answer. After a change (`notice` names the event) the hospital's email goes out first (clinical/support_mail.py: the change has
    committed, the send runs in the background and never fails the request); `notify_email` is used for that only and never answered.
    On an imported ticket of a hospital on the approved link, GEPER's new signed reply file is left for that hospital to fetch."""
    if notice is not None:
        support_mail.notify(notice, row)
        _leave_reply_for_link(row)
    return SupportTicketOut(**support_mail.strip_notice_fields(row), reference=_support_reference(row["ticket_id"]))


_SUPPORT_REFUSALS: Dict[Union[int, str], Dict[str, Any]] = {
    401: {"description": "Authentication failed"},
    404: {"description": "No such ticket (or, for the attachment, the ticket has none)"},
    409: {"description": "`support_ticket_closed` / `support_status_unchanged` / `support_assignment_unchanged`"},
    422: {"description": "`invalid_support_status` / `invalid_support_reply` / `invalid_assignee` / invalid input"},
}
_SUPPORT_STATUS_PATTERN = r"^(open|in_progress|waiting_on_hospital|resolved|closed)$"


@router.get(
    "/support/tickets",
    response_model=SupportTicketListOut,
    summary="Support tickets of every hospital, most recently changed first",
    responses=_SUPPORT_REFUSALS,
)
def list_support_tickets(
    status_filter: Optional[str] = Query(default=None, alias="status", max_length=32, pattern=_SUPPORT_STATUS_PATTERN),
    organisation: Optional[uuid.UUID] = Query(default=None, alias="org_id"),
    assigned_to: Optional[uuid.UUID] = Query(default=None),
    unassigned: bool = Query(default=False),
    q: Optional[str] = Query(default=None, max_length=200),
    sla: Optional[str] = Query(default=None, max_length=16, pattern=r"^(overdue|due_soon|at_risk)$"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    token: Optional[str] = Depends(_cookie),
) -> SupportTicketListOut:
    if q is not None and "\x00" in q:
        raise HTTPException(status_code=422, detail="invalid_support_query")
    with _operator(token) as (access, op):
        rows = access.search_support_tickets(op, status_filter, organisation, assigned_to, unassigned, q, sla, limit, offset)
    return SupportTicketListOut(
        tickets=[SupportTicketSummaryOut(**r, reference=_support_reference(r["ticket_id"])) for r in rows]
    )


@router.get(
    "/support/assignees",
    response_model=SupportAssigneeListOut,
    summary="The active operators a support ticket can be assigned to",
    responses={401: {"description": "Authentication failed"}},
)
def list_support_assignees(token: Optional[str] = Depends(_cookie)) -> SupportAssigneeListOut:
    with _operator(token) as (access, op):
        rows = access.list_support_assignees(op)
    return SupportAssigneeListOut(assignees=[SupportAssigneeOut(**r) for r in rows])


@router.get(
    "/support/tickets/{ticket_id}",
    response_model=SupportTicketOut,
    summary="One support ticket with its whole thread (audited)",
    responses=_SUPPORT_REFUSALS,
)
def get_support_ticket(ticket_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> SupportTicketOut:
    with _operator(token) as (access, op):
        row = access.get_support_ticket(op, ticket_id)
    return _support_ticket(row)


@router.get(
    "/support/tickets/{ticket_id}/attachment",
    summary="The ticket's attachment, as a download (audited)",
    responses={**_SUPPORT_REFUSALS, 200: {"content": {"image/png": {}, "image/jpeg": {}, "text/plain": {}}}},
    response_class=Response,
)
def get_support_attachment(ticket_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> Response:
    with _operator(token) as (access, op):
        file = access.get_support_attachment(op, ticket_id)
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", file["file_name"]).strip("._")[:120] or "attachment"
    return Response(
        content=file["content"],
        media_type=file["content_type"],
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
            **_NO_STORE,
        },
    )


@router.post(
    "/support/tickets/{ticket_id}/assignment",
    response_model=SupportTicketOut,
    summary="Assign the ticket to an active operator, or to nobody",
    responses=_SUPPORT_REFUSALS,
)
def assign_support_ticket(
    ticket_id: uuid.UUID, payload: SupportAssignmentRequest, token: Optional[str] = Depends(_cookie)
) -> SupportTicketOut:
    with _operator(token) as (access, op):
        row = access.assign_support_ticket(op, ticket_id, payload.assignee_id)
    return _support_ticket(row)


@router.post(
    "/support/tickets/{ticket_id}/replies",
    response_model=SupportTicketOut,
    summary="Reply to the hospital as GEPER support (not on a closed ticket)",
    responses=_SUPPORT_REFUSALS,
)
def reply_support_ticket(
    ticket_id: uuid.UUID, payload: SupportReplyRequest, token: Optional[str] = Depends(_cookie)
) -> SupportTicketOut:
    with _operator(token) as (access, op):
        row = access.reply_support_ticket(op, ticket_id, payload.body)
    return _support_ticket(row, support_mail.GEPER_REPLIED)


@router.post(
    "/support/tickets/{ticket_id}/status",
    response_model=SupportTicketOut,
    summary="Set the ticket's status (any of the five, closing included)",
    responses=_SUPPORT_REFUSALS,
)
def set_support_status(
    ticket_id: uuid.UUID, payload: SupportStatusRequest, token: Optional[str] = Depends(_cookie)
) -> SupportTicketOut:
    with _operator(token) as (access, op):
        row = access.set_support_status(op, ticket_id, payload.status)
    return _support_ticket(row, support_mail.GEPER_STATUS)


# ── the support desk's basics (migration 0059): internal notes, metrics, response-time targets and the help notes Soma answers from ─────


class SupportNoteRequest(_Body):
    #: an internal note for GEPER's support team; never shown to the hospital, emailed or put in a reply file
    body: str = Field(min_length=1, max_length=5000)


class SupportNoteOut(BaseModel):
    note_id: uuid.UUID
    body: str
    operator_id: uuid.UUID
    author_name: Optional[str] = None
    created_at: _dt.datetime


class SupportNoteListOut(BaseModel):
    notes: List[SupportNoteOut]


class SupportSlaTargetOut(BaseModel):
    first_response_minutes: int
    resolution_minutes: int


class SupportSlaTargetsOut(BaseModel):
    targets: Dict[str, SupportSlaTargetOut]


class SupportMetricsCountOut(BaseModel):
    org_id: Optional[uuid.UUID] = None
    organisation_name: Optional[str] = None
    operator_id: Optional[uuid.UUID] = None
    name: Optional[str] = None
    open: Optional[int] = None
    replies: Optional[int] = None


class SupportMetricsOut(BaseModel):
    days: int
    since: _dt.datetime
    generated_at: _dt.datetime
    raised: int
    solved: int
    median_first_response_minutes: Optional[float] = None
    median_resolution_minutes: Optional[float] = None
    first_response_met: int
    first_response_missed: int
    resolution_met: int
    resolution_missed: int
    open_total: int
    unassigned_open: int
    overdue_now: int
    due_soon_now: int
    open_by_status: Dict[str, int]
    open_by_priority: Dict[str, int]
    open_by_hospital: List[SupportMetricsCountOut]
    open_by_assignee: List[SupportMetricsCountOut]
    replies_by_operator: List[SupportMetricsCountOut]
    targets: Dict[str, SupportSlaTargetOut]


class SupportHelpNoteOut(BaseModel):
    file: str
    title: str
    #: draft, approved or reviewed (reviewed counts as approved). Only approved notes are used by Soma
    status: str
    approved: bool
    text: str


class SupportHelpNoteListOut(BaseModel):
    notes: List[SupportHelpNoteOut]
    #: where the notes live; a note is approved by changing its `status:` line there (a reviewed change to the repository)
    directory: str


@router.get(
    "/support/tickets/{ticket_id}/notes",
    response_model=SupportNoteListOut,
    summary="GEPER's internal notes on a ticket (support team only; never shown to the hospital)",
    responses=_SUPPORT_REFUSALS,
)
def list_support_notes(ticket_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> SupportNoteListOut:
    with _operator(token) as (access, op):
        rows = access.support_notes(op, ticket_id)
    return SupportNoteListOut(notes=[SupportNoteOut(**r) for r in rows])


@router.post(
    "/support/tickets/{ticket_id}/notes",
    response_model=SupportNoteListOut,
    status_code=status.HTTP_201_CREATED,
    summary="Add an internal note (a support agent, lead or admin; audited without its text; sends nothing to the hospital)",
    responses={**_SUPPORT_REFUSALS, 403: {"description": "`role_not_permitted` (a support viewer)"}},
)
def add_support_note(
    ticket_id: uuid.UUID, payload: SupportNoteRequest, token: Optional[str] = Depends(_cookie)
) -> SupportNoteListOut:
    with _operator(token) as (access, op):
        rows = access.add_support_note(op, ticket_id, payload.body)
    return SupportNoteListOut(notes=[SupportNoteOut(**r) for r in rows])


@router.get(
    "/support/metrics",
    response_model=SupportMetricsOut,
    summary="The support desk's numbers over the last `days` days and right now (aggregates only)",
    responses={401: {"description": "Authentication failed"}},
)
def support_metrics(
    days: int = Query(default=30, ge=1, le=365), token: Optional[str] = Depends(_cookie)
) -> SupportMetricsOut:
    with _operator(token) as (access, op):
        row = access.support_metrics(op, days)
    return SupportMetricsOut(**row)


@router.get(
    "/support/sla-targets",
    response_model=SupportSlaTargetsOut,
    summary="GEPER's response-time targets per priority, in minutes (CLINICAL_SUPPORT_SLA_TARGETS)",
    responses={401: {"description": "Authentication failed"}},
)
def support_sla_targets(token: Optional[str] = Depends(_cookie)) -> SupportSlaTargetsOut:
    from clinical import support_tickets as st

    with _operator(token) as (access, op):
        access.require(op, "ticket_read")
    return SupportSlaTargetsOut(targets=st.sla_targets())


@router.get(
    "/support/help-notes",
    response_model=SupportHelpNoteListOut,
    summary="Every Soma help note with its status, for review. Read only: a note is approved by a reviewed change to its file",
    responses={401: {"description": "Authentication failed"}},
)
def support_help_notes(token: Optional[str] = Depends(_cookie)) -> SupportHelpNoteListOut:
    with _operator(token) as (access, op):
        access.require(op, "ticket_read")
    directory = support_soma.help_dir()
    return SupportHelpNoteListOut(
        notes=[SupportHelpNoteOut(**n) for n in support_soma.list_help_notes(directory)],
        directory="soma-chatbot/knowledge/geper-help" if directory == support_soma.HELP_DIR_DEFAULT else directory.name,
    )


# ── Soma for support staff (clinical/support_soma.py): a summary, similar solved tickets and a DRAFT reply from APPROVED help notes. Each
# reads the ticket through the operator's own bound transaction (opening it writes the usual audit row), the transaction ends, and only then
# is GEPER's own model asked. Nothing here writes a reply: the operator edits the draft and sends it on the ordinary reply route. Ticket text
# is redacted (patient-like data, email addresses) before it reaches the model or the answer, and no hospital or person name is sent to it.


class SupportSomaSummaryOut(BaseModel):
    summary: str
    #: false when Soma's model is off or did not answer: the summary was then put together from the ticket's own words
    used_model: bool


class SupportSomaSimilarTicketOut(BaseModel):
    ticket_id: uuid.UUID
    reference: str
    subject: str
    category: str
    status: str
    updated_at: _dt.datetime
    #: the solved ticket came from the same hospital as this one
    same_hospital: bool
    shared_words: List[str]


class SupportSomaSimilarOut(BaseModel):
    tickets: List[SupportSomaSimilarTicketOut]


class SupportSomaSourceOut(BaseModel):
    title: str
    heading: str
    file: str


class SupportSomaReplyDraftOut(BaseModel):
    #: the DRAFT reply, or null when no approved help note fits (`reason` then says `no_approved_help_note`). It is never sent by this route
    draft: Optional[str] = None
    sources: List[SupportSomaSourceOut]
    used_model: bool
    reason: Optional[str] = None


_SOMA_SOLVED_SCAN = 200


@router.post(
    "/support/tickets/{ticket_id}/soma/summary",
    response_model=SupportSomaSummaryOut,
    summary="Soma: a short summary of the ticket for the operator (reads the ticket, audited; sends nothing)",
    responses=_SUPPORT_REFUSALS,
)
def soma_support_summary(ticket_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> SupportSomaSummaryOut:
    with _operator(token) as (access, op):
        view = dict(access.get_support_ticket(op, ticket_id))
    return SupportSomaSummaryOut(**support_soma.summary(view))


@router.get(
    "/support/tickets/{ticket_id}/soma/similar",
    response_model=SupportSomaSimilarOut,
    summary="Soma: solved tickets that look like this one (subjects only; sends nothing)",
    responses=_SUPPORT_REFUSALS,
)
def soma_support_similar(ticket_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> SupportSomaSimilarOut:
    with _operator(token) as (access, op):
        view = dict(access.get_support_ticket(op, ticket_id))
        solved = [
            {**r, "reference": _support_reference(r["ticket_id"])}
            for state in ("resolved", "closed")
            for r in access.list_support_tickets(op, state, None, None, False, _SOMA_SOLVED_SCAN, 0)
        ]
    return SupportSomaSimilarOut(tickets=[SupportSomaSimilarTicketOut(**t) for t in support_soma.similar(view, solved)])


@router.post(
    "/support/tickets/{ticket_id}/soma/reply-draft",
    response_model=SupportSomaReplyDraftOut,
    summary="Soma: a DRAFT reply from GEPER's approved help notes, for the operator to edit and send themselves (sends nothing)",
    responses={**_SUPPORT_REFUSALS, 403: {"description": "`role_not_permitted` (a support viewer)"}},
)
def soma_support_reply_draft(ticket_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> SupportSomaReplyDraftOut:
    with _operator(token) as (access, op):
        access.require(op, "ticket_work")  # a draft reply is for those who may reply; a support viewer reads only (migration 0054)
        view = dict(access.get_support_ticket(op, ticket_id))
    return SupportSomaReplyDraftOut(**support_soma.reply_draft(view))


# ── support access: what the hospital's Administrator has allowed on ONE ticket, for a few hours. These three are READ ONLY (the fixes a
# "read and fix" grant allows are the `/actions/*` routes below); never patient records, reports
# or samples (the database functions cannot reach those tables); each read is in that hospital's audit trail with the ticket and the grant.

_ACCESS_REFUSALS: Dict[Union[int, str], Dict[str, Any]] = {
    401: {"description": "Authentication failed"},
    403: {"description": "`support_access_not_granted`: the hospital has not allowed access on this ticket, or it has ended or expired"},
    404: {"description": "No such ticket"},
}


@router.get(
    "/support/tickets/{ticket_id}/access/settings",
    response_model=SupportAccessSettingsOut,
    summary="The hospital's settings, while it allows support access on this ticket (audited)",
    responses=_ACCESS_REFUSALS,
)
def support_access_settings(ticket_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> SupportAccessSettingsOut:
    with _operator(token) as (access, op):
        row = access.support_access_settings(op, ticket_id)
    return SupportAccessSettingsOut(**row)


@router.get(
    "/support/tickets/{ticket_id}/access/users",
    response_model=SupportAccessUserListOut,
    summary="The hospital's staff accounts and their sign-in state, while it allows support access on this ticket (audited)",
    responses=_ACCESS_REFUSALS,
)
def support_access_users(ticket_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> SupportAccessUserListOut:
    with _operator(token) as (access, op):
        rows = access.support_access_users(op, ticket_id)
    return SupportAccessUserListOut(users=[SupportAccessUserOut(**r) for r in rows])


@router.get(
    "/support/tickets/{ticket_id}/access/errors",
    response_model=SupportAccessErrorListOut,
    summary="The hospital's recent failed and refused actions (no record ids or details), while it allows support access (audited)",
    responses=_ACCESS_REFUSALS,
)
def support_access_errors(
    ticket_id: uuid.UUID,
    days: int = Query(default=7, ge=1, le=30),
    limit: int = Query(default=100, ge=1, le=500),
    token: Optional[str] = Depends(_cookie),
) -> SupportAccessErrorListOut:
    with _operator(token) as (access, op):
        rows = access.support_access_errors(op, ticket_id, days, limit)
    return SupportAccessErrorListOut(errors=[SupportAccessErrorOut(**r) for r in rows])


# ── safe fixes (migration 0053): only while the hospital has allowed "read and fix" on THIS ticket. Each needs a FRESH authenticator code
# (`totp_code`), is written to that hospital's audit trail and to the ticket, and emails the Administrator who raised it and GEPER support.
# None of them can reach patient records, reports, samples or clinical sign-off, change a role, or show or set a password.

_ACTION_REFUSALS: Dict[Union[int, str], Dict[str, Any]] = {
    401: {"description": "Authentication failed"},
    403: {
        "description": "`support_access_not_granted` (no live grant) / `support_actions_not_allowed` (the grant is read only) / "
        "`support_action_target_not_allowed` (an Administrator, the granting Administrator or a disabled account) / `step_up_failed`"
    },
    404: {"description": "No such ticket, or no such staff account at that hospital"},
    409: {
        "description": "`support_action_unchanged` (nothing to fix) / `organisation_not_active` / `support_reset_needs_mail` (mail or the "
        "staff portal's reset page is not set up: the Administrator resets instead)"
    },
    422: {"description": "`field_not_editable` (not one of the allowed settings) / `field_patch_invalid` / a malformed body"},
}


class SupportActionStaffRequest(StepUp):
    #: the staff account at the grant's hospital (`user_id` in the access/users read)
    staff_account_id: uuid.UUID


class SupportActionSettingRequest(StepUp):
    #: one of address_line1, address_line2, city, region, postal_code, country (the hospital's postal address; nothing else)
    setting: str = Field(min_length=1, max_length=64)
    #: the new value (one line); null or empty clears it
    value: Optional[str] = Field(default=None, max_length=500)


class SupportActionOut(BaseModel):
    action_id: uuid.UUID
    action: str
    target_user_id: Optional[uuid.UUID] = None
    target_name: Optional[str] = None
    #: reset only: the staff member's own address the link went to (the link itself is never shown), when it expires and how many sessions ended
    sent_to: Optional[str] = None
    link_expires_at: Optional[_dt.datetime] = None
    sessions_ended: Optional[int] = None
    setting: Optional[str] = None
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    created_at: _dt.datetime
    ticket: SupportTicketOut


def _support_action(result: Dict[str, Any]) -> SupportActionOut:
    """After the commit: the emails (both sides), then the answer without the ticket's `notify_email`."""
    ticket = dict(result["ticket"])
    support_mail.notify(support_mail.GEPER_ACTION, {**ticket, "support_action": result.get("action")})
    fields = {k: v for k, v in result.items() if k != "ticket"}
    return SupportActionOut(**fields, ticket=_support_ticket(ticket))


@router.post(
    "/support/tickets/{ticket_id}/actions/unlock",
    response_model=SupportActionOut,
    summary="Unlock a staff account at this hospital, while it allows read and fix on this ticket (step-up, audited)",
    responses=_ACTION_REFUSALS,
)
def support_action_unlock(
    ticket_id: uuid.UUID, payload: SupportActionStaffRequest, token: Optional[str] = Depends(_cookie)
) -> SupportActionOut:
    with _operator(token) as (access, op):
        result = access.support_action_unlock(op, ticket_id, payload.staff_account_id, payload.totp_code)
    return _support_action(result)


@router.post(
    "/support/tickets/{ticket_id}/actions/reset-sign-in",
    response_model=SupportActionOut,
    summary="End a staff member's sessions and email THEM a link to set their own password (step-up, audited; never for an Administrator)",
    responses=_ACTION_REFUSALS,
)
def support_action_reset_sign_in(
    ticket_id: uuid.UUID, payload: SupportActionStaffRequest, token: Optional[str] = Depends(_cookie)
) -> SupportActionOut:
    from clinical import support_actions

    with _operator(token) as (access, op):
        result, link_token = access.support_action_reset_sign_in(op, ticket_id, payload.staff_account_id, payload.totp_code)
    support_actions.send_reset_link(result, link_token, (result.get("ticket") or {}).get("organisation_name"))
    del link_token
    return _support_action(result)


@router.post(
    "/support/tickets/{ticket_id}/actions/setting",
    response_model=SupportActionOut,
    summary="Change one allowed hospital setting (its postal address), while it allows read and fix on this ticket (step-up, audited)",
    responses=_ACTION_REFUSALS,
)
def support_action_setting(
    ticket_id: uuid.UUID, payload: SupportActionSettingRequest, token: Optional[str] = Depends(_cookie)
) -> SupportActionOut:
    with _operator(token) as (access, op):
        result = access.support_action_set_setting(op, ticket_id, payload.setting, payload.value, payload.totp_code)
    return _support_action(result)


# ── tickets from hospitals on their own servers (clinical/support_exchange.py) ─────────────────────────────────────────────────────────
#
# The hospital's Administrator emails a signed ticket file to support@geper.in (or, on the approved link, it waits in the inbox below).
# The operator imports it; the answer goes back as a signed reply file. Signatures are checked before anything is written.

_EXCHANGE_REFUSALS: Dict[Union[int, str], Dict[str, Any]] = {
    401: {"description": "Authentication failed"},
    404: {"description": "No such ticket"},
    409: {"description": "`support_file_conflict` / `support_ticket_not_imported` / `support_exchange_not_set_up`"},
    422: {"description": "`invalid_support_file` / `support_file_signature_invalid` / `support_file_wrong_direction` / "
          "`support_file_unknown_hospital`"},
}


class SupportFileIn(_Body):
    #: the hospital's file: the JSON object itself, or its text (or base64 of it)
    file: Any = None


class SupportImportOut(BaseModel):
    ticket: SupportTicketOut
    created: bool
    messages_added: int


class SupportInboxItemOut(BaseModel):
    name: str
    org_id: uuid.UUID
    organisation_name: Optional[str] = None
    ticket_id: Optional[uuid.UUID] = None
    reference: Optional[str] = None
    subject: Optional[str] = None
    issued_at: Optional[str] = None


class SupportInboxOut(BaseModel):
    files: List[SupportInboxItemOut]


class SupportInboxImportOut(BaseModel):
    imported: int
    refused: int
    tickets: List[SupportTicketOut]


def _leave_reply_for_link(row: Dict[str, Any]) -> None:
    """Best effort: never fails the operator's request (the operator can still download the reply file and email it)."""
    from clinical import support_exchange as sx

    try:
        if not row.get("imported_at") or str(row.get("org_id")) not in sx.linked_orgs():
            return
        key = sx.geper_key_for(row["org_id"])
        if key is not None:
            sx.outbox_save(sx.reply_file(row, key))
    except Exception:  # noqa: BLE001 - a full disk or a bad setting must not undo a committed reply
        logging.getLogger(__name__).warning("support link: the reply file was not left for the hospital")


def _imported(row: Dict[str, Any]) -> SupportImportOut:
    created = bool(row.pop("import_created", False))
    added = int(row.pop("import_messages_added", 0) or 0)
    return SupportImportOut(ticket=_support_ticket(row), created=created, messages_added=added)


@router.post(
    "/support/import",
    response_model=SupportImportOut,
    summary="Import an offline hospital's signed ticket file (creates the ticket, or adds the hospital's newer replies)",
    responses=_EXCHANGE_REFUSALS,
)
def import_support_ticket(payload: SupportFileIn, token: Optional[str] = Depends(_cookie)) -> SupportImportOut:
    with _operator(token) as (access, op):
        row = access.import_support_ticket(op, payload.file)
    return _imported(row)


@router.get(
    "/support/tickets/{ticket_id}/reply-file",
    summary="GEPER's signed reply file for an imported ticket, to email to the hospital (audited read)",
    responses={**_EXCHANGE_REFUSALS, 200: {"content": {"application/json": {}}}},
    response_class=Response,
)
def support_reply_file(ticket_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> Response:
    from clinical import support_exchange as sx

    with _operator(token) as (access, op):
        payload = access.support_reply_file(op, ticket_id)
    return Response(
        content=sx.encode(payload),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{sx.file_name(payload)}"', "X-Content-Type-Options": "nosniff", **_NO_STORE},
    )


@router.get(
    "/support/tickets/{ticket_id}/help-note-draft",
    summary="A draft Soma help note from a solved ticket, for GEPER to edit and approve (audited read)",
    responses={409: {"description": "`support_ticket_not_solved`"}, 200: {"content": {"text/markdown": {}}}},
    response_class=Response,
)
def support_help_note_draft(ticket_id: uuid.UUID, token: Optional[str] = Depends(_cookie)) -> Response:
    with _operator(token) as (access, op):
        text = access.support_help_note_draft(op, ticket_id)
    return Response(
        content=text,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="help-note-{ticket_id}.md"', "X-Content-Type-Options": "nosniff", **_NO_STORE},
    )


@router.get(
    "/support/inbox",
    response_model=SupportInboxOut,
    summary="Ticket files delivered over the approved link, waiting to be imported",
    responses={401: {"description": "Authentication failed"}},
)
def support_inbox(token: Optional[str] = Depends(_cookie)) -> SupportInboxOut:
    from clinical import support_exchange as sx

    with _operator(token) as (access, op):
        access.require(op, "ticket_read")
        items = sx.inbox_list()
    out = []
    for item in items:
        data = item["data"]
        ticket = data.get("ticket") or {}
        try:
            ticket_id = uuid.UUID(str(ticket.get("ticket_id")))
        except ValueError:
            ticket_id = None
        out.append(
            SupportInboxItemOut(
                name=item["name"],
                org_id=data["org_id"],
                organisation_name=data.get("organisation_name") if isinstance(data.get("organisation_name"), str) else None,
                ticket_id=ticket_id,
                reference=_support_reference(ticket_id) if ticket_id else None,
                subject=str(ticket.get("subject"))[:200] if ticket.get("subject") else None,
                issued_at=str(data.get("issued_at"))[:40] if data.get("issued_at") else None,
            )
        )
    return SupportInboxOut(files=out)


@router.post(
    "/support/inbox/import",
    response_model=SupportInboxImportOut,
    summary="Import every ticket file waiting in the link inbox (each one checked and audited; a refused file is set aside)",
    responses={401: {"description": "Authentication failed"}, 403: {"description": "`role_not_permitted` (a support viewer)"}},
)
def import_support_inbox(token: Optional[str] = Depends(_cookie)) -> SupportInboxImportOut:
    from clinical import support_exchange as sx

    # migration 0054: check the role BEFORE touching the inbox, so a refused role (a viewer) is a 403 and never sets a hospital's file aside
    with _operator(token) as (access, op):
        access.require(op, "ticket_work")
    imported: List[SupportTicketOut] = []
    refused = 0
    for item in sx.inbox_list():
        try:
            with _operator(token) as (access, op):
                row = access.import_support_ticket(op, item["data"])
        except HTTPException as exc:
            if exc.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_429_TOO_MANY_REQUESTS, status.HTTP_503_SERVICE_UNAVAILABLE):
                raise
            refused += 1
            sx.inbox_set_aside(item["path"])
            continue
        imported.append(_imported(row).ticket)
        sx.inbox_done(item["path"])
    if not imported and not refused:
        with _operator(token):
            pass  # an empty inbox still needs a signed-in operator
    return SupportInboxImportOut(imported=len(imported), refused=refused, tickets=imported)
