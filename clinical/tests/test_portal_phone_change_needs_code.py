"""
Changing the sign-in phone number needs a code sent to the account's CURRENT number or e-mail address (`clinical/phone_verify.py`).

QA found that a signed-in patient could set, change or remove the number with the session alone, so whoever held a session could
point every later sign-in code at a phone of their own. Now a code goes first to where sign-in codes go today, and only its return
lets THIS session make ONE change, which is audited. The mail server and the SMS gateway are stand-ins: nothing leaves this machine.
"""

# ruff: noqa: F811  (fixtures are imported by name and requested as parameters, the repo idiom)

import json
import logging
import time

import pytest

from clinical import phone_verify, sign_in_code
from clinical.tests.test_portal_email_login import orgs  # noqa: F401  (fixture)
from clinical.tests.test_portal_federated_login import _come_back, configured, google_claims  # noqa: F401
from clinical.tests.test_portal_sign_in_code import (  # noqa: F401  (fixtures)
    CHALLENGE,
    MINE,
    SESSION,
    _cookies,
    _hand_in,
    _pair,
    _wrong,
    bound_http,
    mail,
    owner_conn,
)
from clinical.tests.test_portal_text_code import NUMBER, STORED, _call, _signed_in, texts  # noqa: F401  (fixture)

NEW_NUMBER = "+44 7700 900123"
NEW_STORED = "+447700900123"


def _ask(client, session, via=None):
    return _call(client, "POST", "/portal/phone/authorise", session, json={} if via is None else {"via": via})


def _permit(client, session, code):
    return _call(client, "POST", "/portal/phone/authorise/confirm", session, json={"code": code})


def _texted_code(texts):
    return texts[-1][1].split()[0]


def _authorised(client, session, mail, texts, via=None):
    response = _ask(client, session, via)
    assert response.status_code == 202, response.text
    code = mail[-1][1] if "@" in response.json()["code_sent_to"] else _texted_code(texts)
    assert code not in response.text and code not in str(response.headers)
    assert _permit(client, session, code).status_code == 204


def _set_number(client, session, texts, number):
    assert _call(client, "POST", "/portal/phone", session, json={"phone": number}).status_code == 202
    return _call(client, "POST", "/portal/phone/confirm", session, json={"code": _texted_code(texts)})


def _saved(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT phone FROM patient_logins WHERE lower(email) = lower(%s)", (MINE,))
        rows = [r[0] for r in cur.fetchall()]
    conn.rollback()
    return rows


def _phone_audit(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT outcome, details FROM audit_log WHERE action = 'patient_phone_set' ORDER BY log_id")
        rows = cur.fetchall()
    conn.rollback()
    return rows


@pytest.fixture()
def purposes(monkeypatch, mail):
    """What each mail was for: the sign-in code, or the code that allows a number change."""
    seen = []

    def stand_in(to, code, purpose="sign_in"):
        mail.append((to, code))
        seen.append((to, purpose))

    monkeypatch.setattr(sign_in_code, "send_mail", stand_in)
    return seen


@pytest.mark.bound_tenancy
class TestRefusedWithoutTheCode:
    def test_a_session_alone_cannot_set_change_or_remove_the_number(self, bound_http, orgs, mail, texts, owner_conn):
        session = _signed_in(bound_http, mail)
        assert _call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER}).json() == {"detail": "current_contact_code_required"}
        assert _call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER}).status_code == 403
        assert _call(bound_http, "POST", "/portal/phone/confirm", session, json={"code": "123456"}).status_code == 403
        assert _call(bound_http, "DELETE", "/portal/phone", session).status_code == 403
        assert texts == [], "nobody's phone is texted without the owner's permission"
        assert _saved(owner_conn) == [None] and _phone_audit(owner_conn) == []

    def test_a_saved_number_cannot_be_replaced_with_the_session_alone(self, bound_http, orgs, mail, texts, owner_conn):
        session = _signed_in(bound_http, mail)
        _authorised(bound_http, session, mail, texts)
        assert _set_number(bound_http, session, texts, NUMBER).status_code == 204
        # the permission was spent by that change: the next one needs a new code
        assert _call(bound_http, "POST", "/portal/phone", session, json={"phone": NEW_NUMBER}).status_code == 403
        assert _call(bound_http, "DELETE", "/portal/phone", session).status_code == 403
        assert _saved(owner_conn) == [STORED]

    def test_the_permission_belongs_to_the_session_that_earned_it(self, bound_http, orgs, mail, texts, owner_conn):
        mine = _signed_in(bound_http, mail)
        _authorised(bound_http, mine, mail, texts)
        stolen = _signed_in(bound_http, mail)  # a second session of the same account
        assert _call(bound_http, "POST", "/portal/phone", stolen, json={"phone": NEW_NUMBER}).status_code == 403
        assert _call(bound_http, "DELETE", "/portal/phone", stolen).status_code == 403
        # and a code asked for by one session is refused when handed in by another
        _ask(bound_http, stolen)
        assert _permit(bound_http, mine, mail[-1][1]).status_code in (400, 401)
        assert _saved(owner_conn) == [None]

    def test_without_a_number_or_a_mailbox_that_can_receive_the_change_is_refused(self, bound_http, orgs, mail, texts, monkeypatch, owner_conn):
        session = _signed_in(bound_http, mail)
        for key in ("HOST", "USER", "PASSWORD"):
            monkeypatch.delenv(f"CLINICAL_SMTP_{key}", raising=False)
        assert _ask(bound_http, session).json() == {"detail": "no_way_to_send_code"}
        assert _ask(bound_http, session).status_code == 409
        assert _ask(bound_http, session, via="phone").status_code == 409, "no number is saved, so a text cannot be asked for"
        assert texts == [] and _call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER}).status_code == 403
        assert _saved(owner_conn) == [None]


