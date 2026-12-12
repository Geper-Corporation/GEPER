# Organisation country / timezone verification (DOB "today" for Indian organisations)

Status: **Behaviour verified on test data only. Production data NOT verified: none was available to engineering.**

## Behaviour (as implemented)

`CLINICAL_DOB_USE_ORG_TIMEZONE` is on by default (only `0/false/no/off/disable/disabled` turn it off).
The date used to reject a future date of birth is:

* the organisation's configured IANA timezone, if set and valid;
* else `Asia/Kolkata`, only if `organisations.country = 'IN'`;
* else UTC (including every organisation with no country).

If the `timezone` or `country` column is missing (older schema), UTC is used.

## Important data fact

`organisations.country` is a nullable `CHAR(2)`. It is empty for existing organisations unless an operator set it
through the profile patch. Migration 0037 adds `organisations.timezone` and does **not** touch `country`.
So an existing Indian organisation that never had `country` set behaves as UTC until an operator acts.

## Read-only verification query (run by the DBA against production)

```sql
-- Read-only. No writes.
SELECT
  count(*)                                                        AS organisations,
  count(*) FILTER (WHERE country = 'IN')                          AS indian,
  count(*) FILTER (WHERE country = 'IN' AND timezone IS NULL)     AS indian_default_kolkata,
  count(*) FILTER (WHERE country = 'IN' AND timezone IS NOT NULL) AS indian_configured,
  count(*) FILTER (WHERE country IS NULL)                         AS country_unset_utc,
  count(*) FILTER (WHERE country IS NOT NULL AND country <> 'IN') AS other_country_utc,
  count(*) FILTER (WHERE timezone IS NOT NULL
        AND timezone NOT IN (SELECT name FROM pg_timezone_names)) AS invalid_timezone
FROM organisations;

-- Detail for review:
SELECT id, name, country, timezone
FROM organisations
ORDER BY country NULLS FIRST, name;
```

## How to read the result

| Column | Expected | Action if not |
|--------|----------|---------------|
| `invalid_timezone` | 0 | Operator corrects through `platform_set_organisation_timezone`. |
| `country_unset_utc` | Only organisations that really are non-Indian or intentionally UTC | For each Indian organisation listed here, an operator sets country (profile patch) and, if different from Kolkata, a timezone. |
| `indian_default_kolkata` | Acceptable for IST organisations | None. |

Operator-only function: `platform_set_organisation_timezone`. Setting country uses the existing profile patch.
No migration or bulk update has been written, deliberately: which organisations are Indian is a business fact
engineering cannot infer.

## Result on the data available

Local test database only (not production): 2 organisations, both with null country and null timezone, 0 invalid
timezones, 0 Indian organisations. Both resolve to UTC. This proves the query runs, not that production is correct.

## Automated evidence

62 tests passed (timezone plus bounds): Indian with configured zone; Indian without zone (Kolkata); non-Indian
and unconfigured (UTC); switch off; old-schema fallback.

## Pending

* DBA to run the query on production and report counts.
* Operator to set country/timezone for Indian organisations found.
