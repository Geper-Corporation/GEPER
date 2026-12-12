"""The voice bot: speak a question, hear the answer in SOMA's voice.

The browser records a short WAV, sends it here, and puts the words it gets
back into the conversation as if typed. Answers can be read aloud. The audio
goes only to the speech-to-text and voice services set in SOMA_STT_URL and
SOMA_TTS_URL (see soma/voice.py); nothing is stored.
"""
from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from ... import SomaError
from ...voice import LANGUAGES, MAX_AUDIO_BYTES, MAX_SPEECH_CHARS, VoiceServices
from ..deps import Workspace, get_workspace
from . import Feature

router = APIRouter(prefix="/api/voice", tags=["voice"])


class Speech(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_SPEECH_CHARS * 4)
    language: str = Field(default="", max_length=8)


def services(request):
    voice = getattr(request.app.state, "voice", None)
    if voice is None:
        voice = request.app.state.voice = VoiceServices.from_env()
    return voice


def _too_long():
    error = SomaError("The recording is too long. Keep a question under two minutes.", code="audio_too_long")
    error.status = 413
    return error


@router.get("/status")
def status(request: Request, workspace: Workspace = Depends(get_workspace)):
    return services(request).status()


@router.post("/listen")
async def listen(request: Request, language: str = "", workspace: Workspace = Depends(get_workspace)):
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_AUDIO_BYTES:
        raise _too_long()
    audio = bytearray()
    async for chunk in request.stream():
        audio += chunk
        if len(audio) > MAX_AUDIO_BYTES:
            raise _too_long()
    return await run_in_threadpool(services(request).listen, bytes(audio),
                                   language if language in LANGUAGES else None)


@router.post("/speak")
async def speak(body: Speech, request: Request, workspace: Workspace = Depends(get_workspace)):
    audio = await run_in_threadpool(services(request).speak, body.text,
                                    body.language if body.language in LANGUAGES else None)
    return Response(audio, media_type="audio/wav", headers={"cache-control": "no-store"})


feature = Feature(
    id="voice", title="Voice", description="Ask by speaking and hear answers in SOMA's voice.",
    ui="/static/js/features/voice.js", router=router, order=60,
)
