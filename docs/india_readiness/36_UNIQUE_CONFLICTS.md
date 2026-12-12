# 36. Unique-index conflicts are conflicts, never 500s (BE-021)

**Status: engineering only.** No legal or clinical claim.

## The problem

Two requests that create the same thing at the same moment both pass the application's own "does it exist?" check. The database lets one through and refuses the other (SQLSTATE 23505). Most routes map that to a precise 409 or 400 (guardian, breach, legal hold, call-set events and others). One that did not answered `500 Internal Server Error`.

## What changed

- `clinical/conflict_handler.py` plus one exception handler on each app (tenant and operator): any `UniqueViolation` that reaches the HTTP layer is answered `409 {"detail": "conflict"}`. The body is one fixed string: no constraint, table, column or value. The constraint name and SQLSTATE are logged at WARNING on `clinical.conflict` for the operator (no values, no SQL). The operator app adds `Cache-Control: no-store`.
- It is an exception handler, not middleware (the suite pins that the app has none). Routes with their own handlers keep their precise answers; this only catches what they miss. Other database errors (connection, check, foreign key, serialisation) are deliberately **not** touched and stay the generic 500.
- The transaction has already been rolled back when the exception arrives, so no partial write remains; `@auditable` still records its `error` row first.

## The census

`clinical/tests/test_be021_unique_conflicts.py` derives every unique index and constraint from the catalogue. A key that contains a smaller plain unique key (for example `(org_id, id)` beside the generated `id`) can only conflict when the smaller one does and is classed as a key-target. The other 46 are business rules two requests can race for, and are named in `BUSINESS_UNIQUE`; a new unique index fails the test until someone decides in review that it is covered. A negative control proves that.

## Existing tests changed (disclosed)

- `test_rem_api_error_handling`: the raced retraction on an unmapped unique index used to be pinned as the 500. It is now the 409 conflict; the single row, the error audit row and the no-leak checks are unchanged.
- `test_onb_http_structural`: the "nothing maps it" test injected a `UniqueViolation` to prove a fixed 500 body. It now injects another database error for the 500 case, and a twin test pins the 409 for a unique violation, with the same no-leak assertions.

## Limits

A 409 says "someone else got there first"; it does not say whether retrying is safe for that route. Routes that need a specific message should keep their own handler (the log line names any path that falls through to this one). The census does not drive each of the 46 indexes over HTTP; it proves the net, the classification and the exception class a real race produces.
