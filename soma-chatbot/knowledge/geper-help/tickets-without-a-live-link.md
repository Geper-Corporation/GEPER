---
title: Support tickets from a hospital's own servers
status: approved
---

# Support tickets from a hospital's own servers

## Why tickets work differently here

When GEPER runs on a hospital's own servers with no link to GEPER, GEPER
support cannot see the hospital's tickets directly. The ticket travels as a
signed file instead. Tickets are still raised and kept on the hospital's own
GEPER, and no ticket emails are sent from the hospital's servers.

## Sending a ticket to GEPER

1. Raise the ticket in GEPER as usual (see the note on raising a support
   ticket).
2. Use Export for GEPER on the ticket. This downloads a signed file holding the
   ticket and the hospital's replies.
3. Email that file to support@geper.in.

The file never includes the attachment. If GEPER support asks for it, email it
separately, checked first for patient details. The file holds only what the
Administrator typed into the ticket, so the usual rule applies: no patient
names, MRNs or report contents.

## Getting GEPER's answer

GEPER support answers in its console, then emails the hospital a signed reply
file. The Administrator imports that file into GEPER, and the reply appears on
the ticket. To send a later reply of your own, export the ticket again and
email the new file.

## With an approved link

Some hospitals approve one outbound connection to GEPER support. There, Sync
with GEPER sends every ticket that is not closed and fetches GEPER's latest
replies, so no files need to be emailed. If GEPER cannot be reached over the
link, export the ticket and email it instead.

## Messages you may see when importing

- The signature does not match: the file was changed after it was made, or it
  was made for another hospital.
- The file belongs to another hospital or another ticket.
- This is a ticket file for GEPER, not a reply file from GEPER.
- Not a GEPER support file, or it is damaged or too large.
- The signing key is not set up on this installation: whoever installed GEPER
  at the hospital needs to set up the hospital's key.

Never edit a file by hand: any change breaks its signature.

## When to contact GEPER

If an import keeps being refused, email support@geper.in, say which message
appeared, and ask GEPER to send the reply file again. On a hospital's own
servers GEPER support cannot read the hospital's settings, so send what they ask
for by email, checked first for patient details.
