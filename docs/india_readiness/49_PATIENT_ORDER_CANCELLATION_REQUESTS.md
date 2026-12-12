# 49. A patient asks for a test order to be cancelled (staff review first)

**What it is.** A patient can ask for one of their own orders to be cancelled. **Asking cancels nothing.** Staff review the request; if they agree they cancel the order through the existing staff route and then resolve the request; otherwise they reject it with a reason. This is the "staff review first" choice.

**Route.** `POST /portal/me/tests/{order_id}/cancellation-requests` with an optional `{"reason": "..."}`. The patient comes from the session, never from the request. Answers: 201 with the request (kind `order_cancellation`, its `order_id`, status `submitted`, due date); 409 if the order is already cancelled or a request for it is already open; 403 for a minor without a valid guardian authorisation; one identical 401 for an unknown, malformed or someone else's order. The patient sees the request, its replies and its `order_id` at `GET /portal/me/requests`.

**How it is stored.** It is one more kind of Data Principal request (migration 0027/0030), so it reuses the same record, the acknowledged / resolved / rejected history, the published response period and the audit trail. Migration 0039 adds the kind `order_cancellation` and a nullable `order_id` (foreign key to `orders`; only this kind names an order). No new table, no new grant. The generic request route cannot create this kind.

**Rule that protects the patient.** A request cannot be **resolved** until the order really is cancelled (a clear error tells staff to cancel first or reject with a reason), so a patient is never told it was done while the order goes ahead. **Reject** is always allowed.

**Staff.** `GET /review/data-principal-requests` now carries `order_id`; acknowledge, resolve and reject use the existing `/review/data-principal-requests/{id}/events`.

**Audit.** `portal_order_cancellation_requested` records the patient, the order id and the correlation id; the free-text reason is never copied into the audit log.

## Decisions left open (not made here)
* The response period for this kind defaults to **30 days**, an engineering default, not a statutory period. A cancel is time-sensitive (a sample may already be in the laboratory); the organisation should set its own period (`PUT /review/data-principal-request-periods`).
* Nothing notifies staff of a new request; they find it in the request list.
* This does not withdraw consent. Consent withdrawal remains the existing `consent_withdrawal` request, and staff withdrawal path (`POST /clinic/consents/{id}/withdrawal`), which the worker already honours.
* Not an approval to deploy: migration 0039 has been applied only to scratch databases.
