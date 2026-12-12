"""
clinical/audit_anchor_signing.py
────────────────────────────────
TAMPER-EVIDENT AUDIT LOG, part 2 of 3: signing keys, signatures, rotation, revocation and the TRUST REGISTRY.

WHO HOLDS WHAT. The signing key must not be held by anyone who can administer the database. Two signers are supported:

  * `KmsSigner` (PRODUCTION): an asymmetric key in a cloud key-management service (AWS KMS `ECC_NIST_P256`, `ECDSA_SHA_256`). The private key
    never leaves the service; this process holds only an IAM permission to call `kms:Sign` on that one key. The key policy must grant
    `kms:Sign` to the anchoring service's role ONLY and no database-administration identity. The signature is DER-encoded ECDSA.
    Its request shape is validated in the tests with botocore's own service model; **it has not been run against a real KMS key**.
  * `Ed25519FileSigner` (dev, CI, or a deployment without a KMS): the key is a PEM file on a mounted secret path, mode 0600, owned by the
    service user, NEVER in the database, an environment variable, a repository or a log. It is only as safe as that host: a database
    administrator who can also read that mount can sign forgeries. It is not a substitute for a KMS or HSM and the verifier says so
    (`algorithm` is in every anchor).

THE TRUST REGISTRY is how the VERIFIER knows which public keys to believe. It is a small JSON file the auditor holds and pins outside the
database (version control with signed commits, an offline copy, a ticket): `{"schema": "geper-audit-anchor-trust/1", "keys": [...]}`,
each key `{key_id, algorithm, public_key_pem, not_before_seq, valid_until_seq|null, revoked_from_seq|null, note}`.

  * ROTATION: generate the new key, add it with `not_before_seq` = the first seq it will sign and set the old key's `valid_until_seq` to the
    seq before. Old anchors keep verifying under the old key forever. A key may appear only once per id; ids are never reused.
  * REVOCATION (suspected compromise): set `revoked_from_seq` to the first batch the compromised key may have signed under attacker control.
    Anchors at or beyond it by that key no longer verify; the operator re-attests those batches under the new key (the service's
    `reattest` command writes a second object per seq; the verifier accepts the valid one and reports a conflict if the two disagree about
    content). Anchors before `revoked_from_seq` stay valid.
  * The registry holds PUBLIC keys only. `load` refuses a file that contains anything that looks like private key material.
"""

from __future__ import annotations

import dataclasses
import json
import os
import stat
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

ALG_ED25519 = "ed25519"
ALG_ECDSA_P256 = "ecdsa-p256-sha256"
ALGORITHMS = (ALG_ED25519, ALG_ECDSA_P256)
TRUST_SCHEMA = "geper-audit-anchor-trust/1"


class SigningError(RuntimeError):
    """A key could not be loaded or a signature could not be produced. FIXED TEXT: never key material."""


class SignerUnavailable(SigningError):
    """The signing service could not be reached or refused the request; the anchor stays pending and is retried."""


@runtime_checkable
class Signer(Protocol):
    key_id: str
    algorithm: str

    def sign(self, message: bytes) -> bytes: ...


def _refuse_loose_permissions(path: str) -> None:
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode & 0o077:
        raise SigningError(f"the signing key file {os.path.basename(path)} is readable by group or others (mode {oct(mode)}); it must be 0600")


