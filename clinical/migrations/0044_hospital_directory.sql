-- clinical/migrations/0044_hospital_directory.sql
-- The public hospital directory. ADDITIVE: no existing row, column or privilege changes. No hospital is listed by this migration:
-- a listing exists only after a platform operator writes one, and is public only after the same plane publishes it.
--   * `directory_listings`: the listing is its OWN COPY of what may be public. Editing `organisations` changes nothing here.
--   * NO application role holds a table privilege. Operators act through the platform_directory_* functions (bound operator, audited);
--     the public reads through the directory_* functions as the new role `clinical_directory`, which can do nothing else.
--   * A listing is public only while it is published, not withdrawn, and its organisation is 'active'. A synthetic organisation is
--     published or shown only in a database marked clinical.data_environment=non_production.
-- ROLLBACK: clinical/migrations_rollback/0044_hospital_directory.rollback.sql
--
-- MIGRATION-ASSERT: to_regclass('directory_listings') IS NOT NULL
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_web', 'directory_listings', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'directory_listings', 'SELECT')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_directory', 'directory_listings', 'SELECT') AND NOT has_any_column_privilege('clinical_directory', 'organisations', 'SELECT')
-- MIGRATION-ASSERT: has_function_privilege('clinical_directory', 'directory_search(text,text,text,text,integer,integer,boolean)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_function_privilege('clinical_directory', 'platform_directory_publish(uuid,text,timestamptz)', 'EXECUTE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_directory_publish(uuid,text,timestamptz)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_function_privilege('clinical_web', 'directory_detail(uuid,boolean)', 'EXECUTE')

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'clinical_directory') THEN
        BEGIN
            CREATE ROLE clinical_directory NOLOGIN;
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE EXCEPTION 'role clinical_directory does not exist and this role cannot create it: create it (CREATE ROLE clinical_directory NOLOGIN) and rerun';
        END;
    END IF;
END
$$;
GRANT USAGE ON SCHEMA public TO clinical_directory;

-- The public service answers /readyz by running every applied migration's post-conditions as THIS role. Migration 0037's reads the column
-- through information_schema.columns, which lists only columns the caller holds SOME privilege on. REFERENCES on that one column makes it
-- listed without letting the role read a single value (it still holds no SELECT on `organisations`: asserted below).
GRANT REFERENCES (timezone) ON organisations TO clinical_directory;

CREATE TABLE directory_listings (
    org_id            UUID        PRIMARY KEY,
    listing_id        UUID        NOT NULL DEFAULT gen_random_uuid(),
    display_name      TEXT        NOT NULL CHECK (char_length(display_name) BETWEEN 2 AND 200),
    address_line1     TEXT        CHECK (char_length(address_line1) <= 200),
    address_line2     TEXT        CHECK (char_length(address_line2) <= 200),
    city              TEXT        CHECK (char_length(city) <= 100),
    region            TEXT        CHECK (char_length(region) <= 100),
    postal_code       TEXT        CHECK (char_length(postal_code) <= 20),
    country           CHAR(2)     CHECK (country ~ '^[A-Z]{2}$'),
    phone             TEXT        CHECK (char_length(phone) <= 40),
    email             TEXT        CHECK (char_length(email) <= 320 AND email ~ '^[^@[:space:]?&#]+@[^@[:space:]?&#]+[.][^@[:space:]?&#]+$'),
    website           TEXT        CHECK (char_length(website) <= 300 AND website ~ '^https://[^[:space:]/?#@]+([/?#][^[:space:]]*)?$'),
    services          TEXT[]      NOT NULL DEFAULT '{}' CHECK (cardinality(services) <= 12),
    logo_png          BYTEA       CHECK (octet_length(logo_png) <= 262144 AND substring(logo_png FROM 1 FOR 8) = '\x89504e470d0a1a0a'::bytea),
    consent_reference TEXT        CHECK (char_length(consent_reference) BETWEEN 1 AND 200),
    confirmed_at      TIMESTAMPTZ,
    confirmed_by      UUID        REFERENCES platform_operators (operator_id),
    published_at      TIMESTAMPTZ,
    withdrawn_at      TIMESTAMPTZ,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),

    CONSTRAINT fk_directory_listings_org FOREIGN KEY (org_id) REFERENCES organisations (org_id),
    CONSTRAINT uk_directory_listings_listing UNIQUE (listing_id),
    CONSTRAINT directory_listings_published_is_complete CHECK (
        published_at IS NULL OR (city IS NOT NULL AND country IS NOT NULL AND (phone IS NOT NULL OR email IS NOT NULL)
                                 AND consent_reference IS NOT NULL AND confirmed_at IS NOT NULL AND confirmed_by IS NOT NULL)),
    CONSTRAINT directory_listings_one_state CHECK (published_at IS NULL OR withdrawn_at IS NULL)
);

