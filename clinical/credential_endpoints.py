"""
clinical/credential_endpoints.py
────────────────────────────────
AUTH-14: THE CREDENTIAL LIFECYCLE OVER HTTP -- change, reset, unlock, and the staff-creation route -- in the part that does not
depend on an authentication-policy decision.

THE SEVEN ROUTES

  POST /auth/password                          a staff user changes THEIR OWN password (current password required)
  POST /portal/password                        a patient changes THEIR OWN portal password (current password required)
  POST /admin/users                            an Administrator creates a staff account in THEIR OWN organisation
  POST /admin/users/{user_id}/password         an Administrator resets a staff user's password (hand-over; ends their sessions)
  POST /admin/users/{user_id}/unlock           an Administrator clears a staff lockout
  POST /admin/patient-logins/{id}/password     an Administrator resets a patient's portal password (hand-over; ends their sessions)
  POST /admin/patient-logins/{id}/unlock       an Administrator clears a patient lockout

WHAT IS NOT HERE, because each is a decision or an outside dependency (see the AUTH-14 register entry and the closure report):
a minimum length or character rules (D-08), a reset the user starts by e-mail (no outbound channel), and refusing a session because
`password_reset_required` is set (a session-layer change).

THE TWO CONNECTIONS. Under the bound architecture the request role cannot read or write a staff `password_hash`, so the two staff
routes that do (`/auth/password`, `/admin/users/{id}/password`) take a SECOND data-access dependency, `_get_auth_data_access`, the
authenticator connection (clinical_auth). Nothing about its trust changes: the route authenticates the caller on the REQUEST
connection first (`_get_session`, a live token validated by the database), and only then hands the validated `Session` to the
authenticator-side method, which re-reads the caller's roles from `role_assignments` for the gated call. The authenticator never
decides who the caller is; it is told by code that has just proved it. `/portal/password` does the same for the patient. The other
routes touch nothing the request role cannot and use the request connection alone.

THE SAME DISCIPLINE AS LOGIN
  * Re-authentication failures are the one `_anonymous_refusal()` (401, GENERIC_AUTH_ERROR): wrong current password, locked,
    disabled and system accounts, no such row -- indistinguishable, counted toward the same lockout, audited with the real reason.
  * The two self-service routes are THROTTLED per account (a separate in-process window from login's, keyed on the account, not the
    address: a stolen session cannot guess the current password faster than login allows, and a colleague behind the same NAT is
    not locked out by it). The window opens only AFTER the session is validated, so an anonymous caller cannot spend it.
  * Request bodies forbid unknown fields and carry no organisation, no actor and no target other than the path.
  * The administrative routes use the shared refusal vocabulary of `admin_endpoints` (401 / 403 / 404, one body each).
  * No password is echoed, logged, audited or put in an error text.
"""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from clinical import phone_verify, sms_gateway
from clinical.admin_endpoints import ErrorResponse, _forbidden, _not_found, _target
from clinical import shared_throttle as _shared_throttle
from clinical.auth_endpoints import _InProcessLoginThrottle, _client_ip, _int_env
from clinical.data_access import (
    PatientLoginPhoneInUseError,
    AuthenticationError,
    AuthorizationError,
    DataAccess,
    IdentityVerification,
    InvalidPasswordError,
    MfaRecoveryError,
    NotFoundError,
    PasswordUnchangedError,
    PatientSession,
    SelfPasswordResetError,
    Session,
    StepUpVerificationError,
    UserEmailInUseError,
)
from clinical.endpoints import (
    _SESSION_COOKIE,
    _anonymous_refusal,
    _clear_session_cookie,
    _get_auth_data_access,
    _get_data_access,
    _get_session,
    _get_session_password_change_allowed,
)
from clinical.portal_endpoints import (
    _PATIENT_SESSION_COOKIE,
    _get_patient_session,
    _get_patient_session_password_change_allowed,
)
from clinical.route_classes import BoundedBodyRoute, PrivateRoute

