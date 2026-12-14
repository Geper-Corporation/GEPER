"""
clinical/support_endpoints.py
─────────────────────────────
GEPER SUPPORT (migration 0049, clinical/support_tickets.py): a hospital's Administrator tells GEPER something is wrong and follows the
answer. Each route is a TRANSLATION: HTTP in, one DataAccess method, HTTP out. No SQL and no second permission system here.

  GET  /admin/support/contact                         the GEPER support address (CLINICAL_SUPPORT_EMAIL; no telephone), what a ticket
                                                      takes, and the patient-data warning
  GET  /admin/support/tickets                         the organisation's tickets (?status=&limit=&offset=), most recently changed first
  POST /admin/support/tickets                         raise a ticket {subject, category, priority, description, attachment?}
  GET  /admin/support/tickets/{ticket_id}             one ticket with its whole thread
  GET  /admin/support/tickets/{ticket_id}/attachment  the ticket's attachment, as a download
  POST /admin/support/tickets/{ticket_id}/replies     reply {body}
  POST /admin/support/tickets/{ticket_id}/close       close the ticket
  POST /admin/support/tickets/{ticket_id}/reopen      reopen a resolved or closed ticket within the window
  GET  /admin/support/tickets/{ticket_id}/export      the ticket as a signed file for GEPER (offline or link mode; clinical/support_exchange.py)
  POST /admin/support/import-reply                    import GEPER's signed reply file {file}
  POST /admin/support/sync                            link mode: send the open tickets over the approved link and import GEPER's replies

Administrator only (403 `Not permitted.` otherwise). The routes are ordinary staff routes. An unknown, malformed or another organisation's ticket is one answer (404 `Not found.`). Refusals of the request or of
the ticket's state are coded, `{"detail": <fixed text>, "code": <code>}`: 400 for an invalid field or attachment, 409 for a ticket whose
status refuses the act. A malformed body is answered without echoing it (NoEchoRoute): a ticket's text never comes back in an error.
GEPER works the tickets on the platform plane (`/platform/support/*`, clinical/platform_endpoints.py).
"""

from __future__ import annotations

import datetime as _datetime
import re
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict

from clinical import support_mail, support_tickets
from clinical.admin_endpoints import _forbidden, _not_found, _target
from clinical.data_access import AuthorizationError, DataAccess, NotFoundError, Session, SupportTicketError
from clinical.endpoints import ErrorResponse, _get_data_access, _get_session
from clinical.review_endpoints import CodedErrorResponse
from clinical.route_classes import NoEchoRoute

router = APIRouter(prefix="/admin/support", tags=["administration"], route_class=NoEchoRoute)


class AttachmentIn(BaseModel):
    """One file, sent as base64 in the JSON body. `content_type` is `image/png`, `image/jpeg` or `text/plain`; the decoded bytes must be at
    most 2 MB and match the type (an image's signature, UTF-8 text). Every value rule is the data layer's, after the role gate."""

    model_config = ConfigDict(extra="forbid")

    file_name: Any = None
    content_type: Any = None
    content_base64: Any = None


class TicketCreate(BaseModel):
    """`extra="forbid"`: no organisation, no author, no status. Do not include patient names, MRNs, dates of birth or report contents."""

    model_config = ConfigDict(extra="forbid")

    subject: Any = None
    category: Any = None
    priority: Any = None
    description: Any = None
    attachment: Optional[AttachmentIn] = None


class ReplyFileIn(BaseModel):
    """GEPER's reply file: the JSON object itself, or its text (or base64 of it) as `file`."""

    model_config = ConfigDict(extra="forbid")

    file: Any = None


class SyncResult(BaseModel):
    sent: int
    replies_imported: int
    replies_refused: int


class TicketReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: Any = None


class SupportContact(BaseModel):
    email: str
    categories: List[str]
    priorities: List[str]
    max_attachment_bytes: int
    attachment_types: List[str]
    patient_data_warning: str
    tickets_enabled: bool  # False on an installation with no link to GEPER (CLINICAL_SUPPORT_TICKETS=off): email the address instead
    tickets_mode: str  # on | offline | link | off (offline and link: the ticket goes to GEPER as a signed file)
    support_access_default_hours: int
    support_access_max_hours: int