-- no privilege for anybody; the policies keep the rule that every organisation-scoped table is bound to a tenant
REVOKE ALL ON directory_listings FROM PUBLIC, clinical_app, clinical_retention, clinical_web, clinical_worker, clinical_auth, clinical_platform, clinical_directory;
ALTER TABLE directory_listings ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON directory_listings FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON directory_listings FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON directory_listings FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── internal helpers (no role may execute them) ──────────────────────────────────────────────────────────────────────────────

-- Whether an organisation is marked synthetic in `record_provenance` (migration 0045, written by an operator with
-- `python -m clinical.data_provenance mark-synthetic`). The table is created by the NEXT migration, so the function checks that it
-- exists: until then NO organisation can be marked synthetic and the answer is false. A listing is only ever public after an
-- operator writes and publishes it (with a consent reference).
CREATE FUNCTION public._directory_synthetic(p_org UUID) RETURNS BOOLEAN
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF pg_catalog.to_regclass('public.record_provenance') IS NULL THEN
        RETURN FALSE;
    END IF;
    RETURN EXISTS (SELECT 1 FROM public.record_provenance p
                    WHERE p.org_id = p_org AND p.subject_type = 'organisation' AND p.subject_id = p_org AND p.provenance = 'synthetic');
END
$$;

-- read from the catalogue: a session cannot set this for itself (clinical/deployment_environment.py)
CREATE FUNCTION public._directory_non_production() RETURNS BOOLEAN
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_db_role_setting s JOIN pg_catalog.pg_database d ON d.oid = s.setdatabase
                    WHERE d.datname = pg_catalog.current_database() AND s.setrole = 0
                      AND 'clinical.data_environment=non_production' = ANY (s.setconfig))
$$;

-- THE ONE DEFINITION OF "PUBLIC". Every public function reads through it.
CREATE FUNCTION public._directory_visible(p_include_synthetic BOOLEAN) RETURNS SETOF public.directory_listings
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT l.* FROM public.directory_listings l JOIN public.organisations o ON o.org_id = l.org_id
     WHERE l.published_at IS NOT NULL AND l.withdrawn_at IS NULL AND o.status = 'active'
       AND (NOT public._directory_synthetic(l.org_id) OR (p_include_synthetic IS TRUE AND public._directory_non_production()))
$$;

-- what an operator reads back: every column but the logo's bytes
CREATE FUNCTION public._directory_operator_view(p_org UUID) RETURNS JSONB
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT (pg_catalog.to_jsonb(l) - 'logo_png') || pg_catalog.jsonb_build_object(
               'has_logo', l.logo_png IS NOT NULL, 'synthetic', public._directory_synthetic(l.org_id))
      FROM public.directory_listings l WHERE l.org_id = p_org
$$;

-- lock the row and refuse a write based on an old read
CREATE FUNCTION public._directory_current(p_org UUID, p_expected_updated_at TIMESTAMPTZ) RETURNS public.directory_listings
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE r public.directory_listings;
BEGIN
    SELECT * INTO r FROM public.directory_listings l WHERE l.org_id = p_org FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such listing' USING ERRCODE = 'P0002';
    END IF;
    IF p_expected_updated_at IS DISTINCT FROM r.updated_at THEN
        RAISE EXCEPTION 'stale_listing: the listing changed since it was read' USING ERRCODE = '55000';
    END IF;
    RETURN r;
END;
$$;

-- ── the operator plane ───────────────────────────────────────────────────────────────────────────────────────────────────────

