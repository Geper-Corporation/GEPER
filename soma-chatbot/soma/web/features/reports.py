"""The comparison report: preview in the browser, or download as Markdown.

Reports are built on request and never saved on the server.
"""
from datetime import datetime

from fastapi import APIRouter, Depends
from fastapi.responses import Response

from ..deps import Workspace, get_conversation, get_workspace, require_feature
from . import Feature

router = APIRouter(prefix="/api/conversations/{cid}", tags=["reports"])


def _filename(conversation):
    patient = (conversation.patient_id or "patient")[:8]
    return f"soma-comparison-{patient}-{datetime.now():%Y%m%d-%H%M}.md"


@router.get("/report", dependencies=[Depends(require_feature("reports"))])
def report(download: bool = False, workspace: Workspace = Depends(get_workspace),
           conversation=Depends(get_conversation)):
    text = workspace.session.report_text(conversation)
    filename = _filename(conversation)
    if not download:
        return {"filename": filename, "markdown": text}
    return Response(text, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


feature = Feature(
    id="reports", title="Reports", description="Preview and download comparison reports.",
    ui="/static/js/features/reports.js", router=router, order=50,
)