@pytest.mark.bound_tenancy
class TestTheCodeItself:
    def test_a_wrong_code_allows_nothing_and_five_end_it(self, bound_http, orgs, mail, texts):
        session = _signed_in(bound_http, mail)
        assert _ask(bound_http, session).status_code == 202
        code = mail[-1][1]
        results = [_permit(bound_http, session, _wrong(code)).status_code for _ in range(phone_verify.MAX_TRIES)]
        assert results == [401] * (phone_verify.MAX_TRIES - 1) + [400]
        assert _permit(bound_http, session, code).status_code == 400, "after five wrong tries the right code is spent too"
        assert _call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER}).status_code == 403

    def test_an_expired_code_allows_nothing(self, bound_http, orgs, mail, texts, monkeypatch):
        session = _signed_in(bound_http, mail)
        _ask(bound_http, session)
        later = time.time() + phone_verify.CODE_SECONDS + 1
        monkeypatch.setattr(phone_verify.time, "time", lambda: later)
        assert _permit(bound_http, session, mail[-1][1]).status_code == 400
        assert _call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER}).status_code == 403

    def test_an_expired_permission_allows_nothing(self, bound_http, orgs, mail, texts, monkeypatch):
        session = _signed_in(bound_http, mail)
        _authorised(bound_http, session, mail, texts)
        later = time.time() + phone_verify.CODE_SECONDS + 1
        monkeypatch.setattr(phone_verify.time, "time", lambda: later)
        assert _call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER}).status_code == 403
        assert _call(bound_http, "DELETE", "/portal/phone", session).status_code == 403

    def test_only_five_codes_can_be_asked_for(self, bound_http, orgs, mail, texts):
        session = _signed_in(bound_http, mail)
        codes = [_ask(bound_http, session).status_code for _ in range(phone_verify.MAX_STARTS + 1)]
        assert codes == [202] * phone_verify.MAX_STARTS + [429]

    def test_no_code_is_returned_or_logged(self, bound_http, orgs, mail, texts, caplog):
        caplog.set_level(logging.DEBUG)
        session = _signed_in(bound_http, mail)
        caplog.clear()
        asked = _ask(bound_http, session)
        code = mail[-1][1]
        status = _call(bound_http, "GET", "/portal/phone", session)
        assert status.json()["change_code_sent_to"] == "ow••••@portal.example" and status.json()["change_allowed"] is False
        assert _permit(bound_http, session, code).status_code == 204
        assert _call(bound_http, "GET", "/portal/phone", session).json()["change_allowed"] is True
        for text in (asked.text, status.text, str(asked.headers)):
            assert code not in text
        assert code not in caplog.text


