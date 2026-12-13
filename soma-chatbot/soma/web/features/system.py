"""Health of the local model and GEPER, and the choice of model."""
import json

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ... import SomaError
from ..deps import Settings, Workspace, get_settings, get_workspace
from ..staff_sign_in import ADMINISTRATOR
from . import Feature

router = APIRouter(prefix="/api/system", tags=["system"])


class ModelChoice(BaseModel):
    model: str = Field(min_length=1, max_length=200)


def _llm(request):
    llm = request.app.state.llm
    if llm is None:
        raise SomaError("No language model is configured.", code="model_missing")
    return llm


def _require_administrator(request):
    """In hospital mode the model is shared by every staff member, so only a GEPER Administrator may change it."""
    check = getattr(request.app.state, "session_check", None)
    if check is None:
        return  # one person's own SOMA on their own computer
    token = (request.scope.get("state") or {}).get("geper_session")
    if ADMINISTRATOR not in check.roles(token):
        error = SomaError("Only a GEPER Administrator can change SOMA's model, because it is shared by all staff.",
                          code="administrator_required")
        error.status = 403
        raise error


@router.get("/health")
def health(request: Request, workspace: Workspace = Depends(get_workspace),
           settings: Settings = Depends(get_settings)):
    llm = request.app.state.llm
    return {
        "model": llm.health() if llm else {"ok": False, "reachable": False, "model": None, "models": [],
                                           "message": "No language model is configured."},
        "geper": workspace.session.client.health(),
        "knowledge_base": settings.knowledge_base,
    }


@router.put("/model")
def choose_model(choice: ModelChoice, request: Request, settings: Settings = Depends(get_settings)):
    _require_administrator(request)
    llm = _llm(request)
    if choice.model not in llm.models():
        raise SomaError(f"The model '{choice.model}' is not installed in Ollama.", code="model_missing")
    llm.model = choice.model
    if settings.prefs_path:
        try:
            settings.prefs_path.parent.mkdir(parents=True, exist_ok=True)
            settings.prefs_path.write_text(json.dumps({"model": choice.model}), encoding="utf-8")
        except OSError:
            pass  # the choice still applies until SOMA restarts
    return llm.health()


feature = Feature(
    id="system", title="System", description="Model and server health, and the choice of model.",
    ui="/static/js/features/system.js", router=router, order=10,
)
