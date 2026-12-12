"""Hospital mode and the voice bot. Synthetic data only; no internet, model or GPU needed.

The speech services are stood in for by a small HTTP server on this computer.
Tests of the FastAPI routes run only where fastapi and httpx are installed.
"""
import io
import json
import os
import sys
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import clinvar_tool  # noqa: E402
import github_inspector_v2  # noqa: E402
import soma_agent  # noqa: E402
from soma import SomaError  # noqa: E402
from soma.local_only import OUTSIDE_TOOLS, REPOSITORY_OFF  # noqa: E402
from soma.voice import VoiceServices, check_service_url, guess_language, speakable  # noqa: E402
from voice_services.common import join_wavs, sentences, wav_bytes  # noqa: E402

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

LOCAL = {"SOMA_LOCAL_ONLY": "1"}


def silence(seconds=0.5, rate=16000):
    return wav_bytes([0.0] * int(rate * seconds), rate)


def no_internet(*args, **kwargs):
    raise AssertionError("A request went out although hospital mode is on.")


class HospitalModeTests(unittest.TestCase):
    def test_outside_tools_are_not_offered_in_hospital_mode(self):
        with mock.patch.dict(os.environ, LOCAL):
            names = soma_agent.active_tools().names()
        for name in OUTSIDE_TOOLS:
            self.assertNotIn(name, names)
        self.assertIn("search_local_clinvar", names)
        self.assertIn("compare_patient_variant_with_local_clinvar", names)

    def test_outside_tools_stay_without_hospital_mode(self):
        with mock.patch.dict(os.environ, {"SOMA_LOCAL_ONLY": ""}):
            names = soma_agent.active_tools().names()
        for name in OUTSIDE_TOOLS:
            self.assertIn(name, names)

    def test_online_clinvar_refuses_without_a_request(self):
        with mock.patch.dict(os.environ, LOCAL), mock.patch("requests.get", no_internet):
            result = clinvar_tool.search_clinvar("rs6025")
        self.assertIn("outside this hospital's servers", result["error"])

    def test_github_reader_refuses_without_a_request(self):
        with mock.patch.dict(os.environ, LOCAL), mock.patch("requests.get", no_internet):
            result = github_inspector_v2.github_inspect("repo")
        self.assertIn("outside this hospital's servers", result["error"])

    def test_repository_question_gets_fixed_answer(self):
        with mock.patch.dict(os.environ, LOCAL), \
                mock.patch.object(soma_agent, "answer_github_question", side_effect=AssertionError("GitHub read")):
            answer, repository = soma_agent.ask_soma("Explain the repository architecture of GEPER.")
        self.assertEqual(answer, REPOSITORY_OFF)
        self.assertFalse(repository)

    def test_model_is_told_and_given_only_local_tools(self):
        seen = {}

        def fake_answer(messages, registry, **kwargs):
            seen["system"] = messages[0]["content"]
            seen["tools"] = registry.names()
            return "ok"

        with mock.patch.dict(os.environ, LOCAL), mock.patch.object(soma_agent.LLM, "answer", fake_answer):
            soma_agent._model_reply("What does BRCA2 do?", [])
        self.assertIn("HOSPITAL MODE", seen["system"])
        self.assertNotIn("search_clinvar", seen["tools"])


class FakeSpeech(BaseHTTPRequestHandler):
    """Stands in for both speech services."""
    received = []

    def log_message(self, *args):
        pass

    def _reply(self, status, body, kind="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._reply(200, b'{"ok": true}')

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        FakeSpeech.received.append((self.path, body))
        if self.path.startswith("/transcribe"):
            self._reply(200, json.dumps({"text": " What does BRCA2 do? ", "language": "en"}).encode())
        elif self.path == "/speak":
            self._reply(200, silence(0.1), "audio/wav")
        else:
            self._reply(404, b"{}")


class VoiceClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeSpeech)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeSpeech.received.clear()

    def test_service_on_another_server_is_refused_unless_approved(self):
        with mock.patch.dict(os.environ, {"SOMA_VOICE_ALLOWED_HOSTS": ""}):
            with self.assertRaises(SystemExit):
                check_service_url("https://speech.example.com", "SOMA_STT_URL")
        with mock.patch.dict(os.environ, {"SOMA_VOICE_ALLOWED_HOSTS": "soma-stt, soma-tts"}):
            self.assertEqual(check_service_url("http://soma-stt:9001/", "SOMA_STT_URL"), "http://soma-stt:9001")
        self.assertEqual(check_service_url("http://127.0.0.1:9001", "SOMA_STT_URL"), "http://127.0.0.1:9001")

    def test_listen_sends_wav_and_returns_words(self):
        voice = VoiceServices(self.url, self.url)
        result = voice.listen(silence(), "hi")
        self.assertEqual(result["text"], "What does BRCA2 do?")
        path, body = FakeSpeech.received[0]
        self.assertEqual(path, "/transcribe?language=hi")
        self.assertTrue(body.startswith(b"RIFF"))

    def test_listen_refuses_what_is_not_a_short_wav(self):
        voice = VoiceServices(self.url, None)
        with self.assertRaises(SomaError) as caught:
            voice.listen(b"not audio at all" * 10)
        self.assertEqual(caught.exception.code, "audio_invalid")
        with self.assertRaises(SomaError) as caught:
            voice.listen(b"RIFF" + b"\0" * (5 * 1024 * 1024))
        self.assertEqual(caught.exception.code, "audio_too_long")
        self.assertEqual(FakeSpeech.received, [])

    def test_speak_sends_plain_text_and_returns_wav(self):
        voice = VoiceServices(None, self.url)
        audio = voice.speak("**BRCA2** helps repair DNA. See https://example.org/x.")
        self.assertTrue(audio.startswith(b"RIFF"))
        sent = json.loads(FakeSpeech.received[0][1])
        self.assertEqual(sent, {"text": "BRCA2 helps repair DNA. See .", "language": "en"})

    def test_missing_services_say_so(self):
        voice = VoiceServices(None, None)
        self.assertEqual(voice.status(), {"listen": {"configured": False, "ok": False},
                                          "speak": {"configured": False, "ok": False}})
        with self.assertRaises(SomaError) as caught:
            voice.speak("Hello")
        self.assertEqual(caught.exception.code, "voice_not_configured")


