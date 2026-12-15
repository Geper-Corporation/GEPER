"""
shared/staff_portal_release.py
──────────────────────────────

THE HOSPITAL STAFF PORTAL THAT GEPER SERVES AT /staff/ (docs/STAFF_PORTAL_DEPLOYMENT.md).

The staff portal's code lives in its own repository (Geper-Corporation/geper-hospital-portal). Each release there publishes its
built static files as one `.tar.gz`. GEPER names exactly ONE of those releases in `deployment/staff-portal/PORTAL_RELEASE`:

    repository = Geper-Corporation/geper-hospital-portal
    release = v0.3.0 sha256:<64 hex characters>

Moving GEPER to a new portal version is a change to that one `release` line, reviewed like any other change.

THE CHECKSUM IS OF THE FILES, NOT OF THE ARCHIVE. `tree_digest()` hashes every file of the built portal (by path and content,
in a fixed order), leaving out only `portal-release.json`, which carries the digest itself. The portal's release workflow
computes the same digest and prints the pin line, so the same check holds for the downloaded archive (cloud deploy), for the
files inside a signed offline update package (shared/update_package.py) and for the folder nginx serves (the `verify` step
that runs before nginx starts). The definition, so another implementation can match it byte for byte:

    for every regular file except ./portal-release.json, sorted by its path relative to the folder (UTF-8 bytes, `/`):
        line = sha256(file content) as lower-case hex + two spaces + relative path + "\n"
    digest = sha256(all lines joined)

COMMANDS (stdlib only, Python 3.10+; nothing else from this repository is imported):

    python3 -I shared/staff_portal_release.py show                  # what the pin names
    python3 -I shared/staff_portal_release.py fetch --out DIR       # download the pinned release, check it, unpack it
        # a private portal repository: set GEPER_STAFF_PORTAL_TOKEN to a read-only token for it (never printed or logged)
    python3 -I shared/staff_portal_release.py fetch --out DIR --from-file portal.tar.gz   # same, from a file you copied
    python3 -I shared/staff_portal_release.py verify DIR            # DIR is exactly the pinned release, or exit 1
    python3 -I shared/staff_portal_release.py digest DIR            # print the tree digest of a built folder

Every check is a refusal, never a default: an unpinned release, a checksum that differs, a version that differs, a link, a
device file, an absolute path or `..` in the archive, a missing index.html or more than the size limits refuses the whole
release and writes nothing where it would be served.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

RELEASE_INFO_NAME = "portal-release.json"
RELEASE_INFO_FORMAT = "geper-staff-portal/v1"
DEFAULT_PIN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deployment", "staff-portal", "PORTAL_RELEASE")
SOURCE_URL_ENV = "GEPER_STAFF_PORTAL_SOURCE_URL"  # a mirror: <url>/<version>/<asset> instead of GitHub's release download
TOKEN_ENV = "GEPER_STAFF_PORTAL_TOKEN"  # a read-only GitHub token, needed once the portal repository is private
GITHUB_API = "https://api.github.com"
MAX_RELEASE_JSON_BYTES = 1024 * 1024
UNPINNED = "unpinned"
MAX_FILES = 5000
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_CHUNK = 1024 * 1024

_VERSION_RE = re.compile(r"^v\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?$")
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class PortalReleaseError(Exception):
    """Every refusal. The message says what was wrong, in words an installer can act on."""


@dataclass(frozen=True)
class Pin:
    repository: str
    version: str
    tree_sha256: str

    @property
    def asset_name(self) -> str:
        return asset_name(self.version)


def asset_name(version: str) -> str:
    return f"geper-hospital-portal-{version}.tar.gz"


# ───────────────────────────────────────────────────────────── the pin


def parse_pin(text: str) -> Pin:
    values: Dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or key not in ("repository", "release") or key in values:
            raise PortalReleaseError(f"line {number} of the pin is not `repository = ...` or `release = ...` (each once)")
        values[key] = value
    repository = values.get("repository", "")
    if not _REPOSITORY_RE.match(repository):
        raise PortalReleaseError("the pin names no valid repository (owner/name)")
    release = values.get("release", "")
    if release == UNPINNED or not release:
        raise PortalReleaseError(
            "no staff portal release is pinned yet: set `release = vX.Y.Z sha256:<digest>` in deployment/staff-portal/PORTAL_RELEASE "
            "(the portal's release notes print that line)"
        )
    parts = release.split()
    if len(parts) != 2 or not _VERSION_RE.match(parts[0]) or not parts[1].startswith("sha256:") or not _SHA_RE.match(parts[1][7:]):
        raise PortalReleaseError("the pinned release must read `vX.Y.Z sha256:<64 lower-case hex characters>`")
    return Pin(repository, parts[0], parts[1][7:])


def load_pin(path: str) -> Pin:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return parse_pin(handle.read())
    except FileNotFoundError:
        raise PortalReleaseError(f"no pin file at {path}") from None


# ───────────────────────────────────────────────────────────── the digest


def _walk(root: str) -> Iterator[Tuple[str, str]]:
    """(relative path, full path) of every regular file. Links, devices and sockets are refused, not skipped."""
    root_stat = os.lstat(root)
    if not stat.S_ISDIR(root_stat.st_mode):
        raise PortalReleaseError(f"{root} is not a folder (a link to one is refused too)")
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in sorted(dirs + files):
            full = os.path.join(current, name)
            mode = os.lstat(full).st_mode
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if stat.S_ISLNK(mode):
                raise PortalReleaseError(f"{rel} is a link; a portal release holds plain files only")
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise PortalReleaseError(f"{rel} is not a plain file")
            yield rel, full


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tree_digest(root: str) -> str:
    """The digest defined in the module docstring. Also counts and bounds the files, so an oversized tree is refused here."""
    entries: List[Tuple[bytes, str]] = []
    total = 0
    for rel, full in _walk(root):
        if rel == RELEASE_INFO_NAME:
            continue
        total += os.path.getsize(full)
        if len(entries) >= MAX_FILES or total > MAX_TOTAL_BYTES:
            raise PortalReleaseError(f"the portal is larger than allowed ({MAX_FILES} files, {MAX_TOTAL_BYTES} bytes)")
        entries.append((rel.encode("utf-8"), _sha256_file(full)))
    if not entries:
        raise PortalReleaseError(f"{root} holds no files")
    digest = hashlib.sha256()
    for rel_bytes, file_sha in sorted(entries):
        digest.update(file_sha.encode("ascii") + b"  " + rel_bytes + b"\n")
    return digest.hexdigest()


def read_release_info(root: str) -> Dict[str, str]:
    path = os.path.join(root, RELEASE_INFO_NAME)
    if not os.path.isfile(path) or os.path.islink(path):
        raise PortalReleaseError(f"{RELEASE_INFO_NAME} is missing: this is not a built portal release")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            info = json.load(handle)
    except (OSError, ValueError):
        raise PortalReleaseError(f"{RELEASE_INFO_NAME} is not valid JSON") from None
    if not isinstance(info, dict) or info.get("format") != RELEASE_INFO_FORMAT:
        raise PortalReleaseError(f"{RELEASE_INFO_NAME} is not a {RELEASE_INFO_FORMAT} file")
    for key in ("version", "tree_sha256"):
        if not isinstance(info.get(key), str):
            raise PortalReleaseError(f"{RELEASE_INFO_NAME} has no {key}")
    return info


def check_tree(root: str, pin: Optional[Pin]) -> Dict[str, str]:
    """The folder is a whole, untouched portal release (and, given a pin, exactly the pinned one). Returns its release info."""
    info = read_release_info(root)
    if not os.path.isfile(os.path.join(root, "index.html")):
        raise PortalReleaseError("the portal has no index.html at its top")
    actual = tree_digest(root)
    if actual != info["tree_sha256"]:
        raise PortalReleaseError(f"the portal's files do not match its own {RELEASE_INFO_NAME}: a file was changed, added or removed")
    if pin is not None:
        if info["version"] != pin.version:
            raise PortalReleaseError(f"this is portal {info['version']}, but GEPER pins {pin.version}")
        if actual != pin.tree_sha256:
            raise PortalReleaseError(f"portal {info['version']} does not match the checksum GEPER pins: refusing it")
    return info


# ───────────────────────────────────────────────────────────── fetching


def download_url(pin: Pin, environ: Optional[Dict[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    mirror = env.get(SOURCE_URL_ENV, "").strip()
    if mirror:
        if urllib.parse.urlsplit(mirror).scheme != "https":
            raise PortalReleaseError(f"{SOURCE_URL_ENV} must be an https:// address")
        return f"{mirror.rstrip('/')}/{pin.version}/{pin.asset_name}"
    return f"https://github.com/{pin.repository}/releases/download/{pin.version}/{pin.asset_name}"


_urlopen = urllib.request.urlopen  # replaced in tests, so nothing there touches the network


def _request(url: str, accept: Optional[str] = None, token: Optional[str] = None) -> urllib.request.Request:
    request = urllib.request.Request(url, headers={"User-Agent": "geper-staff-portal-fetch"})
    if accept:
        request.add_header("Accept", accept)
    if token:
        # Unredirected: GitHub answers an asset download with a redirect to signed storage, which must not get the token.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        request.add_unredirected_header("X-GitHub-Api-Version", "2022-11-28")
    return request


def private_asset_url(pin: Pin, token: str) -> str:
    """The API address of the pinned release's asset, for a private portal repository (GEPER_STAFF_PORTAL_TOKEN)."""
    if any(ch.isspace() for ch in token):
        raise PortalReleaseError(f"{TOKEN_ENV} must be one token with no spaces or line breaks")
    url = f"{GITHUB_API}/repos/{pin.repository}/releases/tags/{urllib.parse.quote(pin.version, safe='')}"
    try:
        with _urlopen(_request(url, "application/vnd.github+json", token), timeout=60) as response:  # noqa: S310 -- fixed https
            raw = response.read(MAX_RELEASE_JSON_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise PortalReleaseError(
            f"GitHub answered HTTP {error.code} for release {pin.version} of {pin.repository}: check that the release exists "
            f"and that {TOKEN_ENV} can read that repository"
        ) from None
    if len(raw) > MAX_RELEASE_JSON_BYTES:
        raise PortalReleaseError("GitHub's description of the release is larger than expected")
    try:
        assets = json.loads(raw.decode("utf-8")).get("assets") or []
    except (ValueError, AttributeError):
        raise PortalReleaseError("GitHub's description of the release could not be read") from None
    for asset in assets:
        if isinstance(asset, dict) and asset.get("name") == pin.asset_name and isinstance(asset.get("id"), int):
            return f"{GITHUB_API}/repos/{pin.repository}/releases/assets/{asset['id']}"
    raise PortalReleaseError(f"release {pin.version} of {pin.repository} has no file named {pin.asset_name}")


def _download(url: str, target: str, token: Optional[str] = None) -> None:
    request = _request(url, "application/octet-stream" if token else None, token)
    try:
        opened = _urlopen(request, timeout=60)  # noqa: S310 -- https only, checked above
    except urllib.error.HTTPError as error:
        raise PortalReleaseError(f"the download answered HTTP {error.code} ({url})") from None
    with opened as response, open(target, "wb") as out:
        if urllib.parse.urlsplit(response.geturl()).scheme != "https":
            raise PortalReleaseError("the download was redirected to a plain-http address")
        total = 0
        for chunk in iter(lambda: response.read(_CHUNK), b""):
            total += len(chunk)
            if total > MAX_ARCHIVE_BYTES:
                raise PortalReleaseError(f"the download is larger than {MAX_ARCHIVE_BYTES} bytes")
            out.write(chunk)


def safe_extract(archive: str, dest: str) -> None:
    """Unpacks plain files and folders only, all inside `dest`. Anything else refuses the whole archive."""
    if os.path.getsize(archive) > MAX_ARCHIVE_BYTES:
        raise PortalReleaseError(f"the archive is larger than {MAX_ARCHIVE_BYTES} bytes")
    try:
        tar = tarfile.open(archive, "r:gz")
    except (tarfile.TarError, OSError):
        raise PortalReleaseError("the archive is not a readable .tar.gz") from None
    with tar:
        members = tar.getmembers()
        if len(members) > MAX_FILES * 2:
            raise PortalReleaseError("the archive holds too many entries")
        total = 0
        for member in members:
            name = member.name
            while name.startswith("./"):
                name = name[2:]
            if name in ("", "."):
                continue
            parts = name.split("/")
            if name.startswith("/") or ".." in parts or "\\" in name:
                raise PortalReleaseError(f"the archive entry {member.name!r} would land outside the portal folder")
            if not (member.isfile() or member.isdir()):
                raise PortalReleaseError(f"the archive entry {member.name!r} is not a plain file or folder")
            total += member.size
            if total > MAX_TOTAL_BYTES:
                raise PortalReleaseError(f"the archive unpacks to more than {MAX_TOTAL_BYTES} bytes")
            target = os.path.join(dest, *[p for p in parts if p])
            if member.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise PortalReleaseError(f"the archive entry {member.name!r} cannot be read")
            with source, open(target, "xb") as out:
                shutil.copyfileobj(source, out, _CHUNK)
            os.chmod(target, 0o644)


def fetch(pin: Pin, out_dir: str, *, from_file: Optional[str] = None, replace: bool = False,
          environ: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Downloads (or reads) the pinned release, checks it whole, then puts it at `out_dir` in one rename."""
    out_dir = os.path.abspath(out_dir)
    if os.path.lexists(out_dir) and not replace:
        raise PortalReleaseError(f"{out_dir} already exists (pass --replace to swap it for the pinned release)")
    parent = os.path.dirname(out_dir)
    os.makedirs(parent, exist_ok=True)
    work = tempfile.mkdtemp(prefix=".staff-portal-", dir=parent)
    try:
        archive = os.path.join(work, "release.tar.gz")
        if from_file is not None:
            shutil.copyfile(from_file, archive)
        else:
            env = os.environ if environ is None else environ
            token = env.get(TOKEN_ENV, "").strip()
            if token and not env.get(SOURCE_URL_ENV, "").strip():
                _download(private_asset_url(pin, token), archive, token=token)
            else:
                _download(download_url(pin, environ), archive)
        unpacked = os.path.join(work, "tree")
        os.mkdir(unpacked)
        safe_extract(archive, unpacked)
        info = check_tree(unpacked, pin)
        os.chmod(unpacked, 0o755)
        for current, dirs, _files in os.walk(unpacked):
            for name in dirs:
                os.chmod(os.path.join(current, name), 0o755)
        old = None
        if os.path.lexists(out_dir):
            old = os.path.join(work, "previous")
            os.replace(out_dir, old)
        os.replace(unpacked, out_dir)
        return info
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ───────────────────────────────────────────────────────────── command line


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1] if __doc__ else None)
    parser.add_argument("--pin", default=DEFAULT_PIN_PATH, help="the pin file (default: deployment/staff-portal/PORTAL_RELEASE)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show", help="print what the pin names")
    p = sub.add_parser("fetch", help="download the pinned release, check it and unpack it")
    p.add_argument("--out", required=True)
    p.add_argument("--from-file", help="a release archive copied by hand, instead of downloading")
    p.add_argument("--replace", action="store_true", help="swap an existing folder for the pinned release")
    p = sub.add_parser("verify", help="exit 0 only if the folder is exactly the pinned release")
    p.add_argument("dir")
    p = sub.add_parser("digest", help="print the tree digest of a built portal folder")
    p.add_argument("dir")
    args = parser.parse_args(argv)
    try:
        if args.command == "digest":
            print(tree_digest(args.dir))
            return 0
        pin = load_pin(args.pin)
        if args.command == "show":
            print(f"{pin.repository} {pin.version} sha256:{pin.tree_sha256}")
            print(download_url(pin))
        elif args.command == "fetch":
            info = fetch(pin, args.out, from_file=args.from_file, replace=args.replace)
            print(f"staff portal {info['version']} is at {os.path.abspath(args.out)} and matches the pin")
        elif args.command == "verify":
            info = check_tree(args.dir, pin)
            print(f"staff portal {info['version']} matches the pin")
        return 0
    except PortalReleaseError as error:
        print(f"staff portal: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"staff portal: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    with contextlib.suppress(BrokenPipeError):
        sys.exit(main())
