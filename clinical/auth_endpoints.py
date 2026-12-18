"""
clinical/auth_endpoints.py
──────────────────────────
THE HTTP AUTHENTICATION SURFACE (w132). Two login routes, one mechanism.

`POST /auth/login`   -> DataAccess.login          -> `sessions`         (staff)
`POST /portal/login` -> DataAccess.patient_login  -> `patient_sessions` (patient)

TWO ROUTES, AND THE ROUTE IS WHAT NAMES THE PRINCIPAL. Neither handler
consults the other's store, and that is the whole reason there are two of
them. A single endpoint that tried both stores could not avoid disclosing
which one an address lives in: the two methods each spend exactly ONE bcrypt
verification on an address absent from their own store
(`_equalise_password_work`), so "try A, then B" costs one unit for a patient
address and two for a staff address — a whole deliberate cost-12 work factor,
separable by one unrepeated request, with no statistics required. Equalising
that would mean a new combined authentication method inside
`data_access.py`, which is a second authentication policy wearing a different
hat. A request to `/portal/login` is a request to authenticate against
`patient_logins`, full stop.

WHY THIS MODULE AND NOT `portal_endpoints.py`. That file records the reason:
adding one login route for patients only would make the patient surface the
reference implementation for staff authentication over HTTP. Both routes live
here so that neither is the other's precedent and so that anyone editing one
reads the other. (Its paragraph was rewritten in w138 — it used to claim
there was no HTTP login route for anyone, which these two routes made false.)

NO PREFIX ON THE ROUTER, DELIBERATELY. Each route declares its full path, so
this file cannot silently acquire a patient route under `/auth/` or a staff
route under `/portal/`.

WHAT IS NOT HERE:
  * NO LOGOUT **IN THIS FILE**, and the reason has changed (w138, Rule 3).
    This paragraph used to read "NO LOGOUT ... self-logout needs a new
    data-layer method for each principal, and that is a separate, rulable
    piece of work". That work was DONE, in the same wave: `terminate_my_
    session` and `terminate_my_patient_session` both exist, and
    `POST /auth/logout` and `POST /portal/logout` are both served — from
    `endpoints.py` and `portal_endpoints.py` respectively, each next to the
    dependency that authenticates it. `terminate_session`, which ends SOMEONE
    ELSE'S session, is still Administrator-gated and still has no route.
    So: no logout HERE, because a logout belongs with its principal's
    dependency, not with the login routes.
  * NO `/auth/me` ON THESE LOGIN ROUTES (IDN-21: a `GET /auth/me` does exist, in `clinical/endpoints.py`, on the session
    router). The login response is a 204 and a cookie. Anything in the
    body that differed between principals would be a classification oracle,
    and there is no UI to need it.
  * NO NEW `_create_system_session` CALL SITE. The four stay four. Sessions
    here are minted only by `login` / `patient_login`, which authenticate
    first.
  * NO CSRF TOKEN, NO CORS. (ONB-64: a state-changing request carrying a cross-site Origin / Sec-Fetch-Site is refused by
    `clinical.origin_guard.require_same_origin`, an application-level dependency on the app.) `SameSite=Strict` below is the
    primary control; the Origin check above is defence in depth.
    Stated so the absence is read as a gap with a
    reason, not as a box someone ticked.
"""

from __future__ import annotations

import functools
import ipaddress
import os
import threading
import time
import secrets
import uuid
from typing import Deque, Dict, Optional

from collections import deque

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from clinical import federated_login, sign_in_code, sms_gateway, staff_computers, staff_network
from clinical import shared_throttle as _shared_throttle
from clinical.data_access import (
    AuthenticationError,
    ConfigurationError,
    DataAccess,
    InvalidInvitationError,
    InvalidPasswordError,
    NotFoundError,
    OnboardingConflictError,
    OnboardingInputError,
    OrganisationChoiceRequiredError,
    SecondFactorEnrolmentRequiredError,
    StaffComputerError,
    StaffNetworkRefusedError,
)
from clinical.endpoints import _SESSION_COOKIE, _anonymous_refusal, _clear_session_cookie, _get_auth_data_access
from clinical.portal_endpoints import _PATIENT_SESSION_COOKIE
from clinical.route_classes import NoEchoRoute, PrivateRoute

# `route_class=NoEchoRoute` (WP4): a malformed request to a login or enrolment route is answered WITHOUT the pydantic `input` echo, which for an over-long
# `password` field sent the password back in the 422 (and, for a `missing` field, the whole body).
router = APIRouter(tags=["authentication"], route_class=NoEchoRoute)


# ─── the request bodies ──────────────────────────────────────────────────────
#
# HOSPITAL ONBOARDING (migration 0024, WP4): STAFF LOGIN NO LONGER NEEDS `org_id` (it is optional, see `StaffLoginRequest`); the paragraph below
# records why it used to be required and still is for the PATIENT login, the enrolment routes and the legacy path.
#
# `org_id` IS EXPLICIT, AND IT IS THE ONE OPEN RULING IN THIS FILE. An email
# is unique only WITHIN an organisation (`users_org_email_unique`,
# `patient_logins_org_email_unique`), so both data-layer methods require an
# org_id and a lookup keyed on the address alone would authenticate one
# tenant's user against another tenant's credential. Nothing in this
# repository derives an org_id from a hostname, a subdomain, a header or a
# path, so the body carries it: that is the only shape that needs no new
# lookup table and no new inference. If a deployment ruling later says "one
# organisation per hostname", it replaces this field and touches nothing else.
#
# It is NOT itself an oracle: `login` and `patient_login` both spend a full
# `_equalise_password_work` before refusing an unknown or disabled
# organisation, so a wrong org_id costs and answers exactly what a wrong
# password does.


class StaffLoginRequest(BaseModel):
    """
    `totp_code` is passed straight through to `DataAccess.login`, which uses
    it only when the account has a `totp_secret`. THIS IS NOT A CLAIM THAT MFA
    IS AVAILABLE. IDN-21 CORRECTION: this sentence described an earlier state. A `SecretCipher` implementation now
    exists (`FernetSecretCipher`, `data_access.py`) and `enrol_totp` has an Administrator route
    (`admin_endpoints.py`, `/users/{user_id}/totp`). Whether a given deployment can enrol anybody still depends on a
    cipher key being configured.
    The field exists so that an account enrolled by some other means can still
    log in, not to advertise a feature.
    """

    # AUTH-06: bounded. The submitted address is written to the append-only audit log on a failed login (and an unauthenticated
    # caller can name any organisation), so an unbounded string was an unbounded, undeletable write. 320 = the RFC 5321 maximum.
    email: str = Field(max_length=320)
    # HOSPITAL ONBOARDING (migration 0024, docs/review/ONBOARDING_DESIGN.md 2c / WP4). `org_id` is now OPTIONAL. Absent, the organisation is
    # resolved from the verified account (`DataAccess.login_resolving`); present, it is the legacy path, unchanged. It is the ONE organisation
    # identifier a client may send to the service, it is never trusted without the password proof, and a person with accounts in two
    # organisations is told so (409 `organisation_choice_required`) only AFTER the password opened both.
    org_id: Optional[uuid.UUID] = None
    password: str = Field(max_length=1024)
    totp_code: Optional[str] = Field(default=None, max_length=32)


class PatientLoginRequest(BaseModel):
    """
    A PATIENT SIGNS IN WITH AN E-MAIL ADDRESS OR A MOBILE NUMBER, and a password, and may then be asked for a
    `code_required` second factor.

    THIS DOCSTRING USED TO SAY THERE WAS NO SECOND FACTOR. It read "No second factor, and its absence is declared rather
    than forgotten ... this wave does not make it", while the handler below has called `_challenge_if_code_needed` since
    sign-in codes arrived and can answer 202 `code_required` with a challenge cookie. A reader who trusted this model
    learnt the opposite of what the route does, so the claim is corrected here rather than left to be discovered.

    0061: EXACTLY ONE OF `email` AND `phone`. In India a mobile number is what a patient has and an e-mail address often
    is not, and migration 0061 lets a credential be held by either. The handler, not a validator here, refuses a body
    that carries both or neither: both are optional on the wire so that every client written against the e-mail-only
    shape keeps working unchanged.
    """

    email: Optional[str] = Field(default=None, max_length=320)  # AUTH-06
    # 0061: the mobile number, as the patient types it off their own phone. Matched after normalisation to E.164.
    phone: Optional[str] = Field(default=None, max_length=32)
    # OPTIONAL: a patient signs in with e-mail and password. It is sent only to answer 409 `organisation_choice_required`, with one of the
    # organisations that answer named, and is never trusted without the password proof.
    org_id: Optional[uuid.UUID] = None
    password: str = Field(max_length=1024)
    # INDIA PRIVACY (migration 0060): OPTIONAL, sent only to answer 409 `organisation_choice_required` when the password opened several
    # ACCOUNTS (for example the person's own and a guardian's login for a child): the chosen entry's `account_id`. Never trusted
    # without the password proof.
    account_id: Optional[uuid.UUID] = None


