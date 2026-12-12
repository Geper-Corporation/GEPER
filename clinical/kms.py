"""
clinical/kms.py
───────────────
QA audit BE-002: a PROVIDER-INDEPENDENT key-management interface, an envelope-encryption cipher built on it, and AWS KMS as the first provider.

WHAT THIS IS
  * `KeyManagementProvider` is the whole contract a key service has to meet here: hand out a fresh data key together with its wrapped (encrypted) form, unwrap
    a wrapped key, and report whether it is usable. Nothing in this module, or in the cipher, names a cloud. A second provider (another cloud's KMS, a
    hospital HSM) is one class and one `register_provider` call.
  * `EnvelopeSecretCipher` implements the existing `SecretCipher` protocol (`encrypt(str) -> str`, `decrypt(str) -> str`) with a fresh AES-256-GCM data key per
    value, the data key wrapped by the provider. The ciphertext is SELF-DESCRIBING: it carries the provider name and the key reference used (for AWS, the key
    ARN), so a re-encryption job can find every value that is not under the current key (`describe_ciphertext`). The additional authenticated data binds the
    ciphertext to its purpose, so a value encrypted for one purpose cannot be decrypted as another.
  * `AwsKmsProvider` is the first provider. It never reads or stores credentials: boto3's default credential chain is used (an instance or task role in a
    deployment). Constructing it contacts nothing; the first call does.

WHAT THIS IS NOT
  * It is NOT enabled by default. With `CLINICAL_KMS_PROVIDER` unset nothing here runs and the existing two-custodian Fernet design is untouched.
  * It does not create keys, key policies, grants, aliases or IAM roles, and it assumes no AWS account. Who may call `kms:Decrypt` (separate administrator, user
    and auditor roles), whether automatic rotation is on, and the key's region are the operator's configuration. `check()` reports what it can see; it does not
    change anything. Whether the configured key policy is adequate is for the key's owners and security review, not for this code.
  * It does not decide WHICH data is encrypted at the application layer (that scope is a pending decision); it is the mechanism any such data would use.

SECRETS HANDLING
  Plaintext data keys exist only in this process's memory, for the duration of one operation plus a bounded, short-lived cache of unwrapped keys (decrypt only).
  Error messages name the kind of failure and never contain key material, ciphertext, a plaintext or a provider's raw message.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SCHEME = "kms1"
PROVIDER_ENV = "CLINICAL_KMS_PROVIDER"
AWS_KEY_ID_ENV = "CLINICAL_KMS_KEY_ID"
AWS_REGION_ENV = "CLINICAL_KMS_REGION"
DATA_KEY_CACHE_SECONDS_ENV = "CLINICAL_KMS_DATA_KEY_CACHE_SECONDS"
LOCAL_TEST_ALLOW_ENV = "CLINICAL_KMS_ALLOW_LOCAL_TEST"
LOCAL_TEST_KEY_ENV = "CLINICAL_KMS_LOCAL_TEST_KEY"

DEFAULT_DATA_KEY_CACHE_SECONDS = 300  # an engineering default (how long an unwrapped data key may be reused for decryption); 0 turns the cache off
_MAX_DATA_KEY_CACHE_SECONDS = 3600
_DATA_KEY_CACHE_ENTRIES = 256
_KEY_BYTES = 32  # AES-256


class KmsError(Exception):
    """A key-management failure. The message is a fixed description of the KIND of failure; it never carries key material, a ciphertext or a provider message."""


class KmsConfigurationError(KmsError):
    """The key-management configuration is missing, malformed or names an unknown provider. Raised at start-up (fail closed), never as 'no encryption'."""


@dataclass(frozen=True)
class DataKey:
    plaintext: bytes = field(repr=False)  # never printed
    wrapped: bytes
    key_ref: str  # the provider's identifier of the key that wrapped it (for AWS, the key ARN); recorded in the ciphertext so rotation can be audited


@dataclass(frozen=True)
class ProviderStatus:
    """What `check()` could see. `ok` is False only for a condition that stops encryption or decryption; `warnings` are things the operator should look at."""

    ok: bool
    problems: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)


class KeyManagementProvider(Protocol):
    """The contract. A provider is stateless apart from its client; every method is safe to call from several threads."""

    name: str

    def generate_data_key(self, context: Mapping[str, str]) -> DataKey:
        """A fresh 256-bit data key and its wrapped form. `context` is bound to the wrapping (the provider must refuse to unwrap under a different one)."""
        ...

    def decrypt_data_key(self, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        """The data key a `generate_data_key` call produced, under the same `context`; KmsError otherwise."""
        ...

    def current_key_ref(self) -> str:
        """The key reference a NEW data key would be wrapped under (what `DataKey.key_ref` will say), without creating a data key."""
        ...

    def check(self) -> ProviderStatus:
        """Is the key usable? Never raises for an unreachable or disabled key: that is `ok=False` with a problem named."""
        ...


# ── the envelope cipher ─────────────────────────────────────────────────────────────────────────────────────────────────


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _context(purpose: str) -> Dict[str, str]:
    return {"purpose": purpose, "scheme": SCHEME}


def _aad(purpose: str) -> bytes:
    return json.dumps(_context(purpose), sort_keys=True, separators=(",", ":")).encode("utf-8")


def describe_ciphertext(ciphertext: str) -> Optional[Dict[str, str]]:
    """`{"scheme", "provider", "key_ref"}` of an envelope ciphertext, or None when the value is not one (for example a legacy Fernet value). Decrypts nothing."""
    if not isinstance(ciphertext, str) or not ciphertext.startswith(SCHEME + "."):
        return None
    parts = ciphertext.split(".")
    if len(parts) != 6:
        return None
    try:
        return {"scheme": parts[0], "provider": _unb64(parts[1]).decode("utf-8"), "key_ref": _unb64(parts[2]).decode("utf-8")}
    except (ValueError, UnicodeDecodeError):
        return None


class EnvelopeSecretCipher:
    """
    A `SecretCipher` that encrypts each value under its own AES-256-GCM data key wrapped by a `KeyManagementProvider`.

    `legacy` (optional) decrypts values written before this cipher existed (the Fernet values of the two-custodian design) so that turning KMS on does not strand
    existing data; new values are always written as envelopes. `decrypt` raises `KmsError` for anything it cannot open (a tampered value, a wrong purpose, a key
    the provider refuses), never a bare library error and never any part of the input.
    """

    def __init__(
        self,
        provider: KeyManagementProvider,
        purpose: str,
        legacy: Optional[Any] = None,
        data_key_cache_seconds: float = DEFAULT_DATA_KEY_CACHE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(purpose, str) or not purpose.strip():
            raise KmsConfigurationError("an envelope cipher needs a purpose")
        self._provider = provider
        self._purpose = purpose
        self._legacy = legacy
        self._ttl = max(0.0, float(data_key_cache_seconds))
        self._clock = clock
        self._cache: "OrderedDict[bytes, Tuple[float, bytes]]" = OrderedDict()
        self._lock = threading.Lock()

    # SecretCipher ------------------------------------------------------------------------------------------------------

    def encrypt(self, plaintext: str) -> str:
        data_key = self._provider.generate_data_key(_context(self._purpose))
        if len(data_key.plaintext) != _KEY_BYTES:
            raise KmsError("the key provider returned a data key of the wrong length")
        nonce = secrets.token_bytes(12)
        sealed = AESGCM(data_key.plaintext).encrypt(nonce, plaintext.encode("utf-8"), _aad(self._purpose))
        return ".".join(
            (SCHEME, _b64(self._provider.name.encode()), _b64(data_key.key_ref.encode()), _b64(data_key.wrapped), _b64(nonce), _b64(sealed))
        )

    def decrypt(self, ciphertext: str) -> str:
        if not isinstance(ciphertext, str):
            raise KmsError("the stored value is not text")
        if not ciphertext.startswith(SCHEME + "."):
            if self._legacy is None:
                raise KmsError("the stored value was not written by the key provider and no legacy cipher is configured")
            try:
                return self._legacy.decrypt(ciphertext)
            except Exception:  # noqa: BLE001 -- the legacy cipher's own error types (Fernet's InvalidToken, ...) must not escape, or carry the value
                raise KmsError("the stored value could not be decrypted by the legacy cipher") from None
        parts = ciphertext.split(".")
        if len(parts) != 6:
            raise KmsError("the stored value is malformed")
        try:
            wrapped, nonce, sealed = _unb64(parts[3]), _unb64(parts[4]), _unb64(parts[5])
        except ValueError:
            raise KmsError("the stored value is malformed") from None
        key = self._data_key(wrapped)
        try:
            return AESGCM(key).decrypt(nonce, sealed, _aad(self._purpose)).decode("utf-8")
        except (InvalidTag, UnicodeDecodeError, ValueError):
            raise KmsError("the stored value could not be decrypted (tampered, or encrypted for another purpose)") from None

    def current_key_ref(self) -> str:
        """The key reference a NEW value would carry, for a re-encryption job's 'is this value already current' test (KmsError if the provider cannot say).
        Note: for AWS this is the key ARN. AWS's AUTOMATIC rotation changes the key material but not the ARN, and KMS keeps every earlier version to decrypt
        with, so rotation does not make a value 'not current' and needs no re-encryption; moving to a DIFFERENT key (a new ARN) does."""
        return self._provider.current_key_ref()

    def is_current(self, ciphertext: str, key_ref: str) -> bool:
        info = describe_ciphertext(ciphertext)
        return bool(info and info["provider"] == self._provider.name and info["key_ref"] == key_ref)

    # the unwrapped-key cache -------------------------------------------------------------------------------------------

    def _data_key(self, wrapped: bytes) -> bytes:
        now = self._clock()
        if self._ttl > 0:
            with self._lock:
                hit = self._cache.get(wrapped)
                if hit and hit[0] > now:
                    self._cache.move_to_end(wrapped)
                    return hit[1]
        key = self._provider.decrypt_data_key(wrapped, _context(self._purpose))
        if len(key) != _KEY_BYTES:
            raise KmsError("the key provider returned a data key of the wrong length")
        if self._ttl > 0:
            with self._lock:
                self._cache[wrapped] = (now + self._ttl, key)
                self._cache.move_to_end(wrapped)
                while len(self._cache) > _DATA_KEY_CACHE_ENTRIES:
                    self._cache.popitem(last=False)
        return key

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()


# ── AWS KMS (the first provider) ────────────────────────────────────────────────────────────────────────────────────────


class AwsKmsProvider:
    """
    AWS KMS through boto3's default credential chain. `key_id` is a key id, key ARN or alias ARN of a SYMMETRIC encrypt/decrypt key; `region` is optional (the
    environment's region applies when omitted). Pass `client` to inject a configured or stubbed client; nothing is contacted at construction.
    """

    name = "aws-kms"

    def __init__(self, key_id: str, region: Optional[str] = None, client: Optional[Any] = None) -> None:
        if not key_id or not key_id.strip():
            raise KmsConfigurationError(f"{AWS_KEY_ID_ENV} is required for the aws-kms provider")
        self._key_id = key_id.strip()
        self._region = (region or "").strip() or None
        self._client = client

    def _kms(self) -> Any:
        if self._client is None:
            import boto3  # imported here: the interface above must be importable and testable without it

            self._client = boto3.client("kms", region_name=self._region)
        return self._client

    def generate_data_key(self, context: Mapping[str, str]) -> DataKey:
        try:
            out = self._kms().generate_data_key(KeyId=self._key_id, KeySpec="AES_256", EncryptionContext=dict(context))
        except Exception as exc:  # noqa: BLE001 (every provider failure is one kind to the caller)
            raise KmsError(f"the key service refused or could not generate a data key ({_error_kind(exc)})") from None
        return DataKey(plaintext=bytes(out["Plaintext"]), wrapped=bytes(out["CiphertextBlob"]), key_ref=str(out["KeyId"]))

    def decrypt_data_key(self, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        try:
            # KeyId is passed so that only the CONFIGURED key can unwrap: a blob wrapped under any other key is refused by KMS, not trusted.
            out = self._kms().decrypt(CiphertextBlob=wrapped, KeyId=self._key_id, EncryptionContext=dict(context))
        except Exception as exc:  # noqa: BLE001
            raise KmsError(f"the key service refused or could not unwrap a data key ({_error_kind(exc)})") from None
        return bytes(out["Plaintext"])

    def current_key_ref(self) -> str:
        try:
            return str(self._kms().describe_key(KeyId=self._key_id)["KeyMetadata"]["Arn"])
        except Exception as exc:  # noqa: BLE001
            raise KmsError(f"the key service could not describe the key ({_error_kind(exc)})") from None

    def check(self) -> ProviderStatus:
        problems, warnings, details = [], [], {}
        try:
            meta = self._kms().describe_key(KeyId=self._key_id)["KeyMetadata"]
        except Exception as exc:  # noqa: BLE001
            return ProviderStatus(ok=False, problems=(f"the key cannot be described ({_error_kind(exc)})",))
        details["key_state"] = meta.get("KeyState")
        details["key_usage"] = meta.get("KeyUsage")
        details["key_spec"] = meta.get("KeySpec", meta.get("CustomerMasterKeySpec"))
        details["key_manager"] = meta.get("KeyManager")
        if meta.get("KeyState") != "Enabled":
            problems.append(f"the key is not enabled (state {meta.get('KeyState')})")
        if meta.get("KeyUsage") != "ENCRYPT_DECRYPT":
            problems.append("the key is not an encrypt/decrypt key")
        if details["key_spec"] not in (None, "SYMMETRIC_DEFAULT"):
            problems.append("the key is not a symmetric key")
        try:
            rotation = self._kms().get_key_rotation_status(KeyId=self._key_id)
            details["rotation_enabled"] = bool(rotation.get("KeyRotationEnabled"))
            if not details["rotation_enabled"]:
                warnings.append("automatic key rotation is not enabled on the key (a policy decision for the key's owners)")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"rotation status could not be read ({_error_kind(exc)})")
        return ProviderStatus(ok=not problems, problems=tuple(problems), warnings=tuple(warnings), details=details)


def _error_kind(exc: BaseException) -> str:
    """A fixed-vocabulary description of a failure: an AWS error CODE, or the exception class name. Never the message."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str(response.get("Error", {}).get("Code", ""))
        if code.isidentifier():
            return code
    return type(exc).__name__


