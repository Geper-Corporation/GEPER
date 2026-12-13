"""
The e-mailed second step of a patient's sign-in, and "trust this device". The mail server is a stand-in: `send_mail` is
replaced, so nothing leaves this machine.
"""

# ruff: noqa: F811  (fixtures are imported by name and requested as parameters, the repo idiom)

import time

import pytest

from clinical import sign_in_code
from clinical.tests.test_closure_data16_rpt19_withdrawn_reports import (  # noqa: F401  (fixtures)
    bound_http,
    owner_conn,
)
from clinical.tests.test_portal_email_login import OTHER, PASSWORD, orgs  # noqa: F401  (fixture)
from clinical.tests.test_portal_federated_login import _come_back, configured, google_claims  # noqa: F401

MINE = "own.a@portal.example"
SESSION, CHALLENGE, DEVICE = "clinical_patient_session", "geper_portal_code", "geper_portal_device"


@pytest.fixture()
def mail(monkeypatch):
    """Switches the second step on and collects what would have been sent."""
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    for key, value in (("HOST", "mail.test"), ("USER", "portal@mail.test"), ("PASSWORD", "test-only")):
        monkeypatch.setenv(f"CLINICAL_SMTP_{key}", value)
    sent = []
    monkeypatch.setattr(sign_in_code, "send_mail", lambda to, code, purpose="sign_in": sent.append((to, code)))
    sign_in_code.reset()
    _LOGIN_THROTTLE.reset()
    yield sent
    sign_in_code.reset()


def _cookies(response):
    """name -> the whole Set-Cookie line."""
    return {line.split("=", 1)[0]: line for line in response.headers.get_list("set-cookie")}


def _pair(line):
    return line.split(";")[0]


def _password(client, password=PASSWORD, device=None):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    client.cookies.clear()
    headers = {"Cookie": device} if device else {}
    return client.post("/portal/login", json={"email": f"  {MINE.upper()} ", "password": password}, headers=headers)


def _hand_in(client, challenge, code, trust=False):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    client.cookies.clear()
    return client.post("/portal/login/code", json={"code": code, "trust_device": trust}, headers={"Cookie": challenge})


def _wrong(code):
    return f"{(int(code) + 1) % 1_000_000:06d}"


