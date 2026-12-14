-- clinical/migrations/0054_support_team_roles.sql
--
-- FOUR ROLES FOR GEPER'S SUPPORT TEAM (follows 0053). Until now GEPER's own staff had two roles: `operator_admin` (manages the team, with the
-- two-person rule) and `operator` (everything else, every ticket act included). They become four, held by the database:
--
--   support_admin   runs the team: proposes, approves, disables and recovers team members (the 0024 two-person rule and a fresh
--                   authenticator code, unchanged), and everything a support lead may do. Every former `operator_admin` becomes one.
--   support_lead    assigns any ticket to anyone, closes tickets and reopens closed ones, takes the safe fixes a hospital allowed (0053),
--                   and everything a support agent may do.
--   support_agent   works tickets: replies, moves a ticket between open, in progress, waiting on the hospital and resolved, picks up a
--                   ticket nobody holds and hands back their own, reads a hospital's settings, staff and error log while the hospital's
--                   support-access grant is live, imports a ticket file from an offline hospital. Every former `operator` becomes one.
--   support_viewer  reads only: the ticket queue, a ticket and its attachment, the hospitals, their invitations and the platform audit
--                   trail. No function that changes anything accepts a viewer, and a viewer cannot read a hospital through a grant.
--
-- HOSPITAL SETUP. A former `operator` also registered hospitals, edited them, published their directory listing, invited their first
-- Administrator and suspended and reactivated them (the reactivation still needs two different people, 0024). So that nobody loses work
-- they did yesterday, this stays with support admins, leads AND agents (`hospital_manage`); a viewer has none of it.
--
-- HOW IT IS HELD. One table of permissions in ONE function, `_platform_role_allows(role, permission)`, and one gate,
-- `_platform_operator_may(permission)`: the bound, active operator (`_platform_operator()`, 0024) whose role holds the permission, else
-- 42501 `role_not_permitted`. Every platform function that changes something, or reads a hospital through a grant, now opens with that gate
-- in place of `_platform_operator()`: the definitions below are the latest ones (0024, 0037, 0044, 0049, 0050, 0053) with that one line
-- changed, plus the assignment and closing rules in `platform_support_assign` and `platform_support_set_status`. Team management keeps
-- `_platform_operator_admin()`, which now asks the same table for `staff_manage`. The application mirrors the table
-- (clinical/platform_access.py `ROLE_PERMISSIONS`) to refuse early and to answer the console what a person may do; a test holds the two equal.
-- Reads that are not functions (hospitals, invitations, audit; platform_access.py) are open to every role, as they were to every operator.
--
-- ROLLBACK: clinical/migrations_rollback/0054_support_team_roles.rollback.sql (refuses while a support lead or viewer exists: the old two roles
-- cannot hold them).
--
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'platform_operators_role_known' AND conrelid = 'public.platform_operators'::regclass) AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'platform_operators_role_check' AND conrelid = 'public.platform_operators'::regclass)
-- MIGRATION-ASSERT: to_regprocedure('public._platform_operator_may(text)') IS NOT NULL AND to_regprocedure('public._platform_role_allows(text,text)') IS NOT NULL
-- MIGRATION-ASSERT: NOT has_function_privilege('clinical_platform', 'public._platform_operator_may(text)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'public._platform_operator_may(text)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_function_privilege('clinical_platform', 'public._platform_role_allows(text,text)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'public._platform_role_allows(text,text)', 'EXECUTE')

-- ── 1. the four roles ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

ALTER TABLE platform_operators DROP CONSTRAINT platform_operators_role_check;
UPDATE platform_operators SET role = CASE role WHEN 'operator_admin' THEN 'support_admin' WHEN 'operator' THEN 'support_agent' ELSE role END;
ALTER TABLE platform_operators ADD CONSTRAINT platform_operators_role_known
    CHECK (role IN ('support_admin', 'support_lead', 'support_agent', 'support_viewer'));

-- ── 2. the one permission table, and the gate ─────────────────────────────────────────────────────────────────────────────────────

CREATE FUNCTION public._platform_role_allows(p_role TEXT, p_permission TEXT) RETURNS BOOLEAN
LANGUAGE sql IMMUTABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT COALESCE(CASE p_permission
        WHEN 'ticket_read'     THEN p_role IN ('support_admin', 'support_lead', 'support_agent', 'support_viewer')
        WHEN 'ticket_work'     THEN p_role IN ('support_admin', 'support_lead', 'support_agent')
        WHEN 'hospital_manage' THEN p_role IN ('support_admin', 'support_lead', 'support_agent')
        WHEN 'ticket_assign'   THEN p_role IN ('support_admin', 'support_lead')
        WHEN 'ticket_close'    THEN p_role IN ('support_admin', 'support_lead')
        WHEN 'support_fix'     THEN p_role IN ('support_admin', 'support_lead')
        WHEN 'staff_manage'    THEN p_role IN ('support_admin')
        ELSE FALSE
    END, FALSE)
$$;

CREATE FUNCTION public._platform_operator_may(p_permission TEXT) RETURNS TABLE (operator_id UUID, role TEXT)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE a RECORD;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF NOT public._platform_role_allows(a.role, p_permission) THEN
        RAISE EXCEPTION 'role_not_permitted: the role % may not %', a.role, p_permission USING ERRCODE = '42501';
    END IF;
    RETURN QUERY SELECT a.operator_id, a.role;
END;
$$;

REVOKE ALL ON FUNCTION public._platform_role_allows(TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public._platform_operator_may(TEXT)      FROM PUBLIC;

-- ── 3. every changing platform function, gated ─────────────────────────────────────────────────────────────────────────────────

-- platform_register_organisation (was: any active operator, 0024_platform_operators_and_onboarding.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_register_organisation(p_name TEXT, p_org_code TEXT, p_profile JSONB) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; v_id UUID := pg_catalog.gen_random_uuid(); v_name TEXT := pg_catalog.btrim(p_name); v_code TEXT := pg_catalog.lower(pg_catalog.btrim(p_org_code));
    v_profile JSONB := COALESCE(p_profile, '{}'::jsonb); v_key TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
    IF v_name IS NULL OR pg_catalog.char_length(v_name) NOT BETWEEN 2 AND 200 THEN
        RAISE EXCEPTION 'invalid_name: the organisation name must be 2 to 200 characters' USING ERRCODE = '22023';
    END IF;
    IF pg_catalog.jsonb_typeof(v_profile) <> 'object' THEN
        RAISE EXCEPTION 'field_patch_invalid: the profile must be a JSON object' USING ERRCODE = '22023';
    END IF;
    FOR v_key IN SELECT k FROM pg_catalog.jsonb_object_keys(v_profile) k LOOP
        IF NOT (v_key = ANY (ARRAY['address_line1', 'address_line2', 'city', 'region', 'postal_code', 'country', 'phone', 'general_email', 'authorised_contact_name',
                                   'authorised_contact_email', 'authorised_contact_phone', 'external_reference', 'deployment_label', 'deployment_notes'])) THEN
            RAISE EXCEPTION 'field_not_editable: %', v_key USING ERRCODE = '22023';
        END IF;
        IF pg_catalog.jsonb_typeof(v_profile -> v_key) NOT IN ('string', 'null') THEN
            RAISE EXCEPTION 'field_patch_invalid: % must be a string or null', v_key USING ERRCODE = '22023';
        END IF;
    END LOOP;
    -- WP1b: `country` is char(2): a longer value is refused as the CHECK refusal every other profile-field violation gives, not as 22001 (see _organisation_apply_patch)
    IF pg_catalog.char_length(NULLIF(pg_catalog.btrim(v_profile ->> 'country'), '')) > 2 THEN
        RAISE EXCEPTION 'new row for relation "organisations" violates check constraint "organisations_country_code"'
            USING ERRCODE = '23514', CONSTRAINT = 'organisations_country_code', TABLE = 'organisations', SCHEMA = 'public';
    END IF;
    INSERT INTO public.organisations (org_id, name, created_at, org_code, status, registration_channel, created_by_operator, updated_by_kind, updated_by,
                                      address_line1, address_line2, city, region, postal_code, country, phone, general_email,
                                      authorised_contact_name, authorised_contact_email, authorised_contact_phone, external_reference, deployment_label, deployment_notes)
    VALUES (v_id, v_name, pg_catalog.now(), COALESCE(NULLIF(v_code, ''), 'org-' || pg_catalog.substr(pg_catalog.replace(v_id::text, '-', ''), 1, 12)), 'pending',
            'platform_operator', a.operator_id, 'operator', a.operator_id,
            NULLIF(pg_catalog.btrim(v_profile ->> 'address_line1'), ''), NULLIF(pg_catalog.btrim(v_profile ->> 'address_line2'), ''), NULLIF(pg_catalog.btrim(v_profile ->> 'city'), ''),
            NULLIF(pg_catalog.btrim(v_profile ->> 'region'), ''), NULLIF(pg_catalog.btrim(v_profile ->> 'postal_code'), ''), NULLIF(pg_catalog.btrim(v_profile ->> 'country'), ''),
            NULLIF(pg_catalog.btrim(v_profile ->> 'phone'), ''), NULLIF(pg_catalog.btrim(v_profile ->> 'general_email'), ''),
            NULLIF(pg_catalog.btrim(v_profile ->> 'authorised_contact_name'), ''), NULLIF(pg_catalog.btrim(v_profile ->> 'authorised_contact_email'), ''),
            NULLIF(pg_catalog.btrim(v_profile ->> 'authorised_contact_phone'), ''), NULLIF(pg_catalog.btrim(v_profile ->> 'external_reference'), ''),
            NULLIF(pg_catalog.btrim(v_profile ->> 'deployment_label'), ''), NULLIF(pg_catalog.btrim(v_profile ->> 'deployment_notes'), ''));
    PERFORM public._platform_audit(v_id, a.operator_id, 'PlatformOperator', 'organisation_registered', 'organisation', v_id::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'name', v_name,
                                                                 'org_code', (SELECT o.org_code FROM public.organisations o WHERE o.org_id = v_id),
                                                                 'channel', 'platform_operator', 'status', 'pending'), NULL);
    RETURN v_id;
END;
$$;

-- platform_update_organisation (was: any active operator, 0024_platform_operators_and_onboarding.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_update_organisation(p_org UUID, p_patch JSONB, p_expected_updated_at TIMESTAMPTZ) RETURNS TIMESTAMPTZ
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
    IF p_expected_updated_at IS NULL THEN
        RAISE EXCEPTION 'stale_organisation: expected_updated_at is required' USING ERRCODE = '22023';
    END IF;
    r := public._organisation_apply_patch(p_org, p_patch,
        ARRAY['name', 'address_line1', 'address_line2', 'city', 'region', 'postal_code', 'country', 'phone', 'general_email', 'authorised_contact_name',
              'authorised_contact_email', 'authorised_contact_phone', 'external_reference', 'deployment_label', 'deployment_notes'],
        'operator', a.operator_id, p_expected_updated_at);
    IF r -> 'changes' <> '{}'::jsonb THEN
        PERFORM public._platform_audit(p_org, a.operator_id, 'PlatformOperator', 'organisation_profile_updated', 'organisation', p_org::text, 'success',
                                       pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'updated_by_kind', 'operator', 'changes', r -> 'changes'), NULL);
    END IF;
    RETURN (r ->> 'updated_at')::timestamptz;
END;
$$;

-- platform_set_organisation_timezone (was: any active operator, 0037_organisation_timezone.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_set_organisation_timezone(p_org UUID, p_timezone TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_old TEXT; v_tz TEXT := NULLIF(pg_catalog.btrim(p_timezone), '');
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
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

-- platform_organisation_request_reactivation (was: any active operator, 0024_platform_operators_and_onboarding.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_organisation_request_reactivation(p_org UUID, p_reason TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_status TEXT; v_reason TEXT := pg_catalog.btrim(p_reason);
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
    IF v_reason IS NULL OR pg_catalog.char_length(v_reason) NOT BETWEEN 1 AND 500 THEN
        RAISE EXCEPTION 'invalid_reason: a reason of 1 to 500 characters is required' USING ERRCODE = '22023';
    END IF;
    SELECT o.status INTO v_status FROM public.organisations o WHERE o.org_id = p_org FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such organisation' USING ERRCODE = 'P0002';
    END IF;
    IF v_status <> 'suspended' THEN
        RAISE EXCEPTION 'organisation_not_suspended' USING ERRCODE = '55000';
    END IF;
    UPDATE public.organisations o SET reactivation_requested_by = a.operator_id, reactivation_requested_at = pg_catalog.now(), reactivation_reason = v_reason
     WHERE o.org_id = p_org;
    PERFORM public._platform_audit(p_org, a.operator_id, 'PlatformOperator', 'organisation_reactivation_requested', 'organisation', p_org::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'reason', v_reason), NULL);
    RETURN TRUE;
END;
$$;

-- platform_set_organisation_status (was: any active operator, 0024_platform_operators_and_onboarding.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_set_organisation_status(p_org UUID, p_status TEXT, p_reason TEXT) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; o public.organisations%ROWTYPE; n INTEGER := 0; m INTEGER := 0; v_reason TEXT := pg_catalog.btrim(p_reason); v_target TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
    IF p_status IS NULL OR p_status NOT IN ('active', 'suspended') THEN
        RAISE EXCEPTION 'invalid_status: only suspended and active can be set here' USING ERRCODE = '22023';
    END IF;
    IF v_reason IS NULL OR pg_catalog.char_length(v_reason) NOT BETWEEN 1 AND 500 THEN
        RAISE EXCEPTION 'invalid_reason: a reason of 1 to 500 characters is required' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO o FROM public.organisations x WHERE x.org_id = p_org FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such organisation' USING ERRCODE = 'P0002';
    END IF;
    IF p_status = 'suspended' THEN
        IF o.status = 'suspended' THEN
            RAISE EXCEPTION 'organisation_status_unchanged' USING ERRCODE = '55000';
        END IF;
        UPDATE public.organisations x SET status = 'suspended', status_reason = v_reason, status_changed_by_operator = a.operator_id,
               updated_by_kind = 'operator', updated_by = a.operator_id
         WHERE x.org_id = p_org;
        UPDATE public.sessions s SET terminated_at = pg_catalog.now(), terminated_by = s.user_id WHERE s.org_id = p_org AND s.terminated_at IS NULL;
        GET DIAGNOSTICS n = ROW_COUNT;
        UPDATE public.patient_sessions s SET terminated_at = pg_catalog.now(), terminated_by = s.patient_login_id WHERE s.org_id = p_org AND s.terminated_at IS NULL;
        GET DIAGNOSTICS m = ROW_COUNT;
        PERFORM public._platform_audit(p_org, a.operator_id, 'PlatformOperator', 'organisation_suspended', 'organisation', p_org::text, 'success',
                                       pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'reason', v_reason, 'previous_status', o.status,
                                                                     'sessions_terminated', n + m), NULL);
        RETURN n + m;
    END IF;
    IF o.status <> 'suspended' THEN
        RAISE EXCEPTION 'organisation_not_suspended: a pending organisation is activated by its first administrator' USING ERRCODE = '55000';
    END IF;
    IF o.reactivation_requested_by IS NULL OR o.reactivation_requested_at < pg_catalog.now() - INTERVAL '72 hours' THEN
        RAISE EXCEPTION 'reactivation_needs_request: a request by another operator, made within 72 hours, is required' USING ERRCODE = '42501';
    END IF;
    IF o.reactivation_requested_by = a.operator_id THEN
        RAISE EXCEPTION 'two_person_rule: the operator who requested the reactivation cannot perform it' USING ERRCODE = '42501';
    END IF;
    v_target := CASE WHEN EXISTS (SELECT 1 FROM public.role_assignments r JOIN public.users u ON u.user_id = r.user_id AND u.org_id = r.org_id
                                   WHERE r.org_id = p_org AND r.role = 'Administrator' AND r.revoked_at IS NULL AND NOT u.disabled) THEN 'active' ELSE 'pending' END;
    UPDATE public.organisations x SET status = v_target, status_reason = v_reason, status_changed_by_operator = a.operator_id,
           reactivation_requested_by = NULL, reactivation_requested_at = NULL, reactivation_reason = NULL, updated_by_kind = 'operator', updated_by = a.operator_id
     WHERE x.org_id = p_org;
    PERFORM public._platform_audit(p_org, a.operator_id, 'PlatformOperator', 'organisation_reactivated', 'organisation', p_org::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'reason', v_reason, 'new_status', v_target,
                                                                 'requested_by', o.reactivation_requested_by), NULL);
    RETURN 0;
END;
$$;

-- platform_invite_initial_administrator (was: any active operator, 0024_platform_operators_and_onboarding.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_invite_initial_administrator(p_org UUID, p_email TEXT, p_token_hash BYTEA, p_expires_at TIMESTAMPTZ) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_status TEXT; v_id UUID; v_email TEXT := pg_catalog.btrim(p_email);
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
    IF p_token_hash IS NULL OR pg_catalog.octet_length(p_token_hash) <> 32 THEN
        RAISE EXCEPTION 'invalid_token_hash: a 32-byte SHA-256 is required' USING ERRCODE = '22023';
    END IF;
    IF p_expires_at IS NULL OR p_expires_at <= pg_catalog.now() OR p_expires_at > pg_catalog.now() + INTERVAL '14 days' THEN
        RAISE EXCEPTION 'invalid_expiry: the invitation must expire within 14 days' USING ERRCODE = '22023';
    END IF;
    IF v_email IS NULL OR v_email !~ '^[^@[:space:]]+@[^@[:space:]]+[.][^@[:space:]]+$' OR pg_catalog.char_length(v_email) > 320 THEN
        RAISE EXCEPTION 'invalid_email' USING ERRCODE = '22023';
    END IF;
    SELECT o.status INTO v_status FROM public.organisations o WHERE o.org_id = p_org FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such organisation' USING ERRCODE = 'P0002';
    END IF;
    IF v_status = 'suspended' THEN
        RAISE EXCEPTION 'organisation_suspended' USING ERRCODE = '55000';
    END IF;
    IF EXISTS (SELECT 1 FROM public.role_assignments r JOIN public.users u ON u.user_id = r.user_id AND u.org_id = r.org_id
                WHERE r.org_id = p_org AND r.role = 'Administrator' AND r.revoked_at IS NULL AND NOT u.disabled) THEN
        RAISE EXCEPTION 'organisation_has_administrator' USING ERRCODE = '55000';
    END IF;
    IF EXISTS (SELECT 1 FROM public.users u WHERE u.org_id = p_org AND pg_catalog.lower(u.email) = pg_catalog.lower(v_email)) THEN
        RAISE EXCEPTION 'user_email_in_use' USING ERRCODE = '23505';
    END IF;
    PERFORM public._invitation_expire_stale(p_org, pg_catalog.lower(v_email));
    IF EXISTS (SELECT 1 FROM public.staff_invitations i WHERE i.org_id = p_org AND i.email_key = pg_catalog.lower(v_email) AND i.status = 'pending') THEN
        RAISE EXCEPTION 'invitation_already_pending' USING ERRCODE = '23505';
    END IF;
    INSERT INTO public.staff_invitations (org_id, email, purpose, proposed_roles, token_hash, created_by_operator, expires_at)
    VALUES (p_org, v_email, 'initial_administrator', ARRAY['Administrator']::text[], p_token_hash, a.operator_id, p_expires_at)
    RETURNING invitation_id INTO v_id;
    PERFORM public._platform_audit(p_org, a.operator_id, 'PlatformOperator', 'initial_administrator_invited', 'staff_invitation', v_id::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'invitation_id', v_id, 'purpose', 'initial_administrator',
                                                                 'email', v_email, 'roles', pg_catalog.jsonb_build_array('Administrator'), 'expires_at', p_expires_at), NULL);
    RETURN v_id;
END;
$$;

-- platform_revoke_invitation (was: any active operator, 0024_platform_operators_and_onboarding.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_revoke_invitation(p_invitation UUID) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; i RECORD;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
    SELECT x.org_id, x.status, x.purpose INTO i FROM public.staff_invitations x WHERE x.invitation_id = p_invitation AND x.purpose = 'initial_administrator' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such invitation' USING ERRCODE = 'P0002';
    END IF;
    IF i.status <> 'pending' THEN
        RETURN FALSE;
    END IF;
    UPDATE public.staff_invitations x SET status = 'revoked', revoked_at = pg_catalog.now(), revoked_by_operator = a.operator_id WHERE x.invitation_id = p_invitation;
    PERFORM public._platform_audit(i.org_id, a.operator_id, 'PlatformOperator', 'invitation_revoked', 'staff_invitation', p_invitation::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'invitation_id', p_invitation, 'purpose', 'initial_administrator'), NULL);
    RETURN TRUE;
END;
$$;

-- platform_rotate_invitation (was: any active operator, 0024_platform_operators_and_onboarding.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_rotate_invitation(p_invitation UUID, p_new_hash BYTEA, p_expires_at TIMESTAMPTZ) RETURNS TIMESTAMPTZ
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; i RECORD; v_org_status TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
    IF p_new_hash IS NULL OR pg_catalog.octet_length(p_new_hash) <> 32 THEN
        RAISE EXCEPTION 'invalid_token_hash: a 32-byte SHA-256 is required' USING ERRCODE = '22023';
    END IF;
    IF p_expires_at IS NULL OR p_expires_at <= pg_catalog.now() OR p_expires_at > pg_catalog.now() + INTERVAL '14 days' THEN
        RAISE EXCEPTION 'invalid_expiry: the invitation must expire within 14 days' USING ERRCODE = '22023';
    END IF;
    SELECT x.org_id, x.status, x.email_key INTO i FROM public.staff_invitations x WHERE x.invitation_id = p_invitation AND x.purpose = 'initial_administrator' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such invitation' USING ERRCODE = 'P0002';
    END IF;
    IF i.status NOT IN ('pending', 'expired') THEN
        RAISE EXCEPTION 'invitation_not_open' USING ERRCODE = '55000';
    END IF;
    SELECT o.status INTO v_org_status FROM public.organisations o WHERE o.org_id = i.org_id;
    IF v_org_status = 'suspended' THEN
        RAISE EXCEPTION 'organisation_suspended' USING ERRCODE = '55000';
    END IF;
    IF i.status = 'expired' AND EXISTS (SELECT 1 FROM public.staff_invitations y WHERE y.org_id = i.org_id AND y.email_key = i.email_key AND y.status = 'pending') THEN
        RAISE EXCEPTION 'invitation_already_pending' USING ERRCODE = '23505';
    END IF;
    UPDATE public.staff_invitations x SET token_hash = p_new_hash, status = 'pending', last_sent_at = pg_catalog.now(), expires_at = p_expires_at, resend_count = x.resend_count + 1
     WHERE x.invitation_id = p_invitation;
    PERFORM public._platform_audit(i.org_id, a.operator_id, 'PlatformOperator', 'invitation_resent', 'staff_invitation', p_invitation::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'invitation_id', p_invitation, 'purpose', 'initial_administrator',
                                                                 'expires_at', p_expires_at), NULL);
    RETURN p_expires_at;
END;
$$;

-- platform_directory_save (was: any active operator, 0044_hospital_directory.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_directory_save(p_org UUID, p_fields JSONB, p_expected_updated_at TIMESTAMPTZ) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_key TEXT; v_services TEXT[]; n public.directory_listings; v_exists BOOLEAN;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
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

-- platform_directory_set_logo (was: any active operator, 0044_hospital_directory.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_directory_set_logo(p_org UUID, p_logo BYTEA, p_expected_updated_at TIMESTAMPTZ) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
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

-- platform_directory_publish (was: any active operator, 0044_hospital_directory.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_directory_publish(p_org UUID, p_consent_reference TEXT, p_expected_updated_at TIMESTAMPTZ) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.directory_listings; v_ref TEXT := pg_catalog.btrim(p_consent_reference);
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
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

-- platform_directory_withdraw (was: any active operator, 0044_hospital_directory.sql): needs `hospital_manage`
CREATE OR REPLACE FUNCTION public.platform_directory_withdraw(p_org UUID, p_reason TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_reason TEXT := pg_catalog.btrim(p_reason);
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('hospital_manage');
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

-- platform_support_reply (was: any active operator, 0049_support_tickets.sql): needs `ticket_work`
CREATE OR REPLACE FUNCTION public.platform_support_reply(p_ticket UUID, p_body TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_body TEXT := pg_catalog.btrim(p_body); v_name TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_work');
    IF v_body IS NULL OR pg_catalog.char_length(v_body) NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'invalid_support_reply: a reply of 1 to 10000 characters is required' USING ERRCODE = '22023';
    END IF;
    r := public._support_lock(p_ticket);
    IF r.status = 'closed' THEN
        RAISE EXCEPTION 'support_ticket_closed: reopen the ticket first' USING ERRCODE = '55000';
    END IF;
    SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = a.operator_id;
    INSERT INTO public.support_ticket_messages (org_id, ticket_id, kind, body, author_kind, author_operator_id, author_name, created_at)
    VALUES (r.org_id, p_ticket, 'reply', v_body, 'geper', a.operator_id, v_name, pg_catalog.clock_timestamp());
    UPDATE public.support_tickets SET updated_at = pg_catalog.clock_timestamp() WHERE ticket_id = p_ticket;
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_ticket_replied', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'status', r.status), NULL);
    RETURN public._support_ticket_view(p_ticket);
END;
$$;

-- platform_support_import (was: any active operator, 0050_support_ticket_files.sql): needs `ticket_work`
CREATE OR REPLACE FUNCTION public.platform_support_import(p_ticket JSONB, p_messages JSONB) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD;
    r public.support_tickets;
    m JSONB;
    v_org UUID := (p_ticket ->> 'org_id')::uuid;
    v_id UUID := (p_ticket ->> 'ticket_id')::uuid;
    v_status TEXT := p_ticket ->> 'status';
    v_changed TIMESTAMPTZ := (p_ticket ->> 'status_changed_at')::timestamptz;
    v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
    v_created BOOLEAN := false;
    v_added INTEGER := 0;
    v_count INTEGER;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_work');
    IF v_org IS NULL OR v_id IS NULL OR v_changed IS NULL OR v_status IS NULL
       OR v_status NOT IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed') THEN
        RAISE EXCEPTION 'invalid_support_file: the file is incomplete' USING ERRCODE = '22023';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.organisations o WHERE o.org_id = v_org) THEN
        RAISE EXCEPTION 'support_file_unknown_hospital: the hospital is not registered here' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO r FROM public.support_tickets t WHERE t.ticket_id = v_id FOR UPDATE;
    IF NOT FOUND THEN
        INSERT INTO public.support_tickets (org_id, ticket_id, subject, category, priority, description, status, created_by, created_by_name,
                                           created_at, updated_at, status_changed_at, imported_at)
        VALUES (v_org, v_id, p_ticket ->> 'subject', p_ticket ->> 'category', p_ticket ->> 'priority', p_ticket ->> 'description', v_status,
                NULL, p_ticket ->> 'created_by_name', (p_ticket ->> 'created_at')::timestamptz, v_now, v_changed, v_now);
        v_created := true;
    ELSIF r.org_id <> v_org OR r.imported_at IS NULL THEN
        RAISE EXCEPTION 'support_file_conflict: the file does not belong to this ticket' USING ERRCODE = '55000';
    END IF;
    FOR m IN SELECT x FROM pg_catalog.jsonb_array_elements(COALESCE(p_messages, '[]'::jsonb)) AS x LOOP
        INSERT INTO public.support_ticket_messages (org_id, message_id, ticket_id, kind, body, from_status, to_status, author_kind,
                                                   author_name, created_at, imported)
        VALUES (v_org, (m ->> 'message_id')::uuid, v_id, m ->> 'kind', m ->> 'body', m ->> 'from_status', m ->> 'to_status', 'hospital',
                m ->> 'author_name', (m ->> 'created_at')::timestamptz, true)
        ON CONFLICT (message_id) DO NOTHING;
        GET DIAGNOSTICS v_count = ROW_COUNT;
        v_added := v_added + v_count;
    END LOOP;
    IF NOT v_created THEN
        IF v_changed > r.status_changed_at AND v_status <> r.status THEN
            UPDATE public.support_tickets SET status = v_status, status_changed_at = v_changed, updated_at = v_now WHERE ticket_id = v_id;
        ELSIF v_added > 0 THEN
            UPDATE public.support_tickets SET updated_at = v_now WHERE ticket_id = v_id;
        END IF;
    END IF;
    PERFORM public._platform_audit(v_org, a.operator_id, 'PlatformOperator', 'support_ticket_imported', 'support_ticket', v_id::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'created', v_created,
                                                                            'messages_added', v_added), NULL);
    RETURN public._support_ticket_view(v_id) || pg_catalog.jsonb_build_object('import_created', v_created, 'import_messages_added', v_added);
END;
$$;

-- platform_support_access_settings (was: any active operator, 0049_support_tickets.sql): needs `ticket_work`
CREATE OR REPLACE FUNCTION public.platform_support_access_settings(p_ticket UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_work');
    g := public._support_access_grant(p_ticket);
    SELECT pg_catalog.jsonb_build_object(
               'org_id', o.org_id, 'name', o.name, 'org_code', o.org_code, 'status', o.status, 'timezone', o.timezone,
               'address_line1', o.address_line1, 'address_line2', o.address_line2, 'city', o.city, 'region', o.region,
               'postal_code', o.postal_code, 'country', o.country, 'general_email', o.general_email,
               'deployment_label', o.deployment_label, 'deployment_notes', o.deployment_notes,
               'created_at', o.created_at, 'updated_at', o.updated_at)
      INTO v FROM public.organisations o WHERE o.org_id = g.org_id;
    PERFORM public._platform_audit(g.org_id, a.operator_id, 'PlatformOperator', 'support_access_settings_read', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'grant_id', g.grant_id), NULL);
    RETURN v;
END;
$$;

-- platform_support_access_users (was: any active operator, 0049_support_tickets.sql): needs `ticket_work`
CREATE OR REPLACE FUNCTION public.platform_support_access_users(p_ticket UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_work');
    g := public._support_access_grant(p_ticket);
    SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
               'user_id', u.user_id, 'email', u.email, 'full_name', u.full_name, 'disabled', u.disabled,
               'is_system_account', u.is_system_account,
               'locked', (u.locked_until IS NOT NULL AND u.locked_until > pg_catalog.clock_timestamp()), 'locked_until', u.locked_until,
               'failed_login_attempts', u.failed_login_attempts, 'mfa_enrolled', (u.totp_enrolled_at IS NOT NULL),
               'password_reset_required', u.password_reset_required, 'created_at', u.created_at,
               'roles', COALESCE((SELECT pg_catalog.jsonb_agg(r.role ORDER BY r.role) FROM public.role_assignments r
                                   WHERE r.org_id = u.org_id AND r.user_id = u.user_id AND r.revoked_at IS NULL), '[]'::jsonb))
               ORDER BY u.email), '[]'::jsonb)
      INTO v FROM public.users u WHERE u.org_id = g.org_id;
    PERFORM public._platform_audit(g.org_id, a.operator_id, 'PlatformOperator', 'support_access_users_read', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'grant_id', g.grant_id), NULL);
    RETURN v;
END;
$$;

-- platform_support_access_errors (was: any active operator, 0049_support_tickets.sql): needs `ticket_work`
CREATE OR REPLACE FUNCTION public.platform_support_access_errors(p_ticket UUID, p_days INTEGER, p_limit INTEGER) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_work');
    g := public._support_access_grant(p_ticket);
    SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
               'timestamp', e."timestamp", 'action', e.action, 'resource_type', e.resource_type, 'outcome', e.outcome,
               'actor_role', e.actor_role) ORDER BY e."timestamp" DESC, e.log_id DESC), '[]'::jsonb)
      INTO v FROM (
        SELECT l.log_id, l."timestamp", l.action, l.resource_type, l.outcome, l.actor_role FROM public.audit_log l
         WHERE l.org_id = g.org_id AND l.outcome IS DISTINCT FROM 'success'
           AND l."timestamp" > pg_catalog.clock_timestamp() - pg_catalog.make_interval(days => LEAST(GREATEST(COALESCE(p_days, 7), 1), 30))
         ORDER BY l."timestamp" DESC, l.log_id DESC
         LIMIT LEAST(GREATEST(COALESCE(p_limit, 100), 1), 500)) e;
    PERFORM public._platform_audit(g.org_id, a.operator_id, 'PlatformOperator', 'support_access_errors_read', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'grant_id', g.grant_id), NULL);
    RETURN v;
END;
$$;

-- platform_support_action_unlock (was: any active operator, 0053_support_access_actions.sql): needs `support_fix`
CREATE OR REPLACE FUNCTION public.platform_support_action_unlock(p_ticket UUID, p_user UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; u RECORD; v_name TEXT; v_id UUID; v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('support_fix');
    g := public._support_action_grant(p_ticket);
    SELECT x.user_id, x.full_name, x.is_system_account, x.failed_login_attempts, x.locked_until INTO u
      FROM public.users x WHERE x.org_id = g.org_id AND x.user_id = p_user FOR UPDATE;
    IF NOT FOUND OR u.is_system_account THEN
        RAISE EXCEPTION 'no such staff account' USING ERRCODE = 'P0002';
    END IF;
    IF COALESCE(u.failed_login_attempts, 0) = 0 AND u.locked_until IS NULL THEN
        RAISE EXCEPTION 'support_action_unchanged: the account is not locked' USING ERRCODE = '55000';
    END IF;
    UPDATE public.users SET failed_login_attempts = 0, locked_until = NULL, updated_at = v_now WHERE org_id = g.org_id AND user_id = p_user;
    SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = a.operator_id;
    INSERT INTO public.support_access_actions (org_id, ticket_id, grant_id, action, operator_id, operator_name, target_user_id, target_name, created_at)
    VALUES (g.org_id, p_ticket, g.grant_id, 'staff_unlocked', a.operator_id, v_name, p_user, u.full_name, v_now)
    RETURNING action_id INTO v_id;
    PERFORM public._platform_audit(g.org_id, a.operator_id, 'PlatformOperator', 'support_action_staff_unlocked', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'grant_id', g.grant_id,
                                                                            'action_id', v_id, 'target_user_id', p_user), NULL);
    RETURN pg_catalog.jsonb_build_object('action_id', v_id, 'action', 'staff_unlocked', 'target_user_id', p_user, 'target_name', u.full_name,
                                         'created_at', v_now,
                                         'ticket', public._support_ticket_view(p_ticket));
END;
$$;

-- platform_support_action_reset_sign_in (was: any active operator, 0053_support_access_actions.sql): needs `support_fix`
CREATE OR REPLACE FUNCTION public.platform_support_action_reset_sign_in(p_ticket UUID, p_user UUID, p_token_hash BYTEA) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; g public.support_access_grants; u RECORD; v_name TEXT; v_id UUID; v_inv UUID; n INTEGER;
    v_now TIMESTAMPTZ := pg_catalog.clock_timestamp(); v_expires TIMESTAMPTZ := pg_catalog.clock_timestamp() + INTERVAL '24 hours';
    v_status TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('support_fix');
    g := public._support_action_grant(p_ticket);
    IF p_token_hash IS NULL OR pg_catalog.octet_length(p_token_hash) <> 32 THEN
        RAISE EXCEPTION 'invalid_token_hash: a 32-byte SHA-256 is required' USING ERRCODE = '22023';
    END IF;
    SELECT x.user_id, x.email, x.full_name, x.disabled, x.is_system_account INTO u
      FROM public.users x WHERE x.org_id = g.org_id AND x.user_id = p_user FOR UPDATE;
    IF NOT FOUND OR u.is_system_account THEN
        RAISE EXCEPTION 'no such staff account' USING ERRCODE = 'P0002';
    END IF;
    IF u.disabled OR p_user = g.granted_by OR EXISTS (
        SELECT 1 FROM public.role_assignments r WHERE r.org_id = g.org_id AND r.user_id = p_user AND r.role = 'Administrator' AND r.revoked_at IS NULL
    ) THEN
        RAISE EXCEPTION 'support_action_target_not_allowed: support cannot reset this account (an Administrator, the granting Administrator or a disabled account)'
            USING ERRCODE = '42501';
    END IF;
    SELECT o.status INTO v_status FROM public.organisations o WHERE o.org_id = g.org_id;
    IF v_status IS DISTINCT FROM 'active' THEN
        RAISE EXCEPTION 'organisation_not_active' USING ERRCODE = '55000';
    END IF;
    UPDATE public.sessions s SET terminated_at = v_now, terminated_by = s.user_id
     WHERE s.org_id = g.org_id AND s.user_id = p_user AND s.terminated_at IS NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    UPDATE public.users SET failed_login_attempts = 0, locked_until = NULL, updated_at = v_now WHERE org_id = g.org_id AND user_id = p_user;
    PERFORM public._invitation_expire_stale(g.org_id, pg_catalog.lower(u.email));
    UPDATE public.staff_invitations i SET status = 'revoked', revoked_at = v_now, revoked_by_operator = a.operator_id
     WHERE i.org_id = g.org_id AND i.email_key = pg_catalog.lower(u.email) AND i.status = 'pending' AND i.purpose = 'password_reset';
    IF EXISTS (SELECT 1 FROM public.staff_invitations i WHERE i.org_id = g.org_id AND i.email_key = pg_catalog.lower(u.email) AND i.status = 'pending') THEN
        RAISE EXCEPTION 'invitation_already_pending' USING ERRCODE = '23505';
    END IF;
    INSERT INTO public.staff_invitations (org_id, email, purpose, target_user_id, token_hash, created_by_user, expires_at)
    VALUES (g.org_id, u.email, 'password_reset', p_user, p_token_hash, g.granted_by, v_expires)
    RETURNING invitation_id INTO v_inv;
    SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = a.operator_id;
    INSERT INTO public.support_access_actions (org_id, ticket_id, grant_id, action, operator_id, operator_name, target_user_id, target_name, created_at)
    VALUES (g.org_id, p_ticket, g.grant_id, 'staff_sign_in_reset', a.operator_id, v_name, p_user, u.full_name, v_now)
    RETURNING action_id INTO v_id;
    PERFORM public._platform_audit(g.org_id, a.operator_id, 'PlatformOperator', 'support_action_sign_in_reset', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'grant_id', g.grant_id,
                                                                            'action_id', v_id, 'target_user_id', p_user, 'invitation_id', v_inv,
                                                                            'sessions_ended', n, 'expires_at', v_expires), NULL);
    RETURN pg_catalog.jsonb_build_object('action_id', v_id, 'action', 'staff_sign_in_reset', 'target_user_id', p_user, 'target_name', u.full_name,
                                         'sent_to', u.email, 'sessions_ended', n, 'link_expires_at', v_expires, 'created_at', v_now,
                                         'ticket', public._support_ticket_view(p_ticket));
