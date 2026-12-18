# Mobile-first patient login Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a patient who has a mobile number and no e-mail address be enrolled in the portal and sign in,
and let staff correct a contact that was typed wrongly.

**Architecture:** One migration widens `patient_logins` and replaces the uniqueness rule that would
otherwise allow only one phone-only patient per hospital. `DataAccess` gains the behaviour; the endpoints
translate. The existing `sms_gateway`, `phone_verify` and `sign_in_code` modules are used as they are and
not modified.

**Tech Stack:** Python, FastAPI, psycopg against PostgreSQL. pytest against a live database. Migrations live
in `clinical/migrations/` with a matching file in `clinical/migrations_rollback/`.

**Spec:** `docs/superpowers/specs/2026-12-18-mobile-first-patient-login-design.md`

## Global Constraints

* Written against `origin/master`. Never verify anything against `C:\Users\kisla\GEPER`, which is 638
  commits behind and has produced four withdrawn designs.
* Migration `0061_patient_login_mobile_first.sql`, with
  `clinical/migrations_rollback/0061_patient_login_mobile_first.rollback.sql`. Follow 0059 and 0060's house
  style: an explanatory header, and `MIGRATION-ASSERT:` lines for the privileges and shapes it relies on.
* `patient_logins_phone_verified_together` — `CHECK ((phone IS NULL) = (phone_verified_at IS NULL))` — is
  **kept**. No unverified number is ever stored.
* `patient_logins_one_per_patient` — `UNIQUE NULLS NOT DISTINCT (org_id, patient_id, guardian_id)` — is
  **kept**. A correction updates the existing row; it never inserts a second.
* Migration 0060's guardian rule survives: every replacement index keeps `guardian_id` in the key with
  `NULLS NOT DISTINCT`, so one contact may hold both its own login and a guardian login.
* A phone number is stored only in E.164 as `sms_gateway.normalise_phone` returns it (`+919876543210`).
* `phone_verify.start(account, number) -> str` and `phone_verify.confirm(account, code) -> str` are used
  as-is.
* Organisation scope from the session on every statement.
* A patient who has only an e-mail address must be unaffected by every task.

## Review Focus

* **Two phone-only patients in one hospital** — the `NULLS NOT DISTINCT` trap in the spec. If the
  replacement index is wrong the second enrolment fails on a unique violation. Task 1.
* **A number typed the way Indians write it** — `09876543210` and `9876543210` are not E.164;
  `normalise_phone` returns `None` for them. They must be refused with a message, never stored raw. Task 2.
* **A number another login in the hospital already holds** — must be refused, exactly as a taken address is.
  Tasks 2 and 5.
* **An existing e-mail-only login** — every existing row has `email NOT NULL`; the migration and all four
  later tasks must leave them working. Tasks 1 and 4.
* **A corrected contact must end that patient's sessions**, as the password reset already does, or the old
  contact keeps a live session. Task 5.

---

### Task 1: The migration

**Files:**
- Create: `clinical/migrations/0061_patient_login_mobile_first.sql`
- Create: `clinical/migrations_rollback/0061_patient_login_mobile_first.rollback.sql`
- Test: `clinical/tests/test_migration_0061_mobile_first.py` (create)

**Interfaces:**
- Produces: `patient_logins.email` nullable; partial unique indexes
  `patient_logins_org_email_unique_idx` on `(org_id, email, guardian_id) WHERE email IS NOT NULL` and
  `patient_logins_org_phone_unique_idx` on `(org_id, phone, guardian_id) WHERE phone IS NOT NULL`, both
  `NULLS NOT DISTINCT`; `CONSTRAINT patient_logins_has_a_contact CHECK (email IS NOT NULL OR phone IS NOT NULL)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_two_patients_can_each_hold_a_login_with_no_email()          # the trap
def test_two_logins_cannot_share_an_email()
def test_two_logins_cannot_share_a_phone()
def test_one_email_can_hold_its_own_login_and_a_guardian_login()     # 0060's rule survives
def test_a_login_with_neither_email_nor_phone_is_refused()
def test_an_existing_email_only_login_is_untouched()
def test_a_phone_without_phone_verified_at_is_still_refused()
def test_the_rollback_restores_the_not_null_and_the_old_constraint()
```

