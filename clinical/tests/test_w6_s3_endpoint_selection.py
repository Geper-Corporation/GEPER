"""
VF-11 (W6, B7): the S3 endpoint is selected EXPLICITLY and an ambient one is refused.

THE FINDING (STORAGE_BACKUP_COMPATIBILITY_VERIFICATION.md, section 3): `S3ObjectStore` said it takes no endpoint override, but boto3
(>= 1.28) reads `AWS_ENDPOINT_URL` / `AWS_ENDPOINT_URL_S3` by itself, so an environment variable alone redirected every artefact write
to any host. WHAT IS NOW TRUE, and what is pinned here:

* the client the store builds ignores every configured endpoint (`ignore_configured_endpoint_urls`);
* `settings_from_environment` REFUSES while an ambient endpoint variable is set, `require_no_endpoint_override` refuses at start-up
  and `/readyz` reports `artifact_store_misconfigured`;
* the only override is the named test-only `CLINICAL_ARTIFACT_S3_TEST_ENDPOINT_URL`, honoured only while the module-level pin
  `TEST_ENDPOINT_OVERRIDE_ENABLED` is True (production default False; no environment variable reads or sets it; only conftest files
  and tests set it), only for a LOOPBACK address, and the recorded store identity then says `s3-emulated:`.

No network is used: this file never talks to any endpoint (client construction does not connect).
"""

import inspect
import pathlib
import re

import pytest

from clinical import artifact_store as astore
from clinical.artifact_store import (
    ArtifactStoreNotConfigured,
    S3ObjectStore,
    cached_settings_from_environment,
    configuration_problem,
    emulator_client,
    require_no_endpoint_override,
    settings_from_environment,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
BASE = {
    "CLINICAL_ARTIFACT_STORE": "s3",
    "CLINICAL_ARTIFACT_S3_BUCKET": "bkt",
    # ap-south-1 because this BASE is handed to a subprocess that really imports `clinical.app`, and the India
    # residency guard refuses a region outside India at start-up. Nothing in this file is about WHICH region:
    # the one test that cares names it on the object itself (`S3ObjectStore(..., region="eu-west-2")`), which
    # the guard never reads.
    "CLINICAL_ARTIFACT_S3_REGION": "ap-south-1",
    "CLINICAL_ARTIFACT_LOCK_MODE": "GOVERNANCE",
    "CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS": "7",
}


class TestTheProductionDefaultIsExplicitAndCannotBeSwitchedByTheEnvironment:
    def test_the_test_pin_is_off_by_default(self):
        # imported fresh from the source text so a conftest pin in this process cannot hide a changed default
        source = (ROOT / "clinical" / "artifact_store.py").read_text(encoding="utf-8")
        assert re.search(r"^TEST_ENDPOINT_OVERRIDE_ENABLED = False$", source, re.M)

    def test_no_environment_variable_reads_or_sets_the_pin(self):
        import ast

        tree = ast.parse((ROOT / "clinical" / "artifact_store.py").read_text(encoding="utf-8"))
        # (1) the pin's name is never used as an environment-variable NAME (a string literal equal to it)
        assert not [
            n for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == "TEST_ENDPOINT_OVERRIDE_ENABLED"
        ]
        # (2) the module assigns it exactly once, to the literal False (every other read is a plain global lookup)
        assigns = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "TEST_ENDPOINT_OVERRIDE_ENABLED" for t in n.targets)
        ]
        assert len(assigns) == 1 and isinstance(assigns[0].value, ast.Constant) and assigns[0].value.value is False

    def test_the_pin_is_set_only_in_conftest_files_and_these_tests(self):
        allowed = {
            "clinical/artifact_store.py",
            "clinical/tests/conftest.py",
            "clinical/tests/test_w6_s3_endpoint_selection.py",
            "clinical/tests/test_w6_s3_policy_and_calls.py",
            "clinical/tests/test_w6_s3_emulated_behaviour.py",
            "clinical/tests/w6_emulated_s3_checks.py",
            "clinical/tests/test_w6_dr_verify.py",
            "geper/api/tests/conftest.py",
        }
        offenders = []
        for path in (
            list(ROOT.glob("clinical/**/*.py")) + list(ROOT.glob("geper/**/*.py")) + list(ROOT.glob("scripts/**/*.py"))
        ):
            rel = path.relative_to(ROOT).as_posix()
            if "/venv" in rel or rel in allowed:
                continue
            if "TEST_ENDPOINT_OVERRIDE_ENABLED" in path.read_text(encoding="utf-8", errors="replace"):
                offenders.append(rel)
        assert not offenders, offenders

    def test_the_store_class_still_has_no_endpoint_or_delete_parameter(self):
        assert "endpoint_url" not in inspect.signature(S3ObjectStore.__init__).parameters
        assert not [n for n in dir(S3ObjectStore) if "delete" in n.lower() or "remove" in n.lower()]


