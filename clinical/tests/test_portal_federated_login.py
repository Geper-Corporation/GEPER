"""
"Continue with Google / Microsoft" for patients. The provider is a stand-in: `exchange_code` is replaced, so nothing
leaves this machine. Everything else (state cookie, which claims are believed, which account opens) is the real code.
"""

# ruff: noqa: F811  (fixtures are imported by name and requested as parameters, the repo idiom)

import time
from urllib.parse import parse_qs, urlsplit

import pytest

from clinical import federated_login
from clinical.tests.test_closure_data16_rpt19_withdrawn_reports import (  # noqa: F401  (fixtures)
    bound_http,
    owner_conn,
)
from clinical.tests.test_portal_email_login import SHARED, orgs  # noqa: F401  (fixture)

MINE = "own.a@portal.example"
PERSONAL_MICROSOFT = "9188040d-6c67-4c5b-b112-36a304b66dad"
SIGNED_IN = "/app/portal/dashboard"
REFUSED = "/app/portal/login?sso=failed"


@pytest.fixture()
def configured(monkeypatch):
    monkeypatch.setenv("CLINICAL_PORTAL_PUBLIC_URL", "https://portal.example")
    for name in ("GOOGLE", "MICROSOFT"):
        monkeypatch.setenv(f"CLINICAL_{name}_CLIENT_ID", f"{name.lower()}-client")
        monkeypatch.setenv(f"CLINICAL_{name}_CLIENT_SECRET", f"{name.lower()}-test-secret")


def google_claims(sent_nonce, email=MINE, **changed):
    claims = {
        "iss": "https://accounts.google.com",
        "aud": "google-client",
        "exp": time.time() + 300,
        "nonce": sent_nonce,
        "email": email,
        "email_verified": True,
        "hd": "portal.example",
    }
    claims.update(changed)
    return claims


def microsoft_claims(nonce, email, tenant, **changed):
    claims = {
        "iss": f"https://login.microsoftonline.com/{tenant}/v2.0",
        "tid": tenant,
        "aud": "microsoft-client",
        "exp": time.time() + 300,
        "nonce": nonce,
        "email": email,
    }
    claims.update(changed)
    return claims


# ─── which claims are believed (no database) ─────────────────────────────────


