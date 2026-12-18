"""
clinical/phone_verify.py
────────────────────────
Proving that a mobile number is the patient's before it is saved for sign-in codes: a six-digit code is texted to the number
and has to come back. Without this a typo, or someone else's number, would receive every later sign-in code.

One waiting code per patient login, kept in this process's memory (like `sign_in_code`): a restart forgets it and the patient
asks again. Needs the SMS gateway (`clinical/sms_gateway.py`).

THE OWNER'S PERMISSION FIRST. A session alone is not enough to set, change or remove the sign-in number: whoever holds a
session could otherwise point every later sign-in code at a phone of their own and keep the account. So before any of
those, a second code goes to where the account's sign-in codes go TODAY (the confirmed number, or the account's e-mail
address -- which is also how a patient who signs in with Google or Microsoft, and has no password, proves it), and only
its return opens a short permission (`authorise_start` / `authorise_confirm`). The permission belongs to the one session
that earned it, lasts `CODE_SECONDS`, and is spent by the change it allowed. Same expiry, tries, request limit and hashing
as the code to the new number. If the account has nowhere a code can reach, no permission can be had and nothing changes.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Optional

from clinical import sign_in_code, sms_gateway

CODE_SECONDS = 600
MAX_TRIES = 5
MAX_STARTS = 5  # per account within CODE_SECONDS: nobody's phone can be flooded with texts


class PhoneNotSent(Exception):
    """The number is not valid, the gateway is off or failed, or too many codes were asked for."""


class PhoneCodeWrong(Exception):
    """Not the code. Another try is allowed."""


class PhoneCodeSpent(Exception):
    """Nothing is waiting: expired, used, or guessed at too often. The patient starts again."""


class NowhereToSend(Exception):
    """The account has no confirmed number and no e-mail address that a code can reach: the number cannot be changed here."""


class NotAuthorised(Exception):
    """No live permission from a code sent to the current number or e-mail for this session."""


@dataclass
class _Waiting:
    phone: str
    code_hash: bytes
    expires: float
    tries: int = 0


@dataclass
class _Permission:
    session_hash: bytes
    channel: str  # "phone" or "email": where the code that earned it was sent
    expires: float


_waiting: dict[str, _Waiting] = {}
_started: dict[str, list[float]] = {}
_authorising: dict[str, _Waiting] = {}  # the code to the CURRENT number or e-mail; `phone` holds where it went
_authorise_started: dict[str, list[float]] = {}
_permissions: dict[str, _Permission] = {}
_lock = threading.Lock()


def reset() -> None:
    """For tests."""
    with _lock:
        _waiting.clear()
        _started.clear()
        _authorising.clear()
        _authorise_started.clear()
        _permissions.clear()


def _hash(account: str, phone: str, code: str) -> bytes:
    return hashlib.sha256(f"{account}:{phone}:{code}".encode()).digest()


def enrol_account(org_id, patient_id) -> str:
    """
    0061. The account key for a patient-login enrolment in progress.

    BOTH IDS ARE IN IT. Two Administrators enrolling two patients at once must not overwrite each other's code, and a code
    asked for in one hospital must never confirm a number in another.

    IT LIVES HERE AND NOT ON `DataAccess` because the enrolment endpoint confirms the code itself -- as
    `credential_endpoints.py` does for a patient's own number -- and `test_w152_admin_surface.py` requires each admin
    handler to call exactly ONE domain method. A key builder hanging off the DAO would have made that two.
    """
    return f"enrol-patient-login:{org_id}:{patient_id}"


def correction_account(org_id, patient_login_id) -> str:
    """
    0061. The account key for CORRECTING the number on a credential that already exists, keyed on the credential rather
    than on the patient. Distinct from `enrol_account` on purpose: a code sent to begin an enrolment must not confirm a
    correction on an existing credential, or the reverse.
    """
    return f"correct-patient-login:{org_id}:{patient_login_id}"


def start(account: str, number: str) -> str:
    """Texts a code to `number`. Returns the number in its stored form (+919876543210)."""
    phone = sms_gateway.normalise_phone(number)
    if phone is None or not sms_gateway.enabled():
        raise PhoneNotSent("number_or_off")
    now = time.time()
    with _lock:
        for key in [k for k, w in _waiting.items() if w.expires < now]:
            del _waiting[key]
        recent = [t for t in _started.get(account, []) if t > now - CODE_SECONDS]
        if len(recent) >= MAX_STARTS:
            raise PhoneNotSent("too_many")
        _started[account] = recent + [now]
    code = f"{secrets.randbelow(1_000_000):06d}"
    try:
        sms_gateway.send(phone, f"{code} is your MY GE FILE code to confirm this number. It works for 10 minutes.")
    except sms_gateway.SmsNotSent as failure:
        raise PhoneNotSent("send") from failure
    with _lock:
        _waiting[account] = _Waiting(phone, _hash(account, phone, code), now + CODE_SECONDS)
    return phone


def waiting_for(account: str) -> Optional[str]:
    with _lock:
        waiting = _waiting.get(account)
        return sms_gateway.hint(waiting.phone) if waiting and waiting.expires > time.time() else None


def confirm(account: str, code: str) -> str:
    """The confirmed number, once, for the right code."""
    with _lock:
        waiting = _waiting.get(account)
        if waiting is None or waiting.expires < time.time():
            raise PhoneCodeSpent()
        if not hmac.compare_digest(waiting.code_hash, _hash(account, waiting.phone, (code or "").strip())):
            waiting.tries += 1
            if waiting.tries >= MAX_TRIES:
                del _waiting[account]
                raise PhoneCodeSpent()
            raise PhoneCodeWrong()
        del _waiting[account]
        return waiting.phone


# ─── the owner's permission: a code to the CURRENT number or e-mail ──────────


def _authorise_hash(account: str, session_key: str, address: str, code: str) -> bytes:
    return hashlib.sha256(f"authorise:{account}:{session_key}:{address}:{code}".encode()).digest()


def _session_hash(account: str, session_key: str) -> bytes:
    return hashlib.sha256(f"permission:{account}:{session_key}".encode()).digest()


def _mailable(email: Optional[str]) -> bool:
    address = (email or "").strip().lower()
    return (
        sign_in_code.mail_enabled()
        and bool(address)
        and address.isascii()
        and address.count("@") == 1
        and not any(c.isspace() or c in ",;<>" for c in address)
        and not sign_in_code.made_up_address(address)  # mail to a reserved `.test` name never arrives
    )


def channels(current_phone: Optional[str], email: Optional[str]) -> list[str]:
    """Where a permission code could go now, best first. Empty: the number cannot be changed here."""
    found = []
    if current_phone and sms_gateway.enabled():
        found.append("phone")
    if _mailable(email):
        found.append("email")
    return found


def authorise_start(
    account: str, session_key: str, current_phone: Optional[str], email: Optional[str], via: Optional[str] = None
) -> str:
    """
    Sends a code to the account's CURRENT confirmed number, or to its e-mail address (`via` may ask for one of the two).
    A text that cannot be sent falls back to the mailbox, as at sign-in. Returns where it went, mostly hidden.
    """
    open_channels = channels(current_phone, email)
    if not open_channels or (via is not None and via not in open_channels):
        raise NowhereToSend()
    channel = via or open_channels[0]
    now = time.time()
    with _lock:
        for key in [k for k, w in _authorising.items() if w.expires < now]:
            del _authorising[key]
        recent = [t for t in _authorise_started.get(account, []) if t > now - CODE_SECONDS]
        if len(recent) >= MAX_STARTS:
            raise PhoneNotSent("too_many")
        _authorise_started[account] = recent + [now]
    code = f"{secrets.randbelow(1_000_000):06d}"
    address = ""
    try:
        if channel == "phone":
            address = str(current_phone)
            try:
                sms_gateway.send(
                    address,
                    f"{code} is your MY GE FILE code to change the phone number used to sign in. It works for 10 minutes.",
                )
            except sms_gateway.SmsNotSent:
                if via == "phone" or "email" not in open_channels:
                    raise
                channel = "email"
        if channel == "email":
            address = str(email).strip().lower()
            sign_in_code.send_mail(address, code, purpose="phone_change")
    except Exception as failure:  # noqa: BLE001 -- the reason may name the mail account or the gateway; it is not passed on
        raise PhoneNotSent("send") from failure
    with _lock:
        _authorising[account] = _Waiting(
            address, _authorise_hash(account, session_key, address, code), now + CODE_SECONDS
        )
    return hint_for(address)


def hint_for(address: str) -> str:
    if "@" not in address:
        return sms_gateway.hint(address)
    name, domain = address.split("@")
    return f"{name[:2]}{'•' * 4}@{domain}"


def authorise_waiting_for(account: str) -> Optional[str]:
    with _lock:
        waiting = _authorising.get(account)
        return hint_for(waiting.phone) if waiting and waiting.expires > time.time() else None


def authorise_confirm(account: str, session_key: str, code: str) -> None:
    """The right code, once, opens a permission for THIS session for `CODE_SECONDS`."""
    now = time.time()
    with _lock:
        waiting = _authorising.get(account)
        if waiting is None or waiting.expires < now:
            raise PhoneCodeSpent()
        if not hmac.compare_digest(
            waiting.code_hash, _authorise_hash(account, session_key, waiting.phone, (code or "").strip())
        ):
            waiting.tries += 1
            if waiting.tries >= MAX_TRIES:
                del _authorising[account]
                raise PhoneCodeSpent()
            raise PhoneCodeWrong()
        del _authorising[account]
        channel = "email" if "@" in waiting.phone else "phone"
        _permissions[account] = _Permission(_session_hash(account, session_key), channel, now + CODE_SECONDS)


def authorised(account: str, session_key: str) -> bool:
    with _lock:
        permission = _permissions.get(account)
        return (
            permission is not None
            and permission.expires > time.time()
            and hmac.compare_digest(permission.session_hash, _session_hash(account, session_key))
        )


def spend_permission(account: str, session_key: str) -> str:
    """Uses the permission up. Returns the channel that earned it ("phone" or "email"), for the audit trail."""
    with _lock:
        permission = _permissions.get(account)
        if (
            permission is None
            or permission.expires < time.time()
            or not hmac.compare_digest(permission.session_hash, _session_hash(account, session_key))
        ):
            raise NotAuthorised()
        del _permissions[account]
        return permission.channel


def forget_new_number(account: str) -> None:
    """Drops a waiting code to a NEW number (its permission was spent elsewhere, or never existed)."""
    with _lock:
        _waiting.pop(account, None)
