-- ROLLBACK of 0029_guardian_consent.sql. Drops the four tables and the `consents.authorised_by` column, and with them every guardian,
-- authorisation, verification and policy version recorded. IMPORTANT: export the tables first (they record who consented for a child) and
-- roll the application back to the 0027-era service first: the 0029-era service reads and writes them.
ALTER TABLE consents DROP CONSTRAINT IF EXISTS consents_authorised_by_fk;
ALTER TABLE consents DROP COLUMN IF EXISTS authorised_by;
DROP TABLE IF EXISTS guardian_authorisation_events;
DROP TABLE IF EXISTS guardian_authorisations;
DROP TABLE IF EXISTS guardians;
DROP TABLE IF EXISTS guardian_consent_policy_versions;
