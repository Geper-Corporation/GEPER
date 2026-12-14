-- clinical/migrations/0055_hospital_setup_support_admins.sql
--
-- HOSPITAL SETUP IS THE SUPPORT ADMIN'S ALONE (follows 0054). 0054 left hospital setup (`hospital_manage`: register a hospital, edit its
-- profile and time zone, save, publish and withdraw its directory listing, invite, revoke and resend its first Administrator's invitation,
-- suspend it, request and approve its reactivation) with support admins, leads AND agents, because a plain operator had it before. Kislay
-- chose to keep it with support admins only: inviting a hospital's first Administrator hands that person the whole hospital's space, so it
-- stays with the same people who approve new team members under the two-person rule. Reactivation still needs two DIFFERENT support admins
-- (0024). A support agent (a former plain operator) and a support lead lose these acts; reading hospitals stays open to every role.
--
-- One change: the permission table `_platform_role_allows` (0054) answers `hospital_manage` for `support_admin` only. Every gated function
-- already asks it, so no other body changes. The application's copy (clinical/platform_access.py `ROLE_PERMISSIONS`) changes with it.
--
-- ROLLBACK: clinical/migrations_rollback/0055_hospital_setup_support_admins.rollback.sql (restores 0054's table).
--
-- MIGRATION-ASSERT: to_regprocedure('public._platform_role_allows(text,text)') IS NOT NULL AND NOT has_function_privilege('clinical_platform', 'public._platform_role_allows(text,text)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'public._platform_role_allows(text,text)', 'EXECUTE')
-- MIGRATION-ASSERT: pg_get_functiondef('public._platform_role_allows(text,text)'::regprocedure) LIKE '%''hospital_manage'' THEN p_role IN (''support_admin'')%'

CREATE OR REPLACE FUNCTION public._platform_role_allows(p_role TEXT, p_permission TEXT) RETURNS BOOLEAN
LANGUAGE sql IMMUTABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT COALESCE(CASE p_permission
        WHEN 'ticket_read'     THEN p_role IN ('support_admin', 'support_lead', 'support_agent', 'support_viewer')
        WHEN 'ticket_work'     THEN p_role IN ('support_admin', 'support_lead', 'support_agent')
        WHEN 'hospital_manage' THEN p_role IN ('support_admin')
        WHEN 'ticket_assign'   THEN p_role IN ('support_admin', 'support_lead')
        WHEN 'ticket_close'    THEN p_role IN ('support_admin', 'support_lead')
        WHEN 'support_fix'     THEN p_role IN ('support_admin', 'support_lead')
        WHEN 'staff_manage'    THEN p_role IN ('support_admin')
        ELSE FALSE
    END, FALSE)
$$;

REVOKE ALL ON FUNCTION public._platform_role_allows(TEXT, TEXT) FROM PUBLIC;
