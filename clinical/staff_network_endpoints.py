"""
clinical/staff_network_endpoints.py
───────────────────────────────────
HOSPITAL NETWORK ONLY (migration 0049, clinical/staff_network.py): the Administrator's list of the networks the organisation's staff may
work from. Three routes, each a TRANSLATION: HTTP in, one DataAccess method, HTTP out. No SQL and no second permission system here.

  GET  /admin/network-ranges                      Administrator: the active ranges, whether the setup networks stand in for an empty
                                                   list, and whether the caller's own current address is allowed
  POST /admin/network-ranges                      Administrator + a fresh authenticator code: add one range {cidr, label, totp_code}
  POST /admin/network-ranges/{range_id}/remove    Administrator + a fresh authenticator code: retire one range {totp_code}

Both changes need the caller's own fresh second factor (D5 step-up, purpose `network_range_change`): adding a range widens who can reach
the staff side, and removing one can shut colleagues out. ANTI-LOCKOUT: a change after which the caller's own current address would be
outside the list is refused (409 `network_range_lockout`); for the first range of an empty list that is also what keeps an Administrator
who came in through the setup networks from shutting themselves out. Every change is audited by the data layer; the list is the
organisation's own (row-level security, like every organisation table). These routes are staff routes, so the gate applies to them too:
an Administrator outside the network cannot change it.

Refusals: 401 (no session), 403 `Not permitted.` (not an Administrator), 403 `step_up_failed`, 404 (an unknown or another organisation's
range: one answer), 400 `invalid_network_range` / `invalid_network_label`, 409 `network_range_exists` / `network_range_lockout`; the coded
ones in the shape `{"detail": <message>, "code": <code>}`.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from clinical import staff_network
from clinical.admin_endpoints import _forbidden, _issue_step_up, _lazy_authenticator, _not_found, _step_up_failed, _target
from clinical.auth_endpoints import _client_ip
from clinical.data_access import (
    AuthorizationError,
    DataAccess,
    NotFoundError,
    Session,
    StaffNetworkRangeError,
    StepUpVerificationError,
)
from clinical.endpoints import ErrorResponse, _get_data_access, _get_session
from clinical.review_endpoints import CodedErrorResponse
from clinical.route_classes import NoEchoRoute

# `NoEchoRoute` (a `BoundedBodyRoute`): a malformed body is answered without the pydantic `input` echo, because the body carries an authenticator code.
router = APIRouter(prefix="/admin", tags=["administration"], route_class=NoEchoRoute)

STEP_UP_PURPOSE = "network_range_change"


class NetworkRangeAdd(BaseModel):
    """`extra="forbid"`: no organisation, no range id. `cidr` is a CIDR network or a single address (`10.20.0.0/16`, `192.0.2.10`); every value
    rule is the data layer's, after the role gate. `totp_code` is the caller's own fresh authenticator code, which this act always needs."""

    model_config = ConfigDict(extra="forbid")

    cidr: Any
    label: Any
    totp_code: Optional[str] = Field(default=None, max_length=64)


class NetworkRangeRemove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    totp_code: Optional[str] = Field(default=None, max_length=64)


class NetworkRangeView(BaseModel):
    range_id: str
    cidr: str
    label: str
    added_by: str
    added_at: str


class NetworkRangeList(BaseModel):
    ranges: list[NetworkRangeView]
    setup_networks_in_use: bool
    your_address_allowed: bool


def _view(listing: Dict[str, Any]) -> Dict[str, Any]:
    return NetworkRangeList(
        ranges=[
            NetworkRangeView(
                range_id=str(r["range_id"]),
                cidr=r["cidr"],
                label=r["label"],
                added_by=str(r["added_by"]),
                added_at=r["added_at"].isoformat(),
            )
            for r in listing["ranges"]
        ],
        setup_networks_in_use=bool(listing["setup_networks_in_use"]),
        your_address_allowed=bool(listing["your_address_allowed"]),
    ).model_dump()


def _coded(exc: StaffNetworkRangeError) -> JSONResponse:
    code = status.HTTP_400_BAD_REQUEST if exc.code in (staff_network.INVALID_RANGE, staff_network.LABEL_INVALID) else status.HTTP_409_CONFLICT
    return JSONResponse(status_code=code, content={"detail": staff_network.MESSAGES[exc.code], "code": exc.code})


_REFUSALS = {
    401: {"model": ErrorResponse, "description": "Not authenticated"},
    403: {"model": ErrorResponse, "description": "Not permitted, `step_up_failed`, or outside the hospital network (coded)"},
}


@router.get(
    "/network-ranges",
    response_model=NetworkRangeList,
    summary="The networks this organisation's staff may work from (Administrator)",
    responses=_REFUSALS,
)
def list_network_ranges(
    request: Request,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.list_staff_network_ranges`, and nothing else. It takes no identifier: the organisation is the session's."""
    try:
        return _view(dao.list_staff_network_ranges(session, _client_ip(request)))
    except AuthorizationError:
        raise _forbidden()