# ─── the in-process login throttle ───────────────────────────────────────────


class _InProcessLoginThrottle:
    """
    A fixed-window attempt counter, keyed on the source address, IN THIS
    PROCESS ONLY.

    ╔═══════════════════════════════════════════════════════════════════════╗
    ║ WHAT THIS IS NOT. Read this before relying on it.                     ║
    ║                                                                       ║
    ║  * IT IS PER-PROCESS. Two uvicorn workers are two independent         ║
    ║    counters, so N workers multiply every limit below by N. It does    ║
    ║    NOT hold across workers and it does NOT hold across replicas.      ║
    ║  * IT RESETS ON RESTART. A deploy, a crash or an OOM kill clears      ║
    ║    every window. An attacker who can induce a restart clears it too.  ║
    ║  * IT TRUSTS THE SOCKET, AND `X-Forwarded-For` ONLY FROM PROXIES THE  ║
    ║    OPERATOR HAS NAMED (founder decision, AUTH-02). Out of the box     ║
    ║    nothing is trusted: the header is ignored and the key is the       ║
    ║    socket peer, so behind a reverse proxy the limit is a GLOBAL cap.  ║
    ║    Set CLINICAL_TRUSTED_PROXIES (comma-separated addresses or CIDR    ║
    ║    networks) and, for a request whose peer is one of them, the key    ║
    ║    is the rightmost `X-Forwarded-For` hop that is NOT itself a        ║
    ║    trusted proxy. A request from any other peer, or with a header     ║
    ║    that is missing or malformed, is keyed on the peer as before: a    ║
    ║    caller cannot choose its own key.                                  ║
    ║  * IT IS NOT A RATE LIMITER FOR THE SERVICE. It guards the two login  ║
    ║    routes. Nothing else is throttled.                                 ║
    ║  * IPv6 IS KEYED PER ADDRESS, not per /64, so a caller with a routed  ║
    ║    prefix has as many buckets as they have addresses.                 ║
    ╚═══════════════════════════════════════════════════════════════════════╝

    WHAT IT IS FOR, precisely. Per-account lockout
    (MAX_FAILED_LOGIN_ATTEMPTS = 5, LOCKOUT_MINUTES = 30) counts the wrong
    thing for two attacks that a public login route creates:

      * CREDENTIAL STUFFING — one password against ten thousand addresses
        never reaches 5 on any single account, so the lockout never fires;
      * LOCKOUT ABUSE — five wrong passwords lock an account for thirty
        minutes, the counter resets only on a SUCCESSFUL login by that same
        account (so the victim cannot clear it), there is no administrative
        unlock anywhere in this repository, and nothing limits how often an
        attacker repeats it. In a clinical system that is an availability
        attack, and availability is a safety property.

    Both are attempts-per-source problems and this counts attempts per source.
    THE LOCKOUT POLICY IS UNCHANGED AND UNWEAKENED — this sits in front of it;
    it does not replace it, soften it, or add a second authentication policy.
    A caller who exhausts the window is refused by rate, not by credential,
    and no credential is examined and no database connection is opened for
    the refused request.

    NO NEW DEPENDENCY. `slowapi` and friends were not added: that is a
    dependency decision this wave was not given. The cost of that is
    everything in the box above. A limiter whose weaknesses are written down
    is worth more than one presented as complete.
    """

    def __init__(self, max_attempts: int, window_seconds: float, max_tracked_sources: int) -> None:
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._max_tracked_sources = max_tracked_sources
        # A lock, because uvicorn runs sync dependencies in a thread pool and
        # two threads pruning one deque is a mutation during iteration.
        self._lock = threading.Lock()
        self._windows: Dict[str, Deque[float]] = {}

    def check(self, source: str, now: Optional[float] = None) -> Optional[int]:
        """
        Record an attempt from `source`. Returns None to allow it, or the
        number of seconds until the window frees up to refuse it.

        The monotonic clock, not the wall clock: a clock step backwards must
        not hand out a free window, and one forwards must not lock anybody out
        for a day.
        """
        moment = time.monotonic() if now is None else now
        with self._lock:
            window = self._windows.setdefault(source, deque())
            while window and window[0] <= moment - self._window_seconds:
                window.popleft()
            if len(window) >= self._max_attempts:
                return max(1, int(window[0] + self._window_seconds - moment) + 1)
            window.append(moment)
            # AFTER the insert, not before: evicting first leaves room for the
            # new key and the table settles at the cap PLUS ONE, which is the
            # kind of off-by-one a bound is worthless with. The entry just
            # added has the newest timestamp, so it is never the one dropped.
            self._evict(moment)
            return None

    def _evict(self, moment: float) -> None:
        """
        Bound the memory. An unbounded dict keyed on an attacker-chosen source
        address is itself a denial-of-service lever — the fix for one must not
        be the other. Fully expired windows go first; if the table is still
        over its cap, the oldest are dropped, which at worst gives the dropped
        source a fresh window.
        """
        for key in [k for k, w in self._windows.items() if not w or w[-1] <= moment - self._window_seconds]:
            del self._windows[key]
        if len(self._windows) <= self._max_tracked_sources:
            return
        for key in sorted(self._windows, key=lambda k: self._windows[k][-1])[
            : len(self._windows) - self._max_tracked_sources
        ]:
            del self._windows[key]

    def reset(self) -> None:
        """For tests. Nothing in a request path calls this."""
        with self._lock:
            self._windows.clear()


