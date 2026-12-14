-- ROLLBACK of 0059_india_privacy.sql. REFUSES while any erasure or any guardian login is recorded: an erasure row is the record that a
-- patient's identity data was (or is about to be) deleted, and a guardian login cannot exist under the old one-login-per-patient rule.
-- Export and remove them deliberately first. The data-contact versions and the notice version of each consent ARE DROPPED by this file
-- (export them first if they must be kept). Roll the application back to the 0058-era service first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM patient_erasures) THEN
        RAISE EXCEPTION 'cannot roll back 0059: patient_erasures records approved erasures. Export and remove them deliberately first.';
    END IF;
    IF EXISTS (SELECT 1 FROM patient_logins WHERE guardian_id IS NOT NULL) THEN
        RAISE EXCEPTION 'cannot roll back 0059: guardian portal logins exist. Disable, export and remove them deliberately first.';
    END IF;
END $$;
DROP FUNCTION IF EXISTS public.erasure_due_organisations();
DROP FUNCTION IF EXISTS public.erasure_complete_due(UUID);
DROP FUNCTION IF EXISTS public.patient_login_guardian(UUID, UUID, TIMESTAMPTZ);
ALTER TABLE patient_logins DROP CONSTRAINT IF EXISTS patient_logins_one_per_patient;
ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_one_per_patient UNIQUE (org_id, patient_id);
ALTER TABLE patient_logins DROP CONSTRAINT IF EXISTS patient_logins_org_email_unique;
ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_org_email_unique UNIQUE (org_id, email);
ALTER TABLE patient_logins DROP CONSTRAINT IF EXISTS patient_logins_guardian_fk;
ALTER TABLE patient_logins DROP COLUMN IF EXISTS guardian_id;
DROP TABLE IF EXISTS patient_erasures;
ALTER TABLE consents DROP CONSTRAINT IF EXISTS consents_notice_shape;
ALTER TABLE consents DROP COLUMN IF EXISTS notice_sha256;
ALTER TABLE consents DROP COLUMN IF EXISTS notice_version;
DROP TABLE IF EXISTS data_contact_versions;
