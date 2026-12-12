"""SOMA's speech-to-text service: a WAV recording in, the words out.

Runs Whisper (faster-whisper) on this server. Audio is read from the request,
transcribed in memory and dropped; neither the audio nor the words are logged
or stored. The model is loaded from a local folder, so it works with no
internet connection.

    SOMA_STT_MODEL        folder of a faster-whisper model (for example large-v3), required
    SOMA_STT_DEVICE       cuda (default) or cpu
    SOMA_STT_COMPUTE      float16 on cuda, int8 on cpu by default

    uvicorn voice_services.stt_server:from_environment --factory --host 0.0.0.0 --port 9001
"""
import io
import os
import threading

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .common import GENETICS_PROMPT, LANGUAGES, MAX_AUDIO_BYTES, is_wav


class WhisperEngine:
    def __init__(self, model_dir, device="cuda", compute_type=None):
        from faster_whisper import WhisperModel  # heavy: only on the speech server

        self.model = WhisperModel(model_dir, device=device,
                                  compute_type=compute_type or ("float16" if device == "cuda" else "int8"),
                                  local_files_only=True)
        self.lock = threading.Lock()  # one recording at a time on the GPU

    def transcribe(self, audio, language=None):
        with self.lock:
            segments, info = self.model.transcribe(
                io.BytesIO(audio), language=language, beam_size=5, vad_filter=True,
                initial_prompt=GENETICS_PROMPT, condition_on_previous_text=False)
            text = " ".join(s.text.strip() for s in segments).strip()
        return {"text": text, "language": info.language if info.language in LANGUAGES else None}


def create_app(engine):
    app = FastAPI(title="SOMA speech-to-text", docs_url=None, redoc_url=None, openapi_url=None)

    def refuse(status, detail):
        return JSONResponse({"detail": detail}, status_code=status)

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/transcribe")
    async def transcribe(request: Request, language: str = ""):
        audio = bytearray()
        async for chunk in request.stream():
            audio += chunk
            if len(audio) > MAX_AUDIO_BYTES:
                return refuse(413, "The recording is too long.")
        if not is_wav(bytes(audio)):
            return refuse(400, "Send a WAV recording.")
        try:
            return engine.transcribe(bytes(audio), language if language in LANGUAGES else None)
        except Exception as error:  # never echo the audio or its words
            return refuse(500, f"Transcription failed ({type(error).__name__}).")

    return app


def from_environment():
    model = os.environ.get("SOMA_STT_MODEL", "").strip()
    if not model or not os.path.isdir(model):
        raise SystemExit("Set SOMA_STT_MODEL to the folder of a faster-whisper model on this server.")
    return create_app(WhisperEngine(model, os.environ.get("SOMA_STT_DEVICE", "cuda"),
                                    os.environ.get("SOMA_STT_COMPUTE") or None))
