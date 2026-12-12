"""QA audit BE-002: the provider-independent key-management interface, the envelope cipher on it, and AWS KMS as the first provider.

No network and no AWS account: the AWS provider is exercised through botocore's `Stubber` (the REQUESTS it would send are asserted; no request is sent), and the
envelope path through a local test provider and a hand-written third provider, which is the proof that nothing in the cipher names a cloud."""

import base64
from pathlib import Path

import pytest
from botocore.stub import Stubber

from clinical import kms
from clinical.data_access import FernetSecretCipher
from clinical.kms import (
    AwsKmsProvider,
    DataKey,
    EnvelopeSecretCipher,
    KmsConfigurationError,
    KmsError,
    LocalTestProvider,
    ProviderStatus,
    describe_ciphertext,
)

SAMPLE_VALUE = "a stored value used by the test"
ARN = "arn:aws:kms:ap-south-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"


class _ThirdProvider:
    """A provider that is neither AWS nor the local one: wraps with XOR against a fixed pad. Only the CONTRACT matters here."""

    name = "third"

    def __init__(self):
        self.unwraps = 0

    def generate_data_key(self, context):
        import secrets

        key = secrets.token_bytes(32)
        return DataKey(plaintext=key, wrapped=bytes(a ^ 0x5A for a in key) + repr(sorted(context.items())).encode(), key_ref="third/v1")

    def decrypt_data_key(self, wrapped, context):
        self.unwraps += 1
        if wrapped[32:] != repr(sorted(context.items())).encode():
            raise KmsError("the key service refused or could not unwrap a data key (ContextMismatch)")
        return bytes(a ^ 0x5A for a in wrapped[:32])

    def current_key_ref(self):
        return "third/v1"

    def check(self):
        return ProviderStatus(ok=True)


@pytest.fixture(params=["local-test", "third"])
def provider(request):
    return LocalTestProvider() if request.param == "local-test" else _ThirdProvider()


class TestTheEnvelopeCipherOnAnyProvider:
    def test_round_trip_and_the_value_is_not_in_the_ciphertext(self, provider):
        cipher = EnvelopeSecretCipher(provider, "totp-secret")
        sealed = cipher.encrypt(SAMPLE_VALUE)
        assert SAMPLE_VALUE not in sealed and sealed.startswith("kms1.")
        assert cipher.decrypt(sealed) == SAMPLE_VALUE

    def test_two_encryptions_of_the_same_value_differ_and_each_has_its_own_data_key(self, provider):
        cipher = EnvelopeSecretCipher(provider, "totp-secret")
        a, b = cipher.encrypt(SAMPLE_VALUE), cipher.encrypt(SAMPLE_VALUE)
        assert a != b
        assert a.split(".")[3] != b.split(".")[3]  # a different wrapped data key

    def test_the_ciphertext_names_its_provider_and_key_without_decrypting(self, provider):
        info = describe_ciphertext(EnvelopeSecretCipher(provider, "totp-secret").encrypt(SAMPLE_VALUE))
        assert info == {"scheme": "kms1", "provider": provider.name, "key_ref": provider.current_key_ref()}

    def test_a_value_encrypted_for_one_purpose_is_not_opened_for_another(self, provider):
        sealed = EnvelopeSecretCipher(provider, "totp-secret").encrypt(SAMPLE_VALUE)
        with pytest.raises(KmsError):
            EnvelopeSecretCipher(provider, "something-else").decrypt(sealed)

    @pytest.mark.parametrize("part", [3, 4, 5])
    def test_a_tampered_value_is_refused_and_the_error_carries_nothing_of_it(self, provider, part):
        cipher = EnvelopeSecretCipher(provider, "totp-secret")
        pieces = cipher.encrypt(SAMPLE_VALUE).split(".")
        raw = bytearray(kms._unb64(pieces[part]))
        raw[-1] ^= 1
        pieces[part] = kms._b64(bytes(raw))
        with pytest.raises(KmsError) as caught:
            cipher.decrypt(".".join(pieces))
        assert SAMPLE_VALUE not in str(caught.value) and pieces[part] not in str(caught.value)

    @pytest.mark.parametrize("bad", ["kms1.only.three", "kms1....", "kms1.a.b.c.d.!!!", ""])
    def test_a_malformed_value_is_a_kms_error_not_a_library_error(self, provider, bad):
        with pytest.raises(KmsError):
            EnvelopeSecretCipher(provider, "totp-secret").decrypt(bad)

    def test_non_text_is_refused(self, provider):
        with pytest.raises(KmsError):
            EnvelopeSecretCipher(provider, "totp-secret").decrypt(b"bytes")  # type: ignore[arg-type]

    def test_a_purpose_is_required(self, provider):
        with pytest.raises(KmsConfigurationError):
            EnvelopeSecretCipher(provider, "  ")