# The two self-service routes and the portal route share ONE throttle class with login and a window of their own. Keyed on the
# account (see `_rate_limit_*`), so `CLINICAL_PASSWORD_MAX_TRACKED_ACCOUNTS` bounds the table, not a source-address count.
_PASSWORD_MAX_ATTEMPTS = _int_env("CLINICAL_PASSWORD_MAX_ATTEMPTS_PER_WINDOW", 10)
_PASSWORD_WINDOW_SECONDS = _int_env("CLINICAL_PASSWORD_WINDOW_SECONDS", 60)
# BE-008: shared across workers like login (clinical/shared_throttle.py). The key is the account, hashed before it is stored.
_PASSWORD_THROTTLE = _shared_throttle.SharedThrottle(
    "password",
    _InProcessLoginThrottle(
        _PASSWORD_MAX_ATTEMPTS, _PASSWORD_WINDOW_SECONDS, _int_env("CLINICAL_PASSWORD_MAX_TRACKED_ACCOUNTS", 4096)
    ),
    max_attempts=_PASSWORD_MAX_ATTEMPTS,
    window_seconds=_PASSWORD_WINDOW_SECONDS,
    role="auth",
)

router = APIRouter(tags=["credentials"], route_class=BoundedBodyRoute)
admin_router = APIRouter(prefix="/admin", tags=["administration"], route_class=BoundedBodyRoute)


def _throttle(key: str) -> None:
    retry_after = _PASSWORD_THROTTLE.check(key)
    if retry_after is None:
        return
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many password attempts. Try again shortly.",
        headers={"Retry-After": str(retry_after)},
    )


def _rate_limit_staff_password_change(session: Session = Depends(_get_session_password_change_allowed)) -> None:
    """AUTH-14: the throttle of the change-own-password route, which must stay reachable for a session whose account has
    `password_reset_required` set (every other route refuses such a session with 403 `password_change_required`)."""
    _throttle(f"staff:{session.user_id}")


def _rate_limit_staff(session: Session = Depends(_get_session)) -> None:
    """Declared AFTER the session dependency (it needs it): an unauthenticated caller is refused 401 first and spends nothing."""
    _throttle(f"staff:{session.user_id}")


def _rate_limit_patient_password_change(
    patient_session: PatientSession = Depends(_get_patient_session_password_change_allowed),
) -> None:
    """The patient twin of `_rate_limit_staff_password_change`."""
    _throttle(f"patient:{patient_session.patient_login_id}")


def _rate_limit_patient(patient_session: PatientSession = Depends(_get_patient_session)) -> None:
    _throttle(f"patient:{patient_session.patient_login_id}")


# ─── request and response models ─────────────────────────────────────────────


class PasswordChangeRequest(BaseModel):
    """
    The caller's OWN credential: no user id, no organisation, no target. Lengths are bounded so a body cannot be an unbounded
    write; whether the new password is acceptable is the domain's (`validate_password`), reported as a fixed-text 400.
    """

    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)


class PasswordSetRequest(BaseModel):
    """
    An Administrator's hand-over password. NOT VALIDATED HERE, for the reason `PatientLoginEnrolmentRequest` states: pydantic runs
    before the role gate inside the domain method, so a constraint here would answer a caller holding no Administrator role.
    """

    model_config = ConfigDict(extra="forbid")

    password: str


class StaffUserCreateRequest(BaseModel):
    """
    No `org_id` (the caller's session names it), no roles (`assign_role` grants them), no flags. The three identity fields are the
    signing-identity columns `create_user` already accepts. Unvalidated here for the same reason as the model above.
    """

    model_config = ConfigDict(extra="forbid")

    email: str
    password: str
    full_name: Optional[str] = None
    registration_number: Optional[str] = None
    hospital: Optional[str] = None


class StaffUserCreated(BaseModel):
    user_id: str


# ─── self-service ────────────────────────────────────────────────────────────


