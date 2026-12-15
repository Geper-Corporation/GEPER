"""
clinical/patient_privacy_notices.py
───────────────────────────
INDIA PRIVACY (migration 0060): the two e-mails the service sends to PATIENTS about their data.

  * the erasure warning (DPDP Rules 2025, Rule 8(2)): what will be deleted, when, what is kept, and how to object;
  * the breach notice (Rule 7(1)): the approved notice to an affected patient.

OFF BY DEFAULT. Nothing is sent unless the operator sets `CLINICAL_PATIENT_PRIVACY_EMAILS=on` AND outgoing mail is configured (the
sign-in codes' SMTP settings, clinical/smtp_settings.py). With either missing, `enabled()` is False, the callers record that no e-mail
was sent, and the portal remains the place the patient reads the notice.

SENDING NEVER BREAKS THE ACT. The callers queue the e-mails only after their transaction committed; each is sent on a background thread;
a failure is logged with the kind of e-mail only (never an address, a name or a patient identifier).
"""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
import threading
from email.message import EmailMessage
from typing import Any, Iterable, Mapping, Optional, Sequence, Tuple

from clinical import smtp_settings

_log = logging.getLogger("clinical.patient_privacy_notices")

SWITCH_ENV = "CLINICAL_PATIENT_PRIVACY_EMAILS"
ERASURE_WARNING = "erasure_warning"
BREACH_NOTICE = "breach_notice"

# Sends run on a background thread; tests set this False to send in line.
_BACKGROUND = True
# Tests replace this with a recorder; production sends over SMTP.
_DELIVER: Any = None


def enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return (env.get(SWITCH_ENV) or "").strip().lower() in ("1", "on", "true", "yes") and smtp_settings.configured(environ)


def plain_address(address: Any) -> Optional[str]:
    text = address.strip() if isinstance(address, str) else ""
    if text and text.isascii() and text.count("@") == 1 and not any(c in text for c in "\r\n,;<>") and not text.endswith(".invalid"):
        return text
    return None


def _one_line(value: Any, limit: int = 300) -> str:
    return " ".join(str(value or "").split())[:limit]


def _contact_lines(contact: Optional[Mapping[str, Any]], organisation: str) -> str:
    if not contact:
        return f"Contact {organisation} and ask for the person who answers questions about your data."
    parts = [f"{_one_line(contact.get('name'))}, {_one_line(contact.get('title'))}", f"Email: {_one_line(contact.get('email'))}"]
    if contact.get("phone"):
        parts.append(f"Phone: {_one_line(contact.get('phone'))}")
    return "\n".join(parts)


def compose_erasure_warning(
    organisation: str, delete_after: Any, deletes: Sequence[str], keeps: Sequence[str], contact: Optional[Mapping[str, Any]]
) -> Tuple[str, str]:
    """(subject, body). No patient name or identifier: the e-mail goes to the address on file and says only what the portal says."""
    when = delete_after.strftime("%d %B %Y at %H:%M UTC") if hasattr(delete_after, "strftime") else _one_line(delete_after)
    body = (
        f"{_one_line(organisation)} has approved your request to delete your information.\n\n"
        f"On or after {when} we will delete:\n" + "".join(f"  - {d}\n" for d in deletes) + "\n"
        "We will keep, because the law requires it:\n" + "".join(f"  - {k}\n" for k in keeps) + "\n"
        "After this you will no longer be able to sign in to the patient portal.\n\n"
        f"If you do not want this to happen, contact us before {when}:\n{_contact_lines(contact, organisation)}\n"
    )
    return f"{_one_line(organisation, 120)}: your information will be deleted", body


def compose_breach_notice(organisation: str, content: Mapping[str, Any]) -> Tuple[str, str]:
    """(subject, body) from the APPROVED notice (Rule 7(1): what happened, the likely consequences, what is being done, what you can
    do, and who to contact). The text is the approved notice, word for word."""
    sections = (
        ("What happened", content.get("description")),
        ("What this may mean for you", content.get("consequences")),
        ("What we are doing about it", content.get("mitigation")),
        ("What you can do to protect yourself", content.get("safety_measures")),
        ("Who to contact", content.get("contact")),
    )
    body = (
        f"{_one_line(organisation)} is writing to tell you about a problem that affected your personal information.\n\n"
        + "\n\n".join(f"{title}\n{str(text or '').strip()}" for title, text in sections)
        + "\n\nYou can also read this notice in the patient portal.\n"
    )
    return f"{_one_line(organisation, 120)}: important notice about your personal information", body


def _smtp_deliver(to: str, subject: str, body: str) -> None:
    user = smtp_settings.user()
    message = EmailMessage()
    message["From"] = os.environ.get("CLINICAL_SMTP_FROM", "").strip() or user
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    with smtplib.SMTP(smtp_settings.host(), smtp_settings.port(), timeout=15) as server:
        server.starttls(context=ssl.create_default_context())
        server.login(user, smtp_settings.require_password())
        server.send_message(message)


def _send_all(kind: str, messages: Iterable[Tuple[str, str, str]]) -> None:
    deliver = _DELIVER or _smtp_deliver
    for to, subject, body in messages:
        try:
            deliver(to, subject, body)
        except Exception:  # noqa: BLE001 -- best effort: the portal holds the notice, the e-mail is a copy
            _log.warning("patient e-mail not sent (kind=%s)", kind)


def send(kind: str, messages: Sequence[Tuple[str, str, str]], *, background: Optional[bool] = None) -> int:
    """Send (to, subject, body) messages of one kind. Returns how many were queued; 0 when switched off. Never raises."""
    try:
        if not messages or not enabled():
            return 0
        if _BACKGROUND if background is None else background:
            threading.Thread(target=_send_all, args=(kind, list(messages)), daemon=True).start()
        else:
            _send_all(kind, list(messages))
        return len(messages)
    except Exception:  # noqa: BLE001 -- an e-mail must never turn a committed act into an error
        _log.warning("patient e-mail not prepared (kind=%s)", kind)
        return 0
