-- ROLLBACK of 0037_organisation_timezone.sql. REFUSES while any organisation has a timezone configured: dropping the column would silently move that
-- organisation's date-of-birth boundary back to UTC. To roll back deliberately: record the settings, clear them (platform_set_organisation_timezone with
-- NULL, or as the table owner), then run this file. Roll the application back to the 0036-era service first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM organisations WHERE timezone IS NOT NULL) THEN
        RAISE EXCEPTION 'cannot roll back 0037: an organisation has a timezone configured. Record and clear it deliberately first.';
    END IF;
END $$;
DROP FUNCTION IF EXISTS public.platform_set_organisation_timezone(UUID, TEXT);
ALTER TABLE organisations DROP CONSTRAINT IF EXISTS organisations_timezone_shape;
ALTER TABLE organisations DROP COLUMN IF EXISTS timezone;
