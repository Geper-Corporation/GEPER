-- clinical/migrations_rollback/0061_patient_login_mobile_first.rollback.sql
--
-- PRECONDITION, AND IT IS NOT A FORMALITY: this rollback restores `patient_logins.email NOT NULL`, so it SUCCEEDS ONLY WHILE NO PHONE-ONLY
-- LOGIN EXISTS. Once a patient has been enrolled with a mobile number and no e-mail address, rolling 0061 back would have to decide what that
-- patient's address is, and there is no answer a migration may invent. Check first:
--
--   SELECT count(*) FROM patient_logins WHERE email IS NULL;
--
-- A non-zero count means those logins must be given an address, or removed, by a decision someone makes -- not here.
--
-- The statements reverse 0061 in reverse order.

ALTER TABLE patient_logins DROP CONSTRAINT patient_logins_has_a_contact;

DROP INDEX patient_logins_org_phone_unique_idx;

DROP INDEX patient_logins_org_email_unique_idx;

ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_org_email_unique UNIQUE NULLS NOT DISTINCT (org_id, email, guardian_id);

ALTER TABLE patient_logins ALTER COLUMN email SET NOT NULL;
