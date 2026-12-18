"""
WHERE THE PATIENT'S DATA IS ALLOWED TO SIT. The ABDM Health Data Management Policy requires health data to be held in
India, and the configuration that decides this is a handful of environment variables that a deploy can get wrong in
silence. This is the start-up refusal that turns such a mistake into a service that does not come up.

It is a check of CONFIGURATION, not of the world: it cannot see where a vendor really stores anything. For the SMS
gateway, which is a URL the operator chooses, it therefore demands a written declaration rather than pretending to
verify. A false declaration is the operator's, and it is recorded.
"""

import pytest

from clinical import data_residency


def _env(**kw):
    return {k: v for k, v in kw.items() if v is not None}


class TestNothingConfigured:
    def test_an_empty_environment_has_nothing_to_refuse(self):
        """Local development and the test harness configure none of this; the guard must not invent a problem."""
        assert data_residency.residency_problem({}) is None
        data_residency.require_india({})  # does not raise


class TestTheRegion:
    @pytest.mark.parametrize("region", ["ap-south-1", "ap-south-2", " AP-South-1 "])
    def test_an_indian_region_is_accepted(self, region):
        assert data_residency.residency_problem(_env(AWS_DEFAULT_REGION=region)) is None

    @pytest.mark.parametrize("name", ["AWS_DEFAULT_REGION", "CLINICAL_ARTIFACT_S3_REGION", "CLINICAL_KMS_REGION"])
    def test_a_region_outside_india_is_refused_and_named(self, name):
        problem = data_residency.residency_problem({name: "us-east-1"})
        assert problem is not None
        assert name in problem, problem
        assert "us-east-1" in problem, problem

    def test_the_refusal_says_what_is_allowed(self):
        problem = data_residency.residency_problem({"AWS_DEFAULT_REGION": "eu-west-1"})
        assert "ap-south-1" in problem, problem

    def test_one_wrong_region_among_right_ones_is_still_refused(self):
        problem = data_residency.residency_problem(
            {"AWS_DEFAULT_REGION": "ap-south-1", "CLINICAL_KMS_REGION": "us-west-2"}
        )
        assert problem is not None and "CLINICAL_KMS_REGION" in problem, problem


class TestTheSmsGateway:
    """
    The gateway is any URL the operator sets, and the patient's own number and their one-time code go to it. Software
    cannot tell where that vendor keeps them, so the guard requires the operator to say so in writing.
    """

    def _gateway(self, **extra):
        return _env(
            CLINICAL_SMS_GATEWAY_URL="https://api.example.in/send",
            CLINICAL_SMS_GATEWAY_USER="u",
            CLINICAL_SMS_GATEWAY_PASSWORD="p",
            **extra,
        )

    def test_a_gateway_with_no_declaration_is_refused(self):
        problem = data_residency.residency_problem(self._gateway())
        assert problem is not None
        assert "CLINICAL_SMS_GATEWAY_DATA_REGION" in problem, problem

    def test_a_gateway_declared_indian_is_accepted(self):
        assert data_residency.residency_problem(self._gateway(CLINICAL_SMS_GATEWAY_DATA_REGION="india")) is None

    def test_a_gateway_declared_elsewhere_is_refused(self):
        problem = data_residency.residency_problem(self._gateway(CLINICAL_SMS_GATEWAY_DATA_REGION="eu"))
        assert problem is not None and "eu" in problem, problem

    def test_no_gateway_needs_no_declaration(self):
        assert data_residency.residency_problem({"CLINICAL_SMS_GATEWAY_DATA_REGION": None} and {}) is None

    def test_the_declaration_is_not_a_verification_and_says_so(self):
        """The wording must not claim the vendor was checked: nobody reading a refusal should believe that."""
        problem = data_residency.residency_problem(self._gateway())
        assert "declare" in problem.lower() or "declaration" in problem.lower(), problem


class TestTheStartUpRefusal:
    def test_it_raises_with_the_reason(self):
        with pytest.raises(data_residency.DataResidencyRefused) as raised:
            data_residency.require_india({"AWS_DEFAULT_REGION": "us-east-1"})
        assert "us-east-1" in str(raised.value)

    def test_a_correct_configuration_starts(self):
        data_residency.require_india(
            {
                "AWS_DEFAULT_REGION": "ap-south-1",
                "CLINICAL_ARTIFACT_S3_REGION": "ap-south-1",
                "CLINICAL_SMS_GATEWAY_URL": "https://api.example.in/send",
                "CLINICAL_SMS_GATEWAY_USER": "u",
                "CLINICAL_SMS_GATEWAY_PASSWORD": "p",
                "CLINICAL_SMS_GATEWAY_DATA_REGION": "india",
            }
        )


class TestTheAppCallsIt:
    def test_app_refuses_at_import_like_its_siblings(self):
        """The guard is worth nothing if nothing calls it: app.py must call it where it calls the other require_*."""
        from pathlib import Path

        # Anchored on this file, not the working directory: the CI shards do not all run pytest from the repo root,
        # and a relative path here passes locally and fails there -- which is exactly how it was found.
        source = (Path(__file__).resolve().parents[2] / "clinical" / "app.py").read_text(encoding="utf-8")
        assert "data_residency" in source, "clinical/app.py does not call the residency guard"
        assert "require_india()" in source, source[-400:]

    def test_the_service_really_refuses_to_come_up_in_the_wrong_country(self):
        """
        The assertion above only proves a line is present. This one proves the SERVICE refuses: a fresh interpreter
        imports the app with a region outside India and must fail, naming the region. Run as a subprocess because an
        already-imported app would never re-run its start-up checks.
        """
        import os
        import subprocess
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        env = dict(os.environ, AWS_DEFAULT_REGION="us-east-1", PYTHONPATH=str(root))
        done = subprocess.run(
            [sys.executable, "-c", "import clinical.app"],
            capture_output=True,
            text=True,
            env=env,
            timeout=300,
            cwd=root,
        )
        assert done.returncode != 0, "the app imported happily with its region outside India"
        assert "us-east-1" in done.stderr, done.stderr[-600:]
        assert "DataResidencyRefused" in done.stderr, done.stderr[-600:]

    def test_the_service_comes_up_in_india(self):
        """The other half: the same import must succeed with an Indian region, or the guard is simply breaking the app."""
        import os
        import subprocess
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        env = dict(os.environ, AWS_DEFAULT_REGION="ap-south-1", PYTHONPATH=str(root))
        done = subprocess.run(
            [sys.executable, "-c", "import clinical.app"],
            capture_output=True,
            text=True,
            env=env,
            timeout=300,
            cwd=root,
        )
        assert done.returncode == 0, done.stderr[-800:]