class TestAnAmbientEndpointIsRefusedOrIgnored:
    @pytest.mark.parametrize("name", ["AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"])
    def test_settings_refuse_while_an_ambient_endpoint_variable_is_set(self, name):
        with pytest.raises(ArtifactStoreNotConfigured) as caught:
            settings_from_environment({**BASE, name: "http://evil.example:9"})
        assert name in str(caught.value)

    def test_the_same_configuration_without_it_builds_the_store(self):
        assert settings_from_environment(BASE).store.lock_mode == "GOVERNANCE"

    def test_a_blank_ambient_variable_is_not_an_override(self):
        assert settings_from_environment({**BASE, "AWS_ENDPOINT_URL": "  "}) is not None

    def test_the_cached_path_refuses_too_and_a_later_removal_works(self, monkeypatch):
        for k, v in BASE.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setenv("AWS_ENDPOINT_URL", "http://evil.example:9")
        with pytest.raises(ArtifactStoreNotConfigured):
            cached_settings_from_environment()
        monkeypatch.delenv("AWS_ENDPOINT_URL")
        assert cached_settings_from_environment() is not None

    def test_even_if_one_slips_through_the_client_ignores_it(self, monkeypatch):
        """Defence in depth: build the client the store builds for itself while the variables are set (no network is touched)."""
        monkeypatch.setenv("AWS_ENDPOINT_URL", "http://evil.example:9")
        monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://evil2.example:9")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
        client = S3ObjectStore("bkt", "GOVERNANCE", region="eu-west-2")._s3()
        assert "evil" not in client.meta.endpoint_url
        assert client.meta.endpoint_url.endswith("amazonaws.com")

    def test_startup_refuses_only_when_the_store_is_configured(self):
        require_no_endpoint_override({"AWS_ENDPOINT_URL": "http://x:1"})  # store not configured: nothing to refuse
        with pytest.raises(ArtifactStoreNotConfigured):
            require_no_endpoint_override({**BASE, "AWS_ENDPOINT_URL": "http://x:1"})
        require_no_endpoint_override(BASE)

    def test_configuration_problem_names_it_for_readyz(self):
        assert configuration_problem(BASE) is None
        assert "AWS_ENDPOINT_URL" in (configuration_problem({**BASE, "AWS_ENDPOINT_URL": "http://x:1"}) or "")
        # a stray override is reported even before the store is configured: it would apply the moment it is
        assert "AWS_ENDPOINT_URL_S3" in (configuration_problem({"AWS_ENDPOINT_URL_S3": "http://x:1"}) or "")
        assert configuration_problem({}) is None


