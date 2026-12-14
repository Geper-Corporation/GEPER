-- clinical/migrations/0053_support_access_actions.sql
--
-- SAFE FIXES BY GEPER SUPPORT, WITH THE HOSPITAL'S PERMISSION (follows 0049). Until now support access was READ ONLY: GEPER support could see
-- why a member of staff could not sign in, but the hospital's Administrator still had to make the change. Now, when the Administrator allows
-- support access on a ticket, they choose between READ ONLY (the default, unchanged) and READ AND FIX, and with READ AND FIX GEPER support
-- may take exactly three actions on that hospital while that grant is live:
--
--   * unlock a staff account        clear the failed-attempt counter and the lock (the account's password, sessions and second factor are
--                                   untouched); not a system account;
--   * reset a staff member's sign-in end every live session of that person, clear the lock, and open a password-reset invitation that is
--                                   sent ONLY to the person's own email address on file (clinical/support_actions.py). GEPER support never
--                                   sees or sets a password and never sees the link: the database stores only the link's SHA-256, and the
--                                   platform answers the operator with the address it went to and when it expires. The second factor is
--                                   untouched. Not for a system account, a disabled account, the Administrator who granted the access, or ANY
--                                   account holding the Administrator role (Administrators reset each other);
--   * change one hospital setting   from a short allow-list of NON-CLINICAL settings: the postal address (address lines, city, region, postal
--                                   code, country). Never the name, code, status, contact phone or email, the authorised contact, deployment
--                                   fields, and nothing about security (second-factor rules, the staff network allow-list, retention), which
--                                   live in other tables this migration does not touch.
--
-- WHAT STAYS UNREACHABLE. No function here names a patient, order, sample, report, consent, interpretation or sign-off table, and the platform
-- role still holds no privilege on any of them (asserted below and in clinical/tests/test_support_actions.py, which also reads every
-- function's source). Roles cannot be granted or removed, accounts cannot be created, enabled or disabled.
--
-- HOW EACH ACTION IS HELD. Each `platform_support_action_*` function requires the bound, active operator (`_platform_operator()`) and the
-- live grant on THAT ticket with `allows_actions` (`_support_action_grant`: else 42501 `support_actions_not_allowed`); it acts only on that
-- grant's hospital, records one row in `support_access_actions` (the hospital reads these on the ticket) and one row in the HOSPITAL's audit
-- trail (`support_action_*`, with the ticket, the grant and the operator; never an address or a value that is a secret). The application adds
-- a fresh authenticator code from the operator for every action (clinical/platform_access.py `_step_up`), and emails the Administrator who
-- raised the ticket and GEPER support (clinical/support_mail.py `geper_action`). The grant ends by itself, on revoke and when the ticket
-- closes, exactly as in 0049; once it has ended every action is refused. A grant's `allows_actions` is fixed when it is made: the hospital
-- role may change only the end columns (0049), so an operator cannot widen it and the Administrator ends it and grants again to change it.
--
-- OFFLINE HOSPITALS. A hospital on its own servers (CLINICAL_SUPPORT_TICKETS=offline, link or off) cannot grant support access at all
-- (`support_access_needs_shared_servers`, DataAccess), so these actions exist only on GEPER's shared servers.
--
-- ROLLBACK: clinical/migrations_rollback/0053_support_access_actions.rollback.sql (refuses while any action or any fix-allowing grant exists).
--
-- MIGRATION-ASSERT: to_regclass('support_access_actions') IS NOT NULL AND EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.support_access_grants'::regclass AND attname = 'allows_actions' AND NOT attisdropped)
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'support_access_grants', 'allows_actions', 'UPDATE') AND NOT has_column_privilege('clinical_worker', 'support_access_grants', 'allows_actions', 'UPDATE')
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'support_access_actions', 'SELECT') AND NOT has_table_privilege('clinical_web', 'support_access_actions', 'INSERT') AND NOT has_table_privilege('clinical_web', 'support_access_actions', 'UPDATE') AND NOT has_any_column_privilege('clinical_platform', 'support_access_actions', 'SELECT')
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'support_access_actions' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('DELETE', 'TRUNCATE', 'INSERT', 'UPDATE'))
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_action_unlock(uuid,uuid)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_action_unlock(uuid,uuid)', 'EXECUTE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_action_reset_sign_in(uuid,uuid,bytea)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_action_reset_sign_in(uuid,uuid,bytea)', 'EXECUTE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_action_set_setting(uuid,text,text)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_action_set_setting(uuid,text,text)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_function_privilege('clinical_platform', '_support_action_grant(uuid)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', '_support_action_grant(uuid)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_platform', 'patients', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'reports', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'samples', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'users', 'UPDATE') AND NOT has_table_privilege('clinical_platform', 'sessions', 'UPDATE') AND NOT has_table_privilege('clinical_platform', 'organisations', 'UPDATE')