def _int_env(name: str, default: int) -> int:
    """
    OPS-N11. Unset or empty -> the default. A value that is SET but is not a positive integer used to fall back to the default
    silently, so an operator who typed `CLINICAL_LOGIN_MAX_ATTEMPTS_PER_WINDOW=5O` (or 0, or -1) believed a tighter login limit
    was in force while the default ran. It now refuses to start, naming the variable (never echoing a secret: these are limits).
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(
            f"{name}={raw!r} is not a whole number; set a positive integer or unset it to use {default}."
        ) from None
    if value <= 0:
        raise ValueError(f"{name}={value} must be a positive integer; set one or unset it to use {default}.")
    return value


# Ten attempts per source per minute. Chosen against the lockout policy rather
# than out of the air: five wrong passwords lock one account, so one source
# can cost at most two account-lockouts per minute, while a person mistyping a
# password twice is never touched.
# BE-008: the in-process counter is the first layer, and a SHARED counter in the database (clinical/shared_throttle.py, migration 0032) is the second,
# so the limit holds across workers and replicas. Same limits, same variables.
_LOGIN_MAX_ATTEMPTS = _int_env("CLINICAL_LOGIN_MAX_ATTEMPTS_PER_WINDOW", 10)
_LOGIN_WINDOW_SECONDS = _int_env("CLINICAL_LOGIN_WINDOW_SECONDS", 60)
_LOGIN_MAX_TRACKED = _int_env("CLINICAL_LOGIN_MAX_TRACKED_SOURCES", 4096)
_shared_throttle.validate_configuration()
_LOGIN_THROTTLE = _shared_throttle.SharedThrottle(
    "login",
    _InProcessLoginThrottle(_LOGIN_MAX_ATTEMPTS, _LOGIN_WINDOW_SECONDS, _LOGIN_MAX_TRACKED),
    max_attempts=_LOGIN_MAX_ATTEMPTS,
    window_seconds=_LOGIN_WINDOW_SECONDS,
    role="auth",
)


_TRUSTED_PROXIES_ENV = "CLINICAL_TRUSTED_PROXIES"


@functools.lru_cache(maxsize=16)
def _parse_trusted_proxies(raw: str) -> tuple:
    """The networks named by a comma-separated list. An entry that is not an address or network is DROPPED (trusting fewer
    proxies is the safe direction), never guessed at."""
    networks = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            network = ipaddress.ip_network(part, strict=False)
        except ValueError:
            continue
        if network.prefixlen == 0 or network.network_address.is_unspecified:
            # VF-07 / B8: "every peer is a proxy" is never believed here, whatever the configuration says (start-up and /readyz
            # also refuse it by name: clinical/trusted_proxies.py).
            continue
        networks.append(network)
    return tuple(networks)


def _trusted_proxy_networks() -> tuple:
    return _parse_trusted_proxies(os.environ.get(_TRUSTED_PROXIES_ENV, ""))


def _effective_client_host(request: Request) -> Optional[str]:
    """
    The address attributed to the caller (founder decision, AUTH-02: trust only explicitly configured proxies).

    With no `CLINICAL_TRUSTED_PROXIES` configured, or when the socket peer is NOT one of them, this is the socket peer and
    `X-Forwarded-For` is not read at all. When the peer IS a configured proxy, the header is read from the right: each hop
    that is itself a trusted proxy is skipped, and the first hop that is not is the client. A missing or malformed header
    (or one whose hops are all trusted proxies) falls back to the peer, never to a guess, so a caller cannot choose the
    address it is attributed to by writing to the header.
    """
    client = request.client
    peer = client.host if client and client.host else None
    networks = _trusted_proxy_networks()
    if not networks or peer is None:
        return peer
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if not any(peer_ip in network for network in networks):
        return peer
    header = request.headers.get("x-forwarded-for")
    if not header:
        return peer
    for hop in reversed([h.strip() for h in header.split(",")]):
        try:
            hop_ip = ipaddress.ip_address(hop)
        except ValueError:
            return peer
        if not any(hop_ip in network for network in networks):
            return str(hop_ip)
    return peer


def _throttle_source(request: Request) -> str:
    """The attributed client address (see `_effective_client_host`), or a constant when there is none."""
    return _effective_client_host(request) or "unknown"


def _rate_limit_login(request: Request) -> None:
    """
    FastAPI dependency: the throttle, declared FIRST on both routes so it runs
    before `_get_data_access` — a refused request opens no connection, reads
    no row and costs no bcrypt.

    IT ANSWERS 429, NOT THE GENERIC 401, AND THAT IS DELIBERATE. The refusal
    parity this service holds to is about what an anonymous caller can learn
    about ACCOUNTS and about the DATABASE. A 429 discloses one fact — that
    this source has made too many requests — which the source already knows,
    which is independent of every account and of the database's state, and
    which a client needs in order to back off rather than hammer. Collapsing
    it into the 401 would make an honest client indistinguishable from a
    guessing one, to itself.
    """
    retry_after = _LOGIN_THROTTLE.check(_throttle_source(request))
    if retry_after is None:
        return
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many login attempts. Try again shortly.",
        headers={"Retry-After": str(retry_after)},
    )


# ─── the cookie ──────────────────────────────────────────────────────────────


def _set_session_cookie(response: Response, name: str, session_id: object, path: str) -> None:
    """
    THE ONLY PLACE IN THIS REPOSITORY THAT SETS A COOKIE, and before w132
    there was none at all — `set_cookie` occurred zero times in the whole
    tree, tests included. So these flags are not "the defaults someone left";
    they are the first decision anybody has made about them, and a second
    route setting its own cookie with its own flags is the regression the
    census test exists to catch.

    Each flag, with the reason from this system rather than from a checklist:

      httponly=True  The session id IS the entire bearer credential — both
                     dependencies accept it from an `Authorization: Bearer`
                     header as readily as from the cookie. A script that can
                     read it holds a full session.
      secure=True    Nothing in this repository terminates TLS. The flag does
                     not provide TLS; it stops the browser sending the
                     credential over a channel that has none. NOTE THE
                     CONSEQUENCE: over plain HTTP the cookie is set and never
                     sent back, so TLS termination and this flag are one
                     decision and must land together.
      samesite=      The CSRF control, and the only one this wave ships.
        "strict"     Affordable here because nothing cross-navigates into the
                     clinical service. It does NOT close login CSRF — a
                     cross-site POST that SETS a cookie is not governed by the
                     victim's cookie being withheld — and closing that needs
                     an Origin check, which needs a ruling on the portal's
                     origin that does not exist.
      path           `/` for staff, `/portal` for patient, so a browser
                     holding both does not send the patient credential to
                     staff routes at all.
      max_age        OMITTED, so it is a session cookie. The server-side
                     `expires_at` (SESSION_ABSOLUTE_HOURS = 24) is the
                     authority; a max_age that disagreed would be a second
                     answer to "when does this end".
      domain         OMITTED, so it is host-only. Setting it widens the cookie
                     to every subdomain, which is a decision nobody has made.
    """
    response.set_cookie(
        key=name,
        value=str(session_id),
        httponly=True,
        secure=True,
        samesite="strict",
        path=path,
    )


def _computer_key(request: Request) -> Optional[str]:
    """Migration 0058: the browser's registered-computer key (its `geper_computer` cookie), or None."""
    return request.cookies.get(staff_computers.COOKIE)


def _set_computer_cookie(response: Response, key: str) -> None:
    """
    Migration 0058 (clinical/staff_computers.py): the key of a registered hospital computer. The same flags as `_set_session_cookie` and for
    the same reasons (httponly: the key is a credential; secure; samesite strict; host-only, path `/`), EXCEPT `max_age`: this cookie must
    outlive every session, because it is what makes this browser a registered computer. 400 days is the longest a browser keeps one.
    """
    response.set_cookie(
        key=staff_computers.COOKIE,
        value=key,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
        max_age=staff_computers.COOKIE_MAX_AGE_SECONDS,
    )


def _client_ip(request: Request) -> Optional[str]:
    """
    The attributed client address (`_effective_client_host`: the socket peer, or the forwarded client when the peer is a
    configured trusted proxy), if it is an IP address; otherwise None.

    `sessions.ip_address` and `patient_sessions.ip_address` are INET, so a
    non-address peer name (a unix socket, a test client) must not be handed
    to the INSERT. `X-Forwarded-For` is read ONLY from a configured trusted
    proxy (founder decision, AUTH-02): from anybody else it would let any
    caller write a chosen address into the session and audit records,
    poisoning exactly the attribution those columns exist to provide.
    """
    host = _effective_client_host(request)
    if not host:
        return None
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return None


# ─── the two routes ──────────────────────────────────────────────────────────
#
# THE REFUSAL IS ONE OBJECT AND IT IS THE SAME OBJECT THE SESSION DEPENDENCIES
# USE. `_anonymous_refusal()` — 401, `{"detail": "Authentication failed."}`.
# `login()` has eight failure reasons and `patient_login()` six; all fourteen
# go to the audit log and none reaches the caller. The caller learns nothing;
# the audit log learns everything.


def _refuse_uniformly(call):
    """
    Run a data-layer authentication call and convert EVERY failure into the
    one refusal.

    `AuthenticationError` is the expected one. The other two are not
    decoration:

      * `ConfigurationError` — THE DEFECT THIS WAVE WAS TOLD NOT TO SHIP
        AROUND. `login()` raises it, not `AuthenticationError`, when an
        account has a `totp_secret` and the layer has no cipher or verifier
        — which is EVERY construction that exists, since no non-test
        `DataAccess(...)` passes either. A handler catching only
        `AuthenticationError` would answer 500 for an MFA-enrolled address
        and 401 for every other, which is an existence-and-kind oracle on the
        status channel that no timing equalisation touches. It is unreachable
        today only because nobody can enrol; it becomes reachable the moment
        anyone inserts a secret by hand, and it would have become reachable
        silently.
      * `Exception` — the backstop, and the reason is that a login route is
        the one place where "your credentials are wrong" and "something went
        wrong here" must be the same answer. A caller who can tell a crash
        from a refusal can hunt for inputs that crash. The cost is honest and
        is stated: a genuine bug on this path is reported to the caller as a
        401. The audit trail is where it is visible — every data-layer failure
        path logs before it raises — and `/readyz` is where infrastructure
        state is reported on purpose.
    """
    try:
        return call()
    except StaffNetworkRefusedError:
        # HOSPITAL NETWORK ONLY (migration 0051): raised only AFTER the credentials were proven (the organisation's own network list said
        # no), so it tells nothing to anyone without them; the application's handler answers it 403 `{"detail", "code"}`. No session exists.
        raise
    except SecondFactorEnrolmentRequiredError:
        # AUTH-15: raised only after the password (and every earlier refusal) passed, so this answer tells nothing to anyone who
        # does not hold the password. No session, no cookie; the person is told to enrol.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="second_factor_enrolment_required",
        )
    except OrganisationChoiceRequiredError:
        # HOSPITAL ONBOARDING (2c). Raised by `login_resolving` ONLY after the password was proven for accounts in more than one active
        # organisation, so (like the two answers above) it discloses nothing to anyone who does not hold the password. The staff-login handler
        # turns it into the 409 body; it must not be flattened into the generic refusal here.
        raise
    except (AuthenticationError, ConfigurationError):
        raise _anonymous_refusal()
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 -- see the docstring; uniformity is the point
        raise _anonymous_refusal()


