"""
clinical/staff_alerts.py
────────────────────────
STAFF ALERTS (migration 0056): GEPER tells the right people when something needs them, so nobody has to keep checking a screen.

THE THREE ALERTS, AND WHO GETS EACH. Recipients are the organisation's enabled, non-system accounts holding a live role:

  * `analysis_failed`  a sample's analysis by the Bij AI service failed for good   -> the Lab technicians, and whoever asked for it
                       (the service refused or failed it, or it ran out of attempts;
                       raised by the analysis sender, geper/api/analysis_request_sender.py, through
                       DataAccess.record_analysis_request_outcome and claim_due_analysis_requests); also, when set,
                       GEPER's own team at `CLINICAL_ANALYSIS_FAILURE_EMAIL`, by email only
  * `report_ready`     a report was submitted for sign-off (draft or returned ->    -> the Approvers, never the Interpreter who submitted it
                       under_review, DataAccess.submit_for_review)
  * `new_order`        an order was placed for the laboratory (DataAccess.place_order) -> the Lab technicians, except the person
                                                                                         who placed it

The alert is written IN THE SAME TRANSACTION as the act, under a savepoint: the act commits with its alerts or without them (a database
that lacks the table, or any other failure, is logged and the act goes on), never fails because of them. The unique key
(org, person, kind, subject, occurrence) turns a retried act into no second alert.

EACH PERSON'S LIST. `GET /alerts` (clinical/staff_alert_endpoints.py) is the caller's own alerts, newest first, with how many are unread;
the hospital portal shows it as a list on the screen. The caller marks one read, or all. Nobody reads another person's alerts.

THE EMAIL, after the commit and only where outgoing mail is configured (the support emails' SMTP account and From address,
clinical/support_mail.py; never on an installation whose tickets travel as signed files). It says what kind of thing needs the person, the
hospital and a link to sign in (`CLINICAL_STAFF_CONSOLE_URL`). NEVER a patient's name, an order's indication, a variant or a result, and
not even the order's or report's id: those stay behind the sign-in. Sending runs on a background thread and a failure is logged with the
kind only; the alert on the screen is the record.

THE SWITCH. `CLINICAL_STAFF_ALERTS`:
  * `on` (the default)  alerts on the screen, and emails where mail is configured
  * `screen`            alerts on the screen only, no email
  * `off`               no alerts at all (nothing is written)
Anything else is read as `on`, so a typing mistake never silences the alerts.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from clinical import support_mail

_log = logging.getLogger("clinical.staff_alerts")

SWITCH_ENV = "CLINICAL_STAFF_ALERTS"
ANALYSIS_FAILURE_EMAIL_ENV = "CLINICAL_ANALYSIS_FAILURE_EMAIL"

ON = "on"
SCREEN = "screen"
OFF = "off"
MODES = (ON, SCREEN, OFF)

ANALYSIS_FAILED = "analysis_failed"
REPORT_READY = "report_ready"
NEW_ORDER = "new_order"
KINDS = (ANALYSIS_FAILED, REPORT_READY, NEW_ORDER)

# the subject each kind points to (the table's CHECK holds the same pairs)
SUBJECT_TYPES = {ANALYSIS_FAILED: "analysis_request", REPORT_READY: "report", NEW_ORDER: "order"}

# who is told, by role (and, for a failed analysis, the person who asked for it)
RECIPIENT_ROLES = {
    ANALYSIS_FAILED: ("Lab technician",),
    REPORT_READY: ("Approver",),
    NEW_ORDER: ("Lab technician",),
}
RECIPIENTS_MAX = 200

TITLES = {
    ANALYSIS_FAILED: "A sample's analysis failed",
    REPORT_READY: "A report is ready for sign-off",
    NEW_ORDER: "A new test order was placed",
}
WHAT_TO_DO = {
    ANALYSIS_FAILED: "Please check the sample's analysis request and decide whether to ask for it again.",
    REPORT_READY: "Please review it and sign it off, or return it to the Interpreter.",
    NEW_ORDER: "Please check the order and get the sample ready for the laboratory.",
}

LIST_LIMIT_MAX = 200

_BACKGROUND = True


def mode(environ: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    raw = (env.get(SWITCH_ENV) or "").strip().lower()
    return raw if raw in MODES else ON


def enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True unless alerts are switched off. Never raises."""
    try:
        return mode(environ) != OFF
    except Exception:  # noqa: BLE001 -- a broken environment never stops the act an alert follows
        return True