def _bad_new_password(exc: Exception) -> HTTPException:
    """400 with the domain's FIXED text (it names the rule, never a password). Only the caller's own input is described."""
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post(
    "/auth/password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="A staff user changes their own password",
    responses={
        204: {
            "description": "Changed; the calling session is ended and the cookie cleared (sign in again with the new password)"
        },
        400: {"model": ErrorResponse, "description": "The new password cannot be stored, or is the current one"},
        401: {"model": ErrorResponse, "description": "Not authenticated, or the current password is wrong"},
        429: {"description": "Too many attempts for this account"},
    },
)
def change_own_password(
    payload: PasswordChangeRequest,
    request: Request,
    session: Session = Depends(_get_session_password_change_allowed),  # AUTH-14: reachable while a change is REQUIRED
    _throttle_check: None = Depends(_rate_limit_staff_password_change),
    web: DataAccess = Depends(_get_data_access),
    auth: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """
    `DataAccess.change_own_password` on the authenticator connection, then the caller's own logout on the request connection.

    A WRONG CURRENT PASSWORD IS THE GENERIC 401, not a 400 and not a 403: it is a failed authentication and answers like one,
    after the same counted attempt login would have made. Everything the caller can learn about the NEW password (too long, empty,
    unchanged) is a 400 with fixed text and is decided before the current password is looked at.

    THE CALLING SESSION ENDS. The cookie is cleared and the session terminated server-side, so the caller signs in again with the
    new password. Under the bound architecture this is the ONLY session this route can end (the authenticator holds no UPDATE on
    `sessions`); the user's other sessions live until their windows close -- the migration that would close that is in the report.
    """
    try:
        auth.change_own_password(
            session, payload.current_password, payload.new_password, ip_address=_client_ip(request)
        )
    except AuthenticationError:
        raise _anonymous_refusal()
    except (InvalidPasswordError, PasswordUnchangedError, ValueError) as exc:
        raise _bad_new_password(exc)
    web.terminate_my_session(session)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _clear_session_cookie(response, _SESSION_COOKIE, path="/")
    return response


@router.post(
    "/portal/password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="A patient changes their own portal password",
    responses={
        204: {"description": "Changed; the calling session is ended and the cookie cleared"},
        400: {"model": ErrorResponse, "description": "The new password cannot be stored, or is the current one"},
        401: {"model": ErrorResponse, "description": "Not authenticated, or the current password is wrong"},
        429: {"description": "Too many attempts for this account"},
    },
)
def change_own_portal_password(
    payload: PasswordChangeRequest,
    request: Request,
    patient_session: PatientSession = Depends(
        _get_patient_session_password_change_allowed
    ),  # AUTH-14: reachable while required
    _throttle_check: None = Depends(_rate_limit_patient_password_change),
    web: DataAccess = Depends(_get_data_access),
    auth: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """`change_own_password` for the patient principal. No patient identifier exists on this route: the credential is the session's."""
    try:
        auth.change_own_patient_password(
            patient_session, payload.current_password, payload.new_password, ip_address=_client_ip(request)
        )
    except AuthenticationError:
        raise _anonymous_refusal()
    except (InvalidPasswordError, PasswordUnchangedError, ValueError) as exc:
        raise _bad_new_password(exc)
    web.terminate_my_patient_session(patient_session)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _clear_session_cookie(response, _PATIENT_SESSION_COOKIE, path="/portal")
    return response


# ─── the patient's mobile number, for text-message sign-in codes ─────────────
#
# SETTING, CHANGING OR REMOVING THE NUMBER NEEDS THE OWNER'S PERMISSION FIRST (`clinical/phone_verify.py`): a code sent to
# where the account's sign-in codes go today -- its confirmed number, or its e-mail address (which is how a patient who
# signs in with Google or Microsoft, and has no password, proves it) -- comes back through `/portal/phone/authorise/confirm`.
# Without it a stolen session could point every later sign-in code at a phone of its own and keep the account. The
# permission belongs to the session that earned it, lasts ten minutes, and is spent by the one change it allowed. No code
# is ever returned, logged or audited; the audit row of the change names only which of the two the permission came from.

_portal_phone_router = APIRouter(route_class=PrivateRoute)


def _rate_limit_patient_phone(patient_session: PatientSession = Depends(_get_patient_session)) -> None:
    _throttle(f"patient-phone:{patient_session.patient_login_id}")


class PhoneStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: str = Field(min_length=1, max_length=40)


class PhoneConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=12)


class PhoneAuthoriseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Where the code should go; by default the confirmed number if there is one, else the e-mail address.
    via: Optional[Literal["phone", "email"]] = None


def _phone_keys(patient_session: PatientSession) -> tuple[str, str]:
    return str(patient_session.patient_login_id), str(patient_session.session_id)


def _permission_required() -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="current_contact_code_required")


