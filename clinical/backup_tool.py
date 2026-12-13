"""
clinical/backup_tool.py
───────────────────────
QA audit BE-004: an encrypted, tamper-evident logical backup of the clinical database, and a restore that refuses to overwrite anything. OWNER: the database
administrator (the administrative DSN / PG* environment); no application role runs this.

  python -m clinical.backup_tool backup  --database NAME --out DIR     pg_dump -Fc, encrypted chunk by chunk, plus a manifest; prints counts and file names only
  python -m clinical.backup_tool verify  --file F.gepbk                decrypts and authenticates EVERY chunk and lists the dump's contents; writes nothing
  python -m clinical.backup_tool restore --file F.gepbk --into NEW_DB  decrypts to a private temp file, restores into a database that does NOT exist yet
  python -m clinical.backup_tool status  --dir DIR --max-age-hours N   exit 1 when the newest backup is older than N hours (N has no default: it is the
                                                                       operator's recovery-point decision, not a number this tool picks)

THE KEY. `GEPER_BACKUP_KEY_FILE` names a file holding a base64 32-byte key. The key is the operator's (custody, rotation, escrow and where it lives relative to the
backups are their decisions; a backup next to its own key protects nothing). It is never printed, never put on a command line and never written to the manifest;
the manifest holds a short fingerprint so a restore can say "this is the wrong key" instead of "corrupt". Generate one with `python -m clinical.backup_tool genkey
--out FILE` (mode 0600, refuses to overwrite).

THE FORMAT. Authenticated AES-256-GCM in 1 MiB chunks. Each file has its own AES key, derived with HKDF-SHA256 from the backup key and a random 32-byte salt kept in
the file header, and each chunk's nonce is a 4-byte zero prefix plus an 8-byte counter; its authenticated data binds the file
header, the chunk number and a final-chunk flag, so a flipped byte, a reordered chunk, a dropped chunk or a TRUNCATED file all fail authentication, not just a wrong key.
(The older rehearsal in `test_india_backup_restore.py` used unauthenticated CBC and needed a separate hash to detect tampering; this does not.)
QA round 1: the first format (GEPBK1) used the backup key directly with only a random 4-byte nonce prefix per file, so across many backups two files could share
a prefix (birthday bound: about 1 in 5 over five years of hourly backups) and reuse every (key, nonce) pair, which breaks GCM's confidentiality and integrity.
GEPBK2 files never share a key. GEPBK1 files are still read, so existing backups restore.

WHAT THIS DOES NOT DECIDE OR DO. It does not schedule itself, copy anything off the host, rotate or expire files, hold the key, or know the recovery-point and
recovery-time objectives: those are the operator's, and `docs/india_readiness/34_BACKUP_AND_RECOVERY_OPTIONS.md` lists the options and what is still pending. A backup
that has never been restored is not a backup: `verify` proves the file is intact and readable by pg_restore, and only a `restore` drill proves it recovers.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import secrets
import stat
import struct
import subprocess
import sys
import tempfile
from typing import BinaryIO, Dict, Iterator, Optional, Sequence

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEY_FILE_ENV = "GEPER_BACKUP_KEY_FILE"
MAGIC = b"GEPBK2\n"
LEGACY_MAGIC = b"GEPBK1\n"  # read only: the format written before QA round 1
CHUNK_BYTES = 1024 * 1024
_NONCE_PREFIX = 4
_SALT = 32
_FILE_KEY_INFO = b"geper-backup-file-key-v2"
_TAG = 16
SUFFIX = ".gepbk"
MANIFEST_SUFFIX = ".manifest.json"
_DB_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")


class BackupError(Exception):
    """A refusal or a failure, with a message that never contains key material or dump content."""


# the key -------------------------------------------------------------------------------------------------------------------------------------------


def generate_key_file(path: pathlib.Path) -> None:
    path = pathlib.Path(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # O_EXCL: never overwrite an existing key
    with os.fdopen(fd, "w") as handle:
        handle.write(base64.b64encode(secrets.token_bytes(32)).decode("ascii") + "\n")


def load_key(path: Optional[str] = None, environ: Optional[Dict[str, str]] = None) -> bytes:
    env = os.environ if environ is None else environ
    location = path or env.get(KEY_FILE_ENV, "")
    if not location:
        raise BackupError(f"no key: set {KEY_FILE_ENV} to a file holding the base64 backup key")
    p = pathlib.Path(location)
    try:
        mode = p.stat().st_mode
        raw = p.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        raise BackupError(f"the key file named by {KEY_FILE_ENV} could not be read") from None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise BackupError("the key file is readable by group or others; restrict it to the owner (chmod 600)")
    try:
        key = base64.b64decode(raw, validate=True)
    except ValueError:
        raise BackupError("the key file is not valid base64") from None
    if len(key) != 32:
        raise BackupError("the key must be 32 bytes (base64 of 32 bytes)")
    return key


def fingerprint(key: bytes) -> str:
    """A short, non-reversible tag so a restore can tell 'wrong key' from 'corrupt file'. Derived with a label so it is not the hash of the key itself."""
    return hashlib.sha256(b"geper-backup-key-fingerprint\0" + key).hexdigest()[:16]


# the stream ----------------------------------------------------------------------------------------------------------------------------------------


def _header(salt: bytes, key_fp: str) -> bytes:
    return MAGIC + salt + bytes.fromhex(key_fp)  # 7 + 32 + 8 bytes


_HEADER_LEN = len(MAGIC) + _SALT + 8
_LEGACY_HEADER_LEN = len(LEGACY_MAGIC) + _NONCE_PREFIX + 8
_ZERO_PREFIX = bytes(_NONCE_PREFIX)


def _file_key(key: bytes, salt: bytes) -> bytes:
    """The AES key of ONE backup file: never the backup key itself, so no two files ever share a (key, nonce) pair."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=_FILE_KEY_INFO).derive(key)


