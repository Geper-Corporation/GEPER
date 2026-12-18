# A mobile number as a way into the patient portal, and a way to fix a wrong one

Design. 2026-12-18. Written against `origin/master` (2ba6ac8), not against the primary checkout, which is
638 commits behind and produced four withdrawn designs before this one.

## Intent, and why

A patient can only be enrolled in the portal with an e-mail address: `enrol_patient_login(session,
patient_id, email, password)` takes no phone, and `patient_logins.email` is `NOT NULL`. In India a mobile
number is what a patient has and an e-mail address often is not, so today such a patient cannot be enrolled
at all.

The machinery to serve them is already built and sitting behind that locked door:

* `clinical/sms_gateway.py` sends SMS; `normalise_phone`'s own worked example is `+91 98765 43210`
* `clinical/phone_verify.py` confirms a number with a code
* `sign_in_code.enabled()` is `mail_enabled() or sms_gateway.enabled()` — codes already go either way
* `set_own_patient_phone` lets a patient add and verify a number **after** signing in

So the SMS path exists and is unreachable for anyone who cannot get in first. A patient with no e-mail
cannot be enrolled, so cannot sign in, so cannot add the phone that would have let them sign in.

Second, smaller problem in the same pathway: **a wrong e-mail cannot be corrected.** Nothing updates
`patient_logins.email`, nothing deletes the row, and no endpoint corrects it. A typo at enrolment locks that
patient out permanently.

## Goals

* A member of staff can enrol a patient with a mobile number, an e-mail address, or both — at least one.
* A patient enrolled with a mobile number signs in and receives codes by SMS.
* A wrong e-mail address or mobile number can be corrected by staff, with the correction audited.
* A stored phone number stays a *verified* phone number, which is the invariant the schema already holds.

## Non-goals

* ABHA, and any call to an ABDM API. ABDM verification needs sandbox credentials, facility registration and
  certification that do not exist. See `docs/ABDM_POSITION.md`. This design makes the pathway able to carry
  Indian patients; it does not claim ABDM compliance.
* Changing the password model. An administrator still sets a hand-over password and AUTH-14 still forces the
  patient to replace it.
* Changing the second step. Patient sign-in already issues a one-time code (`_challenge_if_code_needed` →
  202 `code_required`); this design only widens where that code can be sent.
* Self-registration. Staff enrolment remains the only path, as the code says in so many words.

## Anti-goals — this has failed if

* Two patients in one hospital cannot both be enrolled by phone alone. See the trap below; this is the thing
  most likely to be got wrong.
* An unverified phone number is stored, or one patient's number is attached to another's login.
* A correction becomes a way to move a login to a stranger's phone or mailbox without proof.
* A patient who has only an e-mail address is affected at all.

## The trap this design exists to avoid

`patient_logins_org_email_unique` is `UNIQUE NULLS NOT DISTINCT (org_id, email, guardian_id)`, re-stated that
way by migration 0060 so one address can hold both its own login and a guardian login.

`NULLS NOT DISTINCT` means two NULLs **collide**. Make `email` nullable and nothing else, and the first
phone-only patient enrols while the second fails on a unique violation, because both rows carry
`email = NULL, guardian_id = NULL`. One hospital would be allowed exactly one phone-only patient.

So the constraint has to change with the column, and that is the heart of this work.

## Constraints

* A migration is required. `email` is `NOT NULL`, and the uniqueness rule above must change with it. This is
  the first design in this series that cannot avoid one.
* `patient_logins_phone_verified_together` is `CHECK ((phone IS NULL) = (phone_verified_at IS NULL))`: the
  schema refuses to hold an unverified number, and this design keeps that rather than relaxing it.
* `patient_logins_one_per_patient` is `UNIQUE NULLS NOT DISTINCT (org_id, patient_id, guardian_id)`: one own
  login per patient. A correction therefore **updates the existing row**; it cannot revoke and re-enrol,
  which is what an earlier withdrawn note wrongly suggested.