END;
$$;

-- platform_support_action_set_setting (was: any active operator, 0053_support_access_actions.sql): needs `support_fix`
CREATE OR REPLACE FUNCTION public.platform_support_action_set_setting(p_ticket UUID, p_setting TEXT, p_value TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; g public.support_access_grants; r JSONB; v_name TEXT; v_id UUID; v_status TEXT; v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
    v_allowed CONSTANT TEXT[] := ARRAY['address_line1', 'address_line2', 'city', 'region', 'postal_code', 'country'];
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('support_fix');
    g := public._support_action_grant(p_ticket);
    IF p_setting IS NULL OR NOT (p_setting = ANY (v_allowed)) THEN
        RAISE EXCEPTION 'field_not_editable: support may change only the hospital''s postal address' USING ERRCODE = '22023';
    END IF;
    IF p_value IS NOT NULL AND (pg_catalog.char_length(p_value) > 500 OR pg_catalog.strpos(p_value, pg_catalog.chr(10)) > 0) THEN
        RAISE EXCEPTION 'field_patch_invalid: a value is one line of at most 500 characters' USING ERRCODE = '22023';
    END IF;
    SELECT o.status INTO v_status FROM public.organisations o WHERE o.org_id = g.org_id;
    IF v_status IS DISTINCT FROM 'active' THEN
        RAISE EXCEPTION 'organisation_not_active' USING ERRCODE = '55000';
    END IF;
    r := public._organisation_apply_patch(g.org_id, pg_catalog.jsonb_build_object(p_setting, p_value), v_allowed, 'operator', a.operator_id, NULL);
    IF r -> 'changes' = '{}'::jsonb THEN
        RAISE EXCEPTION 'support_action_unchanged: the setting already has that value' USING ERRCODE = '55000';
    END IF;
    SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = a.operator_id;
    INSERT INTO public.support_access_actions (org_id, ticket_id, grant_id, action, operator_id, operator_name, setting, old_value, new_value, created_at)
    VALUES (g.org_id, p_ticket, g.grant_id, 'setting_changed', a.operator_id, v_name, p_setting,
            r -> 'changes' -> p_setting ->> 'old', r -> 'changes' -> p_setting ->> 'new', v_now)
    RETURNING action_id INTO v_id;
    PERFORM public._platform_audit(g.org_id, a.operator_id, 'PlatformOperator', 'support_action_setting_changed', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'grant_id', g.grant_id,
                                                                            'action_id', v_id, 'setting', p_setting,
                                                                            'changes', r -> 'changes'), NULL);
    RETURN pg_catalog.jsonb_build_object('action_id', v_id, 'action', 'setting_changed', 'setting', p_setting,
                                         'old_value', r -> 'changes' -> p_setting ->> 'old', 'new_value', r -> 'changes' -> p_setting ->> 'new',
                                         'created_at', v_now,
                                         'ticket', public._support_ticket_view(p_ticket));
