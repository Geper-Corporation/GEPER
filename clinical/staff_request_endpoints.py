"""
clinical/staff_request_endpoints.py
───────────────────────────────────
ASK AN ADMINISTRATOR (migration 0052, clinical/staff_requests.py): how a member of staff reaches their own hospital's Administrators, and
how an Administrator answers. Each route is a TRANSLATION: HTTP in, one DataAccess method, HTTP out. No SQL and no second permission system.

Any member of staff:
  GET  /help/administrators                              who to ask: each enabled Administrator's name and work address, and the
                                                          categories a request takes
  GET  /help/requests                                    the requests YOU sent (?status=&limit=&offset=), most recently changed first
  POST /help/requests                                    send one {subject, category, body}
  GET  /help/requests/{request_id}                       one of yours with its thread
  POST /help/requests/{request_id}/replies               reply {body} (it goes back to the Administrators)
  POST /help/requests/{request_id}/resolve               mark yours resolved

Administrator only:
  GET  /admin/staff-requests                              every request of the organisation (?status=&limit=&offset=)
  GET  /admin/staff-requests/{request_id}                 one request with its thread
  POST /admin/staff-requests/{request_id}/replies         answer {body}
  POST /admin/staff-requests/{request_id}/resolve         mark it resolved
  POST /admin/staff-requests/{request_id}/escalate        hand it on to GEPER {subject, category, priority, description}: a support
                                                          ticket in the Administrator's own words, linked to the request

An unknown, malformed, another person's (on /help) or another organisation's request is one answer (404 `Not found.`). Refusals are coded,
`{"detail": <fixed text>, "code": <code>}`: 400 for an invalid field, 409 for a state that refuses the act. A malformed body is answered
without echoing it (NoEchoRoute).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from clinical import staff_request_mail, staff_requests, support_mail, support_tickets
from clinical.admin_endpoints import _forbidden, _not_found, _target
from clinical.data_access import (
    AuthorizationError,
    DataAccess,
    NotFoundError,
    Session,
    StaffRequestError,
    SupportTicketError,
)
from clinical.endpoints import ErrorResponse, _get_data_access, _get_session
from clinical.review_endpoints import CodedErrorResponse
from clinical.route_classes import NoEchoRoute
from clinical.support_endpoints import TicketView, _plain
from clinical.support_endpoints import _coded as _support_coded

staff_router = APIRouter(prefix="/help", tags=["help"], route_class=NoEchoRoute)
admin_router = APIRouter(prefix="/admin/staff-requests", tags=["administration"], route_class=NoEchoRoute)


class RequestCreate(BaseModel):
    """`extra="forbid"`: no organisation, no author, no status. Do not include patient names, MRNs, dates of birth or report contents."""

    model_config = ConfigDict(extra="forbid")

    subject: Any = None
    category: Any = None
    body: Any = None


class RequestReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: Any = None


class Escalation(BaseModel):
    """The support ticket's fields, in the Administrator's words (the same rules as `POST /admin/support/tickets`, no attachment)."""

    model_config = ConfigDict(extra="forbid")

    subject: Any = None
    category: Any = None
    priority: Any = None
    description: Any = None


class Administrator(BaseModel):
    name: Optional[str]
    email: str


class Category(BaseModel):
    value: str
    label: str


class Administrators(BaseModel):
    administrators: List[Administrator]
    you_are_administrator: bool
    categories: List[Category]
    patient_data_warning: str


class RequestMessage(BaseModel):
    message_id: str
    kind: str
    body: Optional[str]
    from_status: Optional[str]
    to_status: Optional[str]
    author_side: str
    author: str
    created_at: str


class LinkedTicket(BaseModel):
    ticket_id: str
    reference: str
    escalated_at: str


class RequestView(BaseModel):
    request_id: str
    reference: str
    subject: str
    category: str
    category_label: str
    body: str
    status: str
    created_by: str
    created_by_name: Optional[str]
    created_at: str
    updated_at: str
    status_changed_at: str
    support_ticket: Optional[LinkedTicket]
    messages: List[RequestMessage]
    can_reply: bool
    can_resolve: bool
    can_escalate: bool
    patient_data_warning: str


class RequestSummary(BaseModel):
    request_id: str
    reference: str
    subject: str
    category: str
    category_label: str
    status: str
    created_by_name: Optional[str]
    created_at: str
    updated_at: str
    support_ticket_reference: Optional[str]
    reply_count: int


class RequestList(BaseModel):
    requests: List[RequestSummary]


class EscalationView(BaseModel):
    request: RequestView
    ticket: TicketView


def _view(view: Dict[str, Any], notice: Optional[str] = None) -> Dict[str, Any]:
    """The answer. After a change (`notice` names the event) the emails go out first; the email-only fields are never answered."""
    if notice is not None:
        staff_request_mail.notify(notice, view)
    return RequestView(
        **_plain(staff_request_mail.strip_notice_fields(view)), patient_data_warning=staff_requests.PATIENT_DATA_WARNING
    ).model_dump()


def _coded(exc: StaffRequestError) -> JSONResponse:
    code = status.HTTP_400_BAD_REQUEST if exc.code in staff_requests.BAD_REQUEST_CODES else status.HTTP_409_CONFLICT
    return JSONResponse(status_code=code, content={"detail": staff_requests.MESSAGES[exc.code], "code": exc.code})


_REFUSALS = {
    401: {"model": ErrorResponse, "description": "Not authenticated"},
    403: {"model": ErrorResponse, "description": "Not permitted"},
}
_BY_ID = {**_REFUSALS, 404: {"model": ErrorResponse, "description": "No such request for you in this organisation"}}
_CODED = {
    400: {"model": CodedErrorResponse, "description": "An invalid field"},
    409: {"model": CodedErrorResponse, "description": "The request's state refuses the act"},
}
_STATUS_QUERY = Query(default=None, alias="status", max_length=32)
_LIMIT_QUERY = Query(default=50, ge=1, le=staff_requests.LIST_LIMIT_MAX)
_OFFSET_QUERY = Query(default=0, ge=0, le=1_000_000)


def _list(call, session: Session, status_filter: Optional[str], limit: int, offset: int) -> Any:
    try:
        rows = call(session, status_filter, limit, offset)
    except AuthorizationError:
        raise _forbidden()
    except StaffRequestError as exc:
        return _coded(exc)
    return RequestList(requests=[RequestSummary(**_plain(r)) for r in rows]).model_dump()


def _act(call, *args, notice: Optional[str] = None) -> Any:
    try:
        return _view(call(*args), notice)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except StaffRequestError as exc:
        return _coded(exc)


# ── any member of staff ───────────────────────────────────────────────────────────────────────────────────────────────────────


@staff_router.get(
    "/administrators", response_model=Administrators, summary="Who to ask: your hospital's Administrators", responses=_REFUSALS
)
def list_administrators(session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)):
    try:
        return Administrators(**dao.list_administrators(session)).model_dump()
    except AuthorizationError:
        raise _forbidden()


@staff_router.get(
    "/requests",
    response_model=RequestList,
    summary="The requests you sent to your Administrators",
    responses={**_REFUSALS, 400: _CODED[400]},
)
def list_my_requests(
    status_filter: Optional[str] = _STATUS_QUERY,
    limit: int = _LIMIT_QUERY,
    offset: int = _OFFSET_QUERY,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    return _list(dao.list_sent_staff_requests, session, status_filter, limit, offset)


@staff_router.post(
    "/requests",
    response_model=RequestView,
    status_code=status.HTTP_201_CREATED,
    summary="Ask your Administrators",
    responses={**_REFUSALS, **_CODED},
)
def create_request(body: RequestCreate, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)):
    try:
        view = dao.create_staff_request(session, body.subject, body.category, body.body)
    except AuthorizationError:
        raise _forbidden()
    except StaffRequestError as exc:
        return _coded(exc)
    return _view(view, staff_request_mail.CREATED)


@staff_router.get("/requests/{request_id}", response_model=RequestView, summary="One of your requests", responses=_BY_ID)
def get_my_request(request_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)):
    return _act(dao.get_sent_staff_request, session, _target(request_id))


@staff_router.post(
    "/requests/{request_id}/replies", response_model=RequestView, summary="Reply on your request", responses={**_BY_ID, **_CODED}
)
def reply_my_request(
    request_id: str, body: RequestReply, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    return _act(dao.reply_sent_staff_request, session, _target(request_id), body.body, notice=staff_request_mail.SENDER_REPLIED)


@staff_router.post(
    "/requests/{request_id}/resolve", response_model=RequestView, summary="Mark your request resolved", responses={**_BY_ID, **_CODED}
)
def resolve_my_request(request_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)):
    return _act(dao.resolve_sent_staff_request, session, _target(request_id))


# ── Administrator ─────────────────────────────────────────────────────────────────────────────────────────────────────────────


@admin_router.get(
    "",
    response_model=RequestList,
    summary="Requests from your staff (Administrator)",
    responses={**_REFUSALS, 400: _CODED[400]},
)
def list_requests(
    status_filter: Optional[str] = _STATUS_QUERY,
    limit: int = _LIMIT_QUERY,
    offset: int = _OFFSET_QUERY,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    return _list(dao.list_staff_requests, session, status_filter, limit, offset)


@admin_router.get("/{request_id}", response_model=RequestView, summary="One staff request (Administrator)", responses=_BY_ID)
def get_request(request_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)):
    return _act(dao.get_staff_request, session, _target(request_id))


@admin_router.post(
    "/{request_id}/replies",
    response_model=RequestView,
    summary="Answer a staff request (Administrator)",
    responses={**_BY_ID, **_CODED},
)
def reply_request(
    request_id: str, body: RequestReply, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    return _act(dao.reply_staff_request, session, _target(request_id), body.body, notice=staff_request_mail.ADMIN_REPLIED)


@admin_router.post(
    "/{request_id}/resolve",
    response_model=RequestView,
    summary="Mark a staff request resolved (Administrator)",
    responses={**_BY_ID, **_CODED},
)
def resolve_request(request_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)):
    return _act(dao.resolve_staff_request, session, _target(request_id), notice=staff_request_mail.ADMIN_RESOLVED)


@admin_router.post(
    "/{request_id}/escalate",
    response_model=EscalationView,
    summary="Hand a staff request on to GEPER support (Administrator)",
    responses={**_BY_ID, **_CODED},
)
def escalate_request(
    request_id: str, body: Escalation, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    try:
        out = dao.escalate_staff_request(
            session, _target(request_id), body.subject, body.category, body.priority, body.description
        )
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except StaffRequestError as exc:
        return _coded(exc)
    except SupportTicketError as exc:
        return _support_coded(exc)
    support_mail.notify(support_mail.CREATED, out["ticket"])
    ticket = TicketView(
        **_plain(support_mail.strip_notice_fields(out["ticket"])), patient_data_warning=support_tickets.PATIENT_DATA_WARNING
    ).model_dump()
    return {"request": _view(out["request"], staff_request_mail.ESCALATED), "ticket": ticket}
