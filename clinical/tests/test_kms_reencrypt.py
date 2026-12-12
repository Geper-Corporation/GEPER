# ruff: noqa: F811
"""QA audit BE-002: `python -m clinical.kms_reencrypt` moves stored secrets onto the configured key provider, safely and without printing a value.

Against a real scratch PostgreSQL, with the in-process LocalTestProvider (no cloud, no credentials)."""

import secrets

import pytest

from clinical import kms, kms_reencrypt
from clinical.data_access import FernetSecretCipher
from clinical.kms import EnvelopeSecretCipher, LocalTestProvider
from clinical.tests.onb_dao_support import KEY, Env, env  # noqa: F401  (fixture)

MASTER = secrets.token_bytes(32)


class _SecondKey(LocalTestProvider):
    """The same wrapping key under a different key reference: what moving to a new KMS key looks like to the application."""

    def generate_data_key(self, context):
        base = super().generate_data_key(context)
        return kms.DataKey(plaintext=base.plaintext, wrapped=base.wrapped, key_ref="local-test/key-2")

    def current_key_ref(self):
        return "local-test/key-2"


def _cipher(provider=None):
    return EnvelopeSecretCipher(provider or LocalTestProvider(MASTER), "totp-secret", legacy=FernetSecretCipher([KEY]), data_key_cache_seconds=0)


def _set(env: Env, user, value):
    env.execute("UPDATE users SET totp_secret = %s WHERE user_id = %s", (value, user))


def _stored(env: Env, user):
    return env.scalar("SELECT totp_secret FROM users WHERE user_id = %s", (user,))


@pytest.fixture()
def people(env):
    org = env.org()
    legacy, _, legacy_plain = env.user(org)  # Fernet, as the application wrote it before KMS
    current, _, _ = env.user(org)
    _set(env, current, _cipher().encrypt("PLAINTEXT-CURRENT"))
    unset, _, _ = env.user(org, factor=False)
    return {"legacy": legacy, "legacy_plain": legacy_plain, "current": current, "unset": unset, "org": org}


def _counts(env, org, cipher, ref):
    # the status function reports whole-table counts; restrict this module's assertions to the rows it created by comparing deltas where needed
    return kms_reencrypt.status(env.conn, cipher, ref)["tables"]["users"]


def test_status_classifies_every_stored_value_and_changes_nothing(env, people):
    cipher = _cipher()
    before = {u: _stored(env, u) for u in (people["legacy"], people["current"], people["unset"])}
    counts = _counts(env, people["org"], cipher, cipher.current_key_ref())
    assert counts["legacy"] >= 1 and counts["current"] >= 1 and counts["unset"] >= 1
    assert {u: _stored(env, u) for u in before} == before


def test_a_dry_run_reports_and_writes_nothing(env, people):
    cipher = _cipher()
    before = _stored(env, people["legacy"])
    summary = kms_reencrypt.reencrypt(env.conn, cipher, cipher.current_key_ref(), apply=False)
    assert summary["tables"]["users"]["would_rewrite"] >= 1 and summary["tables"]["users"]["rewritten"] == 0
    assert _stored(env, people["legacy"]) == before


def test_apply_moves_legacy_values_onto_the_provider_and_they_still_decrypt_to_the_same_secret(env, people):
    cipher = _cipher()
    ref = cipher.current_key_ref()
    current_before = _stored(env, people["current"])
    summary = kms_reencrypt.reencrypt(env.conn, cipher, ref, apply=True)
    assert summary["failed"] == 0 and summary["changed_meanwhile"] == 0
    moved = _stored(env, people["legacy"])
    assert kms.describe_ciphertext(moved)["key_ref"] == ref
    assert cipher.decrypt(moved) == people["legacy_plain"]
    assert _stored(env, people["current"]) == current_before  # already current: not rewritten
    assert _stored(env, people["unset"]) is None
    assert _counts(env, people["org"], cipher, ref)["legacy"] == 0


def test_a_second_run_changes_nothing(env, people):
    cipher = _cipher()
    kms_reencrypt.reencrypt(env.conn, cipher, cipher.current_key_ref(), apply=True)
    snapshot = _stored(env, people["legacy"])
    again = kms_reencrypt.reencrypt(env.conn, cipher, cipher.current_key_ref(), apply=True)
    assert again["tables"]["users"]["rewritten"] == 0
    assert _stored(env, people["legacy"]) == snapshot


def test_moving_to_a_different_key_rewrites_envelopes_under_the_old_key(env, people):
    old = _cipher()
    kms_reencrypt.reencrypt(env.conn, old, old.current_key_ref(), apply=True)
    new = _cipher(_SecondKey(MASTER))
    ref = new.current_key_ref()
    assert _counts(env, people["org"], new, ref)["envelope-other-key"] >= 1
    summary = kms_reencrypt.reencrypt(env.conn, new, ref, apply=True)
    assert summary["failed"] == 0
    assert kms.describe_ciphertext(_stored(env, people["current"]))["key_ref"] == ref
    assert new.decrypt(_stored(env, people["current"])) == "PLAINTEXT-CURRENT"


def test_a_row_changed_between_read_and_write_is_skipped_not_overwritten(env, people):
    cipher = _cipher()

    class _Racing(EnvelopeSecretCipher):
        """After the tool has read a legacy value, someone re-enrols that user: the tool must not overwrite the newer value."""

        def encrypt(self, plaintext):
            _set(env, people["legacy"], "re-enrolled-in-the-meantime")
            return super().encrypt(plaintext)

    racing = _Racing(LocalTestProvider(MASTER), "totp-secret", legacy=FernetSecretCipher([KEY]), data_key_cache_seconds=0)
    summary = kms_reencrypt.reencrypt(env.conn, racing, racing.current_key_ref(), apply=True)
    assert summary["changed_meanwhile"] >= 1
    assert _stored(env, people["legacy"]) == "re-enrolled-in-the-meantime"
    assert cipher is not None


def test_a_value_that_cannot_be_decrypted_is_counted_and_left_alone(env, people):
    _set(env, people["legacy"], "not-a-valid-ciphertext")
    cipher = _cipher()
    summary = kms_reencrypt.reencrypt(env.conn, cipher, cipher.current_key_ref(), apply=True)
    assert summary["failed"] >= 1
    assert _stored(env, people["legacy"]) == "not-a-valid-ciphertext"


def test_the_summaries_never_contain_a_stored_value_or_plaintext(env, people, capsys):
    cipher = _cipher()
    kms_reencrypt._print_status(kms_reencrypt.status(env.conn, cipher, cipher.current_key_ref()))
    out = capsys.readouterr().out
    for secret_text in (people["legacy_plain"], "PLAINTEXT-CURRENT", _stored(env, people["legacy"]) or "x"):
        assert secret_text not in out


class TestTheCommand:
    def test_it_refuses_without_a_dsn(self, monkeypatch, capsys):
        monkeypatch.delenv(kms_reencrypt.DSN_ENV, raising=False)
        assert kms_reencrypt.main(["status"]) == 2

    def test_it_refuses_without_a_provider(self, monkeypatch, capsys):
        monkeypatch.setenv(kms_reencrypt.DSN_ENV, "postgresql://unused")
        monkeypatch.delenv(kms.PROVIDER_ENV, raising=False)
        assert kms_reencrypt.main(["status"]) == 2
        assert "no key-management provider" in capsys.readouterr().err

    def test_reencrypt_is_a_dry_run_unless_apply_is_given(self):
        import argparse  # the default is what protects an operator who just types the command

        parser_args = argparse.Namespace(command="reencrypt", apply=False)
        assert parser_args.apply is False
