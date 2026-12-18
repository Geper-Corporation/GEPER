"""
clinical/sign_in_code.py
────────────────────────
The second step of a PATIENT's sign-in: a six-digit code e-mailed to the account's address, unless this browser was
marked "trusted" at an earlier code.

It runs AFTER the password or the Google / Microsoft check. The session already exists but its cookie value is held
here and handed out only against the right code; a session nobody collects simply lapses.

Off unless the operator sets `CLINICAL_SMTP_HOST`, `CLINICAL_SMTP_USER` and `CLINICAL_SMTP_PASSWORD` (or `_PASSWORD_FILE`, clinical/smtp_settings.py): without a way to
send the code, asking for one would lock every patient out.

Waiting codes are kept in this process's memory (like the login throttle). A restart forgets them and the patient signs
in again. A deployment with MORE THAN ONE API PROCESS needs them in the database first.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import smtplib
import ssl
import threading
import time
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Optional

from clinical import sms_gateway, smtp_settings

CODE_SECONDS = 600
MAX_TRIES = 5
MAX_CODES_PER_ACCOUNT = 5  # within CODE_SECONDS: nobody's mailbox can be flooded, and guessing stays hopeless
TRUST_SECONDS = 30 * 24 * 3600
_MAX_WAITING = 10_000


class CodeNotSent(Exception):
    """The mail could not be sent, or too many codes were asked for. The sign-in does not happen."""


class CodeWrong(Exception):
    """Not the code. Another try is allowed."""


class CodeSpent(Exception):
    """No code is waiting: expired, used, or guessed at too often. The patient signs in again."""


def enabled() -> bool:
    return mail_enabled() or sms_gateway.enabled()


def sms_enabled() -> bool:
    return sms_gateway.enabled()


def mail_enabled() -> bool:
    return smtp_settings.configured()


def made_up_address(email: str) -> bool:
    """
    DEVELOPMENT ONLY: the made-up test patients have `.test` addresses, a name reserved so that mail to it can never
    arrive (RFC 6761). Asking them for a code would lock them out. Anywhere else this is always False.
    """
    development = os.environ.get("CLINICAL_DEPLOYMENT_ENVIRONMENT", "").strip().lower() == "development"
    return development and (email or "").strip().lower().endswith(".test")


def send_mail(to: str, code: str, purpose: str = "sign_in") -> None:
    """Over STARTTLS with the server's certificate checked. `purpose` "phone_change": the code that allows a change of the
    sign-in phone number (`clinical/phone_verify.py`)."""
    user = smtp_settings.user()
    message = EmailMessage()
    message["From"] = smtp_settings.sender()
    message["To"] = to
    if purpose == "phone_change":
        message["Subject"] = f"{code} is your MY GE FILE code to change your sign-in phone number"
        message.set_content(
            f"Your code is {code}\n\nIt allows the phone number used for your sign-in codes to be changed or removed. "
            "It works for 10 minutes.\n\n"
            "If you did not ask for this, do not share the code with anyone: someone may be signed in as you. "
            "Contact your hospital.\n"
        )
    elif purpose == "password_reset":
        message["Subject"] = f"{code} is your MY GE FILE code to choose a new password"
        message.set_content(
            f"Your code is {code}\n\nEnter it in MY GE FILE to choose a new password. It works for 10 minutes.\n\n"
            "If you did not ask for this, ignore this e-mail: your password stays as it is. Do not share the code with anyone.\n"
        )
    else:
        message["Subject"] = f"{code} is your MY GE FILE sign-in code"
        message.set_content(
            f"Your sign-in code is {code}\n\nIt works for 10 minutes.\n\n"
            "If you did not just try to sign in, someone may know your password. Change it, or contact your hospital.\n"
        )
    with smtplib.SMTP(smtp_settings.host(), smtp_settings.port(), timeout=15) as server:
        server.starttls(context=ssl.create_default_context())
        server.login(user, smtp_settings.require_password())
        server.send_message(message)


@dataclass
class _Waiting:
    account: str
    address: str
    code_hash: bytes
    session_value: str
    expires: float
    tries: int = 0


_waiting: dict[str, _Waiting] = {}
_asked: dict[str, list[float]] = {}
_lock = threading.Lock()


def reset() -> None:
    """For tests."""
    with _lock:
        _waiting.clear()
        _asked.clear()


def _hash(challenge: str, code: str) -> bytes:
    return hashlib.sha256(f"{challenge}:{code}".encode()).digest()


_TEXT_FOR = {
    "sign_in": "is your MY GE FILE sign-in code.",
    "password_reset": "is your MY GE FILE code to choose a new password.",
    "phone_change": "is your MY GE FILE code to change the number your codes are sent to.",
}


def hold(session_value: str, account: str, email: str, phone: Optional[str] = None, purpose: str = "sign_in") -> str:
    """
    Sends a code and keeps the session until it comes back. Returns the challenge that names this wait.

    A VERIFIED PHONE NUMBER (`phone`) gets the code as a text message while a gateway is configured; if the text cannot be
    sent the code goes to the mailbox instead, when mail is configured. Without a number it is mailed, as before.
    """
    by_text = bool(phone) and sms_gateway.enabled()
    address = (phone if by_text else (email or "")).strip().lower()
    # ASCII only: the database matches addresses case-insensitively, and a look-alike letter that folds to a plain one
    # must not steer the code to a different mailbox.
    if not by_text and (
        not address.isascii() or address.count("@") != 1 or any(c.isspace() or c in ",;<>" for c in address)
    ):
        raise CodeNotSent("address")
    now = time.time()
    with _lock:
        for key in [k for k, w in _waiting.items() if w.expires < now]:
            del _waiting[key]
        recent = [t for t in _asked.get(account, []) if t > now - CODE_SECONDS]
        if len(recent) >= MAX_CODES_PER_ACCOUNT or len(_waiting) >= _MAX_WAITING:
            raise CodeNotSent("too_many")
        _asked[account] = recent + [now]
    challenge = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(1_000_000):06d}"
    try:
        if by_text:
            try:
                # The MAIL wording has followed `purpose` since phone_change; the TEXT said "sign-in code" whatever it
                # was for. Nothing reached it while no reset went by text, and a patient choosing a new password must
                # not be told they are being sent a sign-in code -- that is the sentence someone talking a code out of
                # them would want them to read.
                sms_gateway.send(
                    address, f"{code} {_TEXT_FOR.get(purpose, _TEXT_FOR['sign_in'])} It works for 10 minutes."
                )
            except sms_gateway.SmsNotSent:
                if not (mail_enabled() and email and email.isascii() and email.count("@") == 1):
                    raise
                address = email.strip().lower()
                by_text = False
                send_mail(address, code, purpose)
        else:
            send_mail(address, code, purpose)
    except Exception as failure:  # noqa: BLE001 -- the reason may name the mail account or the gateway; it is not passed on
        raise CodeNotSent("send") from failure
    with _lock:
        _waiting[challenge] = _Waiting(account, address, _hash(challenge, code), session_value, now + CODE_SECONDS)
    return challenge


def sent_to(challenge: str) -> Optional[str]:
    """The address, mostly hidden, if a code is still waiting."""
    with _lock:
        waiting = _waiting.get(challenge or "")
        if waiting is None or waiting.expires < time.time():
            return None
        if "@" not in waiting.address:
            return sms_gateway.hint(waiting.address)
        name, domain = waiting.address.split("@")
        return f"{name[:2]}{'•' * 4}@{domain}"


def redeem(challenge: str, code: str, consume: bool = True) -> tuple[str, str]:
    """(session cookie value, account) for the right code, once. With `consume=False` the code is checked (a wrong one still counts
    toward MAX_TRIES) and stays waiting, so a step that can still fail after it (a new password the policy refuses) does not spend it."""
    with _lock:
        waiting = _waiting.get(challenge or "")
        if waiting is None or waiting.expires < time.time():
            raise CodeSpent()
        if not hmac.compare_digest(waiting.code_hash, _hash(challenge, (code or "").strip())):
            waiting.tries += 1
            if waiting.tries >= MAX_TRIES:
                del _waiting[challenge]
                raise CodeSpent()
            raise CodeWrong()
        if consume:
            del _waiting[challenge]
        return waiting.session_value, waiting.account


def forget(challenge: str) -> None:
    """Spends a waiting code without using it."""
    with _lock:
        _waiting.pop(challenge or "", None)


# ─── "Trust this device" ─────────────────────────────────────────────────────
# A signed note kept by the browser: which account, until when. It skips the code and nothing else: the password or the
# Google / Microsoft check is still needed. Changing the mail password (or CLINICAL_DEVICE_TRUST_KEY) ends all trust.


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _smtp_password_or_empty() -> str:
    try:
        return smtp_settings.password() or ""
    except (
        Exception
    ):  # a broken password file: no key from it (the trust note then needs CLINICAL_DEVICE_TRUST_KEY or the SMS one)
        return ""


def _signature(body: str) -> str:
    key = (
        os.environ.get("CLINICAL_DEVICE_TRUST_KEY", "")
        or _smtp_password_or_empty()
        or os.environ.get("CLINICAL_SMS_GATEWAY_PASSWORD", "")
    )
    return _b64(hmac.new(key.encode(), f"portal-trusted-device:{body}".encode(), hashlib.sha256).digest())


def trust_note(account: str, now: Optional[float] = None) -> str:
    until = int((time.time() if now is None else now) + TRUST_SECONDS)
    body = _b64(json.dumps({"a": account, "x": until}, separators=(",", ":")).encode())
    return f"{body}.{_signature(body)}"


def trusts(note: str, account: str, now: Optional[float] = None) -> bool:
    body, _, signature = (note or "").partition(".")
    if not body or not hmac.compare_digest(signature.encode(), _signature(body).encode()):
        return False
    kept = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    return kept["a"] == account and kept["x"] > (time.time() if now is None else now)
