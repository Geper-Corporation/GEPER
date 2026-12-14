"""
shared/update_package.py
────────────────────────

SIGNED OFFLINE UPDATE PACKAGES for a hospital whose GEPER host cannot reach the internet (docs/OFFLINE_UPDATES.md).

One package carries everything a release changes: the offline data bundle (`payload/bundle/`, built by
`geper/build_offline_bundle.py`), the model cache (`payload/models/`, built by `scripts/build_model_cache_seed.py`), the
container images (`payload/images/*.tar`, from `docker save`), the hospital staff portal GEPER pins (`payload/staff-portal/`, the
release named in deployment/staff-portal/PORTAL_RELEASE, unpacked by shared/staff_portal_release.py) and optional Compose files
(`payload/compose/`). A SECURITY package carries only images (and Compose files, and a staff portal if the fix is in the
portal) and applies on top of the full release it names, so a security fix does not wait for the monthly data.

THE STAFF PORTAL TRAVELS WITH THE BACKEND. Every full package carries the one portal release GEPER pins, checked against the
pin when the package is built, and its version and file checksum are part of the signed manifest (`staff_portal`). A hospital
therefore never runs a portal that was not pinned against the backend it runs. A security package without a portal keeps the
portal of the full release it applies to.

THE RULES (each is a refusal, never a default):

  * NOTHING IS TRUSTED BEFORE ITS SIGNATURE. A package is a manifest (`geper-update.json`) listing every payload file with
    its SHA-256 and size, and a detached Ed25519 signature over that manifest (`geper-update.sig`). The hospital host holds
    only PUBLIC keys (`trusted_update_keys.json`). A package with no signature, a signature that does not verify, an unknown
    key, a revoked key, a file that is missing, changed, unlisted, a link or outside the package is refused whole.
  * THE SIGNING KEY NEVER LIVES IN THE REPOSITORY OR ON A LAPTOP. Production signing goes through `--signer-cmd`, a command
    that receives the bytes to sign on stdin and prints the 64-byte raw signature on stdout: the bridge to a hardware key or
    a cloud key service. `--key-file` exists for tests and rehearsals only and refuses a key inside a git work tree or one
    readable by others. `keygen` makes such a rehearsal key; nothing here makes or stores a production key.
  * NOTHING INSTALLS BY ITSELF. `fetch` and `stage` only download and verify. `install` and `rollback` run only when the
    hospital's IT runs them with `--confirm`, only when the idle check says no analysis is running, and only one at a time.
  * NO DOWNGRADE, NO REPLAY. A package must carry a higher release number than the one installed (an old signed package
    cannot be installed again over a newer one); going back is `rollback`, which returns to the release kept before.
  * A FAILED INSTALL PUTS THE OLD RELEASE BACK. The new release is switched in by one atomic symlink swap, then activated and
    health-checked. If either fails, the swap is undone and the previous release is activated again.

WHAT IT DOES NOT DO (stated, not hidden):
  * It does not update the host's own operating system, Docker or Python; that stays the hospital IT team's job.
  * It does not decide whether a new model is clinically valid: validate a model change on known samples before shipping it.
  * Whoever can write `trusted_update_keys.json` on the host decides what is trusted. Keep it writable by root only.

Runs on the hospital host with Python 3.10+ and the `cryptography` package (the OS package `python3-cryptography`), and
imports nothing else from this repository, so it can be copied out and run alone:

    python3 -I shared/update_package.py status
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as _dt
import getpass
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

FORMAT = "geper-update/v1"
MANIFEST_NAME = "geper-update.json"
SIGNATURE_NAME = "geper-update.sig"
PAYLOAD_DIR = "payload"
REGISTRY_NAME = "trusted_update_keys.json"
STATE_NAME = "state.json"
STATUS_NAME = "status.json"
ALGORITHM = "Ed25519"
SIGNING_DOMAIN = b"geper-update/v1\n"  # prefixed to the signed bytes, so no other GEPER signature can be passed off as one

KIND_FULL = "full"
KIND_SECURITY = "security"
COMPONENTS = ("bundle", "models", "images", "compose", "staff-portal")
SECURITY_COMPONENTS = ("images", "compose", "staff-portal")
STAFF_PORTAL = "staff-portal"
STAFF_PORTAL_INFO = "portal-release.json"  # the portal's own descriptor; shared/staff_portal_release.py defines it
REUSED_FROM_BASE = ("bundle", "models", STAFF_PORTAL)  # what a security package keeps from the full release it applies to

# The offline bundle's own rules (geper/pipeline/offline_bundle.py): these sources carry no age limit; every other one does.
STATIC_BUNDLE_SOURCES = frozenset({"reference", "thousand_genomes_sas"})
DEFAULT_MAX_AGE_DAYS = 45
WARN_DAYS_BEFORE_LIMIT = 14

ROOT_ENV = "GEPER_UPDATE_ROOT"
IDLE_CHECK_ENV = "GEPER_UPDATE_IDLE_CHECK"
ACTIVATE_ENV = "GEPER_UPDATE_ACTIVATE"
HEALTH_CHECK_ENV = "GEPER_UPDATE_HEALTH_CHECK"
DOCKER_ENV = "GEPER_UPDATE_DOCKER"
SOURCE_URL_ENV = "GEPER_UPDATE_SOURCE_URL"
SOURCE_CA_ENV = "GEPER_UPDATE_SOURCE_CA_BUNDLE"
MAX_AGE_ENV = "GEPER_OFFLINE_MAX_AGE_DAYS"

_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")
_KEY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_FETCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.tar$")
_CHUNK = 1024 * 1024


class UpdateError(Exception):
    """Any refusal. The message says what was refused and why; it never contains key material."""


# ─────────────────────────────────────────────────────────────────────────── small helpers


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)


def _iso(moment: _dt.datetime) -> str:
    return moment.astimezone(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_time(value: str) -> _dt.datetime:
    moment = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise UpdateError(f"time {value!r} has no time zone")
    return moment


def _canonical(document: Dict[str, Any]) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: str, document: Any) -> None:
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def _read_json(path: str) -> Any:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _inside_git_work_tree(path: str) -> bool:
    current = os.path.abspath(path)
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def _walk_files(top: str) -> Iterator[Tuple[str, str]]:
    """(relative path with '/', absolute path) of every entry below `top`. A link or a special file is a refusal."""
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        for name in sorted(dirnames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                raise UpdateError(f"{os.path.relpath(full, top)} is a link; packages carry plain files only")
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            mode = os.lstat(full).st_mode
            if not stat.S_ISREG(mode):
                raise UpdateError(f"{os.path.relpath(full, top)} is not a plain file; packages carry plain files only")
            yield os.path.relpath(full, top).replace(os.sep, "/"), full


def _safe_relpath(rel: str) -> str:
    if not rel or rel.startswith("/") or "\\" in rel or any(part in ("", ".", "..") for part in rel.split("/")):
        raise UpdateError(f"{rel!r} is not a safe path inside the package")
    return rel


# ─────────────────────────────────────────────────────────────────────────── keys and signing


def _ed25519():
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    except ImportError:  # pragma: no cover - the host is missing the one dependency
        raise UpdateError("the 'cryptography' package is needed (on the host: the OS package python3-cryptography)") from None
    return Ed25519PrivateKey, Ed25519PublicKey


class FileKeySigner:
    """A private key in a PEM file. FOR TESTS AND REHEARSALS ONLY: production signing uses `CommandSigner`."""

    def __init__(self, path: str, key_id: str) -> None:
        if not _KEY_ID_RE.match(key_id):
            raise UpdateError(f"key id {key_id!r} is not valid")
        if _inside_git_work_tree(path):
            raise UpdateError("refusing a signing key inside a git work tree: keep keys out of every repository")
        if os.stat(path).st_mode & 0o077:
            raise UpdateError(f"refusing {path}: a private key file must be readable by its owner only (chmod 600)")
        from cryptography.hazmat.primitives import serialization

        with open(path, "rb") as handle:
            key = serialization.load_pem_private_key(handle.read(), password=None)
        private_cls, _ = _ed25519()
        if not isinstance(key, private_cls):
            raise UpdateError(f"{path} is not an Ed25519 private key")
        self.key_id = key_id
        self._key = key

    def sign(self, data: bytes) -> bytes:
        return self._key.sign(data)


class CommandSigner:
    """Signs through an outside command: the bytes to sign on its stdin, the raw 64-byte Ed25519 signature on its stdout.

    This is the bridge to a hardware key or a cloud key service, so the private key never touches this machine's disk.
    """

    def __init__(self, command: str, key_id: str) -> None:
        if not _KEY_ID_RE.match(key_id):
            raise UpdateError(f"key id {key_id!r} is not valid")
        self.command = shlex.split(command)
        if not self.command:
            raise UpdateError("the signer command is empty")
        self.key_id = key_id

    def sign(self, data: bytes) -> bytes:
        result = subprocess.run(self.command, input=data, capture_output=True, check=False)  # noqa: S603 - the operator's own command
        if result.returncode != 0:
            raise UpdateError(f"the signer command failed with exit code {result.returncode}")
        if len(result.stdout) != 64:
            raise UpdateError(f"the signer command printed {len(result.stdout)} bytes; an Ed25519 signature is 64")
        return result.stdout


def generate_rehearsal_key(out_dir: str, key_id: str) -> Dict[str, Any]:
    """Writes `<key_id>.private.pem` (0600) to `out_dir` and returns the PUBLIC registry entry. Rehearsal keys only."""
    if not _KEY_ID_RE.match(key_id):
        raise UpdateError(f"key id {key_id!r} is not valid")
    if _inside_git_work_tree(out_dir):
        raise UpdateError("refusing to write a key inside a git work tree: keep keys out of every repository")
    from cryptography.hazmat.primitives import serialization

    private_cls, _ = _ed25519()
    key = private_cls.generate()
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    path = os.path.join(out_dir, f"{key_id}.private.pem")
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(pem)
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"key_id": key_id, "algorithm": ALGORITHM, "public_key": base64.b64encode(raw).decode("ascii"), "status": "active"}


def load_registry(root: str) -> Dict[str, Dict[str, Any]]:
    path = os.path.join(root, REGISTRY_NAME)
    if not os.path.exists(path):
        raise UpdateError(f"no {REGISTRY_NAME} in {root}: install the public update key first (docs/OFFLINE_UPDATES.md)")
    if os.stat(path).st_mode & 0o022:
        raise UpdateError(f"refusing {path}: the trusted-keys file must not be writable by group or others")
    document = _read_json(path)
    keys: Dict[str, Dict[str, Any]] = {}
    for entry in document.get("keys") or []:
        key_id = entry.get("key_id")
        if not isinstance(key_id, str) or not _KEY_ID_RE.match(key_id) or key_id in keys:
            raise UpdateError(f"{REGISTRY_NAME} has a missing, invalid or repeated key id")
        if entry.get("algorithm") != ALGORITHM or entry.get("status") not in ("active", "revoked"):
            raise UpdateError(f"{REGISTRY_NAME}: key {key_id} must be {ALGORITHM} with status active or revoked")
        keys[key_id] = entry
    if not keys:
        raise UpdateError(f"{REGISTRY_NAME} lists no keys")
    return keys


def _check_key_and_signature(registry: Dict[str, Dict[str, Any]], manifest: Dict[str, Any], signature: Dict[str, Any]) -> None:
    from cryptography.exceptions import InvalidSignature

    key_id = signature.get("key_id")
    entry = registry.get(key_id) if isinstance(key_id, str) else None
    if entry is None:
        raise UpdateError("the package is signed by a key this host does not trust")
    if signature.get("algorithm") != ALGORITHM:
        raise UpdateError("the package signature is not Ed25519")
    if entry["status"] == "revoked":
        if entry.get("compromised"):
            raise UpdateError(f"key {key_id} was revoked as compromised: nothing it signed is trusted")
        revoked_at = entry.get("revoked_at")
        if not revoked_at or _parse_time(manifest["created_at"]) >= _parse_time(revoked_at):
            raise UpdateError(f"key {key_id} is revoked")
    _, public_cls = _ed25519()
    try:
        public = public_cls.from_public_bytes(base64.b64decode(entry["public_key"], validate=True))
        raw = base64.b64decode(signature.get("signature") or "", validate=True)
        public.verify(raw, SIGNING_DOMAIN + _canonical(manifest))
    except (InvalidSignature, ValueError, TypeError):
        raise UpdateError("the package signature does not verify: it was changed or not signed by this key") from None


# ─────────────────────────────────────────────────────────────────────────── the manifest


@dataclass(frozen=True)
class Package:
    path: str
    manifest: Dict[str, Any]

    @property
    def version(self) -> str:
        return self.manifest["version"]

    @property
    def release_number(self) -> int:
        return int(self.manifest["release_number"])

    @property
    def kind(self) -> str:
        return self.manifest["kind"]

    @property
    def payload(self) -> str:
        return os.path.join(self.path, PAYLOAD_DIR)


def _bundle_dates(bundle_dir: str) -> Tuple[Optional[str], Dict[str, str]]:
    """(oldest release date among the age-limited sources, every source's release date) from the bundle's manifest.json."""
    path = os.path.join(bundle_dir, "manifest.json")
    if not os.path.exists(path):
        raise UpdateError("payload/bundle has no manifest.json: build it with geper/build_offline_bundle.py")
    sources = (_read_json(path).get("sources")) or {}
    dates = {name: str(entry.get("release_date")) for name, entry in sources.items() if entry.get("release_date")}
    dated = [date for name, date in dates.items() if name not in STATIC_BUNDLE_SOURCES]
    return (min(dated) if dated else None), dates


def _check_manifest_shape(manifest: Dict[str, Any]) -> None:
    if manifest.get("format") != FORMAT:
        raise UpdateError(f"not a {FORMAT} package")
    version = manifest.get("version")
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        raise UpdateError("the package version is missing or not valid")
    number = manifest.get("release_number")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise UpdateError("the package release number must be a whole number of at least 1")
    kind = manifest.get("kind")
    if kind not in (KIND_FULL, KIND_SECURITY):
        raise UpdateError("the package kind must be full or security")
    if kind == KIND_SECURITY and not (isinstance(manifest.get("base_version"), str) and manifest["base_version"]):
        raise UpdateError("a security package must name the full release it applies to (base_version)")
    if kind == KIND_FULL and manifest.get("base_version"):
        raise UpdateError("a full package has no base_version")
    _parse_time(str(manifest.get("created_at")))
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise UpdateError("the package lists no files")
    present = set()
    for spec in files:
        rel = _safe_relpath(str(spec.get("path")))
        top = rel.split("/", 1)[0]
        if top not in COMPONENTS or "/" not in rel:
            raise UpdateError(f"{rel} is outside the package's component folders ({', '.join(COMPONENTS)})")
        if kind == KIND_SECURITY and top not in SECURITY_COMPONENTS:
            raise UpdateError(f"a security package carries only {' and '.join(SECURITY_COMPONENTS)}, not {top}")
        if top == "images" and (rel.count("/") != 1 or not rel.endswith(".tar")):
            raise UpdateError(f"{rel}: images are .tar files directly under images/ (docker save output)")
        if not isinstance(spec.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", spec["sha256"]):
            raise UpdateError(f"{rel} has no valid SHA-256")
        if not isinstance(spec.get("bytes"), int) or spec["bytes"] < 0:
            raise UpdateError(f"{rel} has no valid size")
        present.add(top)
    if kind == KIND_FULL and not {"bundle", "models", "images", STAFF_PORTAL} <= present:
        raise UpdateError("a full package carries the data bundle, the models, the staff portal and at least one image")
    portal = manifest.get("staff_portal")
    if STAFF_PORTAL in present:
        if (
            not isinstance(portal, dict)
            or not isinstance(portal.get("version"), str)
            or not isinstance(portal.get("tree_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", portal["tree_sha256"])
        ):
            raise UpdateError("a package with a staff portal names its version and file checksum (staff_portal)")
    elif portal is not None:
        raise UpdateError("the package names a staff portal (staff_portal) but carries none")
    if kind == KIND_SECURITY and "images" not in present:
        raise UpdateError("a security package carries at least one image")


def staff_portal_digest(root: str) -> str:
    """The staff portal's file checksum, exactly as shared/staff_portal_release.py `tree_digest` defines it (a test keeps the
    two equal): sha256 over `<sha256 hex>  <relative path>\n` for every file but portal-release.json, sorted by path bytes."""
    entries = []
    for rel, full in _walk_files(root):
        if rel != STAFF_PORTAL_INFO:
            entries.append((rel.encode("utf-8"), sha256_file(full)))
    digest = hashlib.sha256()
    for rel_bytes, file_sha in sorted(entries):
        digest.update(file_sha.encode("ascii") + b"  " + rel_bytes + b"\n")
    return digest.hexdigest()


def _check_staff_portal_against_pin(portal_dir: str, pin_path: Optional[str]) -> Dict[str, str]:
    """Geper side only (package build): the portal is exactly the pinned release. Loads shared/staff_portal_release.py by path,
    so the hospital side of this file still imports nothing from the repository."""
    import importlib.util

    if pin_path is None:
        raise UpdateError("the payload holds a staff portal: name the pin it must match (--staff-portal-pin)")
    tool_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "staff_portal_release.py")
    spec = importlib.util.spec_from_file_location("_geper_staff_portal_release", tool_path)
    if spec is None or spec.loader is None:
        raise UpdateError(f"cannot load {tool_path}")
    tool = sys.modules.get(spec.name)
    if tool is None:
        tool = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = tool  # its dataclass needs to find its own module
        spec.loader.exec_module(tool)
    try:
        info = tool.check_tree(portal_dir, tool.load_pin(pin_path))
    except tool.PortalReleaseError as error:
        raise UpdateError(f"payload/{STAFF_PORTAL}: {error}") from None
    return {"version": info["version"], "tree_sha256": info["tree_sha256"]}


def build_package(
    payload_dir: str,
    out_dir: str,
    *,
    version: str,
    release_number: int,
    kind: str,
    base_version: Optional[str] = None,
    urgent: bool = False,
    notes: str = "",
    now: Optional[_dt.datetime] = None,
    staff_portal_pin: Optional[str] = None,
) -> Package:
    """Copies `payload_dir` (bundle/, models/, images/, compose/, staff-portal/) into a new package at `out_dir` and writes its
    manifest. A staff portal in the payload must be exactly the release the pin file `staff_portal_pin` names."""
    if os.path.exists(out_dir):
        raise UpdateError(f"{out_dir} already exists")
    files: List[Dict[str, Any]] = []
    for rel, full in _walk_files(payload_dir):
        files.append({"path": rel, "sha256": sha256_file(full), "bytes": os.path.getsize(full)})
    manifest: Dict[str, Any] = {
        "format": FORMAT,
        "version": version,
        "release_number": release_number,
        "kind": kind,
        "base_version": base_version if kind == KIND_SECURITY else None,
        "urgent": bool(urgent),
        "notes": notes,
        "created_at": _iso(now or _now()),
        "files": files,
    }
    if kind == KIND_FULL and os.path.isdir(os.path.join(payload_dir, "bundle")):
        oldest, dates = _bundle_dates(os.path.join(payload_dir, "bundle"))
        manifest["data_released_on"] = oldest
        manifest["data_sources"] = dates
    if os.path.isdir(os.path.join(payload_dir, STAFF_PORTAL)):
        manifest["staff_portal"] = _check_staff_portal_against_pin(os.path.join(payload_dir, STAFF_PORTAL), staff_portal_pin)
    _check_manifest_shape(manifest)
    shutil.copytree(payload_dir, os.path.join(out_dir, PAYLOAD_DIR), symlinks=False)
    _write_json(os.path.join(out_dir, MANIFEST_NAME), manifest)
    return Package(out_dir, manifest)


def sign_package(package_dir: str, signer: Any) -> None:
    """Signs the manifest as it stands. A signer is `FileKeySigner` (rehearsal) or `CommandSigner` (production)."""
    manifest = _read_json(os.path.join(package_dir, MANIFEST_NAME))
    _check_manifest_shape(manifest)
    raw = signer.sign(SIGNING_DOMAIN + _canonical(manifest))
    if len(raw) != 64:
        raise UpdateError("the signer returned no valid signature")
    signature = {"key_id": signer.key_id, "algorithm": ALGORITHM, "signature": base64.b64encode(raw).decode("ascii")}
    _write_json(os.path.join(package_dir, SIGNATURE_NAME), signature)


def pack_package(package_dir: str, out_tar: str) -> None:
    """One uncompressed tar of the package, for the drive or the download (image tars and gzipped data barely compress)."""
    with tarfile.open(out_tar, "x") as tar:
        for name in (MANIFEST_NAME, SIGNATURE_NAME):
            tar.add(os.path.join(package_dir, name), arcname=name)
        for rel, full in _walk_files(os.path.join(package_dir, PAYLOAD_DIR)):
            tar.add(full, arcname=f"{PAYLOAD_DIR}/{rel}", recursive=False)


def verify_package(package_dir: str, registry: Dict[str, Dict[str, Any]]) -> Package:
    """The signature first, then every file. Returns the package only when all of it checks out."""
    manifest_path = os.path.join(package_dir, MANIFEST_NAME)
    signature_path = os.path.join(package_dir, SIGNATURE_NAME)
    if not os.path.isfile(manifest_path) or not os.path.isfile(signature_path):
        raise UpdateError(f"{package_dir} is not a signed package ({MANIFEST_NAME} and {SIGNATURE_NAME} are both needed)")
    manifest = _read_json(manifest_path)
    signature = _read_json(signature_path)
    _check_manifest_shape(manifest)
    _check_key_and_signature(registry, manifest, signature)
    top_level = sorted(os.listdir(package_dir))
    if top_level != sorted([MANIFEST_NAME, SIGNATURE_NAME, PAYLOAD_DIR]):
        raise UpdateError(f"the package holds something besides {MANIFEST_NAME}, {SIGNATURE_NAME} and {PAYLOAD_DIR}/")
    # QA round 1: os.walk follows a top directory that is itself a link, so a `payload` linked outside the package verified
    # and was staged with the link intact; whoever could write the target could swap bytes after verification. The three
    # top-level entries are checked with lstat: two plain files and one real folder.
    for name, want in ((MANIFEST_NAME, stat.S_ISREG), (SIGNATURE_NAME, stat.S_ISREG), (PAYLOAD_DIR, stat.S_ISDIR)):
        if not want(os.lstat(os.path.join(package_dir, name)).st_mode):
            raise UpdateError(f"{name} is a link or not the expected kind of entry; packages carry plain files only")
    expected = {spec["path"]: spec for spec in manifest["files"]}
    seen = set()
    for rel, full in _walk_files(os.path.join(package_dir, PAYLOAD_DIR)):
        spec = expected.get(rel)
        if spec is None:
            raise UpdateError(f"{rel} is in the package but not in its signed manifest")
        if os.path.getsize(full) != spec["bytes"] or sha256_file(full) != spec["sha256"]:
            raise UpdateError(f"{rel} does not match its signed checksum")
        seen.add(rel)
    missing = sorted(set(expected) - seen)
    if missing:
        raise UpdateError(f"{len(missing)} signed file(s) are missing, first {missing[0]}")
    portal = manifest.get("staff_portal")
    if portal is not None:
        # Every file is already proved against the signed manifest, so the checksum is worked out from the manifest's entries.
        prefix = STAFF_PORTAL + "/"
        lines = sorted(
            (spec["path"][len(prefix):].encode("utf-8"), spec["sha256"])
            for spec in manifest["files"]
            if spec["path"].startswith(prefix) and spec["path"] != prefix + STAFF_PORTAL_INFO
        )
        digest = hashlib.sha256()
        for rel_bytes, file_sha in lines:
            digest.update(file_sha.encode("ascii") + b"  " + rel_bytes + b"\n")
        if digest.hexdigest() != portal["tree_sha256"]:
            raise UpdateError("the staff portal's files do not match the portal version the package names")
    return Package(package_dir, manifest)


def _extract_tar(tar_path: str, dest: str) -> None:
    """Plain files and folders only, all inside `dest`: a link, a device or a path that escapes is a refusal."""
    with tarfile.open(tar_path, "r:") as tar:
        for member in tar.getmembers():
            name = member.name.rstrip("/")
            _safe_relpath(name)
            if not (member.isfile() or member.isdir()):
                raise UpdateError(f"{name} in the tar is not a plain file or folder")
            target = os.path.join(dest, *name.split("/"))
            if member.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise UpdateError(f"{name} in the tar cannot be read")
            with source, open(target, "xb") as out:
                shutil.copyfileobj(source, out, _CHUNK)


# ─────────────────────────────────────────────────────────────────────────── the hospital host


class Host:
    """The update folder on the hospital host: trusted keys, staged packages, installed releases and the state record.

        ROOT/trusted_update_keys.json   public keys only (root-owned, not group- or world-writable)
        ROOT/staged/<version>/          verified packages waiting for IT
        ROOT/releases/<version>/        installed releases; the one before the current is kept for rollback
        ROOT/current, ROOT/previous     symlinks into releases/
        ROOT/state.json, status.json    what was installed when and by whom; the last status read
    """

    def __init__(
        self,
        root: str,
        *,
        run: Callable[..., "subprocess.CompletedProcess[bytes]"] = subprocess.run,
        today: Optional[Callable[[], _dt.date]] = None,
        environ: Optional[Dict[str, str]] = None,
    ) -> None:
        self.root = os.path.abspath(root)
        self._run = run
        self._today = today or (lambda: _dt.datetime.now(_dt.timezone.utc).date())
        self.env = dict(os.environ if environ is None else environ)
        for name in ("staged", "releases", "inbox"):
            os.makedirs(os.path.join(self.root, name), exist_ok=True)

    # ── paths and records

    def _path(self, *parts: str) -> str:
        return os.path.join(self.root, *parts)

    def state(self) -> Dict[str, Any]:
        path = self._path(STATE_NAME)
        return _read_json(path) if os.path.exists(path) else {"history": []}

    def _release_manifest(self, link: str) -> Optional[Dict[str, Any]]:
        path = self._path(link)
        if not os.path.islink(path):
            return None
        return _read_json(os.path.join(path, MANIFEST_NAME))

    def highest_release_installed(self) -> int:
        """The high-water mark: the highest release number ever installed here, kept across rollbacks."""
        numbers = [int(event["release_number"]) for event in self.state()["history"] if event["event"] == "installed"]
        current = self.current()
        if current is not None:
            numbers.append(int(current["release_number"]))
        return max(numbers, default=0)

    def current(self) -> Optional[Dict[str, Any]]:
        return self._release_manifest("current")

    def previous(self) -> Optional[Dict[str, Any]]:
        return self._release_manifest("previous")

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        import fcntl

        with open(self._path("lock"), "w") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise UpdateError("another update or rollback is running on this host") from None
            yield

    # ── receiving packages

    def stage(self, source: str) -> Package:
        """Verifies a package (a folder or a .tar) and keeps it under staged/. Installs nothing."""
        registry = load_registry(self.root)
        work = tempfile.mkdtemp(prefix=".stage-", dir=self._path("staged"))
        try:
            unpacked = os.path.join(work, "package")
            if os.path.isdir(source):
                # symlinks=True copies a link as a link (never its target), so the verification below sees and refuses it
                shutil.copytree(source, unpacked, symlinks=True)
            else:
                os.makedirs(unpacked)
                _extract_tar(source, unpacked)
            package = verify_package(unpacked, registry)
            final = self._path("staged", package.version)
            if os.path.exists(final):
                raise UpdateError(f"version {package.version} is already staged")
            os.replace(unpacked, final)
            return Package(final, package.manifest)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def fetch(self, name: str, *, opener: Optional[Callable[..., Any]] = None) -> Package:
        """For a site that allows one outgoing address: download `name` from the approved base URL, then stage it."""
        base = self.env.get(SOURCE_URL_ENV, "")
        parsed = urllib.parse.urlsplit(base)
        if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment or "@" in parsed.netloc:
            raise UpdateError(f"{SOURCE_URL_ENV} must be the approved https address (no user, query or fragment)")
        if not _FETCH_NAME_RE.match(name):
            raise UpdateError(f"{name!r} is not a package file name (letters, digits, '.', '_', '-', ending .tar)")
        url = base.rstrip("/") + "/" + name
        target = self._path("inbox", name)
        if opener is None:
            import ssl

            context = ssl.create_default_context(cafile=self.env.get(SOURCE_CA_ENV) or None)
            handler = urllib.request.HTTPSHandler(context=context)
            opener = urllib.request.build_opener(handler, _NoRedirect).open
        tmp = target + ".part"
        try:
            with opener(url, timeout=60) as response, open(tmp, "wb") as out:
                shutil.copyfileobj(response, out, _CHUNK)
            os.replace(tmp, target)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.remove(tmp)
        return self.stage(target)

    def staged(self) -> List[Package]:
        found = []
        for name in sorted(os.listdir(self._path("staged"))):
            path = self._path("staged", name)
            if name.startswith(".") or not os.path.isfile(os.path.join(path, MANIFEST_NAME)):
                continue
            found.append(Package(path, _read_json(os.path.join(path, MANIFEST_NAME))))
        return sorted(found, key=lambda package: package.release_number)

    # ── installing

    def _command(self, env_name: str, override: Optional[str]) -> Optional[List[str]]:
        value = override if override is not None else self.env.get(env_name, "")
        return shlex.split(value) if value.strip() else None

    def _check_idle(self, idle_check: Optional[str], skip_idle_check: bool) -> None:
        if skip_idle_check:
            return
        command = self._command(IDLE_CHECK_ENV, idle_check)
        if command is None:
            raise UpdateError(
                f"no idle check is set ({IDLE_CHECK_ENV}): set a command that exits 0 only when no analysis is running, "
                "or pass --skip-idle-check after checking by hand"
            )
        if self._run(command, check=False).returncode != 0:
            raise UpdateError("the idle check says an analysis is running: try again at a quiet time")

    def _activate_release(self, release_dir: str, activate: Optional[str], health_check: Optional[str]) -> None:
        env = dict(self.env, GEPER_RELEASE_DIR=release_dir)
        docker = self._command(DOCKER_ENV, None) or ["docker"]
        images = os.path.join(release_dir, PAYLOAD_DIR, "images")
        if os.path.isdir(images):
            for name in sorted(os.listdir(images)):
                if name.endswith(".tar") and self._run([*docker, "load", "-i", os.path.join(images, name)], check=False, env=env).returncode != 0:
                    raise UpdateError(f"docker load failed for {name}")
        for env_name, override, what in ((ACTIVATE_ENV, activate, "activation"), (HEALTH_CHECK_ENV, health_check, "health check")):
            command = self._command(env_name, override)
            if command is not None and self._run(command, check=False, env=env).returncode != 0:
                raise UpdateError(f"the {what} command failed")

    def _switch(self, link: str, release_dir: Optional[str]) -> None:
        path = self._path(link)
        if release_dir is None:
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)
            return
        tmp = f"{path}.new-{os.getpid()}"
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp)
        os.symlink(os.path.relpath(release_dir, self.root), tmp)
        os.replace(tmp, path)

    def _record(self, event: str, manifest: Dict[str, Any], **extra: Any) -> None:
        state = self.state()
        state["history"].append(
            {
                "event": event,
                "version": manifest["version"],
                "release_number": manifest["release_number"],
                "kind": manifest["kind"],
                "at": _iso(_now()),
                "by": _user(),
                **extra,
            }
        )
        _write_json(self._path(STATE_NAME), state)

    def install(
        self,
        version: str,
        *,
        confirm: bool,
        idle_check: Optional[str] = None,
        skip_idle_check: bool = False,
        activate: Optional[str] = None,
        health_check: Optional[str] = None,
    ) -> Package:
        if not confirm:
            raise UpdateError("install changes the running system: pass --confirm")
        with self._lock():
            staged_path = self._path("staged", version)
            if not os.path.isdir(staged_path):
                raise UpdateError(f"version {version} is not staged")
            package = verify_package(staged_path, load_registry(self.root))  # checked again: the disk may have changed since staging
            current = self.current()
            highest = self.highest_release_installed()
            if package.release_number <= highest:
                raise UpdateError(
                    f"{package.version} (release {package.release_number}) is not newer than release {highest}, already "
                    "installed here; an older signed package is never installed again (to go back use rollback)"
                )
            base_dir = None
            if package.kind == KIND_SECURITY:
                base = self._full_release_of(current)
                if base is None or base["version"] != package.manifest["base_version"]:
                    raise UpdateError(
                        f"this security package applies to {package.manifest['base_version']}, which is not the installed release"
                    )
                base_dir = self._path("releases", base["version"])
            self._check_idle(idle_check, skip_idle_check)
            release_dir = self._path("releases", package.version)
            if os.path.exists(release_dir):
                raise UpdateError(f"releases/{package.version} already exists")
            tmp_dir = release_dir + ".tmp"
            shutil.rmtree(tmp_dir, ignore_errors=True)
            shutil.copytree(package.path, tmp_dir, symlinks=True)
            # QA round 1: the copy is what gets installed, so the copy is what is verified; nothing can change between
            # this check and the switch below except under releases/, which only this locked process writes.
            # QA round 2: and the copy must be the very package checked above (same signed manifest): otherwise an older, also
            # genuinely signed package swapped into staged/ in between would be installed under this version's name, past the
            # "never install an older release again" rule.
            try:
                copied = verify_package(tmp_dir, load_registry(self.root))
                if _canonical(copied.manifest) != _canonical(package.manifest):
                    raise UpdateError(f"staged/{version} changed while it was being installed: stage it again")
            except UpdateError:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise
            if base_dir is not None:
                for component in REUSED_FROM_BASE:
                    if os.path.lexists(os.path.join(tmp_dir, PAYLOAD_DIR, component)):
                        continue  # this security package carries its own (a staff portal fix)
                    if not os.path.isdir(os.path.join(base_dir, PAYLOAD_DIR, component)):
                        continue  # a full release made before the staff portal travelled in packages
                    os.symlink(
                        os.path.relpath(os.path.join(base_dir, PAYLOAD_DIR, component), os.path.join(tmp_dir, PAYLOAD_DIR)),
                        os.path.join(tmp_dir, PAYLOAD_DIR, component),
                    )
                _write_json(os.path.join(tmp_dir, "base_release.json"), {"base_version": base["version"]})
            os.replace(tmp_dir, release_dir)
            old_current = os.path.realpath(self._path("current")) if current is not None else None
            self._switch("current", release_dir)
            try:
                self._activate_release(release_dir, activate, health_check)
            except UpdateError as failure:
                self._switch("current", old_current)
                restored = "nothing was installed before"
                if old_current is not None:
                    try:
                        self._activate_release(old_current, activate, health_check)
                        restored = f"{current['version']} is running again"
                    except UpdateError as second:
                        restored = f"{current['version']} is switched back but did not start cleanly ({second})"
                self._record("install_failed", package.manifest, reason=str(failure))
                raise UpdateError(f"install of {package.version} failed ({failure}); rolled back: {restored}") from None
            if old_current is not None:
                self._switch("previous", old_current)
            self._record("installed", package.manifest)
            shutil.rmtree(staged_path, ignore_errors=True)
            return Package(release_dir, package.manifest)

    def rollback(
        self,
        *,
        confirm: bool,
        idle_check: Optional[str] = None,
        skip_idle_check: bool = False,
        activate: Optional[str] = None,
        health_check: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not confirm:
            raise UpdateError("rollback changes the running system: pass --confirm")
        with self._lock():
            current, previous = self.current(), self.previous()
            if current is None or previous is None:
                raise UpdateError("there is no earlier release kept to roll back to")
            self._check_idle(idle_check, skip_idle_check)
            current_dir = os.path.realpath(self._path("current"))
            previous_dir = os.path.realpath(self._path("previous"))
            self._switch("current", previous_dir)
            try:
                self._activate_release(previous_dir, activate, health_check)
            except UpdateError as failure:
                self._switch("current", current_dir)
                with contextlib.suppress(UpdateError):
                    self._activate_release(current_dir, activate, health_check)
                raise UpdateError(f"rollback to {previous['version']} failed ({failure}); {current['version']} is back") from None
            self._switch("previous", None)  # one step back only: the release rolled away from stays on disk, unlinked
            self._record("rolled_back", previous, from_version=current["version"])
            return previous

    def _full_release_of(self, manifest: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if manifest is None:
            return None
        if manifest["kind"] == KIND_FULL:
            return manifest
        base_file = os.path.join(self._path("releases", manifest["version"]), "base_release.json")
        base_version = _read_json(base_file)["base_version"]
        return _read_json(self._path("releases", base_version, MANIFEST_NAME))

    # ── what the admin sees

    def status(self) -> Dict[str, Any]:
        current = self.current()
        full = self._full_release_of(current)
        max_age = _max_age(self.env)
        today = self._today()
        data_date = (full or {}).get("data_released_on")
        age = (today - _dt.date.fromisoformat(data_date)).days if data_date else None
        if age is None:
            data_state = "unknown"
        elif age >= max_age:
            data_state = "too_old"
        elif age >= max_age - WARN_DAYS_BEFORE_LIMIT:
            data_state = "ageing"
        else:
            data_state = "current"
        installed_number = self.highest_release_installed()
        waiting = [package for package in self.staged() if package.release_number > installed_number]
        installs = [event for event in self.state()["history"] if event["event"] == "installed"]
        report = {
            "installed": None
            if current is None
            else {
                "version": current["version"],
                "release_number": current["release_number"],
                "kind": current["kind"],
                "base_version": current.get("base_version"),
                "installed_at": installs[-1]["at"] if installs else None,
                # the portal this release serves at /staff/: its own, or (a security package without one) its full release's
                "staff_portal_version": (current.get("staff_portal") or (full or {}).get("staff_portal") or {}).get("version"),
            },
            "rollback_available": self.previous() is not None,
            "data": {
                "released_on": data_date,
                "age_days": age,
                "max_age_days": max_age,
                "state": data_state,
            },
            "waiting_to_install": [
                {"version": p.version, "kind": p.kind, "urgent": bool(p.manifest.get("urgent")), "notes": p.manifest.get("notes", "")}
                for p in waiting
            ],
            "urgent_update_waiting": any(p.manifest.get("urgent") for p in waiting),
            "checked_at": _iso(_now()),
        }
        _write_json(self._path(STATUS_NAME), report)
        return report


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The approved address is the only one: a redirect elsewhere is refused, not followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102, ANN001
        raise UpdateError(f"the update source redirected (HTTP {code}); only the approved address is used")


def _user() -> str:
    with contextlib.suppress(Exception):
        return getpass.getuser()
    return "unknown"


def _max_age(env: Dict[str, str]) -> int:
    value = env.get(MAX_AGE_ENV, "")
    try:
        days = int(value) if value else DEFAULT_MAX_AGE_DAYS
    except ValueError:
        raise UpdateError(f"{MAX_AGE_ENV} must be a whole number of days") from None
    if days < 1:
        raise UpdateError(f"{MAX_AGE_ENV} must be at least 1")
    return days


def format_status(report: Dict[str, Any]) -> str:
    lines = []
    installed = report["installed"]
    if installed is None:
        lines.append("Installed: nothing yet")
    else:
        lines.append(f"Installed: {installed['version']} ({installed['kind']}), installed {installed['installed_at'] or 'unknown'}")
        if installed.get("staff_portal_version"):
            lines.append(f"Staff portal: {installed['staff_portal_version']}")
    data = report["data"]
    words = {
        "current": "current",
        "ageing": "getting old: install the next monthly package soon",
        "too_old": "TOO OLD: analyses that need it are refused until a newer package is installed",
        "unknown": "unknown",
    }
    if data["released_on"]:
        lines.append(f"Data: released {data['released_on']}, {data['age_days']} days old (limit {data['max_age_days']}), {words[data['state']]}")
    else:
        lines.append("Data: no release date recorded")
    for package in report["waiting_to_install"]:
        flag = " URGENT" if package["urgent"] else ""
        lines.append(f"Waiting to install:{flag} {package['version']} ({package['kind']}) {package['notes']}".rstrip())
    lines.append(f"Rollback available: {'yes' if report['rollback_available'] else 'no'}")
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────── command line


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="update_package.py", description="Signed offline update packages for GEPER.")
    sub = parser.add_subparsers(dest="command", required=True)

    def host_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--root", default=os.environ.get(ROOT_ENV), help=f"the host's update folder (or {ROOT_ENV})")

    def change_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--confirm", action="store_true", help="required: this changes the running system")
        p.add_argument("--idle-check", help=f"command that exits 0 only when no analysis runs (or {IDLE_CHECK_ENV})")
        p.add_argument("--skip-idle-check", action="store_true", help="only after checking by hand that nothing runs")
        p.add_argument("--activate", help=f"command that starts the release in $GEPER_RELEASE_DIR (or {ACTIVATE_ENV})")
        p.add_argument("--health-check", help=f"command that exits 0 when GEPER works (or {HEALTH_CHECK_ENV})")

    p = sub.add_parser("build", help="(Geper) make an unsigned package from a payload folder")
    p.add_argument("--payload", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--release-number", type=int, required=True)
    p.add_argument("--kind", choices=(KIND_FULL, KIND_SECURITY), required=True)
    p.add_argument("--base-version")
    p.add_argument("--urgent", action="store_true")
    p.add_argument("--notes", default="")
    p.add_argument(
        "--staff-portal-pin",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deployment", "staff-portal", "PORTAL_RELEASE"),
        help="the pin payload/staff-portal must match (default: deployment/staff-portal/PORTAL_RELEASE in this checkout)",
    )

    p = sub.add_parser("sign", help="(Geper) sign a package: --signer-cmd for production, --key-file for rehearsals")
    p.add_argument("package")
    p.add_argument("--key-id", required=True)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--signer-cmd")
    group.add_argument("--key-file")

    p = sub.add_parser("pack", help="(Geper) write the signed package as one .tar")
    p.add_argument("package")
    p.add_argument("--out", required=True)

    p = sub.add_parser("keygen", help="make a REHEARSAL key pair (never the production key)")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--key-id", required=True)

    p = sub.add_parser("verify", help="check a package against the host's trusted keys, changing nothing")
    host_args(p)
    p.add_argument("package")

    p = sub.add_parser("stage", help="verify a package (folder or .tar) and keep it ready to install")
    host_args(p)
    p.add_argument("package")

    p = sub.add_parser("fetch", help=f"download a package from the approved address ({SOURCE_URL_ENV}) and stage it")
    host_args(p)
    p.add_argument("name")

    p = sub.add_parser("install", help="install a staged version (IT runs this at a quiet time)")
    host_args(p)
    p.add_argument("version")
    change_args(p)

    p = sub.add_parser("rollback", help="go back to the release kept before the current one")
    host_args(p)
    change_args(p)

    p = sub.add_parser("status", help="installed version, data age and anything waiting to install")
    host_args(p)
    p.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "build":
            package = build_package(
                args.payload,
                args.out,
                version=args.version,
                release_number=args.release_number,
                kind=args.kind,
                base_version=args.base_version,
                urgent=args.urgent,
                notes=args.notes,
                staff_portal_pin=args.staff_portal_pin,
            )
            print(f"built {package.version} ({package.kind}, {len(package.manifest['files'])} files); now sign it")
        elif args.command == "sign":
            signer = CommandSigner(args.signer_cmd, args.key_id) if args.signer_cmd else FileKeySigner(args.key_file, args.key_id)
            sign_package(args.package, signer)
            print(f"signed with key {args.key_id}")
        elif args.command == "pack":
            pack_package(args.package, args.out)
            print(f"wrote {args.out}")
        elif args.command == "keygen":
            entry = generate_rehearsal_key(args.out_dir, args.key_id)
            print(json.dumps({"keys": [entry]}, indent=2))
        else:
            if not args.root:
                raise UpdateError(f"name the host's update folder with --root or {ROOT_ENV}")
            if args.command == "verify":
                package = verify_package(args.package, load_registry(args.root))
                print(f"OK: {package.version} ({package.kind}) is signed by a trusted key and every file matches")
            else:
                host = Host(args.root)
                if args.command == "stage":
                    package = host.stage(args.package)
                    print(f"staged {package.version} ({package.kind}); install it with: install {package.version} --confirm")
                elif args.command == "fetch":
                    package = host.fetch(args.name)
                    print(f"downloaded and staged {package.version} ({package.kind}); nothing was installed")
                elif args.command in ("install", "rollback"):
                    options = dict(
                        confirm=args.confirm,
                        idle_check=args.idle_check,
                        skip_idle_check=args.skip_idle_check,
                        activate=args.activate,
                        health_check=args.health_check,
                    )
                    if args.command == "install":
                        package = host.install(args.version, **options)
                        print(f"installed {package.version}; the release before it is kept for rollback")
                    else:
                        manifest = host.rollback(**options)
                        print(f"rolled back to {manifest['version']}")
                elif args.command == "status":
                    report = host.status()
                    print(json.dumps(report, indent=2) if args.json else format_status(report))
    except UpdateError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