CREATE FUNCTION public.platform_directory_get(p_org UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v JSONB;
BEGIN
    PERFORM public._platform_operator();
    v := public._directory_operator_view(p_org);
    IF v IS NULL THEN
        RAISE EXCEPTION 'no such listing' USING ERRCODE = 'P0002';
    END IF;
    RETURN v;
END;
$$;

-- Create or replace the DRAFT. Saving a published or withdrawn listing makes it a draft again: nothing reaches the public without publish.
CREATE FUNCTION public.platform_directory_save(p_org UUID, p_fields JSONB, p_expected_updated_at TIMESTAMPTZ) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_key TEXT; v_services TEXT[]; n public.directory_listings; v_exists BOOLEAN;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF p_fields IS NULL OR pg_catalog.jsonb_typeof(p_fields) <> 'object' THEN
        RAISE EXCEPTION 'invalid_listing: an object is required' USING ERRCODE = '22023';
    END IF;
    FOR v_key IN SELECT k FROM pg_catalog.jsonb_object_keys(p_fields) k LOOP
        IF v_key = 'services' THEN
            IF pg_catalog.jsonb_typeof(p_fields -> v_key) <> 'array' THEN
                RAISE EXCEPTION 'invalid_listing: services must be a list' USING ERRCODE = '22023';
            END IF;
        ELSIF NOT (v_key = ANY (ARRAY['display_name', 'address_line1', 'address_line2', 'city', 'region', 'postal_code', 'country', 'phone', 'email', 'website']))
              OR pg_catalog.jsonb_typeof(p_fields -> v_key) NOT IN ('string', 'null') THEN
            RAISE EXCEPTION 'field_not_editable: %', v_key USING ERRCODE = '22023';
        END IF;
    END LOOP;
    SELECT COALESCE(pg_catalog.array_agg(pg_catalog.btrim(s.value) ORDER BY s.ordinality), '{}') INTO v_services
      FROM pg_catalog.jsonb_array_elements_text(COALESCE(p_fields -> 'services', '[]'::jsonb)) WITH ORDINALITY s;
    IF pg_catalog.cardinality(v_services) > 12
       OR EXISTS (SELECT 1 FROM pg_catalog.unnest(v_services) s WHERE s IS NULL OR pg_catalog.char_length(s) NOT BETWEEN 1 AND 80) THEN
        RAISE EXCEPTION 'invalid_listing: at most 12 services of 1 to 80 characters' USING ERRCODE = '22023';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.organisations o WHERE o.org_id = p_org) THEN
        RAISE EXCEPTION 'no such organisation' USING ERRCODE = 'P0002';
    END IF;
    SELECT TRUE INTO v_exists FROM public.directory_listings l WHERE l.org_id = p_org;
    IF v_exists THEN
        PERFORM public._directory_current(p_org, p_expected_updated_at);
    ELSIF p_expected_updated_at IS NOT NULL THEN
        RAISE EXCEPTION 'stale_listing: there is no listing yet' USING ERRCODE = '55000';
    END IF;

    n.display_name  := NULLIF(pg_catalog.btrim(p_fields ->> 'display_name'), '');
    n.address_line1 := NULLIF(pg_catalog.btrim(p_fields ->> 'address_line1'), '');
    n.address_line2 := NULLIF(pg_catalog.btrim(p_fields ->> 'address_line2'), '');
    n.city          := NULLIF(pg_catalog.btrim(p_fields ->> 'city'), '');
    n.region        := NULLIF(pg_catalog.btrim(p_fields ->> 'region'), '');
    n.postal_code   := NULLIF(pg_catalog.btrim(p_fields ->> 'postal_code'), '');
    n.phone         := NULLIF(pg_catalog.btrim(p_fields ->> 'phone'), '');
    n.email         := NULLIF(pg_catalog.btrim(p_fields ->> 'email'), '');
    n.website       := NULLIF(pg_catalog.btrim(p_fields ->> 'website'), '');
    IF n.display_name IS NULL OR pg_catalog.char_length(NULLIF(pg_catalog.btrim(p_fields ->> 'country'), '')) > 2 THEN
        RAISE EXCEPTION 'invalid_listing: a display name is required, and a country is two letters' USING ERRCODE = '22023';
    END IF;
    n.country := NULLIF(pg_catalog.btrim(p_fields ->> 'country'), '');

    IF v_exists THEN
        UPDATE public.directory_listings l SET
            display_name = n.display_name, address_line1 = n.address_line1, address_line2 = n.address_line2, city = n.city, region = n.region,
            postal_code = n.postal_code, country = n.country, phone = n.phone, email = n.email, website = n.website, services = v_services,
            published_at = NULL, withdrawn_at = NULL, updated_at = pg_catalog.clock_timestamp()
         WHERE l.org_id = p_org;
    ELSE
        INSERT INTO public.directory_listings
            (org_id, display_name, address_line1, address_line2, city, region, postal_code, country, phone, email, website, services)
        VALUES (p_org, n.display_name, n.address_line1, n.address_line2, n.city, n.region, n.postal_code, n.country, n.phone, n.email, n.website, v_services)
        ON CONFLICT (org_id) DO NOTHING;
        IF NOT FOUND THEN  -- somebody else created it first: their listing is not overwritten
            RAISE EXCEPTION 'stale_listing: the listing was created since it was read' USING ERRCODE = '55000';
        END IF;
    END IF;

    PERFORM public._platform_audit(p_org, a.operator_id, 'PlatformOperator', 'directory_listing_saved', 'organisation', p_org::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'listing', p_fields), NULL);
    RETURN public._directory_operator_view(p_org);