Use `clinical/tests/migration_db.py`, as the other `test_*_migration*` files do.

- [ ] **Step 2: Run them and watch them fail**

Run: `pytest clinical/tests/test_migration_0061_mobile_first.py -v`
Expected: FAIL — migration 0061 does not exist.

- [ ] **Step 3: Write the migration and its rollback**

```sql
ALTER TABLE patient_logins ALTER COLUMN email DROP NOT NULL;
ALTER TABLE patient_logins DROP CONSTRAINT patient_logins_org_email_unique;
CREATE UNIQUE INDEX patient_logins_org_email_unique_idx
    ON patient_logins (org_id, email, guardian_id) NULLS NOT DISTINCT WHERE email IS NOT NULL;
CREATE UNIQUE INDEX patient_logins_org_phone_unique_idx
    ON patient_logins (org_id, phone, guardian_id) NULLS NOT DISTINCT WHERE phone IS NOT NULL;
ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_has_a_contact
    CHECK (email IS NOT NULL OR phone IS NOT NULL);
```

The rollback reverses each statement in reverse order and restores `NOT NULL`, which only succeeds when no
phone-only login exists — say so in its header, as 0060's rollback does for its own preconditions.

- [ ] **Step 4: Run them and watch them pass**
- [ ] **Step 5: Commit**

---

### Task 2: Enrolment accepts a mobile number

**Files:**
- Modify: `clinical/data_access.py`
- Test: `clinical/tests/test_patient_enrolment_by_phone.py` (create)

**Interfaces:**
- Consumes: Task 1's schema.
- Produces: `enrol_patient_login(self, session, patient_id, email: Optional[str] = None,
  password: Optional[str] = None, *, phone: Optional[str] = None, phone_code: Optional[str] = None)
  -> uuid.UUID`. Both existing parameters keep their positions and gain defaults, so every present caller —
  `enrol_patient_login(session, patient_id, email, password)` — still works unchanged; a missing `password`
  raises `ValueError`. A required parameter cannot follow an optional one, and the new ones are
  keyword-only so no caller can pass a phone by position where an e-mail was meant;
  `class PatientLoginPhoneInUseError(Exception)`; and
  `start_patient_login_phone_verification(self, session, patient_id, phone) -> str` returning the hint from
  `sms_gateway.hint`.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_patient_can_be_enrolled_with_a_phone_and_no_email()