@router.post(
    "/network-ranges",
    response_model=NetworkRangeList,
    status_code=status.HTTP_201_CREATED,
    summary="Add a network this organisation's staff may work from (Administrator, fresh authenticator code)",
    responses={
        **_REFUSALS,
        400: {"model": CodedErrorResponse, "description": "`invalid_network_range` or `invalid_network_label`"},
        409: {"model": CodedErrorResponse, "description": "`network_range_exists` or `network_range_lockout`"},
    },
)
def add_network_range(
    body: NetworkRangeAdd,
    request: Request,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    open_authenticator: Callable[[], DataAccess] = Depends(_lazy_authenticator),
):
    """
    `DataAccess.add_staff_network_range`, and nothing else. The step-up ticket is bound to the NORMALISED range (`add:<cidr>`), so it cannot
    confirm another one; a range the layer cannot read gets no ticket and is refused (400) before any code is needed.
    """
    address = _client_ip(request)
    try:
        target: Optional[str] = f"add:{staff_network.normalise_range(body.cidr)}"
    except ValueError:
        target = None
    ticket = _issue_step_up(open_authenticator, session, body.totp_code, STEP_UP_PURPOSE, target) if target else None
    try:
        added = dao.add_staff_network_range(session, body.cidr, body.label, address, ticket)
    except StaffNetworkRangeError as exc:
        return _coded(exc)
    except StepUpVerificationError:
        raise _step_up_failed()
    except AuthorizationError:
        raise _forbidden()
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=_view(added))


@router.post(
    "/network-ranges/{range_id}/remove",
    response_model=NetworkRangeList,
    summary="Remove a network from this organisation's list (Administrator, fresh authenticator code; the record is kept)",
    responses={
        **_REFUSALS,
        404: {"model": ErrorResponse, "description": "Not found, already removed, or another organisation's"},
        409: {"model": CodedErrorResponse, "description": "`network_range_lockout`: your own address would be outside the list"},
    },
)
def remove_network_range(
    range_id: str,
    request: Request,
    body: Optional[NetworkRangeRemove] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    open_authenticator: Callable[[], DataAccess] = Depends(_lazy_authenticator),
):
    """`DataAccess.remove_staff_network_range`, and nothing else. The ticket is bound to the range (`remove:<range id>`)."""
    target = _target(range_id)
    totp_code = body.totp_code if body is not None else None
    ticket = _issue_step_up(open_authenticator, session, totp_code, STEP_UP_PURPOSE, f"remove:{target}")
    try:
        return _view(dao.remove_staff_network_range(session, target, _client_ip(request), ticket))
    except StaffNetworkRangeError as exc:
        return _coded(exc)
    except NotFoundError:
        raise _not_found()
    except StepUpVerificationError:
        raise _step_up_failed()
    except AuthorizationError:
        raise _forbidden()