# ─── HOSPITAL NETWORK ONLY (migration 0051, clinical/staff_network.py) ─────────────────────────────────────────────────────
#
# THE PRE-CHECK, BEFORE ANY CREDENTIAL. Every staff sign-in route (login, the two first-enrolment routes, the four token routes) declares
# `_require_known_staff_network` right AFTER its throttle: an address that is inside no organisation's network list and not in the setup
# networks is refused 403 `outside_hospital_network` (or `hospital_network_not_configured` on an installation with no network at all)
# before a password, code or token is looked at, so an outsider learns nothing about any credential. The resolved organisation's OWN list
# is checked later, after the credentials were proven and before a session is minted (`staff_network.login_gate`, armed around the one
# data-layer call). The address is `_client_ip`: the socket peer, or the forwarded client only from a configured trusted proxy.


def _staff_network_verdict(request: Request, dao: DataAccess = Depends(_get_auth_data_access)) -> Optional[str]:
    """None when the caller's address passes the pre-check (always None while the pin is off), otherwise the refusal code. A failure to
    read is the one anonymous refusal, like every other failure on these routes (w132 fix B: the status must not report the database)."""
    if not staff_network.gate_enforced():
        return None
    try:
        return dao.staff_network_precheck(_client_ip(request))
    except Exception:  # noqa: BLE001 -- uniformity, see `_refuse_uniformly`
        raise _anonymous_refusal()


def _require_known_staff_network(verdict: Optional[str] = Depends(_staff_network_verdict)) -> None:
    if verdict is not None:
        raise StaffNetworkRefusedError(verdict)


class StaffNetworkAnswer(BaseModel):
    allowed: bool


@router.get(
    "/auth/staff-network",
    response_model=StaffNetworkAnswer,
    summary="Whether staff sign-in is available from the caller's network (nothing else is disclosed)",
    responses={200: {"description": '`{"allowed": true|false}` and nothing else'}},
)
def staff_network_status(verdict: Optional[str] = Depends(_staff_network_verdict)) -> Response:
    """
    For the staff console's sign-in page: may this address try to sign in at all (the same pre-check the sign-in routes apply)? The answer
    is one boolean: no organisation, range, address or reason. It does not promise that sign-in will succeed: after the credentials, the
    person's own organisation's list decides.
    """
    return JSONResponse(status_code=200, content={"allowed": verdict is None})


# ─── HOSPITAL COMPUTERS ONLY (migration 0058, clinical/staff_computers.py) ─────────────────────────────────────────────────
# Two routes for the sign-in page, before anyone is signed in, both behind the hospital-network pre-check: whether this browser is a
# registered computer, and the registration of this browser with the one-time code an Administrator issued. Neither names an organisation.


class StaffComputerAnswer(BaseModel):
    required: bool
    registered: bool


class ComputerRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(max_length=64)


class ComputerRegistered(BaseModel):
    name: str


@router.get(
    "/auth/computer",
    response_model=StaffComputerAnswer,
    summary="Whether this browser is a registered hospital computer (nothing else is disclosed)",
    responses={
        200: {"description": '`{"required": bool, "registered": bool}` and nothing else'},
        403: {"description": "Outside the hospital network"},
    },
)
def staff_computer_status(
    request: Request,
    _network: None = Depends(_require_known_staff_network),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """For the sign-in page: whether the registered-computer rule is in force (`required`) and whether this browser's key names a registered
    computer (`registered`). No organisation, name or reason. It does not promise sign-in: the person's own organisation decides."""
    if not staff_computers.gate_enforced():
        return JSONResponse(status_code=200, content={"required": False, "registered": True})
    try:
        registered = dao.staff_computer_key_registered(_computer_key(request))
    except Exception:  # noqa: BLE001 -- uniformity, as the other routes before sign-in
        raise _anonymous_refusal()
    # one boolean with no secret in it: like `/auth/staff-network`, no Cache-Control (the header census pins that)
    return JSONResponse(status_code=200, content={"required": True, "registered": bool(registered)})


@router.post(
    "/auth/computer/register",
    response_model=ComputerRegistered,
    summary="Register this browser as a hospital computer with the one-time code an Administrator issued",
    responses={
        200: {"description": "Registered; the computer's key cookie is set and the computer's name is returned"},
        400: {"description": "`invalid_computer_code`: not valid, used, expired, or withdrawn (one answer)"},
        403: {"description": "Outside the hospital network"},
        429: {"description": "Too many attempts from this source"},
    },
)
def register_staff_computer(
    payload: ComputerRegisterRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_login),
    _network: None = Depends(_require_known_staff_network),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """`DataAccess.register_staff_computer_with_code`, and nothing else. Throttled as sign-in is; the code is single use and short-lived."""
    try:
        done = dao.register_staff_computer_with_code(payload.code, ip_address=_client_ip(request))
    except StaffComputerError as exc:
        return JSONResponse(status_code=400, content=staff_computers.refusal_body(exc.code), headers=_NO_STORE)
    except Exception:  # noqa: BLE001 -- uniformity
        raise _anonymous_refusal()
    response = JSONResponse(status_code=200, content={"name": done["name"]}, headers=_NO_STORE)
    _set_computer_cookie(response, done["key"])
    return response


@router.post(
    "/auth/login",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Authenticate a STAFF user and open a session (the organisation is optional)",
    responses={
        204: {"description": "Authenticated; the session cookie is set"},
        401: {"description": "Authentication failed (any reason: one generic answer)"},
        403: {
            "description": "`second_factor_enrolment_required`: the password was right but the account has no second factor"
        },
        409: {
            "description": "`organisation_choice_required` (body also carries `organisations`): the SAME password opened accounts in "
            "several organisations; send `org_id` of one of them. Raised only after the password was proven"
        },
        429: {"description": "Too many login attempts from this source"},
    },
)
def staff_login(
    payload: StaffLoginRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_login),
    _network: None = Depends(_require_known_staff_network),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """
    Authenticate against `users` and mint a `sessions` row.

    THE RESPONSE BODY IS EMPTY, DELIBERATELY. No role list, no user name, no
    organisation name — nothing that differs between principals or between
    accounts, because anything that did would be a classification oracle on a
    route anybody can call. A 204 and a `Set-Cookie` is the whole answer.

    This handler calls `DataAccess.login_resolving` and nothing else (WP4: with an `org_id` that method IS `login`, with the same errors, audit row
    and timing; without one it resolves the organisation from the verified account, always spending exactly three bcrypt verifications). It does
    not, and must not, consult `patient_logins`.

    THE ONE DIFFERENTIATED ANSWER BESIDES 403 `second_factor_enrolment_required` is 409 `organisation_choice_required`, and both are produced
    only AFTER the password verified: unknown address, wrong password, locked or disabled account, system account and a pending / suspended
    organisation are the one generic 401, byte for byte. No cookie is set on a 409.
    """
    try:
        with staff_network.login_gate(_client_ip(request)), staff_computers.login_gate(_computer_key(request)):
            session = _refuse_uniformly(
                lambda: dao.login_resolving(
                    payload.email,
                    payload.password,
                    payload.org_id,
                    payload.totp_code,
                    ip_address=_client_ip(request),
                    user_agent=request.headers.get("user-agent"),
                )
            )
    except OrganisationChoiceRequiredError as choice:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "detail": "organisation_choice_required",
                "organisations": [{"org_id": str(o["org_id"]), "name": o["name"]} for o in choice.organisations],
            },
            headers={"Cache-Control": "no-store"},
        )
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _set_session_cookie(response, _SESSION_COOKIE, session.token or session.session_id, path="/")
    return response


