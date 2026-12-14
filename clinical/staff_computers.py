"""
clinical/staff_computers.py
───────────────────────────
HOSPITAL COMPUTERS ONLY (migration 0058): on top of the hospital network (clinical/staff_network.py), the staff side answers only a browser
that holds the key of one of its organisation's REGISTERED computers. A phone or a personal laptop on the hospital Wi-Fi has no key, so
it is refused even though its address is inside the network.

HOW A COMPUTER GETS ITS KEY (the Administrator decides every one):
  * `POST /admin/computers` (Administrator, fresh authenticator code, a name such as "Lab bench 2") creates a WAITING computer and
    answers a one-time registration code, shown once and valid for `CODE_MINUTES`. On the new computer, the sign-in page's "Register this
    computer" takes that code (`POST /auth/computer/register`, from the hospital network only); the computer is then registered and the
    browser receives its key: a random value in an HttpOnly, Secure, SameSite=Strict cookie (`COOKIE`), of which the database keeps only
    the SHA-256. The code works once.
  * `POST /admin/computers/this` registers the Administrator's own current browser directly (how the FIRST computer is registered).
  * `POST /admin/computers/{id}/remove` withdraws one (the record is kept); the computer the Administrator is using cannot be withdrawn
    from itself (anti-lockout). Clearing the browser's cookies, or another browser on the same computer, means registering again.

THE RULE, in one place (`decide`):
  * the organisation has at least one registered computer: the browser's key must be one of them, else 403 `computer_not_registered`;
  * it has none yet (SET-UP): only an Administrator may use the staff side, so they can register the first computer; everyone else is
    refused 403 `computers_not_set_up`. Sign-in itself is not refused in set-up (sign-in does not read roles); the session is, on its
    first request, unless it is an Administrator's.

WHERE IT IS ENFORCED (the same places as the network gate, and only the staff side):
  * after the credentials were proven and BEFORE a staff session is minted (`DataAccess._refuse_unregistered_computer`, armed for the
    request by `login_gate`, which the staff sign-in handlers enter next to the network gate's);
  * every authenticated staff request (`endpoints._get_session_password_change_allowed`), so a session cookie copied to a phone is useless.

THE PIN. `STAFF_COMPUTER_GATE_ENFORCED` is a module constant that NO environment variable reads: production always enforces. The clinical
test suite pins it off per test (thousands of older tests sign in from no registered computer) and the tests of this feature turn it back on
with the `staff_computer_gate` marker; the journey demo server turns it off for itself (a demo, like its MFA pin).
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import secrets
from typing import Iterator, Optional

#: Production default ON. Not read from the environment, ever (see the module docstring).
STAFF_COMPUTER_GATE_ENFORCED = True

COOKIE = "geper_computer"
#: Browsers cap a cookie's lifetime at 400 days; a computer in daily use is re-keyed by nothing else, so this is the longest that holds.
COOKIE_MAX_AGE_SECONDS = 400 * 24 * 3600
CODE_MINUTES = 15
NAME_MAX = 200
# No 0/O, 1/I/L: the code is read off one screen and typed on another.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_CODE_GROUPS = 3
_CODE_GROUP_LEN = 4

NOT_REGISTERED = "computer_not_registered"
NOT_SET_UP = "computers_not_set_up"
#: the routes' own refusals (400 / 409 bodies `{"detail": message, "code": code}`)
INVALID_NAME = "invalid_computer_name"
INVALID_CODE = "invalid_computer_code"
ALREADY_REGISTERED = "computer_already_registered"
LOCKOUT = "computer_lockout"

MESSAGES = {
    NOT_REGISTERED: (
        "This computer is not registered for the hospital portal. Use a registered hospital computer, or ask your Administrator for a "
        "registration code for this one."
    ),
    NOT_SET_UP: "No hospital computers have been registered yet. An Administrator must register this hospital's computers first.",
    INVALID_NAME: "The computer's name must be between 1 and 200 characters.",
    INVALID_CODE: "That registration code is not valid, has been used, or has expired. Ask your Administrator for a new one.",
    ALREADY_REGISTERED: "This computer is already registered.",
    LOCKOUT: "You cannot withdraw the computer you are using now. Withdraw it from another registered computer.",
}


def gate_enforced() -> bool:
    return bool(STAFF_COMPUTER_GATE_ENFORCED)


def refusal_body(code: str) -> dict:
    return {"detail": MESSAGES[code], "code": code}


def new_key() -> str:
    """A computer's key: 256 random bits, URL-safe (it lives in a cookie)."""
    return secrets.token_urlsafe(32)


def key_hash(key: Optional[str]) -> Optional[bytes]:
    """The stored form of a key, or None for no usable key (absent, empty, or absurdly long: never looked up)."""
    if not isinstance(key, str) or not key or len(key) > 256:
        return None
    return hashlib.sha256(key.encode("utf-8")).digest()


def new_code() -> str:
    """A one-time registration code such as `K7QM-4M2X-PRT9` (about 59 bits; single use, short-lived and throttled)."""
    groups = ("".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_GROUP_LEN)) for _ in range(_CODE_GROUPS))
    return "-".join(groups)


def normalise_code(raw: object) -> Optional[str]:
    """The code as it was issued (upper case, grouped), whatever spacing or dashes were typed; None when it cannot be one."""
    if not isinstance(raw, str) or len(raw) > 64:
        return None
    letters = "".join(ch for ch in raw.upper() if ch.isalnum())
    if len(letters) != _CODE_GROUPS * _CODE_GROUP_LEN or any(ch not in _CODE_ALPHABET for ch in letters):
        return None
    return "-".join(letters[i : i + _CODE_GROUP_LEN] for i in range(0, len(letters), _CODE_GROUP_LEN))


def code_hash(code: str) -> bytes:
    return hashlib.sha256(("geper-computer-code:" + code).encode("utf-8")).digest()


def clean_name(raw: object) -> Optional[str]:
    text = raw.strip() if isinstance(raw, str) else ""
    if not text or len(text) > NAME_MAX or "\x00" in text:
        return None
    return text


def decide(key_matches: bool, any_registered: bool, is_administrator: bool) -> Optional[str]:
    """None when the browser may use the staff side of its organisation; otherwise the refusal code (see the module docstring)."""
    if any_registered:
        return None if key_matches else NOT_REGISTERED
    return None if is_administrator else NOT_SET_UP


# ── arming the sign-in check for one request ────────────────────────────────────────────────────────────────────────────────────────

_UNARMED = object()
_login_gate: contextvars.ContextVar = contextvars.ContextVar("clinical_staff_computer_login_gate", default=_UNARMED)


@contextlib.contextmanager
def login_gate(key: Optional[str]) -> Iterator[None]:
    """Within this block a staff session the data layer is about to open is first checked against its organisation's registered computers,
    for the browser's `key` (its computer cookie). Entered by the staff sign-in handlers around their one data-layer call. A no-op while the
    pin is off; code that never enters it (the CLIs, the fixtures) is not gated."""
    if not gate_enforced():
        yield
        return
    token = _login_gate.set(key or "")
    try:
        yield
    finally:
        _login_gate.reset(token)


def armed() -> bool:
    return _login_gate.get() is not _UNARMED


def gated_key() -> Optional[str]:
    value = _login_gate.get()
    return None if value is _UNARMED else (value or None)
