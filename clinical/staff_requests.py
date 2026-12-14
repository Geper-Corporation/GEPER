"""
clinical/staff_requests.py
──────────────────────────
ASK AN ADMINISTRATOR (migration 0052): the rules of a request a member of staff sends to their own hospital's Administrators.

Only an Administrator can raise a support ticket with GEPER (clinical/support_tickets.py). Everyone else asks an Administrator here:

  * any member of staff sends a request (`open`) and follows the ones THEY sent; nobody else's;
  * an Administrator sees every request of the organisation, replies (`answered`), resolves it (`resolved`) and, when GEPER is needed,
    hands it on as a support ticket (the ticket is linked to the request; GEPER never reads the request itself);
  * the sender's reply on an `answered` or `resolved` request sends it back to the Administrators (`open`); an Administrator's reply on a
    `resolved` one marks it `answered` again.

Who can be asked is answered by `administrators`, open to every signed-in member of staff: the names and work addresses of the
organisation's enabled Administrator accounts, nothing else about them.

Every refusal is one of the closed set of codes below with a fixed text: nothing the caller sent comes back in an error.
"""

from __future__ import annotations

from typing import Optional

from clinical.support_tickets import PATIENT_DATA_WARNING, clean_text  # noqa: F401 -- re-exported: one warning, one text rule

CATEGORIES = ("access", "how_to", "problem", "change", "other")
CATEGORY_LABELS = {
    "access": "Access or permissions",
    "how_to": "How do I...",
    "problem": "Something is not working",
    "change": "A change to my account",
    "other": "Something else",
}
STATUSES = ("open", "answered", "resolved")

SUBJECT_MAX = 200
TEXT_MAX = 5000
LIST_LIMIT_MAX = 200
ADMINISTRATORS_MAX = 50

# the closed set of refusal codes
INVALID_SUBJECT = "invalid_request_subject"
INVALID_CATEGORY = "invalid_request_category"
INVALID_BODY = "invalid_request_body"
INVALID_REPLY = "invalid_request_reply"
INVALID_STATUS = "invalid_request_status"
ALREADY_RESOLVED = "request_already_resolved"
ALREADY_ESCALATED = "request_already_escalated"
NO_ADMINISTRATOR = "no_administrator"

MESSAGES = {
    INVALID_SUBJECT: f"The subject must be 1 to {SUBJECT_MAX} characters.",
    INVALID_CATEGORY: "The category is not one of the listed categories.",
    INVALID_BODY: f"The message must be 1 to {TEXT_MAX} characters.",
    INVALID_REPLY: f"The reply must be 1 to {TEXT_MAX} characters.",
    INVALID_STATUS: "The status is not one of open, answered or resolved.",
    ALREADY_RESOLVED: "This request is already resolved.",
    ALREADY_ESCALATED: "This request was already handed on to GEPER support.",
    NO_ADMINISTRATOR: "Your organisation has no Administrator to ask yet.",
}

BAD_REQUEST_CODES = frozenset({INVALID_SUBJECT, INVALID_CATEGORY, INVALID_BODY, INVALID_REPLY, INVALID_STATUS})


def reference(request_id: object) -> str:
    """The short reference both sides show: `REQ-` and the first eight hex digits of the id, upper case."""
    return "REQ-" + str(request_id).replace("-", "")[:8].upper()


def status_after_reply(current: str, by_administrator: bool) -> Optional[str]:
    """The status a reply moves the request to, or None when it stays. An Administrator's reply waits on the sender; the sender's reply
    waits on the Administrators."""
    target = "answered" if by_administrator else "open"
    return None if current == target else target
