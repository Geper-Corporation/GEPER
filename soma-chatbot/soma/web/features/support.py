"""Raising a GEPER support ticket from a draft Soma made (soma/support.py).

Soma's model only makes the draft. These routes are the person's own buttons on
it: Raise ticket (Administrators) sends it to GEPER with their own GEPER session
(`POST /admin/support/tickets`), so GEPER records them as the raiser, audits it
and emails both sides; Send to Administrators (everyone else) asks the hospital's
own Administrators (`POST /help/requests`); Discard drops it. Nothing here runs
without a press.
"""
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from ... import SomaError, support
from ..deps import Workspace, conversation_payload, get_conversation, get_workspace
from ..staff_sign_in import ADMINISTRATOR
from . import Feature

router = APIRouter(prefix="/api/conversations/{cid}/support-drafts", tags=["support"])


class RaiseDraft(BaseModel):
    """The Administrator's own edits to the draft, if any. Patient data is taken out again before sending."""

    model_config = ConfigDict(extra="forbid")

    subject: Optional[str] = Field(default=None, max_length=support.SUBJECT_MAX * 2)
    category: Optional[str] = Field(default=None, max_length=40)
    priority: Optional[str] = Field(default=None, max_length=20)
    description: Optional[str] = Field(default=None, max_length=support.DESCRIPTION_MAX)


def geper_token(request: Request, workspace: Workspace):
    """The person's own GEPER session: the staff app's in hospital mode, else Soma's own sign-in."""
    token = (request.scope.get("state") or {}).get("geper_session")
    own = getattr(workspace.session.client, "session_token", None)
    return token or (own() if callable(own) else None)


def is_administrator(request: Request, token, geper_url):
    """Asked fresh from GEPER each time: a role taken away a minute ago must count."""
    if not token:
        return False
    check = getattr(request.app.state, "session_check", None)
    roles = check.roles(token) if check is not None else support.SupportClient(geper_url, token).roles()
    return ADMINISTRATOR in roles


def _refuse_non_administrator():
    error = SomaError(support.NOT_ADMINISTRATOR, code="administrator_required")
    error.status = 403
    return error


@router.post("/{draft_id}/raise")
def raise_draft(draft_id: str, request: Request, body: Optional[RaiseDraft] = None,
                workspace: Workspace = Depends(get_workspace), conversation=Depends(get_conversation)):
    token = geper_token(request, workspace)
    if not token:
        raise SomaError("Sign in to GEPER first.", code="geper_login_required")
    if not is_administrator(request, token, workspace.session.client.base_url):
        raise _refuse_non_administrator()
    changes = body.model_dump(exclude_none=True) if body is not None else {}
    workspace.session.raise_support_draft(conversation, draft_id, token, changes)
    return conversation_payload(conversation)


class SendRequest(BaseModel):
    """The person's own edits to an Ask-an-Administrator draft, if any. Patient data is taken out again before sending."""

    model_config = ConfigDict(extra="forbid")

    subject: Optional[str] = Field(default=None, max_length=support.SUBJECT_MAX * 2)
    category: Optional[str] = Field(default=None, max_length=40)
    body: Optional[str] = Field(default=None, max_length=support.REQUEST_BODY_MAX)


@router.post("/{draft_id}/send-request")
def send_request(draft_id: str, request: Request, body: Optional[SendRequest] = None,
                 workspace: Workspace = Depends(get_workspace), conversation=Depends(get_conversation)):
    """Any member of staff: GEPER checks the account again (`POST /help/requests`)."""
    token = geper_token(request, workspace)
    if not token:
        raise SomaError("Sign in to GEPER first.", code="geper_login_required")
    changes = body.model_dump(exclude_none=True) if body is not None else {}
    workspace.session.send_admin_request_draft(conversation, draft_id, token, changes)
    return conversation_payload(conversation)


@router.post("/{draft_id}/discard")
def discard_draft(draft_id: str, workspace: Workspace = Depends(get_workspace),
                  conversation=Depends(get_conversation)):
    workspace.session.discard_support_draft(conversation, draft_id)
    return conversation_payload(conversation)


feature = Feature(
    id="support", title="GEPER support",
    description="Raise, send or discard the drafts Soma makes: GEPER tickets for Administrators, requests to the Administrators for everyone else.",
    ui="/static/js/features/support.js", router=router, order=70,
)
