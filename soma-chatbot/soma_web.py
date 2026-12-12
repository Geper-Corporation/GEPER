"""Start SOMA's web interface.

    .\\.venv\\Scripts\\python.exe .\\soma_web.py

It opens http://127.0.0.1:8765 in your browser. Press Ctrl+C here to stop it.
Settings come from the same environment variables as the terminal version;
see README.md.
"""
import json
import os
import socket
import sys
import threading
import webbrowser

import soma_agent
from soma.backend import is_loopback
from soma.local_only import local_only
from soma.voice import VoiceServices
from soma.web.app import LOOPBACK, create_app
from soma.web.deps import Settings

PREFS = soma_agent.BASE_DIR / ".soma" / "settings.json"


def _saved_model():
    try:
        return json.loads(PREFS.read_text(encoding="utf-8")).get("model") or None
    except (OSError, ValueError, AttributeError):
        return None


def _port_free(host, port):
    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as probe:
        try:
            probe.bind((host, port))
            return True
        except OSError:
            return False


def main():
    import uvicorn

    settings = Settings.from_env(
        geper_url=soma_agent.GEPER_URL, knowledge_base=bool(soma_agent.GEPER_KNOWLEDGE), prefs_path=PREFS,
    )
    if not is_loopback(soma_agent.OLLAMA_URL) and os.environ.get("SOMA_ALLOW_REMOTE_OLLAMA") != "1":
        raise SystemExit("SOMA_OLLAMA_URL points to another machine. Conversations can contain patient data. "
                         "Set SOMA_ALLOW_REMOTE_OLLAMA=1 only if that machine is approved for it.")
    if settings.host.strip("[]") not in LOOPBACK and os.environ.get("SOMA_WEB_ALLOW_REMOTE") != "1":
        raise SystemExit("SOMA's web interface has no sign-in of its own and serves plain http, so it only "
                         "listens on this computer. Set SOMA_WEB_ALLOW_REMOTE=1 only behind an approved HTTPS proxy.")
    if not os.environ.get("SOMA_MODEL", "").strip():
        soma_agent.LLM.model = _saved_model() or soma_agent.LLM.model

    voice = VoiceServices.from_env()  # refuses a voice service on an unapproved server
    app = create_app(settings, soma_agent.ask_soma, llm=soma_agent.LLM)
    app.state.voice = voice
    if not _port_free(settings.host, settings.port):
        raise SystemExit(f"Port {settings.port} is in use. If SOMA is already running, open "
                         f"http://127.0.0.1:{settings.port}. Otherwise set SOMA_WEB_PORT to another number.")

    host = "127.0.0.1" if settings.host in ("127.0.0.1", "0.0.0.0") else settings.host
    url = f"http://{'[' + host + ']' if ':' in host else host}:{settings.port}"
    print("\n  SOMA-1 web interface")
    print(f"  Open      {url}")
    print(f"  Model     {soma_agent.LLM.model}")
    print(f"  GEPER     {settings.geper_url}")
    print(f"  Voice     listen {voice.stt_url or 'off'}, speak {voice.tts_url or 'off'}")
    if local_only():
        print("  Hospital  on: online ClinVar and GitHub are switched off")
    print("  Stop      Ctrl+C\n")
    if "--no-browser" not in sys.argv:
        threading.Timer(1.2, webbrowser.open, args=(url,)).start()
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning")


if __name__ == "__main__":
    main()
