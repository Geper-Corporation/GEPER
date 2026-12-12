# 25. Erasure versus medical-record retention (item 6)

**Engineering-prepared analysis for counsel. Not legal advice; no conclusion is final until Indian counsel signs.**

## 1. The conflict
A Data Principal may ask for erasure (Act s.12(3): erase unless retention is "necessary for the specified purpose or for compliance with
any law"). A clinical record has statutory and professional retention duties. The Act's own s.8(7): a fiduciary shall erase on withdrawal
of consent or when the purpose is no longer served, *unless retention is necessary for compliance with any law*.

## 2. What the primary text says (read)
* **s.8(7)** and **s.12(3)** as above: retention required by law is a ground for refusing erasure.
* **Rule 8(3)**: a fiduciary must retain personal data, associated traffic data and logs for **one year** for the Act's purposes, "unless
  otherwise required by law".
* **Rule 8 and the Third Schedule**: fixed retention windows for **e-commerce, online gaming and social media** classes (three years from
  last contact, with notice 48 h before erasure). **Clinical establishments and laboratories are not among those classes**, so the
  Third Schedule gives no clinical timing; any clinical period comes from other law.
* **Rule 12 / Fourth Schedule Part A item 1**: clinical establishments, mental-health establishments and healthcare professionals are
  exempt from the **child-consent provisions (s.9(1), (3))**, only to the extent needed to provide health services in the interest of the child.
  This is **not** an exemption from erasure.
* **Rule 16 / Second Schedule**: research, archiving and statistical use, if done to the standards in the Schedule, is exempted from parts of the Act.

## 3. What could not be read: `UNVERIFIED - COUNSEL`
The actual clinical retention duties (Indian Medical Council Professional Conduct Regulations 2002 reg. 1.3 (three years of indoor records,
reported by secondary sources), the Clinical Establishments Rules, NABL 112A / ISO 15189 record clauses, state rules, the 2023 NMC regulations,
lab-specific rules for genetic data, and limitation periods for medico-legal claims) were not read from primary sources here. **No retention
period is asserted in this document as law.**

## 4. What the code does today
* `clinical/retention.py` holds a per-organisation **floor** with default 5 years for adults and 10 for minors, bounded by a DAO minimum;
  the floor can only be raised, not lowered, below the DAO bound; unset values fail closed (`resolve_retention_floors`, ONB-53).
* Erasure requests are logged in the Data-Principal requests ledger; **no automatic erasure** runs. Hospitals remain the executors.
* The numbers 5 and 10 are engineering defaults and **not a legal finding**.

## 5. Proposed approach for counsel to approve (options)
| Option | Description | Risk |
|---|---|---|
| A. Record is retained; the principal is told why | Refuse erasure of the clinical record while the retention period runs; erase non-clinical data (marketing, optional research consent, portal profile) at once | Needs a published reason and the period; the cleanest reading of s.8(7) / s.12(3) |
| B. Restrict, then erase | Mark the record "restricted" (no operational use, access only for legal need) and erase when the period ends | Needs a "restricted" state the system does not have |
| C. Erase on request regardless | Honour every request | Likely breaches retention law; not recommended |

Engineering recommendation: **A, with B as the target state**. Required decisions: the retention period per record type and per state; who
decides a refusal; how a refusal is worded to the principal (template, doc 21); the audit trail kept after erasure of the non-clinical part.

## 6. Missing technical controls
Per-record-type retention (the floor is one number per org); a "restricted" state; erasure of the non-clinical set; automatic expiry; a
refusal record that names the legal ground; a one-year log/trace retention after erasure for Rule 8(3).