class TestLegacyValuesStillOpen:
    KEY = base64.urlsafe_b64encode(bytes(range(32))).decode()

    def test_a_fernet_value_written_before_kms_is_decrypted_and_new_values_are_envelopes(self):
        legacy = FernetSecretCipher([self.KEY])
        old = legacy.encrypt(SAMPLE_VALUE)
        cipher = EnvelopeSecretCipher(LocalTestProvider(), "totp-secret", legacy=legacy)
        assert cipher.decrypt(old) == SAMPLE_VALUE
        assert describe_ciphertext(old) is None and describe_ciphertext(cipher.encrypt(SAMPLE_VALUE)) is not None

    def test_without_a_legacy_cipher_a_fernet_value_is_refused_not_misread(self):
        old = FernetSecretCipher([self.KEY]).encrypt(SAMPLE_VALUE)
        with pytest.raises(KmsError):
            EnvelopeSecretCipher(LocalTestProvider(), "totp-secret").decrypt(old)


class TestTheUnwrappedKeyCache:
    def test_a_repeated_decrypt_unwraps_once_within_the_ttl_and_again_after_it(self):
        now = [1000.0]
        provider = _ThirdProvider()
        cipher = EnvelopeSecretCipher(provider, "totp-secret", data_key_cache_seconds=60, clock=lambda: now[0])
        sealed = cipher.encrypt(SAMPLE_VALUE)
        for _ in range(3):
            assert cipher.decrypt(sealed) == SAMPLE_VALUE
        assert provider.unwraps == 1
        now[0] += 61
        assert cipher.decrypt(sealed) == SAMPLE_VALUE
        assert provider.unwraps == 2

    def test_a_zero_ttl_turns_the_cache_off(self):
        provider = _ThirdProvider()
        cipher = EnvelopeSecretCipher(provider, "totp-secret", data_key_cache_seconds=0)
        sealed = cipher.encrypt(SAMPLE_VALUE)
        cipher.decrypt(sealed), cipher.decrypt(sealed)
        assert provider.unwraps == 2

    def test_the_cache_is_bounded(self):
        provider = _ThirdProvider()
        cipher = EnvelopeSecretCipher(provider, "totp-secret", data_key_cache_seconds=600)
        for _ in range(kms._DATA_KEY_CACHE_ENTRIES + 20):
            cipher.decrypt(cipher.encrypt(SAMPLE_VALUE))
        assert len(cipher._cache) <= kms._DATA_KEY_CACHE_ENTRIES


def _stubbed(monkeypatch):
    import boto3

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    client = boto3.client("kms", region_name="ap-south-1")
    return client, Stubber(client)


