-- ROLLBACK of 0055_hospital_setup_support_admins.sql: hospital setup goes back to support admins, leads and agents (0054's table).
-- NOTE: the application code of the same release keeps its own copy of the table; roll the application back first.
-- dropped and created again exactly as 0054 created it (the gated functions call it by name, so they need no change)
DROP FUNCTION IF EXISTS public._platform_role_allows(TEXT, TEXT);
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

REVOKE ALL ON FUNCTION public._platform_role_allows(TEXT, TEXT) FROM PUBLIC;
