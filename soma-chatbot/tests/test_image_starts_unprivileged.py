"""QA round 1: the hospital image runs SOMA as an unprivileged user in a root-owned folder, so importing SOMA must not write there."""

import importlib
import os
import pathlib
import sys
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


class ImportWritesNothing(unittest.TestCase):
    def test_soma_agent_imports_when_the_app_folder_is_read_only(self):
        def refuse(self, *args, **kwargs):
            raise PermissionError(13, "Permission denied", str(self))

        for name in ("soma_agent", "github_inspector_v2"):
            sys.modules.pop(name, None)
        with mock.patch.dict(os.environ, {"SOMA_LOCAL_ONLY": "1"}), mock.patch.object(pathlib.Path, "mkdir", refuse):
            importlib.import_module("soma_agent")  # raised PermissionError before the fix

    def test_an_unwritable_cache_does_not_fail_a_request(self):
        import github_inspector_v2 as gi

        response = mock.Mock(status_code=200)
        response.json.return_value = {"ok": True}
        response.raise_for_status.return_value = None

        def refuse(self, *args, **kwargs):
            raise PermissionError(13, "Permission denied", str(self))

        with mock.patch.object(gi.requests, "get", return_value=response), mock.patch.object(pathlib.Path, "mkdir", refuse):
            self.assertEqual(gi.github_request("repos/x/y", force_refresh=True), {"ok": True})


class DockerfileGivesTheRuntimeUserItsFolders(unittest.TestCase):
    def test_writable_folders_are_made_before_the_user_switch(self):
        lines = (HERE / "Dockerfile").read_text(encoding="utf-8").splitlines()
        user_at = next(i for i, line in enumerate(lines) if line.startswith("USER "))
        prepared = "\n".join(lines[:user_at])
        for folder in ("/srv/.soma", "/srv/reports", "/srv/.soma_github_cache", "/srv/data"):
            self.assertIn("chown 10001", prepared)
            self.assertIn(folder, prepared)

    def test_the_default_memory_database_folder_is_prepared(self):
        """QA round 2: without /srv/data the memory database quietly falls back to memory and every conversation is lost on
        restart. The default path must sit in a folder the Dockerfile hands to the runtime user."""
        import soma_agent

        lines = (HERE / "Dockerfile").read_text(encoding="utf-8").splitlines()
        user_at = next(i for i, line in enumerate(lines) if line.startswith("USER "))
        prepared = "\n".join(lines[:user_at])
        relative = soma_agent.MEMORY_DB.parent.relative_to(soma_agent.BASE_DIR)
        self.assertIn(f"/srv/{relative.as_posix()}", prepared)


if __name__ == "__main__":
    unittest.main()
