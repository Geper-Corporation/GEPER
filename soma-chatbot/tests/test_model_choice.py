"""soma-1 is Gemma 4, named in one place. Synthetic data only; no model, GPU or internet needed.

The model check script is run against the local Ollama stand-in, so these tests verify the script's
logic, not Gemma's behaviour.
"""
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_model  # noqa: E402
from fake_ollama import FakeOllama  # noqa: E402

CHOICE = json.loads((ROOT / "soma" / "model.json").read_text(encoding="utf-8"))


def read(relative):
    return (ROOT / relative).read_text(encoding="utf-8")


class ModelChoiceTests(unittest.TestCase):
    def test_soma_1_is_gemma_4(self):
        self.assertEqual(CHOICE["alias"], "soma-1:latest")
        self.assertEqual(CHOICE["base_model"], "gemma4:26b")
        self.assertEqual(CHOICE["fallback_base_model"], "gemma4:e4b")
        self.assertEqual(CHOICE["licence"], "Apache-2.0")

    def test_hospital_compose_pins_the_chosen_ollama_release(self):
        compose = read("deploy/docker-compose.hospital.yml")
        match = re.search(r"image: ollama/ollama:\$\{OLLAMA_VERSION:-([^}]+)\}", compose)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), CHOICE["ollama_version"])
        self.assertNotEqual(match.group(1), "latest")

    def test_setup_scripts_follow_the_model_file(self):
        for path in ("setup.ps1", "deploy/prepare-model.sh"):
            text = read(path)
            self.assertIn("model.json", text, path)
            self.assertNotIn("gpt-oss", text, path)

    def test_model_file_ships_in_the_web_image(self):
        ignored = [line.strip().rstrip("/") for line in read(".dockerignore").splitlines()]
        self.assertNotIn("soma", ignored)
        self.assertNotIn("scripts", ignored)

    def test_readme_names_gemma_as_the_base_model(self):
        details = read("README.md").split("## Model details", 1)[1]
        self.assertIn("Base model: `gemma4:26b`", details)


class CheckModelTests(unittest.TestCase):
    def setUp(self):
        self.ollama = FakeOllama(models=("soma-1:latest",))
        self.addCleanup(self.ollama.close)
        env = mock.patch.dict(os.environ, {"SOMA_LOCAL_ONLY": ""})
        env.start()
        self.addCleanup(env.stop)
        self.lines = []

    @staticmethod
    def chat(tool=None):
        message = {"role": "assistant", "content": "" if tool else "An answer."}
        if tool:
            message["tool_calls"] = [{"function": {"name": tool, "arguments": {"query": "BRCA1 c.68_69del"}}}]
        return 200, {"message": message, "done": True}

    def run_check(self):
        return check_model.run(self.ollama.url, "soma-1:latest", timeout=10, out=self.lines.append)

    def test_passes_when_the_model_lists_tools_and_chooses_them(self):
        self.ollama.replies = [
            (200, {"capabilities": ["completion", "tools"]}),
            self.chat("search_local_clinvar"),
            self.chat("search_local_clinvar"),
            self.chat(None),
        ]
        self.assertTrue(self.run_check(), self.lines)

    def test_fails_when_ollama_lists_no_tool_support(self):
        self.ollama.replies = [
            (200, {"capabilities": ["completion"]}),
            self.chat("search_local_clinvar"),
            self.chat("search_local_clinvar"),
            self.chat(None),
        ]
        self.assertFalse(self.run_check())
        self.assertTrue(self.lines[0].startswith("FAIL"))

    def test_fails_when_a_hindi_lookup_calls_no_tool(self):
        self.ollama.replies = [
            (200, {"capabilities": ["completion", "tools"]}),
            self.chat("search_local_clinvar"),
            self.chat(None),
            self.chat(None),
        ]
        self.assertFalse(self.run_check())
        self.assertTrue(any(line.startswith("FAIL  Hindi") for line in self.lines), self.lines)

    def test_offers_only_hospital_mode_tools_and_runs_none(self):
        self.ollama.replies = [
            (200, {"capabilities": ["tools"]}),
            self.chat("search_local_clinvar"),
            self.chat("search_local_clinvar"),
            self.chat(None),
        ]
        with mock.patch("requests.get", side_effect=AssertionError("a tool reached the internet")):
            self.run_check()
        offered = {t["function"]["name"] for t in self.ollama.requests[1]["tools"]}
        self.assertNotIn("search_clinvar", offered)
        self.assertNotIn("inspect_geper_repository", offered)
        self.assertIn("search_local_clinvar", offered)
        self.assertEqual(self.ollama.requests[0], {"model": "soma-1:latest"})


if __name__ == "__main__":
    unittest.main()
