"""
Outgoing mail through Amazon SES's SMTP interface (docs/AWS_DEPLOYMENT.md, "Email through Amazon SES"). With SES the SMTP login is an
IAM access key id, not an address, so every send must take its From address from the settings (CLINICAL_SMTP_FROM, else the support
address) and never from the login: SES refuses a From that is not a verified identity. No network: smtplib.SMTP is a recording stand-in.
"""

from __future__ import annotations

import io
import smtplib

import pytest

from clinical import patient_privacy_notices, sign_in_code, smtp_check, smtp_settings, support_actions, support_mail

SES_HOST = "email-smtp.ap-south-1.amazonaws.com"
SES_USER = "AKIAIOSFODNN7EXAMPLE"  # AWS's documented example access key id: 20 letters and digits, no @
SES_PASSWORD = "BExampleSesSmtpPasswordDerivedFromSecretKey/+="

SES_ENV = {
    "CLINICAL_SMTP_HOST": SES_HOST,
    "CLINICAL_SMTP_PORT": "587",
    "CLINICAL_SMTP_USER": SES_USER,
    "CLINICAL_SMTP_PASSWORD": SES_PASSWORD,
}


class RecordingSmtp:
    """Stands in for smtplib.SMTP: records the connection, STARTTLS, the login and each message."""

    sent: list = []
    connections: list = []

    def __init__(self, host, port, timeout=None):
        RecordingSmtp.connections.append((host, port))
        self.tls = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        assert context is not None and context.verify_mode.name == "CERT_REQUIRED"
        self.tls = True

    def login(self, user, password):
        assert self.tls, "logged in before STARTTLS"
        assert (user, password) == (SES_USER, SES_PASSWORD)

    def noop(self):
        pass

    def send_message(self, message):
        assert self.tls
        RecordingSmtp.sent.append(message)


@pytest.fixture
def ses(monkeypatch):
    for key in ("CLINICAL_SMTP_FROM", "CLINICAL_SUPPORT_EMAIL", "CLINICAL_SUPPORT_MAIL_FROM", "CLINICAL_SMTP_PASSWORD_FILE"):
        monkeypatch.delenv(key, raising=False)
    for key, value in SES_ENV.items():
        monkeypatch.setenv(key, value)
    RecordingSmtp.sent = []
    RecordingSmtp.connections = []
    monkeypatch.setattr(smtplib, "SMTP", RecordingSmtp)
    return RecordingSmtp


# ── the From address ────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_an_access_key_login_is_never_the_from_address():
    assert smtp_settings.sender(SES_ENV) == "support@geper.in"


def test_the_configured_from_wins():
    assert smtp_settings.sender({**SES_ENV, "CLINICAL_SMTP_FROM": "noreply@geper.in"}) == "noreply@geper.in"


def test_a_from_that_is_not_one_address_is_ignored():
    for bad in ("GEPER <support@geper.in>", "a@geper.in, b@geper.in", "support", "@geper.in"):
        assert smtp_settings.sender({**SES_ENV, "CLINICAL_SMTP_FROM": bad}) == "support@geper.in"


def test_the_support_address_setting_is_the_last_fallback():
    assert smtp_settings.sender({**SES_ENV, "CLINICAL_SUPPORT_EMAIL": "Help@Geper.in"}) == "help@geper.in"


def test_a_zoho_style_login_still_sends_as_itself():
    assert smtp_settings.sender({**SES_ENV, "CLINICAL_SMTP_USER": "support@geper.in"}) == "support@geper.in"


def test_an_ses_password_keeps_its_characters():
    # SES passwords are base64 (letters, digits, + / =); only spaces are taken out.
    assert smtp_settings.password(SES_ENV) == SES_PASSWORD
    assert smtp_settings.configured(SES_ENV)


# ── every sender, over SES ─────────────────────────────────────────────────────────────────────────────────────────────────────


def test_sign_in_codes_go_out_from_the_support_address(ses):
    sign_in_code.send_mail("patient@example.com", "123456")
    assert ses.connections == [(SES_HOST, 587)]
    assert [m["From"] for m in ses.sent] == ["support@geper.in"]


def test_sign_in_codes_use_the_configured_from(ses, monkeypatch):
    monkeypatch.setenv("CLINICAL_SMTP_FROM", "noreply@geper.in")
    sign_in_code.send_mail("patient@example.com", "123456")
    assert ses.sent[0]["From"] == "noreply@geper.in"


def test_privacy_notices_go_out_from_the_support_address(ses):
    patient_privacy_notices._smtp_deliver("patient@example.com", "Notice", "Body")
    assert ses.sent[0]["From"] == "support@geper.in"


def test_support_emails_go_out_from_the_support_address(ses):
    support_mail._deliver("admin@hospital.example", "Ticket", "Body")
    assert ses.sent[0]["From"] == "support@geper.in"


def test_support_action_emails_go_out_from_the_support_address(ses):
    support_actions._deliver("staff@hospital.example", "Reset", "Body")
    assert ses.sent[0]["From"] == "support@geper.in"


def test_the_mail_check_reports_and_sends_from_the_support_address(ses):
    out = io.StringIO()
    assert smtp_check.run(dict(SES_ENV), send_to="dev@geper.in", out=out) == 0
    assert "sender support@geper.in" in out.getvalue()
    assert SES_PASSWORD not in out.getvalue()
    assert ses.sent[0]["From"] == "support@geper.in"
