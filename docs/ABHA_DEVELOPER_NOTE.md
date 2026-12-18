# ABHA: what was decided, and what it means for the code

**For the engineer working on patient identity.** The business case is in
[`ABDM_POSITION.md`](ABDM_POSITION.md); this note is only what that decision means at the keyboard.

## The decision, in one line

**ABHA is deliberately not built.** It is parked until a customer trigger, and the code today has no
ABHA in it anywhere. That is not an oversight and not a gap to fill when you have a quiet week.

## Why parking it is safe

ABDM is **voluntary** for a private provider, and a patient may refuse an ABHA — refusal must not
obstruct their treatment. So ABHA can never be the only way to identify a patient, which means it can
never be the thing the rest of the system is built on. It is an *extra* identifier, always optional.
A feature that is optional by law is a feature you can add later without unpicking anything.

## What was built instead, and why it already points the ABDM way

ABDM verifies a patient by **mobile OTP against the Aadhaar-linked number, or biometric. Never email.**
So the portal was built mobile-first:

- a patient can be enrolled, and can sign in, with a **mobile number and no e-mail address**
- their one-time codes go by **SMS**
- they can reset their own password by SMS

If ABHA is switched on later, that channel is already the right one. Had the portal been built on
e-mail OTP, the channel would have had to be built twice.

## What is actually true in the code right now

Three things worth knowing before you touch this:

1. **`external_identifiers` can already hold an ABHA with no migration.** The table is
   `(patient_id, org_id, id_type, id_value, created_at)` and `id_type` is plain `TEXT` with **no
   vocabulary CHECK**. Today the only value in use is `'MRN'`. Writing `'ABHA'` would simply work.
   The unique index is `(org_id, id_type, id_value)`, so one ABHA cannot be held by two patients in the
   same hospital — which is the rule you want.
2. **But the MRN paths are MRN-specific and will not pick an ABHA up.** `set_patient_mrn`
   (`clinical/clinic_endpoints.py`) and `find_patient_by_mrn_for_login`
   (`clinical/admin_endpoints.py`) are about MRN, and one query in `clinical/data_access.py` hardcodes
   `e.id_type = 'MRN'`. Storing an ABHA is free; *looking a patient up by one* is new work.
3. **The number is 14 digits.** Nothing validates that today, because nothing accepts it.

## When to start: the trigger, not the calendar

```
Has a customer actually required ABHA?
├─ A hospital is empanelled under AB-PMJAY, or a state mandate names them
│    └─ START. Their empanelment may well make it mandatory for them, and the
│       sources do not say where a software provider sits in that chain --
│       so this is also the moment to ask counsel, not to assume.
├─ A tender or an RFP asks for ABDM integration
│    └─ START. Scope it as its own project, with the official sandbox
│       documentation and Indian counsel. Not from this note.
├─ A hospital asks to record an ABHA, but only to keep it on file
│    └─ SMALL JOB, not the project. Write it to external_identifiers with
│       id_type 'ABHA'. No migration. Do NOT build ABDM integration for this.
└─ Nobody has asked; it just feels like it is missing
     └─ DO NOT START. This is the state we are deliberately in.
```

## When it is triggered, in order

1. **Read the current sources directly** — the HIP/HIU Guidelines, the Health Data Management Policy and
   the ABDM sandbox documentation. Not this note, and not the position doc: both quote secondary
   sources and say so.
2. **Get Indian counsel on the two open questions** in the position doc (whether the pipeline's external
   lookups to gnomAD, ClinGen and UniProt count as a cross-border transfer, and whether serving
   empanelled hospitals inherits their mandatory status). Both change the scope of the work.
3. **Treat ABDM certification as its own project.** It has a sandbox, a registry and milestones; it is
   not a sprint item.
4. **Only then** write code, starting with `external_identifiers` and a lookup path beside the MRN one.

## Two things not to do

- **Never make an ABHA required**, in a form, a database constraint or a validation rule. A patient may
  refuse one, and refusal must not obstruct their treatment. A `NOT NULL` here would be a legal problem,
  not a data-quality improvement.
- **Never let an ABHA become the only handle on a patient.** The hospital's own MRN and GEPER's internal
  id stay the identifiers the system runs on.

## Where the data must live

Storing health data in India stops being merely sensible and becomes **required** the moment ABDM is in
play. The service already refuses to start outside Mumbai or Hyderabad
(`clinical/data_residency.py`), so that part is a start-up condition rather than a line in a document —
but **the hosting itself is still to be done**, and that guard does not change it.