class TestAwsKms:
    def test_constructing_it_contacts_nothing_and_needs_no_credentials(self, monkeypatch):
        import boto3

        monkeypatch.setattr(boto3, "client", lambda *a, **k: pytest.fail("a client was created at construction"))
        AwsKmsProvider(ARN, region="ap-south-1")

    def test_a_key_id_is_required(self):
        with pytest.raises(KmsConfigurationError):
            AwsKmsProvider("  ")

    def test_generate_data_key_sends_the_configured_key_a_256_bit_spec_and_the_context(self, monkeypatch):
        client, stub = _stubbed(monkeypatch)
        stub.add_response(
            "generate_data_key",
            {"Plaintext": b"k" * 32, "CiphertextBlob": b"wrapped", "KeyId": ARN},
            {"KeyId": ARN, "KeySpec": "AES_256", "EncryptionContext": {"purpose": "totp-secret", "scheme": "kms1"}},
        )
        with stub:
            data_key = AwsKmsProvider(ARN, client=client).generate_data_key({"purpose": "totp-secret", "scheme": "kms1"})
        assert data_key.plaintext == b"k" * 32 and data_key.wrapped == b"wrapped" and data_key.key_ref == ARN
        assert "kkkk" not in repr(data_key)  # the plaintext key is never printed

    def test_decrypt_pins_the_configured_key_and_the_context(self, monkeypatch):
        client, stub = _stubbed(monkeypatch)
        stub.add_response(
            "decrypt",
            {"Plaintext": b"k" * 32, "KeyId": ARN},
            {"CiphertextBlob": b"wrapped", "KeyId": ARN, "EncryptionContext": {"purpose": "p"}},
        )
        with stub:
            assert AwsKmsProvider(ARN, client=client).decrypt_data_key(b"wrapped", {"purpose": "p"}) == b"k" * 32

    def test_a_service_error_becomes_a_kms_error_that_carries_the_code_and_never_the_message(self, monkeypatch):
        client, stub = _stubbed(monkeypatch)
        stub.add_client_error("decrypt", service_error_code="AccessDeniedException", service_message="SAMPLE_VALUE-ARN-DETAIL-1234")
        with stub, pytest.raises(KmsError) as caught:
            AwsKmsProvider(ARN, client=client).decrypt_data_key(b"w", {"purpose": "p"})
        assert "AccessDeniedException" in str(caught.value) and "SAMPLE_VALUE-ARN-DETAIL-1234" not in str(caught.value)

    def test_the_envelope_cipher_round_trips_through_the_aws_provider(self, monkeypatch):
        client, stub = _stubbed(monkeypatch)
        context = {"purpose": "totp-secret", "scheme": "kms1"}
        stub.add_response(
            "generate_data_key", {"Plaintext": b"z" * 32, "CiphertextBlob": b"W", "KeyId": ARN},
            {"KeyId": ARN, "KeySpec": "AES_256", "EncryptionContext": context},
        )  # fmt: skip
        stub.add_response("decrypt", {"Plaintext": b"z" * 32, "KeyId": ARN}, {"CiphertextBlob": b"W", "KeyId": ARN, "EncryptionContext": context})
        with stub:
            cipher = EnvelopeSecretCipher(AwsKmsProvider(ARN, client=client), "totp-secret", data_key_cache_seconds=0)
            sealed = cipher.encrypt(SAMPLE_VALUE)
            assert describe_ciphertext(sealed) == {"scheme": "kms1", "provider": "aws-kms", "key_ref": ARN}
            assert cipher.decrypt(sealed) == SAMPLE_VALUE
        stub.assert_no_pending_responses()

    def _described(self, state="Enabled", usage="ENCRYPT_DECRYPT", spec="SYMMETRIC_DEFAULT"):
        return {"KeyMetadata": {"KeyId": "1234abcd-12ab-34cd-56ef-1234567890ab", "Arn": ARN, "KeyState": state, "KeyUsage": usage, "KeySpec": spec, "KeyManager": "CUSTOMER"}}

    def test_check_passes_an_enabled_symmetric_key_and_warns_when_rotation_is_off(self, monkeypatch):
        client, stub = _stubbed(monkeypatch)
        stub.add_response("describe_key", self._described(), {"KeyId": ARN})
        stub.add_response("get_key_rotation_status", {"KeyRotationEnabled": False}, {"KeyId": ARN})
        with stub:
            status = AwsKmsProvider(ARN, client=client).check()
        assert status.ok and status.problems == ()
        assert any("rotation" in w for w in status.warnings) and status.details["rotation_enabled"] is False

    def test_check_has_no_warning_when_rotation_is_on(self, monkeypatch):
        client, stub = _stubbed(monkeypatch)
        stub.add_response("describe_key", self._described(), {"KeyId": ARN})
        stub.add_response("get_key_rotation_status", {"KeyRotationEnabled": True}, {"KeyId": ARN})
        with stub:
            assert AwsKmsProvider(ARN, client=client).check().warnings == ()

    @pytest.mark.parametrize(
        "meta,needle",
        [({"state": "Disabled"}, "not enabled"), ({"state": "PendingDeletion"}, "not enabled"), ({"usage": "SIGN_VERIFY"}, "encrypt/decrypt"), ({"spec": "RSA_2048"}, "symmetric")],
    )
    def test_check_fails_a_key_that_cannot_serve(self, monkeypatch, meta, needle):
        client, stub = _stubbed(monkeypatch)
        stub.add_response("describe_key", self._described(**meta), {"KeyId": ARN})
        stub.add_response("get_key_rotation_status", {"KeyRotationEnabled": True}, {"KeyId": ARN})
        with stub:
            status = AwsKmsProvider(ARN, client=client).check()
        assert not status.ok and any(needle in p for p in status.problems)

    def test_check_does_not_raise_for_an_unreachable_or_forbidden_key(self, monkeypatch):
        client, stub = _stubbed(monkeypatch)
        stub.add_client_error("describe_key", service_error_code="AccessDeniedException", service_message="DETAIL")
        with stub:
            status = AwsKmsProvider(ARN, client=client).check()
        assert not status.ok and "AccessDeniedException" in status.problems[0] and "DETAIL" not in status.problems[0]

    def test_the_current_key_ref_is_the_arn_without_creating_a_data_key(self, monkeypatch):
        client, stub = _stubbed(monkeypatch)
        stub.add_response("describe_key", self._described(), {"KeyId": ARN})
        with stub:
            assert AwsKmsProvider(ARN, client=client).current_key_ref() == ARN


