"""SOMA's voice: text in, WAV audio out, in a voice cloned from one recorded sample.

Runs Chatterbox Multilingual (Resemble AI, MIT licence, English and Hindi among
its languages) on this server. The voice comes from SOMA_TTS_VOICE_SAMPLE, a
clean recording of about ten seconds of the person whose voice SOMA uses. Text
is spoken and dropped; nothing is logged or stored.

PROTOTYPE DEFAULT: with SOMA_TTS_VOICE_SAMPLE unset, SOMA speaks in the voice in
voice_services/voices/soma-male.wav, the founder's own recording, kept in git by
their choice so a fresh clone already has a voice. Remove it from the
repository's history before the repository is shared more widely or goes to
production, and set SOMA_TTS_VOICE_SAMPLE to a sample kept on the server.

    SOMA_TTS_VOICE_SAMPLE  WAV recording of the voice to use (default: the bundled voice above)
    SOMA_TTS_MODEL_DIR     folder with the Chatterbox Multilingual checkpoint, required (no download)
    SOMA_TTS_DEVICE        cuda (default) or cpu

    uvicorn voice_services.tts_server:from_environment --factory --host 0.0.0.0 --port 9002
"""
import os
import threading

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from .common import LANGUAGES, MAX_TEXT_CHARS, join_wavs, sentences, wav_bytes


class Speech(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    language: str = Field(default="en", max_length=8)


class ChatterboxEngine:
    def __init__(self, model_dir, voice_sample, device="cuda"):
        from chatterbox.mtl_tts import ChatterboxMultilingualTTS  # heavy: only on the voice server

        self.model = ChatterboxMultilingualTTS.from_local(model_dir, device=device)
        self.voice_sample = voice_sample
        self.lock = threading.Lock()  # one answer at a time on the GPU

    def synthesize(self, text, language):
        parts = []
        with self.lock:
            for piece in sentences(text):
                audio = self.model.generate(piece, language_id=language, audio_prompt_path=self.voice_sample)
                parts.append(wav_bytes(audio.squeeze().tolist(), self.model.sr, pause_seconds=0.2))
        return join_wavs(parts)


def create_app(engine):
    app = FastAPI(title="SOMA voice", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/speak")
    def speak(body: Speech):
        if not sentences(body.text):
            return JSONResponse({"detail": "There is nothing to say."}, status_code=400)
        language = body.language if body.language in LANGUAGES else "en"
        try:
            audio = engine.synthesize(body.text, language)
        except Exception as error:  # never echo the text
            return JSONResponse({"detail": f"Speech failed ({type(error).__name__})."}, status_code=500)
        return Response(audio, media_type="audio/wav", headers={"cache-control": "no-store"})

    return app


DEFAULT_VOICE_SAMPLE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voices", "soma-male.wav")


def voice_sample_path() -> str:
    """SOMA_TTS_VOICE_SAMPLE when set, otherwise the bundled prototype voice."""
    return os.environ.get("SOMA_TTS_VOICE_SAMPLE", "").strip() or DEFAULT_VOICE_SAMPLE


def from_environment():
    sample = voice_sample_path()
    model_dir = os.environ.get("SOMA_TTS_MODEL_DIR", "").strip()
    if not sample or not os.path.isfile(sample):
        raise SystemExit("Set SOMA_TTS_VOICE_SAMPLE to the WAV recording of the voice SOMA should use.")
    if not model_dir or not os.path.isdir(model_dir):
        raise SystemExit("Set SOMA_TTS_MODEL_DIR to the folder with the Chatterbox Multilingual checkpoint.")
    return create_app(ChatterboxEngine(model_dir, sample, os.environ.get("SOMA_TTS_DEVICE", "cuda")))
