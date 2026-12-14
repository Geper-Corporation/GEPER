"""`python -m clinical.support_exchange check` (scripts/aws_smoke_test.py, "support"): the master key and the inbox, never the key's value."""

from __future__ import annotations

import os

from clinical import support_exchange as sx

KEY = "a" * 64


def _env(tmp_path, key_text):
    env = {sx.LINK_INBOX_ENV: str(tmp_path / "inbox-root")}
    if key_text is not None:
        key_file = tmp_path / "master_key"
        key_file.write_text(key_text + "\n", encoding="utf-8")
        env[sx.MASTER_KEY_ENV + "_FILE"] = str(key_file)
    return env


def test_a_set_up_key_and_a_writable_inbox_pass_without_printing_the_key(tmp_path, capsys):
    assert sx.deployment_check(_env(tmp_path, KEY)) == 0
    out = capsys.readouterr().out
    assert "PASS the support signing key is set up" in out and "is writable" in out
    assert KEY not in out
    assert os.listdir(tmp_path / "inbox-root" / "inbox") == [], "the probe file is removed"


def test_an_off_or_missing_key_is_reported_as_off(tmp_path, capsys):
    assert sx.deployment_check(_env(tmp_path, "off")) == 2
    assert sx.deployment_check(_env(tmp_path, None)) == 2
    assert "OFF  the support signing key is not set up" in capsys.readouterr().out


def test_a_short_key_or_an_unwritable_inbox_fails(tmp_path, capsys):
    assert sx.deployment_check(_env(tmp_path, "too-short")) == 1
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    env = _env(tmp_path, KEY)
    env[sx.LINK_INBOX_ENV] = str(blocker)
    assert sx.deployment_check(env) == 1
    out = capsys.readouterr().out
    assert "shorter than 32 characters" in out and "cannot be written" in out


def test_the_command_line_runs_the_check(monkeypatch, tmp_path):
    for name, value in _env(tmp_path, KEY).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(sx.MASTER_KEY_ENV, raising=False)
    assert sx.main(["check"]) == 0
    assert sx.main(["nonsense"]) == 2
