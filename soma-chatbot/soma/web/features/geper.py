"""Signing in to GEPER and choosing a patient."""
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ..deps import Workspace, conversation_payload, get_conversation, get_workspace, require_feature
from . import Feature

router = APIRouter(prefix="/api", tags=["geper"])


class Login(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=1024)
    totp_code: str = Field(max_length=16)
    org_id: Optional[str] = Field(default=None, max_length=64)


class PatientChoice(BaseModel):
    patient_id: str = Field(max_length=64)


@router.post("/geper/login")
def login(body: Login, workspace: Workspace = Depends(get_workspace)):
    session = workspace.session
    session.login(body.email, body.password, body.totp_code, (body.org_id or "").strip() or None)
    return {"status": session.status()["geper"], "conversations": session.list_conversations()}


@router.post("/geper/logout")
def logout(workspace: Workspace = Depends(get_workspace)):
    for event in workspace.stops.values():
        event.set()
    session = workspace.session
    session.logout()
    return {"status": session.status()["geper"], "conversations": session.list_conversations(),
            "current": session.current.id}


@router.get("/geper/patients", dependencies=[Depends(require_feature("geper"))])
def search_patients(q: str = "", workspace: Workspace = Depends(get_workspace)):
    """GEPER's name search. The person chooses from the results; SOMA never picks by name."""
    items, total = workspace.session.search_patients(q)
    return {"items": items, "total": total}


@router.post("/conversations/{cid}/patient", dependencies=[Depends(require_feature("geper"))])
def choose_patient(body: PatientChoice, workspace: Workspace = Depends(get_workspace),
                   conversation=Depends(get_conversation)):
    workspace.session.select_patient(conversation, body.patient_id)
    return conversation_payload(conversation)


def status(workspace):
    return workspace.session.status()["geper"]


feature = Feature(
    id="geper", title="GEPER", description="Sign in to GEPER and choose the patient.",
    ui="/static/js/features/geper.js", router=router, order=20, status=status,
)
