"""
clinical/federated_login.py
───────────────────────────
"Continue with Google" / "Continue with Microsoft" for PATIENTS WHO ALREADY HAVE A PORTAL ACCOUNT.

The provider proves who holds an e-mail address; it creates nothing. The person is signed in only if exactly one patient
credential of an active hospital has that address (`DataAccess.patient_login_verified_email`). No account is made, linked
or changed here, and staff cannot sign in this way.

THE ONE RULE THAT MATTERS: an `email` claim is not proof by itself. It is accepted only where the provider is the
authority for that address:
  * Google: `email_verified`, and the address is @gmail.com or belongs to a Google-hosted organisation (`hd`). For any
    other address Google only checked it once, perhaps years ago, and it may since have changed hands.
  * Microsoft: a personal account whose address is on a Microsoft consumer domain, or a work account carrying
    `xms_edov` (the domain owner verified the address). Without that, a Microsoft work tenant can put ANY address in
    `email`, including a patient's.

The ID token is read straight from the provider's token endpoint over TLS, using this service's client secret, so its
signature is not checked again (OpenID Connect Core 3.1.3.7, step 6). A token arriving by any other road is never read.

Nothing is switched on unless the operator sets `CLINICAL_PORTAL_PUBLIC_URL` and a provider's client id and secret.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional

PUBLIC_URL_ENV = "CLINICAL_PORTAL_PUBLIC_URL"  # the portal's own address, e.g. https://portal.example.org
STATE_SECONDS = 600  # how long a person has to finish at the provider

_GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
_MICROSOFT_PERSONAL_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"
_MICROSOFT_OWN_DOMAINS = frozenset(
    {"outlook.com", "outlook.in", "hotmail.com", "hotmail.co.uk", "live.com", "live.in", "msn.com"}
)


class SignInRefused(Exception):
    """The reason is for the code and its tests; the person is only told that it did not work."""


@dataclass(frozen=True)
class _Provider:
    name: str
    authorize_url: str
    token_url: str
    client_id_env: str
    client_secret_env: str


_PROVIDERS = {
    "google": _Provider(
        "google",
        "https://accounts.google.com/o/oauth2/v2/auth",
        "https://oauth2.googleapis.com/token",
        "CLINICAL_GOOGLE_CLIENT_ID",
        "CLINICAL_GOOGLE_CLIENT_SECRET",
    ),
    "microsoft": _Provider(
        "microsoft",
        "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "CLINICAL_MICROSOFT_CLIENT_ID",
        "CLINICAL_MICROSOFT_CLIENT_SECRET",
    ),
}


@dataclass(frozen=True)
class Settings:
    provider: _Provider
    client_id: str
    client_secret: str
    redirect_uri: str


def _public_url() -> Optional[str]:
    """https, or plain http on this computer only (development). Never taken from the request: a Host header is the caller's."""
    url = os.environ.get(PUBLIC_URL_ENV, "").strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1"):
        return url
    return None


def settings_for(name: str) -> Optional[Settings]:
    provider = _PROVIDERS.get(name)
    public = _public_url()
    if provider is None or public is None:
        return None
    client_id = os.environ.get(provider.client_id_env, "").strip()
    client_secret = os.environ.get(provider.client_secret_env, "").strip()
    if not client_id or not client_secret:
        return None
    return Settings(provider, client_id, client_secret, f"{public}/portal/oauth/{name}/callback")


def configured_providers() -> list[str]:
    return [name for name in _PROVIDERS if settings_for(name) is not None]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signature(settings: Settings, body: str) -> str:
    return _b64(hmac.new(settings.client_secret.encode(), f"portal-sign-in:{body}".encode(), hashlib.sha256).digest())


def begin(settings: Settings, now: Optional[float] = None) -> tuple[str, str]:
    """The address to send the browser to, and the value of the cookie that ties the answer to THIS browser."""
    state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    kept = {
        "p": settings.provider.name,
        "s": state,
        "n": nonce,
        "v": verifier,
        "x": int((time.time() if now is None else now) + STATE_SECONDS),
    }
    body = _b64(json.dumps(kept, separators=(",", ":")).encode())
    query = {
        "client_id": settings.client_id,
        "redirect_uri": settings.redirect_uri,
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "nonce": nonce,
        "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256",
        "prompt": "select_account",  # a shared computer must not sign in whoever used it last without asking
    }
    return f"{settings.provider.authorize_url}?{urllib.parse.urlencode(query)}", f"{body}.{_signature(settings, body)}"


def read_state(settings: Settings, cookie: str, state: str, now: Optional[float] = None) -> dict:
    """What `begin` kept, only if the cookie is ours, unexpired, for this provider and matches the returned `state`."""
    body, _, signature = (cookie or "").partition(".")
    if not body or not hmac.compare_digest(signature.encode(), _signature(settings, body).encode()):
        raise SignInRefused("state_cookie")
    kept = json.loads(_unb64(body))
    if kept["p"] != settings.provider.name or kept["x"] < (time.time() if now is None else now):
        raise SignInRefused("state_expired")
    if not hmac.compare_digest(kept["s"].encode(), (state or "").encode()):
        raise SignInRefused("state_mismatch")
    return kept


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):  # noqa: ANN002 -- the client secret is never re-sent to a second address
        return None


def exchange_code(settings: Settings, code: str, verifier: str) -> dict:
    """Trades the one-time code for the ID token's claims, at the provider's fixed token address."""
    form = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": settings.client_id,
            "client_secret": settings.client_secret,
            "redirect_uri": settings.redirect_uri,
            "code_verifier": verifier,
        }
    ).encode()
    request = urllib.request.Request(
        settings.provider.token_url, form, {"Content-Type": "application/x-www-form-urlencoded"}
    )
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=10) as answer:  # noqa: S310 -- fixed https address
        token = json.load(answer)["id_token"]
    return json.loads(_unb64(token.split(".")[1]))


def verified_email(settings: Settings, claims: dict, nonce: str, now: Optional[float] = None) -> str:
    """The address the provider vouches for, or SignInRefused."""
    moment = time.time() if now is None else now
    audience = claims.get("aud")
    if audience != settings.client_id:
        raise SignInRefused("audience")
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < moment:
        raise SignInRefused("expired")
    if not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
        raise SignInRefused("nonce")
    email = claims.get("email")
    if not isinstance(email, str) or email.count("@") != 1 or len(email) > 320:
        raise SignInRefused("no_email")
    domain = email.rsplit("@", 1)[1].strip().lower()

    if settings.provider.name == "google":
        if claims.get("iss") not in _GOOGLE_ISSUERS:
            raise SignInRefused("issuer")
        if claims.get("email_verified") not in (True, "true"):
            raise SignInRefused("email_not_verified")
        if domain != "gmail.com" and not claims.get("hd"):
            raise SignInRefused("google_is_not_the_authority")
        return email

    tenant = claims.get("tid")
    if not tenant or claims.get("iss") != f"https://login.microsoftonline.com/{tenant}/v2.0":
        raise SignInRefused("issuer")
    if tenant == _MICROSOFT_PERSONAL_TENANT and domain in _MICROSOFT_OWN_DOMAINS:
        return email
    if claims.get("xms_edov") in (True, 1, "1", "true"):
        return email
    raise SignInRefused("microsoft_address_not_verified")
