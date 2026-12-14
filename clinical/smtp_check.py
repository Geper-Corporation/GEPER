"""
clinical/smtp_check.py
──────────────────────
A DRY check of the outgoing-mail account (clinical/smtp_settings.py) for a new deployment, with the same connection the service
itself makes for sign-in codes and support emails: SMTP on CLINICAL_SMTP_HOST:CLINICAL_SMTP_PORT, STARTTLS with certificate
verification, then LOGIN as CLINICAL_SMTP_USER.

    python -m clinical.smtp_check                         # connect, STARTTLS, log in, NOOP, QUIT: NO message is sent
    python -m clinical.smtp_check --send-to you@geper.in  # the same, then ONE plain test message to that one address

It prints the host, the port, the user and each step's result, and never the password. Run it inside the API container, where the
password file is mounted (docs/AWS_DEPLOYMENT.md, "Smoke test"):

    docker compose ... run --rm --no-deps --entrypoint docker-entrypoint.sh clinical-api python -m clinical.smtp_check

Exit codes: 0 every step passed; 1 a step failed (the step and the error class are printed); 2 mail is not configured (host, user or
password missing, or the password is `off`), so the service sends nothing.
"""

from __future__ import annotations

import argparse
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from typing import Callable, List, Mapping, Optional, TextIO

from clinical import secret_files, smtp_settings

SmtpFactory = Callable[[str, int, float], smtplib.SMTP]


def _default_factory(host: str, port: int, timeout: float) -> smtplib.SMTP:
    return smtplib.SMTP(host, port, timeout=timeout)


def _valid_address(value: str) -> bool:
    value = value.strip()
    return value.count("@") == 1 and "." in value.split("@", 1)[1] and not any(c.isspace() or c in "<>,;" for c in value)


def run(
    environ: Optional[Mapping[str, str]] = None,
    send_to: Optional[str] = None,
    factory: SmtpFactory = _default_factory,
    out: TextIO = sys.stdout,
) -> int:
    def say(line: str) -> None:
        out.write(line + "\n")

    host = smtp_settings.host(environ)
    user = smtp_settings.user(environ)
    try:
        password = smtp_settings.password(environ)
    except secret_files.SecretFileError as exc:
        say(f"FAIL  password: the password setting is broken ({type(exc).__name__})")
        return 1
    if not host or not user or password is None:
        missing: List[str] = [name for name, value in (("CLINICAL_SMTP_HOST", host), ("CLINICAL_SMTP_USER", user)) if not value]
        if password is None:
            missing.append("CLINICAL_SMTP_PASSWORD(_FILE) (unset or `off`)")
        say("OFF   mail is not configured, so the service sends no email: missing " + ", ".join(missing))
        return 2
    if send_to is not None and not _valid_address(send_to):
        say("FAIL  --send-to must be one email address")
        return 1
    try:
        port = smtp_settings.port(environ)
    except ValueError:
        say("FAIL  CLINICAL_SMTP_PORT is not a number")
        return 1
    env = os.environ if environ is None else environ
    sender = (env.get("CLINICAL_SMTP_FROM") or "").strip() or user
    say(f"INFO  server {host}:{port}, user {user}, sender {sender}")

    step = "connect"
    try:
        with factory(host, port, 15.0) as server:
            say("PASS  connect")
            step = "starttls"
            server.starttls(context=ssl.create_default_context())
            say("PASS  starttls (certificate verified)")
            step = "login"
            server.login(user, password)
            say("PASS  login")
            step = "noop"
            server.noop()
            say("PASS  noop")
            if send_to is None:
                say("INFO  dry run: no message was sent (add --send-to ADDRESS to send one test message)")
            else:
                step = "send"
                message = EmailMessage()
                message["From"] = sender
                message["To"] = send_to.strip()
                message["Subject"] = "GEPER mail check"
                message.set_content("This is a test message from a new GEPER deployment's mail check. It contains no patient data.\n")
                server.send_message(message)
                say(f"PASS  one test message sent to {send_to.strip()}")
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        say(f"FAIL  {step}: {type(exc).__name__}")
        return 1
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m clinical.smtp_check", description=__doc__.split("\n\n")[0])
    parser.add_argument("--send-to", default=None, help="send ONE test message to this address (default: send nothing)")
    args = parser.parse_args(argv)
    return run(send_to=args.send_to)


if __name__ == "__main__":
    sys.exit(main())