class TestWhichAddressIsBelieved:
    def _google(self, claims):
        return federated_login.verified_email(federated_login.settings_for("google"), claims, "n")

    def _microsoft(self, claims):
        return federated_login.verified_email(federated_login.settings_for("microsoft"), claims, "n")

    def test_google_hosted_and_gmail_addresses(self, configured):
        assert self._google(google_claims("n")) == MINE
        assert self._google(google_claims("n", "someone@gmail.com", hd=None)) == "someone@gmail.com"

    @pytest.mark.parametrize(
        "changed",
        [
            {"aud": "another-app"},
            {"aud": ["google-client", "another-app"]},
            {"exp": time.time() - 1},
            {"exp": None},
            {"nonce": "replayed"},
            {"iss": "https://accounts.google.com.evil.example"},
            {"email_verified": False},
            {"email_verified": None},
            {"hd": None},  # not Gmail and not hosted by Google: Google is not the authority for it
            {"email": None},
            {"email": "two@at@signs"},
        ],
    )
    def test_google_refusals(self, configured, changed):
        with pytest.raises(federated_login.SignInRefused):
            self._google(google_claims("n", **changed))

    def test_a_personal_outlook_account_and_a_domain_verified_work_account(self, configured):
        assert self._microsoft(microsoft_claims("n", "a@outlook.com", PERSONAL_MICROSOFT)) == "a@outlook.com"
        assert self._microsoft(microsoft_claims("n", "a@clinic.example", "tenant-1", xms_edov=True)) == "a@clinic.example"

    @pytest.mark.parametrize(
        "email,tenant,changed",
        [
            # the known attack: anyone can make a work tenant and write a patient's address into `email`
            (MINE, "attackers-tenant", {}),
            ("victim@outlook.com", "attackers-tenant", {}),
            (MINE, "attackers-tenant", {"xms_edov": False}),
            (MINE, "attackers-tenant", {"email_verified": True}),
            ("a@clinic.example", PERSONAL_MICROSOFT, {}),
            ("a@outlook.com", PERSONAL_MICROSOFT, {"iss": "https://login.microsoftonline.com/other/v2.0"}),
        ],
    )
    def test_microsoft_refusals(self, configured, email, tenant, changed):
        with pytest.raises(federated_login.SignInRefused):
            self._microsoft(microsoft_claims("n", email, tenant, **changed))

    def test_nothing_is_offered_unless_set_up(self, monkeypatch, configured):
        assert federated_login.configured_providers() == ["google", "microsoft"]
        monkeypatch.delenv("CLINICAL_MICROSOFT_CLIENT_SECRET")
        assert federated_login.configured_providers() == ["google"]
        monkeypatch.setenv("CLINICAL_PORTAL_PUBLIC_URL", "http://portal.example")  # plain http, not this computer
        assert federated_login.configured_providers() == []
        monkeypatch.setenv("CLINICAL_PORTAL_PUBLIC_URL", "http://localhost:8778")
        assert federated_login.configured_providers() == ["google"]

    def test_the_state_cookie_cannot_be_forged_aged_or_moved(self, configured):
        google = federated_login.settings_for("google")
        address, cookie = federated_login.begin(google, now=1000)
        state = parse_qs(urlsplit(address).query)["state"][0]
        assert federated_login.read_state(google, cookie, state, now=1001)["s"] == state
        body, signature = cookie.split(".")
        for bad_cookie, bad_state, when, settings in (
            ("", state, 1001, google),
            (f"{body}x.{signature}", state, 1001, google),
            (f"{body}.{signature[:-2]}AA", state, 1001, google),
            (cookie, "another", 1001, google),
            (cookie, state, 1000 + federated_login.STATE_SECONDS + 1, google),
            (cookie, state, 1001, federated_login.settings_for("microsoft")),
        ):
            with pytest.raises(federated_login.SignInRefused):
                federated_login.read_state(settings, bad_cookie, bad_state, now=when)


# ─── over HTTP, on the production database roles ─────────────────────────────


def _start(client, provider="google"):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    client.cookies.clear()
    response = client.get(f"/portal/oauth/{provider}/start", follow_redirects=False)
    assert response.status_code == 303, response.text
    asked = {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}
    cookie = response.headers["set-cookie"]
    client.cookies.clear()
    return asked, cookie


