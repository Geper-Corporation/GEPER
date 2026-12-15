"""
clinical/smtp_settings.py
─────────────────────────
THE OUTGOING-MAIL ACCOUNT, shared by the sign-in codes (clinical/sign_in_code.py) and the support-ticket emails (clinical/support_mail.py).

Settings: `CLINICAL_SMTP_HOST`, `CLINICAL_SMTP_PORT` (default 587, STARTTLS), `CLINICAL_SMTP_USER`, `CLINICAL_SMTP_FROM`, and the PASSWORD,
which is a secret and so is read the way the other secrets are (clinical/secret_files.py): `CLINICAL_SMTP_PASSWORD_FILE`, the file a secret
store or Compose mounts (`/run/secrets/clinical_smtp_password`), or, for a developer's machine only, `CLINICAL_SMTP_PASSWORD` in a `.env`
that git ignores. Never both. The password is never logged and never returned by any route.

OFF. Mail is off unless the host, the user and a password are all set. A password of `off` (any case) is also off: that is what
scripts/clinical-secrets.sh writes into the mounted file when it creates it, so a hospital on its own servers without a link to GEPER
holds no mail login at all, and GEPER's servers hold one only once someone puts the real one there.

WHO THE MAIL IS FROM. `sender()`: `CLINICAL_SMTP_FROM` when it is one plain address; else the login itself when that is an address (Zoho:
support@geper.in); else the support address (`CLINICAL_SUPPORT_EMAIL`, default support@geper.in). Never the login when it is not an address:
with Amazon SES the login is an IAM access key id (20 letters and digits), and a From header made of it is refused by SES.

AMAZON SES (docs/AWS_DEPLOYMENT.md, "Email through Amazon SES"): host `email-smtp.ap-south-1.amazonaws.com`, port 587 (STARTTLS, the
same connection as for any other server), the SES SMTP user name and password, From support@geper.in (geper.in verified in SES).

WHAT THE PASSWORD SHOULD BE. Not a person's mailbox password: an app password that can only send as support@geper.in, or the SMTP credentials of a
sending service (Amazon SES SMTP credentials, or Zoho ZeptoMail's SMTP key), which can be revoked on its own. Changed every few months (docs/CLINICAL_DEPLOYMENT.md,
"The support emails").
"""

from __future__ import annotations

import os
from typing import Mapping, Optional

from clinical import secret_files

PASSWORD_ENV = "CLINICAL_SMTP_PASSWORD"
OFF = "off"


def password(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The SMTP password, or None when none is set or it is `off`. Raises secret_files.SecretFileError for a broken file setting."""
    env = os.environ if environ is None else environ
    value = secret_files.read(PASSWORD_ENV, env)
    if value is None or value.strip().lower() == OFF:
        return None
    # Google and Zoho show an app password in groups of four; the spaces are not part of it.
    return value.replace(" ", "").strip() or None


def configured(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True only when the host, the user and a real password are all set. A broken password file counts as not configured."""
    env = os.environ if environ is None else environ
    if not all((env.get(f"CLINICAL_SMTP_{k}") or "").strip() for k in ("HOST", "USER")):
        return False
    try:
        return password(env) is not None
    except secret_files.SecretFileError:
        return False


def host(environ: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    return (env.get("CLINICAL_SMTP_HOST") or "").strip()


def port(environ: Optional[Mapping[str, str]] = None) -> int:
    env = os.environ if environ is None else environ
    return int((env.get("CLINICAL_SMTP_PORT") or "").strip() or 587)


def user(environ: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    return (env.get("CLINICAL_SMTP_USER") or "").strip()


def is_address(value: str) -> bool:
    """One plain email address: one @, a dot after it, no spaces and none of <>,; (so never a display name or a list)."""
    value = (value or "").strip()
    return (
        value.count("@") == 1
        and "." in value.split("@", 1)[1]
        and not value.startswith("@")
        and not any(c.isspace() or c in "<>,;\"'" for c in value)
    )


def sender(environ: Optional[Mapping[str, str]] = None) -> str:
    """The From address for mail that is not a support email: CLINICAL_SMTP_FROM, else the login if it is an address, else the support address."""
    env = os.environ if environ is None else environ
    configured_from = (env.get("CLINICAL_SMTP_FROM") or "").strip()
    if is_address(configured_from):
        return configured_from
    login = user(env)
    if is_address(login):
        return login
    from clinical import support_tickets  # here, not at the top: support_tickets must stay importable on its own

    return support_tickets.support_email(env)


def require_password(environ: Optional[Mapping[str, str]] = None) -> str:
    """The password for a send that `configured()` allowed. Raises RuntimeError (no content) if it vanished in between."""
    value = password(environ)
    if value is None:
        raise RuntimeError("the SMTP password is not set")
    return value
