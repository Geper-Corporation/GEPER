"""
clinical/patient_notices.py
───────────────────────────
"YOUR REPORT IS READY": an email to the patient when an Approver releases a report to the patient portal.

THE EMAIL SAYS ONLY THAT SOMETHING NEW IS WAITING, the hospital's name and where to sign in (`CLINICAL_PATIENT_PORTAL_URL`). Never the test,
the result, a gene, a name or an id: an inbox is not a place for health data, and the portal shows the report only after sign-in. It goes to
each of the patient's own portal sign-in addresses, after the release committed, on a background thread; a failure is logged with no
address and the release stands. It uses the support emails' outgoing mail settings (clinical/support_mail.py).

THE SWITCH. `CLINICAL_PATIENT_REPORT_EMAIL`: `on` (the default, where mail is configured) or `off`. Anything else is read as `on`.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from clinical import support_mail

SWITCH_ENV = "CLINICAL_PATIENT_REPORT_EMAIL"
PORTAL_URL_ENV = "CLINICAL_PATIENT_PORTAL_URL"
_BACKGROUND = True
_log = logging.getLogger(__name__)


def enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    try:
        env = os.environ if environ is None else environ
        return (env.get(SWITCH_ENV) or "").strip().lower() != "off" and support_mail.enabled(environ)
    except Exception:  # noqa: BLE001
        return False


def compose(organisation_name: Any, environ: Optional[Mapping[str, str]] = None) -> Tuple[str, str]:
    hospital = support_mail._one_line(organisation_name) or "your hospital"
    base = support_mail.console_url(PORTAL_URL_ENV, environ)
    lines = [
        "Hello,",
        "",
        f"{hospital} has added a new report to your MY GE FILE account.",
        "",
        (f"Sign in to see it: {base}" if base else "Sign in to MY GE FILE to see it."),
        "",
        "For your privacy, this email does not say anything about the report. If you have questions about it, please speak with your doctor.",
    ]
    return "A new report is ready in MY GE FILE", "\n".join(lines) + "\n"


def _plain(address: Any) -> Optional[str]:
    text = address.strip() if isinstance(address, str) else ""
    if text and text.isascii() and text.count("@") == 1 and not any(c in text for c in " \r\n,;<>"):
        return text
    return None


def _send_all(messages: Sequence[Tuple[str, str, str]]) -> None:
    for to, subject, body in messages:
        try:
            support_mail._deliver(to, subject, body)
        except Exception:  # noqa: BLE001 -- best effort: the portal is the record
            _log.warning("patient report notice not sent")


def notify_report_ready_for(dao: Any, session: Any, report_id: Any) -> int:
    """After a release has committed: look up where the notice goes (its own read, `patient_report_notice_targets`) and queue it. Kept out of the
    release handler so the handler stays one domain call; the lookup runs only when the notice is switched on. Never raises."""
    try:
        if not enabled():
            return 0
        targets = dao.patient_report_notice_targets(session, report_id)
        return notify_report_ready(targets["addresses"], targets["organisation_name"])
    except Exception:  # noqa: BLE001
        return 0


def notify_report_ready(addresses: Sequence[Any], organisation_name: Any, *, background: Optional[bool] = None) -> int:
    """Queue the notice to each usable address. Returns how many were queued (0 when off or mail is not configured). Never raises."""
    try:
        if not enabled():
            return 0
        subject, body = compose(organisation_name)
        seen: List[str] = []
        for a in addresses:
            plain = _plain(a)
            if plain and plain.lower() not in seen:
                seen.append(plain.lower())
        messages = [(a, subject, body) for a in seen]
        if not messages:
            return 0
        if _BACKGROUND if background is None else background:
            threading.Thread(target=_send_all, args=(messages,), daemon=True).start()
        else:
            _send_all(messages)
        return len(messages)
    except Exception:  # noqa: BLE001
        _log.warning("patient report notice not prepared")
        return 0