def emails_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True only when alerts are `on` AND the deployment configured outgoing mail. Never raises."""
    try:
        return mode(environ) == ON and support_mail.enabled(environ)
    except Exception:  # noqa: BLE001
        return False


def _plain_address(address: Any) -> Optional[str]:
    text = address.strip() if isinstance(address, str) else ""
    if text and text.isascii() and text.count("@") == 1 and " " not in text and "\n" not in text and "\r" not in text:
        return text
    return None


def geper_failure_addresses(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    """GEPER's own addresses for a failed analysis: `CLINICAL_ANALYSIS_FAILURE_EMAIL`, one or more plain addresses separated by commas.
    Unset (the default) or nothing valid: none."""
    env = os.environ if environ is None else environ
    out: List[str] = []
    for part in (env.get(ANALYSIS_FAILURE_EMAIL_ENV) or "").split(","):
        plain = _plain_address(part)
        if plain and plain.lower() not in (o.lower() for o in out):
            out.append(plain)
    return out[:5]


def compose(kind: str, organisation_name: Any, environ: Optional[Mapping[str, str]] = None, *, for_geper: bool = False) -> Tuple[str, str]:
    """(subject, plain-text body). Only the kind, the hospital and the link to sign in."""
    title = TITLES[kind]
    hospital = support_mail._one_line(organisation_name) or "your hospital"
    if for_geper:
        lines = [
            f"{title} at {hospital}.",
            "",
            "The hospital's laboratory staff have been told. Open the analysis service's records for the run that failed.",
            "",
            "This email holds no patient details.",
        ]
        return support_mail._one_line(f"[GEPER] {title} at {hospital}", 250), "\n".join(lines) + "\n"
    base = support_mail.console_url(support_mail.STAFF_CONSOLE_URL_ENV, environ)
    lines = [
        f"{title} at {hospital}.",
        "",
        WHAT_TO_DO[kind],
        "",
        (f"Sign in to see it: {base}" if base else "Sign in to the staff console to see it."),
        "",
        "The details are only shown after you sign in. This email holds no patient details.",
    ]
    return support_mail._one_line(f"[GEPER] {title}", 250), "\n".join(lines) + "\n"


def _send_all(kind: str, messages: Sequence[Tuple[str, str, str]]) -> None:
    for to, subject, body in messages:
        try:
            support_mail._deliver(to, subject, body)
        except Exception:  # noqa: BLE001 -- best effort: the alert on the screen is the record, an email is a nudge
            _log.warning("staff alert email not sent (kind=%s)", kind)


def notify(
    kind: str, addresses: Sequence[Any], organisation_name: Any, *, geper: Sequence[Any] = (), background: Optional[bool] = None
) -> int:
    """Email this alert to `addresses` (and, for GEPER's own team, `geper`) AFTER the act committed. Returns how many were queued (0 when
    alerts are not `on` or mail is not configured). Never raises."""
    try:
        if kind not in KINDS or not emails_enabled():
            return 0
        messages: List[Tuple[str, str, str]] = []
        seen: List[str] = []
        subject, body = compose(kind, organisation_name)
        for a in addresses:
            plain = _plain_address(a)
            if plain and plain.lower() not in seen:
                seen.append(plain.lower())
                messages.append((plain, subject, body))
        g_subject, g_body = compose(kind, organisation_name, for_geper=True)
        for a in geper:
            plain = _plain_address(a)
            if plain and plain.lower() not in seen:
                seen.append(plain.lower())
                messages.append((plain, g_subject, g_body))
        if not messages:
            return 0
        if _BACKGROUND if background is None else background:
            threading.Thread(target=_send_all, args=(kind, messages), daemon=True).start()
        else:
            _send_all(kind, messages)
        return len(messages)
    except Exception:  # noqa: BLE001 -- an email must never turn a committed act into an error
        _log.warning("staff alert email not prepared (kind=%s)", kind)
        return 0
