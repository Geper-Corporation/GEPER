---
title: Resetting a staff password and unlocking an account
status: approved
---

# Resetting a staff password and unlocking an account

## Unlocking a locked account

Five wrong sign-in attempts lock a staff account for 30 minutes. A hospital
Administrator can unlock it at once in GEPER; no authenticator code is needed
for this. The unlock is recorded in the hospital's administration activity.

## Resetting a forgotten password

An Administrator issues a password-reset token for that person, confirming it
with the Administrator's own current authenticator code. GEPER shows the
one-time token once, together with a link that carries it, and the
Administrator hands either to the person by a route the hospital trusts.

The person opens the link on a hospital computer, or chooses "Have an
activation token?" on the sign-in page and pastes the token, and chooses a new
password. All of their sessions end,
their authenticator app stays as it was, and they sign in again with the new
password. The Administrator never learns the password.

If the token is lost or has run out, the Administrator can send it again. That
also needs a fresh authenticator code, and the old token stops working at once.

A reset cannot be issued for a deactivated account, or by an Administrator for
their own account. Another Administrator does that.

## When GEPER support resets a sign-in

If an Administrator has given GEPER support "read and make safe fixes" access
on a ticket, GEPER support can reset a staff member's sign-in (never an
Administrator's). GEPER then emails that person a link, which works once and
for 24 hours, to choose their own password. GEPER support never sees the
password or the link. The person's authenticator app stays as it was.

## About the authenticator code

The code is the six digits the Administrator's app shows now. Each code works
once. If GEPER refuses it, wait for the next code (they change every 30
seconds) and try again. A backup code is not accepted for these steps.

## A lost authenticator app

Two different Administrators are needed: one asks for the recovery and the
other approves it, each after checking the person's identity in person and
each with their own fresh code. The person then sets up a new authenticator.
An Administrator cannot recover their own authenticator, so every hospital
should keep a second Administrator.

## When to raise a ticket

If the hospital's only Administrator has lost their authenticator, GEPER has
no way to recover it in the software yet: contact GEPER support at
support@geper.in. Raise a support ticket in the category "sign-in or access"
if an unlock or reset is
refused and the reason is unclear. Name the staff email. Never put a password,
token or authenticator code in a ticket.
