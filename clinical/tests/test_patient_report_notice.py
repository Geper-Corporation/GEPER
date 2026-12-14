"""The 'a new report is ready' email to the patient: nothing about the report, only where to sign in. No mail leaves this machine."""

from clinical import patient_notices as pn
from clinical import support_mail


def _mail_on(monkeypatch):
    monkeypatch.setattr(support_mail, "enabled", lambda environ=None: True)
    sent = []
    monkeypatch.setattr(support_mail, "_deliver", lambda to, subject, body: sent.append((to, subject, body)))
    return sent


def test_the_email_names_the_hospital_and_nothing_about_the_report(monkeypatch):
    monkeypatch.setenv(pn.PORTAL_URL_ENV, "https://portal.example.in/app/")
    sent = _mail_on(monkeypatch)
    assert pn.notify_report_ready(["pat@example.in", "PAT@example.in", "not an address"], "Hospital A", background=False) == 1
    ((to, subject, body),) = sent
    assert to == "pat@example.in" and "MY GE FILE" in subject
    assert "Hospital A" in body and "https://portal.example.in/app" in body
    for word in ("result", "positive", "negative", "gene", "variant"):
        assert word not in body.lower()


def test_off_and_unconfigured_send_nothing(monkeypatch):
    sent = _mail_on(monkeypatch)
    monkeypatch.setenv(pn.SWITCH_ENV, "off")
    assert pn.notify_report_ready(["pat@example.in"], "Hospital A", background=False) == 0
    monkeypatch.delenv(pn.SWITCH_ENV)
    monkeypatch.setattr(support_mail, "enabled", lambda environ=None: False)
    assert pn.notify_report_ready(["pat@example.in"], "Hospital A", background=False) == 0
    assert sent == []


def test_a_mail_failure_never_raises(monkeypatch):
    _mail_on(monkeypatch)

    def broken(*_a):
        raise OSError("smtp down")

    monkeypatch.setattr(support_mail, "_deliver", broken)
    assert pn.notify_report_ready(["pat@example.in"], "Hospital A", background=False) == 1