def _aad(header: bytes, index: int, final: bool) -> bytes:
    return header + struct.pack(">QB", index, 1 if final else 0)


def _nonce(prefix: bytes, index: int) -> bytes:
    return prefix + struct.pack(">Q", index)


def encrypt_stream(source: BinaryIO, sink: BinaryIO, key: bytes) -> Dict[str, object]:
    """Reads `source` to the end, writes the encrypted stream to `sink`. Returns {plaintext_bytes, chunks, ciphertext_sha256}."""
    salt = secrets.token_bytes(_SALT)
    header = _header(salt, fingerprint(key))
    aead = AESGCM(_file_key(key, salt))
    prefix = _ZERO_PREFIX
    digest = hashlib.sha256()
    sink.write(header)
    digest.update(header)
    total = chunks = 0
    current = source.read(CHUNK_BYTES)
    while True:
        following = source.read(CHUNK_BYTES) if current else b""
        final = not following
        sealed = aead.encrypt(_nonce(prefix, chunks), current, _aad(header, chunks, final))
        record = struct.pack(">I", len(sealed)) + sealed
        sink.write(record)
        digest.update(record)
        total += len(current)
        chunks += 1
        if final:
            break
        current = following
    return {"plaintext_bytes": total, "chunks": chunks, "ciphertext_sha256": digest.hexdigest()}


def decrypt_stream(source: BinaryIO, key: bytes) -> Iterator[bytes]:
    """Yields plaintext chunks, authenticating each. Raises BackupError on a wrong key, a damaged, reordered, extended or TRUNCATED stream."""
    magic = source.read(len(MAGIC))
    if magic == MAGIC:
        header = magic + source.read(_HEADER_LEN - len(magic))
        if len(header) != _HEADER_LEN:
            raise BackupError("not a GEPER backup file (bad header)")
        salt, key_fp = header[len(MAGIC) : len(MAGIC) + _SALT], header[len(MAGIC) + _SALT :]
        prefix = _ZERO_PREFIX
        file_key = _file_key(key, salt)
    elif magic == LEGACY_MAGIC:
        header = magic + source.read(_LEGACY_HEADER_LEN - len(magic))
        if len(header) != _LEGACY_HEADER_LEN:
            raise BackupError("not a GEPER backup file (bad header)")
        prefix, key_fp = header[len(MAGIC) : len(MAGIC) + _NONCE_PREFIX], header[len(MAGIC) + _NONCE_PREFIX :]
        file_key = key
    else:
        raise BackupError("not a GEPER backup file (bad header)")
    if key_fp.hex() != fingerprint(key):
        raise BackupError("this is not the key the backup was made with (key fingerprint differs)")
    aead = AESGCM(file_key)
    index = 0
    pending = source.read(4)
    if len(pending) != 4:
        raise BackupError("the backup is truncated (no data)")
    while True:
        (length,) = struct.unpack(">I", pending)
        if length < _TAG or length > CHUNK_BYTES + _TAG:
            raise BackupError("the backup is damaged (impossible chunk length)")
        sealed = source.read(length)
        if len(sealed) != length:
            raise BackupError("the backup is truncated (a chunk is incomplete)")
        pending = source.read(4)
        final = len(pending) == 0
        if not final and len(pending) != 4:
            raise BackupError("the backup is damaged (a partial chunk header)")
        try:
            yield aead.decrypt(_nonce(prefix, index), sealed, _aad(header, index, final))
        except InvalidTag:
            raise BackupError(
                f"chunk {index} failed authentication: the file was altered, reordered or truncated"
            ) from None
        index += 1
        if final:
            return


