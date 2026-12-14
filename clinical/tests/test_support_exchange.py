"""Signed ticket files for hospitals without a live link to GEPER (clinical/support_exchange.py). Pure: no database, no network."""

from __future__ import annotations

import base64
import datetime as dt
import json
import uuid

import pytest

from clinical import support_exchange as sx
from clinical import support_mail
from clinical import support_tickets as st

ORG = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
MASTER = b"m" * 48
NOW = dt.datetime(2026, 12, 14, 4, 0, tzinfo=dt.timezone.utc)


def _ticket(**over):
    t = {
        "ticket_id": uuid.UUID("33333333-3333-3333-3333-333333333333"),
        "subject": "Cannot sign in",
        "category": "sign_in_or_access",
        "priority": "normal",
        "description": "Two staff are locked out.",
        "status": "open",
        "created_by_name": "Admin A",
        "created_at": NOW,
        "status_changed_at": NOW,
        "messages": [
            {"message_id": uuid.uuid4(), "kind": "reply", "body": "More detail", "author_kind": "hospital", "author_name": "Admin A",
             "created_at": NOW},
            {"message_id": uuid.uuid4(), "kind": "reply", "body": "GEPER here", "author_kind": "geper", "author_name": "Kislay",
             "created_at": NOW},
        ],
    }
    t.update(over)
    return t


def _key(org=ORG):
    return sx.derive_hospital_key(MASTER, org)


def test_hospital_keys_are_per_hospital_and_deterministic():
    assert _key() == _key() and _key() != _key(OTHER) and len(_key()) == 64


def test_a_ticket_file_round_trips_and_carries_only_the_hospitals_messages():
    payload = sx.ticket_file(ORG, "Test Hospital", _ticket(), _key())
    data = sx.parse(sx.encode(payload))
    sx.verify(data, _key(), sx.TO_GEPER)
    ticket, messages = sx.import_rows(data)
    assert ticket["org_id"] == ORG and ticket["subject"] == "Cannot sign in"
    assert [m["body"] for m in messages] == ["More detail"]
    assert "attachment" not in json.dumps(payload)


def test_the_file_also_reads_as_text_and_base64():
    raw = sx.encode(sx.ticket_file(ORG, None, _ticket(), _key()))
    assert sx.parse(raw.decode())["org_id"] == ORG
    assert sx.parse(base64.b64encode(raw).decode())["org_id"] == ORG


def test_an_edited_file_or_another_hospitals_key_is_refused():
    payload = sx.ticket_file(ORG, None, _ticket(), _key())
    payload["ticket"]["subject"] = "changed"
    with pytest.raises(sx.SupportExchangeError) as exc:
        sx.verify(sx.parse(payload), _key(), sx.TO_GEPER)
    assert exc.value.code == sx.BAD_SIGNATURE
    good = sx.ticket_file(ORG, None, _ticket(), _key())
    with pytest.raises(sx.SupportExchangeError) as exc:
        sx.verify(sx.parse(good), _key(OTHER), sx.TO_GEPER)
    assert exc.value.code == sx.BAD_SIGNATURE


def test_the_direction_and_the_key_are_checked():
    payload = sx.ticket_file(ORG, None, _ticket(), _key())
    with pytest.raises(sx.SupportExchangeError) as exc:
        sx.verify(sx.parse(payload), _key(), sx.TO_HOSPITAL)
    assert exc.value.code == sx.WRONG_DIRECTION
    with pytest.raises(sx.SupportExchangeError) as exc:
        sx.verify(sx.parse(payload), None, sx.TO_GEPER)
    assert exc.value.code == sx.NOT_SET_UP


@pytest.mark.parametrize("raw", [b"", b"not json", b"[]", json.dumps({"format": "x"}).encode(), b"{" + b" " * sx.MAX_FILE_BYTES + b"}"])
def test_what_is_not_a_support_file_is_refused(raw):
    with pytest.raises(sx.SupportExchangeError) as exc:
        sx.parse(raw)
    assert exc.value.code == sx.INVALID_FILE


def test_a_reply_file_carries_gepers_messages_and_status():
    view = _ticket(org_id=uuid.UUID(ORG), status="waiting_on_hospital", assigned_name="Kislay")
    payload = sx.reply_file(view, _key())
    data = sx.parse(payload)
    sx.verify(data, _key(), sx.TO_HOSPITAL)
    assert sx.checked_status(data)[0] == "waiting_on_hospital"
    assert [m["body"] for m in sx.checked_messages(data)] == ["GEPER here"]


def test_messages_that_break_the_tables_rules_are_refused():
    for bad in (
        {"message_id": str(uuid.uuid4()), "kind": "reply", "body": "", "created_at": NOW.isoformat()},
        {"message_id": str(uuid.uuid4()), "kind": "status_change", "from_status": "open", "to_status": "open", "created_at": NOW.isoformat()},
        {"message_id": "x", "kind": "reply", "body": "b", "created_at": NOW.isoformat()},
        {"message_id": str(uuid.uuid4()), "kind": "reply", "body": "b", "created_at": "2026-12-14T04:00:00"},
    ):
        with pytest.raises(sx.SupportExchangeError):
            sx.checked_messages({"messages": [bad]})


def test_link_settings():
    assert sx.link_url({sx.LINK_URL_ENV: "https://support.geper.in/support-link/"}) == "https://support.geper.in/support-link"
    for bad in ("http://support.geper.in", "https://u:p@x.in", "https://x.in/?a=1", ""):
        assert sx.link_url({sx.LINK_URL_ENV: bad}) is None
    assert sx.linked_orgs({sx.LINK_ORGS_ENV: f"{ORG}, nonsense ,{OTHER}"}) == frozenset({ORG, OTHER})


