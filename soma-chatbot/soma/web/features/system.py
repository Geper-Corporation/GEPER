"""Health of the local model and GEPER, and the choice of model."""
import json

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ... import SomaError
from ..deps import Settings, Workspace, get_settings, get_workspace
from . import Feature

router = APIRouter(prefix="/api/system", tags=["system"])


class ModelChoice(BaseModel):
    model: str = Field(min_length=1, max_length=200)


def _llm(request):
    llm = request.app.state.llm
    if llm is None:
        raise SomaError("No language model is configured.", code="model_missing")
    return llm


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