END;
$$;

-- platform_support_assign (was: any active operator assigns anyone, 0049_support_tickets.sql)
CREATE OR REPLACE FUNCTION public.platform_support_assign(p_ticket UUID, p_assignee UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_name TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_work');
    r := public._support_lock(p_ticket);
    -- 0054: a support lead or admin assigns the ticket to anyone; a support agent may only pick up a ticket nobody holds (or holds already)
    -- and hand back their own
    IF NOT public._platform_role_allows(a.role, 'ticket_assign')
       AND NOT ((p_assignee = a.operator_id AND (r.assigned_operator_id IS NULL OR r.assigned_operator_id = a.operator_id))
                OR (p_assignee IS NULL AND r.assigned_operator_id = a.operator_id)) THEN
        RAISE EXCEPTION 'role_not_permitted: only a support lead or admin assigns a ticket to someone else' USING ERRCODE = '42501';
    END IF;
    IF p_assignee IS NOT NULL THEN
        SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = p_assignee AND o.status = 'active'
           AND public._platform_role_allows(o.role, 'ticket_work');
        IF NOT FOUND THEN
            RAISE EXCEPTION 'invalid_assignee: not an active member of the support team who works tickets' USING ERRCODE = '22023';
        END IF;
    END IF;
    IF r.assigned_operator_id IS NOT DISTINCT FROM p_assignee THEN
        RAISE EXCEPTION 'support_assignment_unchanged: the ticket is already assigned so' USING ERRCODE = '55000';
    END IF;
    UPDATE public.support_tickets SET assigned_operator_id = p_assignee, assigned_name = v_name,
           assigned_at = CASE WHEN p_assignee IS NULL THEN NULL ELSE pg_catalog.clock_timestamp() END,
           updated_at = pg_catalog.clock_timestamp()
     WHERE ticket_id = p_ticket;
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_ticket_assigned', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'assignee', p_assignee,
                                                                            'previous_assignee', r.assigned_operator_id), NULL);
    RETURN public._support_ticket_view(p_ticket);
