"""
GEPER SUPPORT EMAILS (migration 0049, clinical/support_mail.py). No database and no network: who is told about which event, what an email
carries (never the ticket's text or attachment), that nothing is sent without the SMTP settings, and that a failed send never raises.
The emails sent by the real routes are checked in clinical/tests/test_support_tickets.py and clinical/tests/test_support_platform.py.
"""

from __future__ import annotations

import uuid

import pytest

from clinical import support_mail as sm
from clinical import support_tickets as st

SMTP = {"CLINICAL_SMTP_HOST": "smtp.example.org", "CLINICAL_SMTP_USER": "bot@example.org", "CLINICAL_SMTP_PASSWORD": "x"}
SECRET = "Patient Asha Rao, MRN 448812, report text"


def _ticket(**over):
    return {
        "ticket_id": uuid.UUID("1a2b3c4d-0000-4000-8000-000000000001"),
        "subject": "Reports page empty",
        "status": "open",
        "organisation_name": "City Hospital",
        "notify_email": "admin@city.example.org",
        "description": SECRET,
        "messages": [{"body": SECRET}],
        "attachment": {"file_name": "asha_rao.png"},
        **over,
    }


@pytest.fixture
def sent(monkeypatch):
    out = []
    for k, v in SMTP.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv(st.SUPPORT_EMAIL_ENV, raising=False)
    monkeypatch.setattr(sm, "_deliver", lambda to, subject, body: out.append((to, subject, body)))
    monkeypatch.setattr(sm, "_BACKGROUND", False)
    return out


def test_nothing_is_sent_without_the_smtp_settings(monkeypatch):
    for k in SMTP:
        monkeypatch.delenv(k, raising=False)
    called = []
    monkeypatch.setattr(sm, "_deliver", lambda *a: called.append(a))
    assert not sm.enabled()
    assert sm.notify(sm.CREATED, _ticket(), background=False) == 0 and called == []


def test_a_new_ticket_tells_geper_and_confirms_to_the_raiser(sent):
    assert sm.notify(sm.CREATED, _ticket()) == 2
    assert [to for to, _, _ in sent] == ["support@geper.in", "admin@city.example.org"]
    assert "City Hospital" in sent[0][1] and sent[0][1].startswith("[GS-1A2B3C4D]")


@pytest.mark.parametrize("event", [sm.HOSPITAL_REPLIED, sm.HOSPITAL_CLOSED, sm.HOSPITAL_REOPENED])
def test_the_hospitals_acts_tell_geper_only(sent, event):
    assert sm.notify(event, _ticket()) == 1 and sent[0][0] == "support@geper.in"


def test_a_geper_reply_tells_the_raiser_only(sent):
    assert sm.notify(sm.GEPER_REPLIED, _ticket(status="in_progress")) == 1 and sent[0][0] == "admin@city.example.org"


@pytest.mark.parametrize("status,told", [("waiting_on_hospital", 1), ("resolved", 1), ("closed", 1), ("in_progress", 0), ("open", 0)])
def test_a_geper_status_change_tells_the_raiser_only_when_it_matters(sent, status, told):
    assert sm.notify(sm.GEPER_STATUS, _ticket(status=status)) == told


def test_a_disabled_raiser_or_odd_address_is_not_mailed(sent):
    assert sm.notify(sm.GEPER_REPLIED, _ticket(notify_email=None)) == 0
    assert sm.notify(sm.GEPER_REPLIED, _ticket(notify_email="a@b.org\nBcc: x@y.org")) == 0
    assert sent == []


def test_the_configured_support_address_is_used(sent, monkeypatch):
    monkeypatch.setenv(st.SUPPORT_EMAIL_ENV, "helpdesk@geper.in")
    sm.notify(sm.HOSPITAL_REPLIED, _ticket())
    assert sent[0][0] == "helpdesk@geper.in"


