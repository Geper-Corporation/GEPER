"""
BE-011 follow-up: the SIGNING INTERFACE for the breach evidence bundle, with NO KEY and no default signer.

The bundle (`DataAccess.export_breach_evidence_bundle`) carries a SHA-256 of its canonical JSON. That shows a copy is unchanged; it does not show who made it. A
signature would. WHICH key, held WHERE (a KMS, an HSM, a file), under WHOSE custody and rotated how are decisions that belong to the owner and are not made here.

So this module is only the shape a signer must have. Nothing in the application constructs one: the route passes none, the bundle therefore says `signed: false`, and
nothing here reads a key from the environment, a file or a service. A signer can only be supplied by code that is deliberately written, reviewed and wired later.
"""

from __future__ import annotations

import base64
from typing import Any, Dict, Optional, Protocol, runtime_checkable


@runtime_checkable
class BundleSigner(Protocol):
    key_id: str
    algorithm: str

    def sign(self, digest: bytes) -> bytes:
        """Sign the 32-byte SHA-256 digest of the canonical bundle. Raises on any failure; never returns an empty signature."""


def apply(result: Dict[str, Any], signer: Optional[BundleSigner]) -> Dict[str, Any]:
    """Return `result` (with `sha256`) either unsigned or carrying a signature block. A signer that fails or returns nothing leaves the bundle UNSIGNED, never half-signed."""
    out = dict(result)
    if signer is None:
        out["signed"] = False
        out["signature"] = None
        out["unsigned_reason"] = "no signing key is configured"
        return out
    try:
        digest = bytes.fromhex(result["sha256"])
        raw = signer.sign(digest)
        if not raw:
            raise ValueError("empty signature")
    except Exception:  # noqa: BLE001 -- any signer failure must leave an honest unsigned bundle
        out["signed"] = False
        out["signature"] = None
        out["unsigned_reason"] = "the signer failed; the bundle is not signed"
        return out
    out["signed"] = True
    out["signature"] = {"key_id": str(signer.key_id), "algorithm": str(signer.algorithm), "value_b64": base64.b64encode(raw).decode("ascii"), "signs": "sha256 digest of the canonical bundle"}
    out.pop("unsigned_reason", None)
    return out
