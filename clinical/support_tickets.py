"""
clinical/support_tickets.py
───────────────────────────
GEPER SUPPORT (migration 0049): the fixed vocabulary, the attachment rules and the support-contact setting shared by the hospital side
(`/admin/support/*`, clinical/support_endpoints.py and DataAccess) and the documentation. No database access and no HTTP here.

THE SUPPORT CONTACT. `CLINICAL_SUPPORT_EMAIL` is the address a hospital's Administrator is shown for GEPER support (default
`support@geper.in`). There is deliberately no telephone number. An invalid value REFUSES TO START the service, with the setting's name, and
`/readyz` repeats the check (`support_email_invalid`), the same rule as the other settings.

SUPPORT ACCESS. On one open ticket an Administrator may let GEPER support READ that hospital's settings, staff accounts and error log for a
few hours (`CLINICAL_SUPPORT_ACCESS_HOURS`, default 4, at most 24), and end it at any time; closing the ticket ends it too. Patient records,
reports and samples are never reachable this way (migration 0049, `platform_support_access_*`). When granting, the Administrator may also
allow a few safe fixes ("read and fix", migration 0053, clinical/support_actions.py); read only stays the default.

OFFLINE INSTALLS. `CLINICAL_SUPPORT_TICKETS` is one of:
  * `on` (the default): tickets live on GEPER's shared servers, where GEPER support works them directly.
  * `offline`: a hospital on its own servers with no link to GEPER. Tickets are raised and kept there; the Administrator exports a signed
    file for each and emails it to support@geper.in, and imports GEPER's signed reply file (clinical/support_exchange.py). No ticket email
    is sent from the hospital's servers.
  * `link`: as `offline`, but the Administrator's "Sync with GEPER" sends the files over the one approved outbound connection
    (`CLINICAL_SUPPORT_LINK_URL`) and fetches the replies.
  * `off`: no tickets at all; the contact route still shows the support address and raising a ticket is refused with `support_tickets_off`.

RESPONSE-TIME TARGETS (migration 0059). Each priority has two targets, in minutes from the moment a ticket is raised: GEPER's first reply
and the ticket being solved (resolved or closed). `CLINICAL_SUPPORT_SLA_TARGETS` sets them as `priority=first/resolution` pairs, for example
`urgent=60/480,high=240/1440,normal=480/4320,low=1440/7200` (the defaults: 1 hour / 8 hours, 4 hours / 1 day, 8 hours / 3 days, 1 day / 5 days,
on the clock, every day). A priority left out keeps its default. They are GEPER's own working targets for its support team, not a
promise to a hospital; a ticket waiting on the hospital is shown as paused. An invalid value refuses to start the service.

PATIENT DATA. A ticket is a message to GEPER's staff, who are not the hospital's clinical team: the contact and the create answers carry
`PATIENT_DATA_WARNING`. The repository defines no MRN format that a server-side check could match without refusing ordinary text, so the
text is not scanned; it is never written to a log or an audit row either.
"""

from __future__ import annotations

import os
import re
from typing import Dict, List, Mapping, Optional

SUPPORT_EMAIL_ENV = "CLINICAL_SUPPORT_EMAIL"
DEFAULT_SUPPORT_EMAIL = "support@geper.in"
ACCESS_HOURS_ENV = "CLINICAL_SUPPORT_ACCESS_HOURS"
DEFAULT_ACCESS_HOURS = 4
MAX_ACCESS_HOURS = 24  # the database refuses a longer grant too (support_access_grants_window)
TICKETS_ENV = "CLINICAL_SUPPORT_TICKETS"

SLA_TARGETS_ENV = "CLINICAL_SUPPORT_SLA_TARGETS"
#: minutes to GEPER's first reply and to the ticket being solved, per priority (see the module docstring)
DEFAULT_SLA_TARGETS = {
    "urgent": {"first_response_minutes": 60, "resolution_minutes": 8 * 60},
    "high": {"first_response_minutes": 4 * 60, "resolution_minutes": 24 * 60},
    "normal": {"first_response_minutes": 8 * 60, "resolution_minutes": 3 * 24 * 60},
    "low": {"first_response_minutes": 24 * 60, "resolution_minutes": 5 * 24 * 60},
}
SLA_MAX_MINUTES = 90 * 24 * 60

PATIENT_DATA_WARNING = "Do not include patient names, MRNs, dates of birth or report contents."

# What a hospital sees as the author of a GEPER reply ("GEPER support" and the operator's display name).
GEPER_LABEL = "GEPER support"