class TestTheExplicitTestOnlyOverride:
    URL = "http://127.0.0.1:5999"

    def test_it_is_refused_without_the_pin(self):
        assert (
            astore.TEST_ENDPOINT_OVERRIDE_ENABLED is False
        )  # the conftest pin is opt-in, so here it is the production default
        with pytest.raises(ArtifactStoreNotConfigured):
            settings_from_environment({**BASE, astore.TEST_ENDPOINT_ENV: self.URL})
        assert "test harness" in (configuration_problem({**BASE, astore.TEST_ENDPOINT_ENV: self.URL}) or "")
        assert "test harness" in (configuration_problem({astore.TEST_ENDPOINT_ENV: self.URL}) or "")
        with pytest.raises(ArtifactStoreNotConfigured):
            require_no_endpoint_override({**BASE, astore.TEST_ENDPOINT_ENV: self.URL})

    def test_it_works_under_the_pin_points_at_the_loopback_endpoint_and_marks_the_store(
        self, emulated_s3_endpoint_pin, monkeypatch
    ):
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        settings = settings_from_environment({**BASE, astore.TEST_ENDPOINT_ENV: self.URL})
        assert settings.store.store_id.startswith("s3-emulated:bkt")
        assert settings.store._s3().meta.endpoint_url == self.URL
        assert configuration_problem({**BASE, astore.TEST_ENDPOINT_ENV: self.URL}) is None

    def test_under_the_pin_an_ambient_variable_is_still_refused(self, emulated_s3_endpoint_pin):
        with pytest.raises(ArtifactStoreNotConfigured):
            settings_from_environment(
                {**BASE, astore.TEST_ENDPOINT_ENV: self.URL, "AWS_ENDPOINT_URL": "http://127.0.0.1:1"}
            )

    @pytest.mark.parametrize(
        "url",
        [
            "http://evil.example:9",
            "https://s3.amazonaws.com",
            "http://10.0.0.5:9000",
            "http://127.0.0.1.evil.example",
            "ftp://127.0.0.1",
            "127.0.0.1:9000",
        ],
    )
    def test_a_non_loopback_target_is_refused_even_under_the_pin(self, emulated_s3_endpoint_pin, url):
        with pytest.raises(ArtifactStoreNotConfigured):
            settings_from_environment({**BASE, astore.TEST_ENDPOINT_ENV: url})
        with pytest.raises(ArtifactStoreNotConfigured):
            emulator_client(url)

    def test_the_cache_does_not_hand_an_emulated_store_back_after_the_pin_is_gone(self, monkeypatch):
        import pytest as _pytest

        for k, v in {**BASE, astore.TEST_ENDPOINT_ENV: self.URL}.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        pin = _pytest.MonkeyPatch()
        pin.setattr(astore, "TEST_ENDPOINT_OVERRIDE_ENABLED", True)
        try:
            assert cached_settings_from_environment().store.store_id.startswith("s3-emulated:")
        finally:
            pin.undo()
        with pytest.raises(ArtifactStoreNotConfigured):
            cached_settings_from_environment()


class TestReadyzAndStartup:
    def test_readyz_reports_not_ready_naming_the_variable(self, monkeypatch):
        from fastapi.testclient import TestClient

        from clinical.app import app

        for k, v in BASE.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setenv("AWS_ENDPOINT_URL", "http://evil.example:9")
        monkeypatch.delenv("CLINICAL_READYZ_MINIMAL", raising=False)
        response = TestClient(app).get("/readyz")
        assert response.status_code == 503
        body = response.json()
        assert body["reason"] == "artifact_store_misconfigured" and "AWS_ENDPOINT_URL" in body["detail"]

    def test_importing_the_application_with_an_override_and_a_configured_store_is_refused(self, monkeypatch):
        import subprocess
        import sys

        code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); import clinical.app"
        env = {
            "PATH": "/usr/bin:/bin",
            "PYTHONDONTWRITEBYTECODE": "1",
            **BASE,
            "AWS_ENDPOINT_URL": "http://evil.example:9",
        }
        done = subprocess.run(
            [sys.executable, "-I", "-c", code], cwd="/", env=env, capture_output=True, text=True, timeout=120
        )
        assert done.returncode != 0 and "AWS_ENDPOINT_URL" in done.stderr
        env2 = {k: v for k, v in env.items() if k != "AWS_ENDPOINT_URL"}
        ok = subprocess.run(
            [sys.executable, "-I", "-c", code], cwd="/", env=env2, capture_output=True, text=True, timeout=120
        )
        assert ok.returncode == 0, ok.stderr[-400:]
