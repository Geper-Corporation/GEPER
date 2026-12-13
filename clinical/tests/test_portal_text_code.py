"""
The text-message sign-in code: a patient confirms a mobile number, and from then on their sign-in code is texted to it.
The SMS gateway is a stand-in (`sms_gateway.send` is replaced, or a local server answers), so nothing leaves this machine.
"""

# ruff: noqa: F811  (fixtures are imported by name and requested as parameters, the repo idiom)

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from clinical import phone_verify, sign_in_code, sms_gateway
from clinical.tests.test_portal_email_login import OTHER, PASSWORD, orgs  # noqa: F401  (fixture)
from clinical.tests.test_portal_sign_in_code import (  # noqa: F401  (fixtures)
    CHALLENGE,
    SESSION,
    _cookies,
    _hand_in,
    _pair,
    _password,
    _wrong,
    bound_http,
    mail,
    owner_conn,
)

NUMBER = "+91 98765 43210"
STORED = "+919876543210"


@pytest.fixture()
def texts(monkeypatch):
    """Switches the gateway on and collects what would have been texted."""
    for key, value in (("URL", "http://192.168.0.50:8080/message"), ("USER", "gateway"), ("PASSWORD", "test-only-gateway")):
        monkeypatch.setenv(f"CLINICAL_SMS_GATEWAY_{key}", value)
    sent = []
    monkeypatch.setattr(sms_gateway, "send", lambda to, text: sent.append((to, text)))
    phone_verify.reset()
    yield sent
    phone_verify.reset()


def _signed_in(client, mail):
    challenge = _pair(_cookies(_password(client))[CHALLENGE])
    response = _hand_in(client, challenge, mail[-1][1])
    assert response.status_code == 204, response.text
    return _pair(_cookies(response)[SESSION])


def _call(client, method, path, session, **kwargs):
    client.cookies.clear()
    return client.request(method, path, headers={"Cookie": session}, **kwargs)


def _authorise(client, session, mail, texts):
    """The owner's permission first: a code to where sign-in codes go today (the saved number, else the e-mail address)."""
    response = _call(client, "POST", "/portal/phone/authorise", session, json={})
    assert response.status_code == 202, response.text
    code = mail[-1][1] if "@" in response.json()["code_sent_to"] else texts[-1][1].split()[0]
    assert _call(client, "POST", "/portal/phone/authorise/confirm", session, json={"code": code}).status_code == 204


def _save_number(client, session, texts, number=NUMBER, mail=None):
    if mail is not None:
        _authorise(client, session, mail, texts)
    assert _call(client, "POST", "/portal/phone", session, json={"phone": number}).status_code == 202
    code = texts[-1][1].split()[0]
    assert _call(client, "POST", "/portal/phone/confirm", session, json={"code": code}).status_code == 204


@pytest.mark.bound_tenancy
class TestSavingANumber:
    def test_a_confirmed_number_is_saved_and_shown_mostly_hidden(self, bound_http, orgs, mail, texts):
        session = _signed_in(bound_http, mail)
        _authorise(bound_http, session, mail, texts)
        start = _call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER})
        assert start.status_code == 202 and start.json() == {"code_sent_to": "+91•••••••210"}
        assert texts[-1][0] == STORED
        assert _call(bound_http, "GET", "/portal/phone", session).json()["saved"] is None, "not saved until the code comes back"
        _save_number(bound_http, session, texts)  # the permission from above is still open
        status = _call(bound_http, "GET", "/portal/phone", session).json()
        assert status["saved"] == "+91•••••••210" and status["available"] is True and STORED not in json.dumps(status)

    def test_a_wrong_code_saves_nothing_and_five_end_it(self, bound_http, orgs, mail, texts):
        session = _signed_in(bound_http, mail)
        _authorise(bound_http, session, mail, texts)
        _call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER})
        code = texts[-1][1].split()[0]
        results = [_call(bound_http, "POST", "/portal/phone/confirm", session, json={"code": _wrong(code)}).status_code for _ in range(phone_verify.MAX_TRIES)]
        assert results == [401] * (phone_verify.MAX_TRIES - 1) + [400]
        assert _call(bound_http, "POST", "/portal/phone/confirm", session, json={"code": code}).status_code == 400
        assert _call(bound_http, "GET", "/portal/phone", session).json()["saved"] is None

    def test_a_badly_written_number_is_refused_before_any_text(self, bound_http, orgs, mail, texts):
        session = _signed_in(bound_http, mail)
        _authorise(bound_http, session, mail, texts)
        for bad in ("9876543210", "+0 123456789", "call me", "+91 98765", "+" + "9" * 16):
            assert _call(bound_http, "POST", "/portal/phone", session, json={"phone": bad}).status_code == 400, bad
        assert texts == []

    def test_nobody_is_texted_without_a_session_or_without_a_gateway(self, bound_http, orgs, mail, texts, monkeypatch):
        assert _call(bound_http, "POST", "/portal/phone", "x=y", json={"phone": NUMBER}).status_code == 401
        session = _signed_in(bound_http, mail)
        _authorise(bound_http, session, mail, texts)
        monkeypatch.delenv("CLINICAL_SMS_GATEWAY_URL")
        assert _call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER}).status_code == 503

    def test_only_five_codes_can_be_asked_for(self, bound_http, orgs, mail, texts):
        session = _signed_in(bound_http, mail)
        _authorise(bound_http, session, mail, texts)
        codes = [_call(bound_http, "POST", "/portal/phone", session, json={"phone": NUMBER}).status_code for _ in range(phone_verify.MAX_STARTS + 1)]
        assert codes[:-1] == [202] * phone_verify.MAX_STARTS and codes[-1] in (429, 503)


