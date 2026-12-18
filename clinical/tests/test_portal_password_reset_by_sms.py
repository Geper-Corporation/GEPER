"""
A patient who has a mobile number and no e-mail address, and who forgot their password. Migration 0061 let them hold a
login at all; without this they could ask the hospital and nothing else, while an e-mail patient could help themselves.

The gateway and the mail server are both stand-ins, so nothing leaves this machine. Real database, bound roles,
synthetic data.
"""

# ruff: noqa: F811  (fixtures are imported by name and requested as parameters, the repo idiom)
import pytest

from clinical import sign_in_code, sms_gateway
from clinical.tests.test_closure_data16_rpt19_withdrawn_reports import (  # noqa: F401  (fixtures)
    bound_http,
    owner_conn,
)
from clinical.tests.test_portal_email_login import PASSWORD, orgs  # noqa: F401  (fixture)
from clinical.tests.test_portal_password_reset import MINE, NEW, RESET, _challenge, _complete

NUMBER = "+919876500041"
OTHER_NUMBER = "+919876500042"


@pytest.fixture()
def channels(monkeypatch):
    """Both channels stood in for: the texts and the mails each land in their own list."""
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    for key, value in (("HOST", "mail.test"), ("USER", "portal@mail.test"), ("PASSWORD", "test-only")):
        monkeypatch.setenv(f"CLINICAL_SMTP_{key}", value)
    texts, mails = [], []
    monkeypatch.setattr(sms_gateway, "enabled", lambda: True)
    monkeypatch.setattr(sms_gateway, "send", lambda to, body: texts.append((to, body)))
    monkeypatch.setattr(
        sign_in_code, "send_mail", lambda to, code, purpose="sign_in": mails.append((to, code, purpose))
    )
    sign_in_code.reset()
    _LOGIN_THROTTLE.reset()
    yield {"texts": texts, "mails": mails}
    sign_in_code.reset()


def _number_only(conn, email, number):
    """Make an existing login reachable by number alone -- the state 0061 allows and this feature is about."""
    conn.execute(
        "UPDATE patient_logins SET phone = %s, phone_verified_at = now(), email = NULL "
        "WHERE lower(btrim(email)) = lower(%s)",
        (number, email),
    )
    conn.commit()


def _ask_by_phone(client, phone):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    client.cookies.clear()
    return client.post("/portal/password-reset", json={"phone": phone})


def _code_from(text):
    import re

    found = re.findall(r"\b\d{6}\b", text)
    assert len(found) == 1, text
    return found[0]


class TestTheTextItself:
    """
    FOUND BUILDING THIS. `sign_in_code.hold` chose the channel from `phone` and the MAIL wording from `purpose`, but the
    TEXT wording ignored `purpose` entirely: every text said "is your MY GE FILE sign-in code". Nothing reached it before,
    because no reset was ever sent by text. The moment one is, a patient choosing a new password is told they are being
    sent a sign-in code -- which is also the sentence someone talking a patient out of a code would want them to read.
    """

    def test_a_reset_text_says_it_is_for_a_new_password(self, channels):
        sign_in_code.hold("s", "reset-sms:" + NUMBER, "", phone=NUMBER, purpose="password_reset")
        ((to, body),) = channels["texts"]
        assert to == NUMBER
        assert "new password" in body.lower(), body
        assert "sign-in code" not in body.lower(), body

    def test_a_sign_in_text_still_says_sign_in(self, channels):
        sign_in_code.hold("s", "acct", "", phone=NUMBER, purpose="sign_in")
        ((_, body),) = channels["texts"]
        assert "sign-in code" in body.lower(), body


class TestAskingForTheCode:
    def test_a_patient_reachable_only_by_number_is_texted_a_code(self, bound_http, owner_conn, orgs, channels):
        _number_only(owner_conn, MINE, NUMBER)
        response = _ask_by_phone(bound_http, NUMBER)
        assert response.status_code == 202, response.text
        assert [to for to, _ in channels["texts"]] == [NUMBER]
        assert channels["mails"] == []

    def test_a_number_no_login_holds_answers_the_same_and_sends_nothing(self, bound_http, owner_conn, orgs, channels):
        _number_only(owner_conn, MINE, NUMBER)
        response = _ask_by_phone(bound_http, OTHER_NUMBER)
        assert response.status_code == 202, response.text
        assert channels["texts"] == []
        assert _challenge(response), "a decoy cookie is still set, or the answer tells the asker the number is unknown"

    def test_a_number_that_is_not_international_is_not_texted(self, bound_http, owner_conn, orgs, channels):
        _number_only(owner_conn, MINE, NUMBER)
        response = _ask_by_phone(bound_http, "9876500041")
        assert response.status_code == 202, response.text
        assert channels["texts"] == []

    def test_naming_both_a_number_and_an_address_is_refused(self, bound_http, orgs, channels):
        bound_http.cookies.clear()
        response = bound_http.post("/portal/password-reset", json={"phone": NUMBER, "email": MINE})
        assert response.status_code == 400, response.text

    def test_naming_neither_is_refused(self, bound_http, orgs, channels):
        bound_http.cookies.clear()
        response = bound_http.post("/portal/password-reset", json={})
        assert response.status_code == 400, response.text


class TestUsingTheCode:
    def test_the_code_sets_a_new_password_and_the_patient_can_sign_in(self, bound_http, owner_conn, orgs, channels):
        _number_only(owner_conn, MINE, NUMBER)
        asked = _ask_by_phone(bound_http, NUMBER)
        code = _code_from(channels["texts"][0][1])

        done = _complete(bound_http, _challenge(asked), code)
        assert done.status_code == 204, done.text

        signed_in = bound_http.post("/portal/login", json={"phone": NUMBER, "password": NEW})
        assert signed_in.status_code in (200, 202), signed_in.text

    def test_the_old_password_no_longer_works(self, bound_http, owner_conn, orgs, channels):
        _number_only(owner_conn, MINE, NUMBER)
        asked = _ask_by_phone(bound_http, NUMBER)
        _complete(bound_http, _challenge(asked), _code_from(channels["texts"][0][1]))

        refused = bound_http.post("/portal/login", json={"phone": NUMBER, "password": PASSWORD})
        assert refused.status_code == 401, refused.text

    def test_a_sign_in_code_cannot_complete_a_reset(self, bound_http, owner_conn, orgs, channels):
        """The purpose separation the e-mail path already has, on the texted path too."""
        _number_only(owner_conn, MINE, NUMBER)
        challenge = sign_in_code.hold("s", "acct", "", phone=NUMBER, purpose="sign_in")
        code = _code_from(channels["texts"][0][1])
        refused = _complete(bound_http, f"{RESET}={challenge}", code)
        assert refused.status_code == 400, refused.text
