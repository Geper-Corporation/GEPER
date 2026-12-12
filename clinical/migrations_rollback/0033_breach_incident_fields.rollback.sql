-- ROLLBACK of 0033_breach_incident_fields.sql. DESTRUCTIVE for the four columns only: export them first if any incident used them.
-- The incident rows themselves, and everything else in the breach ledger, stay. Every statement is IF EXISTS.
ALTER TABLE IF EXISTS public.breach_incidents DROP CONSTRAINT IF EXISTS breach_incidents_reporter_fk;
ALTER TABLE IF EXISTS public.breach_incidents
    DROP COLUMN IF EXISTS reporter_user_id,
    DROP COLUMN IF EXISTS detected_at,
    DROP COLUMN IF EXISTS affected_systems,
    DROP COLUMN IF EXISTS incident_category;
