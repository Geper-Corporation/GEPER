-- clinical/migrations/0033_breach_incident_fields.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- BE-011: STRUCTURED INCIDENT FIELDS. Until now an incident carried one free-text `incident_type` and nothing that says WHAT was affected,
-- WHEN it was detected, or WHO reported it. This adds four OPTIONAL columns, all NULL for existing incidents:
--   incident_category   a short label from a list the application holds (clinical/data_access.py BREACH_INCIDENT_CATEGORIES_UNCONFIRMED).
--                       The list is a PLACEHOLDER pending counsel's confirmation of the CERT-In categories; the database therefore does
--                       NOT constrain the value to the list (changing the list must not need a migration), only its length.
--   affected_systems    the systems involved (names, never addresses or credentials), at most 50.
--   detected_at         when the organisation's tooling or staff first noticed the event (distinct from `aware_at`, which starts the clocks).
--   reporter_user_id    the person who reported it internally, when that is someone other than the person who declared it.
-- The table stays INSERT-only for every application role: these are supplied when the incident is declared and cannot be rewritten.
-- Nothing here decides that an incident is reportable, and no category list here is a statement of what CERT-In requires.
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_attribute WHERE attrelid = to_regclass('breach_incidents') AND attname IN ('incident_category', 'affected_systems', 'detected_at', 'reporter_user_id') AND NOT attisdropped) = 4
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'breach_incidents' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))

ALTER TABLE breach_incidents
    ADD COLUMN incident_category TEXT CHECK (incident_category IS NULL OR (btrim(incident_category) <> '' AND char_length(incident_category) <= 100)),
    ADD COLUMN affected_systems  TEXT[] CHECK (affected_systems IS NULL OR cardinality(affected_systems) <= 50),
    ADD COLUMN detected_at       TIMESTAMPTZ,
    ADD COLUMN reporter_user_id  UUID;

ALTER TABLE breach_incidents
    ADD CONSTRAINT breach_incidents_reporter_fk FOREIGN KEY (org_id, reporter_user_id) REFERENCES users (org_id, user_id);
