---
title: Letting GEPER support look at your settings
status: approved
---

# Letting GEPER support look at your settings

## What support access is

Sometimes GEPER support needs to see how a hospital's GEPER is set up to fix a
problem. A hospital Administrator can let GEPER support read the hospital's
settings, staff accounts and error log while support works on one ticket.

Support access never reaches patient records, reports or samples.

The Administrator chooses one of two kinds:

- **Read only** (the usual choice): GEPER support can look but cannot change
  anything.
- **Read and make safe fixes**: GEPER support may also unlock a staff account,
  reset a staff member's sign-in (the person is emailed a link to choose their
  own password; nobody else sees it) and correct the hospital's postal address.
  Never an Administrator's account, the account of the Administrator who gave
  the access, or anything clinical. Each fix needs a fresh authenticator code
  from GEPER support, is listed on the ticket under "Fixes GEPER Labs support
  made", and the Administrator and GEPER support are emailed about it.

## Granting access

Only an Administrator can grant it, on the ticket's page under "Let GEPER Labs
support look", and only on a ticket that GEPER is still working on (open, in
progress, or waiting on the hospital). A ticket has at most one grant at a
time.

Access lasts 4 hours unless the Administrator chooses another length, in whole
hours from 1 to 24. GEPER refuses any grant longer than 24 hours. The ticket
shows who granted access, when, and when it ends.

## Ending access

Access ends by itself when its time runs out. An Administrator can also end it
at any time on the ticket with "End access now". Closing the ticket ends it too. To give access
again after it ends, grant it again on the ticket.

## Keeping a record

Granting and ending access are recorded, and every read GEPER support makes
under a grant is in the hospital's audit trail, which the hospital's Auditor
can read.

## Hospitals on their own servers

Support access works only when the hospital uses GEPER's shared servers. On a
hospital's own servers GEPER cannot reach the database at all, so GEPER refuses
the grant. Attach what GEPER support needs to the ticket instead (a screenshot
or a text file, checked first for patient details).

## When to raise a ticket

Support access is always tied to a ticket, so raise the ticket first (see the
note on raising a support ticket), then grant access on it if GEPER support
asks. If GEPER support says it cannot see something it needs, reply on the
ticket. Contact support@geper.in if you cannot raise a ticket.