@pytest.mark.parametrize("event", [sm.CREATED, sm.HOSPITAL_REPLIED, sm.GEPER_REPLIED])
def test_an_email_never_carries_the_tickets_text_or_attachment(sent, event):
    sm.notify(event, _ticket(status="resolved" if event == sm.GEPER_REPLIED else "open"))
    assert sent
    for _, subject, body in sent:
        for word in ("Asha", "448812", "report text", "asha_rao"):
            assert word not in subject and word not in body
        assert "Reports page empty" in body and "GS-1A2B3C4D" in body and st.PATIENT_DATA_WARNING in body


def test_a_subject_cannot_break_the_header(sent):
    sm.notify(sm.CREATED, _ticket(subject="Help\r\nBcc: someone@example.org", organisation_name="A\nB"))
    for _, subject, body in sent:
        assert "\n" not in subject and "\r" not in subject
        assert "Subject: Help Bcc: someone@example.org" in body


def test_the_links_come_only_from_plain_https_settings(sent, monkeypatch):
    monkeypatch.setenv(sm.SUPPORT_CONSOLE_URL_ENV, "https://support.geper.in/")
    monkeypatch.setenv(sm.STAFF_CONSOLE_URL_ENV, "javascript:alert(1)")
    sm.notify(sm.CREATED, _ticket())
    geper, hospital = sent[0][2], sent[1][2]
    assert "Open the ticket: https://support.geper.in/#/tickets/1a2b3c4d-0000-4000-8000-000000000001" in geper
    assert "javascript" not in hospital and "Open it from Support in the Bij staff console." in hospital
    assert sm.console_url(sm.SUPPORT_CONSOLE_URL_ENV, {sm.SUPPORT_CONSOLE_URL_ENV: "http://x.org"}) is None
    assert sm.console_url(sm.SUPPORT_CONSOLE_URL_ENV, {sm.SUPPORT_CONSOLE_URL_ENV: "https://x.org/a?b=c"}) is None


def test_a_failed_send_never_raises(monkeypatch, sent):
    def boom(*_):
        raise OSError("smtp down")

    monkeypatch.setattr(sm, "_deliver", boom)
    assert sm.notify(sm.CREATED, _ticket()) == 2  # queued; each failure is logged by event and reference only


def test_an_unknown_event_or_no_ticket_sends_nothing(sent):
    assert sm.notify("assigned", _ticket()) == 0 and sm.notify(sm.CREATED, None) == 0 and sent == []


def test_the_email_only_field_is_removed_before_answering():
    view = sm.strip_notice_fields(_ticket())
    assert "notify_email" not in view and view["subject"] == "Reports page empty"


def test_the_emails_come_from_the_support_address_by_default():
    assert sm.mail_from({}) == "support@geper.in"
    assert sm.mail_from({"CLINICAL_SUPPORT_EMAIL": "Help@GEPER.in"}) == "help@geper.in"
    assert sm.mail_from({"CLINICAL_SMTP_FROM": "codes@example.org"}) == "support@geper.in"  # the sign-in codes' sender is not used


def test_a_sender_setting_is_used_only_when_it_is_one_plain_address():
    assert sm.mail_from({"CLINICAL_SUPPORT_MAIL_FROM": "no-reply@geper.in"}) == "no-reply@geper.in"
    for bad in ("two@a.in, b@a.in", "Name <x@a.in>", "x@a.in\nBcc: y@b.in", "not-an-address"):
        assert sm.mail_from({"CLINICAL_SUPPORT_MAIL_FROM": bad}) == "support@geper.in", bad


def test_a_delivered_message_carries_the_support_sender(monkeypatch):
    seen = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context):
            pass

        def login(self, user, password):
            pass

        def send_message(self, message):
            seen.append(message)

    monkeypatch.setenv("CLINICAL_SMTP_HOST", "smtp.example.org")
    monkeypatch.setenv("CLINICAL_SMTP_USER", "mailer@example.org")
    monkeypatch.setenv("CLINICAL_SMTP_PASSWORD", "pw")
    monkeypatch.delenv("CLINICAL_SUPPORT_MAIL_FROM", raising=False)
    monkeypatch.delenv("CLINICAL_SUPPORT_EMAIL", raising=False)
    monkeypatch.setattr(sm.smtplib, "SMTP", FakeSMTP)
    sm._deliver("admin@hospital.example", "subject", "body")
    assert seen[0]["From"] == "support@geper.in"