class Ed25519FileSigner:
    """Development/CI signer. The private key is read from a file once; it is never printed, and `repr` shows the key id only."""

    algorithm = ALG_ED25519

    def __init__(self, key_id: str, private_key_path: str) -> None:
        if not key_id or len(key_id) > 200:
            raise SigningError("a key id is required (1 to 200 characters)")
        try:
            _refuse_loose_permissions(private_key_path)
            with open(private_key_path, "rb") as handle:
                key = serialization.load_pem_private_key(handle.read(), password=None)
        except SigningError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SigningError(f"the signing key file could not be loaded ({type(exc).__name__})") from exc
        if not isinstance(key, ed25519.Ed25519PrivateKey):
            raise SigningError("the signing key file does not hold an Ed25519 private key")
        self.key_id = key_id
        self._key = key

    def sign(self, message: bytes) -> bytes:
        return self._key.sign(message)

    def verify_own(self, message: bytes, signature: bytes) -> bool:
        """True only if `signature` was made over `message` by THIS key (checked with its public half). Used to adopt an object found in
        the store after a crash: the service must not record a receipt for an object whose signature it cannot confirm."""
        try:
            self._key.public_key().verify(signature, message)
            return True
        except Exception:  # noqa: BLE001 - a malformed or wrong signature is simply not valid
            return False

    def __repr__(self) -> str:  # never the key
        return f"Ed25519FileSigner(key_id={self.key_id!r})"


class KmsSigner:
    """Production signer: AWS KMS asymmetric key, ECDSA over SHA-256 (P-256). boto3 is imported lazily."""

    algorithm = ALG_ECDSA_P256

    def __init__(self, key_id: str, kms_key_id: str, client: Any = None, region: Optional[str] = None) -> None:
        if not key_id or not kms_key_id:
            raise SigningError("a key id and the KMS key identifier are required")
        self.key_id = key_id
        self.kms_key_id = kms_key_id
        self._client = client
        self._region = region

    def _kms(self) -> Any:
        if self._client is None:
            import boto3  # lazy

            self._client = boto3.client("kms", region_name=self._region)
        return self._client

    def sign(self, message: bytes) -> bytes:
        try:
            response = self._kms().sign(KeyId=self.kms_key_id, Message=message, MessageType="RAW", SigningAlgorithm="ECDSA_SHA_256")
            return bytes(response["Signature"])
        except Exception as exc:  # noqa: BLE001 - any provider failure is "retry later", never a lost anchor
            raise SignerUnavailable(f"KMS signing failed ({type(exc).__name__})") from exc

    def public_key_pem(self) -> bytes:
        """The public half, for the trust registry (kms:GetPublicKey)."""
        try:
            der = self._kms().get_public_key(KeyId=self.kms_key_id)["PublicKey"]
        except Exception as exc:  # noqa: BLE001
            raise SignerUnavailable(f"KMS get_public_key failed ({type(exc).__name__})") from exc
        return serialization.load_der_public_key(der).public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    def verify_own(self, message: bytes, signature: bytes) -> bool:
        """True only if `signature` verifies over `message` under THIS KMS key's public half (kms:GetPublicKey; no Verify call, so no
        extra permission). Any failure to obtain the key is "cannot confirm" and returns False: the caller then refuses to adopt."""
        try:
            public = serialization.load_pem_public_key(self.public_key_pem())
            public.verify(signature, message, ec.ECDSA(hashes.SHA256()))
            return True
        except Exception:  # noqa: BLE001
            return False

    def __repr__(self) -> str:
        return f"KmsSigner(key_id={self.key_id!r})"


def generate_ed25519_keypair(private_path: str, public_path: str) -> str:
    """Create a new Ed25519 pair: the private PEM at `private_path` (0600, refusing to overwrite) and the public PEM at `public_path`.
    Returns the public key's SHA-256 fingerprint. The private key is written to the file only, never returned or printed."""
    key = ed25519.Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    public_pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    fd = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(private_pem)
    with open(public_path, "xb") as handle:
        handle.write(public_pem)
    return fingerprint(public_pem.decode("ascii"))


def fingerprint(public_key_pem: str) -> str:
    import hashlib

    der = serialization.load_pem_public_key(public_key_pem.encode("ascii")).public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()


@dataclasses.dataclass(frozen=True)
class TrustedKey:
    key_id: str
    algorithm: str
    public_key: Any
    not_before_seq: int
    valid_until_seq: Optional[int]
    revoked_from_seq: Optional[int]
    fingerprint: str