class AttachmentView(BaseModel):
    file_name: str
    content_type: str
    size_bytes: int
    uploaded_at: str


class MessageView(BaseModel):
    message_id: str
    kind: str  # reply | status_change
    body: Optional[str]
    from_status: Optional[str]
    to_status: Optional[str]
    author_kind: str  # hospital | geper
    author: str  # the hospital user's name, or "GEPER support (<operator name>)"
    created_at: str


class SupportAccessView(BaseModel):
    """GEPER support's live read access on this ticket: this hospital's settings, staff accounts and error log, never patient data.
    `allows_actions`: the Administrator also allowed the few safe fixes (unlock, sign-in reset, postal address)."""

    grant_id: str
    granted_by_name: Optional[str]
    granted_at: str
    expires_at: str
    allows_actions: bool = False


class SupportActionView(BaseModel):
    """One fix GEPER support made on this ticket under a "read and fix" grant (migration 0053)."""

    action_id: str
    action: str  # staff_unlocked | staff_sign_in_reset | setting_changed
    by: str  # "GEPER support (<operator name>)"
    target_user_id: Optional[str]
    target_name: Optional[str]
    setting: Optional[str]
    old_value: Optional[str]
    new_value: Optional[str]
    created_at: str


class SupportAccessGrant(BaseModel):
    """`extra="forbid"`. `hours` is 1 to 24; leave it out for the installation's default (CLINICAL_SUPPORT_ACCESS_HOURS, 4 unless set).
    `allow_actions` (default false, read only): true also lets GEPER support unlock a staff account, reset a non-Administrator's sign-in
    (the person is emailed their own link; support never sees a password) and change the hospital's postal address while the grant lives."""

    model_config = ConfigDict(extra="forbid")

    hours: Any = None
    allow_actions: Any = False


class TicketView(BaseModel):
    ticket_id: str
    reference: str
    subject: str
    category: str
    priority: str
    description: str
    status: str
    created_by: str
    created_by_name: Optional[str]
    created_at: str
    updated_at: str
    status_changed_at: str
    assigned_to: Optional[str]
    attachment: Optional[AttachmentView]
    messages: List[MessageView]
    can_reply: bool
    can_close: bool
    can_reopen: bool
    reopen_until: Optional[str]
    support_access: Optional[SupportAccessView]
    support_actions: List[SupportActionView] = []
    can_grant_access: bool
    patient_data_warning: str


class TicketSummary(BaseModel):
    ticket_id: str
    reference: str
    subject: str
    category: str
    priority: str
    status: str
    created_by_name: Optional[str]
    created_at: str
    updated_at: str
    assigned_to: Optional[str]
    has_attachment: bool
    reply_count: int


class TicketList(BaseModel):
    tickets: List[TicketSummary]


