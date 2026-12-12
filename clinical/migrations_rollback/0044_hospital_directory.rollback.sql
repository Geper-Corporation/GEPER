-- ROLLBACK of 0044_hospital_directory.sql. Discards every directory listing, logo and recorded consent reference (export first:
-- pg_dump -t directory_listings). Hospitals, patients and clinical records are untouched; the audit rows stay.
-- The cluster-level role `clinical_directory` is left in place without privileges here (revoke its LOGIN or DROP ROLE it).
DROP FUNCTION IF EXISTS public.directory_search(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, BOOLEAN);
DROP FUNCTION IF EXISTS public.directory_detail(UUID, BOOLEAN);
DROP FUNCTION IF EXISTS public.directory_logo(UUID, BOOLEAN);
DROP FUNCTION IF EXISTS public.directory_locations(BOOLEAN);
DROP FUNCTION IF EXISTS public.platform_directory_get(UUID);
DROP FUNCTION IF EXISTS public.platform_directory_save(UUID, JSONB, TIMESTAMPTZ);
DROP FUNCTION IF EXISTS public.platform_directory_set_logo(UUID, BYTEA, TIMESTAMPTZ);
DROP FUNCTION IF EXISTS public.platform_directory_publish(UUID, TEXT, TIMESTAMPTZ);
DROP FUNCTION IF EXISTS public.platform_directory_withdraw(UUID, TEXT);
DROP FUNCTION IF EXISTS public._directory_current(UUID, TIMESTAMPTZ);
DROP FUNCTION IF EXISTS public._directory_operator_view(UUID);
DROP FUNCTION IF EXISTS public._directory_visible(BOOLEAN);
DROP FUNCTION IF EXISTS public._directory_synthetic(UUID);
DROP FUNCTION IF EXISTS public._directory_non_production();
DROP TABLE IF EXISTS directory_listings;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'clinical_directory') THEN
        REVOKE ALL ON public.schema_migrations FROM clinical_directory;
        REVOKE REFERENCES (timezone) ON public.organisations FROM clinical_directory;
        REVOKE USAGE ON SCHEMA public FROM clinical_directory;
    END IF;
END
$$;