class SpeechTextTests(unittest.TestCase):
    def test_speakable_drops_markdown_code_and_links(self):
        text = "# Result\n- **BRCA2**: [ClinVar](https://x.org)\n```\ncode\n```\nDone."
        self.assertEqual(speakable(text), "Result\nBRCA2 : ClinVar\nDone.")

    def test_language_guess(self):
        self.assertEqual(guess_language("BRCA2 डीएनए की मरम्मत में मदद करता है"), "hi")
        self.assertEqual(guess_language("BRCA2 helps repair DNA"), "en")

    def test_sentences_split_long_text(self):
        pieces = sentences("One. Two! " + "word " * 120)
        self.assertEqual(pieces[:2], ["One.", "Two!"])
        self.assertTrue(all(len(p) <= 301 for p in pieces))
        self.assertEqual(sentences("पहला वाक्य। दूसरा।"), ["पहला वाक्य।", "दूसरा।"])

    def test_wavs_join(self):
        joined = join_wavs([silence(0.25), silence(0.5)])
        with wave.open(io.BytesIO(joined)) as file:
            self.assertEqual(file.getnframes(), 12000)
            self.assertEqual(file.getframerate(), 16000)


@unittest.skipUnless(TestClient, "fastapi and httpx are needed for the web tests")
class VoiceRouteTests(unittest.TestCase):
    def setUp(self):
        from test_web import FakeGeper, answer
        from soma.web.app import create_app
        from soma.web.deps import Settings
        self.app = create_app(Settings(), answer, client_factory=FakeGeper)
        self.voice = mock.Mock()
        self.app.state.voice = self.voice
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8765")

    def test_microphone_is_allowed_for_this_page_only(self):
        response = self.client.get("/")
        self.assertIn("microphone=(self)", response.headers["permissions-policy"])
        self.assertIn("media-src 'self' blob:", response.headers["content-security-policy"])

    def test_listen_and_speak(self):
        self.voice.listen.return_value = {"text": "hello", "language": "en"}
        self.voice.speak.return_value = silence(0.1)
        heard = self.client.post("/api/voice/listen?language=en", content=silence(), headers={"X-SOMA": "1"})
        self.assertEqual(heard.json(), {"text": "hello", "language": "en"})
        spoken = self.client.post("/api/voice/speak", json={"text": "hello"}, headers={"X-SOMA": "1"})
        self.assertEqual(spoken.headers["content-type"], "audio/wav")
        self.assertTrue(spoken.content.startswith(b"RIFF"))

    def test_writes_need_soma_header(self):
        self.assertEqual(self.client.post("/api/voice/listen", content=silence()).status_code, 403)

    def test_bootstrap_reports_hospital_mode(self):
        with mock.patch.dict(os.environ, LOCAL):
            self.assertTrue(self.client.get("/api/bootstrap").json()["app"]["local_only"])


@unittest.skipUnless(TestClient, "fastapi and httpx are needed for the web tests")
class SpeechServerTests(unittest.TestCase):
    def test_stt_server_checks_audio(self):
        from voice_services.stt_server import create_app
        engine = mock.Mock()
        engine.transcribe.return_value = {"text": "hello", "language": "en"}
        client = TestClient(create_app(engine))
        self.assertEqual(client.post("/transcribe", content=b"nope").status_code, 400)
        self.assertEqual(client.post("/transcribe", content=silence()).json()["text"], "hello")

    def test_tts_server_returns_audio(self):
        from voice_services.tts_server import create_app
        engine = mock.Mock()
        engine.synthesize.return_value = silence(0.1)
        client = TestClient(create_app(engine))
        response = client.post("/speak", json={"text": "Hello.", "language": "hi"})
        self.assertEqual(response.headers["content-type"], "audio/wav")
        engine.synthesize.assert_called_once_with("Hello.", "hi")


if __name__ == "__main__":
    unittest.main()
