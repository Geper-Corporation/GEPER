"""The KMS / TLS readiness check, tested with the local test provider and an injected connector: no AWS, no database, no network."""

import base64
import json

import pytest

from clinical import kms, kms_tls_ready

LOCAL = {"CLINICAL_KMS_PROVIDER": "local-test", "CLINICAL_KMS_ALLOW_LOCAL_TEST": "1", "CLINICAL_KMS_LOCAL_TEST_KEY": base64.b64encode(b"k" * 32).decode()}
PW = "Zq9-distinctive-password-7731"


class _Conn:
    def __init__(self, row):
        self._row = row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql):
        row = self._row

        class R:
            def fetchone(self_inner):
                return row

        return R()


def test_nothing_configured_is_not_a_pass():
    report = kms_tls_ready.run({}, connect=False)
    assert report["overall"] == "not_configured" and report["kms"]["status"] == "not_configured" and report["tls"]["status"] == "not_configured"
    assert kms_tls_ready.exit_code(report) == 2


def test_a_working_provider_passes_the_round_trip_and_both_negative_checks():
    report = kms_tls_ready.check_kms(LOCAL)
    assert report["status"] == "ok", report
    assert report["round_trip"] and report["under_current_key"] and report["tamper_refused"] and report["other_purpose_refused"]
    assert len(report["key_reference_fingerprint"]) == 12


def test_the_key_reference_and_any_value_are_never_printed():
    text = json.dumps(kms_tls_ready.run(LOCAL, connect=False))
    provider = kms.provider_from_environment(LOCAL)
    assert provider.current_key_ref() not in text


@pytest.mark.parametrize("env", [{"CLINICAL_KMS_PROVIDER": "no-such-provider"}, {"CLINICAL_KMS_PROVIDER": "aws-kms"}, {"CLINICAL_KMS_PROVIDER": "local-test"}])
def test_a_bad_configuration_is_a_problem_not_a_pass(env):
    report = kms_tls_ready.check_kms(env)
    assert report["status"] == "problem" and report["problems"]


def test_a_provider_whose_encrypt_fails_is_reported_without_the_detail_of_a_secret(monkeypatch):
    class Broken:
        def check(self):
            return kms.ProviderStatus(ok=True)

        def current_key_ref(self):
            return "ref"

        def generate_data_key(self, context):
            raise kms.KmsError("access denied")

        def decrypt_data_key(self, wrapped, context):
            raise kms.KmsError("access denied")

    monkeypatch.setattr(kms, "provider_from_environment", lambda env: Broken())
    report = kms_tls_ready.check_kms({"CLINICAL_KMS_PROVIDER": "x"})
    assert report["status"] == "problem" and any("round trip failed" in p for p in report["problems"])


def test_a_provider_that_fails_to_refuse_a_tampered_value_is_a_problem(monkeypatch):
    real = kms.EnvelopeSecretCipher.decrypt
    monkeypatch.setattr(kms.EnvelopeSecretCipher, "decrypt", lambda self, text: "ok" if text.endswith(("AAAA", "BBBB")) else real(self, text))
    assert kms_tls_ready.check_kms(LOCAL)["status"] == "problem"


class TestTls:
    GOOD = f"postgresql://u:{PW}@db.example.internal:5432/d?sslmode=verify-full"
    WEAK = f"postgresql://u:{PW}@db.example.internal:5432/d"

    def test_a_remote_dsn_without_verify_full_is_a_problem_and_nothing_secret_is_printed(self):
        report = kms_tls_ready.check_tls({"CLINICAL_WEB_DSN": self.WEAK}, connect=False)
        assert report["status"] == "problem" and PW not in json.dumps(report) and "db.example.internal" not in json.dumps(report)

    def test_verify_full_is_acceptable_and_a_file_dsn_is_read(self, tmp_path):
        path = tmp_path / "dsn"
        path.write_text(self.GOOD)
        assert kms_tls_ready.check_tls({"CLINICAL_WEB_DSN_FILE": str(path)}, connect=False)["status"] == "ok"

    def test_loopback_is_exempt_and_the_off_policy_is_reported_as_off_never_as_a_pass(self):
        local = "postgresql://u:x@127.0.0.1:5432/d"
        assert kms_tls_ready.check_tls({"CLINICAL_DSN": local}, connect=False)["status"] == "ok"
        off = kms_tls_ready.check_tls({"CLINICAL_DSN": self.WEAK, "CLINICAL_DB_TLS": "off"}, connect=False)
        assert "NOT required" in off["policy"] and "problem" not in off["dsns"]["CLINICAL_DSN"]

    def test_connect_asks_the_server_and_reports_protocol_and_cipher(self):
        report = kms_tls_ready.check_tls({"CLINICAL_WEB_DSN": self.GOOD}, True, lambda dsn: _Conn((True, "TLSv1.3", "TLS_AES_256_GCM_SHA384")))
        entry = report["dsns"]["CLINICAL_WEB_DSN"]
        assert report["status"] == "ok" and entry["session_encrypted"] is True and entry["protocol"] == "TLSv1.3"

    def test_a_session_the_server_says_is_not_encrypted_is_a_problem(self):
        report = kms_tls_ready.check_tls({"CLINICAL_WEB_DSN": self.GOOD}, True, lambda dsn: _Conn((False, None, None)))
        assert report["status"] == "problem"

    def test_a_connection_failure_is_a_problem_without_the_driver_message(self):
        def boom(dsn):
            raise RuntimeError(f"could not connect using {dsn}")

        report = kms_tls_ready.check_tls({"CLINICAL_WEB_DSN": self.GOOD}, True, boom)
        assert report["status"] == "problem" and PW not in json.dumps(report)

    def test_a_bad_secret_file_is_a_problem(self, tmp_path):
        assert kms_tls_ready.check_tls({"CLINICAL_WEB_DSN_FILE": str(tmp_path / "missing")}, connect=False)["status"] == "problem"


def test_the_command_exits_2_with_nothing_configured_and_prints_no_dsn(capsys):
    assert kms_tls_ready.main([], environ={}) == 2
    assert kms_tls_ready.main(["--json"], environ={"CLINICAL_WEB_DSN": TestTls.WEAK}) == 1
    out = capsys.readouterr().out
    assert PW not in out


def test_the_module_makes_no_aws_call_of_its_own():
    import pathlib

    text = pathlib.Path(kms_tls_ready.__file__).read_text(encoding="utf-8")
    assert "boto3" not in text.split('"""', 2)[2]
