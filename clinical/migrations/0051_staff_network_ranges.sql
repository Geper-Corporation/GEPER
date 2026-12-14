-- clinical/migrations/0051_staff_network_ranges.sql
--
-- HOSPITAL NETWORK ONLY. One table, `staff_network_ranges`: the networks an organisation's staff may use the service from, kept by that
-- organisation's Administrator (`/admin/network-ranges`). The staff routes, staff sign-in and session opening refuse any address outside the
-- organisation's ACTIVE ranges (clinical/staff_network.py). An organisation with no active range falls back to the deployment's setup
-- networks (`CLINICAL_STAFF_SETUP_NETWORKS`), and with none of those nobody of that organisation can sign in (deny by default).
--
-- A RANGE IS RETIRED, NEVER DELETED: removing one sets `removed_by` / `removed_at` (the only columns the request role may update), so the
-- table keeps who allowed which network and when. At most one ACTIVE row per (organisation, range). A /0 network is refused here as well as
-- by the application, so no row can admit every address.
--
-- THE AUTHENTICATOR (`clinical_auth`) reads three columns (org_id, cidr, removed_at): the sign-in pre-check asks whether an address is in
-- any organisation's list BEFORE a credential is looked at, and login checks the resolved organisation's list before it mints a session.
--
-- ROLLBACK: clinical/migrations_rollback/0051_staff_network_ranges.rollback.sql (refuses while any range is recorded).
--
-- MIGRATION-ASSERT: to_regclass('staff_network_ranges') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM unnest(ARRAY['clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth']) AS r(name), unnest(ARRAY['UPDATE', 'DELETE', 'TRUNCATE']) AS p(priv) WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r.name) AND has_table_privilege(r.name, 'public.staff_network_ranges', p.priv))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'staff_network_ranges', 'INSERT')
-- MIGRATION-ASSERT: has_column_privilege('clinical_auth', 'staff_network_ranges', 'cidr', 'SELECT') AND NOT has_column_privilege('clinical_auth', 'staff_network_ranges', 'label', 'SELECT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'staff_network_ranges' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE staff_network_ranges (
    org_id          UUID        NOT NULL,
    range_id        UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    cidr            CIDR        NOT NULL CHECK (masklen(cidr) > 0),
    label           TEXT        NOT NULL CHECK (btrim(label) <> '' AND char_length(label) <= 200),
    added_by        UUID        NOT NULL,
    added_at        TIMESTAMPTZ NOT NULL,
    removed_by      UUID,
    removed_at      TIMESTAMPTZ,

    CONSTRAINT staff_network_ranges_org_unique UNIQUE (org_id, range_id),
    CONSTRAINT staff_network_ranges_added_by_fk FOREIGN KEY (org_id, added_by) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_network_ranges_removed_by_fk FOREIGN KEY (org_id, removed_by) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_network_ranges_removal_whole CHECK ((removed_by IS NULL) = (removed_at IS NULL))
);

CREATE UNIQUE INDEX staff_network_ranges_one_active ON staff_network_ranges (org_id, cidr) WHERE removed_at IS NULL;
CREATE INDEX staff_network_ranges_active_by_org ON staff_network_ranges (org_id) WHERE removed_at IS NULL;

REVOKE ALL ON staff_network_ranges FROM PUBLIC;
GRANT SELECT, INSERT ON staff_network_ranges TO clinical_web, clinical_worker;
GRANT UPDATE (removed_by, removed_at) ON staff_network_ranges TO clinical_web, clinical_worker;
GRANT SELECT ON staff_network_ranges TO clinical_retention;
GRANT SELECT (org_id, cidr, removed_at) ON staff_network_ranges TO clinical_auth;

ALTER TABLE staff_network_ranges ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON staff_network_ranges FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON staff_network_ranges FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON staff_network_ranges FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
