"""Loading a VCF file into a conversation.

The browser sends the file as the raw request body. It is written to a private
temporary folder, read, and deleted at once: only the variant list stays, in
memory.
"""
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool

from ... import SomaError
from ..deps import Settings, Workspace, conversation_payload, get_conversation, get_settings, get_workspace
from . import Feature

router = APIRouter(prefix="/api/conversations/{cid}", tags=["files"])


def _too_large(settings):
    error = SomaError(f"The file is larger than {settings.max_upload_mb} MB.", code="file_too_large")
    error.status = 413
    return error


def _display_name(raw):
    name = Path(unquote(raw or "").replace("\\", "/")).name
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()[:200]
    if not name.lower().endswith((".vcf", ".vcf.gz")):
        raise SomaError("Choose a .vcf or .vcf.gz file.", code="file_type")
    return name


@router.post("/file")
async def upload(request: Request, assembly: str = "", workspace: Workspace = Depends(get_workspace),
                 conversation=Depends(get_conversation), settings: Settings = Depends(get_settings)):
    name = _display_name(request.headers.get("x-file-name"))
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > settings.max_upload_bytes:
        raise _too_large(settings)
    folder = Path(tempfile.mkdtemp(prefix="soma-upload-"))
    path = folder / ("upload.vcf.gz" if name.lower().endswith(".gz") else "upload.vcf")
    try:
        size = 0
        with open(path, "wb") as handle:
            async for chunk in request.stream():
                size += len(chunk)
                if size > settings.max_upload_bytes:
                    raise _too_large(settings)
                handle.write(chunk)
        if size == 0:
            raise SomaError("The file is empty.", code="file_empty")
        await run_in_threadpool(workspace.session.load_file, conversation, path, assembly.strip() or None, name,
                                admit=request.app.state.store.admit_upload)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return conversation_payload(conversation)


@router.delete("/file")
def remove(workspace: Workspace = Depends(get_workspace), conversation=Depends(get_conversation)):
    workspace.session.clear_file(conversation)
    return conversation_payload(conversation)


feature = Feature(
    id="files", title="Files", description="Load a VCF file from this computer.",
    ui="/static/js/features/files.js", router=router, order=30,
)
