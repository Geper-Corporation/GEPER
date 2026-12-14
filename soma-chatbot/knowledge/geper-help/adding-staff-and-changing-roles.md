---
title: Adding staff, changing roles and disabling accounts
status: approved
---

# Adding staff, changing roles and disabling accounts

## Inviting a new staff member

A hospital Administrator invites a person by their email address and chooses
their roles in the invitation. GEPER gives the Administrator a one-time
activation token. GEPER sends nothing: the Administrator hands the token to the
person by a route the hospital trusts. Anyone holding the token can activate the account,
so treat it like a password.

An invitation lasts 72 hours unless the Administrator chooses another length
(up to 336 hours). The person activates the account, chooses their own password
and sets up their authenticator app. The Administrator never sees the password.

The invitee cannot add roles: the roles are fixed by the invitation.

## Following up an invitation

The Administrator can see which invitations are still pending, resend one
(which makes a new token and stops the old one at once) or revoke it. The same
address cannot have two pending invitations, and an address that already has an
account cannot be invited again.

## The roles

- Orderer: registers patients, records consent, places orders.
- Lab technician: receives samples, records quality control and the run.
- Interpreter: interprets results and prepares reports.
- Approver: reviews and signs off reports prepared by someone else.
- Auditor: reads the audit trail.
- Administrator: runs staff accounts.
- Legal and Privacy: places and releases legal holds.

## Changing a role

An Administrator can add or remove a role at any time. Granting Approver needs
a written basis (who the person is and why they may approve) and the
Administrator's own current authenticator code. Granting or removing
Administrator also needs that code.

Some rules cannot be changed: an Administrator cannot grant themselves
Approver, and the person who prepared a report cannot approve it. The last
active Administrator cannot lose the role or be deactivated, so appoint a
second Administrator first.

## Disabling an account

An Administrator can deactivate a staff account. The person's open sessions end
at once and they can no longer sign in. Reactivating lets them sign in again.
Staff who leave should be deactivated the same day.

## When to raise a ticket

If an Administrator you do not recognise appears in the staff list, tell
GEPER at once. Raise a support ticket in the category "sign-in or access" for
that, or if a role change is refused and the reason is unclear. Name the staff email, never a
password, token or code.