class EnrolBeginRequest(BaseModel):
    """AUTH-15 step 1 of the first enrolment: the same three identifiers as login plus the Administrator-issued one-time code. ONB-52: `org_id`
    is OPTIONAL, as for `/auth/login`; without it the organisation is resolved from the verified account (password and enrolment code), never
    from anything the client claims."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(max_length=320)
    org_id: Optional[uuid.UUID] = None
    password: str = Field(max_length=1024)
    enrolment_code: str = Field(max_length=256)


class EnrolBeginResponse(BaseModel):
    """The secret and backup codes are returned ONCE (never stored in readable form); `ticket` is sent back unchanged to complete."""

    secret: str
    provisioning_uri: str
    backup_codes: list[str]
    ticket: str


class EnrolCompleteRequest(EnrolBeginRequest):
    ticket: str = Field(max_length=4096)
    totp_code: str = Field(max_length=64)
    new_password: Optional[str] = Field(default=None, max_length=1024)


@router.post(
    "/auth/enrol-second-factor/begin",
    response_model=EnrolBeginResponse,
    summary="Begin the secure first enrolment of a staff member's second factor (password + one-time enrolment code)",
    responses={
        200: {"description": "The secret, backup codes and ticket; nothing is stored and no session is opened"},
        401: {"description": "Authentication failed (any reason: one generic answer)"},
        429: {"description": "Too many attempts from this source"},
    },
)
def begin_second_factor_enrolment(
    payload: EnrolBeginRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_login),
    _network: None = Depends(_require_known_staff_network),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> EnrolBeginResponse:
    """AUTH-15. Every refusal is the one generic 401 (the same discipline as login), counted toward the account's lockout. ONB-52: `org_id`
    is optional; without it the account's organisation is resolved after the password is verified (generic 401 when it cannot be)."""
    begun = _refuse_uniformly(
        lambda: dao.begin_second_factor_enrolment(
            payload.email, payload.org_id, payload.password, payload.enrolment_code, ip_address=_client_ip(request)
        )
    )
    return EnrolBeginResponse(
        secret=begun.secret,
        provisioning_uri=begun.provisioning_uri,
        backup_codes=begun.backup_codes,
        ticket=begun.ticket,
    )


@router.post(
    "/auth/enrol-second-factor/complete",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Complete the first enrolment with the first authenticator code; opens the session",
    responses={
        204: {"description": "Enrolled; the session cookie is set (this session has proved the second factor)"},
        401: {"description": "Authentication failed (any reason: one generic answer)"},
        429: {"description": "Too many attempts from this source"},
    },
)
def complete_second_factor_enrolment(
    payload: EnrolCompleteRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_login),
    _network: None = Depends(_require_known_staff_network),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """AUTH-15. The ONLY way a first factor becomes active and the only session this flow opens."""
    with staff_network.login_gate(_client_ip(request)), staff_computers.login_gate(_computer_key(request)):
        session = _refuse_uniformly(
            lambda: dao.complete_second_factor_enrolment(
                payload.email,
                payload.org_id,
                payload.password,
                payload.enrolment_code,
                payload.ticket,
                payload.totp_code,
                new_password=payload.new_password,
                ip_address=_client_ip(request),
                user_agent=request.headers.get("user-agent"),
            )
        )
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _set_session_cookie(response, _SESSION_COOKIE, session.token or session.session_id, path="/")
    return response


_portal_login_router = APIRouter(route_class=PrivateRoute)


@_portal_login_router.post(
    "/portal/login",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Authenticate a PATIENT and open a portal session",
    responses={
        202: {"description": "`code_required`: a code was e-mailed; send it to `/portal/login/code`"},
        204: {"description": "Authenticated; the patient session cookie is set"},
        401: {"description": "Authentication failed"},
        503: {"description": "`code_not_sent`"},
        409: {
            "description": "`organisation_choice_required` (body also carries `organisations`, each with `org_id`, `name`, `account_id` "
            "and `label`): the password opened several accounts (in several organisations, or the person's own and a guardian's login "
            "for a child); send `account_id` (or `org_id`) of one of them. Raised only after the password was proven"
        },
        429: {"description": "Too many login attempts from this source"},
    },
)
def patient_login(
    payload: PatientLoginRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_login),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """
    Authenticate against `patient_logins` and mint a `patient_sessions` row.

    THE SAME MECHANISM OVER A SECOND PRINCIPAL TABLE: the same hasher, the
    same dummy-hash equalisation, the same MAX_FAILED_LOGIN_ATTEMPTS and
    LOCKOUT_MINUTES, the same GENERIC_AUTH_ERROR, the same session windows,
    the same throttle and the same cookie helper. What differs is the table,
    the cookie name and the cookie path — and that is the whole of the
    difference, which is what "not a second authentication system" means.

    THIS HANDLER CALLS `DataAccess.patient_login_resolving` AND NOTHING ELSE
    (which finds the organisation from the verified credential and ends in
    `patient_login`). It does not, and must not, consult `users`. An address that is a staff address
    and nothing else must be refused here exactly as an address that exists
    nowhere is — same status, same body — and a handler that fell back to
    `login()` would answer differently, in time if not in text.
    """
    # 0061: exactly one identifier. This is a malformed REQUEST, not a failed attempt, and it tells a caller nothing
    # about any credential: the answer does not vary with whether either value names a login.
    if (payload.email is None) == (payload.phone is None):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="send either an e-mail address or a mobile number"
        )

    try:
        session = _refuse_uniformly(
            lambda: dao.patient_login_resolving(
                payload.phone if payload.phone is not None else payload.email,
                payload.password,
                payload.org_id,
                by="phone" if payload.phone is not None else "email",
                ip_address=_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                account_id=payload.account_id,
            )
        )
    except OrganisationChoiceRequiredError as choice:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "detail": "organisation_choice_required",
                "organisations": [
                    {
                        "org_id": str(o["org_id"]),
                        "name": o["name"],
                        "account_id": str(o["account_id"]),
                        "label": o["label"],
                    }
                    for o in choice.organisations
                ],
            },
        )
    try:
        challenge = _challenge_if_code_needed(request, session, payload.email, dao)  # may be None: see that helper
    except sign_in_code.CodeNotSent:
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": "code_not_sent"})
    if challenge is not None:
        response = JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={"detail": "code_required"})
        _set_second_step_cookie(response, _CHALLENGE_COOKIE, challenge, "strict", sign_in_code.CODE_SECONDS)
        return response
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _set_session_cookie(response, _PATIENT_SESSION_COOKIE, session.token or session.session_id, path="/portal")
    return response


# ─── the e-mailed code, and "trust this device" (patients only) ──────────────
#
# The rules are in `clinical/sign_in_code.py`.

_CHALLENGE_COOKIE = "geper_portal_code"
_DEVICE_COOKIE = "geper_portal_device"


def _set_second_step_cookie(response: Response, name: str, value: str, samesite: str, max_age: int) -> None:
    """
    The two cookies of the e-mailed code. Neither is a session. The one naming the waiting code is `strict`. The trusted
    device note must be `lax`, or it would be withheld when Google or Microsoft sends the browser back.
    """
    response.set_cookie(
        key=name, value=value, httponly=True, secure=True, samesite=samesite, path="/portal", max_age=max_age
    )


def _challenge_if_code_needed(
    request: Request, session, email: Optional[str], dao: Optional[DataAccess] = None
) -> Optional[str]:
    """None if the session may be handed over now; otherwise a code has been sent and the session is held for it."""
    account = str(session.patient_login_id)
    if not sign_in_code.enabled():
        return None
    # 0061 CORRECTION. This check was briefly moved BELOW the number lookup on the belief that `made_up_address(None)`
    # was true, so that a patient with a phone and no address was being handed a session with no second factor. It is
    # not: the function reads `(email or "")`, so a missing address is False and no such patient was ever skipped here.
    # Moving it did one real thing, and it was the wrong thing -- a DEVELOPMENT patient with a `.test` address and a
    # confirmed number would have been texted a code at a made-up number and locked out, which is precisely what this
    # escape hatch exists to prevent. It is back above the lookup, where it was.
    if sign_in_code.made_up_address(email or ""):
        return None
    if sign_in_code.trusts(request.cookies.get(_DEVICE_COOKIE, ""), account):
        return None
    # A confirmed mobile number gets the code as a text message; anyone without one gets it by e-mail, as before.
    phone = (
        dao.patient_login_phone(session.patient_login_id, session.org_id)
        if dao is not None and sign_in_code.sms_enabled()
        else None
    )
    if phone is None and not sign_in_code.mail_enabled():
        return None  # only texts are set up, and this patient has no confirmed number: no code can be sent, so none is asked for
    # 0061 FOLLOW-UP, THE MIRROR OF THE GUARD ABOVE. `email` is what the REQUEST carried, and since 0061 a patient may
    # sign in by NUMBER, in which case it carries no mailbox at all. Without the read below, such a patient fell through
    # to `hold(..., "", None)` on any deployment with mail and no SMS gateway -- and `hold` refuses an empty address
    # with CodeNotSent, which the route answers as a 503. The patient could not sign in AT ALL. No gateway is configured
    # in any deployment today, so that was every mobile-only patient, not an edge case.
    address = (email or "").strip()
    if phone is None and not address and dao is not None:
        # Their own address, from their own login row -- never a value from the request, which must not steer the code
        # to a different mailbox (the rule `hold` states for itself).
        address = (dao.patient_login_email(session.patient_login_id, session.org_id) or "").strip()
    if phone is None and not address:
        # NOTHING can carry a code to this patient: no usable number and no address. A code is not asked for, exactly as
        # in the mirror case above. A blanket return here would be wrong -- a patient who HAS a mailbox is still
        # challenged, so the second factor never depends on which of their own contacts they happened to type.
        return None
    return sign_in_code.hold(str(session.token or session.session_id), account, address, phone)


class SignInCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=12)
    trust_device: bool = False


@_portal_login_router.get("/portal/login/code", summary="Whether a sign-in code is waiting, and where it was sent")
def waiting_sign_in_code(request: Request) -> Response:
    address = sign_in_code.sent_to(request.cookies.get(_CHALLENGE_COOKIE, ""))
    return JSONResponse(content={"sent_to": address})


@_portal_login_router.post(
    "/portal/login/code",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="The e-mailed code: hands over the waiting patient session",
    responses={
        204: {"description": "Signed in; with `trust_device` this browser is not asked again for 30 days"},
        401: {"description": "Wrong code; try again"},
        400: {"description": "`code_expired`: sign in again"},
        429: {"description": "Too many attempts from this source"},
    },
)
def submit_sign_in_code(
    payload: SignInCodeRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_login),
) -> Response:
    try:
        session_value, account = sign_in_code.redeem(request.cookies.get(_CHALLENGE_COOKIE, ""), payload.code)
    except sign_in_code.CodeWrong:
        return JSONResponse(status_code=status.HTTP_401_UNAUTHORIZED, content={"detail": "wrong_code"})
    except sign_in_code.CodeSpent:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": "code_expired"})
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _set_session_cookie(response, _PATIENT_SESSION_COOKIE, session_value, path="/portal")
    if payload.trust_device:
        _set_second_step_cookie(
            response, _DEVICE_COOKIE, sign_in_code.trust_note(account), "lax", sign_in_code.TRUST_SECONDS
        )
    return response


# ─── "Forgot my password" (patients only) ─────────────────────────────────────
#
# Step 1 e-mails a code to the address the patient types, IF it is a usable patient account; the answer is the same 202 either way, and a
# challenge cookie is set either way, so the answer says nothing about whether the address has an account. Step 2 takes the code and the new
# password: the code is checked first and spent only once the password has been stored. Every live session of the account then ends; no
# session is opened (the patient signs in with the new password). The code store, its throttle (five codes per account in ten minutes) and
# its single use are `clinical/sign_in_code.py`'s. Off (503 `reset_not_available`) unless e-mail is configured.

_RESET_COOKIE = "geper_portal_reset"


class PatientPasswordResetStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # one address-shaped string: no spaces or control characters (a NUL or junk is a 422 before anything else happens)
    email: Optional[str] = Field(
        default=None, min_length=3, max_length=320, pattern=r"^ *[^\s@\x00-\x1f\x7f]+@[^\s@\x00-\x1f\x7f]+ *$"
    )
    # 0061: a patient may hold a login with a number and no address. Exactly one of the two is named, and WHICH is a
    # 400 from the handler rather than a validator, so the shape of the refusal does not depend on the body's content.
    phone: Optional[str] = Field(default=None, min_length=8, max_length=32)


class PatientPasswordResetCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=12)
    new_password: str = Field(min_length=1, max_length=1024)
    org_id: Optional[uuid.UUID] = None
    # sent only to answer 409 `organisation_choice_required` when one address has several accounts (two hospitals, or the person's own and
    # a guardian's login for a child): the chosen entry's `account_id`, checked against the accounts the proven mailbox holds
    account_id: Optional[uuid.UUID] = None


@_portal_login_router.post(
    "/portal/password-reset",
    status_code=status.HTTP_202_ACCEPTED,
    summary="A patient who forgot their password asks for a code (the same answer whether or not the address has an account)",
    responses={
        503: {"description": "`reset_not_available`: e-mail is not set up here"},
        429: {"description": "Too many attempts"},
    },
)
def start_patient_password_reset(
    payload: PatientPasswordResetStartRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_login),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    if (payload.email is None) == (payload.phone is None):
        # both or neither. Refused on the shape of the request, before any lookup, so it tells the asker nothing.
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": "send either an e-mail address or a mobile number"},
        )
    by_text = payload.phone is not None
    if not (sms_gateway.enabled() if by_text else sign_in_code.mail_enabled()):
        # 0061: the mail fallback inside `hold` cannot reach a patient who has no address, so the TEXT path needs the
        # gateway itself. Unavailable is answered per channel, not per service.
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": "reset_not_available"})
    if by_text:
        address = (payload.phone or "").strip()
        accounts = dao.patient_reset_accounts_by_phone(address)
    else:
        address = (payload.email or "").strip().lower()
        accounts = dao.patient_reset_accounts(address)
    challenge = secrets.token_urlsafe(32)  # a decoy unless a code is really sent: the cookie is set either way
    if accounts:
        try:
            # `reset-sms:` and `reset:` are different prefixes of each other's keys in neither direction, so the
            # completion can read the channel off the key instead of guessing it from the address's shape -- an
            # address may legitimately begin "phone:" and must not be looked up as a number.
            challenge = (
                sign_in_code.hold(
                    accounts[0]["phone"],
                    f"reset-sms:{accounts[0]['phone']}",
                    accounts[0]["email"] or "",
                    phone=accounts[0]["phone"],
                    purpose="password_reset",
                )
                if by_text
                else sign_in_code.hold(address, f"reset:{address}", accounts[0]["email"], purpose="password_reset")
            )
        except sign_in_code.CodeNotSent:
            pass  # throttled or not sendable: the answer is the same, and no code arrives
    response = JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={"detail": "code_sent_if_account"})
    _set_second_step_cookie(response, _RESET_COOKIE, challenge, "strict", sign_in_code.CODE_SECONDS)
    return response


@_portal_login_router.post(
    "/portal/password-reset/complete",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="The e-mailed code and the new password: the password is changed and every session of the account ends",
    responses={
        204: {"description": "Changed; sign in with the new password"},
        400: {"description": "`code_expired` (ask for a new code), or the new password is refused (the reason)"},
        401: {"description": "`wrong_code`"},
        409: {
            "description": "`organisation_choice_required` (with `organisations`): the address has accounts at several hospitals"
        },
        429: {"description": "Too many attempts"},
    },
)
def complete_patient_password_reset(
    payload: PatientPasswordResetCompleteRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_login),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    challenge = request.cookies.get(_RESET_COOKIE, "")
    try:
        address, account = sign_in_code.redeem(challenge, payload.code, consume=False)
    except sign_in_code.CodeWrong:
        return JSONResponse(status_code=status.HTTP_401_UNAUTHORIZED, content={"detail": "wrong_code"})
    except sign_in_code.CodeSpent:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": "code_expired"})
    if not account.startswith(("reset:", "reset-sms:")):  # a sign-in code is never a reset code
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": "code_expired"})
    # 0061: the key says which channel proved the person, so the account is looked up the same way it was found.
    accounts = (
        dao.patient_reset_accounts_by_phone(address)
        if account.startswith("reset-sms:")
        else dao.patient_reset_accounts(address)
    )
    if payload.org_id is not None:
        accounts = [a for a in accounts if a["org_id"] == payload.org_id]
    if payload.account_id is not None:
        accounts = [a for a in accounts if a["patient_login_id"] == payload.account_id]
    if not accounts:
        sign_in_code.forget(challenge)
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": "code_expired"})
    if len(accounts) > 1:
        # only after the mailbox was proven, as at sign-in: the person picks the hospital, nothing is chosen for them
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "detail": "organisation_choice_required",
                "organisations": [
                    {
                        "org_id": str(a["org_id"]),
                        "name": a["org_name"],
                        "account_id": str(a["patient_login_id"]),
                        "label": a["label"],
                    }
                    for a in accounts
                ],
            },
        )
    try:
        dao.reset_own_patient_password_by_code(
            accounts[0]["patient_login_id"], accounts[0]["org_id"], payload.new_password, ip_address=_client_ip(request)
        )
    except (InvalidPasswordError, ValueError) as exc:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": str(exc)})
    except NotFoundError:
        sign_in_code.forget(challenge)
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": "code_expired"})
    sign_in_code.forget(challenge)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _clear_session_cookie(response, _RESET_COOKIE, path="/portal")
    return response