# ── a provider for tests and emulation only ─────────────────────────────────────────────────────────────────────────────


class LocalTestProvider:
    """
    NOT FOR PRODUCTION. Wraps data keys under a process-local or env-supplied master key with AES-GCM, so the whole envelope path can be exercised with no cloud and
    no credentials. It refuses to be constructed from the environment unless `CLINICAL_KMS_ALLOW_LOCAL_TEST=1` is set, and `check()` always carries a warning.
    """

    name = "local-test"

    def __init__(self, master_key: Optional[bytes] = None) -> None:
        self._master = master_key if master_key is not None else secrets.token_bytes(_KEY_BYTES)
        if len(self._master) != _KEY_BYTES:
            raise KmsConfigurationError("the local test key must be 32 bytes")

    def generate_data_key(self, context: Mapping[str, str]) -> DataKey:
        plaintext = secrets.token_bytes(_KEY_BYTES)
        nonce = secrets.token_bytes(12)
        wrapped = nonce + AESGCM(self._master).encrypt(nonce, plaintext, _ctx_bytes(context))
        return DataKey(plaintext=plaintext, wrapped=wrapped, key_ref="local-test/key-1")

    def decrypt_data_key(self, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        try:
            return AESGCM(self._master).decrypt(wrapped[:12], wrapped[12:], _ctx_bytes(context))
        except (InvalidTag, ValueError):
            raise KmsError("the key service refused or could not unwrap a data key (InvalidCiphertext)") from None

    def current_key_ref(self) -> str:
        return "local-test/key-1"

    def check(self) -> ProviderStatus:
        return ProviderStatus(ok=True, warnings=("the local-test key provider is for tests only and must not hold real data",), details={"provider": self.name})


def _ctx_bytes(context: Mapping[str, str]) -> bytes:
    return json.dumps(dict(context), sort_keys=True, separators=(",", ":")).encode("utf-8")


# ── selection by configuration ──────────────────────────────────────────────────────────────────────────────────────────

_REGISTRY: Dict[str, Callable[[Mapping[str, str]], KeyManagementProvider]] = {}


def register_provider(name: str, factory: Callable[[Mapping[str, str]], KeyManagementProvider]) -> None:
    """Add a provider (another cloud's KMS, an HSM). `factory(environ)` returns it or raises `KmsConfigurationError`."""
    if not name or not name.replace("-", "").isalnum():
        raise ValueError("a provider name is letters, digits and hyphens")
    _REGISTRY[name] = factory


def _aws_factory(environ: Mapping[str, str]) -> KeyManagementProvider:
    return AwsKmsProvider(environ.get(AWS_KEY_ID_ENV, ""), environ.get(AWS_REGION_ENV))


def _local_test_factory(environ: Mapping[str, str]) -> KeyManagementProvider:
    if str(environ.get(LOCAL_TEST_ALLOW_ENV, "")).strip() != "1":
        raise KmsConfigurationError(f"the local-test provider needs {LOCAL_TEST_ALLOW_ENV}=1 and must never be used with real data")
    raw = str(environ.get(LOCAL_TEST_KEY_ENV, "")).strip()
    return LocalTestProvider(_unb64(raw) if raw else None)


register_provider("aws-kms", _aws_factory)
register_provider("local-test", _local_test_factory)


def provider_name_from_environment(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    raw = str((os.environ if environ is None else environ).get(PROVIDER_ENV, "")).strip().lower()
    return raw or None


def provider_from_environment(environ: Optional[Mapping[str, str]] = None) -> Optional[KeyManagementProvider]:
    """The configured provider, or None when `CLINICAL_KMS_PROVIDER` is unset or blank (the feature is off). A name that is not registered is a refusal that lists
    the known names, never 'off'."""
    env = os.environ if environ is None else environ
    name = provider_name_from_environment(env)
    if name is None:
        return None
    factory = _REGISTRY.get(name)
    if factory is None:
        raise KmsConfigurationError(f"{PROVIDER_ENV}={name!r} is not a known provider (known: {', '.join(sorted(_REGISTRY))})")
    return factory(env)


def data_key_cache_seconds_from_environment(environ: Optional[Mapping[str, str]] = None) -> float:
    raw = str((os.environ if environ is None else environ).get(DATA_KEY_CACHE_SECONDS_ENV, "")).strip()
    if not raw:
        return float(DEFAULT_DATA_KEY_CACHE_SECONDS)
    try:
        value = int(raw)
    except ValueError:
        raise KmsConfigurationError(f"{DATA_KEY_CACHE_SECONDS_ENV}={raw!r} is not a whole number of seconds") from None
    if not 0 <= value <= _MAX_DATA_KEY_CACHE_SECONDS:
        raise KmsConfigurationError(f"{DATA_KEY_CACHE_SECONDS_ENV}={value} must be between 0 and {_MAX_DATA_KEY_CACHE_SECONDS}")
    return float(value)


def readiness_problems(environ: Optional[Mapping[str, str]] = None) -> Tuple[str, ...]:
    """For `/readyz`: () when KMS is off or usable; else fixed-text problems. Warnings (for example rotation not enabled) are not problems."""
    env = os.environ if environ is None else environ
    try:
        provider = provider_from_environment(env)
        if provider is None:
            return ()
        status = provider.check()
    except KmsError as exc:
        return (str(exc),)
    return tuple(f"key management: {p}" for p in status.problems)


def require_valid_configuration(environ: Optional[Mapping[str, str]] = None) -> None:
    """START-UP REFUSAL: a key-management configuration that names an unknown provider, lacks its key, or is otherwise malformed stops the service from starting.
    Unset is valid (the feature is off). Constructing a provider contacts nothing, so this needs no network and no credentials."""
    env = os.environ if environ is None else environ
    try:
        provider_from_environment(env)
        data_key_cache_seconds_from_environment(env)
    except KmsError as exc:
        raise SystemExit(f"clinical: refusing to start: {exc}") from None


def key_readiness_problem(environ: Optional[Mapping[str, str]] = None) -> Optional[Tuple[str, str]]:
    """For `/readyz`: `(reason, detail)` when the key arrangement that protects stored secrets is not usable, else None.

    KMS OFF: the two-custodian share design is required, exactly as before. KMS ON: the provider must be usable (`check()`), and the two shares become OPTIONAL
    (they only decrypt values written before KMS was turned on); if any is configured, both must be present and valid."""
    from clinical import key_custody

    env = dict(os.environ if environ is None else environ)
    if provider_name_from_environment(env) is None:
        problem = key_custody.configuration_problem(env)
        return ("totp_key_custody_misconfigured", problem) if problem else None
    problems = readiness_problems(env)
    if problems:
        return ("kms_misconfigured", "; ".join(problems))
    if any(key_custody.configured_paths(env)):
        problem = key_custody.configuration_problem(env)
        if problem:
            return ("totp_key_custody_misconfigured", problem)
    return None
