"""QA round 1: every backup file is encrypted under its own derived key, so no two files can reuse a (key, nonce) pair; GEPBK1 files still restore."""

import io
import os
import secrets
import struct

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from clinical import backup_tool as bt
from clinical.backup_tool import BackupError

KEY = bytes(range(32))


def _enc(data: bytes) -> bytes:
    out = io.BytesIO()
    bt.encrypt_stream(io.BytesIO(data), out, KEY)
    return out.getvalue()


def _dec(blob: bytes, key: bytes = KEY) -> bytes:
    return b"".join(bt.decrypt_stream(io.BytesIO(blob), key))


def _legacy_enc(data: bytes, key: bytes = KEY, prefix: bytes = b"\x01\x02\x03\x04") -> bytes:
    """The GEPBK1 writer as it was before QA round 1 (the backup key used directly, a 4-byte random nonce prefix)."""
    header = bt.LEGACY_MAGIC + prefix + bytes.fromhex(bt.fingerprint(key))
    aead, out, index = AESGCM(key), [header], 0
    chunks = [data[i : i + bt.CHUNK_BYTES] for i in range(0, len(data), bt.CHUNK_BYTES)] or [b""]
    for index, chunk in enumerate(chunks):
        final = index == len(chunks) - 1
        sealed = aead.encrypt(prefix + struct.pack(">Q", index), chunk, header + struct.pack(">QB", index, 1 if final else 0))
        out.append(struct.pack(">I", len(sealed)) + sealed)
    return b"".join(out)


def test_new_files_are_gepbk2_with_a_32_byte_salt():
    blob = _enc(b"dump")
    assert blob.startswith(b"GEPBK2\n") and bt._HEADER_LEN == 7 + 32 + 8


def test_two_files_with_the_same_nonces_still_never_share_a_keystream(monkeypatch):
    """Under GEPBK1 two files whose 4-byte prefixes collided reused every (key, nonce) pair. Force that here: same data, same nonces."""
    data = os.urandom(5000)
    a, b = _enc(data), _enc(data)
    body_a, body_b = a[bt._HEADER_LEN :], b[bt._HEADER_LEN :]
    assert body_a != body_b  # same plaintext and same (zero-prefix) nonces, different ciphertext: the per-file keys differ
    assert _dec(a) == _dec(b) == data


def test_the_file_key_is_not_the_backup_key():
    salt = secrets.token_bytes(32)
    assert bt._file_key(KEY, salt) != KEY
    assert bt._file_key(KEY, salt) == bt._file_key(KEY, salt)
    assert bt._file_key(KEY, salt) != bt._file_key(KEY, secrets.token_bytes(32))


def test_an_altered_salt_fails_authentication():
    blob = bytearray(_enc(b"x" * 100))
    blob[len(bt.MAGIC)] ^= 1
    with pytest.raises(BackupError, match="authentication"):
        _dec(bytes(blob))


@pytest.mark.parametrize("size", [0, 10, bt.CHUNK_BYTES + 3])
def test_an_existing_gepbk1_backup_still_restores(size):
    data = os.urandom(size)
    assert _dec(_legacy_enc(data)) == data


def test_a_gepbk1_backup_with_the_wrong_key_is_named_as_such():
    with pytest.raises(BackupError, match="not the key"):
        _dec(_legacy_enc(b"x"), bytes(range(1, 33)))


def test_an_unknown_header_is_refused():
    with pytest.raises(BackupError, match="bad header"):
        _dec(b"GEPBK9\n" + bytes(60))