# ─── "Continue with Google / Microsoft" (patients only) ──────────────────────
#
# The protocol, and which addresses are believed, are in `clinical/federated_login.py`. These three routes are GETs
# because the browser navigates to them. What stops a forged answer is the `state` value, which must match the signed
# cookie set when THIS browser started.

_STATE_COOKIE = "geper_portal_sign_in"
_STATE_COOKIE_PATH = "/portal/oauth"
_SIGNED_IN_PAGE = "/app/portal/dashboard"
_REFUSED_PAGE = "/app/portal/login?sso=failed"
_CODE_PAGE = "/app/portal/login?code=needed"
_CODE_UNSENT_PAGE = "/app/portal/login?code=unsent"


def _set_sign_in_state_cookie(response: Response, value: str) -> None:
    """
    The one cookie that is NOT a session and so does not share `_set_session_cookie`'s flags: it must be `lax`, because
    the provider sends the browser back from another site and a `strict` cookie would be withheld. It grants nothing, is
    only sent to the sign-in routes, and lasts ten minutes.
    """
    response.set_cookie(
        key=_STATE_COOKIE,
        value=value,
        httponly=True,
        secure=True,
        samesite="lax",
        path=_STATE_COOKIE_PATH,
        max_age=federated_login.STATE_SECONDS,
    )


@_portal_login_router.get("/portal/oauth/providers", summary="Which outside sign-ins this deployment offers")
def sign_in_providers() -> Dict[str, list]:
    return {"providers": federated_login.configured_providers()}


@_portal_login_router.get(
    "/portal/oauth/{provider}/start",
    summary="Send the patient to Google or Microsoft to sign in",
    responses={303: {"description": "To the provider"}, 404: {"description": "That sign-in is not offered here"}},
)
def start_provider_sign_in(provider: str, _throttle: None = Depends(_rate_limit_login)) -> Response:
    settings = federated_login.settings_for(provider)
    if settings is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    address, kept = federated_login.begin(settings)
    response = RedirectResponse(address, status_code=status.HTTP_303_SEE_OTHER)
    _set_sign_in_state_cookie(response, kept)
    return response


