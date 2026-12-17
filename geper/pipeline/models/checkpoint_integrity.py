"""
PIPE-12: independent SHA-256 verification of model checkpoints, against a GEPER-maintained manifest.

WHAT THIS MODULE IS. A model checkpoint is code-equivalent input: a `torch.load`ed pickle, a Keras `.h5`, an R `.RData` or a
`transformers` safetensors file decides what every downstream prediction means. Before this module, no loader checked
the bytes it was about to use against anything (the only check was the opt-in, post-hoc
`CONFIG.VERIFY_MODEL_ARTIFACT_HASHES`, which compares a cache against the cache's own sidecar, not against a GEPER-held
expectation). This module is the one place that answers "are these the bytes GEPER pinned?".

HOW IT IS INDEPENDENT. It is not part of any download code path. A loader calls `verify_file` / `verify_bundle` on the bytes that
are ON DISK, immediately before it hands them to the thing that parses them (`tarfile` extraction, `torch.load`,
`from_pretrained`, `keras load_model`, R `load()`), and does so on EVERY use, not only right after a download -- so a cached file
that was good yesterday and has been altered since is refused today. The digests live in `checkpoint_manifest.json`, a
version-controlled file next to this module, changed only by a reviewed commit (see docs/MODEL_CHECKPOINT_INTEGRITY.md).

FAIL CLOSED. A missing manifest, a malformed manifest, an artifact with no entry, an artifact listed under `not_yet_pinned`, a
digest that is not exactly 64 lowercase hex characters (or is an obvious placeholder), a missing file, a size mismatch and a
digest mismatch all raise a subclass of `CheckpointIntegrityError` (itself a `ModelLoadError`). Nothing here returns a boolean
that a caller could forget to check, and there is deliberately NO bypass switch: a deployment that must run an unpinned
checkpoint has to add a reviewed manifest entry.

WHAT THIS DOES NOT PROVE. The digests are trust-on-first-use: GEPER computed them from a download on the date recorded in each
entry. Unless an entry says otherwise, the model authors do NOT publish a SHA-256 for these files, so a match proves "the bytes
GEPER pinned", not "the bytes the authors released". It also cannot stop a local attacker who can write to the cache between the
verification and the load (a check-then-use window), nor one who can edit the manifest or this code; those need file-system
and deployment controls.
"""

import contextlib
import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Union

from utils.exceptions import ModelLoadError
from utils.logger import get_logger

logger = get_logger(__name__)

MANIFEST_PATH = Path(__file__).resolve().with_name("checkpoint_manifest.json")
SUPPORTED_SCHEMA_VERSION = 1
_CHUNK_BYTES = 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# SHA-256 of zero bytes: the digest a truncated-to-nothing download would "verify" against if it were ever recorded.
_EMPTY_FILE_SHA256 = hashlib.sha256(b"").hexdigest()
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# PIPE-12 follow-up: how strong is the evidence that a pinned artifact is the artifact its publisher released? Exactly one per
# pinned reference (docs/review/PIPE12_AUTHENTICITY_ASSESSMENT.md section 2). Deliberately conservative:
#   publisher_authenticated      a cryptographic signature/attestation BY THE PUBLISHER that was actually verified. Needs a
#                                `publisher_signature` record naming the signer and the tool; no artifact in the manifest has one.
#   independently_cross_checked  the same bytes obtained through different infrastructure (another host/channel) and matching.
#   same_origin_checksum         a checksum published by the same host that serves the file ("the host agrees with itself").
#   trust_on_first_use           GEPER hashed one download and nothing else corroborates it.
EVIDENCE_CLASSES = (
    "publisher_authenticated",
    "independently_cross_checked",
    "same_origin_checksum",
    "trust_on_first_use",
)
# What `provenance.pinned_reference.identifier` is: an immutable upstream identifier (or, for `none_movable_download_url`, the
# explicit statement that there is none and the digest is the only pin).
# W4 closure additions: `cran_source_tarball` (a CRAN source package pinned by its exact `<name>_<version>`; the SHA-256 in the entry is
# the pin, CRAN itself publishes only an MD5) and `gcs_object_generation` (a Google Cloud Storage object generation number).
PINNED_REFERENCE_KINDS = (
    "git_commit",
    "huggingface_revision",
    "pypi_wheel_sha256",
    "none_movable_download_url",
    "cran_source_tarball",
    "gcs_object_generation",
)
_CRAN_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9.]*_[0-9][0-9.\-]*$")
_GCS_GENERATION_RE = re.compile(r"^[0-9]{10,25}$")
_MD5_HEX_RE = re.compile(r"^[0-9a-f]{32}$")


