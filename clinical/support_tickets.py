"""
clinical/support_tickets.py
───────────────────────────
GEPER SUPPORT (migration 0049): the fixed vocabulary, the attachment rules and the support-contact setting shared by the hospital side
(`/admin/support/*`, clinical/support_endpoints.py and DataAccess) and the documentation. No database access and no HTTP here.

THE SUPPORT CONTACT. `CLINICAL_SUPPORT_EMAIL` is the address a hospital's Administrator is shown for GEPER support (default
`support@geper.in`). There is deliberately no telephone number. An invalid value REFUSES TO START the service, with the setting's name, and
`/readyz` repeats the check (`support_email_invalid`), the same rule as the other settings.

PATIENT DATA. A ticket is a message to GEPER's staff, who are not the hospital's clinical team: the contact and the create answers carry
`PATIENT_DATA_WARNING`. The repository defines no MRN format that a server-side check could match without refusing ordinary text, so the
text is not scanned; it is never written to a log or an audit row either.
"""

from __future__ import annotations

import os
import re
from typing import List, Mapping, Optional

SUPPORT_EMAIL_ENV = "CLINICAL_SUPPORT_EMAIL"
DEFAULT_SUPPORT_EMAIL = "support@geper.in"

PATIENT_DATA_WARNING = "Do not include patient names, MRNs, dates of birth or report contents."

# What a hospital sees as the author of a GEPER reply ("GEPER support" and the operator's display name).
GEPER_LABEL = "GEPER support"

CATEGORIES = ("sign_in_or_access", "reports", "lab_or_samples", "analysis", "integration", "performance", "other")
PRIORITIES = ("low", "normal", "high", "urgent")
STATUSES = ("open", "in_progress", "waiting_on_hospital", "resolved", "closed")
# a hospital may reply only while GEPER is still working the ticket; a resolved or closed ticket is reopened first
HOSPITAL_REPLY_STATUSES = ("open", "in_progress", "waiting_on_hospital")
# a hospital may reopen a resolved or closed ticket within this many days of the status change
REOPEN_WINDOW_DAYS = 14

SUBJECT_MAX = 200
TEXT_MAX = 10000
FILE_NAME_MAX = 200
ATTACHMENT_MAX_BYTES = 2 * 1024 * 1024
ATTACHMENT_TYPES = ("image/png", "image/jpeg", "text/plain")
LIST_LIMIT_MAX = 200

# ── refusal codes (the closed set SupportTicketError carries) ──────────────────────────────────────────────────────────────────────
INVALID_SUBJECT = "invalid_support_subject"
INVALID_CATEGORY = "invalid_support_category"
INVALID_PRIORITY = "invalid_support_priority"
INVALID_DESCRIPTION = "invalid_support_description"
INVALID_REPLY = "invalid_support_reply"
INVALID_STATUS = "invalid_support_status"
INVALID_ATTACHMENT = "invalid_attachment"
ATTACHMENT_TOO_LARGE = "attachment_too_large"
ATTACHMENT_TYPE_REFUSED = "attachment_type_refused"
NOT_OPEN = "support_ticket_not_open"
ALREADY_CLOSED = "support_ticket_already_closed"
NOT_REOPENABLE = "support_ticket_not_reopenable"
REOPEN_WINDOW_PASSED = "support_reopen_window_passed"

