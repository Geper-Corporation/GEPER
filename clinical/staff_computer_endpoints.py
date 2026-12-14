"""
clinical/staff_computer_endpoints.py
────────────────────────────────────
HOSPITAL COMPUTERS ONLY (migration 0056, clinical/staff_computers.py): the Administrator's list of the computers the organisation's staff
may use the staff side from. Four routes, each a TRANSLATION: HTTP in, one DataAccess method, HTTP out. No SQL here.

  GET  /admin/computers                         Administrator: the computers (registered, waiting for their code, code expired), whether
                                                 any is registered, and which one is the caller's own browser
  POST /admin/computers                         Administrator + a fresh authenticator code: add a computer {name, totp_code}; answers its
                                                 one-time registration code, ONCE
  POST /admin/computers/this                    Administrator + a fresh authenticator code: register the caller's own browser {name,
                                                 totp_code}; sets its key cookie (how the first computer is registered)
  POST /admin/computers/{computer_id}/remove    Administrator + a fresh authenticator code: withdraw one {totp_code}

Every change needs the caller's own fresh second factor (D5 step-up, purpose `computer_change`). ANTI-LOCKOUT: the computer the caller is
using cannot be withdrawn from itself (409 `computer_lockout`). These are staff routes, so both gates apply to them: an Administrator on an
unregistered computer of an organisation that has registered ones cannot reach them.

Refusals: 401, 403 `Not permitted.`, 403 `step_up_failed`, 404 (an unknown, withdrawn or another organisation's computer: one answer),
400 `invalid_computer_name`, 409 `computer_already_registered` / `computer_lockout`; the coded ones as `{"detail": <message>, "code": <code>}`.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from clinical import staff_computers
from clinical.admin_endpoints import _forbidden, _issue_step_up, _lazy_authenticator, _not_found, _step_up_failed, _target
from clinical.auth_endpoints import _computer_key, _set_computer_cookie
from clinical.data_access import (
    AuthorizationError,
    DataAccess,
    NotFoundError,
    Session,
    StaffComputerError,
    StepUpVerificationError,
)
from clinical.endpoints import ErrorResponse, _get_data_access, _get_session
from clinical.review_endpoints import CodedErrorResponse
from clinical.route_classes import NoEchoRoute

# `NoEchoRoute`: a malformed body is answered without the pydantic `input` echo, because the body carries an authenticator code.
router = APIRouter(prefix="/admin", tags=["administration"], route_class=NoEchoRoute)

STEP_UP_PURPOSE = "computer_change"
# Only the two answers that carry a secret (the registration code, the key cookie) are marked `no-store`; the list carries none.
_NO_STORE = {"Cache-Control": "no-store"}


class ComputerNamed(BaseModel):
    """`extra="forbid"`: no organisation, no key. `name` is how the Administrator will recognise the computer ("Lab bench 2"); `totp_code`
    is the caller's own fresh authenticator code, which every change needs."""

    model_config = ConfigDict(extra="forbid")

    name: Any
    totp_code: Optional[str] = Field(default=None, max_length=64)


class ComputerRemove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    totp_code: Optional[str] = Field(default=None, max_length=64)


class ComputerView(BaseModel):
    computer_id: str
    name: str
    state: str
    code_expires_at: Optional[str] = None
    added_by: str
    added_at: str
    registered_at: Optional[str] = None


class ComputerList(BaseModel):
    computers: list[ComputerView]
    set_up: bool
    this_computer_id: Optional[str] = None


class ComputerCode(ComputerList):
    computer_id: str
    code: str
    code_expires_at: str


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _view(listing: Dict[str, Any]) -> Dict[str, Any]:
    return ComputerList(
        computers=[
            ComputerView(
                computer_id=str(c["computer_id"]),
                name=c["name"],
                state=c["state"],
                code_expires_at=_iso(c["code_expires_at"]),
                added_by=str(c["added_by"]),
                added_at=c["added_at"].isoformat(),
                registered_at=_iso(c["registered_at"]),
            )
            for c in listing["computers"]
        ],
        set_up=bool(listing["set_up"]),
        this_computer_id=str(listing["this_computer_id"]) if listing.get("this_computer_id") else None,
    ).model_dump()


def _coded(exc: StaffComputerError) -> JSONResponse:
    code = status.HTTP_400_BAD_REQUEST if exc.code == staff_computers.INVALID_NAME else status.HTTP_409_CONFLICT
    return JSONResponse(status_code=code, content=staff_computers.refusal_body(exc.code))


def _name_target(prefix: str, raw: Any) -> Optional[str]:
    text = staff_computers.clean_name(raw)
    return f"{prefix}:{text}" if text is not None else None


