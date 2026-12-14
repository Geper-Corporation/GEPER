---
title: Letting GEPER support look at your settings
status: draft
---

# Letting GEPER support look at your settings

## What support access is

Sometimes GEPER support needs to see how a hospital's GEPER is set up to fix a
problem. A hospital Administrator can let GEPER support read the hospital's
settings, staff accounts and error log while support works on one ticket.

Support access never reaches patient records, reports or samples. It is read
only: GEPER support cannot change anything through it.

## Granting access

Only an Administrator can grant it, and only on a ticket that GEPER is still
working on (open, in progress, or waiting on the hospital). A ticket has at
most one grant at a time.

Access lasts 4 hours unless the Administrator chooses another length, in whole
hours from 1 to 24. GEPER refuses any grant longer than 24 hours. The ticket
shows who granted access, when, and when it ends.

## Ending access

Access ends by itself when its time runs out. An Administrator can also end it
at any time on the ticket. Closing the ticket ends it too. To give access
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