class TestSelectionByConfiguration:
    def test_unset_or_blank_means_the_feature_is_off(self):
        assert kms.provider_from_environment({}) is None
        assert kms.provider_from_environment({kms.PROVIDER_ENV: "  "}) is None

    def test_an_unknown_provider_is_a_refusal_listing_the_known_names(self):
        with pytest.raises(KmsConfigurationError, match="aws-kms"):
            kms.provider_from_environment({kms.PROVIDER_ENV: "mystery"})

    def test_aws_needs_a_key_id_and_takes_an_optional_region(self):
        with pytest.raises(KmsConfigurationError, match=kms.AWS_KEY_ID_ENV):
            kms.provider_from_environment({kms.PROVIDER_ENV: "aws-kms"})
        chosen = kms.provider_from_environment({kms.PROVIDER_ENV: "AWS-KMS", kms.AWS_KEY_ID_ENV: ARN, kms.AWS_REGION_ENV: "ap-south-1"})
        assert isinstance(chosen, AwsKmsProvider)

    def test_the_local_test_provider_refuses_unless_it_is_explicitly_allowed(self):
        with pytest.raises(KmsConfigurationError, match=kms.LOCAL_TEST_ALLOW_ENV):
            kms.provider_from_environment({kms.PROVIDER_ENV: "local-test"})
        assert isinstance(kms.provider_from_environment({kms.PROVIDER_ENV: "local-test", kms.LOCAL_TEST_ALLOW_ENV: "1"}), LocalTestProvider)

    def test_another_provider_is_one_registration(self, monkeypatch):
        monkeypatch.setitem(kms._REGISTRY, "third", lambda environ: _ThirdProvider())
        chosen = kms.provider_from_environment({kms.PROVIDER_ENV: "third"})
        assert EnvelopeSecretCipher(chosen, "totp-secret").decrypt(EnvelopeSecretCipher(chosen, "totp-secret").encrypt(SAMPLE_VALUE)) == SAMPLE_VALUE

    def test_the_cache_ttl_variable_is_validated(self):
        assert kms.data_key_cache_seconds_from_environment({}) == 300.0
        assert kms.data_key_cache_seconds_from_environment({kms.DATA_KEY_CACHE_SECONDS_ENV: "0"}) == 0.0
        for bad in ("x", "-1", "3601", "1.5"):
            with pytest.raises(KmsConfigurationError, match=kms.DATA_KEY_CACHE_SECONDS_ENV):
                kms.data_key_cache_seconds_from_environment({kms.DATA_KEY_CACHE_SECONDS_ENV: bad})


class TestReadiness:
    def test_off_is_ready(self):
        assert kms.readiness_problems({}) == ()

    def test_a_usable_provider_is_ready_and_warnings_are_not_problems(self):
        assert kms.readiness_problems({kms.PROVIDER_ENV: "local-test", kms.LOCAL_TEST_ALLOW_ENV: "1"}) == ()

    def test_a_misconfigured_provider_is_a_named_problem_not_a_pass(self):
        problems = kms.readiness_problems({kms.PROVIDER_ENV: "mystery"})
        assert problems and "mystery" in problems[0]

    def test_an_unusable_key_is_a_problem(self, monkeypatch):
        class Broken(_ThirdProvider):
            def check(self):
                return ProviderStatus(ok=False, problems=("the key is not enabled (state Disabled)",))

        monkeypatch.setitem(kms._REGISTRY, "broken", lambda environ: Broken())
        assert kms.readiness_problems({kms.PROVIDER_ENV: "broken"}) == ("key management: the key is not enabled (state Disabled)",)


def test_the_module_imports_without_boto3():
    import subprocess
    import sys

    code = "import sys; sys.modules['boto3']=None; import clinical.kms as k; k.EnvelopeSecretCipher(k.LocalTestProvider(), 'p').encrypt('x')"
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=root)
    assert result.returncode == 0, result.stderr[-500:]


def test_a_legacy_value_that_cannot_be_opened_raises_only_kms_error():
    from cryptography.fernet import Fernet

    legacy = FernetSecretCipher([Fernet.generate_key().decode()])
    cipher = EnvelopeSecretCipher(LocalTestProvider(), "totp-secret", legacy=legacy)
    with pytest.raises(KmsError) as excinfo:
        cipher.decrypt("not-a-valid-ciphertext")
    assert "not-a-valid-ciphertext" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None
