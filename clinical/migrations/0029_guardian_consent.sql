-- clinical/migrations/0029_guardian_consent.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- INDIA READINESS, DPDP gap closure: consent for a CHILD (a patient under the age of majority) through a guardian
-- (docs/india_readiness/26_MINORS_AND_GUARDIANS_VERIFICATION.md; DPDP Act s.9(1); DPDP Rules 2025 Rules 10-12, in force from 13 May 2027).
--
-- WHAT. A record of WHO consented for a child and on what footing: the guardian (name, relationship), an authorisation by that guardian
-- for a consent scope, its verification (an outcome recorded by a different person, with a reference), its withdrawal, and the append-only
-- history of all of that. A consent given for a minor points at the authorisation that backs it.
--
-- WHAT IT DOES NOT DO, AND MUST NOT BE READ AS DOING. It does NOT define or invent a legally sufficient way of verifying a guardian.
-- Rule 10 requires "due diligence" that the person is an identifiable adult and the parent or lawful guardian; WHICH methods meet that
-- is a decision for the organisation with Indian counsel. So the methods an organisation accepts are DATA, set per organisation and empty
-- by default: until the organisation lists a method, no guardian authorisation can be verified and no minor's consent can be recorded
-- (fail closed). Everything the legal position could change is a column of `guardian_consent_policy_versions`: the age of majority, whether
-- verification is required, the accepted method codes, whether the verifier must differ from the recorder, an optional validity period,
-- and a mode (`enforce` | `record_only` | `off`). Each change is a new row; none is overwritten.
--
-- SHAPE. `guardians` and `guardian_authorisations` are immutable; `guardian_authorisation_events` (verified | rejected | withdrawn) is
-- append-only and carries the history; current status is derived from it. No application role can UPDATE or DELETE any of the four new
-- tables. `consents` gains one nullable column, `authorised_by`, naming the backing authorisation for a minor's consent.
--
-- ROLES. As 0027: `clinical_web` and `clinical_worker` read and insert, bound to their organisation by the tenant policy;
-- `clinical_retention` reads; `clinical_auth` carries the `auth_all` policy and no grant.
--
-- ROLLBACK: clinical/migrations_rollback/0029_guardian_consent.rollback.sql.
--
-- MIGRATION-ASSERT: to_regclass('guardians') IS NOT NULL AND to_regclass('guardian_authorisations') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('guardian_authorisation_events') IS NOT NULL AND to_regclass('guardian_consent_policy_versions') IS NOT NULL
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'guardians', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'guardian_authorisations', 'DELETE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'guardian_authorisation_events', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'guardian_consent_policy_versions', 'UPDATE')
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = 'public.consents'::regclass AND attname = 'authorised_by' AND NOT attisdropped)

