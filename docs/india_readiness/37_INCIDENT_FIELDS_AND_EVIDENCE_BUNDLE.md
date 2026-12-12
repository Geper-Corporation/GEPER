# 37. Structured incident fields, due-soon read, evidence bundle (BE-011)

**Status: engineering control, in draft review. Not a statement of CERT-In or DPDP compliance, and not legal advice.**
What an incident must contain, which categories apply and what a regulator accepts are for counsel to decide.

## What was added
| Part | What it does | What it does not do |
|---|---|---|
| Migration 0033 (additive) | Four optional columns on `breach_incidents`: `incident_category`, `affected_systems`, `detected_at`, `reporter_user_id`. The table stays INSERT-only. | Does not change existing rows or any grant. |
| `declare_breach_incident` | Takes the four fields (all optional; old callers unchanged). Category must be in the list below; systems at most 50 names; reporter must be a user of the same organisation (and may differ from the declarer); detection time must be timezone-aware and not in the future. | Does not decide that an event is reportable. |
| `GET /review/breach-incidents/due-soon` | Lists obligations that are overdue or fall due inside a warning window: `within_hours` query parameter, else `CLINICAL_BREACH_WARN_HOURS`, else 2 (maximum 168). Open until the report is recorded as submitted. Only fixed-time obligations that are in force are listed. | **Sends nothing.** It is a read: a person, or a scheduler an operator sets up, has to call it. |
| `GET /review/breach-incidents/{id}/evidence-bundle` | One JSON document: incident and fields, obligations, every report with content and events, evidence (hashes and locations), counts of affected and notified people. Includes `sha256` of the canonical JSON of `bundle`. | **Unsigned** (`"signed": false`): no signing key exists here. The digest shows a copy is unchanged, not who made it. Holds counts of people, never an identifier of one. |

## The category list is a placeholder
`BREACH_INCIDENT_CATEGORIES_UNCONFIRMED` in `clinical/data_access.py` is **not** the CERT-In list and is **not confirmed by counsel**. It exists so an
incident can be filed under a stable label. A test pins its exact content; the bundle states that it is unconfirmed. When counsel confirms or replaces it,
edit the constant and that test together. The database deliberately does not constrain the value to the list, so no migration is needed for that change.

## Not done (open)
- **Signing the bundle.** Needs an owner-approved signing key and custody decision (it could reuse the KMS interface from BE-002 once a key policy exists).
- **180-day log-retention check.** No log-retention setting exists in the code to check against; the retention period and where logs live are decisions for the owner and counsel.
- **Automatic delivery of the warning** (e-mail, pager). Out of scope by rule: the system transmits nothing.
- **An approved category list** and the exact fields a CERT-In report must carry (counsel).

## Operating note
Migration 0033 must be run by an operator. Rollback: `clinical/migrations_rollback/0033_breach_incident_fields.rollback.sql` (drops the four columns; export them first).
