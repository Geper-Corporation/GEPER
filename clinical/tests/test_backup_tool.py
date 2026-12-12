# ruff: noqa: F811
"""QA audit BE-004: the shipped backup tool. Encryption is authenticated (a flipped byte, a reordered or dropped chunk, a truncated file and a wrong key all fail),
the key never appears in output, a restore refuses to overwrite, and a backup of a real (synthetic) clinical database restores to an identical one.

Local, disposable cluster, synthetic data only. Not evidence about any production backup, schedule, off-site copy, retention or key custody."""

import datetime as dt
import hashlib
import io
import json
import os
import struct
import uuid

import pytest

from clinical import backup_tool as bt
from clinical.backup_tool import BackupError

KEY = bytes(range(32))
OTHER = bytes(range(1, 33))


def _enc(data: bytes, key: bytes = KEY) -> bytes:
    out = io.BytesIO()
    bt.encrypt_stream(io.BytesIO(data), out, key)
    return out.getvalue()


def _dec(blob: bytes, key: bytes = KEY) -> bytes:
    return b"".join(bt.decrypt_stream(io.BytesIO(blob), key))


class TestTheStream:
    @pytest.mark.parametrize("size", [0, 1, 1000, bt.CHUNK_BYTES - 1, bt.CHUNK_BYTES, bt.CHUNK_BYTES + 1, 3 * bt.CHUNK_BYTES + 7])
    def test_round_trip_at_every_chunk_boundary(self, size):
        data = os.urandom(size)
        assert _dec(_enc(data)) == data

    def test_the_ciphertext_does_not_contain_the_plaintext_and_differs_each_time(self):
        data = b"PGDMP admin@a.example " * 100
        blob = _enc(data)
        assert b"admin@a.example" not in blob and b"PGDMP" not in blob
        assert _enc(data) != blob  # a fresh nonce prefix every time

    def test_a_wrong_key_is_named_as_such(self):
        with pytest.raises(BackupError, match="not the key"):
            _dec(_enc(b"x" * 10), OTHER)

    def test_a_flipped_byte_anywhere_in_the_body_is_detected(self):
        blob = bytearray(_enc(os.urandom(2 * bt.CHUNK_BYTES + 5)))
        for position in (bt._HEADER_LEN + 10, len(blob) // 2, len(blob) - 1):
            damaged = bytearray(blob)
            damaged[position] ^= 0x01
            with pytest.raises(BackupError):
                _dec(bytes(damaged))

    def test_truncation_at_a_chunk_boundary_is_detected(self):
        blob = _enc(os.urandom(3 * bt.CHUNK_BYTES))
        first = bt._HEADER_LEN + 4 + bt.CHUNK_BYTES + bt._TAG
        with pytest.raises(BackupError, match="authentication|truncated"):
            _dec(blob[:first])  # whole first chunk kept, the rest dropped: still must not "succeed"
        with pytest.raises(BackupError):
            _dec(blob[:-5])
        with pytest.raises(BackupError):
            _dec(blob[: bt._HEADER_LEN])

    def test_reordered_chunks_are_detected(self):
        blob = _enc(os.urandom(2 * bt.CHUNK_BYTES + 100))
        body = blob[bt._HEADER_LEN :]
        size = 4 + bt.CHUNK_BYTES + bt._TAG
        swapped = blob[: bt._HEADER_LEN] + body[size : 2 * size] + body[:size] + body[2 * size :]
        with pytest.raises(BackupError, match="authentication"):
            _dec(swapped)

    def test_data_appended_after_the_end_is_detected(self):
        blob = _enc(b"abc")
        with pytest.raises(BackupError):
            _dec(blob + struct.pack(">I", 20) + b"\x00" * 20)

    def test_garbage_is_not_a_backup(self):
        with pytest.raises(BackupError, match="not a GEPER backup"):
            _dec(b"hello world, definitely not a backup")


class TestTheKey:
    def test_generate_then_load_and_never_overwrite(self, tmp_path):
        path = tmp_path / "k"
        bt.generate_key_file(path)
        assert oct(path.stat().st_mode & 0o777) == "0o600"
        assert len(bt.load_key(str(path))) == 32
        with pytest.raises(FileExistsError):
            bt.generate_key_file(path)

    def test_a_group_readable_key_file_is_refused(self, tmp_path):
        path = tmp_path / "k"
        bt.generate_key_file(path)
        os.chmod(path, 0o640)
        with pytest.raises(BackupError, match="readable by group"):
            bt.load_key(str(path))

    @pytest.mark.parametrize("content", ["not base64 !!", "QUJD"])  # invalid; valid base64 but 3 bytes
    def test_a_malformed_key_is_refused_without_echoing_it(self, tmp_path, content):
        path = tmp_path / "k"
        path.write_text(content)
        os.chmod(path, 0o600)
        with pytest.raises(BackupError) as excinfo:
            bt.load_key(str(path))
        assert content not in str(excinfo.value)

    def test_no_key_configured_says_which_variable(self):
        with pytest.raises(BackupError, match=bt.KEY_FILE_ENV):
            bt.load_key(None, {})

    def test_the_fingerprint_is_not_the_key_or_its_plain_hash(self):
        fp = bt.fingerprint(KEY)
        assert fp != hashlib.sha256(KEY).hexdigest()[:16] and KEY.hex() not in fp


class TestStatus:
    def _backup(self, directory, when):
        stem = f"geper-{when.strftime('%Y%m%dT%H%M%SZ')}-aaaaaa"
        (directory / (stem + bt.SUFFIX)).write_bytes(b"x")
        (directory / (stem + bt.MANIFEST_SUFFIX)).write_text(json.dumps({"created_utc": when.strftime("%Y-%m-%dT%H:%M:%SZ")}))

    def test_age_of_the_newest_backup_and_the_exit_code(self, tmp_path, capsys):
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self._backup(tmp_path, now - dt.timedelta(hours=30))
        self._backup(tmp_path, now - dt.timedelta(hours=3))
        assert 2.9 < bt.newest_backup_age_hours(tmp_path) < 3.1
        assert bt.main(["status", "--dir", str(tmp_path), "--max-age-hours", "4"]) == 0
        assert bt.main(["status", "--dir", str(tmp_path), "--max-age-hours", "2"]) == 1

    def test_no_backup_is_a_failure_and_a_manifest_without_its_file_does_not_count(self, tmp_path):
        assert bt.main(["status", "--dir", str(tmp_path), "--max-age-hours", "99"]) == 1
        (tmp_path / "geper-x.manifest.json").write_text(json.dumps({"created_utc": "2026-01-01T00:00:00Z"}))
        assert bt.newest_backup_age_hours(tmp_path) is None

    def test_the_limit_has_no_default(self, tmp_path):
        with pytest.raises(SystemExit):
            bt.main(["status", "--dir", str(tmp_path)])


# a real database ---------------------------------------------------------------------------------------------------------------------------------

from clinical.tests.onb_dao_support import Env, env  # noqa: E402,F401  (fixture)

DIGEST_SQL = "SELECT count(*), coalesce(md5(string_agg(t::text, '|' ORDER BY t::text)), 'empty') FROM {table} t"


def _pg_env(env_obj, monkeypatch):
    info = env_obj.conn.info
    monkeypatch.setenv("PGHOST", info.host)
    monkeypatch.setenv("PGPORT", str(info.port))
    monkeypatch.setenv("PGUSER", info.user)
    monkeypatch.setenv("PGPASSWORD", env_obj.conn.info.password or os.environ.get("PGPASSWORD", ""))
    return info.dbname


def _snapshot(connection):
    out = {}
    with connection.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")
        for (table,) in cur.fetchall():
            cur.execute(DIGEST_SQL.format(table=f'public."{table}"'))
            out[table] = cur.fetchone()
        cur.execute("SELECT relname, relrowsecurity FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' ORDER BY 1")
        out["__rls__"] = cur.fetchall()
        cur.execute("SELECT tablename, policyname, cmd FROM pg_policies WHERE schemaname = 'public' ORDER BY 1, 2")
        out["__policies__"] = cur.fetchall()
    return out


def test_a_backup_of_a_clinical_database_verifies_and_restores_identically(env, tmp_path, monkeypatch):
    import psycopg

    database = _pg_env(env, monkeypatch)
    org = env.org()
    marker = f"backup-marker-{uuid.uuid4().hex[:8]}@hospital.test"
    env.user(org, email=marker, roles=("Administrator",))

    keyfile = tmp_path / "key"
    bt.generate_key_file(keyfile)
    key = bt.load_key(str(keyfile))
    target = bt.create_backup(database, tmp_path / "backups", key)
    manifest = json.loads(next((tmp_path / "backups").glob("*.manifest.json")).read_text())

    # the file on disk is encrypted, private, and described by a manifest that holds no key
    blob = target.read_bytes()
    assert marker.encode() not in blob and b"PGDMP" not in blob[:32]
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    assert manifest["ciphertext_sha256"] == hashlib.sha256(blob).hexdigest()
    assert manifest["key_fingerprint"] == bt.fingerprint(key) and key.hex() not in json.dumps(manifest)
    assert not any(p.name == "dump" for p in (tmp_path / "backups").iterdir()), "the plaintext dump must never be left in the output directory"

    checked = bt.verify_backup(target, key)
    assert checked["dump_entries"] > 100 and checked["chunks"] >= 1
    with pytest.raises(BackupError):
        bt.verify_backup(target, OTHER)

    # tampering anywhere is caught by verify, before any restore
    damaged = tmp_path / "damaged.gepbk"
    raw = bytearray(blob)
    raw[len(raw) // 2] ^= 0xFF
    damaged.write_bytes(bytes(raw))
    with pytest.raises(BackupError, match="authentication"):
        bt.verify_backup(damaged, key)

    # restore into a NEW database; refuse an existing one
    restored_name = f"backup_tool_{uuid.uuid4().hex[:10]}"
    admin = psycopg.connect(_admin_dsn(env), autocommit=True)
    try:
        with pytest.raises(BackupError, match="already exists"):
            bt.restore_backup(target, key, database)
        bt.restore_backup(target, key, restored_name)
        restored = psycopg.connect(_admin_dsn(env, restored_name))
        try:
            env.conn.rollback()
            before, after = _snapshot(env.conn), _snapshot(restored)
        finally:
            restored.close()
        assert before.keys() == after.keys()
        assert not [k for k in before if before[k] != after[k]], "a table, an RLS flag or a policy differs after restore"
        assert before["users"][0] > 0 and len(before["__policies__"]) > 50
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{restored_name}" WITH (FORCE)')
        admin.close()


def _admin_dsn(env_obj, dbname=None):
    info = env_obj.conn.info
    parts = {"host": info.host, "port": info.port, "user": info.user, "password": info.password or os.environ.get("PGPASSWORD", ""), "dbname": dbname or "postgres"}
    return " ".join(f"{k}={v}" for k, v in parts.items() if v not in (None, ""))


def test_the_restore_target_name_is_validated(monkeypatch, tmp_path):
    with pytest.raises(BackupError, match="letters, digits"):
        bt.restore_backup(tmp_path / "x", KEY, "bad'; DROP DATABASE postgres; --")


def test_commands_never_print_the_key(tmp_path, capsys, monkeypatch):
    keyfile = tmp_path / "k"
    assert bt.main(["genkey", "--out", str(keyfile)]) == 0
    printed = capsys.readouterr().out
    assert keyfile.read_text().strip() not in printed
    monkeypatch.setenv(bt.KEY_FILE_ENV, str(keyfile))
    assert bt.main(["verify", "--file", str(tmp_path / "missing")]) == 2
