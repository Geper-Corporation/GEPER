-- clinical/migrations/0054_staff_computers.sql
--
-- HOSPITAL COMPUTERS ONLY. One table, `staff_computers`: the computers an organisation's staff may use the staff side from, kept by that
-- organisation's Administrator (`/admin/computers`). On top of the hospital network (migration 0051), staff sign-in and every staff request
-- need the browser to hold the key of one of the organisation's REGISTERED computers (clinical/staff_computers.py). A phone or a personal
-- laptop on the hospital Wi-Fi holds none. An organisation with no registered computer is in SET-UP: only its Administrators may use the
-- staff side, so they can register the first one.
--
-- A row is WAITING (an Administrator created it; `code_hash` is the SHA-256 of a one-time registration code valid until `code_expires_at`),
-- or REGISTERED (`key_hash` is the SHA-256 of the key the browser holds in its cookie; the code is spent), and either may be WITHDRAWN
-- (`removed_by` / `removed_at`). A waiting row whose code expired simply never registers. Neither a key nor a code is stored readably.
-- NOTHING IS DELETED: the table keeps which computers were allowed, by whom and when.
--
-- THE AUTHENTICATOR (`clinical_auth`) reads the columns the sign-in check and the registration with a code need, and may write only the
-- registration itself (key, spent code, time, address): a code is typed before anyone is signed in. It cannot read names' authors, add a
-- computer or withdraw one. The request and worker roles read and insert, and update only the withdrawal columns.
--
-- ROLLBACK: clinical/migrations_rollback/0054_staff_computers.rollback.sql (refuses while any computer is recorded).
--
-- MIGRATION-ASSERT: to_regclass('staff_computers') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM unnest(ARRAY['clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth']) AS r(name), unnest(ARRAY['DELETE', 'TRUNCATE']) AS p(priv) WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r.name) AND has_table_privilege(r.name, 'public.staff_computers', p.priv))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'staff_computers', 'INSERT') AND NOT has_column_privilege('clinical_web', 'staff_computers', 'key_hash', 'UPDATE')
-- MIGRATION-ASSERT: has_column_privilege('clinical_auth', 'staff_computers', 'key_hash', 'UPDATE') AND NOT has_column_privilege('clinical_auth', 'staff_computers', 'removed_at', 'UPDATE') AND NOT has_column_privilege('clinical_auth', 'staff_computers', 'added_by', 'SELECT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'staff_computers' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE staff_computers (
    org_id          UUID        NOT NULL,
    computer_id     UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    name            TEXT        NOT NULL CHECK (btrim(name) <> '' AND char_length(name) <= 200),
    key_hash        BYTEA       CHECK (key_hash IS NULL OR octet_length(key_hash) = 32),
    code_hash       BYTEA       CHECK (code_hash IS NULL OR octet_length(code_hash) = 32),
    code_expires_at TIMESTAMPTZ,
    added_by        UUID        NOT NULL,
    added_at        TIMESTAMPTZ NOT NULL,
    registered_at   TIMESTAMPTZ,
    registered_ip   INET,
    removed_by      UUID,
    removed_at      TIMESTAMPTZ,

    CONSTRAINT staff_computers_org_unique UNIQUE (org_id, computer_id),
    CONSTRAINT staff_computers_added_by_fk FOREIGN KEY (org_id, added_by) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_computers_removed_by_fk FOREIGN KEY (org_id, removed_by) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_computers_registration_whole CHECK ((key_hash IS NULL) = (registered_at IS NULL)),
    CONSTRAINT staff_computers_waiting_has_code CHECK (registered_at IS NOT NULL OR (code_hash IS NOT NULL AND code_expires_at IS NOT NULL)),
    CONSTRAINT staff_computers_code_spent CHECK (registered_at IS NULL OR code_hash IS NULL),
    CONSTRAINT staff_computers_removal_whole CHECK ((removed_by IS NULL) = (removed_at IS NULL))
);

CREATE UNIQUE INDEX staff_computers_one_key ON staff_computers (key_hash) WHERE key_hash IS NOT NULL;
CREATE UNIQUE INDEX staff_computers_one_code ON staff_computers (code_hash) WHERE code_hash IS NOT NULL;
CREATE INDEX staff_computers_active_by_org ON staff_computers (org_id) WHERE removed_at IS NULL;

REVOKE ALL ON staff_computers FROM PUBLIC;
GRANT SELECT, INSERT ON staff_computers TO clinical_web, clinical_worker;
GRANT UPDATE (removed_by, removed_at) ON staff_computers TO clinical_web, clinical_worker;
GRANT SELECT ON staff_computers TO clinical_retention;
GRANT SELECT (org_id, computer_id, name, key_hash, code_hash, code_expires_at, registered_at, removed_at) ON staff_computers TO clinical_auth;
GRANT UPDATE (key_hash, code_hash, registered_at, registered_ip) ON staff_computers TO clinical_auth;

ALTER TABLE staff_computers ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON staff_computers FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON staff_computers FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON staff_computers FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
