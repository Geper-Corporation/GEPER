-- clinical/migrations/0037_organisation_timezone.sql
--
-- India DOB timezone (docs/review/OPEN_PRODUCT_ISSUE_DOB_TIMEZONE_INDIA.md): `create_patient` refused a date of birth later than TODAY ON THE UTC CLOCK, so
-- a baby born in India (UTC+5:30) between 00:00 and 05:30 IST could not be registered with its correct local date. This migration adds the setting the
-- fix needs and nothing else:
--
--   * `organisations.timezone` -- an IANA zone name (for example 'Asia/Kolkata'), NULL when not configured. The shape is checked by a CHECK and the
--     NAME is checked against the server's zone list by the only function that writes it;
--   * `platform_set_organisation_timezone(org, timezone)` -- OPERATOR-ONLY (the platform owns the setting, like the deployment metadata; a hospital
--     administrator cannot move its own clinical-date boundary). NULL clears it. Audited as `organisation_timezone_set` (old and new value).
--
-- The migration does NOT change any behaviour by itself: the application keeps the UTC rule unless CLINICAL_DOB_USE_ORG_TIMEZONE is switched on, and
-- when it is, an organisation with no timezone but country 'IN' is treated as 'Asia/Kolkata' and every other organisation without one stays on UTC.
--
-- ROLLBACK: clinical/migrations_rollback/0037_organisation_timezone.rollback.sql (refuses while any organisation has a timezone set).
--
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'organisations' AND column_name = 'timezone')
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'organisations_timezone_shape')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'organisations', 'timezone', 'SELECT') AND NOT has_column_privilege('clinical_web', 'organisations', 'timezone', 'UPDATE') AND NOT has_column_privilege('clinical_worker', 'organisations', 'timezone', 'UPDATE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'public.platform_set_organisation_timezone(uuid, text)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'public.platform_set_organisation_timezone(uuid, text)', 'EXECUTE')

ALTER TABLE organisations ADD COLUMN timezone TEXT;
ALTER TABLE organisations ADD CONSTRAINT organisations_timezone_shape
    CHECK (timezone IS NULL OR (char_length(timezone) BETWEEN 1 AND 64 AND timezone ~ '^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z][A-Za-z0-9_+-]*)*$'));

GRANT SELECT (timezone) ON organisations TO clinical_web, clinical_worker, clinical_platform;

CREATE FUNCTION public.platform_set_organisation_timezone(p_org UUID, p_timezone TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_old TEXT; v_tz TEXT := NULLIF(pg_catalog.btrim(p_timezone), '');
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF v_tz IS NOT NULL AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_timezone_names n WHERE n.name = v_tz) THEN
        RAISE EXCEPTION 'field_patch_invalid: timezone is not a known IANA zone name' USING ERRCODE = '22023';
    END IF;
    SELECT o.timezone INTO v_old FROM public.organisations o WHERE o.org_id = p_org FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such organisation' USING ERRCODE = 'P0002';
    END IF;
    IF v_old IS NOT DISTINCT FROM v_tz THEN
        RETURN FALSE;
    END IF;
    UPDATE public.organisations o SET timezone = v_tz, updated_by_kind = 'operator', updated_by = a.operator_id WHERE o.org_id = p_org;
    PERFORM public._platform_audit(p_org, a.operator_id, 'PlatformOperator', 'organisation_timezone_set', 'organisation', p_org::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'old', v_old, 'new', v_tz), NULL);
    RETURN TRUE;
END;
$$;
REVOKE ALL ON FUNCTION public.platform_set_organisation_timezone(UUID, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.platform_set_organisation_timezone(UUID, TEXT) TO clinical_platform;
