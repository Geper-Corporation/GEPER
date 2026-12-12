# OPEN PRODUCT ISSUE — date-of-birth "not in the future" check uses UTC (India boundary)

**Status: IMPLEMENTED AND ON BY DEFAULT (uncommitted, awaiting review; migration 0037).** The regression suite passed and the owner instructed enabling it for Indian organisations. Organisations that are neither Indian nor configured stay on UTC; `CLINICAL_DOB_USE_ORG_TIMEZONE=off` returns the whole deployment to pure UTC.

## Implementation (uncommitted, awaiting review)

The approved direction is option (a), an organisation timezone, with Indian hospitals defaulting to `Asia/Kolkata`, with **UTC retained as the fallback** for every organisation that is neither Indian nor configured:

- `organisations.timezone` (nullable IANA name; migration 0037). Set only by the **platform operator** (`platform_set_organisation_timezone`, audited as `organisation_timezone_set`), because a hospital administrator must not be able to move its own clinical-date boundary. The name is checked in Python (tz database), in the operator function (the server's zone list) and by a shape CHECK.
- `CLINICAL_DOB_USE_ORG_TIMEZONE` (default **on**; `0/false/no/off/disable/disabled` turn it off, unset/blank/unrecognised keep it on). Off: `create_patient` judges "today" on the UTC clock exactly as before. On (the default): "today" is the local date in the organisation's effective zone — its configured `timezone`; else `Asia/Kolkata` when the organisation's `country` is `IN`; else UTC. A zone that cannot be loaded fails to UTC, never to the India default.
- A zone behind UTC (for example New York) makes the check stricter, never looser; the day after local today is still refused; the 150-year bound and the ISO-8601 parse are unchanged.
- Tests: `clinical/tests/test_india_dob_organisation_timezone.py` (both switch states, validation, who may set it, audit, tenant boundary, rollback guard); the pinned UTC boundary in `test_qa_bug_001_date_of_birth_bounds.py` is unchanged and still passes.
- **Still needs a decision/action:** (1) confirm the platform operator owns the setting (or allow the hospital Administrator, which needs a change to the profile allow-list and a step-up decision); (2) existing organisations have no `country` or `timezone` today, so they stay on UTC until the operator sets a country (`IN`) or a zone: the India default applies only to organisations whose `country` is `IN` (data action for the operator, not code); (3) the switch is a deployment-wide kill switch, there is no per-organisation opt-out.

The text below is the original issue, kept for the record.

## Behaviour today

`DataAccess.create_patient` refuses a date of birth later than *today on the UTC clock* (no tolerance; QA-BUG-001's approved rule is
"reject `dob > today`"). The service has no organisation timezone setting.

## Limitation

India is UTC+5:30. Between 00:00 and 05:30 IST a baby born "today" in India has a local date that is one day ahead of the UTC date, so
registering that birth with its correct local DOB returns **HTTP 400 "Date of birth cannot be in the future"** until UTC reaches that date
(up to 5.5 hours). The same applies to any deployment east of UTC. Staff would have to wait, or enter the previous day, which records a wrong DOB.
This is pinned by `clinical/tests/test_qa_bug_001_date_of_birth_bounds.py::…KNOWN_BOUNDARY…` so any change to it is deliberate.

## Why it is not fixed here

Any fix is a product decision, not a bug fix: (a) a per-organisation timezone setting (schema and settings change, possibly migration);
(b) a fixed tolerance (rejected earlier: no clinical justification); (c) accept the limitation and document a workflow. Option (b) was tried
in an earlier draft of this change and removed on review.

## Decision needed

Which option, and who owns the organisation timezone. Until then the strict UTC rule stays; it is safe (it can only refuse, never accept a
future date) but can wrongly refuse a same-day Indian birth in the first 5.5 hours of the local day.
