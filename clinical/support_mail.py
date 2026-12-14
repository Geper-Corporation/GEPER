"""
clinical/support_mail.py
────────────────────────
GEPER SUPPORT (migration 0049): the emails that tell each side a ticket changed, so nobody has to keep the screen open.

WHO HEARS WHAT. The side that acted is not told about its own act, except that the person who raises a ticket gets a confirmation.

  * a hospital Administrator raises a ticket      -> GEPER support (`CLINICAL_SUPPORT_EMAIL`) and a confirmation to the raiser
  * the hospital replies, closes or reopens       -> GEPER support
  * GEPER replies                                  -> the Administrator who raised the ticket
  * GEPER sets waiting_on_hospital, resolved or
    closed                                         -> the Administrator who raised the ticket
  * GEPER support makes a fix under the hospital's
    "read and fix" access (migration 0053)         -> BOTH: the Administrator who raised the ticket and GEPER support
                                                      (the side that acted is told too: a change inside a hospital is never quiet)

NO PATIENT DATA. An email carries the ticket's reference, its subject, the hospital's name, its status, what happened and a link to open
it. Never the description, a reply's text or the attachment: those stay behind the sign-in. The hospital is already told not to put
patient data in a ticket (`support_tickets.PATIENT_DATA_WARNING`), and the email adds the same line.

THE MAIL SETUP. The same SMTP settings the sign-in codes use (`CLINICAL_SMTP_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_FROM`; STARTTLS with
the server's certificate checked; clinical/sign_in_code.py). Unset, nothing is sent and nothing fails: that is the state of every test
run. Two optional settings add the link: `CLINICAL_SUPPORT_CONSOLE_URL` (GEPER's support console, the link GEPER gets) and
`CLINICAL_STAFF_CONSOLE_URL` (the hospital's staff console, the link the hospital gets). Each must be an https:// address with no
query or fragment; any other value is ignored and the email says where to look instead.

SENDING NEVER BLOCKS OR BREAKS THE ACT. The caller sends only after its transaction committed, the send runs on a background thread, and a
failure is logged with the event name and the ticket reference only (no address, subject or server reply). A lost email does not undo
or repeat the ticket change: the ticket itself is the record.
"""

from __future__ import annotations

import logging
import os
import re
import smtplib
import ssl
import threading
from email.message import EmailMessage
from typing import Any, Callable, List, Mapping, Optional, Tuple

from clinical import smtp_settings, support_tickets

_log = logging.getLogger("clinical.support_mail")

SUPPORT_CONSOLE_URL_ENV = "CLINICAL_SUPPORT_CONSOLE_URL"
STAFF_CONSOLE_URL_ENV = "CLINICAL_STAFF_CONSOLE_URL"
# The address the support emails come from. Unset, empty or not one plain address = the support address itself
# (CLINICAL_SUPPORT_EMAIL, default support@geper.in), so they never come from a hospital's or a person's mailbox. The SMTP
# account (CLINICAL_SMTP_USER) must be allowed to send as it; the sign-in codes keep their own CLINICAL_SMTP_FROM.
MAIL_FROM_ENV = "CLINICAL_SUPPORT_MAIL_FROM"

# The events, a closed set. Each names who is told (see the module docstring).
CREATED = "created"
HOSPITAL_REPLIED = "hospital_replied"
HOSPITAL_CLOSED = "hospital_closed"
HOSPITAL_REOPENED = "hospital_reopened"
GEPER_REPLIED = "geper_replied"
GEPER_STATUS = "geper_status"
GEPER_ACTION = "geper_action"

TO_GEPER = (CREATED, HOSPITAL_REPLIED, HOSPITAL_CLOSED, HOSPITAL_REOPENED, GEPER_ACTION)
TO_HOSPITAL = (CREATED, GEPER_REPLIED, GEPER_STATUS, GEPER_ACTION)
# A GEPER status change the hospital hears about: the ones that ask something of them or end the work. Assigning and `in_progress` do not.
NOTIFIED_STATUSES = ("waiting_on_hospital", "resolved", "closed")

