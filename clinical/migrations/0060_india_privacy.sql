-- clinical/migrations/0060_india_privacy.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- INDIA PRIVACY DEFAULTS (DPDP Act 2023 and the DPDP Rules 2025). PROTOTYPE DEFAULTS: a lawyer must confirm each of them before a
-- hospital relies on it (docs/india_readiness/56_INDIA_PRIVACY_DEFAULTS.md lists every default and the question it leaves open).
--
-- WHAT IT ADDS.
--   1. `data_contact_versions` (Rule 9): the business contact of the person who answers a patient's questions about the processing of
--      their data, set by the organisation's Administrator. Append-only: each change is a new row, the latest one is published.
--   2. `consents.notice_version` and `consents.notice_sha256`: the version and SHA-256 of the privacy notice the patient was shown when a
--      consent was recorded (s.5, s.6). Rows recorded before this migration read NULL: nothing is invented for them.
--   3. `patient_erasures` (s.12(3), Rule 8(2)): an approved erasure. On approval the patient's record is RESTRICTED (no new orders); the
--      identity and contact data that the law does not require is deleted no earlier than 48 hours later, by `erasure_complete_due`,
--      unless staff cancel it first. Clinical records (orders, samples, results, reports), the audit log and the breach ledger are KEPT
--      for their retention periods; the erasure row says the identity data around them was erased.
--   4. `patient_logins.guardian_id` (Rule 10): a portal login a parent or lawful guardian uses FOR A CHILD. The login stops working on the
--      child's 18th birthday and as soon as the guardian has no verified, unwithdrawn, unexpired authorisation
--      (`patient_login_guardian`). Two uniqueness rules are re-stated so that one address may hold its own login AND a guardian login
--      (one own login per address and per patient, as before; one login per guardian).
--
-- ROLES. As 0027/0029: `clinical_web` and `clinical_worker` read and insert the new tables, bound to their organisation by the tenant
-- policy; `clinical_retention` reads them; `clinical_auth` holds no grant on them and carries the `auth_all` policy. On `patient_erasures`
-- the request roles may UPDATE only the three cancellation columns: completing an erasure is done by `erasure_complete_due` alone, a
-- SECURITY DEFINER function that acts only on approved, uncancelled erasures whose 48 hours have passed. `guardian_id` on
-- `patient_logins` is readable by web, worker and the authenticator and updatable by nobody.
--
-- ROLLBACK: clinical/migrations_rollback/0060_india_privacy.rollback.sql (refuses while any erasure or guardian login is recorded).
--
-- MIGRATION-ASSERT: to_regclass('data_contact_versions') IS NOT NULL AND to_regclass('patient_erasures') IS NOT NULL
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'data_contact_versions', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'data_contact_versions', 'DELETE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'patient_erasures', 'DELETE') AND NOT has_column_privilege('clinical_web', 'patient_erasures', 'completed_at', 'UPDATE') AND has_column_privilege('clinical_web', 'patient_erasures', 'cancelled_at', 'UPDATE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('data_contact_versions', 'patient_erasures') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 2
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('data_contact_versions', 'patient_erasures') AND policyname = 'auth_all' AND 'clinical_auth' = ANY (roles)) = 2
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = 'public.consents'::regclass AND attname = 'notice_version' AND NOT attisdropped)
-- MIGRATION-ASSERT: has_column_privilege('clinical_auth', 'patient_logins', 'guardian_id', 'SELECT') AND NOT has_column_privilege('clinical_web', 'patient_logins', 'guardian_id', 'UPDATE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_web', 'public.erasure_complete_due(uuid)', 'EXECUTE') AND NOT has_function_privilege('clinical_auth', 'public.erasure_complete_due(uuid)', 'EXECUTE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_auth', 'public.patient_login_guardian(uuid, uuid, timestamp with time zone)', 'EXECUTE')

-- ── 1. the data contact (Rule 9) ──────────────────────────────────────────────────────────────────────────────────────────────