@_portal_phone_router.get(
    "/portal/phone", summary="Whether a number is saved for sign-in codes, and where a code is waiting"
)
def portal_phone_status(
    patient_session: PatientSession = Depends(_get_patient_session),
    auth: DataAccess = Depends(_get_auth_data_access),
) -> dict:
    phone = auth.patient_login_phone(patient_session.patient_login_id, patient_session.org_id)
    account, session_key = _phone_keys(patient_session)
    return {
        "available": sms_gateway.enabled(),
        "saved": sms_gateway.hint(phone) if phone else None,
        "code_sent_to": phone_verify.waiting_for(account),
        "change_code_sent_to": phone_verify.authorise_waiting_for(account),
        "change_allowed": phone_verify.authorised(account, session_key),
    }


@_portal_phone_router.post(
    "/portal/phone/authorise",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Sends a code to the account's CURRENT number or e-mail address: its return allows the sign-in number to be changed",
    responses={
        409: {
            "model": ErrorResponse,
            "description": "`no_way_to_send_code`: no confirmed number or e-mail address a code can reach",
        },
        429: {"description": "Too many codes asked for"},
        503: {"description": "The code could not be sent"},
    },
)
def portal_phone_authorise_start(
    payload: PhoneAuthoriseRequest,
    patient_session: PatientSession = Depends(_get_patient_session),
    _throttle_check: None = Depends(_rate_limit_patient_phone),
    web: DataAccess = Depends(_get_data_access),
    auth: DataAccess = Depends(_get_auth_data_access),
) -> dict:
    account, session_key = _phone_keys(patient_session)
    current_phone = auth.patient_login_phone(patient_session.patient_login_id, patient_session.org_id)
    email = web.get_my_account(patient_session)["email"]
    try:
        sent_to = phone_verify.authorise_start(account, session_key, current_phone, email, payload.via)
    except phone_verify.NowhereToSend:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="no_way_to_send_code")
    except phone_verify.PhoneNotSent as failure:
        code = status.HTTP_429_TOO_MANY_REQUESTS if str(failure) == "too_many" else status.HTTP_503_SERVICE_UNAVAILABLE
        raise HTTPException(status_code=code, detail="code_not_sent")
    return {"code_sent_to": sent_to}


@_portal_phone_router.post(
    "/portal/phone/authorise/confirm",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="The code sent to the current number or e-mail address: allows THIS session one change of the number, for ten minutes",
    responses={400: {"model": ErrorResponse}, 401: {"model": ErrorResponse}, 429: {"description": "Too many attempts"}},
)
def portal_phone_authorise_confirm(
    payload: PhoneConfirmRequest,
    patient_session: PatientSession = Depends(_get_patient_session),
    _throttle_check: None = Depends(_rate_limit_patient_phone),
) -> Response:
    account, session_key = _phone_keys(patient_session)
    try:
        phone_verify.authorise_confirm(account, session_key, payload.code)
    except phone_verify.PhoneCodeWrong:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="wrong_code")
    except phone_verify.PhoneCodeSpent:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="code_expired")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@_portal_phone_router.post(
    "/portal/phone",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Texts a confirmation code to a mobile number the patient wants to use for sign-in codes (after `/portal/phone/authorise`)",
    responses={
        400: {"model": ErrorResponse},
        403: {"model": ErrorResponse, "description": "`current_contact_code_required`"},
        429: {"description": "Too many codes asked for"},
        503: {"description": "The text could not be sent"},
    },
)
def portal_phone_start(
    payload: PhoneStartRequest,
    patient_session: PatientSession = Depends(_get_patient_session),
    _throttle_check: None = Depends(_rate_limit_patient_phone),
) -> dict:
    account, session_key = _phone_keys(patient_session)
    if not phone_verify.authorised(account, session_key):
        raise _permission_required()
    if sms_gateway.normalise_phone(payload.phone) is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid_phone")
    try:
        phone = phone_verify.start(account, payload.phone)
    except phone_verify.PhoneNotSent as failure:
        code = status.HTTP_429_TOO_MANY_REQUESTS if str(failure) == "too_many" else status.HTTP_503_SERVICE_UNAVAILABLE
        raise HTTPException(status_code=code, detail="code_not_sent")
    return {"code_sent_to": sms_gateway.hint(phone)}