class CheckpointIntegrityError(ModelLoadError):
    """Base class: a checkpoint's bytes could not be shown to be the bytes GEPER pinned. Never recover from it by loading anyway."""


class CheckpointManifestError(CheckpointIntegrityError):
    """The manifest is missing, unreadable, not valid JSON, or structurally wrong, or an entry's digest/size is malformed."""


class CheckpointNotPinnedError(CheckpointIntegrityError):
    """The artifact has no manifest entry, or is explicitly listed under `not_yet_pinned`. Refused: there is nothing to verify against."""


class CheckpointFileMissingError(CheckpointIntegrityError):
    """The file (or a file the bundle requires) is not on disk."""


class CheckpointDigestMismatchError(CheckpointIntegrityError):
    """The bytes on disk are not the pinned bytes (wrong size, or wrong SHA-256)."""


class CheckpointUnlistedFileError(CheckpointIntegrityError):
    """A directory that must contain exactly the pinned files contains something else."""


class CheckpointReferenceNotApprovedError(CheckpointIntegrityError):
    """A loader was asked to fetch from (or has found installed) an upstream reference -- git ref, HuggingFace revision, package
    version -- that is not exactly the immutable identifier GEPER pinned. Refused: a movable tag/branch, a different commit, an
    unexpected version. There is no fallback to the pinned reference; the operator must remove the override or add a reviewed pin."""


def sha256_file(path: os.PathLike) -> str:
    """Streaming SHA-256 of the file's bytes (follows symlinks: the bytes that would actually be read)."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_manifest(path: Optional[os.PathLike] = None) -> Dict[str, Any]:
    """Reads and structurally validates the manifest document. Raises `CheckpointManifestError` on any defect."""
    manifest_path = Path(path) if path is not None else MANIFEST_PATH
    try:
        raw = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CheckpointManifestError(
            f"Checkpoint manifest '{manifest_path.name}' is missing or unreadable: {exc}"
        ) from exc
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise CheckpointManifestError(f"Checkpoint manifest '{manifest_path.name}' is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise CheckpointManifestError("Checkpoint manifest root must be a JSON object.")
    if document.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
        raise CheckpointManifestError(
            f"Checkpoint manifest schema_version {document.get('schema_version')!r} is not supported "
            f"(expected {SUPPORTED_SCHEMA_VERSION})."
        )
    for section in ("artifacts", "bundles", "not_yet_pinned"):
        if not isinstance(document.get(section), dict):
            raise CheckpointManifestError(f"Checkpoint manifest section '{section}' is missing or not an object.")
    return document


def load_default_manifest() -> Dict[str, Any]:
    """The repository manifest. Re-read on every call (it is small), so an edited file is never served from a stale copy.
    Tests substitute this function to supply a manifest for crafted artifacts."""
    return load_manifest()


def validate_entry(artifact_id: str, entry: Any) -> Dict[str, Any]:
    """Checks one artifact entry's digest and size. Returns the entry. Raises `CheckpointManifestError`."""
    if not isinstance(entry, dict):
        raise CheckpointManifestError(f"Manifest entry for '{artifact_id}' is not an object.")
    digest = entry.get("sha256")
    if not isinstance(digest, str) or not digest.strip():
        raise CheckpointManifestError(f"Manifest entry for '{artifact_id}' has an empty or missing sha256.")
    if not _SHA256_RE.match(digest):
        raise CheckpointManifestError(
            f"Manifest entry for '{artifact_id}' has a malformed sha256 (must be exactly 64 lowercase hex characters)."
        )
    if len(set(digest)) == 1 or digest == _EMPTY_FILE_SHA256:
        raise CheckpointManifestError(
            f"Manifest entry for '{artifact_id}' has a placeholder sha256 (not a real file digest)."
        )
    size = entry.get("size_bytes")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise CheckpointManifestError(f"Manifest entry for '{artifact_id}' has a missing or non-positive size_bytes.")
    if "md5" in entry and (not isinstance(entry["md5"], str) or not _MD5_HEX_RE.match(entry["md5"])):
        raise CheckpointManifestError(
            f"Manifest entry for '{artifact_id}' has a malformed md5 (must be exactly 32 lowercase hex characters)."
        )
    provenance = entry.get("provenance")
    if isinstance(provenance, dict) and "pinned_reference" in provenance:
        validate_pinned_reference(artifact_id, provenance["pinned_reference"])
    return entry