* `patient_logins` is updatable by nobody per 0060's grants (`clinical_web` has no UPDATE on `guardian_id`);
  the correction path must run as whichever role the existing password and phone writers use.
* Organisation scope from the session on every statement.

## Approaches considered

1. **Let staff store an unverified phone and confirm it later.** Rejected: it breaks
   `patient_logins_phone_verified_together`, and a number nobody proved is a number that may belong to
   someone else — the reports are genomic.
2. **Verify the number at the desk (chosen).** The patient is standing there at enrolment, so a code is sent
   and read back before the login exists. The stored number is verified by construction and the schema's
   invariant survives untouched.
3. **Keep e-mail mandatory and give the hospital a shared placeholder address.** Rejected: a fake mailbox on
   a credential is how a password reset reaches the wrong person, and `sign_in_code.made_up_address` exists
   precisely because someone already thought about invented addresses.

## The design

### Enrolment

`enrol_patient_login` takes `email: Optional[str]` and `phone: Optional[str]`, and refuses when both are
absent. When a phone is given it is normalised with `sms_gateway.normalise_phone` (E.164, so `+91…`) and
confirmed through `phone_verify` before the row is written, with `phone_verified_at` set from that
confirmation. When only an e-mail is given, nothing about today's behaviour changes.

### The migration

* `ALTER TABLE patient_logins ALTER COLUMN email DROP NOT NULL`
* Replace `patient_logins_org_email_unique` with a **partial** unique index on
  `(org_id, email, guardian_id) WHERE email IS NOT NULL`, keeping `NULLS NOT DISTINCT` for `guardian_id` so
  0060's guardian rule is preserved exactly.
* Add the same shape for the number: a partial unique index on `(org_id, phone, guardian_id)
  WHERE phone IS NOT NULL`. A mobile number identifies one login in a hospital, as an address does.
* `ADD CONSTRAINT patient_logins_has_a_contact CHECK (email IS NOT NULL OR phone IS NOT NULL)`
* Leave `patient_logins_phone_verified_together` and `patient_logins_one_per_patient` alone.

### Signing in

`patient_login_resolving` accepts an identifier that is either an address or a number: a value
`normalise_phone` accepts is looked up against `phone`, anything else against `email`. The password proof and
the organisation-choice answer (409 `organisation_choice_required`) are unchanged, and so is the one-time
code — it goes to the phone when that is what the login has, to the address when that is what it has, and
when it has both the patient chooses, defaulting to the one they were enrolled with.

### Correcting a wrong address or number

A staff method that **updates** the existing row — the one-login-per-patient constraint leaves no
alternative — changing the e-mail, the phone, or both, each going through the same validation and, for a
phone, the same `phone_verify` confirmation as enrolment. It refuses a value another login in the hospital
holds, with `PatientLoginEmailInUseError` for an address and its counterpart for a number. Every session of
that patient ends, as the password reset already does. Audited as `patient_login_contact_corrected`,
recording which fields changed and never the values.

This is a staff action rather than a patient one because the patient who needs it is the patient who cannot
sign in.

## A documentation defect found on the way

`PatientLoginRequest`'s docstring still says "No second factor, and its absence is declared rather than
forgotten… this wave does not make it." The handler twenty lines below calls `_challenge_if_code_needed` and
answers 202 `code_required`. Patients do get a second step; the docstring describes a system that no longer
exists and should be corrected with this work, because it is the first thing a reader of this file believes.

## Left to the builder

* Whether the channel choice when a login has both contacts is a field on the login or a parameter at
  sign-in. Suggest a parameter: it needs no migration and no stored preference to go stale.
* Whether the correction requires a fresh authenticator code from the staff member, as `set_org_contact`
  requires for an organisation's phone and general e-mail. Suggest yes, by that precedent.
* The exact audit action names, following whatever `set_own_patient_phone` and the password writers use.
