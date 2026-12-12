"""
clinical/sms_gateway.py
───────────────────────
Sends one short text message through an SMS gateway the operator runs: an Android phone with an open-source "SMS gateway"
app (its HTTP API takes `{"message": ..., "phoneNumbers": [...]}` with HTTP Basic authentication), or any service that
speaks the same small API. Nothing here knows about patients: the caller hands over a number and a sentence.

Off unless the operator sets `CLINICAL_SMS_GATEWAY_URL`, `CLINICAL_SMS_GATEWAY_USER` and `CLINICAL_SMS_GATEWAY_PASSWORD`.
Without a way to send the code, asking for one would lock every patient out, so a patient is only ever asked for a text
code when a gateway is configured AND a verified number is on file.

The gateway sees the number and the sentence (a six-digit code and the portal's name), never a name, a test or a report.
A plain-http gateway is accepted only on a private or loopback address (a phone on the clinic's own network); anywhere
else the address must be https.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import urllib.parse
import urllib.request
from typing import Optional

_E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")


class SmsNotSent(Exception):
    """The gateway is off, refused the request, or could not be reached. The reason is never passed on (it may name the gateway)."""


def enabled() -> bool:
    return all(os.environ.get(f"CLINICAL_SMS_GATEWAY_{k}", "").strip() for k in ("URL", "USER", "PASSWORD"))


def normalise_phone(text: str) -> Optional[str]:
    """`+91 98765 43210` / `+91-98765-43210` -> `+919876543210`. None when it is not an international number (E.164)."""
    cleaned = re.sub(r"[ \-().]", "", (text or "").strip())
    return cleaned if cleaned.isascii() and _E164.match(cleaned) else None


def hint(phone: str) -> str:
    """The number, mostly hidden: `+91•••••••210`."""
    return f"{phone[:3]}{'•' * max(len(phone) - 6, 3)}{phone[-3:]}"


def _acceptable_url(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return True
    if parts.scheme != "http" or not parts.hostname:
        return False
    if parts.hostname == "localhost" or parts.hostname.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(parts.hostname)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


def send(to: str, text: str) -> None:
    phone = normalise_phone(to)
    if phone is None or not enabled():
        raise SmsNotSent("off_or_number")
    url = os.environ["CLINICAL_SMS_GATEWAY_URL"].strip()
    if not _acceptable_url(url):
        raise SmsNotSent("url")
    credentials = base64.b64encode(
        f"{os.environ['CLINICAL_SMS_GATEWAY_USER'].strip()}:{os.environ['CLINICAL_SMS_GATEWAY_PASSWORD']}".encode()
    ).decode("ascii")
    request = urllib.request.Request(
        url,
        data=json.dumps({"message": text, "phoneNumbers": [phone]}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Basic {credentials}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as reply:  # noqa: S310 -- the scheme and host were checked above
            if not 200 <= reply.status < 300:
                raise SmsNotSent("refused")
    except SmsNotSent:
        raise
    except Exception as failure:  # noqa: BLE001
        raise SmsNotSent("send") from failure