CATEGORIES = ("sign_in_or_access", "reports", "lab_or_samples", "analysis", "integration", "performance", "other")
PRIORITIES = ("low", "normal", "high", "urgent")
STATUSES = ("open", "in_progress", "waiting_on_hospital", "resolved", "closed")
# a hospital may reply only while GEPER is still working the ticket; a resolved or closed ticket is reopened first
HOSPITAL_REPLY_STATUSES = ("open", "in_progress", "waiting_on_hospital")
# support access may be granted only while GEPER is still working the ticket
ACCESS_STATUSES = HOSPITAL_REPLY_STATUSES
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
INVALID_ACCESS_HOURS = "invalid_support_access_hours"
INVALID_ALLOW_ACTIONS = "invalid_support_allow_actions"
ACCESS_ALREADY_GRANTED = "support_access_already_granted"
ACCESS_NOT_ACTIVE = "support_access_not_active"
ACCESS_TICKET_NOT_OPEN = "support_access_ticket_not_open"
TICKETS_OFF = "support_tickets_off"
NOT_FILE_MODE = "support_exchange_not_offline"
ACCESS_NOT_SHARED = "support_access_needs_shared_servers"
INVALID_FILE = "invalid_support_file"
BAD_SIGNATURE = "support_file_signature_invalid"
WRONG_HOSPITAL = "support_file_wrong_hospital"
WRONG_DIRECTION = "support_file_wrong_direction"
NOT_SET_UP = "support_exchange_not_set_up"
LINK_UNAVAILABLE = "support_link_unavailable"
NOT_LINKED = "support_link_not_set_up"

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
    INVALID_ACCESS_HOURS: f"Support access lasts a whole number of hours from 1 to {MAX_ACCESS_HOURS}.",
    INVALID_ALLOW_ACTIONS: "allow_actions is true (read and fix) or false (read only).",
    ACCESS_ALREADY_GRANTED: "GEPER support already has access on this ticket. End it first to grant it again.",
    ACCESS_NOT_ACTIVE: "GEPER support has no access on this ticket to end.",
    ACCESS_TICKET_NOT_OPEN: "Support access can be granted only while the ticket is open with GEPER.",
    TICKETS_OFF: "Tickets are turned off on this installation. Email GEPER support at the address shown instead.",
    ACCESS_NOT_SHARED: "GEPER support can read this installation only on GEPER's shared servers. Attach what they need to the ticket instead.",
    NOT_FILE_MODE: "Ticket files are used only on an installation without a live link to GEPER (CLINICAL_SUPPORT_TICKETS=offline or link).",
    INVALID_FILE: "This is not a GEPER support file, or it is damaged or too large.",
    BAD_SIGNATURE: "This file's signature does not match. It was changed after it was made, or it was made for another hospital.",
    WRONG_HOSPITAL: "This file belongs to another hospital or another ticket.",
    WRONG_DIRECTION: "This is a ticket file for GEPER, not a reply file from GEPER.",
    NOT_SET_UP: "The signing key for GEPER support files is not set up on this installation (CLINICAL_SUPPORT_EXCHANGE_KEY_FILE).",
    LINK_UNAVAILABLE: "GEPER support could not be reached over the approved link. Export the ticket and email it instead.",
    NOT_LINKED: "The approved link to GEPER support is not set up (CLINICAL_SUPPORT_TICKETS=link and CLINICAL_SUPPORT_LINK_URL).",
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
        INVALID_ACCESS_HOURS,
        INVALID_ALLOW_ACTIONS,
        INVALID_FILE,
        BAD_SIGNATURE,
        WRONG_HOSPITAL,
        WRONG_DIRECTION,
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


def access_hours(environ: Optional[Mapping[str, str]] = None) -> int:
    """How long a grant of support access lasts when the Administrator names no length (`CLINICAL_SUPPORT_ACCESS_HOURS`, default 4)."""
    env = os.environ if environ is None else environ
    raw = (env.get(ACCESS_HOURS_ENV) or "").strip()
    if raw.isdigit() and 1 <= int(raw) <= MAX_ACCESS_HOURS:
        return int(raw)
    return DEFAULT_ACCESS_HOURS


def tickets_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """False on an installation that has turned tickets off (`CLINICAL_SUPPORT_TICKETS=off`, for a hospital with no link to GEPER)."""
    env = os.environ if environ is None else environ
    return tickets_mode(env) != "off"


MODES = ("on", "offline", "link", "off")
_OFF_WORDS = ("off", "false", "0", "no")
_ON_WORDS = ("on", "true", "1", "yes", "")


def tickets_mode(environ: Optional[Mapping[str, str]] = None) -> str:
    """`on`, `offline`, `link` or `off` (`CLINICAL_SUPPORT_TICKETS`; an unknown value is refused at start-up, and read here as `off`)."""
    env = os.environ if environ is None else environ
    raw = (env.get(TICKETS_ENV) or "").strip().lower()
    if raw in _ON_WORDS:
        return "on"
    if raw in ("offline", "link"):
        return raw
    return "off"