# the commands --------------------------------------------------------------------------------------------------------------------------------------


def _run(cmd: Sequence[str], **kw) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(list(cmd), capture_output=True, **kw)
    except FileNotFoundError:
        raise BackupError(f"{cmd[0]} is not installed on this machine") from None


def _pg_version(binary: str) -> str:
    done = _run([binary, "--version"])
    return done.stdout.decode().strip() if done.returncode == 0 else "unknown"


def create_backup(database: str, out_dir: pathlib.Path, key: bytes, now: Optional[dt.datetime] = None) -> pathlib.Path:
    """pg_dump -Fc into a private temp file, then encrypt it into `out_dir`. The plaintext dump never lands in `out_dir` and is removed afterwards."""
    now = now or dt.datetime.now(dt.timezone.utc)
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"geper-{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"
    target = out_dir / (name + SUFFIX)
    with tempfile.TemporaryDirectory(prefix="geper-backup-") as scratch:  # mode 0700
        plain = pathlib.Path(scratch) / "dump"
        done = _run(["pg_dump", "-Fc", "-Z0", "--no-password", "-d", database, "-f", str(plain)])
        if done.returncode != 0:
            raise BackupError("pg_dump failed: " + done.stderr.decode(errors="replace")[-300:].strip())
        with plain.open("rb") as src, target.open("wb") as sink:
            facts = encrypt_stream(src, sink, key)
    os.chmod(target, 0o600)
    manifest = {
        "format": MAGIC.strip().decode().lower(),  # gepbk2: matches the file header
        "created_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "file": target.name,
        "key_fingerprint": fingerprint(key),
        "pg_dump": _pg_version("pg_dump"),
        **facts,
    }
    (out_dir / (name + MANIFEST_SUFFIX)).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target


def verify_backup(path: pathlib.Path, key: bytes) -> Dict[str, object]:
    """Authenticates every chunk, then asks pg_restore to list the dump. Writes nothing outside a private temp directory."""
    chunks = total = 0
    with tempfile.TemporaryDirectory(prefix="geper-verify-") as scratch:
        plain = pathlib.Path(scratch) / "dump"
        with pathlib.Path(path).open("rb") as src, plain.open("wb") as out:
            for piece in decrypt_stream(src, key):
                out.write(piece)
                chunks += 1
                total += len(piece)
        if plain.read_bytes()[:5] != b"PGDMP":
            raise BackupError("the decrypted content is not a PostgreSQL custom-format dump")
        listing = _run(["pg_restore", "--list", str(plain)])
        if listing.returncode != 0:
            raise BackupError("pg_restore cannot read the dump: " + listing.stderr.decode(errors="replace")[-200:].strip())
        entries = sum(1 for line in listing.stdout.decode().splitlines() if line and not line.startswith(";"))
    return {"chunks": chunks, "plaintext_bytes": total, "dump_entries": entries}