-- the Administrator's choice when granting: READ ONLY (false, the default and every grant made before this migration) or READ AND FIX (true).
-- Fixed once made: the hospital role holds UPDATE only on the end columns (0049).
ALTER TABLE support_access_grants ADD COLUMN allows_actions BOOLEAN NOT NULL DEFAULT false;

-- One row per action GEPER support took under a grant. Written ONLY by the `platform_support_action_*` definer functions; the hospital reads
-- its own rows (row-level security); no role may insert, change or delete one.
CREATE TABLE support_access_actions (
    org_id           UUID        NOT NULL,
    action_id        UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    ticket_id        UUID        NOT NULL,
    grant_id         UUID        NOT NULL REFERENCES support_access_grants (grant_id),
    action           TEXT        NOT NULL CHECK (action IN ('staff_unlocked', 'staff_sign_in_reset', 'setting_changed')),
    operator_id      UUID        NOT NULL REFERENCES platform_operators (operator_id),
    -- the operator's display name as it was when they acted (the hospital cannot read `platform_operators`)
    operator_name    TEXT        CHECK (char_length(operator_name) <= 200),
    -- the staff account acted on (unlock, reset), and its name as it was then
    target_user_id   UUID,
    target_name      TEXT        CHECK (char_length(target_name) <= 200),
    -- the setting changed, with its old and new value (only the allow-listed address fields: never a secret)
    setting          TEXT        CHECK (setting IN ('address_line1', 'address_line2', 'city', 'region', 'postal_code', 'country')),
    old_value        TEXT        CHECK (char_length(old_value) <= 500),
    new_value        TEXT        CHECK (char_length(new_value) <= 500),
    created_at       TIMESTAMPTZ NOT NULL,

    CONSTRAINT support_access_actions_ticket_fk FOREIGN KEY (org_id, ticket_id) REFERENCES support_tickets (org_id, ticket_id),
    CONSTRAINT support_access_actions_target_fk FOREIGN KEY (org_id, target_user_id) REFERENCES users (org_id, user_id),
    CONSTRAINT support_access_actions_whole CHECK (
        (action IN ('staff_unlocked', 'staff_sign_in_reset') AND target_user_id IS NOT NULL AND setting IS NULL AND old_value IS NULL AND new_value IS NULL)
        OR (action = 'setting_changed' AND target_user_id IS NULL AND target_name IS NULL AND setting IS NOT NULL))
);

CREATE INDEX support_access_actions_by_ticket ON support_access_actions (org_id, ticket_id, created_at);

REVOKE ALL ON support_access_actions FROM PUBLIC;
GRANT SELECT ON support_access_actions TO clinical_web, clinical_worker, clinical_retention;

ALTER TABLE support_access_actions ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON support_access_actions FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON support_access_actions FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON support_access_actions FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── internal helpers (no role may execute them) ──────────────────────────────────────────────────────────────────────────────

-- The live grant on one ticket that ALLOWS ACTIONS, or 42501: `support_access_not_granted` when there is no live grant at all,
-- `support_actions_not_allowed` when the live grant is read only. P0002 for an unknown ticket. The ONE gate of every action.
CREATE FUNCTION public._support_action_grant(p_ticket UUID) RETURNS public.support_access_grants
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE g public.support_access_grants;
BEGIN
    g := public._support_access_grant(p_ticket);
    IF NOT g.allows_actions THEN
        RAISE EXCEPTION 'support_actions_not_allowed: the hospital allowed read only access on this ticket' USING ERRCODE = '42501';
    END IF;
    RETURN g;
END;
$$;