CREATE TABLE data_contact_versions (
    org_id      UUID        NOT NULL,
    version_id  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    name        TEXT        NOT NULL CHECK (btrim(name) <> '' AND char_length(name) <= 200),
    title       TEXT        NOT NULL CHECK (btrim(title) <> '' AND char_length(title) <= 200),
    email       TEXT        NOT NULL CHECK (char_length(email) BETWEEN 3 AND 320 AND email LIKE '%_@_%'),
    phone       TEXT        CHECK (phone IS NULL OR (btrim(phone) <> '' AND char_length(phone) <= 40)),
    address     TEXT        CHECK (address IS NULL OR (btrim(address) <> '' AND char_length(address) <= 1000)),
    set_by      UUID        NOT NULL,
    set_at      TIMESTAMPTZ NOT NULL,

    CONSTRAINT data_contact_versions_org_unique UNIQUE (org_id, version_id),
    CONSTRAINT data_contact_versions_org_fk FOREIGN KEY (org_id) REFERENCES organisations (org_id),
    CONSTRAINT data_contact_versions_user_fk FOREIGN KEY (org_id, set_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX data_contact_versions_current ON data_contact_versions (org_id, set_at DESC);

-- ── 2. which privacy notice a consent was given under ──────────────────────────────────────────────────────────────────────────

ALTER TABLE consents ADD COLUMN notice_version TEXT;
ALTER TABLE consents ADD COLUMN notice_sha256  TEXT;
ALTER TABLE consents ADD CONSTRAINT consents_notice_shape CHECK (
    (notice_version IS NULL) = (notice_sha256 IS NULL)
    AND (notice_version IS NULL OR (btrim(notice_version) <> '' AND char_length(notice_version) <= 40))
    AND (notice_sha256 IS NULL OR notice_sha256 ~ '^[0-9a-f]{64}$')
);

-- ── 3. approved erasures (s.12(3), Rule 8(2)) ──────────────────────────────────────────────────────────────────────────────────

CREATE TABLE patient_erasures (
    org_id                UUID        NOT NULL,
    erasure_id            UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    patient_id            UUID        NOT NULL,
    request_id            UUID        NOT NULL,
    approved_by           UUID        NOT NULL,
    approved_at           TIMESTAMPTZ NOT NULL,
    approval_note         TEXT        NOT NULL CHECK (btrim(approval_note) <> '' AND char_length(approval_note) <= 2000),
    -- Rule 8(2): the patient is told at least 48 hours before the data is erased
    delete_after          TIMESTAMPTZ NOT NULL,
    -- whether the warning was queued by e-mail as well as shown on the portal (mail is best-effort and switched off by default)
    warning_emailed       BOOLEAN     NOT NULL,
    cancelled_by          UUID,
    cancelled_at          TIMESTAMPTZ,
    cancel_reason         TEXT        CHECK (cancel_reason IS NULL OR (btrim(cancel_reason) <> '' AND char_length(cancel_reason) <= 2000)),
    completed_at          TIMESTAMPTZ,
    completed_summary     JSONB,

    CONSTRAINT patient_erasures_org_unique UNIQUE (org_id, erasure_id),
    CONSTRAINT patient_erasures_patient_fk FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT patient_erasures_request_fk FOREIGN KEY (org_id, request_id) REFERENCES data_principal_requests (org_id, request_id),
    CONSTRAINT patient_erasures_approver_fk FOREIGN KEY (org_id, approved_by) REFERENCES users (org_id, user_id),
    CONSTRAINT patient_erasures_canceller_fk FOREIGN KEY (org_id, cancelled_by) REFERENCES users (org_id, user_id),
    CONSTRAINT patient_erasures_warning_period CHECK (delete_after >= approved_at + INTERVAL '48 hours'),
    CONSTRAINT patient_erasures_cancel_whole CHECK ((cancelled_by IS NULL) = (cancelled_at IS NULL) AND (cancelled_at IS NULL) = (cancel_reason IS NULL)),
    CONSTRAINT patient_erasures_completion_whole CHECK ((completed_at IS NULL) = (completed_summary IS NULL)),
    CONSTRAINT patient_erasures_cancelled_or_completed CHECK (cancelled_at IS NULL OR completed_at IS NULL)
);
-- one erasure in force (scheduled or completed) per patient
CREATE UNIQUE INDEX patient_erasures_one_in_force ON patient_erasures (org_id, patient_id) WHERE cancelled_at IS NULL;
CREATE INDEX patient_erasures_due ON patient_erasures (org_id, delete_after) WHERE cancelled_at IS NULL AND completed_at IS NULL;

-- ── 4. a guardian's login for a child (Rule 10) ────────────────────────────────────────────────────────────────────────────────

ALTER TABLE patient_logins ADD COLUMN guardian_id UUID;
ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_guardian_fk FOREIGN KEY (org_id, guardian_id) REFERENCES guardians (org_id, guardian_id);
-- the two uniqueness rules, re-stated with the guardian: unchanged for own logins (guardian_id NULL, and NULLS NOT DISTINCT keeps one own
-- login per address and per patient), and one login per guardian of a child
ALTER TABLE patient_logins DROP CONSTRAINT patient_logins_org_email_unique;
ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_org_email_unique UNIQUE NULLS NOT DISTINCT (org_id, email, guardian_id);
ALTER TABLE patient_logins DROP CONSTRAINT patient_logins_one_per_patient;
ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_one_per_patient UNIQUE NULLS NOT DISTINCT (org_id, patient_id, guardian_id);
GRANT SELECT (guardian_id) ON patient_logins TO clinical_web, clinical_worker, clinical_auth;
REVOKE UPDATE (guardian_id) ON patient_logins FROM clinical_web, clinical_worker;

-- ── grants and row-level security on the new tables ───────────────────────────────────────────────────────────────────────────

REVOKE ALL ON data_contact_versions, patient_erasures FROM PUBLIC;
GRANT SELECT, INSERT ON data_contact_versions, patient_erasures TO clinical_web, clinical_worker;
GRANT UPDATE (cancelled_by, cancelled_at, cancel_reason) ON patient_erasures TO clinical_web, clinical_worker;
GRANT SELECT ON data_contact_versions, patient_erasures TO clinical_retention;

ALTER TABLE data_contact_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE patient_erasures      ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON data_contact_versions FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON patient_erasures FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON data_contact_versions FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON patient_erasures FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON data_contact_versions FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON patient_erasures FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── the guardian login check (sign-in and every portal request) ────────────────────────────────────────────────────────────────
-- One row for a guardian's login, none for a patient's own. `usable` is true only while (a) the guardian holds an authorisation for this
-- child that is VERIFIED, not withdrawn and not expired at `p_at`, and (b) the child is under 18 on the organisation's local date
-- (Rule 10: a child is a person under 18; the organisation's time zone, else India's). `until` is the last day the login works.
-- A definer function because the authenticator holds no privilege on patients or on the guardian tables, by design (VF-14).
CREATE FUNCTION public.patient_login_guardian(p_login UUID, p_org UUID, p_at TIMESTAMPTZ)
RETURNS TABLE (guardian_id UUID, guardian_name TEXT, relationship TEXT, child_first_name TEXT, until DATE, usable BOOLEAN)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE l RECORD; g RECORD; v_today DATE; v_adult DATE; v_until DATE; v_found BOOLEAN; v_open BOOLEAN; v_valid TIMESTAMPTZ;
BEGIN
    SELECT x.patient_id, x.guardian_id AS gid INTO l FROM public.patient_logins x WHERE x.patient_login_id = p_login AND x.org_id = p_org;
    IF NOT FOUND OR l.gid IS NULL THEN
        RETURN;
    END IF;
    SELECT gd.full_name, gd.relationship AS rel, p.name AS child_name, p.dob, coalesce(o.timezone, 'Asia/Kolkata') AS zone INTO g
      FROM public.guardians gd
      JOIN public.patients p ON p.patient_id = gd.patient_id AND p.org_id = gd.org_id
      JOIN public.organisations o ON o.org_id = gd.org_id
     WHERE gd.guardian_id = l.gid AND gd.org_id = p_org AND gd.patient_id = l.patient_id;
    IF NOT FOUND THEN
        RETURN QUERY SELECT l.gid, NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::DATE, FALSE;
        RETURN;
    END IF;
    v_today := (p_at AT TIME ZONE g.zone)::date;
    v_adult := (g.dob + INTERVAL '18 years')::date;
    SELECT count(*) > 0, coalesce(bool_or(a.valid_until IS NULL), false), max(a.valid_until) INTO v_found, v_open, v_valid
      FROM public.guardian_authorisations a
     WHERE a.org_id = p_org AND a.patient_id = l.patient_id AND a.guardian_id = l.gid
       AND (a.valid_until IS NULL OR a.valid_until > p_at)
       AND EXISTS (SELECT 1 FROM public.guardian_authorisation_events e
                    WHERE e.org_id = a.org_id AND e.authorisation_id = a.authorisation_id AND e.event = 'verified')
       AND NOT EXISTS (SELECT 1 FROM public.guardian_authorisation_events e
                        WHERE e.org_id = a.org_id AND e.authorisation_id = a.authorisation_id AND e.event = 'withdrawn');
    v_until := v_adult - 1;
    IF v_found AND NOT v_open AND v_valid IS NOT NULL THEN
        v_until := LEAST(v_until, (v_valid AT TIME ZONE g.zone)::date);
    END IF;
    RETURN QUERY SELECT l.gid, g.full_name, g.rel, split_part(btrim(g.child_name), ' ', 1), v_until, (v_found AND v_today < v_adult);
END;
$$;

-- ── completing due erasures ────────────────────────────────────────────────────────────────────────────────────────────────────
-- For each erasure of organisation `p_org` that is approved, not cancelled, not completed and whose `delete_after` has passed (on the
-- DATABASE clock: a caller cannot bring the time forward): every portal login of the patient (their own and any guardian's) loses its
-- address, mobile number and password and is disabled; every portal session is ended and its device and network address blanked; the
-- contact details recorded for the patient's guardians are blanked; the erasure is marked completed; the patient's erasure request is
-- resolved on the approver's authority (if it is still open); and one audit row is written per erasure. NOTHING CLINICAL IS TOUCHED.
-- Callable by the request, worker and retention roles; a bound caller may only name its own organisation.
CREATE FUNCTION public.erasure_complete_due(p_org UUID) RETURNS TABLE (erasure_id UUID, patient_id UUID)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_bound UUID := public.bound_tenant(); e RECORD; n_logins INTEGER; n_sessions INTEGER; n_guardians INTEGER; v_summary JSONB;
BEGIN
    IF v_bound IS NOT NULL AND v_bound <> p_org THEN
        RAISE EXCEPTION 'erasure_complete_due: this transaction is bound to another organisation' USING ERRCODE = '42501';
    END IF;
    IF v_bound IS NULL AND session_user::text IN ('clinical_web', 'clinical_worker', 'clinical_retention') THEN
        RAISE EXCEPTION 'erasure_complete_due: bind the organisation first' USING ERRCODE = '42501';
    END IF;
    FOR e IN
        SELECT x.erasure_id, x.patient_id, x.request_id, x.approved_by FROM public.patient_erasures x
         WHERE x.org_id = p_org AND x.cancelled_at IS NULL AND x.completed_at IS NULL AND x.delete_after <= pg_catalog.now()
         ORDER BY x.delete_after, x.erasure_id
    LOOP
        -- lock the row and look again: a cancellation (or another run) that got there first wins
        PERFORM 1 FROM public.patient_erasures x
          WHERE x.org_id = p_org AND x.erasure_id = e.erasure_id AND x.cancelled_at IS NULL AND x.completed_at IS NULL FOR UPDATE;
        IF NOT FOUND THEN
            CONTINUE;
        END IF;
        UPDATE public.patient_sessions s
           SET terminated_at = coalesce(s.terminated_at, pg_catalog.now()),
               terminated_by = coalesce(s.terminated_by, s.patient_login_id),
               ip_address = NULL, user_agent = NULL
         WHERE s.org_id = p_org AND s.patient_id = e.patient_id;
        GET DIAGNOSTICS n_sessions = ROW_COUNT;
        UPDATE public.patient_logins x
           SET email = 'erased-' || x.patient_login_id::text || '@erased.invalid',
               password_hash = public.crypt(public.gen_random_uuid()::text, public.gen_salt('bf', 8)),
               password_reset_required = TRUE, disabled = TRUE, failed_login_attempts = 0, locked_until = NULL,
               phone = NULL, phone_verified_at = NULL, updated_at = pg_catalog.now()
         WHERE x.org_id = p_org AND x.patient_id = e.patient_id;
        GET DIAGNOSTICS n_logins = ROW_COUNT;
        UPDATE public.guardians g SET contact = NULL WHERE g.org_id = p_org AND g.patient_id = e.patient_id AND g.contact IS NOT NULL;
        GET DIAGNOSTICS n_guardians = ROW_COUNT;
        v_summary := jsonb_build_object('portal_logins_erased', n_logins, 'portal_sessions_cleared', n_sessions,
                                        'guardian_contacts_erased', n_guardians);
        UPDATE public.patient_erasures x SET completed_at = pg_catalog.now(), completed_summary = v_summary
         WHERE x.org_id = p_org AND x.erasure_id = e.erasure_id;
        IF NOT EXISTS (SELECT 1 FROM public.data_principal_request_events q
                        WHERE q.org_id = p_org AND q.request_id = e.request_id AND q.event IN ('resolved', 'rejected')) THEN
            INSERT INTO public.data_principal_request_events (org_id, event_id, request_id, event, actor_id, recorded_at, note)
            VALUES (p_org, public.gen_random_uuid(), e.request_id, 'resolved', e.approved_by, pg_catalog.now(),
                    'Your sign-in details and contact details have been deleted. Your medical test records are kept for as long as the law requires.');
        END IF;
        INSERT INTO public.audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details)
        VALUES (p_org, NULL, pg_catalog.now(), 'System', 'patient_erasure_completed', 'patient', e.patient_id::text, 'success',
                v_summary || jsonb_build_object('erasure_id', e.erasure_id::text, 'source', 'erasure_complete_due'));
        erasure_id := e.erasure_id;
        patient_id := e.patient_id;
        RETURN NEXT;
    END LOOP;
END;
$$;

-- the retention run's work list: the organisations that have an erasure due now (organisation ids only)
CREATE FUNCTION public.erasure_due_organisations() RETURNS TABLE (org_id UUID)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT DISTINCT x.org_id FROM public.patient_erasures x
     WHERE x.cancelled_at IS NULL AND x.completed_at IS NULL AND x.delete_after <= pg_catalog.now()
     ORDER BY x.org_id
$$;

REVOKE ALL ON FUNCTION public.patient_login_guardian(UUID, UUID, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.erasure_complete_due(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.erasure_due_organisations() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.patient_login_guardian(UUID, UUID, TIMESTAMPTZ) TO clinical_web, clinical_worker, clinical_auth;
GRANT EXECUTE ON FUNCTION public.erasure_complete_due(UUID) TO clinical_web, clinical_worker, clinical_retention;
GRANT EXECUTE ON FUNCTION public.erasure_due_organisations() TO clinical_retention;