def test_a_reply_request_must_be_fresh():
    request = sx.reply_request(ORG, _key())
    sx.verify(sx.parse(request), _key(), sx.REPLY_REQUEST)
    assert sx.fresh(request)
    assert not sx.fresh(request, now=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10))


def test_the_inbox_and_outbox(tmp_path):
    env = {sx.LINK_INBOX_ENV: str(tmp_path)}
    payload = sx.ticket_file(ORG, "Test Hospital", _ticket(), _key())
    sx.inbox_save(sx.parse(payload), env)
    sx.inbox_save(sx.parse(payload), env)  # a newer delivery of the same ticket replaces it
    items = sx.inbox_list(env)
    assert len(items) == 1 and items[0]["data"]["org_id"] == ORG
    sx.inbox_done(items[0]["path"], env)
    assert sx.inbox_list(env) == [] and (tmp_path / "imported").is_dir()
    sx.outbox_save(sx.reply_file(_ticket(org_id=ORG), _key()), env)
    assert len(sx.outbox_for(ORG, env)) == 1 and sx.outbox_for(OTHER, env) == []


def test_keys_come_from_the_secret_settings(tmp_path):
    secret = tmp_path / "k"
    secret.write_text("off\n")
    assert sx.hospital_key({sx.HOSPITAL_KEY_ENV + "_FILE": str(secret)}) is None
    secret.write_text(_key().decode() + "\n")
    assert sx.hospital_key({sx.HOSPITAL_KEY_ENV + "_FILE": str(secret)}) == _key()
    assert sx.hospital_key({sx.HOSPITAL_KEY_ENV: "short"}) is None
    assert sx.geper_key_for(ORG, {sx.MASTER_KEY_ENV: MASTER.decode()}) == _key()


def test_the_installer_command_prints_a_hospitals_key(monkeypatch, capsys):
    monkeypatch.setenv(sx.MASTER_KEY_ENV, MASTER.decode())
    assert sx.main(["hospital-key", ORG]) == 0
    assert capsys.readouterr().out.strip() == _key().decode()
    assert sx.main(["hospital-key", "nope"]) == 2


def test_the_ticket_modes():
    assert st.tickets_mode({}) == "on" and st.tickets_mode({st.TICKETS_ENV: "OFFLINE"}) == "offline"
    assert st.tickets_mode({st.TICKETS_ENV: "link"}) == "link" and st.tickets_mode({st.TICKETS_ENV: "off"}) == "off"
    assert st.tickets_enabled({st.TICKETS_ENV: "offline"}) and st.exchanges_files({st.TICKETS_ENV: "link"})
    assert not st.exchanges_files({}) and st.configuration_problems({st.TICKETS_ENV: "offline"}) == []
    assert st.contact({st.TICKETS_ENV: "offline"})["tickets_mode"] == "offline"


def test_no_ticket_email_goes_out_from_an_installation_that_exchanges_files():
    env = {"CLINICAL_SMTP_HOST": "smtp.zeptomail.in", "CLINICAL_SMTP_USER": "emailapikey", "CLINICAL_SMTP_PASSWORD": "secret"}
    assert support_mail.enabled(env)
    assert not support_mail.enabled({**env, st.TICKETS_ENV: "offline"})


def test_every_refusal_code_has_a_message():
    for code in (sx.INVALID_FILE, sx.BAD_SIGNATURE, sx.WRONG_HOSPITAL, sx.WRONG_DIRECTION, sx.NOT_SET_UP, sx.LINK_UNAVAILABLE):
        assert code in st.MESSAGES


def test_the_smtp_password_is_read_from_its_secret_file(tmp_path):
    from clinical import secret_files, smtp_settings

    base = {"CLINICAL_SMTP_HOST": "smtp.zeptomail.in", "CLINICAL_SMTP_USER": "emailapikey"}
    secret = tmp_path / "clinical_smtp_password"
    secret.write_text("abcd efgh ijkl mnop\n")
    env = {**base, "CLINICAL_SMTP_PASSWORD_FILE": str(secret)}
    assert smtp_settings.password(env) == "abcdefghijklmnop" and smtp_settings.configured(env)
    secret.write_text("off\n")
    assert smtp_settings.password(env) is None and not smtp_settings.configured(env)
    assert not smtp_settings.configured({**base, "CLINICAL_SMTP_PASSWORD_FILE": str(tmp_path / "missing")})
    with pytest.raises(secret_files.SecretFileError):
        smtp_settings.password({**env, "CLINICAL_SMTP_PASSWORD": "also"})
    assert smtp_settings.port({}) == 587


def test_help_note_draft_keeps_only_geper_replies_and_strips_contacts():
    view = {
        "subject": "Report PDF is blank",
        "category": "reports",
        "organisation_name": "City Hospital",
        "messages": [
            {"kind": "reply", "author_kind": "hospital", "author_name": "Dr A", "body": "Patient Ravi's report is blank"},
            {"kind": "reply", "author_kind": "geper", "author_name": "Kislay", "body": "Regenerate it from Reports. Call +91 98765 43210 or mail x@y.in"},
            {"kind": "status_change", "author_kind": "geper", "body": None},
        ],
    }
    text = st.help_note_draft(view)
    assert "status: draft" in text
    assert "Regenerate it from Reports" in text
    for leaked in ("Ravi", "City Hospital", "Dr A", "98765", "x@y.in"):
        assert leaked not in text
    assert "resolved" in st.SOLVED
