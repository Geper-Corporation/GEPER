"""Soma's bundled prototype voice: used when SOMA_TTS_VOICE_SAMPLE is unset, overridden when it is set."""
import os
import unittest
import wave
from unittest import mock

from voice_services import tts_server


class DefaultVoiceTests(unittest.TestCase):
    def test_the_bundled_voice_is_a_short_mono_wav(self):
        self.assertTrue(os.path.isfile(tts_server.DEFAULT_VOICE_SAMPLE))
        with wave.open(tts_server.DEFAULT_VOICE_SAMPLE) as w:
            self.assertEqual(w.getnchannels(), 1)
            seconds = w.getnframes() / w.getframerate()
        self.assertTrue(5 <= seconds <= 30, seconds)

    def test_unset_setting_uses_the_bundled_voice(self):
        with mock.patch.dict(os.environ, {"SOMA_TTS_VOICE_SAMPLE": ""}):
            self.assertEqual(tts_server.voice_sample_path(), tts_server.DEFAULT_VOICE_SAMPLE)

    def test_the_setting_still_overrides_it(self):
        with mock.patch.dict(os.environ, {"SOMA_TTS_VOICE_SAMPLE": "/voice/sample.wav"}):
            self.assertEqual(tts_server.voice_sample_path(), "/voice/sample.wav")

    def test_the_hospital_compose_file_leaves_the_default_in_place(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "deploy", "docker-compose.hospital.yml"), encoding="utf-8") as f:
            self.assertIn("SOMA_TTS_VOICE_SAMPLE: ${SOMA_TTS_VOICE_SAMPLE:-}", f.read())


if __name__ == "__main__":
    unittest.main()