def validate_pinned_reference(artifact_id: str, reference: Any) -> Dict[str, Any]:
    """Checks a `provenance.pinned_reference` block (optional on an entry; once present it must be complete and honest):
    source_url, identifier_kind, identifier (40-hex commit / HuggingFace revision, or a 64-hex wheel SHA-256 plus a version),
    retrieved_on (YYYY-MM-DD), verification_method and exactly one evidence_class. `publisher_authenticated` is refused unless a
    `publisher_signature` record is present. Raises `CheckpointManifestError`."""
    where = f"Manifest entry for '{artifact_id}' provenance.pinned_reference"
    if not isinstance(reference, dict):
        raise CheckpointManifestError(f"{where} is not an object.")
    for key in ("source_url", "verification_method"):
        if not isinstance(reference.get(key), str) or not reference[key].strip():
            raise CheckpointManifestError(f"{where} has an empty or missing {key}.")
    retrieved_on = reference.get("retrieved_on")
    if not isinstance(retrieved_on, str) or not _ISO_DATE_RE.match(retrieved_on):
        raise CheckpointManifestError(f"{where} has a missing or malformed retrieved_on (expected YYYY-MM-DD).")
    evidence_class = reference.get("evidence_class")
    if evidence_class not in EVIDENCE_CLASSES:
        raise CheckpointManifestError(
            f"{where} has evidence_class {evidence_class!r}; expected one of {EVIDENCE_CLASSES}."
        )
    if evidence_class == "publisher_authenticated":
        signature = reference.get("publisher_signature")
        if not isinstance(signature, dict) or not all(
            str(signature.get(k, "")).strip() for k in ("signer", "tool", "verified_on")
        ):
            raise CheckpointManifestError(
                f"{where} claims publisher_authenticated without a publisher_signature record (signer, tool, verified_on)."
            )
    kind = reference.get("identifier_kind")
    identifier = reference.get("identifier")
    if kind not in PINNED_REFERENCE_KINDS:
        raise CheckpointManifestError(
            f"{where} has identifier_kind {kind!r}; expected one of {PINNED_REFERENCE_KINDS}."
        )
    if kind in ("git_commit", "huggingface_revision"):
        if not isinstance(identifier, str) or not _COMMIT_SHA_RE.match(identifier):
            raise CheckpointManifestError(
                f"{where} identifier must be exactly 40 lowercase hex characters (a commit, not a tag or branch)."
            )
    elif kind == "pypi_wheel_sha256":
        if not isinstance(identifier, str) or not _SHA256_RE.match(identifier):
            raise CheckpointManifestError(
                f"{where} identifier must be exactly 64 lowercase hex characters (the wheel SHA-256)."
            )
        if not isinstance(reference.get("version"), str) or not reference["version"].strip():
            raise CheckpointManifestError(f"{where} for a PyPI wheel must carry the exact version.")
    elif kind == "cran_source_tarball":
        if not isinstance(identifier, str) or not _CRAN_IDENTIFIER_RE.match(identifier):
            raise CheckpointManifestError(
                f"{where} identifier must be the exact CRAN '<package>_<version>' (for example 'foreach_1.5.2')."
            )
    elif kind == "gcs_object_generation":
        if not isinstance(identifier, str) or not _GCS_GENERATION_RE.match(identifier):
            raise CheckpointManifestError(f"{where} identifier must be a numeric GCS object generation.")
    elif identifier is not None:
        raise CheckpointManifestError(
            f"{where} with identifier_kind none_movable_download_url must have identifier null."
        )
    return reference