def restore_backup(path: pathlib.Path, key: bytes, into: str) -> None:
    """Restores into a NEW database. Refuses when `into` already exists: an overwrite is a deliberate act of the DBA, not a side effect of this tool."""
    if not _DB_NAME.fullmatch(into):
        raise BackupError("the target database name must be letters, digits and underscores only (max 63)")
    exists = _run(["psql", "-X", "-At", "-d", "postgres", "-c", f"SELECT 1 FROM pg_database WHERE datname = '{into}'"])
    if exists.returncode != 0:
        raise BackupError("could not check the target server: " + exists.stderr.decode(errors="replace")[-200:].strip())
    if exists.stdout.decode().strip() == "1":
        raise BackupError(f"database {into!r} already exists; this tool restores only into a new database")
    created = _run(["createdb", into])
    if created.returncode != 0:
        raise BackupError("could not create the target database: " + created.stderr.decode(errors="replace")[-200:].strip())
    with tempfile.TemporaryDirectory(prefix="geper-restore-") as scratch:
        plain = pathlib.Path(scratch) / "dump"
        with pathlib.Path(path).open("rb") as src, plain.open("wb") as out:
            for piece in decrypt_stream(src, key):
                out.write(piece)
        # Through SQL, so ONE known client/server skew can be handled without hiding anything else: a pg_dump newer than the server (PostgreSQL 17+ against 16)
        # writes `SET transaction_timeout`, a setting the older server rejects. Only that line is dropped; every other statement must succeed (ON_ERROR_STOP).
        script = _run(["pg_restore", "--no-owner", "-f", "-", str(plain)])
        if script.returncode != 0:
            raise BackupError("pg_restore cannot read the dump: " + script.stderr.decode(errors="replace")[-300:].strip())
        kept = [ln for ln in script.stdout.decode().splitlines() if not ln.startswith("SET transaction_timeout")]
        done = _run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", into, "-f", "-"], input="\n".join(kept).encode(), timeout=3600)
        if done.returncode != 0:
            raise BackupError("the restore failed: " + done.stderr.decode(errors="replace")[-300:].strip())


def newest_backup_age_hours(directory: pathlib.Path, now: Optional[dt.datetime] = None) -> Optional[float]:
    now = now or dt.datetime.now(dt.timezone.utc)
    newest = None
    for manifest in pathlib.Path(directory).glob("*" + MANIFEST_SUFFIX):
        try:
            created = dt.datetime.strptime(json.loads(manifest.read_text(encoding="utf-8"))["created_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            if not (manifest.parent / (manifest.name[: -len(MANIFEST_SUFFIX)] + SUFFIX)).exists():
                continue  # a manifest whose backup file is gone is not a backup
        except (OSError, ValueError, KeyError):
            continue
        newest = created if newest is None or created > newest else newest
    return None if newest is None else (now - newest).total_seconds() / 3600.0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m clinical.backup_tool", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--database", required=True)
    b.add_argument("--out", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--file", required=True)
    r = sub.add_parser("restore")
    r.add_argument("--file", required=True)
    r.add_argument("--into", required=True)
    s = sub.add_parser("status")
    s.add_argument("--dir", required=True)
    s.add_argument("--max-age-hours", type=float, required=True)
    g = sub.add_parser("genkey")
    g.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "genkey":
            generate_key_file(pathlib.Path(args.out))
            print(f"key written to {args.out} (mode 0600). Keep it apart from the backups; the tool will not print it.")
            return 0
        if args.command == "status":
            age = newest_backup_age_hours(pathlib.Path(args.dir))
            if age is None:
                print("backup status: NO backup found", file=sys.stderr)
                return 1
            print(f"newest backup is {age:.1f} h old (limit {args.max_age_hours:g} h)")
            return 1 if age > args.max_age_hours else 0
        key = load_key()
        if args.command == "backup":
            target = create_backup(args.database, pathlib.Path(args.out), key)
            print(f"backup written: {target.name} ({target.stat().st_size} bytes); manifest alongside")
        elif args.command == "verify":
            result = verify_backup(pathlib.Path(args.file), key)
            print(f"verified: {result['chunks']} chunk(s) authenticated, {result['plaintext_bytes']} bytes, {result['dump_entries']} dump entries")
        else:
            restore_backup(pathlib.Path(args.file), key, args.into)
            print(f"restored into new database {args.into!r}; now run `python -m clinical.migrate --verify` and `clinical.maintenance verify-reports`")
    except BackupError as exc:
        print(f"clinical.backup_tool: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"clinical.backup_tool: a file could not be read or written ({type(exc).__name__}).", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