END;
$$;

CREATE FUNCTION public.platform_directory_set_logo(p_org UUID, p_logo BYTEA, p_expected_updated_at TIMESTAMPTZ) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    PERFORM public._directory_current(p_org, p_expected_updated_at);
    IF p_logo IS NOT NULL AND (pg_catalog.octet_length(p_logo) > 262144
                               OR pg_catalog.substr(p_logo, 1, 8) IS DISTINCT FROM '\x89504e470d0a1a0a'::bytea) THEN
        RAISE EXCEPTION 'invalid_logo: a PNG of at most 256 KB' USING ERRCODE = '22023';
    END IF;
    UPDATE public.directory_listings SET logo_png = p_logo, published_at = NULL, withdrawn_at = NULL, updated_at = pg_catalog.clock_timestamp()
     WHERE org_id = p_org;
    PERFORM public._platform_audit(p_org, a.operator_id, 'PlatformOperator', 'directory_listing_logo_changed', 'organisation', p_org::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'has_logo', p_logo IS NOT NULL,
                                                                 'logo_bytes', pg_catalog.octet_length(p_logo)), NULL);
    RETURN public._directory_operator_view(p_org);
END;
$$;

CREATE FUNCTION public.platform_directory_publish(p_org UUID, p_consent_reference TEXT, p_expected_updated_at TIMESTAMPTZ) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.directory_listings; v_ref TEXT := pg_catalog.btrim(p_consent_reference);
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    r := public._directory_current(p_org, p_expected_updated_at);
    IF v_ref IS NULL OR pg_catalog.char_length(v_ref) NOT BETWEEN 1 AND 200 THEN
        RAISE EXCEPTION 'consent_reference_required: say where the hospital agreement is recorded' USING ERRCODE = '22023';
    END IF;
    IF r.city IS NULL OR r.country IS NULL OR (r.phone IS NULL AND r.email IS NULL) THEN
        RAISE EXCEPTION 'listing_incomplete: city, country and a phone or email are required' USING ERRCODE = '22023';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.organisations o WHERE o.org_id = p_org AND o.status = 'active') THEN
        RAISE EXCEPTION 'organisation_not_active: only an active hospital can be listed' USING ERRCODE = '55000';
    END IF;
    IF public._directory_synthetic(p_org) AND NOT public._directory_non_production() THEN
        RAISE EXCEPTION 'synthetic_organisation: test data cannot be listed in this database' USING ERRCODE = '55000';
    END IF;
    UPDATE public.directory_listings SET consent_reference = v_ref, confirmed_at = pg_catalog.clock_timestamp(), confirmed_by = a.operator_id,
           published_at = pg_catalog.clock_timestamp(), withdrawn_at = NULL, updated_at = pg_catalog.clock_timestamp()
     WHERE org_id = p_org;
    PERFORM public._platform_audit(p_org, a.operator_id, 'PlatformOperator', 'directory_listing_published', 'organisation', p_org::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'consent_reference', v_ref), NULL);
    RETURN public._directory_operator_view(p_org);
END;
$$;

-- no expected_updated_at: taking a hospital off the public list must not fail because somebody else has just edited it
CREATE FUNCTION public.platform_directory_withdraw(p_org UUID, p_reason TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_reason TEXT := pg_catalog.btrim(p_reason);
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF v_reason IS NULL OR pg_catalog.char_length(v_reason) NOT BETWEEN 1 AND 500 THEN
        RAISE EXCEPTION 'invalid_reason: a reason of 1 to 500 characters is required' USING ERRCODE = '22023';
    END IF;
    UPDATE public.directory_listings SET published_at = NULL, withdrawn_at = pg_catalog.clock_timestamp(), updated_at = pg_catalog.clock_timestamp()
     WHERE org_id = p_org;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such listing' USING ERRCODE = 'P0002';
    END IF;
    PERFORM public._platform_audit(p_org, a.operator_id, 'PlatformOperator', 'directory_listing_withdrawn', 'organisation', p_org::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'reason', v_reason), NULL);
    RETURN public._directory_operator_view(p_org);
END;
$$;

-- ── the public plane: only these columns ever leave ──────────────────────────────────────────────────────────────────────────