def _plain(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (_datetime.datetime, _datetime.date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _ticket(view: Dict[str, Any], notice: Optional[str] = None) -> Dict[str, Any]:
    """The answer. After a change (`notice` names the event) the emails go out first (clinical/support_mail.py: the change has committed,
    the send runs in the background and never fails the request); `notify_email` is only ever used for that and is never answered."""
    if notice is not None:
        support_mail.notify(notice, view)
    return TicketView(**_plain(support_mail.strip_notice_fields(view)), patient_data_warning=support_tickets.PATIENT_DATA_WARNING).model_dump()


def _coded(exc: SupportTicketError) -> JSONResponse:
    code = status.HTTP_400_BAD_REQUEST if exc.code in support_tickets.BAD_REQUEST_CODES else status.HTTP_409_CONFLICT
    return JSONResponse(status_code=code, content={"detail": support_tickets.MESSAGES[exc.code], "code": exc.code})


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _download_name(name: str) -> str:
    cleaned = _SAFE_NAME.sub("_", name).strip("._") or "attachment"
    return cleaned[:120]


_REFUSALS = {
    401: {"model": ErrorResponse, "description": "Not authenticated"},
    403: {
        "model": ErrorResponse,
        "description": "Not permitted (not an Administrator)",
    },
}
_BY_ID = {**_REFUSALS, 404: {"model": ErrorResponse, "description": "No such ticket in this organisation"}}
_CODED = {
    400: {"model": CodedErrorResponse, "description": "An invalid field or attachment"},
    409: {"model": CodedErrorResponse, "description": "The ticket's status refuses the act, or tickets are turned off here"},
}


@router.get(
    "/contact", response_model=SupportContact, summary="The GEPER support contact (Administrator)", responses=_REFUSALS
)
def support_contact(session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)):
    """`DataAccess.get_support_contact`: the support address, the categories and priorities a ticket takes, the attachment limits and the
    patient-data warning. There is no telephone number."""
    try:
        return SupportContact(**dao.get_support_contact(session)).model_dump()
    except AuthorizationError:
        raise _forbidden()


@router.get(
    "/tickets",
    response_model=TicketList,
    summary="This organisation's support tickets (Administrator)",
    responses={**_REFUSALS, 400: {"model": CodedErrorResponse, "description": "`invalid_support_status`"}},
)
def list_support_tickets(
    status_filter: Optional[str] = Query(default=None, alias="status", max_length=32),
    limit: int = Query(default=50, ge=1, le=support_tickets.LIST_LIMIT_MAX),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    try:
        rows = dao.list_support_tickets(session, status=status_filter, limit=limit, offset=offset)
    except AuthorizationError:
        raise _forbidden()
    except SupportTicketError as exc:
        return _coded(exc)
    return TicketList(tickets=[TicketSummary(**_plain(r)) for r in rows]).model_dump()


@router.post(
    "/tickets",
    response_model=TicketView,
    status_code=status.HTTP_201_CREATED,
    summary="Raise a support ticket with GEPER (Administrator)",
    responses={**_REFUSALS, 400: _CODED[400]},
)
def create_support_ticket(
    body: TicketCreate, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    """`DataAccess.create_support_ticket`. The answer repeats the patient-data warning."""
    attachment = body.attachment.model_dump() if body.attachment is not None else None
    try:
        view = dao.create_support_ticket(
            session, body.subject, body.category, body.priority, body.description, attachment
        )
    except AuthorizationError:
        raise _forbidden()
    except SupportTicketError as exc:
        return _coded(exc)
    return _ticket(view, support_mail.CREATED)


@router.get(
    "/tickets/{ticket_id}",
    response_model=TicketView,
    summary="One support ticket and its thread (Administrator)",
    responses=_BY_ID,
)
def get_support_ticket(
    ticket_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    try:
        return _ticket(dao.get_support_ticket(session, _target(ticket_id)))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()


@router.get(
    "/tickets/{ticket_id}/attachment",
    summary="The ticket's attachment, as a download (Administrator)",
    responses={**_BY_ID, 200: {"content": {"image/png": {}, "image/jpeg": {}, "text/plain": {}}}},
    response_class=Response,
)
def get_support_attachment(
    ticket_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    try:
        file = dao.get_support_attachment(session, _target(ticket_id))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return Response(
        content=file["content"],
        media_type=file["content_type"],
        headers={
            "Content-Disposition": f'attachment; filename="{_download_name(file["file_name"])}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.post(
    "/tickets/{ticket_id}/replies",
    response_model=TicketView,
    summary="Reply on a support ticket (Administrator)",
    responses={**_BY_ID, **_CODED},
)
def reply_support_ticket(
    ticket_id: str,
    body: TicketReply,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    try:
        return _ticket(dao.reply_support_ticket(session, _target(ticket_id), body.body), support_mail.HOSPITAL_REPLIED)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except SupportTicketError as exc:
        return _coded(exc)


@router.post(
    "/tickets/{ticket_id}/close",
    response_model=TicketView,
    summary="Close a support ticket (Administrator)",
    responses={**_BY_ID, 409: _CODED[409]},
)
def close_support_ticket(
    ticket_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    try:
        return _ticket(dao.close_support_ticket(session, _target(ticket_id)), support_mail.HOSPITAL_CLOSED)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except SupportTicketError as exc:
        return _coded(exc)


@router.post(
    "/tickets/{ticket_id}/reopen",
    response_model=TicketView,
    summary="Reopen a resolved or closed support ticket within the window (Administrator)",
    responses={**_BY_ID, 409: _CODED[409]},
)
def reopen_support_ticket(
    ticket_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    try:
        return _ticket(dao.reopen_support_ticket(session, _target(ticket_id)), support_mail.HOSPITAL_REOPENED)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except SupportTicketError as exc:
        return _coded(exc)


@router.post(
    "/tickets/{ticket_id}/access",
    response_model=TicketView,
    summary="Let GEPER support read this hospital's settings, users and error log for a few hours, and optionally make safe fixes (Administrator)",
    responses={**_BY_ID, **_CODED},
)
def grant_support_access(
    ticket_id: str,
    body: Optional[SupportAccessGrant] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.grant_support_access`. Never patient records, reports or samples; it ends by itself, on revoke, or when the ticket
    closes, and every read GEPER makes under it is in this hospital's audit trail."""
    hours = body.hours if body is not None else None
    allow_actions = body.allow_actions if body is not None else False
    try:
        return _ticket(dao.grant_support_access(session, _target(ticket_id), hours, allow_actions))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except SupportTicketError as exc:
        return _coded(exc)


@router.post(
    "/tickets/{ticket_id}/access/revoke",
    response_model=TicketView,
    summary="End GEPER support's access on this ticket now (Administrator)",
    responses={**_BY_ID, 409: _CODED[409]},
)
def revoke_support_access(
    ticket_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    try:
        return _ticket(dao.revoke_support_access(session, _target(ticket_id)))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except SupportTicketError as exc:
        return _coded(exc)


# ── tickets that travel as signed files (CLINICAL_SUPPORT_TICKETS=offline or link) ──────────────────────────────────────────────────────


@router.get(
    "/tickets/{ticket_id}/export",
    summary="The ticket as a signed file to email to GEPER support (Administrator; offline or link mode)",
    responses={**_BY_ID, 409: _CODED[409], 200: {"content": {"application/json": {}}}},
    response_class=Response,
)
def export_support_ticket(
    ticket_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    from clinical import support_exchange

    try:
        payload = dao.export_support_ticket(session, _target(ticket_id))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except SupportTicketError as exc:
        return _coded(exc)
    return Response(
        content=support_exchange.encode(payload),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{support_exchange.file_name(payload)}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.post(
    "/import-reply",
    response_model=TicketView,
    summary="Import GEPER support's signed reply file (Administrator; offline or link mode)",
    responses={**_REFUSALS, **_CODED},
)
def import_support_reply(body: ReplyFileIn, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)):
    try:
        return _ticket(dao.import_support_reply(session, body.file))
    except AuthorizationError:
        raise _forbidden()
    except SupportTicketError as exc:
        return _coded(exc)


@router.post(
    "/sync",
    response_model=SyncResult,
    summary="Send the open tickets to GEPER over the approved link and import its replies (Administrator; link mode)",
    responses={**_REFUSALS, 409: _CODED[409]},
)
def sync_support_link(session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)):
    """The network calls run OUTSIDE any transaction: export (one audited read), send, fetch, then one audited import per reply file."""
    from clinical import support_exchange

    try:
        files = dao.export_open_support_tickets(session)  # the Administrator check comes first, then the mode
        if support_tickets.tickets_mode() != "link" or support_exchange.link_url() is None:
            raise SupportTicketError(support_tickets.NOT_LINKED)
        base = support_exchange.link_url()
        key = support_exchange.hospital_key()
        if key is None:
            raise SupportTicketError(support_tickets.NOT_SET_UP)
        try:
            for payload in files:
                support_exchange.post_json(f"{base}/v1/deliver", payload)
            answer = support_exchange.post_json(f"{base}/v1/replies", support_exchange.reply_request(session.org_id, key))
        except support_exchange.SupportExchangeError as exc:
            raise SupportTicketError(exc.code) from None
        replies = answer.get("replies") if isinstance(answer, dict) else None
        imported = refused = 0
        for reply in replies if isinstance(replies, list) else []:
            try:
                dao.import_support_reply(session, reply)
                imported += 1
            except SupportTicketError:
                refused += 1
    except AuthorizationError:
        raise _forbidden()
    except SupportTicketError as exc:
        return _coded(exc)
    return SyncResult(sent=len(files), replies_imported=imported, replies_refused=refused).model_dump()
