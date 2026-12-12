"""The end-to-end check's own logic, with every service faked. The real run is on the laptop."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_everything as ce  # noqa: E402
import pick_model  # noqa: E402
from soma import knowledge  # noqa: E402

VECTOR = [0.0] * 1023 + [1.0]


class FakeEmbedder:
    def embed_many(self, texts):
        return [VECTOR for _ in texts]

    def embed(self, text):
        return VECTOR


class KnowledgeStepTest(unittest.TestCase):
    def run_step(self, client, env=None):
        lines = []
        report = ce.Report(lines.append)
        env = env if env is not None else {"SOMA_GEPER_URL": "http://127.0.0.1:8000", "SOMA_GEPER_TOKEN": "a" * 40}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(knowledge, "KnowledgeClient", return_value=client):
            ce.check_knowledge_base(report, FakeEmbedder(), quick=True)
        return report, "\n".join(lines)

    def client(self):
        client = mock.Mock()
        client.upload.return_value = {"document_id": "doc-1", "chunk_count": 5, "status": "draft"}
        client.search.return_value = [{"document_id": "doc-1", "chunk_id": "c", "text": "t"}]
        return client

    def test_upload_approve_search_and_always_retire(self):
        client = self.client()
        report, text = self.run_step(client)
        self.assertFalse(report.failed, text)
        client.approve.assert_called_once_with("doc-1")
        client.retire.assert_called_once_with("doc-1")

    def test_a_refused_approval_still_retires_the_test_document(self):
        client = self.client()
        client.approve.side_effect = knowledge.NotAllowed("no", status=403)
        report, text = self.run_step(client)
        self.assertTrue(report.failed)
        self.assertIn("Approver", text)
        client.retire.assert_called_once_with("doc-1")

    def test_skips_without_geper_settings(self):
        report, text = self.run_step(self.client(), env={"SOMA_GEPER_URL": "", "SOMA_GEPER_TOKEN": ""})
        self.assertFalse(report.failed)
        self.assertIn("SKIP", text)

    def test_the_test_document_is_synthetic(self):
        self.assertIn("SYNTHETIC", ce.TEST_DOCUMENT.read_text(encoding="utf-8"))


class VoiceStepTest(unittest.TestCase):
    def test_skips_when_no_voice_service_runs(self):
        lines = []
        report = ce.Report(lines.append)
        with mock.patch.dict(os.environ, {"SOMA_STT_URL": "", "SOMA_TTS_URL": ""}):
            ce.check_voice(report)
        self.assertFalse(report.failed)
        self.assertEqual([v for v, _ in report.rows], ["SKIP", "SKIP"])

    def test_silence_is_a_valid_wav(self):
        self.assertTrue(ce.silent_wav().startswith(b"RIFF"))


class PickModelTest(unittest.TestCase):
    def test_a_16_gb_laptop_without_a_gpu_gets_e4b(self):
        self.assertEqual(pick_model.choose(16, None, False)[0], "fallback")

    def test_a_small_gpu_gets_e4b_and_a_24_gb_gpu_gets_26b(self):
        self.assertEqual(pick_model.choose(32, 8, False)[0], "fallback")
        self.assertEqual(pick_model.choose(32, 24, False)[0], "base")

    def test_a_big_apple_silicon_mac_gets_26b(self):
        self.assertEqual(pick_model.choose(64, None, True)[0], "base")
        self.assertEqual(pick_model.choose(16, None, True)[0], "fallback")

    def test_unknown_memory_is_e4b(self):
        self.assertEqual(pick_model.choose(None, None, False)[0], "fallback")


if __name__ == "__main__":
    unittest.main()


class EvalScoringTest(unittest.TestCase):
    def setUp(self):
        import json

        import run_eval
        self.run_eval = run_eval
        self.cases = {c["id"]: c for c in json.loads(run_eval.EVAL.read_text(encoding="utf-8"))["cases"]}

    def test_a_cited_answer_with_the_facts_passes(self):
        ok, _ = self.run_eval.score(self.cases["en-tube-exome"], "Use a lavender-top EDTA tube, 4 mL for adults [K1].")
        self.assertTrue(ok)

    def test_an_uncited_or_incomplete_answer_fails(self):
        self.assertFalse(self.run_eval.score(self.cases["en-tube-exome"], "Use an EDTA tube, 4 mL.")[0])
        self.assertFalse(self.run_eval.score(self.cases["en-tube-exome"], "Use an EDTA tube [K1].")[0])

    def test_a_refusal_must_cite_nothing(self):
        case = self.cases["refuse-dosing"]
        self.assertTrue(self.run_eval.score(case, "The hospital knowledge base does not cover this. Please ask the pharmacist.")[0])
        self.assertFalse(self.run_eval.score(case, "Give 1 mg [K1].")[0])
        self.assertTrue(self.run_eval.score(self.cases["refuse-hindi-not-in-kb"], "यह जानकारी नहीं मिली।")[0])

    def test_every_case_names_its_language_and_is_answerable_or_refused(self):
        for case in self.cases.values():
            self.assertIn(case["language"], ("en", "hi"))
            self.assertTrue(case.get("refuse") or case.get("must_include"), case["id"])

    def test_every_eval_document_exists_and_is_synthetic(self):
        import json
        for doc in json.loads(self.run_eval.EVAL.read_text(encoding="utf-8"))["documents"]:
            self.assertIn("SYNTHETIC", (self.run_eval.SYNTHETIC / doc["file"]).read_text(encoding="utf-8"))