CREATE FUNCTION public.directory_search(
    p_q TEXT, p_country TEXT, p_region TEXT, p_city TEXT, p_limit INTEGER, p_offset INTEGER, p_include_synthetic BOOLEAN
) RETURNS TABLE (listing_id UUID, name TEXT, city TEXT, region TEXT, country TEXT, services TEXT[], has_logo BOOLEAN, synthetic BOOLEAN)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    WITH wanted AS (SELECT '%' || pg_catalog.replace(pg_catalog.replace(pg_catalog.replace(p_q, '\', '\\'), '%', '\%'), '_', '\_') || '%' AS pattern)
    SELECT l.listing_id, l.display_name, l.city, l.region, l.country::text, l.services, l.logo_png IS NOT NULL, public._directory_synthetic(l.org_id)
      FROM public._directory_visible(p_include_synthetic) l, wanted w
     WHERE (w.pattern IS NULL OR l.display_name ILIKE w.pattern OR l.city ILIKE w.pattern)
       AND (p_country IS NULL OR l.country = p_country)
       AND (p_region IS NULL OR l.region = p_region)
       AND (p_city IS NULL OR l.city = p_city)
     ORDER BY pg_catalog.lower(l.display_name), l.listing_id
     LIMIT LEAST(GREATEST(COALESCE(p_limit, 12), 1), 25) OFFSET LEAST(GREATEST(COALESCE(p_offset, 0), 0), 1000)
$$;

CREATE FUNCTION public.directory_detail(p_listing UUID, p_include_synthetic BOOLEAN) RETURNS TABLE (
    listing_id UUID, name TEXT, address_line1 TEXT, address_line2 TEXT, city TEXT, region TEXT, postal_code TEXT, country TEXT,
    phone TEXT, email TEXT, website TEXT, services TEXT[], has_logo BOOLEAN, synthetic BOOLEAN, confirmed_on DATE)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT l.listing_id, l.display_name, l.address_line1, l.address_line2, l.city, l.region, l.postal_code, l.country::text, l.phone, l.email,
           l.website, l.services, l.logo_png IS NOT NULL, public._directory_synthetic(l.org_id), (l.confirmed_at AT TIME ZONE 'UTC')::date
      FROM public._directory_visible(p_include_synthetic) l WHERE l.listing_id = p_listing
$$;

CREATE FUNCTION public.directory_logo(p_listing UUID, p_include_synthetic BOOLEAN) RETURNS BYTEA
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT l.logo_png FROM public._directory_visible(p_include_synthetic) l WHERE l.listing_id = p_listing
$$;

CREATE FUNCTION public.directory_locations(p_include_synthetic BOOLEAN) RETURNS TABLE (country TEXT, region TEXT, city TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT DISTINCT l.country::text, l.region, l.city FROM public._directory_visible(p_include_synthetic) l
     ORDER BY 1, 2 NULLS FIRST, 3 LIMIT 1000
$$;

REVOKE ALL ON FUNCTION public._directory_synthetic(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public._directory_non_production() FROM PUBLIC;
REVOKE ALL ON FUNCTION public._directory_visible(BOOLEAN) FROM PUBLIC;
REVOKE ALL ON FUNCTION public._directory_operator_view(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public._directory_current(UUID, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_directory_get(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_directory_save(UUID, JSONB, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_directory_set_logo(UUID, BYTEA, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_directory_publish(UUID, TEXT, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_directory_withdraw(UUID, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.directory_search(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, BOOLEAN) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.directory_detail(UUID, BOOLEAN) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.directory_logo(UUID, BOOLEAN) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.directory_locations(BOOLEAN) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.platform_directory_get(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_directory_save(UUID, JSONB, TIMESTAMPTZ) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_directory_set_logo(UUID, BYTEA, TIMESTAMPTZ) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_directory_publish(UUID, TEXT, TIMESTAMPTZ) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_directory_withdraw(UUID, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.directory_search(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, BOOLEAN) TO clinical_directory;
GRANT EXECUTE ON FUNCTION public.directory_detail(UUID, BOOLEAN) TO clinical_directory;
GRANT EXECUTE ON FUNCTION public.directory_logo(UUID, BOOLEAN) TO clinical_directory;
GRANT EXECUTE ON FUNCTION public.directory_locations(BOOLEAN) TO clinical_directory;

-- readiness: the directory service reads the applied history (schema.sql creates the table after this block and grants the same there)
DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        GRANT SELECT ON public.schema_migrations TO clinical_directory;
    END IF;
END
$$;
