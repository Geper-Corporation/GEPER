-- ROLLBACK of 0042_patient_login_phone.sql. Drops the saved numbers (they are only a sign-in convenience); patients are asked for the
-- e-mailed code again. The previous application release does not read the columns.
ALTER TABLE patient_logins DROP CONSTRAINT IF EXISTS patient_logins_phone_verified_together;
ALTER TABLE patient_logins DROP COLUMN IF EXISTS phone_verified_at;
ALTER TABLE patient_logins DROP COLUMN IF EXISTS phone;