END;
$$;

-- platform_support_set_status (was: any active operator sets any status, 0049_support_tickets.sql)
CREATE OR REPLACE FUNCTION public.platform_support_set_status(p_ticket UUID, p_status TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_name TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_work');
    IF p_status IS NULL OR p_status NOT IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed') THEN
        RAISE EXCEPTION 'invalid_support_status: unknown status' USING ERRCODE = '22023';
    END IF;
    r := public._support_lock(p_ticket);
    -- 0054: closing a ticket, or moving a closed ticket to any other status, needs a support lead or admin
    IF (p_status = 'closed' OR r.status = 'closed') AND NOT public._platform_role_allows(a.role, 'ticket_close') THEN
        RAISE EXCEPTION 'role_not_permitted: only a support lead or admin closes a ticket or reopens a closed one' USING ERRCODE = '42501';
    END IF;
    IF r.status = p_status THEN
        RAISE EXCEPTION 'support_status_unchanged: the ticket already has that status' USING ERRCODE = '55000';
    END IF;
    SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = a.operator_id;
    INSERT INTO public.support_ticket_messages (org_id, ticket_id, kind, from_status, to_status, author_kind, author_operator_id, author_name, created_at)
    VALUES (r.org_id, p_ticket, 'status_change', r.status, p_status, 'geper', a.operator_id, v_name, pg_catalog.clock_timestamp());
    UPDATE public.support_tickets SET status = p_status, status_changed_at = pg_catalog.clock_timestamp(), updated_at = pg_catalog.clock_timestamp()
     WHERE ticket_id = p_ticket;
    IF p_status = 'closed' THEN
        -- closing the ticket ends any support access the hospital gave on it
        UPDATE public.support_access_grants SET ended_at = pg_catalog.clock_timestamp(), ended_by_kind = 'geper', end_reason = 'ticket_closed'
         WHERE ticket_id = p_ticket AND ended_at IS NULL AND expires_at > pg_catalog.clock_timestamp();
    END IF;
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_ticket_status_changed', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'from', r.status, 'to', p_status), NULL);
    RETURN public._support_ticket_view(p_ticket);
END;
$$;

-- _platform_operator_admin (was: role 'operator_admin', 0024_platform_operators_and_onboarding.sql): now the support admin, through the one permission table
CREATE OR REPLACE FUNCTION public._platform_operator_admin() RETURNS TABLE (operator_id UUID, role TEXT)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE a RECORD;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF NOT public._platform_role_allows(a.role, 'staff_manage') THEN
        RAISE EXCEPTION 'role_not_permitted: this act needs a support admin' USING ERRCODE = '42501';
    END IF;
    RETURN QUERY SELECT a.operator_id, a.role;
END;
$$;

-- platform_operator_propose (was: roles operator / operator_admin, 0024_platform_operators_and_onboarding.sql)
CREATE OR REPLACE FUNCTION public.platform_operator_propose(
    p_email TEXT, p_display_name TEXT, p_role TEXT, p_activation_hash TEXT, p_activation_expires TIMESTAMPTZ
) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_id UUID; v_email TEXT := pg_catalog.lower(pg_catalog.btrim(p_email));
BEGIN
    SELECT * INTO a FROM public._platform_operator_admin();
    IF v_email IS NULL OR v_email !~ '^[^@[:space:]]+@[^@[:space:]]+[.][^@[:space:]]+$' OR pg_catalog.char_length(v_email) > 320 THEN
        RAISE EXCEPTION 'invalid_email' USING ERRCODE = '22023';
    END IF;
    IF p_display_name IS NULL OR pg_catalog.char_length(pg_catalog.btrim(p_display_name)) NOT BETWEEN 1 AND 200 THEN
        RAISE EXCEPTION 'invalid_display_name' USING ERRCODE = '22023';
    END IF;
    IF p_role IS NULL OR p_role NOT IN ('support_admin', 'support_lead', 'support_agent', 'support_viewer') THEN
        RAISE EXCEPTION 'invalid_role' USING ERRCODE = '22023';
    END IF;
    IF p_activation_hash IS NULL OR pg_catalog.char_length(p_activation_hash) NOT BETWEEN 20 AND 200
       OR p_activation_expires IS NULL OR p_activation_expires <= pg_catalog.now() OR p_activation_expires > pg_catalog.now() + INTERVAL '72 hours' THEN
        RAISE EXCEPTION 'invalid_activation_code: a hash and an expiry within 72 hours are required' USING ERRCODE = '22023';
    END IF;
    INSERT INTO public.platform_operators (email, display_name, role, status, activation_code_hash, activation_code_expires_at, created_by)
    VALUES (v_email, pg_catalog.btrim(p_display_name), p_role, 'pending_activation', p_activation_hash, p_activation_expires, a.operator_id)
    RETURNING operator_id INTO v_id;
    PERFORM public._platform_audit(NULL, a.operator_id, 'PlatformOperator', 'platform_operator_proposed', 'platform_operator', v_id::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'role', p_role, 'email', v_email), NULL);
    RETURN v_id;