@pytest.mark.bound_tenancy
class TestSigningInWithTheNumber:
    def test_the_code_is_texted_to_a_confirmed_number_not_mailed(self, bound_http, orgs, mail, texts):
        _save_number(bound_http, _signed_in(bound_http, mail), texts, mail=mail)
        mailed, texted = len(mail), len(texts)
        response = _password(bound_http)
        assert response.status_code == 202 and response.json() == {"detail": "code_required"}
        assert len(mail) == mailed and len(texts) == texted + 1
        to, text = texts[-1]
        code = text.split()[0]
        assert to == STORED and len(code) == 6 and code.isdigit() and code not in response.text
        challenge = _pair(_cookies(response)[CHALLENGE])
        bound_http.cookies.clear()
        assert bound_http.get("/portal/login/code", headers={"Cookie": challenge}).json() == {"sent_to": "+91•••••••210"}
        assert _hand_in(bound_http, challenge, _wrong(code)).status_code == 401
        assert _hand_in(bound_http, challenge, code).status_code == 204

    def test_a_down_gateway_falls_back_to_the_mailbox(self, bound_http, orgs, mail, texts, monkeypatch):
        _save_number(bound_http, _signed_in(bound_http, mail), texts, mail=mail)

        def broken(to, text):
            raise sms_gateway.SmsNotSent("send")

        monkeypatch.setattr(sms_gateway, "send", broken)
        mailed = len(mail)
        response = _password(bound_http)
        assert response.status_code == 202 and len(mail) == mailed + 1
        bound_http.cookies.clear()
        assert "@" in bound_http.get("/portal/login/code", headers={"Cookie": _pair(_cookies(response)[CHALLENGE])}).json()["sent_to"]

    def test_forgetting_the_number_returns_codes_to_the_mailbox(self, bound_http, orgs, mail, texts):
        session = _signed_in(bound_http, mail)
        _save_number(bound_http, session, texts, mail=mail)
        assert _call(bound_http, "DELETE", "/portal/phone", session).status_code == 403, "removing needs the permission too"
        _authorise(bound_http, session, mail, texts)
        assert _call(bound_http, "DELETE", "/portal/phone", session).status_code == 204
        texted, mailed = len(texts), len(mail)
        assert _password(bound_http).status_code == 202
        assert len(texts) == texted and len(mail) == mailed + 1

    def test_one_patients_number_is_not_used_for_another(self, bound_http, orgs, mail, texts):
        _save_number(bound_http, _signed_in(bound_http, mail), texts, mail=mail)
        texted = len(texts)
        assert _password(bound_http, OTHER).status_code == 401
        assert len(texts) == texted

    def test_with_only_a_gateway_and_no_number_nobody_is_locked_out(self, bound_http, orgs, texts, monkeypatch):
        for key in ("HOST", "USER", "PASSWORD"):
            monkeypatch.delenv(f"CLINICAL_SMTP_{key}", raising=False)
        sign_in_code.reset()
        response = _password(bound_http)
        assert response.status_code == 204 and SESSION in _cookies(response) and texts == []


class _Gateway(BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):  # noqa: N802
        _Gateway.seen.append((self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        self.send_response(200 if not self.path.endswith("/refuse") else 500)
        self.end_headers()

    def log_message(self, *args):
        pass


class TestTheGatewayItself:
    def test_numbers_are_written_the_international_way(self):
        assert sms_gateway.normalise_phone("+91 98765-43210") == "+919876543210"
        assert sms_gateway.normalise_phone("+1 (415) 555-0100") == "+14155550100"
        for bad in ("9876543210", "", None, "+0123456789", "+91abc", "+٩١٩٨٧٦٥٤٣٢١٠"):
            assert sms_gateway.normalise_phone(bad) is None, bad

    def test_a_plain_http_gateway_must_be_on_a_private_or_loopback_address(self):
        for ok in ("https://sms.example.com/message", "http://192.168.1.20:8080/message", "http://10.0.0.4/m", "http://127.0.0.1:9/m", "http://phone.local:8080/m"):
            assert sms_gateway._acceptable_url(ok), ok
        for bad in ("http://sms.example.com/message", "http://8.8.8.8/m", "ftp://192.168.1.2/m", "file:///etc/passwd", "http:///m"):
            assert not sms_gateway._acceptable_url(bad), bad

    def test_it_posts_the_message_with_basic_authentication(self, monkeypatch):
        server = HTTPServer(("127.0.0.1", 0), _Gateway)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            for key, value in (("URL", f"{base}/message"), ("USER", "gateway"), ("PASSWORD", "s3cret")):
                monkeypatch.setenv(f"CLINICAL_SMS_GATEWAY_{key}", value)
            _Gateway.seen.clear()
            sms_gateway.send("+91 98765 43210", "123456 is your code")
            ((path, auth, body),) = _Gateway.seen
            assert path == "/message" and body == {"message": "123456 is your code", "phoneNumbers": ["+919876543210"]}
            assert base64.b64decode(auth.split()[1]).decode() == "gateway:s3cret"
            monkeypatch.setenv("CLINICAL_SMS_GATEWAY_URL", f"{base}/refuse")
            with pytest.raises(sms_gateway.SmsNotSent):
                sms_gateway.send("+919876543210", "x")
        finally:
            server.shutdown()

    def test_off_means_off(self, monkeypatch):
        for key in ("URL", "USER", "PASSWORD"):
            monkeypatch.delenv(f"CLINICAL_SMS_GATEWAY_{key}", raising=False)
        assert not sms_gateway.enabled()
        with pytest.raises(sms_gateway.SmsNotSent):
            sms_gateway.send("+919876543210", "x")
