-- clinical/migrations/0042_patient_login_phone.sql
-- A patient's own mobile number for the text-message sign-in code. ADDITIVE and optional: nobody has one until they add it
-- and confirm it with a code sent to it, and the portal works exactly as before without. Only the authenticator reads or
-- writes these columns (column grants below); the request and worker roles never see them.
-- ROLLBACK: clinical/migrations_rollback/0042_patient_login_phone.rollback.sql
--
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('patient_logins') AND attname = 'phone' AND NOT attisdropped)
-- MIGRATION-ASSERT: has_column_privilege('clinical_auth', 'patient_logins', 'phone', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'patient_logins', 'phone', 'SELECT')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'patient_logins', 'phone', 'UPDATE')

ALTER TABLE patient_logins ADD COLUMN phone TEXT
    CONSTRAINT patient_logins_phone_e164 CHECK (phone IS NULL OR phone ~ '^\+[1-9][0-9]{7,14}$');
ALTER TABLE patient_logins ADD COLUMN phone_verified_at TIMESTAMPTZ;
ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_phone_verified_together CHECK ((phone IS NULL) = (phone_verified_at IS NULL));
GRANT SELECT (phone, phone_verified_at), UPDATE (phone, phone_verified_at) ON patient_logins TO clinical_auth;