class TrustRegistry:
    def __init__(self, keys: List[TrustedKey]) -> None:
        ids = [k.key_id for k in keys]
        if len(ids) != len(set(ids)):
            raise SigningError("the trust registry names a key id twice; ids are never reused")
        self._keys: Dict[str, TrustedKey] = {k.key_id: k for k in keys}

    @property
    def keys(self) -> List[TrustedKey]:
        return list(self._keys.values())

    @classmethod
    def from_json(cls, text: str) -> "TrustRegistry":
        if "PRIVATE KEY" in text:
            raise SigningError("the trust registry must hold public keys only, and this file contains private key material")
        try:
            doc = json.loads(text)
            if doc.get("schema") != TRUST_SCHEMA:
                raise ValueError("unknown schema")
            keys: List[TrustedKey] = []
            for entry in doc["keys"]:
                algorithm = entry["algorithm"]
                if algorithm not in ALGORITHMS:
                    raise ValueError(f"unsupported algorithm {algorithm!r}")
                pem = entry["public_key_pem"]
                public = serialization.load_pem_public_key(pem.encode("ascii"))
                if algorithm == ALG_ED25519 and not isinstance(public, ed25519.Ed25519PublicKey):
                    raise ValueError("key type does not match its algorithm")
                if algorithm == ALG_ECDSA_P256 and not (isinstance(public, ec.EllipticCurvePublicKey) and public.curve.name == "secp256r1"):
                    raise ValueError("key type does not match its algorithm")
                nb = entry["not_before_seq"]
                vu = entry.get("valid_until_seq")
                rv = entry.get("revoked_from_seq")
                for v in (nb, vu, rv):
                    if v is not None and (type(v) is not int or v < 1):
                        raise ValueError("sequence bounds must be positive integers or null")
                if vu is not None and vu < nb:
                    raise ValueError("valid_until_seq precedes not_before_seq")
                keys.append(TrustedKey(entry["key_id"], algorithm, public, nb, vu, rv, fingerprint(pem)))
        except SigningError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SigningError(f"the trust registry is malformed ({type(exc).__name__}: {exc})") from exc
        return cls(keys)

    @classmethod
    def from_file(cls, path: str) -> "TrustRegistry":
        with open(path, "r", encoding="utf-8") as handle:
            return cls.from_json(handle.read())

    def knows(self, key_id: str) -> bool:
        return key_id in self._keys

    def check_key(self, key_id: str, algorithm: str, seq: int) -> Optional[str]:
        key = self._keys.get(key_id)
        if key is None:
            return f"key {key_id!r} is not in the trust registry"
        if key.algorithm != algorithm:
            return f"key {key_id!r} is registered for {key.algorithm}, the anchor claims {algorithm}"
        if seq < key.not_before_seq:
            return f"key {key_id!r} was not yet trusted at seq {seq} (not before {key.not_before_seq})"
        if key.valid_until_seq is not None and seq > key.valid_until_seq:
            return f"key {key_id!r} was retired after seq {key.valid_until_seq}"
        if key.revoked_from_seq is not None and seq >= key.revoked_from_seq:
            return f"key {key_id!r} is revoked from seq {key.revoked_from_seq}"
        return None

    def verify(self, key_id: str, message: bytes, signature: bytes) -> bool:
        key = self._keys.get(key_id)
        if key is None:
            return False
        try:
            if key.algorithm == ALG_ED25519:
                key.public_key.verify(signature, message)
            else:
                key.public_key.verify(signature, message, ec.ECDSA(hashes.SHA256()))
            return True
        except InvalidSignature:
            return False
        except Exception:  # noqa: BLE001 - a malformed signature is simply not valid
            return False


def registry_entry(key_id: str, algorithm: str, public_key_pem: str, not_before_seq: int, note: str = "") -> Dict[str, Any]:
    return {
        "key_id": key_id,
        "algorithm": algorithm,
        "public_key_pem": public_key_pem,
        "not_before_seq": not_before_seq,
        "valid_until_seq": None,
        "revoked_from_seq": None,
        "note": note,
    }


def registry_json(entries: List[Dict[str, Any]]) -> str:
    return json.dumps({"schema": TRUST_SCHEMA, "keys": entries}, indent=2, sort_keys=True)