STATUS_WORDS = {
    "open": "Open",
    "in_progress": "In progress",
    "waiting_on_hospital": "Waiting on the hospital",
    "resolved": "Resolved",
    "closed": "Closed",
}

# Sends run on a background thread; tests set this False to send in line and see the result.
_BACKGROUND = True

_HTTPS = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$")


def enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True only when the deployment configured outgoing mail (the sign-in codes' SMTP settings). Never on an installation whose tickets
    travel as signed files (CLINICAL_SUPPORT_TICKETS=offline or link): the Administrator emails the file to GEPER instead."""
    from clinical import support_tickets

    return smtp_settings.configured(environ) and not support_tickets.exchanges_files(environ)


def console_url(env_name: str, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The configured console address, or None when unset or not a plain https:// address."""
    env = os.environ if environ is None else environ
    raw = (env.get(env_name) or "").strip()
    if not raw or not _HTTPS.match(raw):
        return None
    return raw.rstrip("/")


def _one_line(value: Any, limit: int = 200) -> str:
    """Header-safe text: every run of whitespace (a newline included) becomes one space."""
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def reference(ticket_id: Any) -> str:
    """The short reference both consoles show (support_tickets.reference)."""
    return support_tickets.reference(ticket_id)


def _what_happened(event: str, status: str, for_geper: bool, action: Optional[str] = None) -> str:
    if event == GEPER_ACTION:
        from clinical import support_actions

        words = support_actions.ACTION_WORDS.get(str(action or ""), "made a change")
        return (
            f"GEPER support {words} on this ticket, under the hospital's permission."
            if for_geper
            else f"GEPER support {words} on your ticket, under the access you allowed. You can end that access at any time."
        )
    if event == CREATED:
        return (
            "A hospital raised a new support ticket."
            if for_geper
            else "Your support ticket was received by GEPER support."
        )
    if event == HOSPITAL_REPLIED:
        return "The hospital replied on this ticket."
    if event == HOSPITAL_CLOSED:
        return "The hospital closed this ticket."
    if event == HOSPITAL_REOPENED:
        return "The hospital reopened this ticket."
    if event == GEPER_REPLIED:
        return "GEPER support replied on your ticket."
    if status == "waiting_on_hospital":
        return "GEPER support is waiting for your reply on this ticket."
    if status == "resolved":
        return (
            "GEPER support marked your ticket as resolved. You can reopen it within %d days."
            % support_tickets.REOPEN_WINDOW_DAYS
        )
    return "GEPER support closed your ticket."


def compose(
    event: str, ticket: Mapping[str, Any], for_geper: bool, environ: Optional[Mapping[str, str]] = None
) -> Tuple[str, str]:
    """(subject, plain-text body) for one recipient side. Only the reference, subject, hospital, status, event and link: never the
    description, a reply's text or the attachment."""
    ref = reference(ticket["ticket_id"])
    status = str(ticket.get("status") or "")
    hospital = _one_line(ticket.get("organisation_name")) or "a hospital"
    title = _one_line(ticket.get("subject"))
    happened = _what_happened(event, status, for_geper, ticket.get("support_action"))
    if for_geper:
        base = console_url(SUPPORT_CONSOLE_URL_ENV, environ)
        link = f"{base}/#/tickets/{ticket['ticket_id']}" if base else None
        where = "Open it in the GEPER support console."
        mail_subject = f"[{ref}] {happened.rstrip('.')} ({hospital})"
    else:
        base = console_url(STAFF_CONSOLE_URL_ENV, environ)
        link = base
        where = "Open it from Support in the Bij staff console."
        mail_subject = f"[{ref}] {happened.rstrip('.')}"
    lines = [
        happened,
        "",
        f"Ticket: {ref}",
        f"Subject: {title}",
        f"Hospital: {hospital}",
        f"Status: {STATUS_WORDS.get(status, status)}",
        "",
        (f"Open the ticket: {link}" if link else where),
        "",
        "The ticket's text and any attachment are only shown after you sign in. "
        + support_tickets.PATIENT_DATA_WARNING,
    ]
    return _one_line(mail_subject, 250), "\n".join(lines) + "\n"


def recipients(
    event: str, ticket: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None
) -> List[Tuple[str, bool]]:
    """[(address, for_geper)] for one event. The hospital side is the Administrator who raised the ticket (`notify_email`, absent when
    that account is disabled); a GEPER status change reaches them only for `NOTIFIED_STATUSES`."""
    out: List[Tuple[str, bool]] = []
    if event in TO_GEPER:
        out.append((support_tickets.support_email(environ), True))
    if event in TO_HOSPITAL:
        if event == GEPER_STATUS and ticket.get("status") not in NOTIFIED_STATUSES:
            return out
        address = (ticket.get("notify_email") or "").strip()
        if address and address.isascii() and address.count("@") == 1 and "\n" not in address and "\r" not in address:
            out.append((address, False))
    return out


def mail_from(environ: Optional[Mapping[str, str]] = None) -> str:
    """Who the support emails are from: CLINICAL_SUPPORT_MAIL_FROM when it is one plain address, else the support address."""
    env = os.environ if environ is None else environ
    raw = (env.get(MAIL_FROM_ENV) or "").strip()
    if raw and support_tickets.configuration_problems({support_tickets.SUPPORT_EMAIL_ENV: raw}) == []:
        return raw.lower()
    return support_tickets.support_email(env)


def _deliver(to: str, subject: str, body: str) -> None:
    """One message over STARTTLS, the sign-in codes' SMTP account, from `mail_from()`."""
    user = smtp_settings.user()
    message = EmailMessage()
    message["From"] = mail_from()
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    with smtplib.SMTP(smtp_settings.host(), smtp_settings.port(), timeout=15) as server:
        server.starttls(context=ssl.create_default_context())
        server.login(user, smtp_settings.require_password())
        server.send_message(message)


def _send_all(
    event: str, ref: str, messages: List[Tuple[str, str, str]], deliver: Callable[[str, str, str], None]
) -> None:
    for to, subject, body in messages:
        try:
            deliver(to, subject, body)
        except Exception:  # noqa: BLE001 -- best effort: the ticket is the record, an email is a nudge
            _log.warning("support email not sent (event=%s, ticket=%s)", event, ref)


def notify(event: str, ticket: Optional[Mapping[str, Any]], *, background: Optional[bool] = None) -> int:
    """
    Send this event's emails, AFTER the change committed. Returns how many were queued (0 when mail is not configured). Never raises.
    `ticket` is the view the act returned (it carries `organisation_name` and, on the hospital side's behalf, `notify_email`).
    """
    try:
        if ticket is None or not enabled() or event not in TO_GEPER + TO_HOSPITAL:
            return 0
        messages = [(to, *compose(event, ticket, for_geper)) for to, for_geper in recipients(event, ticket)]
        if not messages:
            return 0
        ref = reference(ticket["ticket_id"])
        if _BACKGROUND if background is None else background:
            threading.Thread(target=_send_all, args=(event, ref, messages, _deliver), daemon=True).start()
        else:
            _send_all(event, ref, messages, _deliver)
        return len(messages)
    except Exception:  # noqa: BLE001 -- an email must never turn a committed change into an error
        _log.warning("support email not prepared (event=%s)", event)
        return 0


def strip_notice_fields(view: Mapping[str, Any]) -> dict:
    """The view without the fields kept only for the email (`notify_email`), before it is answered to anyone."""
    return {k: v for k, v in view.items() if k != "notify_email"}