@_portal_login_router.get(
    "/portal/oauth/{provider}/callback",
    summary="The provider's answer: opens a patient session if the verified address has an account",
    responses={303: {"description": "To the portal, signed in or told that it did not work"}},
)
def finish_provider_sign_in(
    provider: str,
    request: Request,
    code: str = "",
    state: str = "",
    _throttle: None = Depends(_rate_limit_login),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """Every failure is the same redirect: a cancelled screen, a forged answer and an address with no account alike."""
    try:
        settings = federated_login.settings_for(provider)
        if settings is None or not code or len(code) > 4096:
            raise federated_login.SignInRefused("no_code")
        kept = federated_login.read_state(settings, request.cookies.get(_STATE_COOKIE, ""), state)
        claims = federated_login.exchange_code(settings, code, kept["v"])
        email = federated_login.verified_email(settings, claims, kept["n"])
        session = dao.patient_login_verified_email(
            email,
            provider,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except Exception:  # noqa: BLE001 -- as `_refuse_uniformly`: a crash and a refusal must look alike
        response = RedirectResponse(_REFUSED_PAGE, status_code=status.HTTP_303_SEE_OTHER)
    else:
        try:
            challenge = _challenge_if_code_needed(request, session, email, dao)
        except sign_in_code.CodeNotSent:
            response = RedirectResponse(_CODE_UNSENT_PAGE, status_code=status.HTTP_303_SEE_OTHER)
        else:
            if challenge is None:
                response = RedirectResponse(_SIGNED_IN_PAGE, status_code=status.HTTP_303_SEE_OTHER)
                _set_session_cookie(
                    response, _PATIENT_SESSION_COOKIE, session.token or session.session_id, path="/portal"
                )
            else:
                response = RedirectResponse(_CODE_PAGE, status_code=status.HTTP_303_SEE_OTHER)
                _set_second_step_cookie(response, _CHALLENGE_COOKIE, challenge, "strict", sign_in_code.CODE_SECONDS)
    # The state cookie is left to lapse: the provider's code works once, so the cookie cannot be used again.
    return response


router.include_router(_portal_login_router)


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# HOSPITAL ONBOARDING (migration 0024, design docs/review/ONBOARDING_DESIGN.md 2d / 2g / 9, work package WP4): THE UNAUTHENTICATED TOKEN ROUTES
#
#   POST /auth/activate/inspect         the one-time invitation token  -> who is inviting you, to what          (read-only)
#   POST /auth/activate/begin           token + the password the person CHOSE -> authenticator secret, backup codes, ticket (writes NOTHING)
#   POST /auth/activate/complete        token + password + ticket + the FIRST authenticator code -> account, factor, roles, session (204 + cookie)
#   POST /auth/password-reset/complete  the one-time reset token + the new password the person chose -> 204 (every session of the user ends)
#
# THE TOKEN IS THE CREDENTIAL, so these four routes are the unauthenticated surface of the onboarding feature and follow the login discipline:
#   * ONE ANSWER for every refusal about a token or ticket: 400 `invalid_or_expired_invitation` (unknown, used, revoked, expired, malformed,
#     wrong purpose, suspended organisation, bad ticket, wrong first code). The data layer already collapses them and audits the stage;
#     this module adds no second answer. The body never carries the token, the address, the organisation or a reason.
#   * THROTTLED per source, like login (own window, same limits and variables), BEFORE any database connection is opened.
#   * NO ORGANISATION, ROLE OR ACTOR IN THE REQUEST. The organisation, the roles and the inviter are read from the invitation ROW; a body that
#     names one is a 422 (`extra="forbid"`). So an invitee cannot choose their role and a token cannot be used to reach another organisation.
#   * THE PASSWORD IS THE PERSON'S OWN (AUTH-14 policy, with the address and organisation name as context) and nobody else ever knows it;
#     `password_reset_required` is never needed. The second factor is MANDATORY: no account exists until the first authenticator code
#     verified, so there is no session without a factor.
#   * ONE-TIME SECRETS ARE NEVER CACHED: every response here carries `Cache-Control: no-store`. The token appears in no URL (it travels in the
#     JSON body; a UI should keep it in the URL FRAGMENT, which no log or Referer sees) and in no log line, audit row or error body: the 422
#     of a malformed request is built WITHOUT the pydantic `input` echo (`clinical.route_classes.NoEchoRoute`), because that echo includes the whole body.
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

_MAX_TOKEN_CHARS = (
    256  # a token is 43 characters; the bound only keeps a hostile body from being a large write or a large echo
)
_MAX_TICKET_CHARS = 8192  # the data layer's own ceiling for a sealed ticket
_NO_STORE = {"Cache-Control": "no-store"}

# The activation window is its OWN counter (an activation is three calls from one source, and a clinic behind one address activates several
# people), with the SAME limits and the SAME variables as login (no new operator setting): ten attempts per source per minute by default.
_ACTIVATION_THROTTLE = _shared_throttle.SharedThrottle(
    "activation",
    _InProcessLoginThrottle(_LOGIN_MAX_ATTEMPTS, _LOGIN_WINDOW_SECONDS, _LOGIN_MAX_TRACKED),
    max_attempts=_LOGIN_MAX_ATTEMPTS,
    window_seconds=_LOGIN_WINDOW_SECONDS,
    role="auth",
)


def _rate_limit_activation(request: Request) -> None:
    """FastAPI dependency, declared FIRST on the four token routes (like `_rate_limit_login`): a refused request opens no connection."""
    retry_after = _ACTIVATION_THROTTLE.check(_throttle_source(request))
    if retry_after is None:
        return
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many attempts. Try again shortly.",
        headers={"Retry-After": str(retry_after)},
    )


def onboarding_refusal(exc: Exception) -> Optional[JSONResponse]:
    """
    The ONE mapping of the data layer's onboarding vocabulary to HTTP (design 9.1), shared by the token routes and the Administrator routes. By
    CLASS first, then by `reason` (a stable token, never database text): 400 `invalid_or_expired_invitation`; 422 for input the layer refused; 409
    for a conflict with the state of the organisation (429 when the database said rate-limited); `LastAdministratorError` is a conflict too
    (`last_administrator`) and is tested BEFORE `ValueError` by every caller. None for anything else, which the caller handles (or lets be a 500).
    """
    if isinstance(exc, InvalidInvitationError):
        return JSONResponse(status_code=400, content={"detail": "invalid_or_expired_invitation"}, headers=_NO_STORE)
    if isinstance(exc, OnboardingConflictError):
        code = 429 if exc.sqlstate == "54000" else 409
        return JSONResponse(status_code=code, content={"detail": exc.reason}, headers=_NO_STORE)
    if isinstance(exc, OnboardingInputError):
        return JSONResponse(status_code=422, content={"detail": exc.reason}, headers=_NO_STORE)
    return None


def _activation_refusal(exc: Exception) -> JSONResponse:
    """The answer to a refused token route. Every token / ticket / first-code cause is the SAME 400 (the data layer collapsed them already)."""
    mapped = onboarding_refusal(exc)
    if mapped is not None:
        return mapped
    if isinstance(exc, InvalidPasswordError):
        # The text names the AUTH-14 rule that was broken ("at least 12 characters", "too common", "contains your address"); it never contains
        # the password. Reached only AFTER the token was found valid, so it tells nobody without a live token anything.
        return JSONResponse(
            status_code=422, content={"detail": "password_policy_refused", "message": str(exc)}, headers=_NO_STORE
        )
    if isinstance(exc, ConfigurationError):
        # No cipher / verifier: a deployment problem, answered the same for every token (the data layer checks it before the token), and
        # reported precisely by /readyz. NOT a 500 with a stack and NOT the "invalid invitation" that would send a person with a good token away.
        return JSONResponse(
            status_code=503, content={"detail": "service_unavailable"}, headers={"Retry-After": "30", **_NO_STORE}
        )
    if isinstance(exc, ValueError):
        return JSONResponse(status_code=422, content={"detail": "invalid_input"}, headers=_NO_STORE)
    raise exc


# A router of its own so that the route class applies to these four routes and to no other; it is merged into `router` at the bottom, so the
# application mounts it through the one `auth_router` it already mounts.
_token_router = APIRouter(tags=["activation"], route_class=NoEchoRoute)


class ActivationInspectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(max_length=_MAX_TOKEN_CHARS)


class ActivationInspection(BaseModel):
    """What the activation page may show BEFORE the person has chosen anything: no organisation id, no invitation id, no hash."""

    org_name: str
    email: str
    purpose: str
    roles: list[str]
    expires_at: str


class ActivationBeginRequest(ActivationInspectRequest):
    password: str = Field(max_length=1024)
    full_name: Optional[str] = Field(default=None, max_length=200)


class ActivationBeginResponse(BaseModel):
    """The secret and the eight backup codes appear HERE ONLY (nothing is stored until `complete`); `ticket` is sent back unchanged."""

    secret: str
    provisioning_uri: str
    backup_codes: list[str]
    ticket: str
    email: str
    org_name: str
    purpose: str
    expires_at: Optional[str] = None


class ActivationCompleteRequest(ActivationBeginRequest):
    ticket: str = Field(max_length=_MAX_TICKET_CHARS)
    totp_code: str = Field(max_length=64)


class PasswordResetCompleteRequest(ActivationInspectRequest):
    new_password: str = Field(max_length=1024)


@_token_router.post(
    "/auth/activate/inspect",
    response_model=ActivationInspection,
    summary="Look at an invitation before activating it (the token is the credential)",
    responses={
        200: {"description": "Organisation name, address, purpose, proposed roles and expiry of a live invitation"},
        400: {
            "description": "`invalid_or_expired_invitation`: unknown, used, revoked, expired, malformed or unusable (one answer)"
        },
        422: {"description": "The request body is malformed (no value is echoed)"},
        429: {"description": "Too many attempts from this source"},
    },
)
def inspect_activation(
    payload: ActivationInspectRequest,
    _throttle: None = Depends(_rate_limit_activation),
    _network: None = Depends(_require_known_staff_network),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """`DataAccess.inspect_invitation`, and nothing else. Read-only; a SHA-256 lookup, so every refusal costs the same."""
    try:
        seen = dao.inspect_invitation(payload.token)
    except (InvalidInvitationError, ConfigurationError, ValueError) as exc:
        return _activation_refusal(exc)
    body = ActivationInspection(
        org_name=seen.org_name,
        email=seen.email,
        purpose=seen.purpose,
        roles=list(seen.roles),
        expires_at=seen.expires_at.isoformat(),
    )
    return JSONResponse(status_code=200, content=body.model_dump(), headers=_NO_STORE)


@_token_router.post(
    "/auth/activate/begin",
    response_model=ActivationBeginResponse,
    summary="Activation step 1: the person's chosen password is checked and the authenticator secret is generated (nothing is stored)",
    responses={
        200: {
            "description": "Secret, provisioning URI, eight backup codes and a sealed ticket; shown once; `Cache-Control: no-store`"
        },
        400: {"description": "`invalid_or_expired_invitation` (one answer for every token cause)"},
        422: {"description": "`password_policy_refused` (with the rule that was broken) or a malformed request"},
        429: {"description": "Too many attempts from this source"},
    },
)
def begin_activation(
    payload: ActivationBeginRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_activation),
    _network: None = Depends(_require_known_staff_network),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """`DataAccess.begin_invitation_activation`, and nothing else. The roles are not an input: they are read from the invitation row later."""
    try:
        begun = dao.begin_invitation_activation(
            payload.token, payload.password, payload.full_name, ip_address=_client_ip(request)
        )
    except (InvalidInvitationError, InvalidPasswordError, ConfigurationError, ValueError) as exc:
        return _activation_refusal(exc)
    body = ActivationBeginResponse(
        secret=begun.secret,
        provisioning_uri=begun.provisioning_uri,
        backup_codes=list(begun.backup_codes),
        ticket=begun.ticket,
        email=begun.email,
        org_name=begun.org_name,
        purpose=begun.purpose,
        expires_at=begun.expires_at.isoformat() if begun.expires_at is not None else None,
    )
    return JSONResponse(status_code=200, content=body.model_dump(), headers=_NO_STORE)


@_token_router.post(
    "/auth/activate/complete",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Activation step 2: the first authenticator code is verified, the account is created and a session is opened",
    responses={
        204: {
            "description": "Account, second factor and roles exist, the invitation is consumed; the session cookie is set"
        },
        400: {
            "description": "`invalid_or_expired_invitation` (unknown, used, revoked, expired, bad ticket, wrong first code: one answer)"
        },
        409: {"description": "`user_email_in_use`: the address became an account of this organisation meanwhile"},
        422: {"description": "`password_policy_refused` or a malformed request"},
        429: {"description": "Too many attempts from this source"},
    },
)
def complete_activation(
    payload: ActivationCompleteRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_activation),
    _network: None = Depends(_require_known_staff_network),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """
    `DataAccess.complete_invitation_activation`, and nothing else. THE ONLY ROUTE THAT TURNS AN INVITATION INTO AN ACCOUNT, and it opens the session
    exactly as login does (`Set-Cookie`, empty body). The organisation of the session is the invitation's, never the request's.
    """
    try:
        with staff_network.login_gate(_client_ip(request)), staff_computers.login_gate(_computer_key(request)):
            result = dao.complete_invitation_activation(
                payload.token,
                payload.password,
                payload.ticket,
                payload.totp_code,
                payload.full_name,
                ip_address=_client_ip(request),
                user_agent=request.headers.get("user-agent"),
            )
    except (
        InvalidInvitationError,
        OnboardingConflictError,
        InvalidPasswordError,
        ConfigurationError,
        ValueError,
    ) as exc:
        return _activation_refusal(exc)
    response = Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)
    _set_session_cookie(response, _SESSION_COOKIE, result.session.token or result.session.session_id, path="/")
    return response


@_token_router.post(
    "/auth/password-reset/complete",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Set a new password with the one-time reset token an Administrator issued (every session of the person ends)",
    responses={
        204: {
            "description": "The password is set and the reset token is consumed; no session is opened (sign in with the new password)"
        },
        400: {"description": "`invalid_or_expired_invitation` (one answer for every token cause)"},
        422: {"description": "`password_policy_refused` or a malformed request"},
        429: {"description": "Too many attempts from this source"},
    },
)
def complete_password_reset(
    payload: PasswordResetCompleteRequest,
    request: Request,
    _throttle: None = Depends(_rate_limit_activation),
    _network: None = Depends(_require_known_staff_network),
    dao: DataAccess = Depends(_get_auth_data_access),
) -> Response:
    """`DataAccess.complete_password_reset`, and nothing else. The second factor is untouched; the person signs in afterwards."""
    try:
        dao.complete_password_reset(payload.token, payload.new_password, ip_address=_client_ip(request))
    except (InvalidInvitationError, InvalidPasswordError, ConfigurationError, ValueError) as exc:
        return _activation_refusal(exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)


router.include_router(_token_router)
