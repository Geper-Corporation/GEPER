# 26. Minor and guardian consent workflows: verification (item 7)

**Result: the workflow does not exist in the code. This is a verified gap, not a pass.**

## 1. The legal requirement (read)
* Act s.9(1): verifiable consent of the parent or lawful guardian before processing a child's data. A *child* is under 18 (s.2(f)).
* **Rule 10**: the fiduciary must adopt measures to verify that the person is an identifiable adult, and is the parent or lawful guardian,
  using reliable details already held or a verified identifier (e.g. a virtual token mapped to the adult's identity, DigiLocker-type).
* **Rule 11**: the same for a person with a disability who has a lawful guardian appointed under law.
* **Rule 12 / Fourth Schedule Part A item 1**: clinical establishments, mental-health establishments and healthcare professionals are
  exempt from the parental-consent and tracking provisions only "to the extent necessary for the provision of health services to the child".
  Counsel must decide whether a *genomic interpretation platform* is inside "provision of health services" (probably only through a
  clinical establishment's own act) and what a lab that is not a clinical establishment may rely on.
* All of these commence **13 May 2027** (doc 20).

## 2. What was checked in the code
| Question | Finding |
|---|---|
| Does the data model know a patient is a minor? | `patients.dob NOT NULL` exists; age can be derived. No stored "minor" flag and no age gate on consent. |
| Is the consenting person recorded? | **No.** `consents` (schema.sql:511) has no consenting-person, relationship or evidence field; it records that a consent exists, not who gave it. |
| Can a guardian log in for a child? | There is **one login per patient**; the code note (data_access.py ~10899) records that a guardian flow does not exist. |
| Is the guardian's identity or relationship verified? | **No** mechanism (Rule 10 verification). |
| Is a person with a disability handled? | No (Rule 11). |
| Does the minor retention floor differ? | Yes: 10 years vs 5 (an engineering default, doc 25). |
| What happens at 18? | Nothing: consent given by a guardian is not re-collected. |

## 3. Proposed design (not implemented; needs a migration)
Add to consent: `given_by_kind` (self / parent / guardian / lawful-guardian-disability), `given_by_name`, `relationship`, `verification_method`
and `verification_ref` (a reference, never the identity document), `verified_at`, `verified_by`; derive `is_minor` at consent time and refuse
a minor's consent without a verified guardian; add a guardian login or a staff-recorded consent path; re-consent on reaching 18. A
migration touches the pinned counts (table columns, tenant matrix, census guards), so it was **not** started; it needs founder decision L-4
and counsel's answer on what verification is sufficient and which Fourth Schedule limb applies.

## 4. Interim control for pilots
Clinics record the guardian's consent in their own signed paper or electronic form and attach it to the record; GEPER does not claim to
verify it. A pilot with minors should not start before counsel signs the wording (doc 21 template M).


> **Update (migration 0029, doc 29):** the gap verified above is now implemented as configurable, fail-closed guardian-consent records and gates. No verification method is chosen or endorsed by the code; the organisation and counsel set it.
