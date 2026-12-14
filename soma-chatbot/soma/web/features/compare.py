"""Comparing the loaded file with GEPER's reviewed results."""
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ..deps import Workspace, conversation_payload, get_conversation, get_workspace, require_feature
from . import Feature

router = APIRouter(prefix="/api/conversations/{cid}", tags=["compare"])


class CompareRequest(BaseModel):
    report_id: Optional[str] = Field(default=None, max_length=64)


@router.post("/compare", dependencies=[Depends(require_feature("compare"))])
def run_compare(body: CompareRequest, workspace: Workspace = Depends(get_workspace),
                conversation=Depends(get_conversation)):
    workspace.session.compare(conversation, (body.report_id or "").strip() or None)
    return conversation_payload(conversation)


feature = Feature(
    id="compare", title="Comparison", description="Compare a VCF with GEPER's reviewed results.",
    ui="/static/js/features/compare.js", router=router, order=40,
)
