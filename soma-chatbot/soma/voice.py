"""The voice bot's two outside parts: speech-to-text and SOMA's spoken voice.

Neither runs inside SOMA. Each is its own small service (voice_services/) on
servers the deployment controls, for a hospital GEPER's servers in India:

    SOMA_STT_URL   speech-to-text, for example http://soma-stt:9001
    SOMA_TTS_URL   the voice, cloned from a recorded sample, for example http://soma-tts:9002

A staff member's voice and SOMA's answers can hold patient details, so SOMA
only talks to these services on this computer, or on hosts named in
SOMA_VOICE_ALLOWED_HOSTS (comma-separated, for example "soma-stt,soma-tts").
Audio and text are passed through and never stored or logged.
"""
import os
import re
from urllib.parse import urlsplit

import requests

from . import SomaError
from .backend import is_loopback

LANGUAGES = ("en", "hi")
MAX_AUDIO_BYTES = 4 * 1024 * 1024   # about two minutes of 16 kHz mono 16-bit audio
MAX_SPEECH_CHARS = 2000
CONNECT_TIMEOUT = 5
LISTEN_TIMEOUT = 90
SPEAK_TIMEOUT = 180


def _allowed_hosts():
    return {h.strip().lower() for h in os.environ.get("SOMA_VOICE_ALLOWED_HOSTS", "").split(",") if h.strip()}


def check_service_url(url, name):
    """Refuse a voice service that is not on this computer or on an approved host."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SystemExit(f"{name} must be an http or https address, not '{url}'.")
    host = parts.hostname.lower()
    if not is_loopback(url) and host not in _allowed_hosts():
        raise SystemExit(
            f"{name} points to {host}, which is not this computer. A staff member's voice and SOMA's answers "
            f"can contain patient details. Add {host} to SOMA_VOICE_ALLOWED_HOSTS only if that server is "
            "approved for patient data (for a hospital: GEPER's own servers in India).")
    return url.rstrip("/")


def is_wav(data):
    return len(data) > 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


_CODE_BLOCK = re.compile(r"```.*?```", re.S)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL = re.compile(r"https?://\S*[^\s.,;:!?)\]]")
_MARKS = re.compile(r"[*_`#>|~]+")
_LIST_MARK = re.compile(r"^\s*(?:[-+•]|\d+[.)])\s+", re.M)


def speakable(text):
    """Text as it should be read aloud: no Markdown marks, code or web addresses."""
    text = _CODE_BLOCK.sub(" ", text or "")
    text = _LINK.sub(r"\1", text)
    text = _URL.sub(" ", text)
    text = _LIST_MARK.sub("", text)
    text = _MARKS.sub(" ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    if len(text) > MAX_SPEECH_CHARS:
        cut = text.rfind(".", 0, MAX_SPEECH_CHARS)
        text = text[: cut + 1 if cut > MAX_SPEECH_CHARS // 2 else MAX_SPEECH_CHARS]
    return text


def guess_language(text):
    """Hindi when the text is mostly Devanagari, otherwise English."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return "en"
    devanagari = sum(1 for c in letters if "ऀ" <= c <= "ॿ")
    return "hi" if devanagari * 2 >= len(letters) else "en"


class VoiceServices:
    """Client for the speech-to-text and voice services. Either may be absent."""

    def __init__(self, stt_url=None, tts_url=None):
        self.stt_url = check_service_url(stt_url, "SOMA_STT_URL") if stt_url else None
        self.tts_url = check_service_url(tts_url, "SOMA_TTS_URL") if tts_url else None
        self._http = requests.Session()
        # Never send audio through a proxy that the computer happens to have set.
        self._http.trust_env = False

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("SOMA_STT_URL", "").strip() or None,
                   os.environ.get("SOMA_TTS_URL", "").strip() or None)

    def _health(self, url):
        if not url:
            return {"configured": False, "ok": False}
        try:
            response = self._http.get(url + "/health", timeout=(CONNECT_TIMEOUT, 10))
            return {"configured": True, "ok": response.ok}
        except requests.RequestException:
            return {"configured": True, "ok": False}

    def status(self):
        return {"listen": self._health(self.stt_url), "speak": self._health(self.tts_url)}

    def listen(self, audio, language=None):
        """A WAV recording to text. `language` is "en", "hi" or None to detect it."""
        if not self.stt_url:
            raise SomaError("Speech-to-text is not set up on this server.", code="voice_not_configured")
        if len(audio) > MAX_AUDIO_BYTES:
            error = SomaError("The recording is too long. Keep a question under two minutes.", code="audio_too_long")
            error.status = 413
            raise error
        if not is_wav(audio):
            raise SomaError("The recording is not a WAV file.", code="audio_invalid")
        params = {"language": language} if language in LANGUAGES else {}
        try:
            response = self._http.post(self.stt_url + "/transcribe", data=audio, params=params,
                                       headers={"Content-Type": "audio/wav"},
                                       timeout=(CONNECT_TIMEOUT, LISTEN_TIMEOUT))
        except requests.RequestException:
            raise SomaError("The speech-to-text service is not answering.", code="voice_unreachable")
        if not response.ok:
            raise SomaError(f"The speech-to-text service answered {response.status_code}.", code="voice_error")
        try:
            body = response.json()
            text = str(body.get("text", "")).strip()
        except (ValueError, AttributeError):
            raise SomaError("The speech-to-text service sent an answer SOMA cannot read.", code="voice_error")
        return {"text": text, "language": body.get("language") if body.get("language") in LANGUAGES else None}

    def speak(self, text, language=None):
        """Text to WAV audio in SOMA's voice."""
        if not self.tts_url:
            raise SomaError("SOMA's voice is not set up on this server.", code="voice_not_configured")
        text = speakable(text)
        if not text:
            raise SomaError("There is nothing to read aloud.", code="empty_message")
        language = language if language in LANGUAGES else guess_language(text)
        try:
            response = self._http.post(self.tts_url + "/speak", json={"text": text, "language": language},
                                       timeout=(CONNECT_TIMEOUT, SPEAK_TIMEOUT))
        except requests.RequestException:
            raise SomaError("SOMA's voice service is not answering.", code="voice_unreachable")
        if not response.ok:
            raise SomaError(f"SOMA's voice service answered {response.status_code}.", code="voice_error")
        if not is_wav(response.content):
            raise SomaError("SOMA's voice service sent something that is not audio.", code="voice_error")
        return response.content
