"""
clinical/staff_request_mail.py
──────────────────────────────
ASK AN ADMINISTRATOR (migration 0052): the emails that tell each side a request changed.

WHO HEARS WHAT. The side that acted is not told about its own act.

  * a member of staff sends a request, or replies on one   -> every enabled Administrator of the organisation (but the one acting)
  * an Administrator replies, resolves or hands it on      -> the member of staff who sent it

NO PATIENT DATA, NO TEXT. An email carries the request's reference, its subject, the organisation, its status, what happened and a link to
the staff console. Never the request's text or a reply: those stay behind the sign-in.

The mail setup, the From address, the background send and the never-fail rule are those of the support emails (clinical/support_mail.py).
"""

from __future__ import annotations

import logging
import threading
from typing import Any, List, Mapping, Optional, Tuple

from clinical import staff_requests, support_mail

_log = logging.getLogger("clinical.staff_request_mail")

CREATED = "created"
SENDER_REPLIED = "sender_replied"
ADMIN_REPLIED = "admin_replied"
ADMIN_RESOLVED = "admin_resolved"
ESCALATED = "escalated"

TO_ADMINS = (CREATED, SENDER_REPLIED)
TO_SENDER = (ADMIN_REPLIED, ADMIN_RESOLVED, ESCALATED)

STATUS_WORDS = {"open": "Waiting on an Administrator", "answered": "Answered", "resolved": "Resolved"}

_HAPPENED = {
    CREATED: "A member of staff sent a request to the Administrators.",
    SENDER_REPLIED: "A member of staff replied on their request.",
    ADMIN_REPLIED: "An Administrator replied on your request.",
    ADMIN_RESOLVED: "An Administrator marked your request as resolved.",
    ESCALATED: "An Administrator passed your request on to GEPER support.",
}

_BACKGROUND = True


def _plain_address(address: Any) -> Optional[str]:
    text = (address or "").strip() if isinstance(address, str) else ""
    if text and text.isascii() and text.count("@") == 1 and "\n" not in text and "\r" not in text:
        return text
    return None


def compose(event: str, request: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None) -> Tuple[str, str]:
    """(subject, plain-text body). Only the reference, subject, organisation, status, event and link."""
    ref = staff_requests.reference(request["request_id"])
    happened = _HAPPENED[event]
    base = support_mail.console_url(support_mail.STAFF_CONSOLE_URL_ENV, environ)
    lines = [
        happened,
        "",
        f"Request: {ref}",
        f"Subject: {support_mail._one_line(request.get('subject'))}",
        f"From: {support_mail._one_line(request.get('created_by_name')) or 'a member of staff'}",
        f"Hospital: {support_mail._one_line(request.get('organisation_name')) or 'your hospital'}",
        f"Status: {STATUS_WORDS.get(str(request.get('status')), str(request.get('status')))}",
        "",
        (f"Open it: {base}" if base else "Open it from the staff console."),
        "",
        "The request's text and replies are only shown after you sign in. " + staff_requests.PATIENT_DATA_WARNING,
    ]
    return support_mail._one_line(f"[{ref}] {happened.rstrip('.')}", 250), "\n".join(lines) + "\n"


def recipients(event: str, request: Mapping[str, Any]) -> List[str]:
    if event in TO_ADMINS:
        seen: List[str] = []
        for a in request.get("notify_admins") or []:
            plain = _plain_address(a)
            if plain and plain.lower() not in (s.lower() for s in seen):
                seen.append(plain)
        return seen
    if event in TO_SENDER:
        plain = _plain_address(request.get("notify_email"))
        return [plain] if plain else []
    return []


def _send_all(event: str, ref: str, messages: List[Tuple[str, str, str]]) -> None:
    for to, subject, body in messages:
        try:
            support_mail._deliver(to, subject, body)
        except Exception:  # noqa: BLE001 -- best effort: the request is the record, an email is a nudge
            _log.warning("staff request email not sent (event=%s, request=%s)", event, ref)


def notify(event: str, request: Optional[Mapping[str, Any]], *, background: Optional[bool] = None) -> int:
    """Send this event's emails AFTER the change committed. Returns how many were queued (0 when mail is not configured). Never raises."""
    try:
        if request is None or not support_mail.enabled() or event not in TO_ADMINS + TO_SENDER:
            return 0
        subject, body = compose(event, request)
        messages = [(to, subject, body) for to in recipients(event, request)]
        if not messages:
            return 0
        ref = staff_requests.reference(request["request_id"])
        if _BACKGROUND if background is None else background:
            threading.Thread(target=_send_all, args=(event, ref, messages), daemon=True).start()
        else:
            _send_all(event, ref, messages)
        return len(messages)
    except Exception:  # noqa: BLE001 -- an email must never turn a committed change into an error
        _log.warning("staff request email not prepared (event=%s)", event)
        return 0


NOTICE_FIELDS = ("notify_email", "notify_admins")


def strip_notice_fields(view: Mapping[str, Any]) -> dict:
    """The view without the fields kept only for the email, before it is answered to anyone."""
    return {k: v for k, v in view.items() if k not in NOTICE_FIELDS}
