---
title: Administration activity and the audit trail
status: approved
---

# Administration activity and the audit trail

## The administration activity view

A hospital Administrator can read an activity view of administration events
in their own hospital. It lists:

- invitations sent, accepted, revoked or resent;
- accounts created, activated, deactivated or reactivated;
- roles assigned or removed;
- unlocks, password resets and authenticator recoveries;
- changes to the hospital's profile;
- any suspension or reactivation of the hospital by GEPER.

Each entry shows who did it (a staff id, or GEPER's platform), when, and which
item it concerned. It never shows an email address, a name, a password, a token
or a code. The view can be filtered by kind of event.

## Confirmations with your authenticator code

Sensitive acts need the Administrator's own current authenticator code each
time, for example granting Approver or Administrator, removing Administrator,
issuing a password reset, and changing the hospital's phone or general email.
The activity view records each time a code was accepted for such an act, and
each time one was refused and why, but never the code itself.

## The full audit trail

The full audit trail, including clinical events, is read only by the Auditor
role. An Administrator cannot read it. If the hospital needs someone to check
it, appoint an Auditor (see the note on adding staff and changing roles). Reads
that GEPER support makes under a support access grant are in this audit trail
too.

## What you can do yourself

Use the activity view to check who changed a role, who unlocked an account or
whether an invitation was accepted. Ask the hospital's Auditor for anything
outside administration.

## When to raise a ticket

If the activity view shows something nobody at the hospital did, such as an
Administrator you do not recognise, contact GEPER at once: raise a support
ticket in the category "sign-in or access", or email support@geper.in if you
cannot. Describe the event and its time, never a password or code.