CREATE TABLE guardian_consent_policy_versions (
    org_id                    UUID        NOT NULL,
    policy_id                 UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    mode                      TEXT        NOT NULL CHECK (mode IN ('enforce', 'record_only', 'off')),
    age_of_majority           INTEGER     NOT NULL CHECK (age_of_majority BETWEEN 1 AND 25),
    verification_required     BOOLEAN     NOT NULL,
    accepted_methods          TEXT[]      NOT NULL,
    require_separate_verifier BOOLEAN     NOT NULL,
    authorisation_valid_days  INTEGER     CHECK (authorisation_valid_days IS NULL OR authorisation_valid_days BETWEEN 1 AND 3650),
    legal_basis_note          TEXT        NOT NULL CHECK (char_length(legal_basis_note) <= 2000),
    set_by                    UUID        NOT NULL,
    set_at                    TIMESTAMPTZ NOT NULL,

    CONSTRAINT guardian_consent_policy_versions_org_unique UNIQUE (org_id, policy_id),
    CONSTRAINT guardian_consent_policy_versions_user_fk FOREIGN KEY (org_id, set_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX guardian_consent_policy_versions_current ON guardian_consent_policy_versions (org_id, set_at DESC);

CREATE TABLE guardians (
    org_id                  UUID        NOT NULL,
    guardian_id             UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    patient_id              UUID        NOT NULL,
    full_name               TEXT        NOT NULL CHECK (btrim(full_name) <> '' AND char_length(full_name) <= 200),
    relationship            TEXT        NOT NULL CHECK (relationship IN ('mother', 'father', 'legal_guardian', 'court_appointed_guardian', 'other_lawful_guardian')),
    contact                 TEXT        CHECK (contact IS NULL OR char_length(contact) <= 200),
    -- A REFERENCE to the evidence the organisation holds (e.g. a document register number). Never the document, never an identity number.
    identity_evidence_ref   TEXT        CHECK (identity_evidence_ref IS NULL OR char_length(identity_evidence_ref) <= 200),
    recorded_by             UUID        NOT NULL,
    recorded_at             TIMESTAMPTZ NOT NULL,

    CONSTRAINT guardians_org_unique UNIQUE (org_id, guardian_id),
    CONSTRAINT guardians_patient_fk FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT guardians_user_fk FOREIGN KEY (org_id, recorded_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX guardians_by_patient ON guardians (org_id, patient_id);

CREATE TABLE guardian_authorisations (
    org_id           UUID        NOT NULL,
    authorisation_id UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    patient_id       UUID        NOT NULL,
    guardian_id      UUID        NOT NULL,
    scope            TEXT        NOT NULL CHECK (btrim(scope) <> '' AND char_length(scope) <= 200),
    -- the verification method the guardian was put forward under: a code from the organisation's accepted list at the time
    method           TEXT        NOT NULL CHECK (btrim(method) <> '' AND char_length(method) <= 60),
    valid_until      TIMESTAMPTZ,
    recorded_by      UUID        NOT NULL,
    recorded_at      TIMESTAMPTZ NOT NULL,

    CONSTRAINT guardian_authorisations_org_unique UNIQUE (org_id, authorisation_id),
    CONSTRAINT guardian_authorisations_guardian_fk FOREIGN KEY (org_id, guardian_id) REFERENCES guardians (org_id, guardian_id),
    CONSTRAINT guardian_authorisations_patient_fk FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT guardian_authorisations_user_fk FOREIGN KEY (org_id, recorded_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX guardian_authorisations_by_patient ON guardian_authorisations (org_id, patient_id, scope);

CREATE TABLE guardian_authorisation_events (
    org_id           UUID        NOT NULL,
    event_id         UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    authorisation_id UUID        NOT NULL,
    event            TEXT        NOT NULL CHECK (event IN ('verified', 'rejected', 'withdrawn')),
    actor_id         UUID        NOT NULL,
    recorded_at      TIMESTAMPTZ NOT NULL,
    -- a reference to the verification evidence the organisation holds: required for `verified`, absent otherwise
    verification_ref TEXT        CHECK (verification_ref IS NULL OR (btrim(verification_ref) <> '' AND char_length(verification_ref) <= 200)),
    note             TEXT        NOT NULL CHECK (btrim(note) <> '' AND char_length(note) <= 2000),

    CONSTRAINT guardian_authorisation_events_ref_for_verified CHECK ((event = 'verified') = (verification_ref IS NOT NULL)),
    CONSTRAINT guardian_authorisation_events_authorisation_fk FOREIGN KEY (org_id, authorisation_id) REFERENCES guardian_authorisations (org_id, authorisation_id),
    CONSTRAINT guardian_authorisation_events_actor_fk FOREIGN KEY (org_id, actor_id) REFERENCES users (org_id, user_id)
);
-- an authorisation is judged once (verified or rejected) and withdrawn at most once
CREATE UNIQUE INDEX guardian_authorisation_judged_once ON guardian_authorisation_events (org_id, authorisation_id) WHERE event IN ('verified', 'rejected');
CREATE UNIQUE INDEX guardian_authorisation_withdrawn_once ON guardian_authorisation_events (org_id, authorisation_id) WHERE event = 'withdrawn';
CREATE INDEX guardian_authorisation_events_by_authorisation ON guardian_authorisation_events (org_id, authorisation_id, recorded_at);

ALTER TABLE consents ADD COLUMN authorised_by UUID;
ALTER TABLE consents ADD CONSTRAINT consents_authorised_by_fk
    FOREIGN KEY (org_id, authorised_by) REFERENCES guardian_authorisations (org_id, authorisation_id);

REVOKE ALL ON guardian_consent_policy_versions, guardians, guardian_authorisations, guardian_authorisation_events FROM PUBLIC;
GRANT SELECT, INSERT ON guardian_consent_policy_versions, guardians, guardian_authorisations, guardian_authorisation_events TO clinical_web, clinical_worker;
GRANT SELECT ON guardian_consent_policy_versions, guardians, guardian_authorisations, guardian_authorisation_events TO clinical_retention;

ALTER TABLE guardian_consent_policy_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE guardians                        ENABLE ROW LEVEL SECURITY;
ALTER TABLE guardian_authorisations          ENABLE ROW LEVEL SECURITY;
ALTER TABLE guardian_authorisation_events    ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON guardian_consent_policy_versions FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON guardians FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON guardian_authorisations FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON guardian_authorisation_events FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON guardian_consent_policy_versions FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON guardians FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON guardian_authorisations FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON guardian_authorisation_events FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON guardian_consent_policy_versions FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON guardians FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON guardian_authorisations FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON guardian_authorisation_events FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
