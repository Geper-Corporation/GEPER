"""
clinical/phone_verify.py
────────────────────────
Proving that a mobile number is the patient's before it is saved for sign-in codes: a six-digit code is texted to the number
and has to come back. Without this a typo, or someone else's number, would receive every later sign-in code.

One waiting code per patient login, kept in this process's memory (like `sign_in_code`): a restart forgets it and the patient
asks again. Needs the SMS gateway (`clinical/sms_gateway.py`).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Optional

from clinical import sms_gateway

CODE_SECONDS = 600
MAX_TRIES = 5
MAX_STARTS = 5  # per account within CODE_SECONDS: nobody's phone can be flooded with texts


class PhoneNotSent(Exception):
    """The number is not valid, the gateway is off or failed, or too many codes were asked for."""


class PhoneCodeWrong(Exception):
    """Not the code. Another try is allowed."""


class PhoneCodeSpent(Exception):
    """Nothing is waiting: expired, used, or guessed at too often. The patient starts again."""


@dataclass
class _Waiting:
    phone: str
    code_hash: bytes
    expires: float
    tries: int = 0


_waiting: dict[str, _Waiting] = {}
_started: dict[str, list[float]] = {}
_lock = threading.Lock()


def reset() -> None:
    """For tests."""
    with _lock:
        _waiting.clear()
        _started.clear()


def _hash(account: str, phone: str, code: str) -> bytes:
    return hashlib.sha256(f"{account}:{phone}:{code}".encode()).digest()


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
