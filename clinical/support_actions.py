"""
clinical/support_actions.py
───────────────────────────
SAFE FIXES BY GEPER SUPPORT, WITH THE HOSPITAL'S PERMISSION (migration 0053). The vocabulary, the settings and the one email this feature
adds of its own: the set-your-own-password link a staff member gets when GEPER support resets their sign-in.

WHAT SUPPORT MAY DO. Only while the hospital's Administrator has allowed support access on a ticket AND chose "read and fix" (the default is
read only), and only on that hospital:

  * `staff_unlocked`       unlock a staff account (the failed-attempt counter and the lock are cleared, nothing else);
  * `staff_sign_in_reset`  end every session of a staff member, clear the lock, and send a one-time link to THEIR OWN email address so they
                           set their own password. GEPER support never sees or sets a password and never sees the link. Not for an
                           Administrator's account, the Administrator who granted the access, a disabled or a system account;
  * `setting_changed`      change one of `SETTINGS`, the hospital's postal address. Nothing clinical, nothing about security.

Each action needs a fresh authenticator code from the operator (clinical/platform_access.py `_step_up`), is written to the hospital's audit
trail and to the ticket, and emails the Administrator who raised the ticket and GEPER support (clinical/support_mail.py `GEPER_ACTION`).

THE RESET LINK. `CLINICAL_STAFF_PASSWORD_RESET_URL` is the hospital staff portal's page that finishes a reset (it calls
`POST /auth/password-reset/complete` with the token). It must be a plain https:// address with no query or fragment; the token is put in the
FRAGMENT (`#token=...`) so it never reaches a server log or a Referer header. Unset, or mail not set up (clinical/smtp_settings.py), and a
reset is refused before anything changes (`support_reset_needs_mail`): the Administrator can still hand a reset over themselves. The link
lasts `RESET_LINK_HOURS` and works once. Sending runs after the change committed; a failed send is logged with the action id only, and
support can reset again (the earlier link is revoked).
"""

from __future__ import annotations

import logging
import os
import re
import threading
from email.message import EmailMessage
from typing import Any, Mapping, Optional

_log = logging.getLogger("clinical.support_actions")

UNLOCK = "staff_unlocked"
RESET_SIGN_IN = "staff_sign_in_reset"
SETTING_CHANGED = "setting_changed"
ACTIONS = (UNLOCK, RESET_SIGN_IN, SETTING_CHANGED)

#: the ONLY hospital settings support may change (the database holds the same list, migration 0053): the postal address
SETTINGS = ("address_line1", "address_line2", "city", "region", "postal_code", "country")

#: how long the set-your-own-password link lasts (the database sets the same expiry)
RESET_LINK_HOURS = 24

RESET_URL_ENV = "CLINICAL_STAFF_PASSWORD_RESET_URL"

NEEDS_MAIL = "support_reset_needs_mail"

ACTION_WORDS = {
    UNLOCK: "unlocked a staff account",
    RESET_SIGN_IN: "reset a staff member's sign-in (they were emailed a link to set their own password)",
    SETTING_CHANGED: "changed a hospital setting",
}

# Sends run on a background thread; tests set this False to send in line and see the result.
_BACKGROUND = True

_HTTPS = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$")


def reset_url(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The staff portal's reset page, or None when unset or not a plain https:// address with no query or fragment."""
    env = os.environ if environ is None else environ
    raw = (env.get(RESET_URL_ENV) or "").strip()
    if not raw or not _HTTPS.match(raw):
        return None
    return raw


def can_send_reset(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True when a reset link can reach the staff member: outgoing mail is set up AND the reset page is configured."""
    from clinical import support_mail

    return support_mail.enabled(environ) and reset_url(environ) is not None


def reset_link(token: str, environ: Optional[Mapping[str, str]] = None) -> str:
    base = reset_url(environ)
    if base is None:
        raise ValueError("the reset page is not configured")
    return f"{base}#token={token}"


def compose_reset(full_name: Optional[str], hospital: Optional[str], link: str) -> tuple[str, str]:
    """(subject, body) of the email to the staff member. It carries the link and nothing about any ticket."""
    name = re.sub(r"\s+", " ", str(full_name or "")).strip()[:200]
    org = re.sub(r"\s+", " ", str(hospital or "")).strip()[:200] or "your hospital"
    lines = [
        f"Hello{(' ' + name) if name else ''},",
        "",
        f"Your sign-in to the Bij staff console at {org} was reset at your hospital's request, and you were signed out everywhere.",
        "",
        "Set a new password with this link. It works once and expires in %d hours:" % RESET_LINK_HOURS,
        link,
        "",
        "Your authenticator app is unchanged: you will still need its code to sign in.",
        "If you did not ask for this, tell your hospital's Administrator.",
    ]
    return "Set a new password for the Bij staff console", "\n".join(lines) + "\n"


def _deliver(to: str, subject: str, body: str) -> None:
    import smtplib
    import ssl

    from clinical import smtp_settings, support_mail

    message = EmailMessage()
    message["From"] = support_mail.mail_from()
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    with smtplib.SMTP(smtp_settings.host(), smtp_settings.port(), timeout=15) as server:
        server.starttls(context=ssl.create_default_context())
        server.login(smtp_settings.user(), smtp_settings.require_password())
        server.send_message(message)


def _send(action_id: Any, to: str, subject: str, body: str) -> None:
    try:
        _deliver(to, subject, body)
    except Exception:  # noqa: BLE001 -- the reset happened; support can reset again for a new link
        _log.warning("support reset link not sent (action=%s)", action_id)


def send_reset_link(result: Mapping[str, Any], token: str, hospital: Optional[str], *, background: Optional[bool] = None) -> bool:
    """Email the link to the address the database answered (`sent_to`), AFTER the change committed. Never raises; True when queued."""
    try:
        to = str(result.get("sent_to") or "").strip()
        if not to or not to.isascii() or to.count("@") != 1 or "\n" in to or "\r" in to:
            return False
        subject, body = compose_reset(result.get("target_name"), hospital, reset_link(token))
        if _BACKGROUND if background is None else background:
            threading.Thread(target=_send, args=(result.get("action_id"), to, subject, body), daemon=True).start()
        else:
            _send(result.get("action_id"), to, subject, body)
        return True
    except Exception:  # noqa: BLE001
        _log.warning("support reset link not prepared (action=%s)", result.get("action_id"))
        return False
