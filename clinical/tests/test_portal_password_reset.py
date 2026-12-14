"""
A patient who forgot their password: an e-mailed code, then a new password of their own. The mail server is a stand-in (`send_mail` is
replaced), so nothing leaves this machine. Real database, the bound roles, synthetic data.
"""

# ruff: noqa: F811  (fixtures are imported by name and requested as parameters, the repo idiom)

import pytest

from clinical import sign_in_code
from clinical.tests.test_closure_data16_rpt19_withdrawn_reports import (  # noqa: F401  (fixtures)
    bound_http,
    owner_conn,
)
from clinical.tests.test_portal_email_login import OTHER, PASSWORD, SHARED, orgs  # noqa: F401  (fixture)

MINE = "own.a@portal.example"
RESET = "geper_portal_reset"
NEW = "a brand new long enough password 42"


@pytest.fixture()
def mail(monkeypatch):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    for key, value in (("HOST", "mail.test"), ("USER", "portal@mail.test"), ("PASSWORD", "test-only")):
        monkeypatch.setenv(f"CLINICAL_SMTP_{key}", value)
    sent = []
    monkeypatch.setattr(sign_in_code, "send_mail", lambda to, code, purpose="sign_in": sent.append((to, code, purpose)))
    sign_in_code.reset()
    _LOGIN_THROTTLE.reset()
    yield sent
    sign_in_code.reset()


def _ask(client, email):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    client.cookies.clear()
    return client.post("/portal/password-reset", json={"email": email})


def _challenge(response):
    line = next(v for v in response.headers.get_list("set-cookie") if v.startswith(RESET + "="))
    return line.split(";")[0]


def _complete(client, challenge, code, password=NEW, org_id=None):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    client.cookies.clear()
    body = {"code": code, "new_password": password}
    if org_id is not None:
        body["org_id"] = str(org_id)
    return client.post("/portal/password-reset/complete", json=body, headers={"Cookie": challenge})


def _login(client, email, password):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    client.cookies.clear()
    return client.post("/portal/login", json={"email": email, "password": password})


@pytest.mark.bound_tenancy
class TestForgotPassword:
    def test_off_without_mail(self, bound_http, orgs):
        assert _ask(bound_http, MINE).status_code == 503

    def test_the_answer_is_the_same_for_an_address_with_no_account(self, bound_http, orgs, mail):
        known, unknown = _ask(bound_http, MINE), _ask(bound_http, "nobody@portal.example")
        assert known.status_code == unknown.status_code == 202 and known.json() == unknown.json()
        assert _challenge(known) and _challenge(unknown)
        assert [(to, purpose) for to, _c, purpose in mail] == [(MINE, "password_reset")]

    def test_the_code_sets_a_new_password_and_the_old_one_stops_working(self, bound_http, orgs, mail):
        challenge = _challenge(_ask(bound_http, f"  {MINE.upper()} "))
        ((_to, code, _p),) = mail
        assert _complete(bound_http, challenge, f"{(int(code) + 1) % 1_000_000:06d}").status_code == 401
        done = _complete(bound_http, challenge, code)
        assert done.status_code == 204, done.text
        assert _login(bound_http, MINE, PASSWORD).status_code == 401
        assert _login(bound_http, MINE, NEW).status_code in (202, 204)  # accepted (202: the sign-in code step follows)
        assert _complete(bound_http, challenge, code).status_code == 400  # used once

    def test_a_refused_password_does_not_spend_the_code(self, bound_http, orgs, mail, monkeypatch):
        from clinical import password_policy

        monkeypatch.setattr(password_policy, "PASSWORD_POLICY_ENFORCED", True)  # the suite pins it off for its short fixture passwords
        challenge = _challenge(_ask(bound_http, MINE))
        ((_to, code, _p),) = mail
        refused = _complete(bound_http, challenge, code, password="short")
        assert refused.status_code == 400
        assert _complete(bound_http, challenge, code).status_code == 204

    def test_an_address_at_two_hospitals_chooses_after_the_code(self, bound_http, orgs, mail):
        challenge = _challenge(_ask(bound_http, SHARED))
        ((_to, code, _p),) = mail
        choice = _complete(bound_http, challenge, code)
        assert choice.status_code == 409 and choice.json()["detail"] == "organisation_choice_required"
        assert {o["org_id"] for o in choice.json()["organisations"]} == {str(orgs["a"]["org_id"]), str(orgs["b"]["org_id"])}
        assert _complete(bound_http, challenge, code, org_id=orgs["b"]["org_id"]).status_code == 204
        # only hospital b's account changed
        from clinical.auth_endpoints import _LOGIN_THROTTLE

        _LOGIN_THROTTLE.reset()
        bound_http.cookies.clear()
        a = bound_http.post("/portal/login", json={"email": SHARED, "password": PASSWORD, "org_id": str(orgs["a"]["org_id"])})
        assert a.status_code in (202, 204)

    def test_a_sign_in_code_is_not_a_reset_code(self, bound_http, orgs, mail):
        # a sign-in challenge presented as the reset cookie is refused
        challenge = sign_in_code.hold("session-value", "some-login-id", MINE)
        ((_to, code, _p),) = mail
        assert _complete(bound_http, f"{RESET}={challenge}", code).status_code == 400