def _come_back(client, monkeypatch, claims_for, state=None, send_cookie=True):
    asked, cookie = _start(client)
    exchanged = []

    def stand_in(settings, code, verifier):
        exchanged.append((code, verifier))
        return claims_for(asked["nonce"])

    monkeypatch.setattr(federated_login, "exchange_code", stand_in)
    headers = {"Cookie": cookie.split(";")[0]} if send_cookie else {}
    response = client.get(
        "/portal/oauth/google/callback",
        params={"code": "one-time-code", "state": state or asked["state"]},
        headers=headers,
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return response, exchanged


def _session_cookies(response):
    from clinical.portal_endpoints import _PATIENT_SESSION_COOKIE

    return [c for c in response.headers.get_list("set-cookie") if c.startswith(f"{_PATIENT_SESSION_COOKIE}=")]


@pytest.mark.bound_tenancy
class TestOverHttp:
    def test_off_by_default(self, bound_http, orgs, monkeypatch):
        monkeypatch.delenv("CLINICAL_PORTAL_PUBLIC_URL", raising=False)
        assert bound_http.get("/portal/oauth/providers").json() == {"providers": []}
        assert bound_http.get("/portal/oauth/google/start", follow_redirects=False).status_code == 404

    def test_start_sends_the_browser_to_google_with_its_protections(self, bound_http, orgs, configured):
        asked, cookie = _start(bound_http)
        assert asked["redirect_uri"] == "https://portal.example/portal/oauth/google/callback"
        assert asked["code_challenge_method"] == "S256" and asked["state"] and asked["nonce"]
        assert "google-test-secret" not in str(asked) + cookie
        assert all(flag in cookie.lower() for flag in ("httponly", "secure", "samesite=lax", "path=/portal/oauth"))

    def test_a_patient_with_that_address_is_signed_in_as_themselves(self, bound_http, orgs, configured, monkeypatch):
        response, exchanged = _come_back(bound_http, monkeypatch, lambda n: google_claims(n, MINE.upper()))
        assert response.headers["location"] == SIGNED_IN
        assert len(exchanged) == 1
        (session,) = _session_cookies(response)
        assert all(flag in session.lower() for flag in ("httponly", "secure", "samesite=strict", "path=/portal"))
        bound_http.cookies.clear()
        me = bound_http.get("/portal/me", headers={"Cookie": session.split(";")[0]})
        assert me.json()["name"] == "Own a", me.text

    @pytest.mark.parametrize("email", ["stranger@portal.example", SHARED, "admin@a.example"])
    def test_no_account_two_hospitals_or_staff_opens_nothing(self, bound_http, orgs, configured, monkeypatch, email):
        response, _ = _come_back(bound_http, monkeypatch, lambda n: google_claims(n, email))
        assert response.headers["location"] == REFUSED
        assert not _session_cookies(response)

    @pytest.mark.parametrize(
        "change",
        [
            "UPDATE patient_logins SET disabled = TRUE WHERE org_id = %s",
            "UPDATE patient_logins SET locked_until = now() + interval '1 hour' WHERE org_id = %s",
            "UPDATE organisations SET disabled = TRUE WHERE org_id = %s",
        ],
    )
    def test_a_disabled_or_locked_account_stays_shut(self, bound_http, orgs, owner_conn, configured, monkeypatch, change):
        with owner_conn.cursor() as cur:
            cur.execute(change, (orgs["a"]["org_id"],))
        owner_conn.commit()
        response, _ = _come_back(bound_http, monkeypatch, google_claims)
        assert response.headers["location"] == REFUSED
        assert not _session_cookies(response)

    @pytest.mark.parametrize("forged", [{"state": "made-up"}, {"send_cookie": False}])
    def test_an_answer_this_browser_did_not_ask_for_is_never_exchanged(self, bound_http, orgs, configured, monkeypatch, forged):
        response, exchanged = _come_back(bound_http, monkeypatch, google_claims, **forged)
        assert response.headers["location"] == REFUSED
        assert exchanged == [] and not _session_cookies(response)

    def test_the_provider_being_down_is_the_same_refusal(self, bound_http, orgs, configured, monkeypatch):
        def broken(_nonce):
            raise OSError("no route to provider")

        response, _ = _come_back(bound_http, monkeypatch, broken)
        assert response.headers["location"] == REFUSED
        assert response.headers["cache-control"] == "no-store"


class TestTheTradeWithTheProvider:
    """The real `exchange_code`, against a token address served by this test."""

    def test_the_secret_and_verifier_are_posted_and_a_redirect_is_not_followed(self, configured):
        import base64
        import dataclasses
        import json
        import threading
        import urllib.error
        from http.server import BaseHTTPRequestHandler, HTTPServer

        seen = []
        claims = {"email": MINE, "nonce": "n"}
        token = "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".s"

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                form = self.rfile.read(int(self.headers["Content-Length"])).decode()
                seen.append((self.path, {k: v[0] for k, v in parse_qs(form).items()}))
                if self.path == "/moved":
                    self.send_response(307)
                    self.send_header("Location", "/token")
                    self.end_headers()
                    return
                body = json.dumps({"id_token": token}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Provider)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            google = federated_login.settings_for("google")

            def at(path):
                url = f"http://127.0.0.1:{server.server_port}{path}"
                return dataclasses.replace(google, provider=dataclasses.replace(google.provider, token_url=url))

            assert federated_login.exchange_code(at("/token"), "the-code", "the-verifier") == claims
            sent = seen[0][1]
            assert sent["code"] == "the-code" and sent["code_verifier"] == "the-verifier"
            assert sent["client_secret"] == "google-test-secret" and sent["grant_type"] == "authorization_code"
            with pytest.raises(urllib.error.HTTPError):
                federated_login.exchange_code(at("/moved"), "the-code", "the-verifier")
            assert [path for path, _ in seen] == ["/token", "/moved"]
        finally:
            server.shutdown()
            server.server_close()
