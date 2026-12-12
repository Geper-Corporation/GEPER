import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import knowledge_admin  # noqa: E402

ENV = {"SOMA_GEPER_URL": "http://127.0.0.1:8000", "SOMA_GEPER_TOKEN": "t" * 40}
DOC = "12345678-1234-1234-1234-123456789012"


class KnowledgeAdminTest(unittest.TestCase):
    def run_main(self, argv, client):
        out = io.StringIO()
        with mock.patch.dict(os.environ, ENV):
            knowledge_admin.main(argv, client_factory=lambda url, token: client, out=out)
        return out.getvalue()

    def test_list(self):
        client = mock.Mock()
        client.list_documents.return_value = [{"document_id": DOC, "status": "approved", "language": "en", "chunk_count": 3,
                                               "title": "Labelling SOP", "version_label": "v1"}]
        text = self.run_main(["list", "--status", "approved"], client)
        client.list_documents.assert_called_once_with("approved")
        self.assertIn("Labelling SOP", text)

    def test_approve_and_retire(self):
        client = mock.Mock()
        client.approve.return_value = {"document_id": DOC, "status": "approved"}
        client.retire.return_value = {"document_id": DOC, "status": "retired"}
        self.assertIn("approved", self.run_main(["approve", DOC], client))
        self.assertIn("no longer finds it", self.run_main(["retire", DOC], client))

    def test_needs_the_token_in_the_environment(self):
        with mock.patch.dict(os.environ, {"SOMA_GEPER_URL": ENV["SOMA_GEPER_URL"], "SOMA_GEPER_TOKEN": ""}):
            with self.assertRaises(SystemExit):
                knowledge_admin.main(["list"], client_factory=mock.Mock())


if __name__ == "__main__":
    unittest.main()