def test_a_patient_can_be_enrolled_with_both()
def test_neither_contact_is_refused()
def test_a_phone_is_stored_in_e164()                                  # "+91 98765 43210" -> "+919876543210"
def test_a_local_format_number_is_refused_with_a_message()            # "09876543210", "9876543210"
def test_an_unconfirmed_phone_is_never_stored()
def test_a_wrong_confirmation_code_is_refused()
def test_a_phone_another_login_holds_is_refused()                     # PatientLoginPhoneInUseError
def test_the_same_phone_in_another_organisation_is_allowed()
def test_phone_verified_at_is_set_from_the_confirmation()
def test_an_email_only_enrolment_behaves_exactly_as_before()
def test_the_handover_password_rule_still_applies()                   # password_reset_required is TRUE
```

- [ ] **Step 2: Run them and watch them fail**

Run: `pytest clinical/tests/test_patient_enrolment_by_phone.py -v`
Expected: FAIL — `enrol_patient_login` takes no `phone`.

- [ ] **Step 3: Implement**

`start_patient_login_phone_verification` normalises with `sms_gateway.normalise_phone`, raises `ValueError`
when it returns `None`, refuses a number another login in the organisation holds, and calls
`phone_verify.start`. `enrol_patient_login` refuses when both contacts are absent, and when a phone is
given calls `phone_verify.confirm(account, phone_code)` and writes the confirmed number with
`phone_verified_at = now`. Everything else in the method, AUTH-10 and AUTH-14 included, is untouched.

- [ ] **Step 4: Run them and watch them pass**
- [ ] **Step 5: Commit**

---

### Task 3: The enrolment endpoints

**Files:**
- Modify: `clinical/admin_endpoints.py`
- Test: `clinical/tests/test_patient_enrolment_by_phone_api.py` (create)

**Interfaces:**
- Consumes: Task 2's methods and errors.
- Produces: `POST /admin/patients/{patient_id}/logins/phone-code` taking `{"phone": ...}` and answering the
  hint; `PatientLoginEnrolmentRequest` with `email: Optional[str] = None`, `phone: Optional[str] = None`,
  `phone_code: Optional[str] = None`.

- [ ] **Step 1: Write the failing tests**

```python
def test_asking_for_a_phone_code_answers_the_hidden_number()          # "+91•••••••210"
def test_enrolling_with_phone_and_code_answers_201()
def test_enrolling_with_neither_contact_answers_400()
def test_a_local_format_number_answers_400()
def test_a_taken_phone_answers_409()
def test_a_taken_email_still_answers_409()
def test_a_non_administrator_is_refused_before_any_code_is_sent()     # 403, no SMS
def test_an_email_only_enrolment_still_answers_201()
```

- [ ] **Step 2: Run them and watch them fail**
- [ ] **Step 3: Implement**

Add the route and the three fields. Map `PatientLoginPhoneInUseError` to 409 beside the existing
`PatientLoginEmailInUseError` clause and `ValueError` to 400, following the clause order already in the
file. The role check runs before anything is sent.

- [ ] **Step 4: Run them and watch them pass**
- [ ] **Step 5: Commit**

---

### Task 4: Signing in with a mobile number

**Files:**
- Modify: `clinical/data_access.py`, `clinical/auth_endpoints.py`
- Test: `clinical/tests/test_patient_login_by_phone.py` (create)

**Interfaces:**
- Consumes: Tasks 1 and 2.
- Produces: `patient_login_resolving` resolving its first argument as a phone when
  `sms_gateway.normalise_phone` accepts it and as an e-mail otherwise; `PatientLoginRequest` field renamed
  in meaning (not in name) to accept either, documented.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_patient_signs_in_with_their_phone_and_password()
def test_a_patient_signs_in_with_their_email_exactly_as_before()
def test_a_phone_in_local_format_does_not_sign_in()
def test_the_one_time_code_goes_to_the_phone_for_a_phone_only_login()
def test_the_one_time_code_still_goes_to_the_email_for_an_email_login()
def test_a_wrong_password_answers_the_same_for_phone_and_email()      # no enumeration difference
def test_organisation_choice_still_works_for_a_phone_used_in_two_hospitals()
```

- [ ] **Step 2: Run them and watch them fail**
- [ ] **Step 3: Implement**

Resolve the identifier in `patient_login_resolving`, leaving the password proof, the 409
`organisation_choice_required` answer and the code challenge unchanged. Replace `PatientLoginRequest`'s
docstring, which denies a second factor the handler below it implements, with what the handler actually
does.

- [ ] **Step 4: Run them and watch them pass**
- [ ] **Step 5: Commit**

---

### Task 5: Correcting a wrong contact

**Files:**
- Modify: `clinical/data_access.py`, `clinical/admin_endpoints.py`
- Test: `clinical/tests/test_patient_login_contact_correction.py` (create)

**Interfaces:**
- Consumes: Tasks 1, 2 and 4.
- Produces: `correct_patient_login_contact(self, session, patient_login_id, *, email=..., phone=...,
  phone_code=None) -> dict`, and `PATCH /admin/patient-logins/{patient_login_id}/contact`.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_mistyped_email_can_be_corrected()
def test_a_phone_can_be_corrected_with_a_fresh_confirmation()
def test_an_email_can_be_added_to_a_phone_only_login()
def test_removing_the_only_contact_is_refused()                       # the CHECK, with a message
def test_a_contact_another_login_holds_is_refused()                   # 409
def test_the_patients_sessions_all_end()
def test_the_correction_is_audited_without_the_values()
def test_a_non_administrator_is_refused()
```

- [ ] **Step 2: Run them and watch them fail**
- [ ] **Step 3: Implement**

Update the existing row — the one-login-per-patient constraint allows nothing else. Reuse Task 2's
normalisation, uniqueness refusal and `phone_verify` confirmation. End the patient's sessions the way the
password reset does. Audit as `patient_login_contact_corrected`, naming which fields changed and no value.

- [ ] **Step 4: Run them and watch them pass**
- [ ] **Step 5: Commit**