def validate_manifest(manifest: Optional[Dict[str, Any]] = None) -> None:
    """Validates EVERY entry, bundle and not_yet_pinned record (used by the test-suite and by CI-style checks)."""
    manifest = manifest if manifest is not None else load_default_manifest()
    artifacts = manifest["artifacts"]
    for artifact_id, entry in artifacts.items():
        validate_entry(artifact_id, entry)
        if artifact_id in manifest["not_yet_pinned"]:
            raise CheckpointManifestError(f"'{artifact_id}' is both pinned and listed under not_yet_pinned.")
    for bundle_id, bundle in manifest["bundles"].items():
        files = bundle.get("files") if isinstance(bundle, dict) else None
        if not isinstance(files, dict) or not files:
            raise CheckpointManifestError(f"Bundle '{bundle_id}' has no files.")
        for relative, artifact_id in files.items():
            if artifact_id not in artifacts:
                raise CheckpointManifestError(
                    f"Bundle '{bundle_id}' references '{artifact_id}' ({relative}) with no entry."
                )
    for artifact_id, record in manifest["not_yet_pinned"].items():
        if not isinstance(record, dict) or not str(record.get("reason", "")).strip():
            raise CheckpointManifestError(f"not_yet_pinned['{artifact_id}'] must carry a reason.")


def _entry_for(artifact_id: str, manifest: Dict[str, Any]) -> Dict[str, Any]:
    if artifact_id in manifest["not_yet_pinned"]:
        raise CheckpointNotPinnedError(
            f"'{artifact_id}' has no pinned SHA-256 yet (listed under not_yet_pinned in {MANIFEST_PATH.name}): refusing to "
            "download or load it. Pin it through the reviewed procedure in docs/MODEL_CHECKPOINT_INTEGRITY.md."
        )
    entry = manifest["artifacts"].get(artifact_id)
    if entry is None:
        raise CheckpointNotPinnedError(
            f"'{artifact_id}' has no entry in {MANIFEST_PATH.name}: refusing to load a checkpoint with nothing to verify it "
            "against. Add a reviewed entry (docs/MODEL_CHECKPOINT_INTEGRITY.md)."
        )
    return validate_entry(artifact_id, entry)


