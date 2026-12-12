# 53. Staff inbox for patient cancel requests

**Status:** engineering only. No legal, clinical or regulatory claim is made here.

## What was missing

Since PR #98 a patient can ask for a test order to be cancelled, and staff handle it as a Data Principal request. Nothing told staff
that a request was *waiting*: they had to list every request and look. The published response period (default 30 days, an engineering
default; the organisation sets its own) therefore depended on someone remembering to look.

## What this adds

`GET /review/data-principal-requests/inbox?kind=order_cancellation` (default kind is the cancel request; any request kind is accepted).

* Roles: the same as the existing request list: Legal and Privacy, Administrator, Auditor. Anyone else gets 403.
* Returns only **open** requests (submitted or acknowledged), most urgent first, with counts
  (`open`, `awaiting_acknowledgement`, `overdue`, `due_soon`) and, per item, `needs`:
  `unacknowledged`, `overdue`, `due_soon` (due within 3 days; a display flag only, not a statutory figure),
  `order_already_cancelled` (the order was cancelled by another route, so staff only need to resolve the request).
* Returns **no free text** from the patient; staff open the request for that.
* Reading it is audited (`data_principal_request_inbox_read`).
* **Pull-based.** It sends nothing, cancels nothing, resolves nothing. Cancelling still goes through the existing staff cancel route and
  closing through the existing request-event route.
* No migration; no new table.

## What is NOT done (needs a decision)

* **Push notification** (email, SMS, chat) to staff. That needs a delivery provider and a decision on what may be put in a message
  (a message that names a patient or test leaves the system). Nothing was invented; if wanted, the inbox is the feed for it.
* Who in the organisation is *assigned* to the inbox (a rota) is an organisational decision.
* A front-end for the inbox is not part of this backend change.

## Tests

`clinical/tests/test_cancel_request_inbox.py` (13): empty inbox; new request unacknowledged and no free text; acknowledged; closed requests
leave; due-soon/overdue and ordering; order cancelled elsewhere; nothing cancelled by reading; unknown kind 400; kinds kept apart;
other organisation never shown; role refusal; audit row; HTTP route incl. 400 and 401.