_REFUSALS = {
    401: {"model": ErrorResponse, "description": "Not authenticated"},
    403: {"model": ErrorResponse, "description": "Not permitted, `step_up_failed`, or the network / computer gate (coded)"},
}


@router.get(
    "/computers",
    response_model=ComputerList,
    summary="The computers this organisation's staff may use (Administrator)",
    responses=_REFUSALS,
)
def list_computers(
    request: Request,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.list_staff_computers`, and nothing else. The organisation is the session's."""
    try:
        return _view(dao.list_staff_computers(session, _computer_key(request)))
    except AuthorizationError:
        raise _forbidden()


@router.post(
    "/computers",
    response_model=ComputerCode,
    status_code=status.HTTP_201_CREATED,
    summary="Add a computer and issue its one-time registration code (Administrator, fresh authenticator code)",
    responses={**_REFUSALS, 400: {"model": CodedErrorResponse, "description": "`invalid_computer_name`"}},
)
def add_computer(
    body: ComputerNamed,
    request: Request,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    open_authenticator: Callable[[], DataAccess] = Depends(_lazy_authenticator),
):
    """`DataAccess.add_staff_computer`, and nothing else. The ticket is bound to the cleaned name (`add:<name>`); a name the layer cannot accept
    gets no ticket and is refused (400) before any code is needed. The registration code is in this answer and nowhere else."""
    target = _name_target("add", body.name)
    ticket = _issue_step_up(open_authenticator, session, body.totp_code, STEP_UP_PURPOSE, target) if target else None
    try:
        added = dao.add_staff_computer(session, body.name, ticket)
    except StaffComputerError as exc:
        return _coded(exc)
    except StepUpVerificationError:
        raise _step_up_failed()
    except AuthorizationError:
        raise _forbidden()
    content = {
        **_view(added),
        "computer_id": str(added["computer_id"]),
        "code": added["code"],
        "code_expires_at": added["code_expires_at"].isoformat(),
    }
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=content, headers=_NO_STORE)


@router.post(
    "/computers/this",
    response_model=ComputerList,
    status_code=status.HTTP_201_CREATED,
    summary="Register the computer you are using now (Administrator, fresh authenticator code); sets its key cookie",
    responses={
        **_REFUSALS,
        400: {"model": CodedErrorResponse, "description": "`invalid_computer_name`"},
        409: {"model": CodedErrorResponse, "description": "`computer_already_registered`"},
    },
)
def register_this_computer(
    body: ComputerNamed,
    request: Request,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    open_authenticator: Callable[[], DataAccess] = Depends(_lazy_authenticator),
):
    """`DataAccess.register_this_staff_computer`, and nothing else. The ticket is bound to the name (`this:<name>`)."""
    target = _name_target("this", body.name)
    ticket = _issue_step_up(open_authenticator, session, body.totp_code, STEP_UP_PURPOSE, target) if target else None
    try:
        done = dao.register_this_staff_computer(session, body.name, _computer_key(request), ticket)
    except StaffComputerError as exc:
        return _coded(exc)
    except StepUpVerificationError:
        raise _step_up_failed()
    except AuthorizationError:
        raise _forbidden()
    response = JSONResponse(status_code=status.HTTP_201_CREATED, content=_view(done), headers=_NO_STORE)
    _set_computer_cookie(response, done["key"])
    return response


@router.post(
    "/computers/{computer_id}/remove",
    response_model=ComputerList,
    summary="Withdraw a computer (Administrator, fresh authenticator code; the record is kept)",
    responses={
        **_REFUSALS,
        404: {"model": ErrorResponse, "description": "Not found, already withdrawn, or another organisation's"},
        409: {"model": CodedErrorResponse, "description": "`computer_lockout`: the computer you are using"},
    },
)
def remove_computer(
    computer_id: str,
    request: Request,
    body: Optional[ComputerRemove] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    open_authenticator: Callable[[], DataAccess] = Depends(_lazy_authenticator),
):
    """`DataAccess.remove_staff_computer`, and nothing else. The ticket is bound to the computer (`remove:<computer id>`)."""
    target = _target(computer_id)
    totp_code = body.totp_code if body is not None else None
    ticket = _issue_step_up(open_authenticator, session, totp_code, STEP_UP_PURPOSE, f"remove:{target}")
    try:
        return _view(dao.remove_staff_computer(session, target, _computer_key(request), ticket))
    except StaffComputerError as exc:
        return _coded(exc)
    except NotFoundError:
        raise _not_found()
    except StepUpVerificationError:
        raise _step_up_failed()
    except AuthorizationError:
        raise _forbidden()