@_portal_phone_router.post(
    "/portal/phone/confirm",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="The code texted to the new number: saves it for sign-in codes, and spends the permission",
    responses={
        400: {"model": ErrorResponse},
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse, "description": "`current_contact_code_required`"},
        429: {"description": "Too many attempts"},
    },
)
def portal_phone_confirm(
    payload: PhoneConfirmRequest,
    patient_session: PatientSession = Depends(_get_patient_session),
    _throttle_check: None = Depends(_rate_limit_patient_phone),
    auth: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    account, session_key = _phone_keys(patient_session)
    if not phone_verify.authorised(account, session_key):
        raise _permission_required()
    try:
        phone = phone_verify.confirm(account, payload.code)
    except phone_verify.PhoneCodeWrong:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="wrong_code")
    except phone_verify.PhoneCodeSpent:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="code_expired")
    try:
        channel = phone_verify.spend_permission(account, session_key)
    except phone_verify.NotAuthorised:
        raise _permission_required()
    try:
        auth.set_own_patient_phone(patient_session, phone, authorised_by=channel)
    except PatientLoginPhoneInUseError:
        # 0061: the number belongs to another patient's login. 409, as the staff paths answer it, and the fixed text
        # never repeats the number -- the patient typed it, but the reply must not confirm whose it is.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="number_already_in_use")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@_portal_phone_router.delete(
    "/portal/phone",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Forget the saved number (after `/portal/phone/authorise`): sign-in codes go to e-mail again",
    responses={403: {"model": ErrorResponse, "description": "`current_contact_code_required`"}},
)
def portal_phone_remove(
    patient_session: PatientSession = Depends(_get_patient_session),
    _throttle_check: None = Depends(_rate_limit_patient_phone),
    auth: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    account, session_key = _phone_keys(patient_session)
    try:
        channel = phone_verify.spend_permission(account, session_key)
    except phone_verify.NotAuthorised:
        raise _permission_required()
    phone_verify.forget_new_number(account)
    auth.set_own_patient_phone(patient_session, None, authorised_by=channel)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


router.include_router(_portal_phone_router)


# ─── administration ──────────────────────────────────────────────────────────


@admin_router.post(
    "/users",
    status_code=status.HTTP_201_CREATED,
    response_model=StaffUserCreated,
    summary="Create a staff account in the CALLER'S OWN organisation (DEPRECATED: use POST /admin/invitations)",
    deprecated=True,  # HOSPITAL ONBOARDING (0024, D11): kept, flagged. The Administrator CHOOSES this person's password; an invitation lets the person choose their own.
    responses={
        201: {"description": "Created with no role and `password_reset_required` set"},
        400: {"model": ErrorResponse, "description": "The address or password cannot be stored"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        409: {"model": ErrorResponse, "description": "That address is already used in this organisation"},
    },
)
def create_staff_user(
    body: StaffUserCreateRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> StaffUserCreated:
    """`DataAccess.create_staff_user`, and nothing else. Grant roles afterwards with `POST /admin/users/{id}/roles`."""
    try:
        user_id = dao.create_staff_user(
            session, body.email, body.password, body.full_name, body.registration_number, body.hospital
        )
    except AuthorizationError:
        raise _forbidden()
    except UserEmailInUseError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except (InvalidPasswordError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return StaffUserCreated(user_id=str(user_id))


@admin_router.post(
    "/users/{user_id}/password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Reset a staff user's password in the CALLER'S OWN organisation (hand-over; DEPRECATED: use POST /admin/users/{id}/password-reset-invitation)",
    deprecated=True,  # HOSPITAL ONBOARDING (0024, D11): kept, flagged. The Administrator learns the new password; the reset invitation does not.
    responses={
        204: {"description": "Reset; the user must change it, is unlocked, and their sessions are ended"},
        400: {"model": ErrorResponse, "description": "The password cannot be stored"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted (also: an Administrator's own account)"},
        404: {"model": ErrorResponse, "description": "Not found"},
    },
)
def reset_user_password(
    user_id: str,
    body: PasswordSetRequest,
    session: Session = Depends(_get_session),
    web: DataAccess = Depends(_get_data_access),
    auth: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """
    TWO CALLS, IN THIS ORDER: the password is written first (authenticator connection, one transaction with its audit row), the
    user's sessions are ended second (request connection, through the bound Administrator function). Written first, so the failure
    that leaves something undone leaves the OLD sessions alive with the NEW password in force rather than a locked-out user with
    the old password still valid; and the whole thing is safe to repeat. The legacy mode ends the sessions in the first call too.

    NOT FOR THE CALLER'S OWN ACCOUNT: that is a 403 with its own fixed message (`SelfPasswordResetError`); use `/auth/password`.
    """
    target = _target(user_id)
    try:
        auth.reset_user_password(session, target, body.password)
    except SelfPasswordResetError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except (InvalidPasswordError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    web.end_user_sessions(session, target)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@admin_router.post(
    "/users/{user_id}/unlock",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Clear a staff lockout in the CALLER'S OWN organisation",
    responses={
        204: {"description": "The failed-attempt counter and the lock are cleared"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
    },
)
def unlock_user(
    user_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """`DataAccess.unlock_user`, and nothing else."""
    try:
        dao.unlock_user(session, _target(user_id))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@admin_router.post(
    "/patient-logins/{patient_login_id}/password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Reset a patient's portal password in the CALLER'S OWN organisation (hand-over)",
    responses={
        204: {"description": "Reset; the patient must change it, is unlocked, and their sessions are ended"},
        400: {"model": ErrorResponse, "description": "The password cannot be stored"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
    },
)
def reset_patient_password(
    patient_login_id: str,
    body: PasswordSetRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """`DataAccess.reset_patient_password`, and nothing else: one transaction, session termination included."""
    try:
        dao.reset_patient_password(session, _target(patient_login_id), body.password)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except (InvalidPasswordError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@admin_router.post(
    "/patient-logins/{patient_login_id}/unlock",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Clear a patient portal lockout in the CALLER'S OWN organisation",
    responses={
        204: {"description": "The failed-attempt counter and the lock are cleared"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
    },
)
def unlock_patient_login(
    patient_login_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """`DataAccess.unlock_patient_login`, and nothing else."""
    try:
        dao.unlock_patient_login(session, _target(patient_login_id))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ─── AUTH-15: mandatory second factor -- enrolment codes and the two-custodian recovery ──────────────────────────────────────────


class EnrolmentCodeIssued(BaseModel):
    """The code is shown ONCE; only its bcrypt hash is stored. Hand it to the person out of band."""

    code: str
    expires_at: str


class RecoveryCustodyRequest(BaseModel):
    """
    D-09: what ONE custodian presents when requesting or approving an MFA recovery. NOT VALIDATED HERE (every field is optional free text),
    for the reason `PasswordSetRequest` states: the domain decides, after the role gate, and answers with FIXED texts that never echo
    the code or the free text (pydantic's own 422 would).

    method: one of in_person_id_check | video_id_check | hospital_hr_confirmation (refused otherwise)
    reference: a bounded reference to the verification (ticket, HR case id); verified_by: who verified; totp_code: the caller's OWN fresh
    authenticator code (step-up).
    """

    model_config = ConfigDict(extra="forbid")

    method: Optional[str] = None
    reference: Optional[str] = None
    verified_by: Optional[str] = None
    totp_code: Optional[str] = None


def _custody_arguments(body: Optional[RecoveryCustodyRequest]) -> tuple:
    """(IdentityVerification or None, totp_code or None) from an optional body. An absent body is a refusal made by the domain."""
    if body is None:
        return None, None
    verification = IdentityVerification(
        method=body.method or "", reference=body.reference or "", verified_by=body.verified_by or ""
    )
    return verification, body.totp_code


def _mfa_refusal(exc: MfaRecoveryError) -> HTTPException:
    """409 with the domain's fixed text: the caller is an Administrator, entitled to know why the step was refused. A refused step-up
    (D-09: no fresh second-factor code of the caller's own) is a 403 with its own fixed text: it is the caller's authentication, not
    the state of the recovery."""
    if isinstance(exc, StepUpVerificationError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@admin_router.post(
    "/users/{user_id}/mfa-enrolment-code",
    status_code=status.HTTP_201_CREATED,
    response_model=EnrolmentCodeIssued,
    summary="Issue the one-time code a person needs to enrol their first second factor",
    responses={
        201: {"description": "The code (shown once, valid 24 hours)"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
        409: {"model": ErrorResponse, "description": "Own account, or the account already has a second factor"},
    },
)
def issue_mfa_enrolment_code(
    user_id: str,
    session: Session = Depends(_get_session),
    auth: DataAccess = Depends(_get_auth_data_access),
) -> EnrolmentCodeIssued:
    """`DataAccess.issue_mfa_enrolment_code` on the authenticator connection (the hash column is invisible to the request role)."""
    try:
        issued = auth.issue_mfa_enrolment_code(session, _target(user_id))
    except MfaRecoveryError as exc:
        raise _mfa_refusal(exc)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return EnrolmentCodeIssued(code=issued.code, expires_at=issued.expires_at.isoformat())


@admin_router.post(
    "/users/{user_id}/mfa-recovery/request",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Two-custodian recovery, step 1: request recovery of a person's second factor",
    responses={
        204: {"description": "Recorded; nothing changes for the account until a DIFFERENT Administrator approves"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {
            "model": ErrorResponse,
            "description": "Not permitted, or no valid fresh second-factor code of the caller's own (D-09)",
        },
        404: {"model": ErrorResponse, "description": "Not found"},
        409: {
            "model": ErrorResponse,
            "description": "Own account, no second factor to recover, or no identity verification (D-09)",
        },
    },
)
def request_mfa_recovery(
    user_id: str,
    body: Optional[RecoveryCustodyRequest] = None,
    session: Session = Depends(_get_session),
    auth: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """D-09: custodian 1. Needs the caller's independent identity-verification attestation and a fresh second-factor code of their own."""
    verification, totp_code = _custody_arguments(body)
    try:
        auth.request_mfa_recovery(session, _target(user_id), verification, totp_code)
    except MfaRecoveryError as exc:
        raise _mfa_refusal(exc)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@admin_router.post(
    "/users/{user_id}/mfa-recovery/approve",
    status_code=status.HTTP_201_CREATED,
    response_model=EnrolmentCodeIssued,
    summary="Two-custodian recovery, step 2: a DIFFERENT Administrator approves; the factor is cleared and a new enrolment code issued",
    responses={
        201: {"description": "Factor cleared, sessions ended, new enrolment code (shown once)"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {
            "model": ErrorResponse,
            "description": "Not permitted, or no valid fresh second-factor code of the caller's own (D-09)",
        },
        404: {"model": ErrorResponse, "description": "Not found"},
        409: {
            "model": ErrorResponse,
            "description": "Same person twice, no pending or an expired request, or no identity verification (D-09)",
        },
    },
)
def approve_mfa_recovery(
    user_id: str,
    body: Optional[RecoveryCustodyRequest] = None,
    session: Session = Depends(_get_session),
    auth: DataAccess = Depends(_get_auth_data_access),
) -> EnrolmentCodeIssued:
    """D-09: custodian 2 (a different Administrator). Needs their own attestation and a fresh second-factor code of their own."""
    verification, totp_code = _custody_arguments(body)
    try:
        issued = auth.approve_mfa_recovery(session, _target(user_id), verification, totp_code)
    except MfaRecoveryError as exc:
        raise _mfa_refusal(exc)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return EnrolmentCodeIssued(code=issued.code, expires_at=issued.expires_at.isoformat())


__all__ = ["router", "admin_router"]