-- The ticket view the operator reads (0050's, plus whether the grant allows fixes and the fixes made on this ticket).
CREATE OR REPLACE FUNCTION public._support_ticket_view(p_ticket UUID) RETURNS JSONB
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT pg_catalog.jsonb_build_object(
               'ticket_id', t.ticket_id, 'org_id', t.org_id, 'organisation_name', o.name,
               'subject', t.subject, 'category', t.category, 'priority', t.priority, 'description', t.description, 'status', t.status,
               'created_by_name', t.created_by_name, 'created_at', t.created_at, 'updated_at', t.updated_at,
               'status_changed_at', t.status_changed_at, 'assigned_operator_id', t.assigned_operator_id,
               'assigned_name', t.assigned_name, 'assigned_at', t.assigned_at, 'imported_at', t.imported_at,
               -- for the email after a GEPER reply or status change (clinical/support_mail.py), never answered to the operator: the address
               -- of the Administrator who raised the ticket, while that account is enabled
               'notify_email', (SELECT u.email FROM public.users u WHERE u.org_id = t.org_id AND u.user_id = t.created_by AND NOT u.disabled),
               -- the live support-access grant on this ticket, or null (what the operator may open, whether it may fix, and until when)
               'support_access', (SELECT pg_catalog.jsonb_build_object('grant_id', g.grant_id, 'granted_by_name', g.granted_by_name,
                                                                       'granted_at', g.granted_at, 'expires_at', g.expires_at,
                                                                       'allows_actions', g.allows_actions)
                                    FROM public.support_access_grants g
                                   WHERE g.org_id = t.org_id AND g.ticket_id = t.ticket_id AND g.ended_at IS NULL
                                     AND g.expires_at > pg_catalog.clock_timestamp()
                                   ORDER BY g.granted_at DESC LIMIT 1),
               'attachment', (SELECT pg_catalog.jsonb_build_object('file_name', a.file_name, 'content_type', a.content_type,
                                                                   'size_bytes', a.size_bytes, 'uploaded_at', a.uploaded_at)
                                FROM public.support_ticket_attachments a WHERE a.org_id = t.org_id AND a.ticket_id = t.ticket_id),
               'messages', COALESCE((SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                                         'message_id', m.message_id, 'kind', m.kind, 'body', m.body, 'from_status', m.from_status,
                                         'to_status', m.to_status, 'author_kind', m.author_kind, 'author_operator_id', m.author_operator_id,
                                         'author_name', m.author_name, 'created_at', m.created_at, 'imported', m.imported) ORDER BY m.created_at, (m.kind = 'status_change'), m.message_id)
                                       FROM public.support_ticket_messages m WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id),
                                    '[]'::jsonb),
               'support_actions', COALESCE((SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                                         'action_id', x.action_id, 'action', x.action, 'grant_id', x.grant_id, 'operator_id', x.operator_id,
                                         'operator_name', x.operator_name, 'target_user_id', x.target_user_id, 'target_name', x.target_name,
                                         'setting', x.setting, 'old_value', x.old_value, 'new_value', x.new_value, 'created_at', x.created_at)
                                         ORDER BY x.created_at, x.action_id)
                                       FROM public.support_access_actions x WHERE x.org_id = t.org_id AND x.ticket_id = t.ticket_id),
                                    '[]'::jsonb))
      FROM public.support_tickets t JOIN public.organisations o ON o.org_id = t.org_id
     WHERE t.ticket_id = p_ticket
$$;

-- ── the three actions (any ACTIVE operator, and ONLY while the hospital's grant on that ticket is live AND allows actions) ──────────

-- Unlock one staff account of the grant's hospital: the failed-attempt counter and the lock are cleared; nothing else changes. Unlocking an
-- account that is not locked is refused (`support_action_unchanged`) so the hospital's record shows only real fixes.
CREATE FUNCTION public.platform_support_action_unlock(p_ticket UUID, p_user UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; u RECORD; v_name TEXT; v_id UUID; v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- Reset one staff member's sign-in: every live session ends, the lock is cleared, any earlier password-reset invitation for them is
-- revoked, and a new one is opened with the SHA-256 the application chose (the link itself goes only to the person's own address,
-- clinical/support_actions.py). The invitation is recorded as made on the authority of the Administrator who granted the access (the only
-- creator 0024 allows for a password reset); this row and the audit row name the operator who acted. The answer carries the address the
-- application must send to and the expiry, never anything that opens the account. Each action answers the ticket view too (for the emails).
CREATE FUNCTION public.platform_support_action_reset_sign_in(p_ticket UUID, p_user UUID, p_token_hash BYTEA) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; g public.support_access_grants; u RECORD; v_name TEXT; v_id UUID; v_inv UUID; n INTEGER;
    v_now TIMESTAMPTZ := pg_catalog.clock_timestamp(); v_expires TIMESTAMPTZ := pg_catalog.clock_timestamp() + INTERVAL '24 hours';
    v_status TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- Change ONE allow-listed, non-clinical hospital setting (the postal address). A value that changes nothing is refused
-- (`support_action_unchanged`); an empty value clears the field.
CREATE FUNCTION public.platform_support_action_set_setting(p_ticket UUID, p_setting TEXT, p_value TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; g public.support_access_grants; r JSONB; v_name TEXT; v_id UUID; v_status TEXT; v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
    v_allowed CONSTANT TEXT[] := ARRAY['address_line1', 'address_line2', 'city', 'region', 'postal_code', 'country'];
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

REVOKE ALL ON FUNCTION public._support_action_grant(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_action_unlock(UUID, UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_action_reset_sign_in(UUID, UUID, BYTEA) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_action_set_setting(UUID, TEXT, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.platform_support_action_unlock(UUID, UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_action_reset_sign_in(UUID, UUID, BYTEA) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_action_set_setting(UUID, TEXT, TEXT) TO clinical_platform;
