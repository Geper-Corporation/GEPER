# 38. `Idempotency-Key` for retried writes (BE-019)

**Status: engineering control, in draft review. Not a compliance statement.**

## What it does
A client that times out and retries a POST can create the thing twice. On the routes below, send `Idempotency-Key: <8-128 characters of letters, digits, . _ ~ ->`.

| Situation | Result |
|---|---|
| No header | unchanged behaviour |
| Same key, same request (same organisation, user, route, body) | the **first** result again (same status and body), header `Idempotent-Replay: true`; nothing is done twice |
| Same key, different request | `422 {"detail":"idempotency_key_reused"}`, nothing done |
| Same key while the first call is still running | `409 {"detail":"request_in_progress"}`, `Retry-After: 1` |
| Malformed key | `400 {"detail":"invalid_idempotency_key"}`, nothing done |
| First call refused or failed | the key is released, so a corrected retry runs; only 2xx results are remembered |

## Routes (so far)
`POST /review/breach-incidents`, `POST /review/breach-incidents/{id}/evidence`, `POST /review/breach-incidents/{id}/reports`. Their responses hold identifiers and hashes, no
clinical content. **Not** applied to routes whose responses carry patient data, because the response is stored: extending it there is a decision about what may be stored.
To add a route: take an `Idempotency-Key` header parameter and wrap the existing call in `idempotency.run(dao, session, route, key, body, lambda: ...)`.

## How
`clinical/idempotency.py` (not middleware: the application has none, by rule) and the table `idempotency_keys` (migration 0038, tenant-isolated, rollback included).
Only a SHA-256 of the key and of the request is stored. Rows expire after `CLINICAL_IDEMPOTENCY_TTL_SECONDS` (default 86400).

## Known limit
A crash after the work but before its result is recorded leaves an unfinished claim. A retry is told `409` until the claim is older than
`CLINICAL_IDEMPOTENCY_STALE_SECONDS` (default 300), then takes it over, so that one rare case can run twice. Closing it fully needs the claim and the work in one transaction, which these routes do not share.

## Operating note
Migration 0038 must be run by an operator; rollback `clinical/migrations_rollback/0038_idempotent_writes.rollback.sql` drops the table.