@pytest.mark.bound_tenancy
class TestTheChange:
    def test_the_code_goes_to_the_current_number_and_then_the_new_one_is_saved(self, bound_http, orgs, mail, texts, purposes, owner_conn):
        session = _signed_in(bound_http, mail)
        _authorised(bound_http, session, mail, texts)
        assert purposes[-1] == (MINE, "phone_change"), "no number yet: the permission code went to the e-mail address"
        assert _set_number(bound_http, session, texts, NUMBER).status_code == 204
        mailed = len(mail)
        asked = _ask(bound_http, session)
        assert asked.json() == {"code_sent_to": "+91•••••••210"} and texts[-1][0] == STORED, "a saved number gets the code by text"
        assert len(mail) == mailed and "change the phone number" in texts[-1][1]
        assert _permit(bound_http, session, _texted_code(texts)).status_code == 204
        assert _set_number(bound_http, session, texts, NEW_NUMBER).status_code == 204
        assert texts[-1][0] == NEW_STORED and _saved(owner_conn) == [NEW_STORED]

    def test_a_patient_who_lost_the_phone_can_use_the_mailbox_instead(self, bound_http, orgs, mail, texts, purposes, owner_conn):
        session = _signed_in(bound_http, mail)
        _authorised(bound_http, session, mail, texts)
        _set_number(bound_http, session, texts, NUMBER)
        texted = len(texts)
        assert _ask(bound_http, session, via="email").json() == {"code_sent_to": "ow••••@portal.example"}
        assert len(texts) == texted and purposes[-1] == (MINE, "phone_change")
        assert _permit(bound_http, session, mail[-1][1]).status_code == 204
        assert _call(bound_http, "DELETE", "/portal/phone", session).status_code == 204
        assert _saved(owner_conn) == [None]

    def test_a_google_sign_in_patient_proves_it_by_the_mailbox(self, bound_http, orgs, mail, texts, purposes, configured, monkeypatch, owner_conn):
        response, _ = _come_back(bound_http, monkeypatch, google_claims)
        done = _hand_in(bound_http, _pair(_cookies(response)[CHALLENGE]), mail[-1][1])
        session = _pair(_cookies(done)[SESSION])
        assert _call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER}).status_code == 403
        assert _ask(bound_http, session).json() == {"code_sent_to": "ow••••@portal.example"}
        assert purposes[-1] == (MINE, "phone_change")
        assert _permit(bound_http, session, mail[-1][1]).status_code == 204
        assert _set_number(bound_http, session, texts, NUMBER).status_code == 204
        assert _saved(owner_conn) == [STORED]

    def test_each_change_is_audited_with_where_the_permission_came_from_and_no_number_or_code(self, bound_http, orgs, mail, texts, owner_conn):
        session = _signed_in(bound_http, mail)
        _authorised(bound_http, session, mail, texts)
        _set_number(bound_http, session, texts, NUMBER)
        _authorised(bound_http, session, mail, texts)  # by text, to the number just saved
        removing_code = _texted_code(texts)
        assert _call(bound_http, "DELETE", "/portal/phone", session).status_code == 204
        rows = _phone_audit(owner_conn)
        assert [(r[1]["removed"], r[1]["authorised_by_code_to"], r[1]["self_service"]) for r in rows] == [
            (False, "email", True),
            (True, "phone", True),
        ], rows
        written = json.dumps([r[1] for r in rows])
        for secret in (STORED, NUMBER, removing_code, mail[-1][1]):
            assert secret not in written


class TestTheDataLayerNeedsTheNamedPermission:
    def test_set_own_patient_phone_cannot_be_called_without_naming_the_permission(self):
        """`authorised_by` is keyword-only with no default: no caller can save or remove a number without saying where the code went."""
        import ast
        import pathlib

        import clinical.data_access as module

        tree = ast.parse(pathlib.Path(module.__file__).read_text(encoding="utf-8"))
        (method,) = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "set_own_patient_phone"]
        names = [a.arg for a in method.args.kwonlyargs]
        assert "authorised_by" in names
        assert method.args.kw_defaults[names.index("authorised_by")] is None