@pytest.mark.bound_tenancy
class TestTheCodeStep:
    def test_the_password_alone_opens_nothing(self, bound_http, orgs, mail):
        response = _password(bound_http)
        assert response.status_code == 202 and response.json() == {"detail": "code_required"}
        cookies = _cookies(response)
        assert SESSION not in cookies
        assert all(f in cookies[CHALLENGE].lower() for f in ("httponly", "secure", "samesite=strict"))
        ((to, code),) = mail
        assert to == MINE and len(code) == 6 and code.isdigit()
        assert code not in response.text and code not in str(response.headers)
        bound_http.cookies.clear()
        waiting = bound_http.get("/portal/login/code", headers={"Cookie": _pair(cookies[CHALLENGE])})
        assert waiting.json() == {"sent_to": "ow••••@portal.example"}
        assert bound_http.get("/portal/me", headers={"Cookie": _pair(cookies[CHALLENGE])}).status_code == 401

    def test_the_right_code_signs_in_once(self, bound_http, orgs, mail):
        challenge = _pair(_cookies(_password(bound_http))[CHALLENGE])
        code = mail[-1][1]
        response = _hand_in(bound_http, challenge, code)
        assert response.status_code == 204, response.text
        cookies = _cookies(response)
        assert DEVICE not in cookies, "an unticked box trusts nothing"
        bound_http.cookies.clear()
        me = bound_http.get("/portal/me", headers={"Cookie": _pair(cookies[SESSION])})
        assert me.json()["name"] == "Own a", me.text
        again = _hand_in(bound_http, challenge, code)
        assert again.status_code == 400 and SESSION not in _cookies(again)

    def test_untrusted_is_asked_every_time(self, bound_http, orgs, mail):
        _hand_in(bound_http, _pair(_cookies(_password(bound_http))[CHALLENGE]), mail[-1][1])
        assert _password(bound_http).status_code == 202
        assert len(mail) == 2

    def test_a_trusted_device_is_not_asked_again_but_still_needs_the_password(self, bound_http, orgs, mail):
        challenge = _pair(_cookies(_password(bound_http))[CHALLENGE])
        line = _cookies(_hand_in(bound_http, challenge, mail[-1][1], trust=True))[DEVICE]
        assert all(f in line.lower() for f in ("httponly", "secure", "samesite=lax"))
        again = _password(bound_http, device=_pair(line))
        assert again.status_code == 204 and SESSION in _cookies(again) and len(mail) == 1
        assert _password(bound_http, OTHER, device=_pair(line)).status_code == 401

    def test_a_forged_or_borrowed_trust_note_is_asked_for_a_code(self, bound_http, orgs, mail):
        for note in (f"{DEVICE}=made.up", f"{DEVICE}={sign_in_code.trust_note('somebody-else')}"):
            assert _password(bound_http, device=note).status_code == 202, note

    def test_five_wrong_codes_end_it(self, bound_http, orgs, mail):
        challenge = _pair(_cookies(_password(bound_http))[CHALLENGE])
        code = mail[-1][1]
        codes = [_hand_in(bound_http, challenge, _wrong(code)).status_code for _ in range(sign_in_code.MAX_TRIES)]
        assert codes == [401] * (sign_in_code.MAX_TRIES - 1) + [400]
        late = _hand_in(bound_http, challenge, code)
        assert late.status_code == 400 and SESSION not in _cookies(late)

    def test_a_code_without_its_browser_is_useless(self, bound_http, orgs, mail):
        _password(bound_http)
        response = _hand_in(bound_http, f"{CHALLENGE}=another-browser", mail[-1][1])
        assert response.status_code == 400 and SESSION not in _cookies(response)

    def test_an_old_code_has_expired(self, bound_http, orgs, mail, monkeypatch):
        challenge = _pair(_cookies(_password(bound_http))[CHALLENGE])
        later = time.time() + sign_in_code.CODE_SECONDS + 1
        monkeypatch.setattr(sign_in_code.time, "time", lambda: later)
        response = _hand_in(bound_http, challenge, mail[-1][1])
        assert response.status_code == 400 and SESSION not in _cookies(response)

    def test_a_mailbox_cannot_be_flooded(self, bound_http, orgs, mail):
        codes = [_password(bound_http).status_code for _ in range(sign_in_code.MAX_CODES_PER_ACCOUNT + 1)]
        assert codes == [202] * sign_in_code.MAX_CODES_PER_ACCOUNT + [503]
        assert len(mail) == sign_in_code.MAX_CODES_PER_ACCOUNT

    def test_if_the_mail_fails_nobody_is_signed_in(self, bound_http, orgs, mail, monkeypatch):
        def broken(to, code):
            raise OSError("mail server down: portal@mail.test test-only")

        monkeypatch.setattr(sign_in_code, "send_mail", broken)
        response = _password(bound_http)
        assert response.status_code == 503 and response.json() == {"detail": "code_not_sent"}
        assert not _cookies(response)

    def test_a_wrong_password_sends_no_mail(self, bound_http, orgs, mail):
        assert _password(bound_http, OTHER).status_code == 401
        assert mail == []

    def test_a_cross_origin_code_is_refused(self, bound_http, orgs, mail):
        challenge = _pair(_cookies(_password(bound_http))[CHALLENGE])
        response = bound_http.post(
            "/portal/login/code",
            json={"code": mail[-1][1]},
            headers={"Cookie": challenge, "Origin": "https://evil.example"},
        )
        assert response.status_code == 403 and SESSION not in _cookies(response)

    def test_google_sign_in_asks_for_the_code_too(self, bound_http, orgs, mail, configured, monkeypatch):
        response, _ = _come_back(bound_http, monkeypatch, google_claims)
        assert response.headers["location"] == "/app/portal/login?code=needed"
        cookies = _cookies(response)
        assert SESSION not in cookies
        done = _hand_in(bound_http, _pair(cookies[CHALLENGE]), mail[-1][1])
        assert done.status_code == 204 and SESSION in _cookies(done)

    def test_off_when_no_mail_is_set_up(self, bound_http, orgs, monkeypatch):
        monkeypatch.delenv("CLINICAL_SMTP_HOST", raising=False)
        assert _password(bound_http).status_code == 204


def test_only_in_development_are_made_up_addresses_let_off(monkeypatch):
    monkeypatch.setenv("CLINICAL_DEPLOYMENT_ENVIRONMENT", "development")
    assert sign_in_code.made_up_address(" Alex@Example.TEST ")
    assert not sign_in_code.made_up_address("alex@gmail.com")
    assert not sign_in_code.made_up_address("alex@test.example.com")
    for other in ("production", "staging", ""):
        monkeypatch.setenv("CLINICAL_DEPLOYMENT_ENVIRONMENT", other)
        assert not sign_in_code.made_up_address("alex@example.test"), other
