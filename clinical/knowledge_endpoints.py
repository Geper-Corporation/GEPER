"""
clinical/knowledge_endpoints.py
───────────────────────────────
SOMA'S KNOWLEDGE BASE (migration 0047, prototype). Five routes, each a TRANSLATION: HTTP in, one DataAccess method, HTTP out. No SQL, no
second permission system and no model call here.

  POST /knowledge/search                          any staff role: passages of the caller's organisation's APPROVED documents
  POST /knowledge/documents                       Administrator: upload a document as a DRAFT (chunks with their embeddings)
  POST /knowledge/documents/{document_id}/approve Approver: approve a draft so staff can find it
  GET  /knowledge/documents                       Administrator, Approver or Auditor: the organisation's documents, every status
  POST /knowledge/documents/{document_id}/retire  Administrator: remove a document from search (retired; nothing is deleted)

Soma (soma-chatbot/soma/knowledge.py) calls the search with the signed-in staff member's own bearer session, so the organisation is that
session's, as everywhere else in this service; no request model carries an organisation. Embeddings are made by the caller on GEPER's own
servers (BGE-M3 through Ollama) and arrive as numbers. The search text is never written to the audit log (only the number of passages).

NOT FOR PATIENT DATA: a knowledge document is hospital procedure or reference text. Until a pilot hospital is chosen, only synthetic documents.
"""
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from clinical.admin_endpoints import _forbidden, _not_found, _target
from clinical.data_access import AuthorizationError, DataAccess, KnowledgeRefusedError, Session
from clinical.endpoints import ErrorResponse, _get_data_access, _get_session
from clinical.route_classes import BoundedBodyRoute

router = APIRouter(prefix="/knowledge", tags=["knowledge"], route_class=BoundedBodyRoute)


# `extra="forbid"` and NO value constraint on any field: a body that tries to carry an organisation is refused, and every value rule is the
# domain method's, after the role gate (the same rule as the administrative and laboratory surfaces).


class KnowledgeSearchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search_text: Any
    embedding: Any = None
    limit: Any = 5


class KnowledgeChunkBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    heading: Any = None
    text: Any
    embedding: Any


class KnowledgeDocumentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Any
    source_label: Any
    version_label: Any
    language: Any
    chunks: list[KnowledgeChunkBody]


class KnowledgePassage(BaseModel):
    chunk_id: str
    document_id: str
    title: str
    version_label: str
    heading: Optional[str]
    text: str
    score: float


class KnowledgeSearchView(BaseModel):
    results: list[KnowledgePassage]


class KnowledgeDocumentView(BaseModel):
    document_id: str
    status: str
    chunk_count: Optional[int] = None


class KnowledgeDocumentSummary(BaseModel):
    document_id: str
    title: str
    source_label: str
    version_label: str
    language: str
    status: str
    chunk_count: int
    uploaded_by: str
    uploaded_at: str
    approved_by: Optional[str] = None
    approved_at: Optional[str] = None
    retired_by: Optional[str] = None
    retired_at: Optional[str] = None


class KnowledgeDocumentListView(BaseModel):
    documents: list[KnowledgeDocumentSummary]


class KnowledgeErrorResponse(BaseModel):
    detail: str
    code: str


def _refused(exc: KnowledgeRefusedError) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": str(exc), "code": exc.code})


@router.post(
    "/search",
    response_model=KnowledgeSearchView,
    summary="Search the caller's organisation's approved knowledge documents (any staff role)",
    responses={
        400: {"model": KnowledgeErrorResponse, "description": "Refused; `code` is search_text_refused, limit_refused or embedding_refused"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
    },
)
def search_knowledge(
    body: KnowledgeSearchBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.search_knowledge`, and nothing else."""
    try:
        rows = dao.search_knowledge(session, body.search_text, body.embedding, body.limit)
    except AuthorizationError:
        raise _forbidden()
    except KnowledgeRefusedError as exc:
        return _refused(exc)
    return {
        "results": [
            {**r, "chunk_id": str(r["chunk_id"]), "document_id": str(r["document_id"])} for r in rows
        ]
    }


@router.post(
    "/documents",
    status_code=status.HTTP_201_CREATED,
    response_model=KnowledgeDocumentView,
    summary="Upload a knowledge document as a draft (Administrator). Procedure text only, never patient data",
    responses={
        400: {"model": KnowledgeErrorResponse, "description": "Refused; `code` names the field"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
    },
)
def create_knowledge_document(
    body: KnowledgeDocumentBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.create_knowledge_document`, and nothing else."""
    try:
        row = dao.create_knowledge_document(
            session,
            body.title,
            body.source_label,
            body.version_label,
            body.language,
            [c.model_dump() for c in body.chunks],
        )
    except AuthorizationError:
        raise _forbidden()
    except KnowledgeRefusedError as exc:
        return _refused(exc)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={"document_id": str(row["document_id"]), "status": row["status"], "chunk_count": row["chunk_count"]},
    )


@router.post(
    "/documents/{document_id}/approve",
    response_model=KnowledgeDocumentView,
    summary="Approve a draft knowledge document so staff can find it (Approver)",
    responses={
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found (absent, malformed or another organisation's)"},
    },
)
def approve_knowledge_document(
    document_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.approve_knowledge_document`, and nothing else."""
    try:
        row = dao.approve_knowledge_document(session, _target(document_id))
    except AuthorizationError:
        raise _forbidden()
    if row is None:
        raise _not_found()
    return {"document_id": str(row["document_id"]), "status": row["status"]}


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


@router.get(
    "/documents",
    response_model=KnowledgeDocumentListView,
    summary="The organisation's knowledge documents, newest first, every status (Administrator, Approver or Auditor)",
    responses={
        400: {"model": KnowledgeErrorResponse, "description": "Refused; `code` is status_refused"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
    },
)
def list_knowledge_documents(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.list_knowledge_documents`, and nothing else. `?status=draft|approved|retired` narrows the list."""
    try:
        page = dao.list_knowledge_documents(session, status_filter)
    except AuthorizationError:
        raise _forbidden()
    except KnowledgeRefusedError as exc:
        return _refused(exc)
    return {"documents": [{k: (_text(v) if k != "chunk_count" else v) for k, v in d.items()} for d in page["documents"]]}


@router.post(
    "/documents/{document_id}/retire",
    response_model=KnowledgeDocumentView,
    summary="Remove a knowledge document from search (Administrator). It is retired, never deleted",
    responses={
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found (absent, malformed or another organisation's)"},
    },
)
def retire_knowledge_document(
    document_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.retire_knowledge_document`, and nothing else."""
    try:
        row = dao.retire_knowledge_document(session, _target(document_id))
    except AuthorizationError:
        raise _forbidden()
    if row is None:
        raise _not_found()
    return {"document_id": str(row["document_id"]), "status": row["status"]}