def require_pinned(artifact_id: str, manifest: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Raises unless `artifact_id` has a valid pinned entry. Used by a loader BEFORE it downloads anything, so an unpinned
    checkpoint is never even fetched."""
    manifest = manifest if manifest is not None else load_default_manifest()
    return _entry_for(artifact_id, manifest)


def require_pinned_bundle(bundle_id: str, manifest: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Raises unless the bundle exists and EVERY file it lists has a valid pinned entry. Called before a download."""
    manifest = manifest if manifest is not None else load_default_manifest()
    if bundle_id in manifest["not_yet_pinned"] or bundle_id not in manifest["bundles"]:
        raise CheckpointNotPinnedError(
            f"Bundle '{bundle_id}' is not pinned in {MANIFEST_PATH.name}: refusing to download or load it. "
            "Pin it through the reviewed procedure in docs/MODEL_CHECKPOINT_INTEGRITY.md."
        )
    bundle = manifest["bundles"][bundle_id]
    files = bundle.get("files") if isinstance(bundle, dict) else None
    if not isinstance(files, dict) or not files:
        raise CheckpointManifestError(f"Bundle '{bundle_id}' lists no files.")
    for artifact_id in files.values():
        _entry_for(artifact_id, manifest)
    return bundle


def verify_file(path: os.PathLike, artifact_id: str, manifest: Optional[Dict[str, Any]] = None) -> str:
    """
    Verifies the bytes at `path` against the manifest entry `artifact_id`. Returns the verified SHA-256 on success; raises a
    `CheckpointIntegrityError` subclass otherwise. The entry is checked BEFORE the file is read (so an unpinned artifact is
    rejected even if the file is absent), the size next (a truncation is caught without hashing), the digest last.
    """
    manifest = manifest if manifest is not None else load_default_manifest()
    entry = _entry_for(artifact_id, manifest)
    file_path = Path(path)
    if not file_path.is_file():
        raise CheckpointFileMissingError(f"Checkpoint file for '{artifact_id}' is not on disk: '{file_path.name}'.")
    actual_size = file_path.stat().st_size
    if actual_size != entry["size_bytes"]:
        raise CheckpointDigestMismatchError(
            f"'{artifact_id}' ('{file_path.name}') is {actual_size} bytes; the pinned size is {entry['size_bytes']}. "
            "The file is truncated, extended or not the pinned artifact. Refusing to use it."
        )
    actual = sha256_file(file_path)
    if actual == entry["sha256"]:
        _record_verified(artifact_id, actual, actual_size)
    if actual != entry["sha256"]:
        logger.error(
            f"PIPE-12: SHA-256 mismatch for '{artifact_id}' at '{file_path}': pinned {entry['sha256']}, on disk {actual}."
        )
        raise CheckpointDigestMismatchError(
            f"'{artifact_id}' ('{file_path.name}') does not match its pinned SHA-256 (pinned {entry['sha256']}, "
            f"on disk {actual}). The file was altered, corrupted or substituted. Refusing to use it."
        )
    return actual


def verify_bundle(
    directory: os.PathLike,
    bundle_id: str,
    *,
    allow_unlisted: bool = False,
    manifest: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """
    Verifies every file a bundle lists, relative to `directory`. With `allow_unlisted=False` (the default) any OTHER file in
    the directory is also refused, so a planted extra file cannot ride along next to verified ones. Returns
    {relative path: verified sha256}.
    """
    manifest = manifest if manifest is not None else load_default_manifest()
    bundle = manifest["bundles"].get(bundle_id)
    if bundle is None:
        raise CheckpointNotPinnedError(f"Bundle '{bundle_id}' has no entry in {MANIFEST_PATH.name}.")
    if bundle_id in manifest["not_yet_pinned"]:
        raise CheckpointNotPinnedError(f"Bundle '{bundle_id}' is listed under not_yet_pinned.")
    files = bundle.get("files")
    if not isinstance(files, dict) or not files:
        raise CheckpointManifestError(f"Bundle '{bundle_id}' lists no files.")
    root = Path(directory)
    verified = {
        relative: verify_file(root / relative, artifact_id, manifest) for relative, artifact_id in files.items()
    }
    if not allow_unlisted and root.is_dir():
        present = {p.relative_to(root).as_posix() for p in root.rglob("*") if not p.is_dir()}
        extras = sorted(present - set(files))
        if extras:
            raise CheckpointUnlistedFileError(
                f"'{root.name}' contains files that are not part of pinned bundle '{bundle_id}': {extras[:5]}. Refusing to use it."
            )
    return verified


def require_approved_reference(reference: Any, approved: Any, *, what: str) -> str:
    """
    PIPE-12 follow-up: refuses any upstream reference that is not EXACTLY one of the `approved` immutable identifiers (the loader's
    pinned constants, which the tests keep equal to the manifest's `provenance.pinned_reference.identifier`). `reference` must be
    a 40-lowercase-hex commit string; a tag name ("v1.0.0"), a branch ("main", "master"), an abbreviated or upper-case sha, an
    empty value or a non-string is refused with `CheckpointReferenceNotApprovedError`. Returns the reference when approved.
    There is no fallback to the approved value: a misconfigured override is an error, not something to quietly correct.
    """
    approved_set = frozenset(approved)
    if not isinstance(reference, str) or not _COMMIT_SHA_RE.match(reference):
        raise CheckpointReferenceNotApprovedError(
            f"{what}: {reference!r} is not an immutable 40-character lowercase commit sha (a tag or branch name can be moved by "
            f"its owner). Approved: {sorted(approved_set)}. Remove the override or add a reviewed pin "
            "(docs/MODEL_CHECKPOINT_INTEGRITY.md, 'Pinned references')."
        )
    if reference not in approved_set:
        raise CheckpointReferenceNotApprovedError(
            f"{what}: commit {reference} is not an approved pinned reference (approved: {sorted(approved_set)}). Refusing to "
            "fetch it. A new commit needs its own reviewed manifest entries (docs/MODEL_CHECKPOINT_INTEGRITY.md)."
        )
    return reference


def hf_artifact_id(repo_id: str, filename: str) -> str:
    """Manifest id of one file of a HuggingFace repository, e.g. `hf:EleutherAI/enformer-official-rough:pytorch_model.bin`."""
    return f"hf:{repo_id}:{filename}"


@contextlib.contextmanager
def hub_strictly_offline():
    """Make one `huggingface_hub` call touch NOTHING but the local cache.

    `local_files_only=True` is not enough on huggingface_hub 2.x. Building the request headers calls
    `utils._detect_agent.detect_agent()`, which fetches an "agent harnesses" registry from
    `{ENDPOINT}/api/agent-harnesses` (cached for 24h) to name the AI harness in the user-agent. So a purely LOCAL
    cache read opens a connection to huggingface.co -- measured on huggingface_hub 2.7.0, QA-F02. For GEPER that is
    wrong twice over: an on-site deployment may have no route off the hospital network (the call then merely blocks
    until it times out), and a cache verification must not announce anything to a third party. Hub 2.x gates that
    fetch on one switch only, `constants.HF_HUB_OFFLINE`, read at call time, so set it for the duration of the probe.
    The fallback download outside this block is unaffected and still fetches over the network when a file is genuinely
    not cached. huggingface_hub 0.36.2 did not make this call at all.
    """
    try:
        from huggingface_hub import constants as _hub_constants
    except Exception:  # noqa: BLE001 - no hub installed: nothing to pin
        yield
        return
    previous = getattr(_hub_constants, "HF_HUB_OFFLINE", False)
    _hub_constants.HF_HUB_OFFLINE = True
    try:
        yield
    finally:
        _hub_constants.HF_HUB_OFFLINE = previous


def verify_hf_files(
    repo_id: str,
    revision: str,
    cache_dir: Union[str, os.PathLike],
    filenames,
    manifest: Optional[Dict[str, Any]] = None,
    *,
    strict_snapshot: bool = False,
    ignorable_snapshot_files=(),
) -> Dict[str, str]:
    """
    PIPE-12, for loaders that hand a repo id to `from_pretrained`: make every file `from_pretrained` will read present in the
    HuggingFace cache at `cache_dir` (downloading it at the pinned `revision` if it is not already there) and verify its bytes
    against the manifest BEFORE `from_pretrained` runs. `from_pretrained` then finds the same cache entry.

    Runs on every load, so a cached file altered after a good download is refused. A file this call JUST downloaded that fails
    verification is deleted (it is ours); a file that was already in the cache is never deleted, only refused.

    `strict_snapshot=True` (W4, used by ESM-2, whose tokenizer reads optional files such as `added_tokens.json`): after every listed
    file is verified, the revision's snapshot directory must contain nothing else except `ignorable_snapshot_files` (files
    `from_pretrained` never reads, e.g. `README.md`), so a planted optional file cannot change what `from_pretrained` reads next to
    the verified ones. Raises `CheckpointUnlistedFileError`.
    """
    manifest = manifest if manifest is not None else load_default_manifest()
    names = list(filenames)
    for filename in names:  # nothing is fetched for an unpinned artifact
        _entry_for(hf_artifact_id(repo_id, filename), manifest)

    from huggingface_hub import hf_hub_download

    verified: Dict[str, str] = {}
    snapshot_dirs = set()
    for filename in names:
        artifact_id = hf_artifact_id(repo_id, filename)
        fresh = False
        try:
            with hub_strictly_offline():
                local_path = hf_hub_download(
                    repo_id=repo_id,
                    filename=filename,
                    revision=revision,
                    cache_dir=str(cache_dir),
                    local_files_only=True,
                )
        except Exception:  # noqa: BLE001 - not cached (or cache unreadable): fetch it. Any real network error surfaces from the call below.
            fresh = True
            local_path = hf_hub_download(
                repo_id=repo_id, filename=filename, revision=revision, cache_dir=str(cache_dir)
            )
        try:
            verified[filename] = verify_file(local_path, artifact_id, manifest)
        except CheckpointIntegrityError:
            if fresh:
                link = Path(local_path)
                blob = link.resolve()
                link.unlink(missing_ok=True)
                if blob != link:
                    blob.unlink(missing_ok=True)
            raise
        snapshot_dirs.add(Path(local_path).parent)
    if strict_snapshot:
        allowed = set(names) | set(ignorable_snapshot_files)
        for snapshot_dir in snapshot_dirs:
            extras = sorted(p.name for p in snapshot_dir.iterdir() if p.name not in allowed)
            if extras:
                raise CheckpointUnlistedFileError(
                    f"The snapshot of '{repo_id}' at revision {revision[:12]} contains files that are not pinned: {extras[:5]}. "
                    "Refusing to load it (from_pretrained could read them next to the verified files)."
                )
    return verified


# ------------------------------------------------------------------------------------------------------ run stamp (W4, PIPE-12 item 5)
# Which verified artefacts a run actually used. Every successful `verify_file` (the single choke point every loader goes through,
# `verify_bundle` and `verify_hf_files` included) records the artefact id, the digest it was verified against, its size and the time.
# `run_stamp()` turns that, plus the identity of the manifest the verification used, into a JSON-safe block the run document carries
# (`report/json_builder.py`, top-level key `artifact_integrity`). The record is per PROCESS: a long-lived process (the API server) that
# keeps a model resident across runs still lists that model's files, which is what the process loaded; a model a run did not load
# does not appear. It is a statement of what GEPER verified against its own manifest, never of publisher authenticity.
STAMP_SCHEMA = "geper-artifact-integrity-v1"
_VERIFIED_LOCK = threading.Lock()
_VERIFIED_THIS_PROCESS: Dict[str, Dict[str, Any]] = {}


def _record_verified(artifact_id: str, sha256: str, size_bytes: int) -> None:
    with _VERIFIED_LOCK:
        _VERIFIED_THIS_PROCESS[artifact_id] = {
            "artifact_id": artifact_id,
            "sha256": sha256,
            "size_bytes": int(size_bytes),
            "verified_at": datetime.now(timezone.utc).isoformat(),
        }


def reset_verified_artifacts() -> None:
    """Forgets what this process has verified (tests; a process that wants a clean per-run record)."""
    with _VERIFIED_LOCK:
        _VERIFIED_THIS_PROCESS.clear()


def verified_artifacts_snapshot() -> Dict[str, Dict[str, Any]]:
    with _VERIFIED_LOCK:
        return {key: dict(value) for key, value in _VERIFIED_THIS_PROCESS.items()}


def manifest_identity(path: Optional[os.PathLike] = None) -> Dict[str, Any]:
    """The identity of the pinned-reference manifest: the SHA-256 of its exact bytes, its schema version and its sizes."""
    manifest_path = Path(path) if path is not None else MANIFEST_PATH
    raw = manifest_path.read_bytes()
    document = json.loads(raw.decode("utf-8"))
    return {
        "file": manifest_path.name,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
        "schema_version": document.get("schema_version"),
        "artifact_count": len(document.get("artifacts", {})),
        "bundle_count": len(document.get("bundles", {})),
        "not_yet_pinned_count": len(document.get("not_yet_pinned", {})),
    }


def run_stamp(manifest_path: Optional[os.PathLike] = None) -> Dict[str, Any]:
    """The block a run document records: the manifest identity plus every artefact this process verified against it, each with the
    digest it matched and the evidence class the manifest assigns to it. Never raises: a failure to read the manifest is recorded as
    an `error` (a document must not silently lack the field, and a provenance failure must not stop a clinical run)."""
    stamp: Dict[str, Any] = {
        "schema": STAMP_SCHEMA,
        "scope": (
            "Artefacts verified by this process against the manifest below, before this document was last written. "
            "A match proves these are the bytes GEPER pinned; it is not publisher authentication."
        ),
    }
    try:
        stamp["manifest"] = manifest_identity(manifest_path)
        manifest: Optional[Dict[str, Any]] = load_manifest(manifest_path)
    except (OSError, ValueError, CheckpointIntegrityError) as exc:
        stamp["manifest"] = None
        stamp["error"] = f"{type(exc).__name__}: {exc}"
        manifest = None
    artifacts = []
    for artifact_id, record in sorted(verified_artifacts_snapshot().items()):
        item = dict(record)
        entry = (manifest or {}).get("artifacts", {}).get(artifact_id)
        reference = ((entry or {}).get("provenance") or {}).get("pinned_reference") or {}
        item["evidence_class"] = reference.get("evidence_class")
        item["pinned_reference"] = (
            {"identifier_kind": reference.get("identifier_kind"), "identifier": reference.get("identifier")}
            if reference
            else None
        )
        artifacts.append(item)
    stamp["verified_artifacts"] = artifacts
    stamp["verified_artifact_count"] = len(artifacts)
    return stamp