def exchanges_files(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True where tickets travel to GEPER as signed files (`offline` or `link`), not by GEPER reading the shared database."""
    return tickets_mode(environ) in ("offline", "link")


def configuration_problems(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    env = os.environ if environ is None else environ
    found: List[str] = []
    raw = (env.get(SUPPORT_EMAIL_ENV) or "").strip()
    if raw and (len(raw) > 254 or not _EMAIL.match(raw) or ".." in raw):
        found.append(f"{SUPPORT_EMAIL_ENV} is not a single email address")
    hours = (env.get(ACCESS_HOURS_ENV) or "").strip()
    if hours and not (hours.isdigit() and 1 <= int(hours) <= MAX_ACCESS_HOURS):
        found.append(f"{ACCESS_HOURS_ENV} is not a whole number of hours from 1 to {MAX_ACCESS_HOURS}")
    tickets = (env.get(TICKETS_ENV) or "").strip().lower()
    if tickets and tickets not in _ON_WORDS + _OFF_WORDS + ("offline", "link"):
        found.append(f"{TICKETS_ENV} is not on, offline, link or off")
    try:
        sla_targets(env)
    except ValueError:
        found.append(
            f"{SLA_TARGETS_ENV} is not a list of priority=first/resolution minutes (for example urgent=60/480,high=240/1440), "
            f"each from 1 to {SLA_MAX_MINUTES} with the first no later than the resolution"
        )
    return found


def sla_targets(environ: Optional[Mapping[str, str]] = None) -> Dict[str, Dict[str, int]]:
    """The response-time targets per priority (migration 0059): the defaults, with `CLINICAL_SUPPORT_SLA_TARGETS` on top. ValueError when
    the setting is malformed (`configuration_problems` names it, and the service refuses to start)."""
    env = os.environ if environ is None else environ
    out = {p: dict(t) for p, t in DEFAULT_SLA_TARGETS.items()}
    raw = (env.get(SLA_TARGETS_ENV) or "").strip()
    if not raw:
        return out
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        priority, sep, value = part.partition("=")
        priority = priority.strip().lower()
        first, slash, resolution = value.partition("/")
        if not sep or not slash or priority not in PRIORITIES:
            raise ValueError(part)
        first, resolution = first.strip(), resolution.strip()
        if not (first.isdigit() and resolution.isdigit()):
            raise ValueError(part)
        f, r = int(first), int(resolution)
        if not (1 <= f <= SLA_MAX_MINUTES and 1 <= r <= SLA_MAX_MINUTES and f <= r):
            raise ValueError(part)
        out[priority] = {"first_response_minutes": f, "resolution_minutes": r}
    return out


def require_valid_configuration(environ: Optional[Mapping[str, str]] = None) -> None:
    found = configuration_problems(environ)
    if found:
        raise SupportConfigError(
            "Refusing to start: the GEPER support configuration is invalid (docs/CLINICAL_DEPLOYMENT.md). "
            + "; ".join(found)
            + ". Fix the named setting, or unset it to use its default."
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
        "tickets_enabled": tickets_enabled(environ),
        # on | offline | link | off: in offline and link mode a ticket goes to GEPER as a signed file (clinical/support_exchange.py)
        "tickets_mode": tickets_mode(environ),
        "support_access_default_hours": access_hours(environ),
        "support_access_max_hours": MAX_ACCESS_HOURS,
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


SOLVED = ("resolved", "closed")
_ANY_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")


def _scrub(text: str) -> str:
    """Strip addresses and numbers a reply may carry; a person still checks the draft."""
    return _PHONE.sub("[number removed]", _ANY_EMAIL.sub("[address removed]", text)).strip()


def help_note_draft(view: Mapping[str, object]) -> str:
    """A DRAFT help note for Soma built from a solved ticket.

    Only GEPER's own replies go in, never the hospital's messages, names or the
    hospital itself, so the draft carries no patient or hospital detail. It is
    marked `status: draft`: Soma never uses it until GEPER edits it, saves it in
    soma-chatbot/knowledge/geper-help/ and changes the status to approved.
    """
    subject = clean_text(view.get("subject"), 200) or "A support question"
    subject = _scrub(subject).replace("\n", " ")
    category = clean_text(view.get("category"), 60) or "other"
    replies = [
        _scrub(str(m.get("body") or ""))
        for m in (view.get("messages") or [])
        if isinstance(m, Mapping) and m.get("kind") == "reply" and m.get("author_kind") == "geper" and m.get("body")
    ]
    answer = "\n\n".join(r for r in replies if r) or "Write the answer here."
    return (
        "---\n"
        f"title: {subject}\n"
        f"category: {category}\n"
        "status: draft\n"
        "---\n\n"
        "<!-- Drafted from a solved support ticket. Rewrite it as general steps, check that\n"
        "nothing names a hospital, a person or a patient, then change status to approved. -->\n\n"
        f"## {subject}\n\n{answer}\n"
    )