END;
$$;

-- platform_bootstrap_create_operator (was: creates an operator_admin, 0024_platform_operators_and_onboarding.sql): the two custodians are support admins
CREATE OR REPLACE FUNCTION public.platform_bootstrap_create_operator(
    p_email TEXT, p_display_name TEXT, p_activation_hash TEXT, p_activation_expires TIMESTAMPTZ, p_operating_context TEXT
) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_id UUID; v_email TEXT := pg_catalog.lower(pg_catalog.btrim(p_email)); v_ctx TEXT := pg_catalog.btrim(p_operating_context);
BEGIN
    IF v_email IS NULL OR v_email !~ '^[^@[:space:]]+@[^@[:space:]]+[.][^@[:space:]]+$' OR pg_catalog.char_length(v_email) > 320 THEN
        RAISE EXCEPTION 'invalid_email' USING ERRCODE = '22023';
    END IF;
    IF p_display_name IS NULL OR pg_catalog.char_length(pg_catalog.btrim(p_display_name)) NOT BETWEEN 1 AND 200 THEN
        RAISE EXCEPTION 'invalid_display_name' USING ERRCODE = '22023';
    END IF;
    IF v_ctx IS NULL OR pg_catalog.char_length(v_ctx) NOT BETWEEN 1 AND 500 THEN
        RAISE EXCEPTION 'invalid_operating_context: the operating context is required (1 to 500 characters)' USING ERRCODE = '22023';
    END IF;
    IF p_activation_hash IS NULL OR pg_catalog.char_length(p_activation_hash) NOT BETWEEN 20 AND 200
       OR p_activation_expires IS NULL OR p_activation_expires <= pg_catalog.now() OR p_activation_expires > pg_catalog.now() + INTERVAL '72 hours' THEN
        RAISE EXCEPTION 'invalid_activation_code: a hash and an expiry within 72 hours are required' USING ERRCODE = '22023';
    END IF;
    LOCK TABLE public.platform_operators IN SHARE ROW EXCLUSIVE MODE;
    IF (SELECT pg_catalog.count(*) FROM public.platform_operators o WHERE o.bootstrap_origin) >= 2 THEN
        RAISE EXCEPTION 'bootstrap_closed: the two bootstrap operators already exist' USING ERRCODE = '42501';
    END IF;
    INSERT INTO public.platform_operators (email, display_name, role, status, activation_code_hash, activation_code_expires_at, bootstrap_origin)
    VALUES (v_email, pg_catalog.btrim(p_display_name), 'support_admin', 'pending_activation', p_activation_hash, p_activation_expires, TRUE)
    RETURNING operator_id INTO v_id;
    PERFORM public._platform_audit(NULL, NULL, 'PlatformBootstrap', 'platform_operator_bootstrapped', 'platform_operator', v_id::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'bootstrap_custodian', 'role', 'support_admin', 'email', v_email, 'operating_context', v_ctx), NULL);
    RETURN v_id;
END;
$$;
