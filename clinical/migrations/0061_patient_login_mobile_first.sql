-- clinical/migrations/0061_patient_login_mobile_first.sql
--
-- A PORTAL LOGIN MAY BE REACHED BY A MOBILE NUMBER INSTEAD OF AN E-MAIL ADDRESS (follows 0042 and 0060).
--
-- WHY. `enrol_patient_login` has only ever taken an e-mail address, and `patient_logins.email` has only ever been NOT NULL. In India a
-- mobile number is what a patient has and an e-mail address often is not, so such a patient could not be enrolled at all -- and the machinery
-- to serve them was already built and unreachable: `clinical/sms_gateway.py` sends SMS (its own worked example is `+91 98765 43210`),
-- `clinical/phone_verify.py` confirms a number, `sign_in_code.enabled()` is already `mail_enabled() or sms_gateway.enabled()`, and
-- `set_own_patient_phone` lets a patient add a number -- but only AFTER signing in, which needed the address they do not have.
--
-- THE TRAP THIS MIGRATION IS MOSTLY ABOUT. 0060 re-stated the e-mail uniqueness as
-- `UNIQUE NULLS NOT DISTINCT (org_id, email, guardian_id)` so one address could hold both its own login and a guardian login for a child.
-- Under NULLS NOT DISTINCT two NULLs are EQUAL. Dropping the column's NOT NULL and changing nothing else would therefore let a hospital
-- enrol exactly ONE patient without an e-mail address and refuse the second on a unique violation. The constraint is replaced by a PARTIAL
-- unique index that simply does not see a row without an address, and the same shape is added for the number: a mobile number identifies one
-- login in a hospital exactly as an address does. `guardian_id` stays in both keys with NULLS NOT DISTINCT, so 0060's guardian rule is
-- preserved to the letter.
--
-- WHAT THIS MIGRATION DELIBERATELY DOES NOT TOUCH:
--   * `patient_logins_phone_verified_together` -- CHECK ((phone IS NULL) = (phone_verified_at IS NULL)). The schema refuses to hold an
--     unverified number, and that is the right invariant: the reports behind this credential are genomic, and a number nobody proved may
--     belong to someone else. Enrolment therefore confirms the number at the desk, while the patient is standing there.
--   * `patient_logins_one_per_patient` -- UNIQUE NULLS NOT DISTINCT (org_id, patient_id, guardian_id). One own login per patient. A wrong
--     contact is therefore CORRECTED on the existing row; there is no revoke-and-re-enrol, because the database does not allow a second row.
--
-- A login must now carry at least one way to reach its owner, which `patient_logins_has_a_contact` states. Before this migration the NOT NULL
-- said it; after it, nothing else would.
--
-- MIGRATION-ASSERT: NOT (SELECT attnotnull FROM pg_attribute WHERE attrelid = 'patient_logins'::regclass AND attname = 'email')
-- MIGRATION-ASSERT: to_regclass('patient_logins_org_email_unique_idx') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('patient_logins_org_phone_unique_idx') IS NOT NULL
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'patient_logins'::regclass AND conname = 'patient_logins_has_a_contact')
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'patient_logins'::regclass AND conname = 'patient_logins_phone_verified_together')
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'patient_logins'::regclass AND conname = 'patient_logins_one_per_patient')

ALTER TABLE patient_logins ALTER COLUMN email DROP NOT NULL;

ALTER TABLE patient_logins DROP CONSTRAINT patient_logins_org_email_unique;

CREATE UNIQUE INDEX patient_logins_org_email_unique_idx
    ON patient_logins (org_id, email, guardian_id) NULLS NOT DISTINCT
    WHERE email IS NOT NULL;

CREATE UNIQUE INDEX patient_logins_org_phone_unique_idx
    ON patient_logins (org_id, phone, guardian_id) NULLS NOT DISTINCT
    WHERE phone IS NOT NULL;

ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_has_a_contact
    CHECK (email IS NOT NULL OR phone IS NOT NULL);