MESSAGES = {
    INVALID_SUBJECT: f"A subject of 1 to {SUBJECT_MAX} characters is required.",
    INVALID_CATEGORY: "The category must be one of: " + ", ".join(CATEGORIES) + ".",
    INVALID_PRIORITY: "The priority must be one of: " + ", ".join(PRIORITIES) + ".",
    INVALID_DESCRIPTION: f"A description of 1 to {TEXT_MAX} characters is required.",
    INVALID_REPLY: f"A reply of 1 to {TEXT_MAX} characters is required.",
    INVALID_STATUS: "The status must be one of: " + ", ".join(STATUSES) + ".",
    INVALID_ATTACHMENT: f"The attachment needs a file name of 1 to {FILE_NAME_MAX} characters, a content type and base64 content.",
    ATTACHMENT_TOO_LARGE: f"The attachment is larger than {ATTACHMENT_MAX_BYTES // (1024 * 1024)} MB.",
    ATTACHMENT_TYPE_REFUSED: "Only a PNG or JPEG image or a plain-text file can be attached, and its content must match its type.",
    NOT_OPEN: "This ticket is resolved or closed. Reopen it to reply.",
    ALREADY_CLOSED: "This ticket is already closed.",
    NOT_REOPENABLE: "Only a resolved or closed ticket can be reopened.",
    REOPEN_WINDOW_PASSED: f"This ticket was resolved or closed more than {REOPEN_WINDOW_DAYS} days ago. Raise a new ticket instead.",
}
# the codes answered 400 (the request itself is wrong); the others are 409 (the ticket's state refuses it)
BAD_REQUEST_CODES = frozenset(
    {
        INVALID_SUBJECT,
        INVALID_CATEGORY,
        INVALID_PRIORITY,
        INVALID_DESCRIPTION,
        INVALID_REPLY,
        INVALID_STATUS,
        INVALID_ATTACHMENT,
        ATTACHMENT_TOO_LARGE,
        ATTACHMENT_TYPE_REFUSED,
    }
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"

# One address, no display name, no spaces; deliberately stricter than RFC 5322 (a setting, not user input).
_EMAIL = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")


class SupportConfigError(ValueError):
    """`CLINICAL_SUPPORT_EMAIL` is invalid. The message names the setting, never the value."""


def support_email(environ: Optional[Mapping[str, str]] = None) -> str:
    """The configured support address (lower-cased), or the default when the setting is unset or empty."""
    env = os.environ if environ is None else environ
    raw = (env.get(SUPPORT_EMAIL_ENV) or "").strip()
    return raw.lower() if raw else DEFAULT_SUPPORT_EMAIL


def configuration_problems(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    env = os.environ if environ is None else environ
    raw = (env.get(SUPPORT_EMAIL_ENV) or "").strip()
    if not raw:
        return []
    if len(raw) > 254 or not _EMAIL.match(raw) or ".." in raw:
        return [f"{SUPPORT_EMAIL_ENV} is not a single email address"]
    return []


def require_valid_configuration(environ: Optional[Mapping[str, str]] = None) -> None:
    found = configuration_problems(environ)
    if found:
        raise SupportConfigError(
            "Refusing to start: the GEPER support contact configuration is invalid (docs/CLINICAL_DEPLOYMENT.md). "
            + "; ".join(found)
            + f". Set one address such as {DEFAULT_SUPPORT_EMAIL}, or unset it to use that default."
        )


def contact(environ: Optional[Mapping[str, str]] = None) -> dict:
    """What `GET /admin/support/contact` answers: the address, the categories and priorities a ticket takes, and the warning."""
    return {
        "email": support_email(environ),
        "categories": list(CATEGORIES),
        "priorities": list(PRIORITIES),
        "max_attachment_bytes": ATTACHMENT_MAX_BYTES,
        "attachment_types": list(ATTACHMENT_TYPES),
        "patient_data_warning": PATIENT_DATA_WARNING,
    }


def clean_text(raw: object, maximum: int) -> Optional[str]:
    """The stripped text, or None when it is not a string, empty, too long or holds a NUL."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > maximum or "\x00" in text:
        return None
    return text


def attachment_problem(content_type: str, content: bytes) -> Optional[str]:
    """None when `content` is acceptable for `content_type`, else the refusal code. The size is checked first; an image must start with
    its format's signature and a text file must be UTF-8 without NUL bytes, so a renamed executable or archive is refused."""
    if len(content) > ATTACHMENT_MAX_BYTES:
        return ATTACHMENT_TOO_LARGE
    if not content:
        return INVALID_ATTACHMENT
    if content_type == "image/png":
        return None if content.startswith(_PNG_SIGNATURE) else ATTACHMENT_TYPE_REFUSED
    if content_type == "image/jpeg":
        return None if content.startswith(_JPEG_SIGNATURE) else ATTACHMENT_TYPE_REFUSED
    if content_type == "text/plain":
        if b"\x00" in content:
            return ATTACHMENT_TYPE_REFUSED
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            return ATTACHMENT_TYPE_REFUSED
        return None
    return ATTACHMENT_TYPE_REFUSED


def reference(ticket_id: object) -> str:
    """A short reference for a ticket, for people to quote (`GS-1A2B3C4D`): the first eight hex digits of its id."""
    return "GS-" + str(ticket_id).replace("-", "")[:8].upper()
