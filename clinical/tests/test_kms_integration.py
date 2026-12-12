"""QA audit BE-002: how the key-management provider plugs into the existing secret cipher and into `/readyz`, and that with it OFF nothing changes.

The shares are the production custody design (marker `key_custody_production`: the legacy single-key pin is off). No database, no network, no AWS."""

import pytest

from clinical import kms, key_custody
from clinical.data_access import ConfigurationError, FernetSecretCipher, default_secret_cipher
from clinical.kms import EnvelopeSecretCipher, describe_ciphertext

pytestmark = pytest.mark.key_custody_production

ENV_ON = {kms.PROVIDER_ENV: "local-test", kms.LOCAL_TEST_ALLOW_ENV: "1"}
SAMPLE_VALUE = "a stored value used by the test"


def _clean(monkeypatch):
    for name in (
        kms.PROVIDER_ENV, kms.AWS_KEY_ID_ENV, kms.AWS_REGION_ENV, kms.LOCAL_TEST_ALLOW_ENV, kms.LOCAL_TEST_KEY_ENV, kms.DATA_KEY_CACHE_SECONDS_ENV,
        key_custody.SHARE_A_FILE_ENV, key_custody.SHARE_B_FILE_ENV, "CLINICAL_TOTP_SECRET_KEYS", "CLINICAL_TOTP_SECRET_KEYS_FILE",
    ):  # fmt: skip
        monkeypatch.delenv(name, raising=False)


def _shares(tmp_path, monkeypatch):
    keys = key_custody.generate_key_list()
    a, b = key_custody.split(keys)
    (tmp_path / "a").write_text(a)
    (tmp_path / "b").write_text(b)
    monkeypatch.setenv(key_custody.SHARE_A_FILE_ENV, str(tmp_path / "a"))
    monkeypatch.setenv(key_custody.SHARE_B_FILE_ENV, str(tmp_path / "b"))
    return keys


def _on(monkeypatch):
    for name, value in ENV_ON.items():
        monkeypatch.setenv(name, value)


class TestTheCipherSelection:
    def test_with_kms_off_the_cipher_is_exactly_what_it_was(self, monkeypatch, tmp_path):
        _clean(monkeypatch)
        assert default_secret_cipher() is None  # nothing configured: unchanged
        _shares(tmp_path, monkeypatch)
        assert isinstance(default_secret_cipher(), FernetSecretCipher)  # the two shares: unchanged

    def test_with_kms_on_and_no_shares_new_values_are_envelopes(self, monkeypatch):
        _clean(monkeypatch)
        _on(monkeypatch)
        cipher = default_secret_cipher()
        assert isinstance(cipher, EnvelopeSecretCipher)
        sealed = cipher.encrypt(SAMPLE_VALUE)
        assert describe_ciphertext(sealed)["provider"] == "local-test" and cipher.decrypt(sealed) == SAMPLE_VALUE

    def test_with_kms_on_and_shares_present_old_fernet_values_still_open_and_new_ones_are_envelopes(self, monkeypatch, tmp_path):
        _clean(monkeypatch)
        keys = _shares(tmp_path, monkeypatch)
        old = FernetSecretCipher(keys.split(",")).encrypt(SAMPLE_VALUE)  # written before KMS was turned on
        _on(monkeypatch)
        cipher = default_secret_cipher()
        assert cipher.decrypt(old) == SAMPLE_VALUE
        assert describe_ciphertext(cipher.encrypt(SAMPLE_VALUE)) is not None

    def test_a_malformed_provider_configuration_refuses_it_is_never_no_key(self, monkeypatch):
        _clean(monkeypatch)
        monkeypatch.setenv(kms.PROVIDER_ENV, "mystery")
        with pytest.raises(ConfigurationError, match="mystery"):
            default_secret_cipher()
        monkeypatch.setenv(kms.PROVIDER_ENV, "aws-kms")  # no key id
        with pytest.raises(ConfigurationError, match=kms.AWS_KEY_ID_ENV):
            default_secret_cipher()

    def test_the_old_single_key_form_is_still_refused_beside_kms(self, monkeypatch):
        _clean(monkeypatch)
        _on(monkeypatch)
        monkeypatch.setenv("CLINICAL_TOTP_SECRET_KEYS", key_custody.generate_key_list())
        with pytest.raises(ConfigurationError):
            default_secret_cipher()


class TestReadiness:
    def test_kms_off_still_requires_the_two_shares(self, monkeypatch):
        _clean(monkeypatch)
        reason, detail = kms.key_readiness_problem()
        assert reason == "totp_key_custody_misconfigured" and detail

    def test_kms_off_and_valid_shares_is_ready(self, monkeypatch, tmp_path):
        _clean(monkeypatch)
        _shares(tmp_path, monkeypatch)
        assert kms.key_readiness_problem() is None

    def test_kms_on_makes_the_shares_optional(self, monkeypatch):
        _clean(monkeypatch)
        _on(monkeypatch)
        assert kms.key_readiness_problem() is None

    def test_kms_on_with_one_share_only_is_still_a_problem(self, monkeypatch, tmp_path):
        _clean(monkeypatch)
        _on(monkeypatch)
        (tmp_path / "a").write_text("x")
        monkeypatch.setenv(key_custody.SHARE_A_FILE_ENV, str(tmp_path / "a"))
        reason, _ = kms.key_readiness_problem()
        assert reason == "totp_key_custody_misconfigured"

    def test_kms_on_with_an_unusable_provider_is_not_ready_and_names_kms(self, monkeypatch):
        _clean(monkeypatch)
        monkeypatch.setenv(kms.PROVIDER_ENV, "mystery")
        reason, detail = kms.key_readiness_problem()
        assert reason == "kms_misconfigured" and "mystery" in detail


class TestStartUp:
    def test_unset_is_valid_and_a_malformed_value_refuses_to_start(self, monkeypatch):
        _clean(monkeypatch)
        kms.require_valid_configuration()
        monkeypatch.setenv(kms.PROVIDER_ENV, "mystery")
        with pytest.raises(SystemExit, match="refusing to start"):
            kms.require_valid_configuration()
        monkeypatch.setenv(kms.PROVIDER_ENV, "local-test")  # not allowed without the explicit flag
        with pytest.raises(SystemExit, match="refusing to start"):
            kms.require_valid_configuration()
        _on(monkeypatch)
        kms.require_valid_configuration()

    def test_a_bad_cache_ttl_refuses_to_start(self, monkeypatch):
        _clean(monkeypatch)
        monkeypatch.setenv(kms.DATA_KEY_CACHE_SECONDS_ENV, "forever")
        with pytest.raises(SystemExit):
            kms.require_valid_configuration()
