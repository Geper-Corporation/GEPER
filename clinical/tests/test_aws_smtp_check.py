"""
The dry mail check for a new deployment (clinical/smtp_check.py, docs/AWS_DEPLOYMENT.md): it connects, verifies TLS and logs in exactly
as the service does, sends NOTHING unless --send-to names one address, and never prints the password. No database, no network: the
SMTP connection is a recording stand-in.
"""

from __future__ import annotations

import io
import smtplib

from clinical import smtp_check

PASSWORD = "app-pass-1234"


class FakeSmtp:
    def __init__(self, fail_at=None):
        self.calls = []
        self.fail_at = fail_at

    def __call__(self, host, port, timeout):
        self.calls.append(("connect", host, port))
        if self.fail_at == "connect":
            raise OSError("refused")
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append(("quit",))
        return False

    def _step(self, name, *args):
        self.calls.append((name, *args))
        if self.fail_at == name:
            raise smtplib.SMTPAuthenticationError(535, b"no")

    def starttls(self, context=None):
        assert context is not None and context.verify_mode.name == "CERT_REQUIRED"
        self._step("starttls")

    def login(self, user, password):
        self._step("login", user, password)

    def noop(self):
        self._step("noop")

    def send_message(self, message):
        self._step("send", message["To"], message["From"])


ENV = {"CLINICAL_SMTP_HOST": "smtp.example.invalid", "CLINICAL_SMTP_USER": "support@geper.in", "CLINICAL_SMTP_PASSWORD": PASSWORD}


def _run(env, **kwargs):
    out = io.StringIO()
    fake = kwargs.pop("fake", None) or FakeSmtp()
    code = smtp_check.run(env, factory=fake, out=out, **kwargs)
    return code, out.getvalue(), fake


def test_the_default_run_logs_in_and_sends_nothing():
    code, text, fake = _run(ENV)
    assert code == 0
    names = [c[0] for c in fake.calls]
    assert names == ["connect", "starttls", "login", "noop", "quit"]
    assert ("connect", "smtp.example.invalid", 587) in fake.calls
    assert "no message was sent" in text
    assert PASSWORD not in text


def test_send_to_sends_exactly_one_message_to_that_address_from_the_configured_sender():
    env = dict(ENV, CLINICAL_SMTP_FROM="support@geper.in", CLINICAL_SMTP_PORT="2525")
    code, text, fake = _run(env, send_to="dev@geper.in")
    assert code == 0
    sends = [c for c in fake.calls if c[0] == "send"]
    assert sends == [("send", "dev@geper.in", "support@geper.in")]
    assert ("connect", "smtp.example.invalid", 2525) in fake.calls
    assert PASSWORD not in text


def test_a_bad_recipient_is_refused_before_any_connection():
    code, text, fake = _run(ENV, send_to="a@b.example, c@d.example")
    assert code == 1 and fake.calls == []


def test_mail_off_is_exit_2_and_names_what_is_missing():
    code, text, fake = _run({"CLINICAL_SMTP_HOST": "smtp.example.invalid", "CLINICAL_SMTP_PASSWORD": "off"})
    assert code == 2 and fake.calls == []
    assert "CLINICAL_SMTP_USER" in text and "off" in text


def test_a_failing_step_is_named_with_the_error_class_only():
    code, text, fake = _run(ENV, fake=FakeSmtp(fail_at="login"))
    assert code == 1
    assert "FAIL  login: SMTPAuthenticationError" in text
    assert PASSWORD not in text
    assert not any(c[0] == "send" for c in fake.calls)


def test_a_refused_connection_fails_at_connect():
    code, text, _ = _run(ENV, fake=FakeSmtp(fail_at="connect"))
    assert code == 1 and "FAIL  connect: OSError" in text


def test_the_password_file_form_is_read_and_a_broken_one_fails(tmp_path):
    secret = tmp_path / "clinical_smtp_password"
    secret.write_text(PASSWORD + "\n")
    env = {k: v for k, v in ENV.items() if k != "CLINICAL_SMTP_PASSWORD"}
    code, text, fake = _run(dict(env, CLINICAL_SMTP_PASSWORD_FILE=str(secret)))
    assert code == 0 and ("login", "support@geper.in", PASSWORD) in fake.calls
    code, text, _ = _run(dict(env, CLINICAL_SMTP_PASSWORD_FILE=str(tmp_path / "missing")))
    assert code == 1 and "broken" in text
