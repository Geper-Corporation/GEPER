-- clinical/schema.sql
-- ────────────────────
-- Clinical platform, Phase 1: identity.
--
-- Organisations, users, role assignments, sessions, audit log. No endpoints,
-- no request handling -- this file and data_access.py are the whole of the
-- identity layer.
--
-- THE ISOLATION RULE THIS SCHEMA EXISTS TO SUPPORT: a query without an
-- organisation scope must be structurally impossible to construct, not a
-- WHERE clause someone remembers. SQL alone cannot deliver that -- any
-- SELECT can omit a predicate. What this schema contributes is the half that
-- IS structural: every org-scoped row carries org_id, and every foreign key
-- into users is COMPOSITE on (user_id, org_id), so a row cannot reference a
-- user in a different organisation even if the application tries. The other
-- half lives in data_access.py, whose session object carries the org and
-- which offers no raw-query path; see its module docstring, and
-- tests/test_identity.py::TestStructuralIsolation for the test that fails if
-- one is introduced.
--
-- Postgres. Requires the pgcrypto extension for gen_random_uuid().

CREATE EXTENSION IF NOT EXISTS pgcrypto;


-- ─── organisations ──────────────────────────────────────────────────────────

CREATE TABLE organisations (
    org_id      UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT        NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL,
    -- Deactivation, not deletion: an organisation that stops using the
    -- platform must not be removed, because every audit_log row that names it
    -- would lose its referent and the audit chain is the thing we are least
    -- allowed to break.
    disabled    BOOLEAN     NOT NULL DEFAULT FALSE
);


-- ─── users ──────────────────────────────────────────────────────────────────

CREATE TABLE users (
    user_id                 UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id                  UUID        NOT NULL REFERENCES organisations (org_id),

    email                   TEXT        NOT NULL,

    -- ─── signing identity (R10, human ruling 2026-09-13) ────────────────────
    --
    -- A clinical report shows the signing clinician's NAME, REGISTRATION
    -- NUMBER and HOSPITAL. Before these three columns the user record held an
    -- email address and nothing else, so all three were typed in by hand at
    -- sign-off time (geper/review/signoff.py::approve's --clinician-name /
    -- --reg-number / --hospital) with nothing tying the printed identity to
    -- the account that signed. A report could therefore show any identity at
    -- all, including a colleague's, and the record could not contradict it.
    --
    -- NULLABLE, DELIBERATELY. Not every user signs reports: system accounts
    -- (is_system_account) never do, and an Auditor or Administrator has no
    -- registration number to record. Making these NOT NULL would force a
    -- fabricated value onto every such account, which is the opposite of the
    -- guarantee. The gate is at the point of USE instead --
    -- data_access.py::get_signing_identity refuses an incomplete identity
    -- rather than the schema refusing an incomplete row.
    full_name               TEXT,
    -- NO FORMAT CONSTRAINT, and this is a decision rather than an omission.
    -- Indian registration numbers are issued per state medical council with
    -- no single national format (NMC/SMC numbers vary in length, prefix and
    -- punctuation), so any regex here would refuse valid registrations --
    -- refusing a real clinician's real number is a worse failure than storing
    -- one that is merely well-formed-looking. Non-empty and trimmed is
    -- enforced by data_access.py::set_clinician_identity; correctness against
    -- the issuing council is a verification step this platform does not
    -- perform and does not claim to.
    registration_number     TEXT,
    hospital                TEXT,

    -- bcrypt. The column holds the full modular-crypt string (algorithm,
    -- cost, salt, digest), so the cost factor can be raised later and old
    -- hashes still verify.
    password_hash           TEXT        NOT NULL,
    -- No expiry policy is implemented and none is intended (NIST SP 800-63B
    -- advises against routine rotation). This column exists because after a
    -- suspected compromise the question "which passwords predate the
    -- incident" has to be answerable, and it cannot be reconstructed later.
    password_changed_at     TIMESTAMPTZ NOT NULL,
    password_reset_required BOOLEAN     NOT NULL DEFAULT FALSE,

    -- TOTP shared secret, encrypted at rest by the application before it ever
    -- reaches this column. Encrypted rather than hashed, deliberately and
    -- unlike the backup codes below: TOTP verification needs the original
    -- secret to recompute the code, so a one-way hash would make the scheme
    -- unimplementable. NULL until an administrator enrols the user.
    totp_secret             TEXT,
    totp_enrolled_at        TIMESTAMPTZ,

    -- w164 (migration 0006): THE REPLAY GUARD, and it is the only place
    -- one-time use of a TOTP code can live. A code is valid for its whole
    -- 30-second step -- three steps, with the one-step skew allowance
    -- data_access.py::TOTP_WINDOW_STEPS carries -- so refusing a code that has
    -- already been accepted means REMEMBERING which step was spent. RFC 6238
    -- 5.2: "the verifier MUST NOT accept the second attempt of the OTP
    -- generated for the same time-step".
    --
    -- THE STEP NUMBER, NOT THE CODE. Storing the last accepted code would
    -- store a credential and would be weaker besides: it refuses only the code
    -- it saw, so the PREVIOUS step's code -- still inside the window and still
    -- arithmetically valid -- would be admitted after it. A step counter is
    -- monotonic, so everything at or before the last accepted step is refused
    -- at once. BIGINT because a step is unix_seconds/30, which leaves INTEGER
    -- in 2038.
    --
    -- NULL means "no code has been accepted yet". enrol_totp sets it back to
    -- NULL, so a new authenticator does not inherit the old one's spent steps.
    totp_last_used_step     BIGINT,

    -- Reset to 0 only by a successful login BY THIS USER (data_access.py::
    -- login). Per-user by construction, so one account's successful login
    -- cannot clear another account's counter -- an attacker holding one valid
    -- credential cannot keep a second account permanently unlocked.
    failed_login_attempts   INTEGER     NOT NULL DEFAULT 0,
    locked_until            TIMESTAMPTZ,

    -- Offboarding without deletion, same reason as organisations.disabled: a
    -- deleted clinician would orphan every audit row and every role
    -- assignment that names them.
    disabled                BOOLEAN     NOT NULL DEFAULT FALSE,

    -- System account flag. System accounts:
    -- - Cannot log in via login() (authentication blocked)
    -- - Can only be used as submission principal via _create_system_session
    -- - Have role "System" with minimal privileges
    -- One system account per organisation for automatic submission actions.
    is_system_account       BOOLEAN     NOT NULL DEFAULT FALSE,

    created_at              TIMESTAMPTZ NOT NULL,
    updated_at              TIMESTAMPTZ NOT NULL,

    CONSTRAINT users_org_email_unique UNIQUE (org_id, email),

    -- DO NOT REMOVE THIS AS REDUNDANT. It is redundant as a uniqueness
    -- statement -- user_id is already the primary key, so (org_id, user_id)
    -- cannot repeat. It is NOT redundant structurally: Postgres will only
    -- accept a composite FOREIGN KEY that references a set of columns
    -- carrying a matching UNIQUE (or PRIMARY KEY) constraint. Every composite
    -- FK below -- role_assignments, sessions, totp_backup_codes -- references
    -- (user_id, org_id) and depends on this line existing. Drop it and those
    -- three foreign keys fail to create, taking the structural org isolation
    -- with them.
    CONSTRAINT users_org_user_unique  UNIQUE (org_id, user_id)
);

CREATE INDEX users_org_disabled ON users (org_id, disabled);

-- One registration number, one clinician, within an organisation (R10). Two
-- accounts claiming the same registration number would make the identity a
-- report prints ambiguous about WHICH account signed, which is the whole
-- property these columns exist to establish. PARTIAL: NULL is the ordinary
-- state for every account that does not sign (see the column comments), and a
-- plain UNIQUE would be satisfied by unlimited NULLs anyway -- the WHERE makes
-- that explicit rather than incidental. Scoped to org_id, not global: the
-- platform is multi-tenant and one clinician legitimately holding accounts in
-- two organisations must not be blocked by the other tenant's row, which would
-- also leak the existence of that row across the isolation boundary.
CREATE UNIQUE INDEX users_org_registration_number_unique
    ON users (org_id, registration_number)
    WHERE registration_number IS NOT NULL;


-- ─── totp_backup_codes ──────────────────────────────────────────────────────
--
-- One row per code rather than an array column on users, because a code has
-- to be individually MARKED USED and never read back. An encrypted array
-- would be recoverable in full by anyone who can decrypt it; a bcrypt hash
-- per row is verified by comparison and reveals nothing, and used_at gives
-- the single-use property a place to live.

CREATE TABLE totp_backup_codes (
    code_id     UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID        NOT NULL,
    org_id      UUID        NOT NULL,
    -- bcrypt, exactly as password_hash. Never reversible, never displayed
    -- again after the one moment of issue.
    code_hash   TEXT        NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ,

    CONSTRAINT totp_backup_codes_user_fk
        FOREIGN KEY (user_id, org_id) REFERENCES users (user_id, org_id)
);

-- Partial index: verification only ever scans the unused codes for one user.
CREATE INDEX totp_backup_codes_unused
    ON totp_backup_codes (user_id, org_id)
    WHERE used_at IS NULL;


-- ─── role_assignments ───────────────────────────────────────────────────────

CREATE TABLE role_assignments (
    assignment_id UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id       UUID        NOT NULL,
    org_id        UUID        NOT NULL,
    role          TEXT        NOT NULL,

    assigned_by   UUID        NOT NULL,
    assigned_at   TIMESTAMPTZ NOT NULL,
    -- ISO 15189 7.4.1.5 c) requires that the identity of the person who
    -- reviewed and authorised a report be retrievable. An Approver whose
    -- authority rests on an unauthenticated string does not satisfy that, so
    -- the qualification basis on which the role was granted is recorded here
    -- and the CHECK below refuses an Approver assignment without one.
    basis         TEXT,

    revoked_at    TIMESTAMPTZ,
    revoked_by    UUID,

    CONSTRAINT role_assignments_role_known CHECK (
        role IN ('Orderer', 'Lab technician', 'Interpreter',
                 'Approver', 'Administrator', 'Auditor', 'System')
    ),
    CONSTRAINT role_assignments_approver_needs_basis CHECK (
        role <> 'Approver' OR basis IS NOT NULL
    ),
    CONSTRAINT role_assignments_revocation_complete CHECK (
        (revoked_at IS NULL) = (revoked_by IS NULL)
    ),

    -- The composite FK is the org isolation. A role assignment cannot name a
    -- user from a different organisation: (user_id, org_id) must exist as a
    -- pair on users. A plain FK on user_id alone would let an application bug
    -- grant an org_b user a role inside org_a.
    CONSTRAINT role_assignments_user_fk
        FOREIGN KEY (user_id, org_id) REFERENCES users (user_id, org_id),

    -- Migration 0013 (DBP-32). The two actor columns name a user OF THIS
    -- organisation, in the shape every created_by / tombstoned_by here has.
    CONSTRAINT role_assignments_assigned_by_user_fk
        FOREIGN KEY (org_id, assigned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT role_assignments_revoked_by_user_fk
        FOREIGN KEY (org_id, revoked_by) REFERENCES users (org_id, user_id)
);

-- Active assignments only: the read path always filters revoked_at IS NULL.
CREATE INDEX role_assignments_active
    ON role_assignments (org_id, user_id, role)
    WHERE revoked_at IS NULL;


-- ─── sessions ───────────────────────────────────────────────────────────────
--
-- Server-side, not a stateless token. A signed JWT cannot be revoked before
-- its own expiry, and an administrator must be able to end a session now --
-- so the row is the session and deleting the client's copy is not what ends
-- it.

CREATE TABLE sessions (
    session_id           UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id              UUID        NOT NULL,
    org_id               UUID        NOT NULL,

    created_at           TIMESTAMPTZ NOT NULL,
    -- Absolute ceiling, 24 hours from creation, never extended by activity.
    expires_at           TIMESTAMPTZ NOT NULL,
    -- Idle window, refreshed on each validated request. The realistic risk is
    -- a workstation left logged in overnight in a shared clinical area, which
    -- a 24-hour absolute cap alone does nothing about.
    -- Expiry at exactly the timeout: >= comparison.
    last_activity_at     TIMESTAMPTZ NOT NULL,
    idle_timeout_minutes INTEGER     NOT NULL DEFAULT 30,

    terminated_at        TIMESTAMPTZ,
    terminated_by        UUID,

    ip_address           INET,
    user_agent           TEXT,

    CONSTRAINT sessions_termination_complete CHECK (
        (terminated_at IS NULL) = (terminated_by IS NULL)
    ),
    CONSTRAINT sessions_user_fk
        FOREIGN KEY (user_id, org_id) REFERENCES users (user_id, org_id),
    -- Migration 0013 (DBP-32). A session is ended by a user of its own
    -- organisation. (patient_sessions.terminated_by is NOT keyed: it holds a
    -- patient_login_id on self-logout and a staff user_id on administrative
    -- disable, so no single FK is true of both.)
    CONSTRAINT sessions_terminated_by_user_fk
        FOREIGN KEY (org_id, terminated_by) REFERENCES users (org_id, user_id)
);

CREATE INDEX sessions_live
    ON sessions (org_id, user_id)
    WHERE terminated_at IS NULL;


-- ─── audit_log ──────────────────────────────────────────────────────────────

CREATE TABLE audit_log (
    log_id     BIGSERIAL   PRIMARY KEY,

    -- NULLABLE, and NOT foreign-keyed, on purpose. A failed authentication
    -- against an organisation identifier that does not exist is precisely the
    -- event most worth recording, and an FK would reject the insert and lose
    -- it -- the audit would fall silent exactly when someone is probing. Same
    -- reasoning for user_id: a login attempt against an unknown address must
    -- still leave a trace. What was submitted goes in `details`.
    org_id     UUID,
    user_id    UUID,

    "timestamp" TIMESTAMPTZ NOT NULL,
    actor_role TEXT,

    action          TEXT NOT NULL,
    resource_type   TEXT,
    resource_id     TEXT,
    outcome         TEXT,

    details    JSONB       NOT NULL DEFAULT '{}'::jsonb,
    ip_address INET
);

CREATE INDEX audit_org_user           ON audit_log (org_id, user_id, "timestamp");
CREATE INDEX audit_action_timestamp   ON audit_log (action, "timestamp");
CREATE INDEX audit_outcome_timestamp  ON audit_log (outcome, "timestamp");

-- Migration 0013 (DBP-32; the same index DBP-02 asks for). `read_audit`'s keyset
-- order within one organisation: ("timestamp", log_id). On a database that
-- already holds audit rows the OPERATOR builds it CONCURRENTLY first and the
-- migration adopts it; a fresh database builds it here on an empty table.
CREATE INDEX audit_org_timestamp      ON audit_log (org_id, "timestamp", log_id);


-- ─── Phase 3: Clinical domain (patients, consents, orders, samples) ──────────

CREATE TABLE patients (
    patient_id      UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id          UUID        NOT NULL REFERENCES organisations (org_id),
    name            TEXT        NOT NULL,
    dob             DATE        NOT NULL,
    sex             TEXT        NOT NULL CHECK (sex IN ('M', 'F', 'O', 'U')),
    created_at      TIMESTAMPTZ NOT NULL,
    disabled        BOOLEAN     NOT NULL DEFAULT FALSE,

    CONSTRAINT patients_org_patient_unique UNIQUE (org_id, patient_id)
);

CREATE INDEX patients_org ON patients (org_id);


CREATE TABLE external_identifiers (
    identifier_id   UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    patient_id      UUID        NOT NULL,
    org_id          UUID        NOT NULL,
    id_type         TEXT        NOT NULL,
    id_value        TEXT        NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL,

    CONSTRAINT external_identifiers_patient_fk
        FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id)
);

CREATE UNIQUE INDEX external_identifiers_unique
    ON external_identifiers (org_id, id_type, id_value);


-- ─── patient portal identity (w130) ─────────────────────────────────────────
--
-- A PATIENT IS A PRINCIPAL, AND IT IS NOT A `users` ROW. Not because of roles
-- -- a roleless `users` row is legal and is what create_user produces -- but
-- because of what a `users` row is STRUCTURALLY ELIGIBLE for. Counted at
-- ca183d3, BEFORE this table existed: `REFERENCES users` occurred 22 times in
-- this file (patient_logins_enroller_fk below is the twenty-third, and it is
-- correctly a staff reference -- the enroller IS staff). Nineteen of the
-- twenty-two are clinical-record actor columns, including reports.created_by and
-- reports.approver_id. A patient placed in `users` is a database-legal report
-- approver, and the only thing refusing it would be a Python check -- the
-- exact shape this schema records as a defect elsewhere (see the note on
-- users_org_user_unique above, which spends seven lines explaining that a
-- structural guarantee must not be downgraded to a remembered one).
--
-- A separate principal table makes "a patient cannot approve a report"
-- INEXPRESSIBLE rather than merely unwritten. That is the guarantee shape
-- this schema already uses for tenancy, applied to a second question.
--
-- NO ROLE IS ADDED. ROLES, role_assignments_role_known and _require_role are
-- untouched by these two tables; a patient holds no role assignment and
-- cannot, because role_assignments.user_id is a composite FK to `users`.

CREATE TABLE patient_logins (
    patient_login_id        UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    patient_id              UUID        NOT NULL,
    org_id                  UUID        NOT NULL,

    email                   TEXT        NOT NULL,
    -- bcrypt, the same modular-crypt string users.password_hash holds, written
    -- by the same hasher. No second credential format was introduced.
    password_hash           TEXT        NOT NULL,
    password_changed_at     TIMESTAMPTZ NOT NULL,
    password_reset_required BOOLEAN     NOT NULL DEFAULT FALSE,

    -- Same lockout policy as users: the counter and the ceiling are the same
    -- columns under the same names, read by the same constants
    -- (MAX_FAILED_LOGIN_ATTEMPTS, LOCKOUT_MINUTES).
    failed_login_attempts   INTEGER     NOT NULL DEFAULT 0,
    locked_until            TIMESTAMPTZ,

    disabled                BOOLEAN     NOT NULL DEFAULT FALSE,

    -- WHICH STAFF PRINCIPAL ISSUED THIS CREDENTIAL. Enrolment is a staff act
    -- (no self-registration), so the record of who performed it belongs on the
    -- row. Composite FK, so the enroller cannot be from another organisation.
    enrolled_by             UUID        NOT NULL,

    created_at              TIMESTAMPTZ NOT NULL,
    updated_at              TIMESTAMPTZ NOT NULL,

    -- The link to the clinical record, and the whole point of the table. The
    -- composite FK makes a credential for a patient in ANOTHER organisation
    -- inexpressible, exactly as role_assignments_user_fk does for staff.
    CONSTRAINT patient_logins_patient_fk
        FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT patient_logins_enroller_fk
        FOREIGN KEY (enrolled_by, org_id) REFERENCES users (user_id, org_id),

    CONSTRAINT patient_logins_org_email_unique UNIQUE (org_id, email),

    -- EXACTLY ONE PATIENT PER LOGIN, AND ONE LOGIN PER PATIENT. The second
    -- half is a DECISION, not a default: proxy and guardian access (a child, an
    -- adult without capacity) would relax it, and the schema already knows
    -- minors exist (retention_days_minor). Relaxing it is a ruling, and until
    -- one is made this constraint is what stops a second credential appearing
    -- for a patient without anybody deciding that it should.
    CONSTRAINT patient_logins_one_per_patient UNIQUE (org_id, patient_id),

    -- DO NOT REMOVE THIS AS REDUNDANT -- the same reasoning as
    -- users_org_user_unique above, and for the same reason. patient_sessions'
    -- composite FK references (patient_login_id, org_id) and Postgres will only
    -- accept a composite FOREIGN KEY against a matching UNIQUE constraint.
    -- Drop this line and that foreign key fails to create, taking the
    -- structural org isolation of every patient session with it.
    CONSTRAINT patient_logins_org_login_unique UNIQUE (org_id, patient_login_id)
);

CREATE INDEX patient_logins_org_patient ON patient_logins (org_id, patient_id);


-- Mirrors `sessions` column for column and policy for policy: the same 24-hour
-- absolute cap that activity never extends, the same 30-minute idle window
-- refreshed per validated request with the same inclusive boundary, the same
-- server-side termination, the same ip_address/user_agent.
--
-- A SEPARATE TABLE RATHER THAN A NULLABLE COLUMN ON `sessions`, deliberately.
-- The rejected alternative was patient_login_id nullable on sessions with an
-- XOR check: it needs ALTER TABLE ... DROP NOT NULL on a live table whose
-- composite FK is load-bearing, it makes Session.user_id optional in a layer
-- that writes session.user_id as created_by/recorded_by in roughly thirty
-- statements, and one table invites one session_valid() returning a union of
-- two principal kinds -- which is the dependency-widening that this whole
-- design exists to refuse.
--
-- THE TWO SESSION ID SPACES ARE DIFFERENT TABLES. A staff session id presented
-- to the portal is simply not found, and a patient session id presented to the
-- staff dependency is simply not found. That separation is structural, not
-- checked.

CREATE TABLE patient_sessions (
    session_id           UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    patient_login_id     UUID        NOT NULL,
    org_id               UUID        NOT NULL,

    -- DENORMALISED ON PURPOSE, AND IT IS THE SECOND AXIS OF ISOLATION.
    -- patient_id is derivable by joining patient_logins, but it is carried
    -- here for the same reason sessions carries org_id: every patient-facing
    -- statement binds it FROM THE SESSION and never from a caller argument,
    -- and a value that has to be fetched before it can be bound is a value
    -- somebody will eventually pass in instead. The composite FK below plus
    -- patient_logins_one_per_patient keep it from disagreeing with the login.
    patient_id           UUID        NOT NULL,

    created_at           TIMESTAMPTZ NOT NULL,
    expires_at           TIMESTAMPTZ NOT NULL,
    last_activity_at     TIMESTAMPTZ NOT NULL,
    idle_timeout_minutes INTEGER     NOT NULL DEFAULT 30,

    terminated_at        TIMESTAMPTZ,
    terminated_by        UUID,

    ip_address           INET,
    user_agent           TEXT,

    CONSTRAINT patient_sessions_termination_complete CHECK (
        (terminated_at IS NULL) = (terminated_by IS NULL)
    ),
    CONSTRAINT patient_sessions_login_fk
        FOREIGN KEY (patient_login_id, org_id)
        REFERENCES patient_logins (patient_login_id, org_id),
    -- The carried patient_id is held to the patients table by the same
    -- composite FK every other patient reference in this schema uses, so a
    -- session cannot carry a patient from another organisation even if the
    -- application tried to write one.
    CONSTRAINT patient_sessions_patient_fk
        FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id)
);

CREATE INDEX patient_sessions_live
    ON patient_sessions (org_id, patient_login_id)
    WHERE terminated_at IS NULL;



CREATE TABLE consents (
    consent_id      UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    patient_id      UUID        NOT NULL,
    org_id          UUID        NOT NULL,
    scope           TEXT        NOT NULL,
    recorded_by     UUID        NOT NULL,
    recorded_at     TIMESTAMPTZ NOT NULL,
    withdrawn_at    TIMESTAMPTZ,
    withdrawn_by    UUID,
    superseded_by   UUID,

    CONSTRAINT consents_withdrawal_complete CHECK (
        (withdrawn_at IS NULL) = (withdrawn_by IS NULL)
    ),
    CONSTRAINT consents_patient_fk
        FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT consents_superseded_fk
        FOREIGN KEY (superseded_by, org_id) REFERENCES consents (consent_id, org_id),
    CONSTRAINT consents_org_unique UNIQUE (org_id, consent_id),
    -- Migration 0013 (DBP-32): the recording and withdrawing actors are users
    -- of this organisation.
    CONSTRAINT consents_recorded_by_user_fk
        FOREIGN KEY (org_id, recorded_by) REFERENCES users (org_id, user_id),
    CONSTRAINT consents_withdrawn_by_user_fk
        FOREIGN KEY (org_id, withdrawn_by) REFERENCES users (org_id, user_id)
);

CREATE INDEX consents_patient_active
    ON consents (org_id, patient_id)
    WHERE withdrawn_at IS NULL AND superseded_by IS NULL;

-- Migration 0011 (Stage 1B). The index the consent rule's "latest consent" lookup needs: for an order,
-- the patient's newest consent for its scope (WHERE org_id, patient_id, scope ORDER BY recorded_at DESC,
-- consent_id DESC LIMIT 1), INCLUDING withdrawn and superseded rows, which the partial index above omits.
-- A performance object only: it changes no answer. A fresh database builds it here on an empty table; an
-- existing one gets it from the operator (built concurrently) and the migration adopts it after validating
-- it. ONE definition: clinical/migrations/0011_consents_patient_scope_latest.sql carries the same statement
-- and test_w126m_schema_equivalence.py compares the two. Keys 1-3 ascending, keys 4-5 descending
-- (DESC defaults to NULLS FIRST), plain non-unique B-tree, default operator classes.
CREATE INDEX consents_patient_scope_latest
    ON consents (org_id, patient_id, scope, recorded_at DESC, consent_id DESC);


CREATE TABLE tests (
    test_id         UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id          UUID        NOT NULL REFERENCES organisations (org_id),
    name            TEXT        NOT NULL,
    cdsco_class     TEXT,
    assembly        TEXT        NOT NULL,
    status          TEXT        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retired')),
    approved_at     TIMESTAMPTZ,
    approved_by     UUID,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Migration 0007. The target of orders_test_org_fk below: a foreign key
    -- must reference a unique key, and test_id alone is the primary key.
    CONSTRAINT tests_id_org_unique UNIQUE (test_id, org_id),

    -- Migration 0013 (DBP-32): the approving administrator is a user of this
    -- organisation.
    CONSTRAINT tests_approved_by_user_fk
        FOREIGN KEY (org_id, approved_by) REFERENCES users (org_id, user_id)
);

CREATE INDEX tests_org ON tests (org_id);

-- Migration 0008. Two ACTIVE tests in one organisation may not share a name
-- (case-insensitively); a retired test releases its name.
CREATE UNIQUE INDEX tests_org_active_name_unique
    ON tests (org_id, lower(name))
    WHERE status = 'active';


CREATE TABLE test_genes (
    gene_id         UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    test_id         UUID        NOT NULL REFERENCES tests (test_id),
    gene            TEXT        NOT NULL,
    added_at        TIMESTAMPTZ NOT NULL,
    added_by        UUID        NOT NULL,

    -- Migration 0013 (DBP-32). The organisation of the parent test, carried
    -- here so the child is scoped by construction like every other child
    -- table. It is the LAST column because the migration adds it with ALTER
    -- TABLE; the catalog comparison in test_w126m_schema_equivalence.py is
    -- what holds the two paths to the same shape.
    org_id          UUID        NOT NULL,

    CONSTRAINT test_genes_test_org_fk
        FOREIGN KEY (test_id, org_id) REFERENCES tests (test_id, org_id),
    CONSTRAINT test_genes_added_by_user_fk
        FOREIGN KEY (org_id, added_by) REFERENCES users (org_id, user_id)
);

CREATE INDEX test_genes_test ON test_genes (test_id);


CREATE TABLE orders (
    order_id        UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    patient_id      UUID        NOT NULL,
    org_id          UUID        NOT NULL,
    test_id         UUID        NOT NULL REFERENCES tests (test_id),
    required_scope  TEXT        NOT NULL,
    clinical_indication TEXT,
    ordered_by      UUID        NOT NULL,
    priority        TEXT        NOT NULL DEFAULT 'routine' CHECK (priority IN ('routine', 'urgent')),
    consent_id      UUID        NOT NULL,
    state           TEXT        NOT NULL DEFAULT 'draft'
        CHECK (state IN ('draft', 'placed', 'sample_awaited', 'in_progress', 'reported', 'closed', 'cancelled')),
    placed_at       TIMESTAMPTZ,
    cancelled_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT orders_patient_fk
        FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT orders_consent_fk
        FOREIGN KEY (consent_id, org_id) REFERENCES consents (consent_id, org_id),
    -- Migration 0007. An order may not reference another organisation's test.
    CONSTRAINT orders_test_org_fk
        FOREIGN KEY (test_id, org_id) REFERENCES tests (test_id, org_id),
    CONSTRAINT orders_org_unique UNIQUE (org_id, order_id),
    -- Migration 0013 (DBP-32): the ordering clinician is a user of this
    -- organisation.
    CONSTRAINT orders_ordered_by_user_fk
        FOREIGN KEY (org_id, ordered_by) REFERENCES users (org_id, user_id)
);

CREATE INDEX orders_patient ON orders (org_id, patient_id);
CREATE INDEX orders_state ON orders (org_id, state);

-- Migration 0013 (DBP-32). `list_orders`: newest first within one organisation
-- (ORDER BY created_at DESC, order_id DESC). ONE definition:
-- clinical/migrations/0013_actor_integrity_and_list_indexes.sql carries the
-- same statement and test_w126m_schema_equivalence.py compares the two.
CREATE INDEX orders_org_created ON orders (org_id, created_at DESC, order_id DESC);


CREATE TABLE samples (
    sample_id       UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    order_id        UUID        NOT NULL,
    org_id          UUID        NOT NULL,
    type            TEXT        NOT NULL CHECK (type IN ('blood', 'saliva', 'tissue', 'dna')),
    collected_at    TIMESTAMPTZ NOT NULL,
    collected_by    UUID        NOT NULL,
    received_at     TIMESTAMPTZ,
    received_by     UUID,
    condition_on_receipt TEXT,
    qc_status       TEXT        NOT NULL DEFAULT 'pending'
        CHECK (qc_status IN ('pending', 'passed', 'failed')),
    qc_reason       TEXT,
    qc_recorded_by  UUID,
    qc_recorded_at  TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT samples_order_fk
        FOREIGN KEY (order_id, org_id) REFERENCES orders (order_id, org_id),
    CONSTRAINT samples_org_sample_unique UNIQUE (org_id, sample_id),
    -- Migration 0013 (DBP-32): the three actors are users of this organisation.
    CONSTRAINT samples_collected_by_user_fk
        FOREIGN KEY (org_id, collected_by) REFERENCES users (org_id, user_id),
    CONSTRAINT samples_received_by_user_fk
        FOREIGN KEY (org_id, received_by) REFERENCES users (org_id, user_id),
    CONSTRAINT samples_qc_recorded_by_user_fk
        FOREIGN KEY (org_id, qc_recorded_by) REFERENCES users (org_id, user_id)
);

CREATE INDEX samples_order ON samples (org_id, order_id);


-- ─── Ingestion: FASTQ sets ──────────────────────────────────────────────────
--
-- The first unit of ingestion: a paired-end FASTQ set observed on disk for a
-- sample. One row per set; R1 and R2 travel together because they are one
-- observation, and a set with only one mate is a defect rather than a state.
--
-- ORG-SCOPED BY CONSTRUCTION, not by convention. The foreign key names
-- (org_id, sample_id) rather than sample_id alone, so a fastq set CANNOT
-- reference a sample belonging to another organisation -- the database refuses
-- the row. That is stronger than an application that declines to write one:
-- an unscoped reference is not expressible, rather than merely not written.
-- `samples_org_sample_unique` is what makes the composite reference possible
-- and is the reason it exists.
--
-- APPEND-ONLY, enforced by the GRANT/REVOKE block at the foot of this file
-- rather than by this comment. A FASTQ set is an observation of what was on
-- disk at a moment: rewriting it would rewrite the evidence of what arrived.
--
-- A CONSEQUENCE OF APPEND-ONLY THAT IS DELIBERATE AND WORTH READING BEFORE
-- ADDING A TRANSITION: `state` is set at INSERT and can never be updated,
-- because clinical_app holds no UPDATE on this table. So `state` records the
-- state AT DETECTION. Advancing a set through validation is therefore a
-- design question -- a new appended row, or a separate table -- and NOT a
-- missing grant. The scanner, validation and pipeline invocation are all out
-- of scope here; this table is the floor they will sit on.
CREATE TABLE fastq_sets (
    fastq_set_id    UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    org_id          UUID        NOT NULL,
    sample_id       UUID        NOT NULL,
    r1_path         TEXT        NOT NULL,
    r2_path         TEXT        NOT NULL,
    r1_checksum     TEXT        NOT NULL,
    r2_checksum     TEXT        NOT NULL,
    detected_at     TIMESTAMPTZ NOT NULL,
    state           TEXT        NOT NULL DEFAULT 'detected'
        CHECK (state IN ('detected', 'validated', 'rejected', 'consumed')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT fastq_sets_sample_fk
        FOREIGN KEY (org_id, sample_id) REFERENCES samples (org_id, sample_id),
    CONSTRAINT fastq_sets_org_unique UNIQUE (org_id, fastq_set_id)
);

-- Migration 0013 (DBP-32). The referencing side of fastq_sets_sample_fk, and the
-- idempotency probe `find_fastq_set_by_checksums`. Non-unique: whether a
-- checksum pair may repeat is a ruling nobody has made. ONE definition each:
-- the migration file carries the same statements.
CREATE INDEX fastq_sets_org_sample ON fastq_sets (org_id, sample_id);
CREATE INDEX fastq_sets_org_checksums ON fastq_sets (org_id, r1_checksum, r2_checksum);


-- ─── Phase 4a: Lineage foundation (sequencing, VCF, interpretation, reports) ─

CREATE TABLE sequencing_runs (
    org_id      UUID        NOT NULL,
    id          UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sample_id   UUID        NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL,
    created_by  UUID        NOT NULL,

    CONSTRAINT fk_sequ_run_sample
        FOREIGN KEY (org_id, sample_id) REFERENCES samples (org_id, sample_id),
    CONSTRAINT fk_sequ_run_creator
        FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT uk_sequ_run_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_sequ_runs_org_sample ON sequencing_runs (org_id, sample_id);


CREATE TABLE vcfs (
    org_id          UUID        NOT NULL,
    id              UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sequencing_run_id UUID      NOT NULL,
    vcf_path        TEXT        NOT NULL,
    content_hash    CHAR(64)    NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL,
    created_by      UUID        NOT NULL,

    -- Phase 7 commit 4 (spec 22, human ruling D4: tombstone not real
    -- delete). NULL means live. Written only by the clinical_retention
    -- principal (see the GRANT/REVOKE block below) -- clinical_app never
    -- writes these columns, on the same "no exclusion, no exception"
    -- discipline as the append-only tables: retention is a separate,
    -- auditable actor's job, not an ordinary application code path.
    tombstoned_at   TIMESTAMPTZ,
    tombstoned_by   UUID,

    -- Human ruling D2 (2026-09-09): retention resolves PER ARTEFACT from
    -- the patient's age at collection, not as one flat number per class
    -- (retention_policies, below, no longer determines a VCF's own
    -- period by itself -- see clinical/retention.py's docstring for the
    -- resolution rule and clinical/data_access.py::create_vcf for where
    -- this is computed once, at creation). NULLABLE, not NOT NULL: a
    -- handful of existing tests insert this table directly, bypassing
    -- create_vcf, and have no reason to resolve a real period -- NULL
    -- here means "no resolved period", which retention.py's purge
    -- queries treat as never-eligible (the safe direction: absence of a
    -- resolved period blocks a purge, it never permits one). Every VCF
    -- created through create_vcf() gets a real value; this is a
    -- deliberately permissive column, not a deliberately optional
    -- policy.
    retention_days  INTEGER     CHECK (retention_days IS NULL OR retention_days > 0),

    CONSTRAINT fk_vcf_sequ_run
        FOREIGN KEY (org_id, sequencing_run_id) REFERENCES sequencing_runs (org_id, id),
    CONSTRAINT fk_vcf_creator
        FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_vcf_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT vcfs_tombstone_complete CHECK (
        (tombstoned_at IS NULL) = (tombstoned_by IS NULL)
    ),
    CONSTRAINT uk_vcf_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_vcfs_org_sequ_run ON vcfs (org_id, sequencing_run_id);


CREATE TABLE interpretations (
    org_id          UUID        NOT NULL,
    id              UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    vcf_id          UUID        NOT NULL,
    run_document    JSONB       NOT NULL,
    submission_key  TEXT        NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL,
    created_by      UUID        NOT NULL,

    -- Phase 7 (spec 15.3). The lineage branch re-analysis needs and Phase
    -- 4a's chain does not have: NULL for a first interpretation of a VCF,
    -- populated with the interpretation it re-analyses when this one is a
    -- re-analysis. A composite self-FK, org-scoped like every other
    -- reference in this schema, so a re-analysis cannot point at another
    -- organisation's interpretation. Column only in this commit -- no
    -- method writes it yet; that is a later Phase 7 commit's job.
    parent_interpretation_id UUID,

    -- Phase 7 commit 4 (spec 22, human ruling D4). Same discipline as
    -- vcfs.tombstoned_at/tombstoned_by above.
    tombstoned_at   TIMESTAMPTZ,
    tombstoned_by   UUID,

    -- Human ruling D2 (2026-09-09): INHERITED from vcfs.retention_days at
    -- creation (create_interpretation()/create_reanalysis()), never
    -- independently configured and never recomputed -- see
    -- vcfs.retention_days's own comment above. Same NULLABLE-for-tests
    -- reasoning: a row inserted directly by a test that predates this
    -- column carries NULL, and NULL is never-eligible for purge.
    retention_days  INTEGER     CHECK (retention_days IS NULL OR retention_days > 0),

    CONSTRAINT fk_interp_vcf
        FOREIGN KEY (org_id, vcf_id) REFERENCES vcfs (org_id, id),
    CONSTRAINT fk_interp_creator
        FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_interp_parent
        FOREIGN KEY (org_id, parent_interpretation_id) REFERENCES interpretations (org_id, id),
    CONSTRAINT fk_interp_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT interp_tombstone_complete CHECK (
        (tombstoned_at IS NULL) = (tombstoned_by IS NULL)
    ),
    CONSTRAINT uk_interp_submission UNIQUE (org_id, submission_key),
    CONSTRAINT uk_interp_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_interp_org_vcf ON interpretations (org_id, vcf_id);
CREATE INDEX idx_interp_submission ON interpretations (org_id, submission_key);


CREATE TABLE reports (
    org_id              UUID        NOT NULL,
    id                  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    interpretation_id   UUID        NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL,
    created_by          UUID        NOT NULL,

    -- Phase 6 (spec 13.1). The state machine is draft -> under_review ->
    -- approved -> released, with returned sending a report back to
    -- under_review. Enumerated here rather than in application code because a
    -- report in a state nobody defined is the failure mode this column exists
    -- to make unrepresentable. Transition legality is NOT a CHECK -- a row
    -- constraint cannot see the previous value -- and belongs to a later
    -- commit; what the CHECK guarantees is that whatever state a report is
    -- in is one of the five.
    state               TEXT        NOT NULL DEFAULT 'draft'
        CHECK (state IN ('draft', 'under_review', 'approved', 'released', 'returned')),

    -- Phase 6 (spec 13.3). The three approval facts: who, when, and exactly
    -- what. content_hash is the hash of the report content AT APPROVAL TIME,
    -- which is what makes 15.1 immutability checkable afterwards -- without
    -- it "this report was approved" is a claim about a document that may
    -- since have changed. VARCHAR(64) sizes a hex-encoded SHA-256.
    --
    -- approver_id is a composite FK, as every user reference in this schema
    -- is: an approver from another organisation must be structurally
    -- impossible, not merely unlikely.
    approver_id         UUID,
    approved_at         TIMESTAMPTZ,
    content_hash        VARCHAR(64),

    -- Phase 7 commit 4 (spec 22, human ruling D4). Same discipline as
    -- vcfs.tombstoned_at/tombstoned_by above. D3: the clock that decides
    -- WHEN a report becomes eligible runs from release_events, not from a
    -- column here -- these two columns record only the outcome once the
    -- retention principal has acted, same shape as approver_id/approved_at
    -- recording the outcome of approval rather than gating it.
    tombstoned_at       TIMESTAMPTZ,
    tombstoned_by       UUID,

    -- Human ruling D2 (2026-09-09): INHERITED from interpretations.retention_days
    -- at creation (create_report()/create_amendment()), never independently
    -- configured -- see vcfs.retention_days's comment above for the full
    -- rule and interpretations.retention_days for the same NULLABLE
    -- reasoning.
    retention_days      INTEGER     CHECK (retention_days IS NULL OR retention_days > 0),

    CONSTRAINT fk_report_interp
        FOREIGN KEY (org_id, interpretation_id) REFERENCES interpretations (org_id, id),
    CONSTRAINT fk_report_creator
        FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_report_approver
        FOREIGN KEY (org_id, approver_id) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_report_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT reports_tombstone_complete CHECK (
        (tombstoned_at IS NULL) = (tombstoned_by IS NULL)
    ),

    -- The three approval facts are one fact. A report carrying an approver
    -- but no hash records an approval of unknown content; a report carrying a
    -- hash but no approver records content nobody approved. Neither is a
    -- partial approval, both are corruption, and the row is refused.
    --
    -- ISO 15189 7.4.1.5 c) requires the identity of the person who reviewed
    -- and authorised a report to be RETRIEVABLE, and spec 15.1 requires the
    -- approved content to be VERIFIABLE afterwards against the hash recorded
    -- at approval. A row that satisfies one half and not the other satisfies
    -- neither requirement: an identity attached to unidentified content is
    -- not a retrievable authorisation of anything, and a hash nobody is
    -- named against is not a verifiable approval. The two requirements are
    -- only met together, so the constraint admits the row only together.
    CONSTRAINT reports_approval_complete CHECK (
        (approver_id IS NULL) = (approved_at IS NULL)
        AND (approver_id IS NULL) = (content_hash IS NULL)
    ),

    -- Spec 13.3: approval is what makes a report releasable, and nothing else
    -- does. So the two states downstream of approval cannot be reached by a
    -- row that records no approval. This is the fail-safe as a constraint
    -- rather than a convention: a path that sets state = 'released' without
    -- writing the approval facts fails its write instead of releasing an
    -- unapproved report.
    --
    -- ISO 15189 7.4.1.5 c) again: it is the approver's action that releases a
    -- report for clinical use, and the standard requires that approver's
    -- identity be retrievable for the report that went out. A released row
    -- with approver_id NULL is a report in clinical use whose authoriser
    -- cannot be retrieved, which is the exact condition the clause forbids.
    -- Same reasoning as role_assignments_approver_needs_basis above, one
    -- step later in the lifecycle.
    CONSTRAINT reports_released_states_need_approval CHECK (
        state NOT IN ('approved', 'released') OR approver_id IS NOT NULL
    ),

    -- Required for the composite FK from release_events; same reasoning as
    -- users_org_user_unique. Redundant as uniqueness, not redundant
    -- structurally.
    CONSTRAINT uk_report_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_reports_org_interp ON reports (org_id, interpretation_id);
-- The review worklist reads one organisation's reports by state.
CREATE INDEX idx_reports_org_state ON reports (org_id, state);


-- ─── Phase 6: reviewer_claims ─────────────────────────────────────────────
--
-- Spec 13.2: the reviewer's claims about an interpretation. The table is
-- shaped by one rule from that section -- the pipeline's classification is
-- never silently overwritten, and a disagreement is A SECOND CLAIM RECORDED
-- ALONGSIDE the first, not a correction of it. Hence a claim table rather
-- than mutable columns on the interpretation: every claim is its own row,
-- older claims are not edited, and the interpretation's own classification is
-- untouched by any of them.
--
-- NOTE ON THE ASYMMETRY WITH consents, WHICH IS DELIBERATE. consents records
-- supersession with superseded_by, a BACKWARD pointer on the row being
-- replaced; this table uses supersedes, a FORWARD pointer on the row doing
-- the replacing. The difference is not an oversight and the two must not be
-- unified. consents is an ordinary table the application may update, so it
-- can afford to reach back and annotate the old row. reviewer_claims is
-- evidentiary and append-only by structure rather than by convention, so
-- there is no UPDATE with which to annotate anything, and the pointer has to
-- travel forward. Anyone tempted to make these two consistent should change
-- consents, never this.
--
-- EXPERT-BRANCH DECISION POINTS (spec 13.2, ratify vs re-derive). Six points
-- are affected and NONE is decided in this commit; they are recorded here so
-- that a later commit resolves them deliberately rather than by accident:
--   1. Screen ordering -- whether the review screen leads with the derivation
--      surface (re-derive) or with the existing classification (ratify).
--   2. Accept semantics -- whether an 'accept' claim asserts independent
--      confirmation or agreement with a draft. Same enum value, different
--      evidentiary weight; see claim_type below.
--   3. Rendering -- how a claim and the classification it addresses are shown
--      together on report surfaces.
--   4. Report claims -- which claims reach the released report, and how they
--      are attributed there.
--      DECIDED, 2026-09-13 (human ruling, R9 defect (a)): A REPORT CARRIES
--      ITS OWN CLAIMS AND ONLY ITS OWN. An amended report does NOT carry the
--      cumulative set including the original's. Two reasons, both about the
--      reader: showing the original's claims presents reasoning about a
--      document the reader is not holding, and a cumulative set makes it
--      impossible to tell which claim applied to which version. The
--      attribution mechanism is report_id on this table (see that column);
--      the retrieval is get_reviewer_claims(session, report_id). The
--      original is still never withdrawn -- it keeps its own claims, on its
--      own report, and both reports stay queryable.
--      Points 1, 2, 3, 5 and 6 remain open and are untouched by this.
--   5. D1 applicability -- whether the D1 criterion applies to a re-derived
--      classification on the same terms as to a ratified one.
--   6. Evidence capture -- what evidence_json must hold per claim_type;
--      re-derivation implies capturing what the reviewer consulted, ratifying
--      does not. The column is nullable for exactly this reason and its
--      contents are unconstrained until the branch is decided.

CREATE TABLE reviewer_claims (
    org_id              UUID        NOT NULL,
    id                  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    interpretation_id   UUID        NOT NULL,

    -- THE REPORT THIS CLAIM BELONGS TO (R9 defects (a) and (b), human ruling
    -- 2026-09-13). Added because scoping claims to the INTERPRETATION alone
    -- made two different reports on one interpretation indistinguishable.
    --
    -- An amendment (see the amendments table below) is a SECOND reports row
    -- on the SAME interpretation. With claims scoped only to the
    -- interpretation, two things followed, both wrong:
    --
    --   (b) THE FALSE TAMPER ALARM. _compute_report_content_hash() hashed
    --       every claim on the interpretation, so the FIRST claim recorded
    --       for an amendment changed the recomputed hash of the ORIGINAL
    --       report, and verify_report_integrity() reported the original as
    --       tampered. Nothing had been tampered with. A false alarm on an
    --       integrity check teaches people to ignore integrity checks.
    --
    --   (a) THE AMENDED REPORT WITH THE ORIGINAL'S BODY. An amendment could
    --       not carry reviewer claims of its own, because every claim on the
    --       interpretation was equally every report's claim. There was no
    --       query that could answer "this report's claims" at all.
    --
    -- THE ALTERNATIVE THAT WAS REJECTED, recorded because it is cheaper and
    -- will be proposed again: bound the hash by reports.approved_at instead,
    -- hashing only claims recorded at or before approval. No schema change,
    -- and it silences the false alarm. It was rejected because it trades a
    -- false alarm for a real blind spot: a claim INJECTED after approval is
    -- precisely what an integrity check exists to catch, and a timestamp
    -- cutoff cannot tell that injection apart from an amendment's first
    -- legitimate claim. The check was never wrong to care that a claim
    -- appeared; it was wrong about which claims belong to which report.
    -- This column is what makes the data model match what is being verified.
    --
    -- NOT NULL, no "unassigned" state: a claim that names no report is the
    -- ambiguity this column exists to remove, and admitting one would put
    -- the old bug back one row at a time. A claim is therefore recorded
    -- AGAINST an existing report -- create_report() first, then the claims,
    -- then submit_for_review().
    --
    -- The claim's report must be a report OF this claim's interpretation.
    -- That is not a CHECK here (a row constraint cannot read the reports
    -- row) and is enforced by _validate_claim_inputs(), alongside variant
    -- membership and supersession uniqueness, which are unenforceable here
    -- for the same reason.
    --
    -- BACKFILL, for any database predating this column: every existing claim
    -- belongs to its interpretation's ORIGINAL report -- the earliest report
    -- on that interpretation that is not itself an amendment, the same
    -- derivation find_interpretation_by_submission_key() uses. Amendments
    -- could not have had claims of their own before this column existed, so
    -- there is no case this misattributes.
    --
    --   ALTER TABLE reviewer_claims ADD COLUMN report_id UUID;
    --   UPDATE reviewer_claims c SET report_id = (
    --       SELECT r.id FROM reports r
    --        WHERE r.org_id = c.org_id AND r.interpretation_id = c.interpretation_id
    --          AND NOT EXISTS (SELECT 1 FROM amendments a
    --                           WHERE a.org_id = r.org_id AND a.amendment_report_id = r.id)
    --        ORDER BY r.created_at, r.id LIMIT 1);
    --   ALTER TABLE reviewer_claims ALTER COLUMN report_id SET NOT NULL;
    --   ALTER TABLE reviewer_claims ADD CONSTRAINT fk_claim_report
    --       FOREIGN KEY (org_id, report_id) REFERENCES reports (org_id, id);
    report_id           UUID        NOT NULL,

    -- The variant this claim is about, identified within
    -- interpretations.run_document. NOT a foreign key, and cannot be one:
    -- variants are not rows anywhere in this schema, they live inside that
    -- JSONB document, so there is no table for this column to reference. The
    -- integrity that matters -- that the variant is one this interpretation
    -- actually contains -- is therefore the method's to check, like transition
    -- legality and supersession uniqueness below, and for the same reason.
    --
    -- NULLABLE, and the asymmetry is the point rather than an omission: an
    -- 'accept' is scoped to the whole interpretation and names no variant,
    -- while the other three are each about one specific variant. Added in
    -- amendment 2 because the claim_type CHECK above already commits to
    -- variant-scoped claims existing -- 'variant_added' means "the pipeline
    -- did not surface THIS variant" -- while the original table gave them no
    -- column to name the variant by. The gap was inside this table, and it
    -- surfaced the moment anything first had to write those rows.

    -- Variants are not rows in this platform; they live inside
    -- interpretations.run_document JSONB, identified by the engine's key
    -- (chrom-pos-ref-alt as produced by parse_variant_key). Reviewer claims
    -- reference them by that key rather than a foreign key. The system does
    -- not maintain a variant table; this column holds the key the engine
    -- assigned. NULLABLE: 'accept' and 'sole_signatory' are
    -- interpretation-scoped and name no variant; the other three claim types
    -- are variant-scoped.
    variant_key         TEXT,

    -- Spec 13.2's four reviewer actions, closed. 'disagree' does not remove
    -- the classification it disagrees with; 'variant_added' names a variant
    -- the pipeline did not surface; 'variant_not_relevant' scopes a variant
    -- out against the indication without deleting it.
    --
    -- 'sole_signatory' IS A FIFTH VALUE AND NOT ONE OF SPEC 13.2's FOUR
    -- (human ruling, 2026-09-13, w117). The product signs off with ONE
    -- person today. That person's concurrence had nowhere truthful to go:
    -- 'accept' is documented above and in _record_accept as an INDEPENDENT
    -- CONCURRENCE BY A SECOND CLINICIAN, so a same-person accept would write
    -- a row the schema itself defines as false -- the record would assert
    -- two-clinician review where one person acted.
    --
    -- A DISTINCT KIND MAKES THE RECORD TRUE AT THE LEVEL THINGS QUERY IT.
    -- Two consequences the ruling named, neither obtainable from prose in a
    -- reason field:
    --   - a later audit asking WHICH REPORTS HAD INDEPENDENT CONCURRENCE gets
    --     a correct answer by claim_type alone, without reading free text;
    --   - a site that adopts two-person sign-off can see WHICH HISTORICAL
    --     REPORTS WERE SINGLE-SIGNED, and decide what to do about them.
    --
    -- It is interpretation-scoped like 'accept' (variant_key and
    -- classification both NULL) and it satisfies submit_for_review's
    -- at-least-one-claim precondition like any other claim: review happened,
    -- and the row says exactly how much of it happened.
    --
    -- WHAT THIS VALUE DOES NOT DO: it does not change enforcement anywhere.
    -- The two-person path is untouched -- _approve_report still requires the
    -- Approver role on both the session and the recorded approver, and
    -- nothing here makes a second signature optional that was not already
    -- optional. Adopting two-person sign-off is a separate, carded decision.
    claim_type          TEXT        NOT NULL
        CHECK (claim_type IN ('accept', 'disagree', 'variant_added',
                              'variant_not_relevant', 'sole_signatory')),

    -- The classification the REVIEWER asserts: the replacement on a
    -- 'disagree', the proposed call on a 'variant_added'. NULL on 'accept'
    -- and 'sole_signatory' (both of which assert no new classification, only
    -- concurrence with the one already there) and on 'variant_not_relevant'
    -- (which scopes a variant out against the indication rather than
    -- reclassifying it).
    --
    -- Deliberately unconstrained for now. A CHECK against the ACMG five-tier
    -- vocabulary is the obvious next move and is NOT made here: the
    -- vocabulary this platform will accept is not yet settled across the
    -- pipeline, and fixing it in a table constraint before that decision
    -- would put the narrower list in the harder place to change.
    classification      TEXT,

    actor_id            UUID        NOT NULL,
    "timestamp"         TIMESTAMPTZ NOT NULL,

    -- The reasoning. Spec 13.2 requires it recorded for a disagreement and is
    -- silent on the other three; the column is NOT NULL for ALL FOUR, and the
    -- reason is the deferred branch rather than symmetry for its own sake.
    --
    -- Under re-derive, an 'accept' is not agreement with a draft -- it is an
    -- INDEPENDENT CONCURRENCE, a second clinician arriving at the same
    -- classification on their own. That is evidence. Evidence without stated
    -- grounds is not evidence, so a re-derive reading needs the grounds
    -- recorded for an accept exactly as much as for a disagreement. Making
    -- the column nullable now would foreclose that reading before the expert
    -- branch is decided (point 2 above); making it NOT NULL keeps both
    -- readings available, at the cost of requiring text on an accept.
    reason              TEXT        NOT NULL,

    -- Nullable pending expert-branch point 6 above. No shape is imposed yet.
    evidence_json       JSONB,

    -- The claim this claim supersedes, i.e. the earlier claim it corrects or
    -- replaces. NULL when this is an original claim. Written at INSERT, never
    -- afterwards -- which is the whole reason the pointer runs in this
    -- direction.
    --
    -- FORWARD, NOT BACKWARD, AND THE DIRECTION IS THE POINT. The obvious
    -- shape is the one consents uses: superseded_by on the OLD row, naming
    -- its successor. It cannot be used here. The superseding claim does not
    -- exist at the moment the old row is inserted, so a backward pointer can
    -- only ever be filled in by an UPDATE of that old row -- and this table
    -- is append-only, so there is no UPDATE to give. The available fix was a
    -- column-level UPDATE grant on that one column, and it was rejected
    -- deliberately: append-only-except-one-column is a rule with an
    -- exception, and an exception in an evidentiary table is the thing
    -- someone later widens. The new row naming what it replaces needs no
    -- exception at all. Append-only stays absolute: the old row is never
    -- touched.
    --
    -- The cost, stated plainly because it lands on every reader of this
    -- table: "is this claim superseded" is no longer a column read, it is a
    -- query.
    --     EXISTS (SELECT 1 FROM reviewer_claims
    --              WHERE supersedes = X.id AND org_id = X.org_id)
    -- And nothing here stops two claims superseding the same one; that a
    -- superseded claim cannot be superseded again is enforced by the method,
    -- like transition legality on reports, for the same reason -- a row
    -- constraint cannot see the rest of the table.
    --
    -- A superseded claim is still a claim that was made, and the read path
    -- must not quietly drop it. GEPER's own rule for amended reports (spec
    -- 15.2, implementing ISO 15189 7.4.1.8 b)/d)) -- the original is never
    -- modified and never withdrawn from the record -- is the same rule one
    -- level down.
    supersedes          UUID,

    -- Human ruling, tombstone-cascade (2026-09-09, following D2): a
    -- reviewer claim about a variant in a PURGED interpretation has no
    -- meaning -- it is an artefact of a specific clinical action on a
    -- specific VCF, not a record with standing of its own. Stamped by
    -- clinical_retention IN THE SAME TRANSACTION as its parent
    -- interpretation's own tombstoned_at (RetentionPrincipal
    -- ::_purge_interpretations), never independently. Same
    -- discipline as vcfs.tombstoned_at/tombstoned_by: NULL means live,
    -- nothing is ever removed, every other column is left exactly as
    -- written.
    tombstoned_at       TIMESTAMPTZ,
    tombstoned_by       UUID,

    CONSTRAINT fk_claim_interp
        FOREIGN KEY (org_id, interpretation_id) REFERENCES interpretations (org_id, id),
    CONSTRAINT fk_claim_report
        FOREIGN KEY (org_id, report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_claim_actor
        FOREIGN KEY (org_id, actor_id) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_claim_supersedes
        FOREIGN KEY (org_id, supersedes) REFERENCES reviewer_claims (org_id, id),
    CONSTRAINT fk_claim_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT claim_tombstone_complete CHECK (
        (tombstoned_at IS NULL) = (tombstoned_by IS NULL)
    ),
    CONSTRAINT uk_claim_org_id UNIQUE (org_id, id)
);

-- The review screen reads every claim on one interpretation, oldest first.
CREATE INDEX idx_claims_org_interp
    ON reviewer_claims (org_id, interpretation_id, "timestamp");

-- "This report's claims", oldest first: the read behind both
-- _compute_report_content_hash() and get_reviewer_claims(). Ordered by
-- ("timestamp", id) at the query, so the index leads with "timestamp";
-- id can never tie, which is what makes that order total.
CREATE INDEX idx_claims_org_report
    ON reviewer_claims (org_id, report_id, "timestamp");


-- ─── Phase 6: release_events ───────────────────────────────────────────
--
-- Release is an EVENT, not a flag. A boolean "released" on reports answers
-- whether a report left the platform but not when, to whom, or carrying what
-- content -- and it cannot represent the ordinary case of one approved report
-- going to a clinician and then to a LIMS. One row per delivery.
--
-- content_hash is recorded again here rather than read back from reports at
-- display time, and the duplication is the point: it states what was actually
-- handed to THIS consumer. If it ever differs from reports.content_hash, that
-- difference is the finding (spec 15.1), and a design that read the hash back
-- from reports could not produce it.

CREATE TABLE release_events (
    org_id          UUID        NOT NULL,
    id              UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    report_id       UUID        NOT NULL,

    -- The downstream recipient (spec 13.4: a clinician, a patient, a LIMS,
    -- any consumer). Free text pending the delivery paths of a later commit;
    -- enumerating it now would fix a vocabulary before the paths exist.
    consumer        TEXT        NOT NULL,

    released_at     TIMESTAMPTZ NOT NULL,
    released_by     UUID        NOT NULL,
    content_hash    VARCHAR(64) NOT NULL,

    -- Human ruling, tombstone-cascade (2026-09-09, following D2): a
    -- delivery record for a PURGED report has no meaning of its own.
    -- Stamped by clinical_retention IN THE SAME TRANSACTION as its
    -- parent report's own tombstoned_at (RetentionPrincipal
    -- ::_purge_reports), never independently.
    tombstoned_at   TIMESTAMPTZ,
    tombstoned_by   UUID,

    CONSTRAINT fk_release_report
        FOREIGN KEY (org_id, report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_release_releaser
        FOREIGN KEY (org_id, released_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_release_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT release_tombstone_complete CHECK (
        (tombstoned_at IS NULL) = (tombstoned_by IS NULL)
    ),
    CONSTRAINT uk_release_org_id UNIQUE (org_id, id)
);

-- Migration 0009. A report is released to the patient portal at most once at a
-- time; every other consumer, and re-delivery to the same one, is unconstrained.
-- The literal is clinical.data_access.PORTAL_RELEASE_CONSUMER (tied by a test).
CREATE UNIQUE INDEX release_events_portal_once
    ON release_events (org_id, report_id)
    WHERE consumer = 'patient_portal' AND tombstoned_at IS NULL;

-- "What left the platform for this report, and when" -- the question asked of
-- this table both by the audit path and by amendment (spec 15.2), which has
-- to know who received the original.
CREATE INDEX idx_release_org_report
    ON release_events (org_id, report_id, released_at);


-- ─── Phase 7 commit 2: Amendments (ISO 15189 7.4.1.8) ──────────────────────
--
-- Amendment records an existing approved report was revised: a new report is
-- created, the original is never modified. Both original and amendment stay
-- live and queryable. Which amendment is "current" is derivable, not stored
-- (the one with supersedes_amendment_id naming it -- see the query below).
--
-- Spec 15.2 requires the original report to be never withdrawn from the record
-- and traceable alongside the amendment. This table makes both constraints
-- structural: original_report_id is the immutable reference to what was
-- revised, and append-only prevents an amendment from being hidden or reverted.
--
-- Amendments are append-only: no UPDATE, only INSERT. A new amendment INSERTs
-- one row naming, in supersedes_amendment_id, the amendment it replaces (NULL
-- if it is the first amendment of this original). The row it replaces is never
-- touched. Pattern, identical in shape to reviewer_claims.supersedes:
--
--   A(supersedes=NULL) <- B(supersedes=A) <- C(supersedes=B, current)
--
-- "Current" is the row nothing else supersedes -- a query, not a column, for
-- the same reason reviewer_claims.supersedes is a query and not a column:
-- the superseding row does not exist yet at the moment the row it will
-- eventually supersede is inserted, so there is no backward pointer to fill
-- in without an UPDATE, and this table has none to give.

CREATE TABLE amendments (
    org_id              UUID        NOT NULL,
    id                  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    original_report_id  UUID        NOT NULL,

    -- The new report this amendment IS: create_amendment() creates a fresh
    -- reports row (draft state, same interpretation as the original) and
    -- records its id here. Without this column an amendments row cannot
    -- name its own report, which create_amendment() needs to return and
    -- amendment_notifications needs to reference.
    amendment_report_id UUID        NOT NULL,

    -- Reason for change (NOT NULL). ISO 15189 7.4.1.8 requires the reason
    -- a report was amended to be retrievable.
    reason              TEXT        NOT NULL,

    -- This amendment supersedes the one named here (NULL for the first amendment).
    -- Append-only: written at INSERT, never updated. The new amendment row
    -- declares what it replaces, just like reviewer_claims.supersedes.
    -- Current amendment: the one that no other amendment supersedes.
    supersedes_amendment_id UUID,

    created_at          TIMESTAMPTZ NOT NULL,
    created_by          UUID        NOT NULL,

    -- Human ruling, tombstone-cascade (2026-09-09, following D2): "an
    -- amendment to an interpretation of data that no longer exists is
    -- incoherent." Stamped by clinical_retention IN THE SAME TRANSACTION
    -- as ITS OWN original_report_id's tombstoned_at
    -- (RetentionPrincipal::_purge_reports) -- NOT the amendment_report_id
    -- side. By the time original_report_id purges, D6's existing guard
    -- has already required amendment_report_id's own report to be
    -- tombstoned first (see that guard's own comment), so this is always
    -- the LAST of the two reports named here to become eligible; keying
    -- the cascade off original_report_id gives one deterministic trigger
    -- per amendments row rather than two competing ones.
    tombstoned_at       TIMESTAMPTZ,
    tombstoned_by       UUID,

    CONSTRAINT fk_amendment_original
        FOREIGN KEY (org_id, original_report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_amendment_report
        FOREIGN KEY (org_id, amendment_report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_amendment_creator
        FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_amendment_supersedes
        FOREIGN KEY (org_id, supersedes_amendment_id) REFERENCES amendments (org_id, id),
    CONSTRAINT fk_amendment_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT amendment_tombstone_complete CHECK (
        (tombstoned_at IS NULL) = (tombstoned_by IS NULL)
    ),
    CONSTRAINT uk_amendment_org_id UNIQUE (org_id, id)
);

-- Amendments are immutable (append-only): the same rule as audit_log,
-- reviewer_claims, and release_events. No row update, only INSERT.
CREATE INDEX idx_amendment_org_original
    ON amendments (org_id, original_report_id);

-- Migration 0012 (DBP-11). One linear chain per original, enforced by the
-- database: an amendment is superseded by at most one other amendment, and an
-- original has at most one first amendment (the one that supersedes nothing).
-- No tombstone predicate, for the same reason as the retraction key below: the
-- chain readers and create_amendment's "current amendment" query do not filter
-- tombstones either. ONE definition: clinical/migrations/0012_report_chain_uniqueness.sql
-- carries the same statements and test_w126m_schema_equivalence.py compares the two.
CREATE UNIQUE INDEX amendments_one_successor
    ON amendments (org_id, supersedes_amendment_id)
    WHERE supersedes_amendment_id IS NOT NULL;

CREATE UNIQUE INDEX amendments_one_first_per_original
    ON amendments (org_id, original_report_id)
    WHERE supersedes_amendment_id IS NULL;

-- Current amendment for one original (not superseded by any other amendment
-- of the same original):
--   SELECT * FROM amendments
--   WHERE org_id = ? AND original_report_id = ?
--     AND id NOT IN (
--       SELECT supersedes_amendment_id FROM amendments
--       WHERE org_id = ? AND original_report_id = ? AND supersedes_amendment_id IS NOT NULL
--     )


-- ─── Phase 7 commit 2: Amendment notifications ──────────────────────────────
--
-- Records that an ordering clinician was notified of an amendment (ISO 15189
-- 7.4.1.8 requires notification). The notification is recorded AS SENT at the
-- moment of amendment creation. Delivery mechanism (email, SMS, etc.) is
-- deferred to a later phase; this table records the event itself, not the
-- transport. Read state is DERIVED from notification_read_receipts table:
-- a receipt row is inserted when the clinician opens the notification, carrying
-- who and when (not a mutable flag). Current: a notification is read if a
-- receipt exists for it.

CREATE TABLE amendment_notifications (
    org_id                  UUID        NOT NULL,
    id                      UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    amendment_report_id     UUID        NOT NULL,

    -- Reason for the amendment (denormalized from amendments.reason for
    -- queryability without a join). The notification includes this so the
    -- ordering clinician can understand why the report was revised.
    reason_for_change       TEXT        NOT NULL,

    -- The role the notification was delivered to (e.g., 'ordering_clinician').
    -- Free text pending the role vocabulary of a later commit; enumerating it
    -- now would fix the vocabulary before the platform's delivery paths exist.
    delivered_to_role       TEXT        NOT NULL,

    created_at              TIMESTAMPTZ NOT NULL,
    created_by              UUID        NOT NULL,

    -- Human ruling, tombstone-cascade (2026-09-09, following D2): a
    -- notification about an amendment that no longer exists has no
    -- meaning. Stamped by clinical_retention alongside its amendments
    -- row, IN THE SAME TRANSACTION as that row's own tombstoned_at and
    -- the original report's (RetentionPrincipal::_purge_reports) --
    -- looked up by this row's own amendment_report_id, which is the
    -- same value the amendments row it belongs to carries.
    tombstoned_at           TIMESTAMPTZ,
    tombstoned_by           UUID,

    CONSTRAINT fk_notification_amendment
        FOREIGN KEY (org_id, amendment_report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_notification_creator
        FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_notification_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT notification_tombstone_complete CHECK (
        (tombstoned_at IS NULL) = (tombstoned_by IS NULL)
    ),
    CONSTRAINT uk_notification_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_notification_org_amendment
    ON amendment_notifications (org_id, amendment_report_id);


-- ─── Phase 7 commit 2b: Notification read receipts (append-only) ───────────
--
-- Records when a clinician opened/read a notification. An append-only record
-- carries WHO read it and WHEN, not a mutable flag. A notification is read
-- (derived) if at least one receipt row exists for it. Multiple receipts may
-- exist for the same notification if multiple clinicians with the same role
-- open it, or if the same clinician opens it multiple times.

CREATE TABLE notification_read_receipts (
    org_id                  UUID        NOT NULL,
    id                      UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    notification_id         UUID        NOT NULL,

    -- When the notification was read (opened by the clinician).
    read_at                 TIMESTAMPTZ NOT NULL,

    -- Who read it: the user_id of the clinician who opened the notification.
    read_by                 UUID        NOT NULL,

    created_at              TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    -- Human ruling, notification_read_receipts cascade (2026-09-09/10,
    -- following the tombstone-cascade dispatch's own D2 fallout): a read
    -- receipt for a notification that no longer exists has no meaning.
    -- Stamped by clinical_retention alongside the amendment_notifications
    -- row it belongs to, IN THE SAME TRANSACTION -- looked up by this
    -- row's own notification_id.
    --
    -- NOTE ON THE CHECK CONSTRAINT BELOW: the originating brief specified
    -- CHECK (tombstoned_at IS NOT NULL OR read_at IS NOT NULL), which
    -- would reject a live, unread receipt (a freshly-inserted row has
    -- both tombstoned_at NULL and, since read_at is itself NOT NULL,
    -- would need read_at populated at INSERT time regardless -- but the
    -- clause as written would ALSO forbid a row that is simply not yet
    -- tombstoned, since tombstoned_at IS NOT NULL is false for every live
    -- row and the OR would then hinge entirely on read_at, which is
    -- unrelated to tombstoning). This was flagged by god as wrong before
    -- implementation and NOT implemented as written; see this dispatch's
    -- report for the full argument. What is implemented instead is the
    -- same complete-pair check already used on the other five tombstoned
    -- tables (reviewer_claims, release_events, amendments,
    -- amendment_notifications, and reports/interpretations/vcfs before
    -- them): tombstoned_at and tombstoned_by are either both NULL or
    -- both set, independent of read_at entirely.
    tombstoned_at           TIMESTAMPTZ,
    tombstoned_by           UUID,

    CONSTRAINT fk_receipt_notification
        FOREIGN KEY (org_id, notification_id) REFERENCES amendment_notifications (org_id, id),
    CONSTRAINT fk_receipt_reader
        FOREIGN KEY (org_id, read_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_receipt_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT receipt_tombstone_complete CHECK (
        (tombstoned_at IS NULL) = (tombstoned_by IS NULL)
    ),
    CONSTRAINT uk_receipt_org_id UNIQUE (org_id, id)
);

-- Read receipts are immutable (append-only): the same rule as amendments,
-- reviewer_claims, and release_events. No row update, only INSERT.
CREATE INDEX idx_receipt_org_notification
    ON notification_read_receipts (org_id, notification_id);


-- ─── w122: Report retraction (model 3, human-approved 2026-09-13) ──────────
--
-- A retraction says "DO NOT ACT ON THIS DOCUMENT". It is NOT a state, NOT a
-- sixth value of reports.state, and NOT a column on reports. The approved
-- `reports` row stays BYTE-IDENTICAL: the report WAS approved on the day it
-- was approved, and a row rewritten to say otherwise would destroy THE
-- REPORT'S OWN record of that approval. Not the last trace of it -- w124
-- checked before letting "the only record" stand: _approve_report is
-- @auditable, so an audit_log 'report_approved' entry keeps the actor and the
-- moment. But no reader of this platform asks audit_log whether a report is
-- approved, and reports_approval_complete and
-- reports_released_states_need_approval force the three approval facts to
-- travel with the state, so "un-approving" cannot be done truthfully.
--
-- THE TRIGGER IS NOT BEING WORKED AROUND, IT IS BEING SERVED. The walk-back
-- clause in enforce_content_immutability() below exists because an approved
-- report could be "effectively WITHDRAWN FROM THE RECORD without touching a
-- single content column" -- the harm it names is INVISIBILITY, not
-- withdrawal. A row carrying an actor, a timestamp, a reason and a composite
-- FK to the report is the maximally visible withdrawal. No clause of that
-- trigger changes, no CHECK on reports.state changes, and the
-- GRANT UPDATE (state, approver_id, approved_at, content_hash) ON reports
-- line at the bottom of this file is untouched.
--
-- Append-only, exactly as reviewer_claims/release_events/amendments are, and
-- for the same reason: a retraction quietly edited or deleted after the fact
-- would leave no trace. There is no UPDATE grant for clinical_app and there
-- should never be one -- see the "WITH NO EXCEPTION" note in the grant block
-- below. E5 (human ruling): retraction is NOT reversible in this wave and no
-- reversal is built; if it is ever ruled in, its shape is already settled by
-- the rest of this schema -- a second row superseding the first, never an
-- edit -- and adding a self-FK to an append-only table is additive.

CREATE TABLE report_retractions (
    org_id              UUID        NOT NULL,
    id                  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),

    -- The report being retracted. Composite FK: a retraction of another
    -- organisation's report is structurally impossible, not merely unlikely
    -- (the same reasoning as reports.approver_id).
    report_id           UUID        NOT NULL,

    retracted_at        TIMESTAMPTZ NOT NULL,
    retracted_by        UUID        NOT NULL,

    -- Reason (NOT NULL), following amendments.reason and
    -- reviewer_claims.reason: the reason a document was withdrawn must be
    -- retrievable, and a retraction nobody can account for is the invisible
    -- withdrawal this table exists to replace.
    reason              TEXT        NOT NULL,

    -- HUMAN RULING E1: a retraction may be recorded against a report that is
    -- 'approved' OR 'released', AND THE ROW RECORDS WHICH. Stored rather than
    -- inferred from reports.state, for the same reason the banners carry an
    -- explicit *_basis (ruling R2): reports.state advances after this row is
    -- written -- an approved report retracted today can be released
    -- tomorrow -- so reading it back later would silently change what this
    -- row claims. A report that was approved but never issued must never be
    -- described to a clinician as having been issued.
    retracted_from_state TEXT       NOT NULL
        CHECK (retracted_from_state IN ('approved', 'released')),

    -- HUMAN RULING E4: a replacement is OPTIONAL. A report issued against the
    -- wrong patient's sample has nothing to replace it with, and requiring a
    -- replacement would force a false row into existence to satisfy a
    -- constraint -- the exact shape reviewer_claims' sole_signatory ruling
    -- was created to avoid. NULL means "no replacement report has been
    -- issued", which the banner states rather than glossing over.
    replacement_report_id UUID,

    -- HUMAN RULING E8: no change to the retention clock. A retraction is an
    -- artefact of a specific clinical action on a specific report, not a
    -- record with standing of its own, so it cascade-tombstones WITH the
    -- report it retracts, in the same transaction, exactly like
    -- release_events and amendments (RetentionPrincipal
    -- ::_cascade_tombstone_report_dependents).
    tombstoned_at       TIMESTAMPTZ,
    tombstoned_by       UUID,

    CONSTRAINT fk_retraction_report
        FOREIGN KEY (org_id, report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_retraction_retractor
        FOREIGN KEY (org_id, retracted_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_retraction_replacement
        FOREIGN KEY (org_id, replacement_report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_retraction_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT retraction_tombstone_complete CHECK (
        (tombstoned_at IS NULL) = (tombstoned_by IS NULL)
    ),
    -- A report cannot be its own replacement: that would render a banner
    -- instructing the reader to obtain the document they are already holding.
    CONSTRAINT retraction_replacement_is_not_itself CHECK (
        replacement_report_id IS NULL OR replacement_report_id <> report_id
    ),
    CONSTRAINT uk_retraction_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_retraction_org_report
    ON report_retractions (org_id, report_id, retracted_at);

-- Migration 0012 (DBP-11). One retraction per report (human ruling E5), enforced
-- by the database rather than by retract_report's read-then-insert. FULL, not
-- partial: the reader that refuses a doubled retraction counts tombstoned rows
-- too, so the key must. ONE definition: clinical/migrations/0012_report_chain_uniqueness.sql
-- carries the same statement and test_w126m_schema_equivalence.py compares the two.
CREATE UNIQUE INDEX report_retractions_one_per_report
    ON report_retractions (org_id, report_id);


-- ─── w122: Retraction notification obligations (human ruling E6) ───────────
--
-- E6: notification of a retraction to the parties who already hold the report
-- is OWED, is RECORDED, and does NOT BLOCK the retraction. A lab that has
-- discovered a dangerous report must never be prevented from recording that
-- fact because an email did not send -- and no email can send, because THERE
-- IS NO DELIVERY TRANSPORT ANYWHERE IN THIS PLATFORM.
--
-- PER CONSUMER, NOT PER ROLE (human ruling E6, stated in those words). This
-- is the difference the RULING names, not the only structural difference from
-- amendment_notifications -- w124 counted them: that table has no `status`
-- column at all (see the paragraph below) and no uniqueness on its recipient,
-- so this one carries two columns and one constraint it has no counterpart
-- for. What E6 settled is the recipient column: amendment_notifications
-- hardcodes delivered_to_role = 'ordering_clinician'. release_events.consumer
-- is free text and names "a clinician, a patient, a LIMS, any consumer"
-- (spec 13.4): a release event's consumer may be a LIMS, and a role is an
-- abstraction over people that a LIMS is not. One obligation per DISTINCT
-- consumer that received this report, deduplicated by the unique constraint
-- below -- re-delivery to the same consumer is one debt, not two, the same
-- way D3 rules that re-delivery does not restart the retention clock.
--
-- WHAT `status` DOES NOT SAY. amendment_notifications' docstring says
-- notifications are "Recorded as sent" while the sentence before it says the
-- transport is deferred; only one of those can be true and it is the first.
-- A row here asserts a DEBT, never a transmission. The vocabulary therefore
-- has exactly one value today: there is no 'sent' and no 'discharged',
-- because nothing in this platform can send or discharge one. A discharge
-- value is added by the commit that builds the transport, which is the
-- commit that can honestly write it.
CREATE TABLE retraction_notifications (
    org_id              UUID        NOT NULL,
    id                  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    retraction_id       UUID        NOT NULL,

    -- The downstream recipient, copied from release_events.consumer -- the
    -- party that actually received the retracted report.
    consumer            TEXT        NOT NULL,

    -- Denormalized from report_retractions.reason, for the same reason
    -- amendment_notifications denormalizes amendments.reason: the recipient
    -- has to be able to understand why without a join.
    reason_for_retraction TEXT      NOT NULL,

    status              TEXT        NOT NULL DEFAULT 'notification_owed'
        CHECK (status = 'notification_owed'),

    created_at          TIMESTAMPTZ NOT NULL,
    created_by          UUID        NOT NULL,

    tombstoned_at       TIMESTAMPTZ,
    tombstoned_by       UUID,

    CONSTRAINT fk_retraction_notification_retraction
        FOREIGN KEY (org_id, retraction_id) REFERENCES report_retractions (org_id, id),
    CONSTRAINT fk_retraction_notification_creator
        FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_retraction_notification_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT retraction_notification_tombstone_complete CHECK (
        (tombstoned_at IS NULL) = (tombstoned_by IS NULL)
    ),
    -- One outstanding debt per consumer per retraction. Enforced here rather
    -- than by the writer's SELECT DISTINCT alone, so a second delivery path
    -- cannot double-count the same recipient.
    CONSTRAINT uk_retraction_notification_consumer
        UNIQUE (org_id, retraction_id, consumer),
    CONSTRAINT uk_retraction_notification_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_retraction_notification_org_retraction
    ON retraction_notifications (org_id, retraction_id);


-- ─── Phase 7 commit 4: Retention policy configuration (spec 22) ────────────
--
-- Human ruling D2 (2026-09-04): retention periods are CONFIGURABLE, never
-- hardcoded. RE-RULED 2026-09-09: "everything downstream of a VCF inherits
-- the VCF period -- five years minimum, ten for minors ... configurable per
-- organisation: a site with a stricter obligation sets its own; a site with
-- none inherits ours." THESE TWO NUMBERS ARE A FLOOR THE PRODUCT CHOSE,
-- WITHIN NABL 112A 7.8.5(b)(iv)'s stated range (>=5y, "at least 5-10 years"
-- for a minor) -- NOT a legal finding; see clinical/retention.py's
-- DEFAULT_ADULT_VCF_RETENTION_DAYS/DEFAULT_MINOR_VCF_RETENTION_DAYS for
-- where that same caveat travels with the numbers in code.
--
-- ONLY 'vcf' is configured here as of the 2026-09-09 ruling -- run_document
-- and report are no longer independently configurable: their period is
-- INHERITED from the vcf at creation (interpretations.retention_days,
-- reports.retention_days), never looked up here. A row that could be set
-- but silently ignored by every purge path is worse than no row at all, so
-- the surface was narrowed rather than left present-but-inert (an
-- engineering decision, not part of the ruling -- see
-- clinical/data_access.py::RETENTION_ARTEFACT_CLASSES).
--
-- retention_days is the ADULT override; retention_days_minor is the MINOR
-- override, independently nullable -- an organisation may set either, both,
-- or neither. Either column, when NULL, falls back to this codebase's own
-- product default (see clinical/retention.py) rather than to the other
-- column: an org that overrides only the adult number has not implicitly
-- chosen a minor number too.
CREATE TABLE retention_policies (
    org_id              UUID        NOT NULL,
    artefact_class      TEXT        NOT NULL,
    retention_days      INTEGER     NOT NULL CHECK (retention_days > 0),
    retention_days_minor INTEGER    CHECK (retention_days_minor IS NULL OR retention_days_minor > 0),
    created_at          TIMESTAMPTZ NOT NULL,
    created_by          UUID        NOT NULL,

    -- Org-scoped, like every reference in this schema (see fk_interp_parent's
    -- comment on the same point) -- one organisation's retention policy is
    -- not another's, and nothing here should make cross-org policy leakage
    -- structurally possible.
    PRIMARY KEY (org_id, artefact_class),
    CONSTRAINT fk_retention_policy_creator
        FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id)
);


-- ─── Phase 5d: Exception workflow (order exceptions and resolution tracking) ─

CREATE TABLE exceptions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id UUID NOT NULL REFERENCES organisations (org_id),
    order_id UUID NOT NULL,
    category TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    error_message TEXT,
    status TEXT NOT NULL CHECK (status IN ('open', 'escalated', 'resolved')),
    owner TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    last_resolved_by TEXT,
    last_resolved_at TIMESTAMPTZ,
    resolution_action TEXT,
    resolution_note TEXT,

    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TIMESTAMPTZ,
    next_retry_at TIMESTAMPTZ,

    CONSTRAINT exceptions_order_fk
        FOREIGN KEY (org_id, order_id) REFERENCES orders (org_id, order_id),
    CONSTRAINT exceptions_org_exception_unique UNIQUE (org_id, id)
);

CREATE INDEX idx_exceptions_org_order ON exceptions (org_id, order_id);
CREATE INDEX idx_exceptions_org_owner_status ON exceptions (org_id, owner, status)
    WHERE status = 'open';
CREATE INDEX idx_exceptions_reason_code ON exceptions (org_id, reason_code);
CREATE INDEX idx_exceptions_retry_scheduler ON exceptions (org_id, next_retry_at)
    WHERE status = 'open';


-- w129 GAP-1 -- THE ONE TABLE IN THIS SCHEMA THAT WAS NOT ORG-SCOPED, AND THE
-- ONLY PLACE A CROSS-TENANT WRITE WAS REACHABLE OVER AUTHENTICATED HTTP.
--
-- This table used to carry no org_id and to name `REFERENCES exceptions (id)`
-- alone. The consequence was measured, not reasoned (w129 Phase A): an
-- authenticated session in organisation B, issuing
-- PATCH /exceptions/{id} against an exception id belonging to organisation A,
-- left A's exception untouched -- the UPDATE is org-scoped and matched zero
-- rows, silently, because _execute never inspects rowcount -- and then
-- appended a 'resolve' row to A's APPEND-ONLY event history, carrying B's user
-- id as actor and B's free text as action_note. A could see the row (its
-- readers resolve the exception org-scoped first and then read events by the
-- already-validated id) and could not explain it: the only audit record of who
-- wrote it sat in B's audit partition, which A's Auditor cannot read.
--
-- The single-column FK was satisfied because the row existed GLOBALLY. That is
-- the whole defect in one clause: a foreign key that does not carry the tenant
-- asks "does this id exist?" when the question is "does this id exist HERE?".
--
-- The composite target it needed already existed, twelve lines above:
-- exceptions_org_exception_unique UNIQUE (org_id, id). It was simply not used.
-- With the FK composite, the contaminating row is not refused at runtime by
-- code anyone has to remember to write -- it is INEXPRESSIBLE, which is the
-- guarantee every other child table in this schema already had (see
-- users_org_user_unique's comment for why that unique key is not redundant).
--
-- org_id is NOT NULL and references organisations directly as well, so a row
-- cannot exist without naming its tenant even in the seconds before the
-- composite FK is checked.
CREATE TABLE exception_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id UUID NOT NULL REFERENCES organisations (org_id),
    exception_id UUID NOT NULL,
    actor TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL,
    -- w161 (migration 0005): THE AMENDMENT ACTION VOCABULARY. Four verbs, not
    -- three. `'amend_resolution'` is APPENDED rather than inserted, and the
    -- order matters: `pg_get_constraintdef` renders the list in the order it
    -- was written, and migration 0005 re-creates this constraint with the same
    -- four tokens in this same order so that a fresh database and an upgraded
    -- one carry one identical definition. Change the order here and the drift
    -- detector in test_w126m_schema_equivalence.py will report the two
    -- databases as different, correctly.
    --
    -- THE CONSTRAINT IS UNNAMED HERE AND NAMED IN 0005, ON PURPOSE. PostgreSQL
    -- names this `exception_events_action_check` -- it is the only unnamed
    -- CHECK on this table -- and 0005 DROPs and re-ADDs that exact name, so
    -- neither path invents an identifier the other does not have.
    --
    -- THE TOKEN CAME FROM THE HELD BRANCH w126-reresolve-amendment (95a33be),
    -- which names `'amend_resolution'` in its own schema.sql and in
    -- ExceptionEventAction.AMEND_RESOLUTION. Nothing else about that branch is
    -- imported. See 0005's header for the full derivation.
    --
    -- WHAT IS STILL NOT HERE: the held branch's
    -- `exception_events_amendment_names_its_target CHECK ((action =
    -- 'amend_resolution') = (amends_event_id IS NOT NULL))`. That is a
    -- SEMANTIC rule about what an amendment must carry, not a vocabulary, and
    -- it cannot be settled without ruling on the amendment verb -- which this
    -- wave is not authorised to do. It is carded for the verb's wave, where it
    -- is still additive: every row this schema can hold today satisfies the
    -- biconditional already.
    --
    -- AND STILL NOTHING WRITES ONE. `'amend_resolution'` is now a value the
    -- database will accept; no code in this repository produces it. The verb
    -- is the next authorisation's, exactly as `amends_event_id` was left by
    -- migration 0004.
    action TEXT NOT NULL CHECK (action IN ('open', 'resolve', 'reopen', 'amend_resolution')),
    action_note TEXT,

    -- w149 (migration 0004): THE AMENDMENT RELATIONSHIP, AND IT CARRIES THE
    -- TENANT. The event this row amends -- always another row of this same
    -- table. NULLABLE: an `open`, `resolve` or `reopen` amends nothing, and
    -- being NULL on every one of them is what makes it mean something when set.
    --
    -- THE HELD BRANCH w126 WROTE `amends_event_id UUID REFERENCES
    -- exception_events (id)` AND THAT SHAPE IS FORBIDDEN HERE. It is the exact
    -- defect the comment above this table describes: a single-column foreign
    -- key is satisfied because the row exists GLOBALLY, so an amendment could
    -- name an event belonging to another organisation and the database would
    -- accept it. The composite form below asks "does this id exist HERE?".
    --
    -- MATCH SIMPLE (the default) is correct and is a real difference from
    -- exception_events_org_exception_fk, whose two referencing columns are both
    -- NOT NULL. Here amends_event_id is nullable, so a NULL skips the check --
    -- which is the intent. When it is SET, org_id is NOT NULL, so both
    -- referencing columns are non-null and the check runs in full. The only way
    -- to evade MATCH SIMPLE is to null a referencing column, and nulling
    -- amends_event_id is nulling the amendment itself.
    --
    -- THE VOCABULARY ARRIVED IN 0005, THE PAIRING CHECK HAS NOT. This comment
    -- used to read "no action value denotes an amendment"; that stopped being
    -- true when migration 0005 (w161) widened the action CHECK above to admit
    -- `'amend_resolution'`, which is why it is rewritten here rather than left
    -- to rot. What the held branch ALSO carries and this schema still does not
    -- is `exception_events_amendment_names_its_target CHECK ((action =
    -- 'amend_resolution') = (amends_event_id IS NOT NULL))` -- a semantic rule
    -- about what an amendment must name, carded for the wave that rules the
    -- amendment verb. So an amendment event is now EXPRESSIBLE and still
    -- UNWRITTEN: `amends_event_id` appears in no INSERT in this repository
    -- outside the migration tests.
    amends_event_id UUID,

    CONSTRAINT exception_events_org_exception_fk
        FOREIGN KEY (exception_id, org_id) REFERENCES exceptions (id, org_id),

    -- The FOREIGN KEY TARGET for the self-reference below, derived from
    -- exceptions_org_exception_unique. Not redundant with the primary key: the
    -- primary key already enforces uniqueness, and this exists so that a
    -- foreign key can name (id, org_id) at all -- without it PostgreSQL answers
    -- 42830, "there is no unique constraint matching the given keys".
    CONSTRAINT exception_events_org_event_unique UNIQUE (org_id, id),

    CONSTRAINT exception_events_amends_event_fk
        FOREIGN KEY (amends_event_id, org_id) REFERENCES exception_events (id, org_id)
);

CREATE INDEX idx_exception_events_exception ON exception_events (org_id, exception_id, timestamp);


-- ─── append-only enforcement ────────────────────────────────────────────────
--
-- A comment saying "append-only" is not a control. These statements are.
-- Run them as the table owner, after creating the application's role; the
-- application connects as clinical_app and from that point CANNOT rewrite or
-- erase history, only add to it. Nothing in data_access.py is trusted to
-- respect this -- the privilege is simply absent.
--
-- Note the deliberate asymmetry: the app keeps INSERT and SELECT. An auditor
-- must be able to read the log; nobody, including the application, may edit it.
--
-- Correcting a mistaken entry is done by appending a correcting entry, which
-- is what an append-only log means. If UPDATE is ever granted back, this
-- table stops being evidence.

-- clinical_app is CREATED BY clinical/bootstrap.py, which must run against an
-- empty database BEFORE this file is applied. The grants below are real
-- statements and fail outright if the role does not exist; this comment used
-- to read "deployment, not here" and name no "there", so applying this schema
-- to a fresh database was impossible. See tests/test_bootstrap_empty_database.py,
-- which deliberately does not use the fixture that hid it.
--   CREATE ROLE clinical_app LOGIN PASSWORD '...';   -- done by clinical/bootstrap.py

-- Explicit grant required for hardened deployments. Stock Postgres grants
-- USAGE on the default 'public' schema to PUBLIC, so this omission is
-- invisible on a standard install and fails on a recreated or non-default
-- schema. The comment preserves the line against future removal.
GRANT USAGE ON SCHEMA public TO clinical_app;

GRANT  SELECT, INSERT         ON audit_log TO clinical_app;
REVOKE UPDATE, DELETE         ON audit_log FROM clinical_app;
REVOKE UPDATE, DELETE         ON audit_log FROM PUBLIC;
GRANT  USAGE, SELECT          ON SEQUENCE audit_log_log_id_seq TO clinical_app;

-- reviewer_claims and release_events are evidentiary records, and they are
-- held to audit_log's rule rather than the ordinary tables' rule for the same
-- reason audit_log is: both are exactly what someone would want to alter after
-- the fact. A reviewer's disagreement quietly edited into an agreement, or a
-- release event's consumer or content_hash rewritten after a report went out,
-- would leave no trace that anything had changed -- and GEPER's own rule
-- (spec 15.2, implementing ISO 15189 7.4.1.8 b)/d)) that the original is
-- never modified and never withdrawn from the record cannot be met by a
-- table the application is free to rewrite.
--
-- A wrong claim is corrected by appending a correcting claim that names the
-- one it replaces, which is what reviewer_claims.supersedes is for and what
-- append-only means, per the audit_log note above.
--
-- WITH NO EXCEPTION. There is no column-level UPDATE grant here and there
-- should never be one: the supersedes pointer is written at INSERT by the new
-- row, so correcting the record never requires touching an existing one.
-- These tables have exactly the privileges audit_log has, and a future
-- change that needs UPDATE on any of them is a design error rather than a
-- missing grant. amendments, amendment_notifications, and notification_read_receipts
-- are append-only by the same reasoning: an amendment, its notification, and read
-- receipts are recorded at creation and never touched again. The forward pointer
-- and read receipt are immutable once written.
-- fastq_sets is append-only for the same reason the tables above are: it
-- records what was observed on disk at a point in time, and a FASTQ set whose
-- paths or checksums could be rewritten afterwards is not evidence of what
-- arrived. There is no UPDATE grant and there should not be one -- see the
-- note on `state` at the table definition, which is the one place someone will
-- be tempted to ask for it.
GRANT  SELECT, INSERT ON fastq_sets TO clinical_app;
REVOKE UPDATE, DELETE ON fastq_sets FROM clinical_app;
REVOKE UPDATE, DELETE ON fastq_sets FROM PUBLIC;

GRANT  SELECT, INSERT ON reviewer_claims, release_events, amendments, amendment_notifications, notification_read_receipts TO clinical_app;
REVOKE UPDATE, DELETE ON reviewer_claims, release_events, amendments, amendment_notifications, notification_read_receipts FROM clinical_app;
REVOKE UPDATE, DELETE ON reviewer_claims, release_events, amendments, amendment_notifications, notification_read_receipts FROM PUBLIC;

-- w122: report_retractions and retraction_notifications join the append-only
-- block above, under the same "WITH NO EXCEPTION" rule and for the sharpest
-- version of the same reason: a retraction is a deliberate safety act, and a
-- retraction that could be edited or deleted after the fact would let a
-- withdrawal be un-said with no trace -- which is the invisible withdrawal
-- the immutability trigger exists to forbid, arriving by the other door.
--
-- A SEPARATE GRANT LINE, NOT AN ADDITION TO THE ONE ABOVE, so this wave's
-- diff cannot be misread as having touched the five tables that were already
-- there.
GRANT  SELECT, INSERT ON report_retractions, retraction_notifications TO clinical_app;
REVOKE UPDATE, DELETE ON report_retractions, retraction_notifications FROM clinical_app;
REVOKE UPDATE, DELETE ON report_retractions, retraction_notifications FROM PUBLIC;

-- D0b half one (human ruling, 2026-09-04): NOTHING DELETES. DELETE is revoked
-- on all nineteen of these, from clinical_app and from PUBLIC, in the same
-- belt-and-braces shape the append-only tables above use.
--
-- WHY IT COSTS NOTHING: there is not one DELETE statement in clinical/'s
-- production code -- measured, twice, at two different commits, not assumed.
-- The privilege being removed is one the application has never once exercised.
-- What it removes is the GAP between spec 15.1's "an approved report is
-- immutable" and a grant block that let the application delete the report
-- outright: the claim was resting on application code declining to do
-- something the database permitted, which is the same shape as an unverified
-- sign-off identity -- a guarantee asserted at a layer that cannot enforce it.
--
-- UPDATE DELIBERATELY STAYS. Deletion is unconditional and so a plain REVOKE
-- settles it; mutation is not, because reports are legitimately updated through
-- draft -> under_review -> approved -> released and a blanket REVOKE UPDATE
-- would break the state machine outright. State-conditional protection cannot
-- be expressed by a grant at all -- grants are per table, not per row -- so
-- that half is a separate design and a separate commit.
--
-- IF A DELETE IS EVER GENUINELY NEEDED, it is a design question and not a
-- missing grant: retention already answered the one real case by TOMBSTONING
-- rather than deleting (D4), which is why clinical_retention holds UPDATE and
-- is refused DELETE below.
GRANT  SELECT, INSERT, UPDATE
    ON organisations, users, totp_backup_codes, role_assignments, sessions,
       patients, external_identifiers, consents, tests, test_genes, orders, samples,
       sequencing_runs, reports,
       exceptions, exception_events, retention_policies,
       -- w130. EXACTLY the privileges users and sessions hold, and no more:
       -- both are mutated in place (the lockout counter, the idle window, the
       -- terminated_at stamp), so UPDATE is required and is not a widening.
       -- DELETE is absent here as it is for every table above, under the same
       -- D0b ruling: nothing deletes.
       patient_logins, patient_sessions
    TO clinical_app;

-- D0b, the free win (human ruling, 2026-09-04): interpretations and vcfs are
-- INSERT-ONLY for clinical_app. They are absent from the UPDATE grant above and
-- the privilege is revoked explicitly below, from clinical_app and from PUBLIC.
--
-- WHY IT COSTS NOTHING: clinical_app's legitimate UPDATE count on both tables is
-- ZERO -- enumerated by parsing every SQL-executing call site and constant-folding
-- its statement, not by searching for a name. Every write either role makes to
-- these two tables is one of five:
--     data_access.py:1649  create_vcf()               INSERT
--     data_access.py:1723  create_interpretation()    INSERT
--     data_access.py:1844  create_reanalysis()        INSERT   (spec 15.3: re-analysis
--                              creates a NEW interpretation, it never updates the old one)
--     retention.py:310     _purge_interpretations()   UPDATE   -- clinical_RETENTION
--     retention.py:358     _purge_vcfs()              UPDATE   -- clinical_RETENTION
-- The two UPDATEs belong to a different role, which keeps its grant below. So this
-- removes a privilege the application has never once exercised, exactly as the
-- DELETE revoke above did.
--
-- WHAT IT BUYS, AND IT IS NOT SMALL: interpretations.run_document is the evidence a
-- report's content hash is computed over. It is written at INSERT and never updated.
-- While clinical_app held UPDATE, a rewritten run_document would make
-- verify_report_integrity pass against tampered content -- the hash would still match,
-- because the thing it is a hash OF had moved. Detection could not see it. This closes
-- that by PREVENTION rather than detection, and needs no trigger, no column-level
-- grant, no new role and no state-conditional logic, because the intended surface here
-- is unconditional: never updated, by anyone, in any state.
--
-- Contrast reports, immediately above, where UPDATE deliberately stays: that table IS
-- legitimately updated through its state machine, so protecting it is state-conditional
-- and a grant cannot express it. That is the trigger's job, not this commit's.
GRANT  SELECT, INSERT ON interpretations, vcfs TO clinical_app;
REVOKE UPDATE         ON interpretations, vcfs FROM clinical_app;
REVOKE UPDATE         ON interpretations, vcfs FROM PUBLIC;
REVOKE DELETE
    ON organisations, users, totp_backup_codes, role_assignments, sessions,
       patients, external_identifiers, consents, tests, test_genes, orders, samples,
       sequencing_runs, vcfs, interpretations, reports,
       exceptions, exception_events, retention_policies
    FROM clinical_app;
REVOKE DELETE
    ON organisations, users, totp_backup_codes, role_assignments, sessions,
       patients, external_identifiers, consents, tests, test_genes, orders, samples,
       sequencing_runs, vcfs, interpretations, reports,
       exceptions, exception_events, retention_policies
    FROM PUBLIC;


-- ─── Phase 7 commit 4: the retention principal (spec 22, human ruling D0c) ──
--
-- "clinical_app's REVOKE stays ABSOLUTE -- the application still cannot
-- delete, which is what every claim rests on." clinical_app's own grants
-- above are UNCHANGED by this commit: no new privilege, on any table, is
-- given to clinical_app here. Retention is performed by a second, distinct,
-- narrowly-privileged login role instead -- the composition god's dispatch
-- named: D0 was framed as "who holds the DELETE grant" but D4 ruled
-- tombstone, not delete, so what this role actually needs is UPDATE (to
-- write tombstoned_at/tombstoned_by) and enough SELECT to decide what is
-- eligible, plus INSERT on audit_log so a purge is itself an audited act
-- (D7). It needs no DELETE anywhere -- tombstoning never removes a row.
--
-- Scope of what clinical_retention can touch is deliberately narrow and
-- named explicitly rather than inherited: the three artefact classes wired
-- to an actual purge path this commit (vcfs, interpretations, reports),
-- retention_policies, release_events and amendments (read-only, to compute
-- a release anchor and a live-descendant check), users (read-only, to
-- attribute a purge to the org's existing Phase 5c system principal --
-- see clinical/retention.py), and INSERT-only on audit_log, matching
-- clinical_app's own audit_log privilege exactly: the retention principal
-- can account for what it did and can rewrite nothing, including its own
-- account of itself.
--
-- retention_policies's SELECT grant here PREDATES human ruling D2's
-- 2026-09-09 age-conditional re-ruling and is UNUSED by
-- RetentionPrincipal as of that change: each of vcfs/interpretations/
-- reports now carries its own already-resolved retention_days (set once,
-- at creation, by clinical_app -- see clinical/data_access.py::create_vcf),
-- and purge_expired() reads that column directly rather than re-consulting
-- retention_policies per purge. Left in place rather than revoked: an
-- unused SELECT grant is not a hazard the way an unused UPDATE/DELETE
-- grant would be, and this commit's boundary is the age-conditional floor
-- and its propagation, not clinical_retention's privilege surface (see
-- the open FINDING-clinical-retention-holds-TABLE-level-UPDATE card,
-- deliberately untouched here for the same reason).
--
-- reviewer_claims, release_events, amendments and amendment_notifications:
-- EXTENDED here (human ruling, tombstone-cascade, 2026-09-09, following
-- D2) -- these four are no longer untouched. Each gains a
-- tombstoned_at/tombstoned_by pair (see each table's own comment above)
-- that clinical_retention stamps IN THE SAME TRANSACTION as the parent
-- artefact it hangs off (an interpretation for reviewer_claims; a report
-- for release_events and, via original_report_id, amendments and
-- amendment_notifications) -- never independently audited, never
-- independently purged, per the human's ruling that these four "are
-- artefacts of a specific clinical action on a specific VCF, not records
-- with standing of their own." Column-level UPDATE grants, not table-
-- level -- a deliberate choice for these four NEW grants (unlike
-- vcfs/interpretations/reports above, which predate this decision and
-- are Ryan's own open finding, untouched here per the dispatch's
-- boundary) precisely so this commit does not introduce a fresh instance
-- of the same over-broad-grant shape into the schema.
--
-- notification_read_receipts: EXTENDED here too (human ruling,
-- 2026-09-09/10, in direct answer to the residual gap named above --
-- this comment previously said it was NOT extended; that was true only
-- through the prior dispatch). A receipt for a since-tombstoned
-- notification is now cascade-tombstoned alongside it, IN THE SAME
-- TRANSACTION, looked up by the receipt's own notification_id -- one
-- more hop past amendment_notifications, same column-level-grant shape
-- as the other four, same "no independent audit entry, no independent
-- purge" reasoning.
GRANT  USAGE                       ON SCHEMA public TO clinical_retention;
GRANT  SELECT                      ON retention_policies, release_events, amendments, users TO clinical_retention;
GRANT  SELECT                      ON reviewer_claims, amendment_notifications, notification_read_receipts TO clinical_retention;
GRANT  SELECT, UPDATE              ON vcfs, interpretations, reports TO clinical_retention;
GRANT  UPDATE (tombstoned_at, tombstoned_by)
    ON reviewer_claims, release_events, amendments, amendment_notifications, notification_read_receipts
    TO clinical_retention;
-- w122, human ruling E8: a retraction and its notification obligations
-- cascade-tombstone WITH the report they are about -- same category as the
-- five above ("artefacts of a specific clinical action ... not records with
-- standing of their own"), same COLUMN-LEVEL grant shape rather than the
-- table-level one, so this wave introduces no fresh instance of the
-- over-broad-grant shape. E8 also settles what does NOT change: the purge
-- eligibility query in RetentionPrincipal::_purge_reports is untouched -- a
-- retraction neither shortens the window nor blocks the purge the way a live
-- amendment does (D6).
GRANT  SELECT                      ON report_retractions, retraction_notifications TO clinical_retention;
GRANT  UPDATE (tombstoned_at, tombstoned_by)
    ON report_retractions, retraction_notifications
    TO clinical_retention;
REVOKE DELETE
    ON vcfs, interpretations, reports, reviewer_claims, release_events, amendments, amendment_notifications, notification_read_receipts
    FROM clinical_retention;
REVOKE DELETE ON report_retractions, retraction_notifications FROM clinical_retention;
GRANT  INSERT                      ON audit_log TO clinical_retention;
GRANT  USAGE, SELECT               ON SEQUENCE audit_log_log_id_seq TO clinical_retention;


-- ─── D0b half two: content immutability (BEFORE UPDATE triggers) ───────────
--
-- Measured, not assumed (card phase7-d0b-approved-report-privilege-layer-
-- protection): a CHECK constraint cannot reference OLD ("missing FROM-clause
-- entry for table \"old\""). Row Level Security cannot compare OLD to NEW --
-- USING sees the old row, WITH CHECK sees the new row, nothing sees both --
-- and it fails SILENTLY (rowcount=0, no error), which would have broken
-- release: approved -> released is a legitimate UPDATE of an
-- already-approved row (data_access.py's _release_report), and
-- release_events is inserted FIRST, so a silently-refused state write would
-- release a report that still said "approved". Worse than no protection.
-- A BEFORE UPDATE TRIGGER is the only mechanism of the three that can see
-- both old and new, raise loudly, and still let a legitimate state advance
-- through.
--
-- THE RULE, human ruling: "state may ADVANCE, content may NOT CHANGE."
-- Not "an approved report may not be updated" -- that is the RLS finding
-- restated, and it is wrong for the same reason.
--
-- WHAT EACH TABLE'S PROTECTION BUYS (human ruling, stated per table so it
-- survives into the schema rather than living only in chat):
--   reports.content_hash: DETECTION. verify_report_integrity() recomputes
--     the hash and compares it against the value STORED on this row
--     (data_access.py, `return current_hash == stored_hash`). Protecting
--     the stored value does not stop an attacker altering run_document or
--     reviewer_claims -- it stops them making the ALTERED content verify,
--     by denying them the one thing that would let a lie pass the check.
--   interpretations.run_document: PREVENTION. There is no verification
--     step for this column the way there is for reports -- protecting it
--     is the only thing standing between the row and a silent rewrite.
--   vcfs (vcf_path, content_hash): PREVENTION, and it also protects the
--     MEANING of interpretations.submission_key (Phase 4a), which is
--     derived from this row's content_hash at submission time and would
--     silently stop matching what it was computed from if this row could
--     be altered afterward.
--
-- EXEMPTION, KEYED ON PRIVILEGE NOT ON current_user (human ruling 4, verbatim:
-- "Role names are strings that change; a privilege check is what the
-- guarantee actually rests on"). tombstoned_at/tombstoned_by are the one
-- pair of columns a non-application principal (clinical_retention) may
-- write. The trigger below checks has_column_privilege(current_user,
-- TG_TABLE_NAME, 'tombstoned_by', 'UPDATE') rather than current_user =
-- 'clinical_retention' -- a role-name check would silently stop working
-- the moment the role is renamed, and would not follow a grant given to
-- some future second retention-capable role. The privilege check follows
-- the grant, wherever it goes. This is why clinical_app's own UPDATE on
-- reports/interpretations/vcfs is rebuilt at COLUMN level, excluding
-- tombstoned_at/tombstoned_by, near the end of this file: the privilege the
-- trigger keys on must actually distinguish the two roles, and clinical_app's
-- original blanket table-level UPDATE (from the big GRANT above) would
-- otherwise make the check pass for it too -- see that section's own comment
-- for why a column-level REVOKE alone does not achieve this.
--
-- BINDS THE SUPERUSER TOO (human ruling 3): a plain trigger fires for every
-- role including superuser -- there is no automatic bypass the way Row
-- Level Security bypasses the table owner and superuser by default. Nothing
-- in the function below checks for or exempts a superuser role; the
-- content-immutability checks are pure OLD/NEW value comparisons with no
-- privilege escape at all, so no role, however privileged, can pass them.
-- A migration that genuinely needs to touch protected content is a
-- deliberate act that disables the trigger explicitly
-- (ALTER TABLE ... DISABLE TRIGGER ...) and re-enables it afterward; silent
-- bypass is what this trigger exists to remove.
--
-- LOUD REFUSAL (human ruling 2): RAISE EXCEPTION aborts the statement (and,
-- inside a transaction, the transaction) rather than silently doing
-- nothing, which is the RLS finding's exact failure mode. This means
-- data_access.py's write paths to these three tables can now fail in a way
-- they structurally could not before -- see ImmutabilityViolationError in
-- data_access.py, and _execute()'s translation of SQLSTATE P0001 into it.
--
-- NOT COVERED HERE: DELETE. That REVOKE landed separately (Ryan, D0b half
-- one, phase7-d0b-approved-report-privilege-layer-protection). This trigger
-- adds UPDATE protection on top of it; it does not touch DELETE grants.

CREATE OR REPLACE FUNCTION enforce_content_immutability() RETURNS TRIGGER AS $$
BEGIN
    IF TG_TABLE_NAME = 'reports' THEN
        -- state: mostly mutable, EXCEPT an approved or released report may
        -- not be walked backwards. This check was added after the original
        -- design here treated state as "always mutable, transition legality
        -- is the application's job" -- defensible when state was assumed to
        -- be an application-controlled workflow column. An audit (Ryan,
        -- test_report_state_is_a_control.py) established that premise was
        -- false: require_release() -- "the one gate every delivery path
        -- calls", data_access.py:4385 -- and create_amendment(),
        -- data_access.py:4449, both refuse unless state is approved or
        -- released. state GATES DELIVERY, so it is a control, and a control
        -- must not be freely rewritable by the principal it constrains.
        -- `UPDATE reports SET state = 'draft'` on an approved report was
        -- measured PERMITTED for clinical_app and for the superuser before
        -- this check existed -- an approved report could be walked back and
        -- effectively withdrawn from the record without touching a single
        -- content column, which no grant can see and only a trigger (it
        -- alone holds OLD and NEW together) can refuse.
        --
        -- The one forward transition past approval stays legal: approved ->
        -- released is exactly what _release_report performs. Everything
        -- else that moves state away from approved or released -- including
        -- released -> anything, since release is the platform's exit and
        -- nothing legitimately reopens it -- is refused. draft ->
        -- under_review -> approved and returned -> under_review are
        -- untouched by this check (OLD.state is neither approved nor
        -- released), so the application's own workflow preconditions still
        -- govern every transition below approval, same as before.
        IF OLD.state IN ('approved', 'released')
            AND NEW.state IS DISTINCT FROM OLD.state
            AND NOT (OLD.state = 'approved' AND NEW.state = 'released')
        THEN
            RAISE EXCEPTION 'reports: an approved or released report cannot have its state walked back (report %, % -> %)', OLD.id, OLD.state, NEW.state;
        END IF;

        -- Everything else about state: unchecked by this trigger. Spec
        -- 13.1's state machine below approval (draft -> under_review ->
        -- approved, returned -> under_review) is enforced by application
        -- preconditions, not here -- this trigger asks "is this transition
        -- legal" only for the one boundary a control's own state can be
        -- walked back across (approved/released), and otherwise still only
        -- ever asks "did content change".
        --
        -- approver_id/approved_at/content_hash: write-once together (the
        -- reports_approval_complete CHECK already requires all three NULL
        -- or all three set). Legal exactly once, at approval, moving from
        -- NULL to a value; frozen forever after. _approve_report only ever
        -- reaches this UPDATE when state = 'under_review', which the
        -- reports_released_states_need_approval CHECK guarantees means
        -- approver_id IS NULL, so this never fires against a genuine
        -- approval -- it exists for what a bug or a raw-SQL bypass would
        -- attempt.
        IF OLD.approver_id IS NOT NULL AND (
            NEW.approver_id IS DISTINCT FROM OLD.approver_id OR
            NEW.approved_at IS DISTINCT FROM OLD.approved_at OR
            NEW.content_hash IS DISTINCT FROM OLD.content_hash
        ) THEN
            RAISE EXCEPTION 'reports: approval facts are immutable once set (report %)', OLD.id;
        END IF;

        -- identity and provenance: never legitimately change after INSERT.
        IF NEW.org_id IS DISTINCT FROM OLD.org_id
            OR NEW.interpretation_id IS DISTINCT FROM OLD.interpretation_id
            OR NEW.created_at IS DISTINCT FROM OLD.created_at
            OR NEW.created_by IS DISTINCT FROM OLD.created_by
        THEN
            RAISE EXCEPTION 'reports: identity and provenance columns are immutable (report %)', OLD.id;
        END IF;

        -- tombstoned_at/tombstoned_by: privilege-gated, see comment above.
        IF (NEW.tombstoned_at IS DISTINCT FROM OLD.tombstoned_at
            OR NEW.tombstoned_by IS DISTINCT FROM OLD.tombstoned_by)
            AND NOT has_column_privilege(current_user, TG_TABLE_NAME, 'tombstoned_by', 'UPDATE')
        THEN
            RAISE EXCEPTION 'reports: tombstoning requires the retention principal''s privilege (report %)', OLD.id;
        END IF;

    ELSIF TG_TABLE_NAME = 'interpretations' THEN
        -- No column here is ever legitimately rewritten after INSERT --
        -- unlike reports, interpretations has no state machine and no
        -- write-once-then-frozen fact pattern. Full immutability except the
        -- privilege-gated tombstone pair.
        IF NEW.org_id IS DISTINCT FROM OLD.org_id
            OR NEW.vcf_id IS DISTINCT FROM OLD.vcf_id
            OR NEW.run_document IS DISTINCT FROM OLD.run_document
            OR NEW.submission_key IS DISTINCT FROM OLD.submission_key
            OR NEW.parent_interpretation_id IS DISTINCT FROM OLD.parent_interpretation_id
            OR NEW.created_at IS DISTINCT FROM OLD.created_at
            OR NEW.created_by IS DISTINCT FROM OLD.created_by
        THEN
            RAISE EXCEPTION 'interpretations: content and lineage columns are immutable (interpretation %)', OLD.id;
        END IF;

        IF (NEW.tombstoned_at IS DISTINCT FROM OLD.tombstoned_at
            OR NEW.tombstoned_by IS DISTINCT FROM OLD.tombstoned_by)
            AND NOT has_column_privilege(current_user, TG_TABLE_NAME, 'tombstoned_by', 'UPDATE')
        THEN
            RAISE EXCEPTION 'interpretations: tombstoning requires the retention principal''s privilege (interpretation %)', OLD.id;
        END IF;

    ELSIF TG_TABLE_NAME = 'vcfs' THEN
        -- Same reasoning as interpretations: nothing here is legitimately
        -- rewritten after INSERT except the tombstone pair.
        IF NEW.org_id IS DISTINCT FROM OLD.org_id
            OR NEW.sequencing_run_id IS DISTINCT FROM OLD.sequencing_run_id
            OR NEW.vcf_path IS DISTINCT FROM OLD.vcf_path
            OR NEW.content_hash IS DISTINCT FROM OLD.content_hash
            OR NEW.created_at IS DISTINCT FROM OLD.created_at
            OR NEW.created_by IS DISTINCT FROM OLD.created_by
        THEN
            RAISE EXCEPTION 'vcfs: content columns are immutable (vcf %)', OLD.id;
        END IF;

        IF (NEW.tombstoned_at IS DISTINCT FROM OLD.tombstoned_at
            OR NEW.tombstoned_by IS DISTINCT FROM OLD.tombstoned_by)
            AND NOT has_column_privilege(current_user, TG_TABLE_NAME, 'tombstoned_by', 'UPDATE')
        THEN
            RAISE EXCEPTION 'vcfs: tombstoning requires the retention principal''s privilege (vcf %)', OLD.id;
        END IF;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_reports_content_immutability
    BEFORE UPDATE ON reports
    FOR EACH ROW EXECUTE FUNCTION enforce_content_immutability();

CREATE TRIGGER trg_interpretations_content_immutability
    BEFORE UPDATE ON interpretations
    FOR EACH ROW EXECUTE FUNCTION enforce_content_immutability();

CREATE TRIGGER trg_vcfs_content_immutability
    BEFORE UPDATE ON vcfs
    FOR EACH ROW EXECUTE FUNCTION enforce_content_immutability();

-- MEASURED, NOT ASSUMED: a column-level REVOKE cannot narrow a broader
-- TABLE-LEVEL GRANT that already covers that column -- has_column_privilege()
-- checks both and returns true if EITHER authorises it, so a plain
-- REVOKE UPDATE (tombstoned_at, tombstoned_by) ON ... FROM clinical_app
-- does nothing while the blanket GRANT SELECT, INSERT, UPDATE ... TO
-- clinical_app above still stands. The table-level grant has to be revoked
-- and rebuilt at column level for exactly what clinical_app's own code
-- writes.
--
-- reports: clinical_app writes state (submit_for_review, _release_report)
-- and approver_id/approved_at/content_hash together, once, at approval
-- (_approve_report). tombstoned_at/tombstoned_by are excluded from the
-- re-grant on purpose -- that exclusion IS the distinguishing privilege
-- has_column_privilege() checks for in the trigger above.
--
-- interpretations and vcfs: clinical_app has NO legitimate UPDATE path to
-- either table at all -- grep confirms zero UPDATE statements touching
-- either anywhere in data_access.py; every column on both tables is written
-- once at INSERT and never again except by clinical_retention's tombstone
-- write. So no column-level UPDATE grant follows for clinical_app on
-- either table -- not even a narrowed one.
REVOKE UPDATE ON reports, interpretations, vcfs FROM clinical_app;
GRANT UPDATE (state, approver_id, approved_at, content_hash) ON reports TO clinical_app;


-- ─── Migration 0010. CNV / structural-variant call sets ─────────────────────────────────────────────
--
-- The DDL of `clinical/migrations/0010_call_sets.sql`, minus its preflight (a new database has none of the
-- rows or tables that preflight guards). Kept equal to the migration by test_w126m_schema_equivalence.py and
-- test_callset_migration.py. Read that file for the design.

-- ─── helpers (all read-only; search_path pinned; names schema-qualified) ─────
CREATE FUNCTION public.actor_holds_role(p_org UUID, p_user UUID, p_role TEXT) RETURNS BOOLEAN
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT EXISTS (
        SELECT 1 FROM public.role_assignments
         WHERE org_id = p_org AND user_id = p_user AND role = p_role AND revoked_at IS NULL)
$$;

-- The actor the APPLICATION says is acting in this transaction (SET LOCAL clinical.actor_id).
CREATE FUNCTION public.actor_context() RETURNS UUID
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT nullif(pg_catalog.current_setting('clinical.actor_id', true), '')::uuid
$$;


-- ─── caller_approvals: append-only log; the CURRENT state of a (name, version, class) is its latest row ─
CREATE TABLE public.caller_approvals (
    org_id         UUID        NOT NULL,
    id             UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    seq            BIGINT      GENERATED ALWAYS AS IDENTITY UNIQUE,
    caller_name    TEXT        NOT NULL CHECK (caller_name    = btrim(caller_name)    AND length(caller_name)    BETWEEN 1 AND 100),
    caller_version TEXT        NOT NULL CHECK (caller_version = btrim(caller_version) AND length(caller_version) BETWEEN 1 AND 100),
    record_class   TEXT        NOT NULL CHECK (record_class IN ('cnv', 'sv')),
    event_type     TEXT        NOT NULL CHECK (event_type IN ('proposed', 'approved', 'retired')),
    actor_id       UUID        NOT NULL,
    actor_role     TEXT        NOT NULL,
    occurred_at    TIMESTAMPTZ NOT NULL,
    basis          TEXT        NOT NULL CHECK (length(btrim(basis)) > 0),
    CONSTRAINT fk_ca_actor FOREIGN KEY (org_id, actor_id) REFERENCES public.users (org_id, user_id),
    CONSTRAINT uk_ca_org_id UNIQUE (org_id, id),
    CONSTRAINT ca_role_for_event CHECK (
        (event_type = 'proposed' AND actor_role = 'Administrator')
        OR (event_type IN ('approved', 'retired') AND actor_role = 'Approver'))
);
CREATE INDEX caller_approvals_key ON public.caller_approvals (org_id, record_class, caller_name, caller_version, seq DESC);

CREATE FUNCTION public.caller_state(p_org UUID, p_name TEXT, p_version TEXT, p_class TEXT) RETURNS TEXT
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT event_type FROM public.caller_approvals
     WHERE org_id = p_org AND caller_name = p_name AND caller_version = p_version AND record_class = p_class
     ORDER BY seq DESC LIMIT 1
$$;


-- ─── call_sets: immutable evidence record; content removable ONLY by complete redaction ─
CREATE TABLE public.call_sets (
    org_id               UUID        NOT NULL,
    id                   UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sequencing_run_id    UUID        NOT NULL,
    record_class         TEXT        NOT NULL CHECK (record_class IN ('cnv', 'sv')),
    assembly             TEXT        NOT NULL CHECK (assembly IN ('GRCh37', 'GRCh38')),
    caller_name          TEXT        NOT NULL CHECK (caller_name = btrim(caller_name) AND length(caller_name) BETWEEN 1 AND 100),
    caller_version       TEXT        CHECK (caller_version IS NULL OR (caller_version = btrim(caller_version) AND length(caller_version) BETWEEN 1 AND 100)),
    caller_in_header     TEXT,
    caller_approved_at_submission BOOLEAN NOT NULL,              -- SET BY TRIGGER; informational snapshot only
    vcf_sample_name      TEXT        NOT NULL CHECK (length(btrim(vcf_sample_name)) > 0),
    source_filename      TEXT        NOT NULL CHECK (length(source_filename) BETWEEN 1 AND 255 AND source_filename !~ '[/\\]'),
    source_vcf           BYTEA       CHECK (source_vcf IS NULL OR octet_length(source_vcf) BETWEEN 1 AND 67108864),   -- NULL ONLY after redaction
    source_content_hash  CHAR(64)    NOT NULL CHECK (source_vcf IS NULL OR source_content_hash = encode(sha256(source_vcf), 'hex')),
    parser_version       TEXT        NOT NULL CHECK (length(btrim(parser_version)) > 0),
    parsed_document      JSONB,                                                                                  -- NULL ONLY after redaction
    supersedes_id        UUID,
    resubmission_of      UUID,
    seq                  BIGINT      GENERATED ALWAYS AS IDENTITY UNIQUE,
    created_at           TIMESTAMPTZ NOT NULL,
    created_by           UUID        NOT NULL,
    retention_days       INTEGER     NOT NULL CHECK (retention_days > 0),                                        -- snapshot at creation (H-3)
    tombstoned_at        TIMESTAMPTZ,
    tombstoned_by        UUID,
    content_redacted_at  TIMESTAMPTZ,
    content_redacted_by  UUID,

    CONSTRAINT fk_callset_run      FOREIGN KEY (org_id, sequencing_run_id) REFERENCES public.sequencing_runs (org_id, id),
    CONSTRAINT fk_callset_creator  FOREIGN KEY (org_id, created_by)        REFERENCES public.users (org_id, user_id),
    CONSTRAINT fk_callset_tomb     FOREIGN KEY (org_id, tombstoned_by)     REFERENCES public.users (org_id, user_id),
    CONSTRAINT fk_callset_redactor FOREIGN KEY (org_id, content_redacted_by) REFERENCES public.users (org_id, user_id),
    CONSTRAINT callset_tombstone_complete CHECK ((tombstoned_at IS NULL) = (tombstoned_by IS NULL)),
    CONSTRAINT callset_redaction_complete CHECK ((content_redacted_at IS NULL) = (content_redacted_by IS NULL)),
    -- content is present XOR (redacted AND both content columns are NULL AND the record is tombstoned)
    CONSTRAINT callset_content_state CHECK (
        (content_redacted_at IS NULL     AND source_vcf IS NOT NULL AND parsed_document IS NOT NULL)
        OR (content_redacted_at IS NOT NULL AND source_vcf IS NULL     AND parsed_document IS NULL AND tombstoned_at IS NOT NULL)),
    CONSTRAINT uk_callset_org_id   UNIQUE (org_id, id),
    CONSTRAINT uk_callset_lineage  UNIQUE (org_id, id, sequencing_run_id, record_class),
    CONSTRAINT fk_callset_supersedes FOREIGN KEY (org_id, supersedes_id, sequencing_run_id, record_class)
        REFERENCES public.call_sets (org_id, id, sequencing_run_id, record_class),
    CONSTRAINT callset_not_self_superseding CHECK (supersedes_id IS NULL OR supersedes_id <> id),
    CONSTRAINT fk_callset_resubmission FOREIGN KEY (org_id, resubmission_of) REFERENCES public.call_sets (org_id, id),
    CONSTRAINT callset_not_self_resubmission CHECK (resubmission_of IS NULL OR resubmission_of <> id),
    CONSTRAINT callset_doc_envelope CHECK (
        parsed_document IS NULL
        OR (jsonb_typeof(parsed_document) = 'object'
            AND parsed_document->>'schema_version' = '1'
            AND parsed_document->>'assembly'       = assembly
            AND parsed_document->>'record_class'   = record_class
            AND jsonb_typeof(parsed_document->'records') = 'array'
            AND (parsed_document->'counts'->>'records')::int = jsonb_array_length(parsed_document->'records')
            AND octet_length(parsed_document::text) <= 134217728))
);
CREATE INDEX        callsets_content       ON public.call_sets (org_id, sequencing_run_id, record_class, source_content_hash);
CREATE INDEX        callsets_hash          ON public.call_sets (org_id, source_content_hash);
CREATE INDEX        callsets_successor     ON public.call_sets (org_id, supersedes_id) WHERE supersedes_id IS NOT NULL;
CREATE INDEX        callsets_run           ON public.call_sets (org_id, sequencing_run_id);


-- ─── call_set_events: append-only lifecycle ───────────────────────────────────
CREATE TABLE public.call_set_events (
    org_id              UUID        NOT NULL,
    id                  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    seq                 BIGINT      GENERATED ALWAYS AS IDENTITY UNIQUE,
    call_set_id         UUID        NOT NULL,
    event_type          TEXT        NOT NULL CHECK (event_type IN (
        'submitted', 'validated', 'rejected', 'withdrawn', 'superseded',
        'retraction_requested', 'retraction_declined', 'retracted')),
    actor_id            UUID        NOT NULL,
    actor_role          TEXT        NOT NULL,
    occurred_at         TIMESTAMPTZ NOT NULL,
    reason              TEXT,
    checks              JSONB       NOT NULL DEFAULT '{}'::jsonb,
    related_call_set_id UUID,
    responds_to         UUID,
    caller_approval_id  UUID,
    tombstoned_at       TIMESTAMPTZ,
    tombstoned_by       UUID,

    CONSTRAINT fk_cse_set     FOREIGN KEY (org_id, call_set_id)         REFERENCES public.call_sets (org_id, id),
    CONSTRAINT fk_cse_actor   FOREIGN KEY (org_id, actor_id)            REFERENCES public.users (org_id, user_id),
    CONSTRAINT fk_cse_related FOREIGN KEY (org_id, related_call_set_id) REFERENCES public.call_sets (org_id, id),
    CONSTRAINT fk_cse_tomb    FOREIGN KEY (org_id, tombstoned_by)       REFERENCES public.users (org_id, user_id),
    CONSTRAINT uk_cse_org_id  UNIQUE (org_id, id),
    CONSTRAINT fk_cse_responds FOREIGN KEY (org_id, responds_to)        REFERENCES public.call_set_events (org_id, id),
    CONSTRAINT fk_cse_approval FOREIGN KEY (org_id, caller_approval_id) REFERENCES public.caller_approvals (org_id, id),
    CONSTRAINT cse_tombstone_complete CHECK ((tombstoned_at IS NULL) = (tombstoned_by IS NULL)),
    CONSTRAINT cse_role_for_event CHECK (
        (event_type IN ('submitted', 'withdrawn') AND actor_role = 'Lab technician')
        OR (event_type IN ('validated', 'rejected', 'retraction_requested', 'superseded') AND actor_role = 'Interpreter')
        OR (event_type IN ('retracted', 'retraction_declined') AND actor_role = 'Approver')),
    CONSTRAINT cse_reason_required CHECK (
        event_type IN ('submitted', 'validated', 'superseded')
        OR (reason IS NOT NULL AND length(btrim(reason)) > 0)),
    CONSTRAINT cse_checks_shape CHECK (
        (event_type = 'validated'
            AND checks = '{"sample_identity": true, "assembly": true, "caller": true}'::jsonb)
        OR (event_type = 'retracted'
            AND checks IN ('{}'::jsonb, '{"reason_code": "wrong_run_placement"}'::jsonb))
        OR (event_type NOT IN ('validated', 'retracted') AND checks = '{}'::jsonb)),
    CONSTRAINT cse_related_iff_superseded CHECK ((event_type = 'superseded') = (related_call_set_id IS NOT NULL)),
    CONSTRAINT cse_approval_iff_validated CHECK ((event_type = 'validated') = (caller_approval_id IS NOT NULL)),
    CONSTRAINT cse_responds_shape CHECK (
        (event_type = 'retraction_declined' AND responds_to IS NOT NULL)
        OR (event_type = 'retracted')
        OR (event_type NOT IN ('retraction_declined', 'retracted') AND responds_to IS NULL))
);
CREATE UNIQUE INDEX cse_one_submitted   ON public.call_set_events (org_id, call_set_id) WHERE event_type = 'submitted';
CREATE UNIQUE INDEX cse_one_decision    ON public.call_set_events (org_id, call_set_id) WHERE event_type IN ('validated', 'rejected', 'withdrawn');
CREATE UNIQUE INDEX cse_one_superseded  ON public.call_set_events (org_id, call_set_id) WHERE event_type = 'superseded';
CREATE UNIQUE INDEX cse_one_retraction  ON public.call_set_events (org_id, call_set_id) WHERE event_type = 'retracted';
CREATE UNIQUE INDEX cse_one_answer      ON public.call_set_events (org_id, responds_to) WHERE event_type = 'retraction_declined';
CREATE INDEX        cse_set             ON public.call_set_events (org_id, call_set_id, seq);

-- ─── derived state ────────────────────────────────────────────────────────────
CREATE FUNCTION public.call_set_state(p_org UUID, p_id UUID) RETURNS TEXT
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT CASE e.event_type WHEN 'submitted' THEN 'pending_validation' ELSE e.event_type END
      FROM public.call_set_events e
     WHERE e.org_id = p_org AND e.call_set_id = p_id
       AND e.event_type IN ('submitted', 'validated', 'rejected', 'withdrawn', 'superseded', 'retracted')
     ORDER BY e.seq DESC LIMIT 1
$$;

CREATE FUNCTION public.open_retraction_request(p_org UUID, p_id UUID) RETURNS UUID
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT r.id FROM public.call_set_events r
     WHERE r.org_id = p_org AND r.call_set_id = p_id AND r.event_type = 'retraction_requested'
       AND NOT EXISTS (SELECT 1 FROM public.call_set_events d
                        WHERE d.org_id = r.org_id AND d.call_set_id = r.call_set_id
                          AND d.event_type = 'retraction_declined' AND d.responds_to = r.id)
     ORDER BY r.seq DESC LIMIT 1
$$;


-- ─── TRIGGER: call_sets BEFORE INSERT ─────────────────────────────────────────
CREATE FUNCTION public.call_sets_before_insert() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE vmax INTEGER;
BEGIN
    IF NEW.tombstoned_at IS NOT NULL OR NEW.content_redacted_at IS NOT NULL THEN
        RAISE EXCEPTION 'call_sets: a call set cannot be created tombstoned or redacted';
    END IF;
    IF public.actor_context() IS DISTINCT FROM NEW.created_by THEN
        RAISE EXCEPTION 'call_sets: actor context is missing or does not match the creator (defence in depth; not a security boundary)';
    END IF;
    IF NOT public.actor_holds_role(NEW.org_id, NEW.created_by, 'Lab technician') THEN
        RAISE EXCEPTION 'call_sets: only a Lab technician may submit a call set';
    END IF;

    NEW.caller_approved_at_submission := COALESCE(
        NEW.caller_version IS NOT NULL
        AND public.caller_state(NEW.org_id, NEW.caller_name, NEW.caller_version, NEW.record_class) = 'approved', false);

    -- retention snapshot: inherit the run's VCF value when there is one (D2); otherwise the DAO resolved it
    SELECT max(v.retention_days) INTO vmax FROM public.vcfs v
     WHERE v.org_id = NEW.org_id AND v.sequencing_run_id = NEW.sequencing_run_id
       AND v.tombstoned_at IS NULL AND v.retention_days IS NOT NULL;
    IF vmax IS NOT NULL AND NEW.retention_days <> vmax THEN
        RAISE EXCEPTION 'call_sets: retention_days must inherit the run''s VCF value (%)', vmax;
    END IF;

    IF NEW.supersedes_id IS NOT NULL THEN
        -- the SAME lock every lifecycle act and the retention purge take on that call set (key = its id, seed 1)
        PERFORM pg_advisory_xact_lock(hashtextextended(NEW.supersedes_id::text, 1));
        IF public.call_set_state(NEW.org_id, NEW.supersedes_id) IS DISTINCT FROM 'validated'
           OR EXISTS (SELECT 1 FROM public.call_sets p WHERE p.org_id = NEW.org_id AND p.id = NEW.supersedes_id AND p.tombstoned_at IS NOT NULL) THEN
            RAISE EXCEPTION 'call_sets: a replacement may only name a live call set that is currently validated';
        END IF;
        -- ONE live successor (replaces the unique index): a rejected or withdrawn earlier replacement does not count
        IF EXISTS (SELECT 1 FROM public.call_sets x
                    WHERE x.org_id = NEW.org_id AND x.supersedes_id = NEW.supersedes_id AND x.tombstoned_at IS NULL
                      AND public.call_set_state(x.org_id, x.id) NOT IN ('rejected', 'withdrawn')) THEN
            RAISE EXCEPTION 'call_sets: this call set already has a replacement in progress or in force';
        END IF;
    END IF;

    -- LOCK ORDER (one hierarchy, shared with the DAO): call-set locks (key = id, seed 1) first, then content locks (seeds 0, 3, 4)
    IF NEW.resubmission_of IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock(hashtextextended(NEW.resubmission_of::text, 1));
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.org_id::text || NEW.source_content_hash, 0));
    -- SAME RUN (replaces the unique index, under the same lock): the same bytes may be live once, and bytes this run has
    -- already seen may be submitted again ONLY as an explicit resubmission of a rejected or withdrawn call set.
    IF EXISTS (SELECT 1 FROM public.call_sets c
                WHERE c.org_id = NEW.org_id AND c.sequencing_run_id = NEW.sequencing_run_id
                  AND c.source_content_hash = NEW.source_content_hash
                  AND c.tombstoned_at IS NULL
                  AND public.call_set_state(c.org_id, c.id) IN ('pending_validation', 'validated')) THEN
        RAISE EXCEPTION 'call_sets: this file is already live on this sequencing run';
    END IF;
    IF NEW.resubmission_of IS NULL THEN
        IF EXISTS (SELECT 1 FROM public.call_sets c
                    WHERE c.org_id = NEW.org_id AND c.sequencing_run_id = NEW.sequencing_run_id
                      AND c.source_content_hash = NEW.source_content_hash) THEN
            RAISE EXCEPTION 'call_sets: this file was already submitted on this sequencing run (under any evidence class); submit it again only as a resubmission of a rejected or withdrawn call set';
        END IF;
    ELSE
        IF NOT EXISTS (SELECT 1 FROM public.call_sets p
                        WHERE p.org_id = NEW.org_id AND p.id = NEW.resubmission_of
                          AND p.sequencing_run_id = NEW.sequencing_run_id AND p.record_class = NEW.record_class
                          AND p.source_content_hash = NEW.source_content_hash AND p.tombstoned_at IS NULL
                          AND public.call_set_state(p.org_id, p.id) IN ('rejected', 'withdrawn')) THEN
            RAISE EXCEPTION 'call_sets: a resubmission must name a rejected or withdrawn, live call set of this run with the same file';
        END IF;
    END IF;
    IF EXISTS (SELECT 1 FROM public.call_sets c
                WHERE c.org_id = NEW.org_id AND c.source_content_hash = NEW.source_content_hash
                  AND c.sequencing_run_id <> NEW.sequencing_run_id
                  AND c.tombstoned_at IS NULL
                  AND NOT EXISTS (SELECT 1 FROM public.call_sets later
                                   WHERE later.org_id = c.org_id AND later.sequencing_run_id = c.sequencing_run_id
                                     AND later.source_content_hash = c.source_content_hash AND later.seq > c.seq)
                  AND NOT (public.call_set_state(c.org_id, c.id) = 'retracted'
                           AND EXISTS (SELECT 1 FROM public.call_set_events e
                                        WHERE e.org_id = c.org_id AND e.call_set_id = c.id AND e.event_type = 'retracted'
                                          AND e.checks = '{"reason_code": "wrong_run_placement"}'::jsonb))) THEN
        RAISE EXCEPTION 'call_sets: the same file was already submitted on another sequencing run and was not retracted for wrong-run placement';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_call_sets_before_insert BEFORE INSERT ON public.call_sets
    FOR EACH ROW EXECUTE FUNCTION public.call_sets_before_insert();

CREATE FUNCTION public.call_sets_require_submitted() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.call_set_events e
                    WHERE e.org_id = NEW.org_id AND e.call_set_id = NEW.id
                      AND e.event_type = 'submitted' AND e.actor_id = NEW.created_by) THEN
        RAISE EXCEPTION 'call_sets: call set % has no submitted event by its creator', NEW.id;
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER trg_call_sets_require_submitted AFTER INSERT ON public.call_sets
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.call_sets_require_submitted();

-- ─── TRIGGER: immutability. Only the tombstone pair and a COMPLETE redaction may ever change. ─
CREATE FUNCTION public.call_sets_immutable() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    n public.call_sets%ROWTYPE := NEW;
    o public.call_sets%ROWTYPE := OLD;
BEGIN
    -- tombstoning/redaction serialises with every lifecycle act on this call set (same lock as the event trigger)
    IF NEW.tombstoned_at IS DISTINCT FROM OLD.tombstoned_at OR NEW.content_redacted_at IS DISTINCT FROM OLD.content_redacted_at THEN
        PERFORM pg_advisory_xact_lock(hashtextextended(OLD.id::text, 1));
    END IF;
    -- a redacted record is FINAL in every column: nothing, by anyone, can restore or alter it
    IF OLD.content_redacted_at IS NOT NULL AND NEW IS DISTINCT FROM OLD THEN
        RAISE EXCEPTION 'call_sets: a redacted call set is final and cannot be changed (call set %)', OLD.id;
    END IF;

    -- every column outside the content/tombstone set is immutable (the big columns are blanked on both sides first)
    n.tombstoned_at := NULL; n.tombstoned_by := NULL; n.source_vcf := NULL; n.parsed_document := NULL;
    n.content_redacted_at := NULL; n.content_redacted_by := NULL;
    o.tombstoned_at := NULL; o.tombstoned_by := NULL; o.source_vcf := NULL; o.parsed_document := NULL;
    o.content_redacted_at := NULL; o.content_redacted_by := NULL;
    IF n IS DISTINCT FROM o THEN
        RAISE EXCEPTION 'call_sets: content-independent columns are immutable (call set %)', OLD.id;
    END IF;

    -- a tombstone is one-way
    IF OLD.tombstoned_at IS NOT NULL
       AND (NEW.tombstoned_at IS DISTINCT FROM OLD.tombstoned_at OR NEW.tombstoned_by IS DISTINCT FROM OLD.tombstoned_by) THEN
        RAISE EXCEPTION 'call_sets: a tombstone is final (call set %)', OLD.id;
    END IF;
    IF (NEW.tombstoned_at IS DISTINCT FROM OLD.tombstoned_at OR NEW.tombstoned_by IS DISTINCT FROM OLD.tombstoned_by)
       AND NOT has_column_privilege(current_user, 'public.call_sets', 'tombstoned_by', 'UPDATE') THEN
        RAISE EXCEPTION 'call_sets: tombstoning requires the retention principal''s privilege (call set %)', OLD.id;
    END IF;

    -- content may leave only as a COMPLETE redaction of a tombstoned record, by the privileged principal
    IF NEW.source_vcf IS DISTINCT FROM OLD.source_vcf OR NEW.parsed_document IS DISTINCT FROM OLD.parsed_document
       OR NEW.content_redacted_at IS DISTINCT FROM OLD.content_redacted_at OR NEW.content_redacted_by IS DISTINCT FROM OLD.content_redacted_by THEN
        IF NOT (NEW.source_vcf IS NULL AND NEW.parsed_document IS NULL AND OLD.source_vcf IS NOT NULL AND OLD.parsed_document IS NOT NULL
                AND NEW.content_redacted_at IS NOT NULL AND NEW.content_redacted_by IS NOT NULL AND NEW.tombstoned_at IS NOT NULL) THEN
            RAISE EXCEPTION 'call_sets: content may only be removed, completely (bytes and parsed document together), from a tombstoned record';
        END IF;
        IF NOT has_column_privilege(current_user, 'public.call_sets', 'content_redacted_by', 'UPDATE') THEN
            RAISE EXCEPTION 'call_sets: redaction requires the retention principal''s privilege';
        END IF;
        IF public.actor_context() IS DISTINCT FROM NEW.content_redacted_by THEN
            RAISE EXCEPTION 'call_sets: actor context is missing or does not match the redactor (defence in depth; not a security boundary)';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_call_sets_immutable BEFORE UPDATE ON public.call_sets
    FOR EACH ROW EXECUTE FUNCTION public.call_sets_immutable();

-- ─── TRIGGER: a redaction is only valid with its purge audit row IN THE SAME TRANSACTION ─
-- SECURITY DEFINER, deliberately and narrowly: clinical_retention may INSERT into audit_log but, by existing
-- design, may not READ it. This trigger function is the ONLY definer function here: search_path pinned, every name
-- qualified, returns TRIGGER (so it cannot be called from SQL), reads one table, returns nothing to the caller.
-- It checks audit rows by the writing transaction's xid; purge code must therefore not wrap the audit INSERT
-- in a savepoint (a refusal, not data loss, would result).
CREATE FUNCTION public.call_sets_require_redaction_audit() RETURNS TRIGGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NEW.content_redacted_at IS NOT NULL AND OLD.content_redacted_at IS NULL THEN
        IF NOT EXISTS (SELECT 1 FROM public.audit_log a
                        WHERE a.org_id = NEW.org_id AND a.action = 'retention_purge' AND a.resource_type = 'call_set'
                          AND a.resource_id = NEW.id::text AND a.outcome = 'success'
                          AND a.xmin = pg_current_xact_id()::xid) THEN
            RAISE EXCEPTION 'call_sets: redaction of % has no retention_purge audit row in the same transaction', NEW.id;
        END IF;
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION public.call_sets_require_redaction_audit() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER trg_call_sets_redaction_audit AFTER UPDATE ON public.call_sets
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.call_sets_require_redaction_audit();


-- ─── TRIGGER: call_set_events BEFORE INSERT -- THE LIFECYCLE RULES ────────────
CREATE FUNCTION public.call_set_events_before_insert() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    cs_created_by UUID; cs_tomb TIMESTAMPTZ; cs_name TEXT; cs_version TEXT; cs_class TEXT;
    cs_run UUID; cs_assembly TEXT; cs_supersedes UUID;
    st          TEXT;
    open_req    UUID;
    ca          public.caller_approvals%ROWTYPE;
    succ_supers UUID;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.call_set_id::text, 1));
    NEW.occurred_at := clock_timestamp();

    IF public.actor_context() IS DISTINCT FROM NEW.actor_id THEN
        RAISE EXCEPTION 'call_set_events: actor context is missing or does not match the actor (defence in depth; not a security boundary)';
    END IF;
    IF NOT public.actor_holds_role(NEW.org_id, NEW.actor_id, NEW.actor_role) THEN
        RAISE EXCEPTION 'call_set_events: actor does not currently hold the % role', NEW.actor_role;
    END IF;

    SELECT created_by, tombstoned_at, caller_name, caller_version, record_class, sequencing_run_id, assembly, supersedes_id
      INTO cs_created_by, cs_tomb, cs_name, cs_version, cs_class, cs_run, cs_assembly, cs_supersedes
      FROM public.call_sets WHERE org_id = NEW.org_id AND id = NEW.call_set_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'call_set_events: no such call set'; END IF;
    IF cs_tomb IS NOT NULL THEN RAISE EXCEPTION 'call_set_events: a tombstoned call set takes no further events'; END IF;
    st := public.call_set_state(NEW.org_id, NEW.call_set_id);

    CASE NEW.event_type
    WHEN 'submitted' THEN
        IF st IS NOT NULL THEN RAISE EXCEPTION 'call_set_events: a call set is submitted exactly once'; END IF;
        IF NEW.actor_id <> cs_created_by THEN RAISE EXCEPTION 'call_set_events: only the creator may submit'; END IF;

    WHEN 'validated', 'rejected' THEN
        IF st IS DISTINCT FROM 'pending_validation' THEN
            RAISE EXCEPTION 'call_set_events: % requires a pending call set (it is %)', NEW.event_type, COALESCE(st, 'unsubmitted');
        END IF;
        IF NEW.actor_id = cs_created_by THEN
            RAISE EXCEPTION 'call_set_events: the submitter may not record a % decision on their own call set', NEW.event_type;
        END IF;
        IF NEW.event_type = 'validated' THEN
            SELECT * INTO ca FROM public.caller_approvals WHERE org_id = NEW.org_id AND id = NEW.caller_approval_id;
            IF NOT FOUND
               OR ca.event_type <> 'approved'
               OR (ca.caller_name, ca.caller_version, ca.record_class) IS DISTINCT FROM (cs_name, cs_version, cs_class)
               OR ca.seq <> (SELECT max(m.seq) FROM public.caller_approvals m
                              WHERE m.org_id = ca.org_id AND m.caller_name = ca.caller_name
                                AND m.caller_version = ca.caller_version AND m.record_class = ca.record_class) THEN
                RAISE EXCEPTION 'call_set_events: the caller % % is not currently approved for %', cs_name, cs_version, cs_class;
            END IF;
            -- ONE active validated call set per run, evidence class and assembly. A second one must replace the first
            -- (supersedes_id), whose supersession this validation records atomically.
            PERFORM pg_advisory_xact_lock(hashtextextended(NEW.org_id::text || '|' || cs_run::text || '|' || cs_class || '|' || cs_assembly, 4));
            IF EXISTS (SELECT 1 FROM public.call_sets o
                        WHERE o.org_id = NEW.org_id AND o.sequencing_run_id = cs_run AND o.record_class = cs_class
                          AND o.assembly = cs_assembly AND o.id <> NEW.call_set_id AND o.tombstoned_at IS NULL
                          AND o.id IS DISTINCT FROM cs_supersedes
                          AND public.call_set_state(o.org_id, o.id) = 'validated') THEN
                RAISE EXCEPTION 'call_set_events: another call set is already validated for this run, evidence class and assembly; replace it explicitly';
            END IF;
        END IF;

    WHEN 'withdrawn' THEN
        IF st IS DISTINCT FROM 'pending_validation' THEN
            RAISE EXCEPTION 'call_set_events: only a pending call set can be withdrawn (it is %)', COALESCE(st, 'unsubmitted');
        END IF;
        IF NEW.actor_id <> cs_created_by THEN RAISE EXCEPTION 'call_set_events: only the submitter may withdraw'; END IF;

    WHEN 'superseded' THEN
        IF st IS DISTINCT FROM 'validated' THEN
            RAISE EXCEPTION 'call_set_events: only a validated call set can be superseded (it is %)', COALESCE(st, 'unsubmitted');
        END IF;
        SELECT supersedes_id INTO succ_supers FROM public.call_sets WHERE org_id = NEW.org_id AND id = NEW.related_call_set_id;
        IF NOT FOUND OR succ_supers IS DISTINCT FROM NEW.call_set_id
           OR public.call_set_state(NEW.org_id, NEW.related_call_set_id) IS DISTINCT FROM 'validated' THEN
            RAISE EXCEPTION 'call_set_events: superseded must point at a validated successor that names this call set';
        END IF;

    WHEN 'retraction_requested' THEN
        IF st IS DISTINCT FROM 'validated' THEN
            RAISE EXCEPTION 'call_set_events: a retraction can only be requested of a validated call set (it is %)', COALESCE(st, 'unsubmitted');
        END IF;
        IF public.open_retraction_request(NEW.org_id, NEW.call_set_id) IS NOT NULL THEN
            RAISE EXCEPTION 'call_set_events: a retraction request is already open';
        END IF;

    WHEN 'retraction_declined' THEN
        IF st IS DISTINCT FROM 'validated' THEN
            RAISE EXCEPTION 'call_set_events: only a validated call set carries a retraction request (it is %)', COALESCE(st, 'unsubmitted');
        END IF;
        open_req := public.open_retraction_request(NEW.org_id, NEW.call_set_id);
        IF open_req IS NULL OR open_req IS DISTINCT FROM NEW.responds_to THEN
            RAISE EXCEPTION 'call_set_events: a decline must answer the open retraction request';
        END IF;

    WHEN 'retracted' THEN
        IF st IS DISTINCT FROM 'validated' THEN
            RAISE EXCEPTION 'call_set_events: only a validated call set can be retracted (it is %)', COALESCE(st, 'unsubmitted');
        END IF;
        IF NEW.responds_to IS NOT NULL AND NEW.responds_to IS DISTINCT FROM public.open_retraction_request(NEW.org_id, NEW.call_set_id) THEN
            RAISE EXCEPTION 'call_set_events: responds_to must be the open retraction request';
        END IF;
    END CASE;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_cse_before_insert BEFORE INSERT ON public.call_set_events
    FOR EACH ROW EXECUTE FUNCTION public.call_set_events_before_insert();

CREATE FUNCTION public.call_set_events_after_insert() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE pred UUID;
BEGIN
    IF NEW.event_type = 'validated' THEN
        SELECT supersedes_id INTO pred FROM public.call_sets WHERE org_id = NEW.org_id AND id = NEW.call_set_id;
        IF pred IS NOT NULL
           AND public.call_set_state(NEW.org_id, pred) = 'validated'
           AND NOT EXISTS (SELECT 1 FROM public.call_sets p WHERE p.org_id = NEW.org_id AND p.id = pred AND p.tombstoned_at IS NOT NULL) THEN
            INSERT INTO public.call_set_events (org_id, call_set_id, event_type, actor_id, actor_role, occurred_at, related_call_set_id)
            VALUES (NEW.org_id, pred, 'superseded', NEW.actor_id, 'Interpreter', clock_timestamp(), NEW.call_set_id);
        END IF;
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER trg_cse_after_insert AFTER INSERT ON public.call_set_events
    FOR EACH ROW EXECUTE FUNCTION public.call_set_events_after_insert();

CREATE FUNCTION public.call_set_events_immutable() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    n public.call_set_events%ROWTYPE := NEW;
    o public.call_set_events%ROWTYPE := OLD;
BEGIN
    n.tombstoned_at := NULL; n.tombstoned_by := NULL; o.tombstoned_at := NULL; o.tombstoned_by := NULL;
    IF n IS DISTINCT FROM o THEN
        RAISE EXCEPTION 'call_set_events: events are immutable (event %)', OLD.id;
    END IF;
    IF OLD.tombstoned_at IS NOT NULL
       AND (NEW.tombstoned_at IS DISTINCT FROM OLD.tombstoned_at OR NEW.tombstoned_by IS DISTINCT FROM OLD.tombstoned_by) THEN
        RAISE EXCEPTION 'call_set_events: a tombstone is final';
    END IF;
    IF (NEW.tombstoned_at IS DISTINCT FROM OLD.tombstoned_at OR NEW.tombstoned_by IS DISTINCT FROM OLD.tombstoned_by)
       AND NOT has_column_privilege(current_user, 'public.call_set_events', 'tombstoned_by', 'UPDATE') THEN
        RAISE EXCEPTION 'call_set_events: tombstoning requires the retention principal''s privilege';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_cse_immutable BEFORE UPDATE ON public.call_set_events
    FOR EACH ROW EXECUTE FUNCTION public.call_set_events_immutable();


-- ─── TRIGGER: caller_approvals -- who may propose, approve, retire ────────────
CREATE FUNCTION public.caller_approvals_before_insert() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    st TEXT;
    proposer UUID;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(
        NEW.org_id::text || '|' || NEW.record_class || '|' || NEW.caller_name || '|' || NEW.caller_version, 2));
    NEW.occurred_at := clock_timestamp();
    IF public.actor_context() IS DISTINCT FROM NEW.actor_id THEN
        RAISE EXCEPTION 'caller_approvals: actor context is missing or does not match the actor (defence in depth; not a security boundary)';
    END IF;
    IF NOT public.actor_holds_role(NEW.org_id, NEW.actor_id, NEW.actor_role) THEN
        RAISE EXCEPTION 'caller_approvals: actor does not currently hold the % role', NEW.actor_role;
    END IF;
    st := public.caller_state(NEW.org_id, NEW.caller_name, NEW.caller_version, NEW.record_class);
    CASE NEW.event_type
    WHEN 'proposed' THEN
        IF st IS NOT NULL AND st <> 'retired' THEN
            RAISE EXCEPTION 'caller_approvals: this caller version is already %', st;
        END IF;
    WHEN 'approved' THEN
        IF st IS DISTINCT FROM 'proposed' THEN
            RAISE EXCEPTION 'caller_approvals: only a proposed caller version can be approved (it is %)', COALESCE(st, 'unknown');
        END IF;
        SELECT actor_id INTO proposer FROM public.caller_approvals
         WHERE org_id = NEW.org_id AND caller_name = NEW.caller_name AND caller_version = NEW.caller_version
           AND record_class = NEW.record_class AND event_type = 'proposed' ORDER BY seq DESC LIMIT 1;
        IF proposer = NEW.actor_id THEN
            RAISE EXCEPTION 'caller_approvals: the proposer may not approve their own proposal';
        END IF;
    WHEN 'retired' THEN
        IF st IS DISTINCT FROM 'approved' THEN
            RAISE EXCEPTION 'caller_approvals: only an approved caller version can be retired (it is %)', COALESCE(st, 'unknown');
        END IF;
    END CASE;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_ca_before_insert BEFORE INSERT ON public.caller_approvals
    FOR EACH ROW EXECUTE FUNCTION public.caller_approvals_before_insert();

CREATE FUNCTION public.caller_approvals_no_update() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'caller_approvals: an approval record is never changed; append a new one';
END $$;
CREATE TRIGGER trg_ca_no_update BEFORE UPDATE ON public.caller_approvals
    FOR EACH ROW EXECUTE FUNCTION public.caller_approvals_no_update();


-- ─── IDENTITY: nothing a call set's meaning depends on may be repointed while a call set stands on it ───────
-- run -> sample -> order -> patient/test(assembly). The application role holds UPDATE on all four tables and no shipped
-- code changes these columns; this makes the database refuse the change instead of trusting that. A call set records the
-- sample it was checked against (vcf_sample_name) and its assembly, and the map re-checks both; this closes the write side.
CREATE FUNCTION public.callset_identity_guard() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE in_use BOOLEAN := false;
BEGIN
    IF TG_TABLE_NAME = 'sequencing_runs' THEN
        IF NEW.sample_id IS DISTINCT FROM OLD.sample_id OR NEW.org_id IS DISTINCT FROM OLD.org_id THEN
            in_use := EXISTS (SELECT 1 FROM public.call_sets c WHERE c.org_id = OLD.org_id AND c.sequencing_run_id = OLD.id);
        END IF;
    ELSIF TG_TABLE_NAME = 'samples' THEN
        IF NEW.order_id IS DISTINCT FROM OLD.order_id OR NEW.org_id IS DISTINCT FROM OLD.org_id THEN
            in_use := EXISTS (SELECT 1 FROM public.call_sets c
                                JOIN public.sequencing_runs r ON r.org_id = c.org_id AND r.id = c.sequencing_run_id
                               WHERE r.org_id = OLD.org_id AND r.sample_id = OLD.sample_id);
        END IF;
    ELSIF TG_TABLE_NAME = 'orders' THEN
        IF NEW.patient_id IS DISTINCT FROM OLD.patient_id OR NEW.test_id IS DISTINCT FROM OLD.test_id
           OR NEW.required_scope IS DISTINCT FROM OLD.required_scope OR NEW.consent_id IS DISTINCT FROM OLD.consent_id
           OR NEW.org_id IS DISTINCT FROM OLD.org_id THEN
            in_use := EXISTS (SELECT 1 FROM public.call_sets c
                                JOIN public.sequencing_runs r ON r.org_id = c.org_id AND r.id = c.sequencing_run_id
                                JOIN public.samples s ON s.org_id = r.org_id AND s.sample_id = r.sample_id
                               WHERE s.org_id = OLD.org_id AND s.order_id = OLD.order_id);
        END IF;
    ELSIF TG_TABLE_NAME = 'consents' THEN
        -- what a consent MEANS (whose, for what, when) never changes under a call set; a withdrawal and a supersession,
        -- once recorded, are never undone or re-pointed. Recording them (NULL -> value) stays allowed.
        IF NEW.scope IS DISTINCT FROM OLD.scope OR NEW.patient_id IS DISTINCT FROM OLD.patient_id
           OR NEW.org_id IS DISTINCT FROM OLD.org_id OR NEW.recorded_at IS DISTINCT FROM OLD.recorded_at
           OR (OLD.withdrawn_at IS NOT NULL AND NEW.withdrawn_at IS DISTINCT FROM OLD.withdrawn_at)
           OR (OLD.superseded_by IS NOT NULL AND NEW.superseded_by IS DISTINCT FROM OLD.superseded_by)
           OR (OLD.superseded_by IS NULL AND NEW.superseded_by IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM public.consents t
                                WHERE t.org_id = OLD.org_id AND t.consent_id = NEW.superseded_by
                                  AND t.patient_id = OLD.patient_id AND t.scope = OLD.scope AND t.recorded_at > OLD.recorded_at)) THEN
            in_use := EXISTS (SELECT 1 FROM public.call_sets c
                                JOIN public.sequencing_runs r ON r.org_id = c.org_id AND r.id = c.sequencing_run_id
                                JOIN public.samples s ON s.org_id = r.org_id AND s.sample_id = r.sample_id
                                JOIN public.orders o ON o.org_id = s.org_id AND o.order_id = s.order_id
                               WHERE o.org_id = OLD.org_id AND o.patient_id = OLD.patient_id);
        END IF;
    ELSIF TG_TABLE_NAME = 'tests' THEN
        IF NEW.assembly IS DISTINCT FROM OLD.assembly OR NEW.org_id IS DISTINCT FROM OLD.org_id THEN
            in_use := EXISTS (SELECT 1 FROM public.call_sets c
                                JOIN public.sequencing_runs r ON r.org_id = c.org_id AND r.id = c.sequencing_run_id
                                JOIN public.samples s ON s.org_id = r.org_id AND s.sample_id = r.sample_id
                                JOIN public.orders o ON o.org_id = s.org_id AND o.order_id = s.order_id
                               WHERE o.org_id = OLD.org_id AND o.test_id = OLD.test_id);
        END IF;
    END IF;
    IF in_use THEN
        RAISE EXCEPTION 'callset_identity: % identity cannot change while a call set stands on it', TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_callset_identity_runs    BEFORE UPDATE OF sample_id, org_id        ON public.sequencing_runs
    FOR EACH ROW EXECUTE FUNCTION public.callset_identity_guard();
CREATE TRIGGER trg_callset_identity_samples BEFORE UPDATE OF order_id, org_id         ON public.samples
    FOR EACH ROW EXECUTE FUNCTION public.callset_identity_guard();
CREATE TRIGGER trg_callset_identity_orders  BEFORE UPDATE OF patient_id, test_id, required_scope, consent_id, org_id ON public.orders
    FOR EACH ROW EXECUTE FUNCTION public.callset_identity_guard();
CREATE TRIGGER trg_callset_identity_tests   BEFORE UPDATE OF assembly, org_id         ON public.tests
    FOR EACH ROW EXECUTE FUNCTION public.callset_identity_guard();
CREATE TRIGGER trg_callset_identity_consents BEFORE UPDATE OF scope, patient_id, org_id, recorded_at, withdrawn_at, superseded_by ON public.consents
    FOR EACH ROW EXECUTE FUNCTION public.callset_identity_guard();


-- ─── GRANTS (same pattern as vcfs / reviewer_claims / report_retractions) ─────
GRANT  SELECT, INSERT ON public.call_set_events, public.caller_approvals TO clinical_app;
GRANT  SELECT ON public.call_sets TO clinical_app;
-- INSERT on call_sets is granted COLUMN BY COLUMN, every column but `seq`: the ordering column is generated by the
-- database and the application role cannot supply it (INSERT ... OVERRIDING SYSTEM VALUE is refused).
DO $$
DECLARE cols TEXT;
BEGIN
    SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum) INTO cols
      FROM pg_attribute
     WHERE attrelid = 'public.call_sets'::regclass AND attnum > 0 AND NOT attisdropped AND attname <> 'seq';
    EXECUTE 'GRANT INSERT (' || cols || ') ON public.call_sets TO clinical_app';
END $$;
REVOKE UPDATE, DELETE ON public.call_sets, public.call_set_events, public.caller_approvals FROM clinical_app;
REVOKE UPDATE, DELETE ON public.call_sets, public.call_set_events, public.caller_approvals FROM PUBLIC;

GRANT  SELECT ON public.call_sets, public.call_set_events, public.caller_approvals TO clinical_retention;
-- the retention principal may tombstone AND redact; it may not change anything else, and cannot DELETE
GRANT  UPDATE (tombstoned_at, tombstoned_by, source_vcf, parsed_document, content_redacted_at, content_redacted_by)
    ON public.call_sets TO clinical_retention;
GRANT  UPDATE (tombstoned_at, tombstoned_by) ON public.call_set_events TO clinical_retention;
REVOKE DELETE ON public.call_sets, public.call_set_events, public.caller_approvals FROM clinical_retention;
-- caller_approvals is organisation CONFIGURATION, not patient data: it is not tombstoned.

-- ─── TEMP: revoked from PUBLIC (where the default grant lives) AND from the application roles ─────────────
-- A revoke from clinical_app alone would do nothing: the privilege is inherited from PUBLIC. The repository
-- uses no temporary tables (grep-verified), so nothing legitimate is lost. Defence in depth beside the pinned search_path.
DO $$
BEGIN
    EXECUTE format('REVOKE TEMPORARY ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format('REVOKE TEMPORARY ON DATABASE %I FROM clinical_app', current_database());
    EXECUTE format('REVOKE TEMPORARY ON DATABASE %I FROM clinical_retention', current_database());
END $$;


-- ─── Migrations 0014 to 0017 (founder decisions RPT-06, RPT-21, RPT-11, RPT-01, DATA-09, DATA-11) ─────────
--
-- The CURRENT state those four migrations produce, reproduced here so a fresh database equals an upgraded one
-- (test_w126m_schema_equivalence.py). Read the migration files for the reasoning:
--   clinical/migrations/0014_report_review_workflow.sql         claim_resolutions, report_returns
--   clinical/migrations/0015_retraction_notification_worklist.sql  retraction_notification_events
--   clinical/migrations/0016_report_presented_artifacts.sql     report_presented_artifacts
--   clinical/migrations/0017_least_privilege_grants.sql         narrower grants + enforce_retention_integrity,
--                                                                 enforce_consent_history, enforce_order_transitions

-- ── from 0014_report_review_workflow.sql ──
CREATE TABLE claim_resolutions (
    org_id          UUID        NOT NULL,
    id              UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    claim_id        UUID        NOT NULL,

    -- 'acknowledged': the reviewer has READ the disagreement. 'resolved': the disagreement has been dealt with. At most one of
    -- each per claim (uk_claim_resolution_once); resolving requires a prior acknowledgement, which the application enforces
    -- (a row constraint cannot see the sibling row).
    action          TEXT        NOT NULL CHECK (action IN ('acknowledged', 'resolved')),

    -- How a disagreement was resolved. Present exactly when action = 'resolved'.
    --   claim_upheld     the reviewer accepts the disagreement (the report is to follow it)
    --   claim_rejected   the reviewer does not accept it, with the reason in `note`
    --   claim_withdrawn  the author no longer maintains it
    outcome         TEXT        CHECK (outcome IN ('claim_upheld', 'claim_rejected', 'claim_withdrawn')),

    note            TEXT        NOT NULL,
    actor_id        UUID        NOT NULL,
    recorded_at     TIMESTAMPTZ NOT NULL,

    tombstoned_at   TIMESTAMPTZ,
    tombstoned_by   UUID,

    CONSTRAINT fk_claim_resolution_claim
        FOREIGN KEY (org_id, claim_id) REFERENCES reviewer_claims (org_id, id),
    CONSTRAINT fk_claim_resolution_actor
        FOREIGN KEY (org_id, actor_id) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_claim_resolution_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT claim_resolution_outcome_matches_action CHECK ((action = 'resolved') = (outcome IS NOT NULL)),
    CONSTRAINT claim_resolution_tombstone_complete CHECK ((tombstoned_at IS NULL) = (tombstoned_by IS NULL)),
    CONSTRAINT uk_claim_resolution_once UNIQUE (org_id, claim_id, action),
    CONSTRAINT uk_claim_resolution_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_claim_resolutions_org_claim ON claim_resolutions (org_id, claim_id);

CREATE TABLE report_returns (
    org_id                UUID        NOT NULL,
    id                    UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    report_id             UUID        NOT NULL,

    returned_at           TIMESTAMPTZ NOT NULL,
    returned_by           UUID        NOT NULL,

    -- WHY the report is not acceptable, and WHAT exactly must be corrected: two separate NOT NULL columns, so a return can
    -- never be recorded with a bare "no".
    reason                TEXT        NOT NULL,
    required_corrections  TEXT        NOT NULL,

    tombstoned_at         TIMESTAMPTZ,
    tombstoned_by         UUID,

    CONSTRAINT fk_report_return_report
        FOREIGN KEY (org_id, report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_report_return_actor
        FOREIGN KEY (org_id, returned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_report_return_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT report_return_tombstone_complete CHECK ((tombstoned_at IS NULL) = (tombstoned_by IS NULL)),
    CONSTRAINT uk_report_return_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_report_returns_org_report ON report_returns (org_id, report_id, returned_at);

REVOKE ALL ON claim_resolutions, report_returns FROM PUBLIC;
GRANT  SELECT, INSERT ON claim_resolutions, report_returns TO clinical_app;
REVOKE UPDATE, DELETE ON claim_resolutions, report_returns FROM clinical_app;
GRANT  SELECT ON claim_resolutions, report_returns TO clinical_retention;
GRANT  UPDATE (tombstoned_at, tombstoned_by) ON claim_resolutions, report_returns TO clinical_retention;

-- ── from 0015_retraction_notification_worklist.sql ──
CREATE TABLE retraction_notification_events (
    org_id            UUID        NOT NULL,
    id                UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    notification_id   UUID        NOT NULL,

    event             TEXT        NOT NULL CHECK (event IN ('delivered', 'acknowledged', 'completed')),
    note              TEXT,
    actor_id          UUID        NOT NULL,
    recorded_at       TIMESTAMPTZ NOT NULL,

    tombstoned_at     TIMESTAMPTZ,
    tombstoned_by     UUID,

    CONSTRAINT fk_retraction_notification_event_notification
        FOREIGN KEY (org_id, notification_id) REFERENCES retraction_notifications (org_id, id),
    CONSTRAINT fk_retraction_notification_event_actor
        FOREIGN KEY (org_id, actor_id) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_retraction_notification_event_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT retraction_notification_event_tombstone_complete CHECK ((tombstoned_at IS NULL) = (tombstoned_by IS NULL)),
    CONSTRAINT uk_retraction_notification_event_once UNIQUE (org_id, notification_id, event),
    CONSTRAINT uk_retraction_notification_event_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_retraction_notification_events_org_notification
    ON retraction_notification_events (org_id, notification_id);

REVOKE ALL ON retraction_notification_events FROM PUBLIC;
GRANT  SELECT, INSERT ON retraction_notification_events TO clinical_app;
REVOKE UPDATE, DELETE ON retraction_notification_events FROM clinical_app;
GRANT  SELECT ON retraction_notification_events TO clinical_retention;
GRANT  UPDATE (tombstoned_at, tombstoned_by) ON retraction_notification_events TO clinical_retention;

-- ── from 0016_report_presented_artifacts.sql ──
CREATE TABLE report_presented_artifacts (
    org_id              UUID        NOT NULL,
    id                  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    report_id           UUID        NOT NULL,

    document_sha256     VARCHAR(64) NOT NULL CHECK (document_sha256 ~ '^[0-9a-f]{64}$'),
    results_json_sha256 VARCHAR(64) NOT NULL CHECK (results_json_sha256 ~ '^[0-9a-f]{64}$'),
    full_pdf_sha256     VARCHAR(64) NOT NULL CHECK (full_pdf_sha256 ~ '^[0-9a-f]{64}$'),
    short_pdf_sha256    VARCHAR(64) NOT NULL CHECK (short_pdf_sha256 ~ '^[0-9a-f]{64}$'),

    recorded_at         TIMESTAMPTZ NOT NULL,
    recorded_by         UUID        NOT NULL,

    tombstoned_at       TIMESTAMPTZ,
    tombstoned_by       UUID,

    CONSTRAINT fk_report_presented_report
        FOREIGN KEY (org_id, report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_report_presented_actor
        FOREIGN KEY (org_id, recorded_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_report_presented_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT report_presented_tombstone_complete CHECK ((tombstoned_at IS NULL) = (tombstoned_by IS NULL)),
    CONSTRAINT uk_report_presented_once UNIQUE (org_id, report_id),
    CONSTRAINT uk_report_presented_org_id UNIQUE (org_id, id)
);

CREATE INDEX idx_report_presented_artifacts_org_report ON report_presented_artifacts (org_id, report_id);

REVOKE ALL ON report_presented_artifacts FROM PUBLIC;
GRANT  SELECT, INSERT ON report_presented_artifacts TO clinical_app;
REVOKE UPDATE, DELETE ON report_presented_artifacts FROM clinical_app;
GRANT  SELECT ON report_presented_artifacts TO clinical_retention;
GRANT  UPDATE (tombstoned_at, tombstoned_by) ON report_presented_artifacts TO clinical_retention;

-- ── from 0017_least_privilege_grants.sql ──
-- ── DATA-09 ────────────────────────────────────────────────────────────────

REVOKE UPDATE ON vcfs, interpretations, reports FROM clinical_retention;
GRANT  UPDATE (tombstoned_at, tombstoned_by) ON vcfs, interpretations, reports TO clinical_retention;

CREATE OR REPLACE FUNCTION enforce_retention_integrity() RETURNS TRIGGER AS $$
BEGIN
    IF NEW.retention_days IS DISTINCT FROM OLD.retention_days THEN
        RAISE EXCEPTION '%: retention_days is set once at creation and is never rewritten (id %)', TG_TABLE_NAME, OLD.id;
    END IF;
    IF OLD.tombstoned_at IS NOT NULL
       AND (NEW.tombstoned_at IS DISTINCT FROM OLD.tombstoned_at OR NEW.tombstoned_by IS DISTINCT FROM OLD.tombstoned_by)
    THEN
        RAISE EXCEPTION '%: a tombstone can be neither removed nor rewritten (id %)', TG_TABLE_NAME, OLD.id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_reports_retention_integrity
    BEFORE UPDATE ON reports
    FOR EACH ROW EXECUTE FUNCTION enforce_retention_integrity();
CREATE TRIGGER trg_interpretations_retention_integrity
    BEFORE UPDATE ON interpretations
    FOR EACH ROW EXECUTE FUNCTION enforce_retention_integrity();
CREATE TRIGGER trg_vcfs_retention_integrity
    BEFORE UPDATE ON vcfs
    FOR EACH ROW EXECUTE FUNCTION enforce_retention_integrity();

-- ── DATA-11 ────────────────────────────────────────────────────────────────

REVOKE UPDATE ON exception_events FROM clinical_app;
REVOKE UPDATE ON consents, orders FROM clinical_app;
GRANT  UPDATE (withdrawn_at, withdrawn_by, superseded_by) ON consents TO clinical_app;
GRANT  UPDATE (state, placed_at, cancelled_at)            ON orders   TO clinical_app;

CREATE OR REPLACE FUNCTION enforce_consent_history() RETURNS TRIGGER AS $$
BEGIN
    IF NEW.consent_id IS DISTINCT FROM OLD.consent_id
       OR NEW.org_id IS DISTINCT FROM OLD.org_id
       OR NEW.patient_id IS DISTINCT FROM OLD.patient_id
       OR NEW.scope IS DISTINCT FROM OLD.scope
       OR NEW.recorded_by IS DISTINCT FROM OLD.recorded_by
       OR NEW.recorded_at IS DISTINCT FROM OLD.recorded_at
    THEN
        RAISE EXCEPTION 'consents: identity and recording columns are immutable (consent %)', OLD.consent_id;
    END IF;
    IF OLD.withdrawn_at IS NOT NULL
       AND (NEW.withdrawn_at IS DISTINCT FROM OLD.withdrawn_at OR NEW.withdrawn_by IS DISTINCT FROM OLD.withdrawn_by)
    THEN
        RAISE EXCEPTION 'consents: a withdrawal can be neither undone nor rewritten (consent %)', OLD.consent_id;
    END IF;
    IF OLD.superseded_by IS NOT NULL AND NEW.superseded_by IS DISTINCT FROM OLD.superseded_by THEN
        RAISE EXCEPTION 'consents: a supersession pointer is set once and never moved (consent %)', OLD.consent_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_consents_history
    BEFORE UPDATE ON consents
    FOR EACH ROW EXECUTE FUNCTION enforce_consent_history();

CREATE OR REPLACE FUNCTION enforce_order_transitions() RETURNS TRIGGER AS $$
DECLARE
    old_rank INTEGER;
    new_rank INTEGER;
BEGIN
    IF NEW.order_id IS DISTINCT FROM OLD.order_id
       OR NEW.org_id IS DISTINCT FROM OLD.org_id
       OR NEW.patient_id IS DISTINCT FROM OLD.patient_id
       OR NEW.test_id IS DISTINCT FROM OLD.test_id
       OR NEW.required_scope IS DISTINCT FROM OLD.required_scope
       OR NEW.consent_id IS DISTINCT FROM OLD.consent_id
       OR NEW.ordered_by IS DISTINCT FROM OLD.ordered_by
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
    THEN
        RAISE EXCEPTION 'orders: identity and provenance columns are immutable (order %)', OLD.order_id;
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF OLD.state IN ('reported', 'closed', 'cancelled') THEN
            RAISE EXCEPTION 'orders: a % order cannot change state (order %)', OLD.state, OLD.order_id;
        END IF;
        IF NEW.state <> 'cancelled' THEN
            old_rank := CASE OLD.state WHEN 'draft' THEN 0 WHEN 'placed' THEN 1 WHEN 'sample_awaited' THEN 2 WHEN 'in_progress' THEN 3 ELSE 4 END;
            new_rank := CASE NEW.state WHEN 'draft' THEN 0 WHEN 'placed' THEN 1 WHEN 'sample_awaited' THEN 2 WHEN 'in_progress' THEN 3 ELSE 4 END;
            IF new_rank < old_rank THEN
                RAISE EXCEPTION 'orders: state cannot move backwards, % -> % (order %)', OLD.state, NEW.state, OLD.order_id;
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_orders_transitions
    BEFORE UPDATE ON orders
    FOR EACH ROW EXECUTE FUNCTION enforce_order_transitions();

-- ── from 0018_retraction_clinical_review.sql ──
CREATE TABLE retraction_review_events (
    org_id            UUID        NOT NULL,
    id                UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    retraction_id     UUID        NOT NULL,

    event             TEXT        NOT NULL CHECK (event IN ('opened', 'assigned', 'completed')),
    assignee_id       UUID,
    outcome           TEXT        CHECK (outcome IN ('confirmed', 'confirmed_with_follow_up', 'not_confirmed')),
    note              TEXT,
    actor_id          UUID        NOT NULL,
    recorded_at       TIMESTAMPTZ NOT NULL,

    tombstoned_at     TIMESTAMPTZ,
    tombstoned_by     UUID,

    CONSTRAINT fk_retraction_review_retraction
        FOREIGN KEY (org_id, retraction_id) REFERENCES report_retractions (org_id, id),
    CONSTRAINT fk_retraction_review_actor
        FOREIGN KEY (org_id, actor_id) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_retraction_review_assignee
        FOREIGN KEY (org_id, assignee_id) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_retraction_review_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT retraction_review_assignee_iff_assigned CHECK ((event = 'assigned') = (assignee_id IS NOT NULL)),
    CONSTRAINT retraction_review_outcome_iff_completed CHECK ((event = 'completed') = (outcome IS NOT NULL)),
    CONSTRAINT retraction_review_completion_has_notes
        CHECK (event <> 'completed' OR (note IS NOT NULL AND btrim(note) <> '')),
    CONSTRAINT retraction_review_tombstone_complete CHECK ((tombstoned_at IS NULL) = (tombstoned_by IS NULL)),
    CONSTRAINT uk_retraction_review_event_org_id UNIQUE (org_id, id)
);

CREATE UNIQUE INDEX uk_retraction_review_opened_once
    ON retraction_review_events (org_id, retraction_id) WHERE event = 'opened';
CREATE UNIQUE INDEX uk_retraction_review_completed_once
    ON retraction_review_events (org_id, retraction_id) WHERE event = 'completed';
CREATE INDEX idx_retraction_review_events_org_retraction
    ON retraction_review_events (org_id, retraction_id, recorded_at);

REVOKE ALL ON retraction_review_events FROM PUBLIC;
GRANT  SELECT, INSERT ON retraction_review_events TO clinical_app;
REVOKE UPDATE, DELETE ON retraction_review_events FROM clinical_app;
GRANT  SELECT ON retraction_review_events TO clinical_retention;
GRANT  UPDATE (tombstoned_at, tombstoned_by) ON retraction_review_events TO clinical_retention;

-- ── from 0019_report_final_artifacts.sql ──
CREATE TABLE report_final_artifacts (
    org_id                      UUID        NOT NULL,
    id                          UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    report_id                   UUID        NOT NULL,

    document_sha256             TEXT        NOT NULL CHECK (document_sha256 ~ '^[0-9a-f]{64}$'),
    content_hash                TEXT        NOT NULL,

    -- where the objects live: a provider-independent store identity (for example 's3:bucket/prefix'), and what the objects were
    -- written with. The lock mode is a recorded FACT about these objects, not a setting this table controls.
    store_id                    TEXT        NOT NULL CHECK (btrim(store_id) <> ''),
    lock_mode                   TEXT        NOT NULL CHECK (lock_mode IN ('GOVERNANCE', 'COMPLIANCE')),
    retain_until_initial        TIMESTAMPTZ NOT NULL,

    results_json_key            TEXT        NOT NULL CHECK (btrim(results_json_key) <> ''),
    results_json_version_id     TEXT        NOT NULL CHECK (btrim(results_json_version_id) <> ''),
    results_json_size           BIGINT      NOT NULL CHECK (results_json_size > 0),
    results_json_sha256         TEXT        NOT NULL CHECK (results_json_sha256 ~ '^[0-9a-f]{64}$'),

    full_pdf_key                TEXT        NOT NULL CHECK (btrim(full_pdf_key) <> ''),
    full_pdf_version_id         TEXT        NOT NULL CHECK (btrim(full_pdf_version_id) <> ''),
    full_pdf_size               BIGINT      NOT NULL CHECK (full_pdf_size > 0),
    full_pdf_sha256             TEXT        NOT NULL CHECK (full_pdf_sha256 ~ '^[0-9a-f]{64}$'),

    short_pdf_key               TEXT        NOT NULL CHECK (btrim(short_pdf_key) <> ''),
    short_pdf_version_id        TEXT        NOT NULL CHECK (btrim(short_pdf_version_id) <> ''),
    short_pdf_size              BIGINT      NOT NULL CHECK (short_pdf_size > 0),
    short_pdf_sha256            TEXT        NOT NULL CHECK (short_pdf_sha256 ~ '^[0-9a-f]{64}$'),

    renderer_version            TEXT        NOT NULL,
    rendered_by                 UUID        NOT NULL,
    rendered_at                 TIMESTAMPTZ NOT NULL,
    -- when the three objects were read back from the store and their hashes matched what was rendered (the write-time verification)
    verified_at                 TIMESTAMPTZ NOT NULL,

    tombstoned_at               TIMESTAMPTZ,
    tombstoned_by               UUID,

    CONSTRAINT fk_report_final_report
        FOREIGN KEY (org_id, report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_report_final_actor
        FOREIGN KEY (org_id, rendered_by) REFERENCES users (org_id, user_id),
    CONSTRAINT fk_report_final_tombstoner
        FOREIGN KEY (org_id, tombstoned_by) REFERENCES users (org_id, user_id),
    CONSTRAINT report_final_three_distinct_objects CHECK (
        results_json_key <> full_pdf_key AND full_pdf_key <> short_pdf_key AND results_json_key <> short_pdf_key
    ),
    CONSTRAINT report_final_tombstone_complete CHECK ((tombstoned_at IS NULL) = (tombstoned_by IS NULL)),
    CONSTRAINT uk_report_final_once UNIQUE (org_id, report_id),
    CONSTRAINT uk_report_final_org_id UNIQUE (org_id, id)
);

REVOKE ALL ON report_final_artifacts FROM PUBLIC;
GRANT  SELECT, INSERT ON report_final_artifacts TO clinical_app;
REVOKE UPDATE, DELETE ON report_final_artifacts FROM clinical_app;
GRANT  SELECT ON report_final_artifacts TO clinical_retention;
GRANT  UPDATE (tombstoned_at, tombstoned_by) ON report_final_artifacts TO clinical_retention;

-- ── from 0020_legal_hold_workflow.sql ──
ALTER TABLE role_assignments DROP CONSTRAINT role_assignments_role_known;
ALTER TABLE role_assignments ADD CONSTRAINT role_assignments_role_known CHECK (
    role IN ('Orderer', 'Lab technician', 'Interpreter',
             'Approver', 'Administrator', 'Auditor', 'System', 'Legal and Privacy')
);

CREATE TABLE report_legal_hold_events (
    org_id        UUID        NOT NULL,
    id            UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    hold_id       UUID        NOT NULL,
    report_id     UUID        NOT NULL,
    event         TEXT        NOT NULL CHECK (event IN ('placed', 'release_requested', 'release_declined', 'released')),
    actor_id      UUID        NOT NULL,
    recorded_at   TIMESTAMPTZ NOT NULL,
    reason        TEXT        NOT NULL CHECK (btrim(reason) <> ''),
    scope         TEXT,
    reference     TEXT,

    CONSTRAINT report_legal_hold_scope_on_placement CHECK (
        event <> 'placed' OR (scope IS NOT NULL AND btrim(scope) <> '')
    ),
    CONSTRAINT fk_report_legal_hold_report
        FOREIGN KEY (org_id, report_id) REFERENCES reports (org_id, id),
    CONSTRAINT fk_report_legal_hold_actor
        FOREIGN KEY (org_id, actor_id) REFERENCES users (org_id, user_id),
    CONSTRAINT uk_report_legal_hold_org_id UNIQUE (org_id, id)
);
CREATE UNIQUE INDEX report_legal_hold_placed_once ON report_legal_hold_events (org_id, hold_id) WHERE event = 'placed';
CREATE UNIQUE INDEX report_legal_hold_released_once ON report_legal_hold_events (org_id, hold_id) WHERE event = 'released';
CREATE INDEX report_legal_hold_by_report ON report_legal_hold_events (org_id, report_id, recorded_at);

CREATE OR REPLACE FUNCTION public.legal_hold_event_guard() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    last_event     TEXT;
    requester      UUID;
    placed_report  UUID;
BEGIN
    IF public.actor_context() IS DISTINCT FROM NEW.actor_id THEN
        RAISE EXCEPTION 'legal hold: actor context is missing or does not match the actor (defence in depth; not a security boundary)';
    END IF;
    IF NOT public.actor_holds_role(NEW.org_id, NEW.actor_id, 'Legal and Privacy') THEN
        RAISE EXCEPTION 'legal hold: only a person holding the Legal and Privacy role may place, request release of, review or release a hold';
    END IF;

    IF NEW.event = 'placed' THEN
        RETURN NEW;
    END IF;

    SELECT event, report_id INTO last_event, placed_report
      FROM public.report_legal_hold_events
     WHERE org_id = NEW.org_id AND hold_id = NEW.hold_id
     ORDER BY recorded_at DESC,
              CASE event WHEN 'released' THEN 4 WHEN 'release_declined' THEN 3 WHEN 'release_requested' THEN 2 ELSE 1 END DESC,
              id DESC
     LIMIT 1;
    IF last_event IS NULL THEN
        RAISE EXCEPTION 'legal hold: no such hold (a hold must be placed before it can be requested for release)';
    END IF;
    IF placed_report IS DISTINCT FROM NEW.report_id THEN
        RAISE EXCEPTION 'legal hold: the event names a different report from the hold it belongs to';
    END IF;

    IF NEW.event = 'release_requested' THEN
        IF last_event NOT IN ('placed', 'release_declined') THEN
            RAISE EXCEPTION 'legal hold: release can only be requested for a hold that is in force and has no request pending (current: %)', last_event;
        END IF;
    ELSE  -- 'released' or 'release_declined': the authorised REVIEW of a pending request
        IF last_event <> 'release_requested' THEN
            RAISE EXCEPTION 'legal hold: there is no pending release request to review (current: %)', last_event;
        END IF;
        SELECT actor_id INTO requester FROM public.report_legal_hold_events
         WHERE org_id = NEW.org_id AND hold_id = NEW.hold_id AND event = 'release_requested'
         ORDER BY recorded_at DESC, id DESC LIMIT 1;
        IF requester = NEW.actor_id THEN
            RAISE EXCEPTION 'legal hold: release must be reviewed by a different authorised person than the one who requested it';
        END IF;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER trg_report_legal_hold_guard BEFORE INSERT ON report_legal_hold_events
    FOR EACH ROW EXECUTE FUNCTION public.legal_hold_event_guard();

REVOKE ALL ON report_legal_hold_events FROM PUBLIC;
GRANT  SELECT, INSERT ON report_legal_hold_events TO clinical_app;
REVOKE UPDATE, DELETE ON report_legal_hold_events FROM clinical_app;
-- the retention principal must be able to READ the holds (it refuses to tombstone a held report); it can write nothing here
GRANT  SELECT ON report_legal_hold_events TO clinical_retention;

-- ── from 0021_tenant_isolation_and_least_privilege.sql ──
CREATE FUNCTION public.org_context() RETURNS UUID
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT nullif(pg_catalog.current_setting('clinical.org_id', true), '')::uuid
$$;

-- ── least privilege ────────────────────────────────────────────────────────

REVOKE UPDATE ON users, samples, exceptions FROM clinical_app;
GRANT  UPDATE (failed_login_attempts, locked_until, updated_at, totp_last_used_step, full_name, registration_number, hospital,
               disabled, totp_secret, totp_enrolled_at) ON users TO clinical_app;
GRANT  UPDATE (qc_status, qc_reason, qc_recorded_by, qc_recorded_at) ON samples TO clinical_app;
GRANT  UPDATE (status, last_resolved_by, last_resolved_at, resolution_action, resolution_note, attempt_count, last_attempt_at,
               next_retry_at) ON exceptions TO clinical_app;

CREATE FUNCTION public.forbid_org_id_change() RETURNS TRIGGER AS $$
BEGIN
    IF NEW.org_id IS DISTINCT FROM OLD.org_id THEN
        RAISE EXCEPTION '%: org_id is the tenant boundary and is never changed', TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_users_org_immutable      BEFORE UPDATE ON users      FOR EACH ROW EXECUTE FUNCTION public.forbid_org_id_change();
CREATE TRIGGER trg_samples_org_immutable    BEFORE UPDATE ON samples    FOR EACH ROW EXECUTE FUNCTION public.forbid_org_id_change();
CREATE TRIGGER trg_exceptions_org_immutable BEFORE UPDATE ON exceptions FOR EACH ROW EXECUTE FUNCTION public.forbid_org_id_change();

-- ── organisation isolation (row-level security, context-conditional; see the header for what it does and does not defend) ────

ALTER TABLE users      ENABLE ROW LEVEL SECURITY;
ALTER TABLE samples    ENABLE ROW LEVEL SECURITY;
ALTER TABLE exceptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_log  ENABLE ROW LEVEL SECURITY;

CREATE POLICY org_isolation ON users      FOR ALL TO clinical_app
    USING (public.org_context() IS NULL OR org_id = public.org_context())
    WITH CHECK (public.org_context() IS NULL OR org_id = public.org_context());
CREATE POLICY org_isolation ON samples    FOR ALL TO clinical_app
    USING (public.org_context() IS NULL OR org_id = public.org_context())
    WITH CHECK (public.org_context() IS NULL OR org_id = public.org_context());
CREATE POLICY org_isolation ON exceptions FOR ALL TO clinical_app
    USING (public.org_context() IS NULL OR org_id = public.org_context())
    WITH CHECK (public.org_context() IS NULL OR org_id = public.org_context());

CREATE POLICY org_isolation_read   ON audit_log FOR SELECT TO clinical_app
    USING (public.org_context() IS NULL OR org_id = public.org_context());
CREATE POLICY org_isolation_insert ON audit_log FOR INSERT TO clinical_app
    WITH CHECK (public.org_context() IS NULL OR org_id IS NULL OR org_id = public.org_context());

-- clinical_retention is not tenant-bound (it acts across organisations by design) and keeps exactly what it had
CREATE POLICY retention_read   ON users     FOR SELECT TO clinical_retention USING (true);
CREATE POLICY retention_insert ON audit_log FOR INSERT TO clinical_retention WITH CHECK (true);

-- ── from 0022_database_authenticated_tenant_isolation.sql ──
DO $$
DECLARE r TEXT;
BEGIN
    FOREACH r IN ARRAY ARRAY['clinical_web', 'clinical_worker', 'clinical_auth'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            BEGIN
                EXECUTE format('CREATE ROLE %I NOLOGIN', r);
            EXCEPTION WHEN insufficient_privilege THEN
                RAISE EXCEPTION 'role % does not exist and this role cannot create it: create it (CREATE ROLE % NOLOGIN) and rerun', r, r;
            END;
        END IF;
    END LOOP;
END
$$;

GRANT USAGE ON SCHEMA public TO clinical_web, clinical_worker, clinical_auth;

-- ── hashed session identifiers ─────────────────────────────────────────────

ALTER TABLE sessions         ADD COLUMN token_hash BYTEA CHECK (token_hash IS NULL OR octet_length(token_hash) = 32);
ALTER TABLE patient_sessions ADD COLUMN token_hash BYTEA CHECK (token_hash IS NULL OR octet_length(token_hash) = 32);
CREATE UNIQUE INDEX sessions_token_hash         ON sessions (token_hash)         WHERE token_hash IS NOT NULL;
CREATE UNIQUE INDEX patient_sessions_token_hash ON patient_sessions (token_hash) WHERE token_hash IS NOT NULL;

-- ── the binding: written only by the definer functions below, in a schema no application role can even open ──

CREATE SCHEMA IF NOT EXISTS clinical_private;
REVOKE ALL ON SCHEMA clinical_private FROM PUBLIC, clinical_app, clinical_retention, clinical_web, clinical_worker, clinical_auth;

CREATE TABLE IF NOT EXISTS clinical_private.tenant_binding (
    backend_pid    INTEGER     NOT NULL,
    xact_id        TEXT        NOT NULL,
    org_id         UUID        NOT NULL,
    principal_kind TEXT        NOT NULL CHECK (principal_kind IN ('staff', 'patient', 'system')),
    principal_id   UUID,
    bound_at       TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (backend_pid, xact_id)
);
REVOKE ALL ON clinical_private.tenant_binding FROM PUBLIC, clinical_app, clinical_retention, clinical_web, clinical_worker, clinical_auth;  -- and no application role has USAGE on the schema

CREATE FUNCTION public.bound_tenant() RETURNS UUID
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT b.org_id FROM clinical_private.tenant_binding b
     WHERE b.backend_pid = pg_catalog.pg_backend_pid() AND b.xact_id = pg_catalog.pg_current_xact_id()::text
$$;

-- shared by the three binders: one organisation per transaction
CREATE FUNCTION public._tenant_bind(p_org UUID, p_kind TEXT, p_principal UUID) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_xid  TEXT := pg_catalog.pg_current_xact_id()::text;
    v_prev UUID;
BEGIN
    SELECT b.org_id INTO v_prev FROM clinical_private.tenant_binding b
     WHERE b.backend_pid = pg_catalog.pg_backend_pid() AND b.xact_id = v_xid;
    IF v_prev IS NOT NULL AND v_prev <> p_org THEN
        RAISE EXCEPTION 'this transaction is already bound to another organisation' USING ERRCODE = '42501';
    END IF;
    IF v_prev IS NULL THEN
        -- IN-BAND CLEAN-UP: a backend runs one transaction at a time, so any OTHER row of this backend is from a finished transaction.
        -- The table therefore holds at most one row per live backend plus the rows of backends that died (purge_tenant_binding).
        DELETE FROM clinical_private.tenant_binding b WHERE b.backend_pid = pg_catalog.pg_backend_pid() AND b.xact_id <> v_xid;
        INSERT INTO clinical_private.tenant_binding (backend_pid, xact_id, org_id, principal_kind, principal_id)
        VALUES (pg_catalog.pg_backend_pid(), v_xid, p_org, p_kind, p_principal);
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION public._tenant_bind(UUID, TEXT, UUID) FROM PUBLIC;

-- THE BINDER. It takes the SHA-256 of the bearer token, which is what the application sends: the raw token never reaches the database, so
-- no statement log, parameter log or error context on the server can contain a value that is usable as a cookie. Returns what the
-- request handler needs to build its session object.
CREATE FUNCTION public.bind_tenant_by_hash(p_hash BYTEA) RETURNS TABLE (org_id UUID, principal_kind TEXT, principal_id UUID, session_id UUID)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_hash BYTEA;
    r RECORD;
BEGIN
    IF p_hash IS NULL OR pg_catalog.octet_length(p_hash) <> 32 THEN
        RAISE EXCEPTION 'bind_tenant: no live session' USING ERRCODE = '28000';
    END IF;
    v_hash := p_hash;
    SELECT s.org_id AS o, s.user_id AS p, s.session_id AS sid INTO r
      FROM public.sessions s
     WHERE s.token_hash = v_hash AND s.terminated_at IS NULL
       AND s.expires_at > pg_catalog.now()
       AND s.last_activity_at + pg_catalog.make_interval(mins => s.idle_timeout_minutes) > pg_catalog.now();
    IF FOUND THEN
        PERFORM public._tenant_bind(r.o, 'staff', r.p);
        RETURN QUERY SELECT r.o, 'staff'::text, r.p, r.sid;
        RETURN;
    END IF;
    SELECT s.org_id AS o, s.patient_login_id AS p, s.session_id AS sid INTO r
      FROM public.patient_sessions s
     WHERE s.token_hash = v_hash AND s.terminated_at IS NULL
       AND s.expires_at > pg_catalog.now()
       AND s.last_activity_at + pg_catalog.make_interval(mins => s.idle_timeout_minutes) > pg_catalog.now();
    IF FOUND THEN
        PERFORM public._tenant_bind(r.o, 'patient', r.p);
        RETURN QUERY SELECT r.o, 'patient'::text, r.p, r.sid;
        RETURN;
    END IF;
    RAISE EXCEPTION 'bind_tenant: no live session' USING ERRCODE = '28000';
END;
$$;

-- the raw-token form (kept for tools and tests that hold the token itself): hashes, then the same binder
CREATE FUNCTION public.bind_tenant(p_token BYTEA) RETURNS TABLE (org_id UUID, principal_kind TEXT, principal_id UUID, session_id UUID)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF p_token IS NULL OR pg_catalog.octet_length(p_token) < 16 THEN
        RAISE EXCEPTION 'bind_tenant: no live session' USING ERRCODE = '28000';
    END IF;
    RETURN QUERY SELECT * FROM public.bind_tenant_by_hash(pg_catalog.sha256(p_token));
END;
$$;

-- the system binder: background work acts for an organisation by design; only the worker role may call it
CREATE FUNCTION public.bind_system_tenant(p_org UUID) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.organisations o WHERE o.org_id = p_org AND NOT o.disabled) THEN
        RAISE EXCEPTION 'bind_system_tenant: no such active organisation' USING ERRCODE = '28000';
    END IF;
    PERFORM public._tenant_bind(p_org, 'system', NULL);
    RETURN p_org;
END;
$$;

-- session refresh and logout by token (the web role has no access to the session tables)
CREATE FUNCTION public.session_touch_by_hash(p_hash BYTEA) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_hash BYTEA := p_hash; n INTEGER;
BEGIN
    UPDATE public.sessions s SET last_activity_at = pg_catalog.now()
     WHERE s.token_hash = v_hash AND s.terminated_at IS NULL AND s.expires_at > pg_catalog.now()
       AND s.last_activity_at + pg_catalog.make_interval(mins => s.idle_timeout_minutes) > pg_catalog.now();
    GET DIAGNOSTICS n = ROW_COUNT;
    IF n = 0 THEN
        UPDATE public.patient_sessions s SET last_activity_at = pg_catalog.now()
         WHERE s.token_hash = v_hash AND s.terminated_at IS NULL AND s.expires_at > pg_catalog.now()
           AND s.last_activity_at + pg_catalog.make_interval(mins => s.idle_timeout_minutes) > pg_catalog.now();
        GET DIAGNOSTICS n = ROW_COUNT;
    END IF;
    RETURN n > 0;
END;
$$;

CREATE FUNCTION public.session_end_by_hash(p_hash BYTEA) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_hash BYTEA := p_hash; n INTEGER;
BEGIN
    UPDATE public.sessions s SET terminated_at = pg_catalog.now(), terminated_by = s.user_id
     WHERE s.token_hash = v_hash AND s.terminated_at IS NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    IF n = 0 THEN
        UPDATE public.patient_sessions s SET terminated_at = pg_catalog.now(), terminated_by = s.patient_login_id
         WHERE s.token_hash = v_hash AND s.terminated_at IS NULL;
        GET DIAGNOSTICS n = ROW_COUNT;
    END IF;
    RETURN n > 0;
END;
$$;

CREATE FUNCTION public.session_touch(p_token BYTEA) RETURNS BOOLEAN
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$ SELECT public.session_touch_by_hash(pg_catalog.sha256(p_token)) $$;

CREATE FUNCTION public.session_end(p_token BYTEA) RETURNS BOOLEAN
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$ SELECT public.session_end_by_hash(pg_catalog.sha256(p_token)) $$;

-- minting: the authenticator only. The token itself never reaches the database, only its SHA-256.
CREATE FUNCTION public.mint_session(
    p_user UUID, p_org UUID, p_token_hash BYTEA, p_lifetime INTERVAL, p_idle_minutes INTEGER, p_ip INET, p_user_agent TEXT
) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_id UUID; u RECORD;
BEGIN
    IF p_token_hash IS NULL OR pg_catalog.octet_length(p_token_hash) <> 32 THEN
        RAISE EXCEPTION 'mint_session: token_hash must be a 32-byte SHA-256' USING ERRCODE = '22023';
    END IF;
    IF p_lifetime IS NULL OR p_lifetime <= INTERVAL '0' OR p_lifetime > INTERVAL '24 hours' THEN
        RAISE EXCEPTION 'mint_session: lifetime must be positive and at most 24 hours' USING ERRCODE = '22023';
    END IF;
    IF p_idle_minutes IS NULL OR p_idle_minutes < 1 OR p_idle_minutes > 480 THEN
        RAISE EXCEPTION 'mint_session: idle timeout out of range' USING ERRCODE = '22023';
    END IF;
    -- WHO MAY BE GIVEN A SESSION, decided by the database and not by the caller's say-so:
    --   * an active, non-system user of THAT organisation, not locked out;
    --   * only straight after the authenticator recorded a successful verification of THIS user (`auth_verified_at`, written by the
    --     authenticator's own UPDATE once the password and second factor were checked); the mark is SINGLE-USE and valid for 60 seconds, so a
    --     session cannot be minted for a user nobody just authenticated, for two sessions from one verification, or from a stale mark.
    SELECT x.disabled, x.is_system_account, x.locked_until, x.auth_verified_at INTO u
      FROM public.users x WHERE x.user_id = p_user AND x.org_id = p_org FOR NO KEY UPDATE;
    IF NOT FOUND OR u.disabled THEN
        RAISE EXCEPTION 'mint_session: no such active user in that organisation' USING ERRCODE = '28000';
    END IF;
    IF u.is_system_account THEN
        RAISE EXCEPTION 'mint_session: a system account has no session' USING ERRCODE = '28000';
    END IF;
    IF u.locked_until IS NOT NULL AND u.locked_until > pg_catalog.now() THEN
        RAISE EXCEPTION 'mint_session: the account is locked' USING ERRCODE = '28000';
    END IF;
    IF u.auth_verified_at IS NULL OR u.auth_verified_at < pg_catalog.now() - INTERVAL '60 seconds' OR u.auth_verified_at > pg_catalog.now() + INTERVAL '5 seconds' THEN
        RAISE EXCEPTION 'mint_session: no fresh authentication of this user' USING ERRCODE = '28000';
    END IF;
    -- blast-radius limits on a misbehaving or compromised authenticator: live sessions per user, and sessions minted per minute overall
    IF (SELECT pg_catalog.count(*) FROM public.sessions s WHERE s.user_id = p_user AND s.terminated_at IS NULL AND s.expires_at > pg_catalog.now()) >= 50 THEN
        RAISE EXCEPTION 'mint_session: too many live sessions for this user' USING ERRCODE = '54000';
    END IF;
    IF (SELECT pg_catalog.count(*) FROM public.sessions s WHERE s.created_at > pg_catalog.now() - INTERVAL '1 minute') >= 600 THEN
        RAISE EXCEPTION 'mint_session: session minting rate limit' USING ERRCODE = '54000';
    END IF;
    UPDATE public.users x SET auth_verified_at = NULL WHERE x.user_id = p_user AND x.org_id = p_org;
    INSERT INTO public.sessions (user_id, org_id, created_at, expires_at, last_activity_at, idle_timeout_minutes, ip_address, user_agent, token_hash)
    VALUES (p_user, p_org, pg_catalog.now(), pg_catalog.now() + p_lifetime, pg_catalog.now(), p_idle_minutes, p_ip, p_user_agent, p_token_hash)
    RETURNING session_id INTO v_id;
    -- the database's own record that a session was minted, written here so it cannot be skipped by the caller
    INSERT INTO public.audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address)
    VALUES (p_org, p_user, pg_catalog.now(), NULL, 'session_minted', 'session', v_id::text, 'success', '{"source": "mint_session"}'::jsonb, p_ip);
    RETURN v_id;
END;
$$;

CREATE FUNCTION public.mint_patient_session(
    p_login UUID, p_org UUID, p_token_hash BYTEA, p_lifetime INTERVAL, p_idle_minutes INTEGER, p_ip INET, p_user_agent TEXT
) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_id UUID; l RECORD;
BEGIN
    IF p_token_hash IS NULL OR pg_catalog.octet_length(p_token_hash) <> 32 THEN
        RAISE EXCEPTION 'mint_patient_session: token_hash must be a 32-byte SHA-256' USING ERRCODE = '22023';
    END IF;
    IF p_lifetime IS NULL OR p_lifetime <= INTERVAL '0' OR p_lifetime > INTERVAL '24 hours' THEN
        RAISE EXCEPTION 'mint_patient_session: lifetime must be positive and at most 24 hours' USING ERRCODE = '22023';
    END IF;
    IF p_idle_minutes IS NULL OR p_idle_minutes < 1 OR p_idle_minutes > 480 THEN
        RAISE EXCEPTION 'mint_patient_session: idle timeout out of range' USING ERRCODE = '22023';
    END IF;
    SELECT x.patient_id, x.disabled, x.locked_until, x.auth_verified_at INTO l
      FROM public.patient_logins x WHERE x.patient_login_id = p_login AND x.org_id = p_org FOR NO KEY UPDATE;
    IF NOT FOUND OR l.disabled THEN
        RAISE EXCEPTION 'mint_patient_session: no such active patient login in that organisation' USING ERRCODE = '28000';
    END IF;
    IF l.locked_until IS NOT NULL AND l.locked_until > pg_catalog.now() THEN
        RAISE EXCEPTION 'mint_patient_session: the login is locked' USING ERRCODE = '28000';
    END IF;
    IF l.auth_verified_at IS NULL OR l.auth_verified_at < pg_catalog.now() - INTERVAL '60 seconds' OR l.auth_verified_at > pg_catalog.now() + INTERVAL '5 seconds' THEN
        RAISE EXCEPTION 'mint_patient_session: no fresh authentication of this login' USING ERRCODE = '28000';
    END IF;
    IF (SELECT pg_catalog.count(*) FROM public.patient_sessions s WHERE s.patient_login_id = p_login AND s.terminated_at IS NULL AND s.expires_at > pg_catalog.now()) >= 20 THEN
        RAISE EXCEPTION 'mint_patient_session: too many live sessions for this login' USING ERRCODE = '54000';
    END IF;
    IF (SELECT pg_catalog.count(*) FROM public.patient_sessions s WHERE s.created_at > pg_catalog.now() - INTERVAL '1 minute') >= 600 THEN
        RAISE EXCEPTION 'mint_patient_session: session minting rate limit' USING ERRCODE = '54000';
    END IF;
    UPDATE public.patient_logins x SET auth_verified_at = NULL WHERE x.patient_login_id = p_login AND x.org_id = p_org;
    INSERT INTO public.patient_sessions (patient_login_id, org_id, patient_id, created_at, expires_at, last_activity_at, idle_timeout_minutes, ip_address, user_agent, token_hash)
    VALUES (p_login, p_org, l.patient_id, pg_catalog.now(), pg_catalog.now() + p_lifetime, pg_catalog.now(), p_idle_minutes, p_ip, p_user_agent, p_token_hash)
    RETURNING session_id INTO v_id;
    INSERT INTO public.audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address)
    VALUES (p_org, NULL, pg_catalog.now(), NULL, 'patient_session_minted', 'patient_session', v_id::text, 'success', '{"source": "mint_patient_session"}'::jsonb, p_ip);
    RETURN v_id;
END;
$$;

-- LIFECYCLE (owner: the database administrator; see clinical/maintenance.py and docs/review/DATA11_APPLICATION_CUTOVER.md section 8):
-- `_tenant_bind` removes a backend's own finished rows in-band, so the table stays at about one row per live backend. What it cannot remove is the
-- row of a backend that died mid-transaction; this function does: any row whose backend is no longer running, plus anything older than a day.
-- No application role may call it.
CREATE FUNCTION public.purge_tenant_binding() RETURNS BIGINT
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE n BIGINT;
BEGIN
    DELETE FROM clinical_private.tenant_binding b
     WHERE b.bound_at < pg_catalog.clock_timestamp() - INTERVAL '1 day'
        OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_stat_activity a WHERE a.pid = b.backend_pid);
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

REVOKE ALL ON FUNCTION public.bound_tenant()                          FROM PUBLIC;
REVOKE ALL ON FUNCTION public.bind_tenant(BYTEA)                      FROM PUBLIC;
REVOKE ALL ON FUNCTION public.bind_tenant_by_hash(BYTEA)              FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_touch_by_hash(BYTEA)           FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_end_by_hash(BYTEA)             FROM PUBLIC;
REVOKE ALL ON FUNCTION public.bind_system_tenant(UUID)                FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_touch(BYTEA)                    FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_end(BYTEA)                      FROM PUBLIC;
REVOKE ALL ON FUNCTION public.mint_session(UUID, UUID, BYTEA, INTERVAL, INTEGER, INET, TEXT)         FROM PUBLIC;
REVOKE ALL ON FUNCTION public.mint_patient_session(UUID, UUID, BYTEA, INTERVAL, INTEGER, INET, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.purge_tenant_binding()                  FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.bound_tenant()             TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.bind_tenant(BYTEA)         TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.bind_tenant_by_hash(BYTEA) TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.session_touch_by_hash(BYTEA) TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.session_end_by_hash(BYTEA) TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.session_touch(BYTEA)       TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.session_end(BYTEA)         TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.bind_system_tenant(UUID)   TO clinical_worker;
GRANT EXECUTE ON FUNCTION public.mint_session(UUID, UUID, BYTEA, INTERVAL, INTEGER, INET, TEXT)         TO clinical_auth;
GRANT EXECUTE ON FUNCTION public.mint_patient_session(UUID, UUID, BYTEA, INTERVAL, INTEGER, INET, TEXT) TO clinical_auth;

-- ── privileges: the new roles start from what clinical_app holds, then lose what they must not have ──
-- `schema_migrations` is excluded: schema.sql creates it after this block, so copying it would make a fresh database and an upgraded
-- one differ. The readiness probe of the new roles gets its SELECT on it in the cutover migration.

DO $$
DECLARE r RECORD;
BEGIN
    FOR r IN
        SELECT c.relname, a.privilege_type
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
          CROSS JOIN LATERAL aclexplode(c.relacl) a
         WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.grantee = 'clinical_app'::regrole AND c.relname NOT IN ('tenant_binding', 'schema_migrations')
    LOOP
        EXECUTE format('GRANT %s ON public.%I TO clinical_web, clinical_worker', r.privilege_type, r.relname);
    END LOOP;
    FOR r IN
        SELECT c.relname, att.attname, a.privilege_type
          FROM pg_attribute att JOIN pg_class c ON c.oid = att.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
          CROSS JOIN LATERAL aclexplode(att.attacl) a
         WHERE n.nspname = 'public' AND c.relkind = 'r' AND att.attacl IS NOT NULL AND a.grantee = 'clinical_app'::regrole
           AND c.relname <> 'schema_migrations'
    LOOP
        EXECUTE format('GRANT %s (%I) ON public.%I TO clinical_web, clinical_worker', r.privilege_type, r.attname, r.relname);
    END LOOP;
    FOR r IN SELECT DISTINCT c.relname
               FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
               CROSS JOIN LATERAL aclexplode(c.relacl) a
              WHERE n.nspname = 'public' AND c.relkind = 'S' AND a.grantee = 'clinical_app'::regrole AND a.privilege_type = 'USAGE'
    LOOP
        EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE public.%I TO clinical_web, clinical_worker', r.relname);
    END LOOP;
END
$$;

-- the request-handling and background roles never touch the credential or session tables, and cannot read secrets
REVOKE ALL ON sessions, patient_sessions, totp_backup_codes FROM clinical_web, clinical_worker;
REVOKE SELECT ON users, patient_logins FROM clinical_web, clinical_worker;
DO $$
DECLARE r RECORD;
BEGIN
    FOR r IN SELECT table_name, column_name FROM information_schema.columns
              WHERE table_schema = 'public' AND table_name IN ('users', 'patient_logins')
                AND column_name NOT IN ('password_hash', 'totp_secret')
    LOOP
        EXECUTE format('GRANT SELECT (%I) ON public.%I TO clinical_web, clinical_worker', r.column_name, r.table_name);
    END LOOP;
END
$$;

-- the single-use mark the authenticator writes after it has verified a user's credentials; `mint_session` consumes it. Added AFTER the column
-- grants above so that web and worker cannot read it, and the authenticator holds UPDATE on these tables already.
ALTER TABLE users          ADD COLUMN auth_verified_at TIMESTAMPTZ;
ALTER TABLE patient_logins ADD COLUMN auth_verified_at TIMESTAMPTZ;
-- INDEPENDENT-VERIFICATION FINDING (V1), fixed before this migration was applied anywhere: `clinical_web` / `clinical_worker` inherited a TABLE-WIDE UPDATE on
-- `patient_logins` from `clinical_app` above, and a table-level privilege silently covers a column added afterwards, so the request and worker roles could
-- WRITE the authenticator's single-use mark on patient logins (on `users` the UPDATE was column-scoped by 0021, so it did not). They cannot mint, so the mark
-- alone opened no session, but the documented invariant ("web and worker cannot read or write the mark") was false for patients. The table-level UPDATE is
-- replaced by a column-level UPDATE on every column except the mark; no column the application writes is lost.
REVOKE UPDATE ON patient_logins FROM clinical_web, clinical_worker;
DO $$
DECLARE r RECORD;
BEGIN
    FOR r IN SELECT a.attname FROM pg_attribute a
              WHERE a.attrelid = 'public.patient_logins'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attname <> 'auth_verified_at'
    LOOP
        EXECUTE format('GRANT UPDATE (%I) ON public.patient_logins TO clinical_web, clinical_worker', r.attname);
    END LOOP;
END
$$;

-- AUTH-15 (mandatory second factor, founder decision): the one-time enrolment code an Administrator issues so that a person can enrol their FIRST
-- factor at login (stored as a bcrypt hash, never readable by web or worker), and the first half of the two-custodian recovery (the Administrator
-- who asked; a DIFFERENT Administrator must approve). Added after the column grants so that web and worker cannot read them.
ALTER TABLE users ADD COLUMN mfa_enrolment_code_hash       TEXT;
ALTER TABLE users ADD COLUMN mfa_enrolment_code_expires_at TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN mfa_recovery_requested_by     UUID;
ALTER TABLE users ADD COLUMN mfa_recovery_requested_at     TIMESTAMPTZ;

-- the authenticator: credential checks and audit rows, nothing else; sessions only through the minting functions.
-- VF-14 (least privilege, measured: the statements the authenticator actually sends were collected from the whole suite run under the bound
-- roles and every grant below is one of them; nothing is table-wide). The authenticator is NOT tenant-bound (policy `auth_all`), so what it may
-- read it may read for every organisation: the columns are therefore exactly the credential and lockout columns, and it holds
--   * NO privilege on `patients` (patient login never reads a patient row; the minting function reads it as its definer),
--   * NO SELECT on `audit_log` (it only appends; no statement reads the log back),
--   * NO privilege on `role_assignments` (the roles it must consult come from the narrow definer function `auth_role_assignments` of 0023:
--     one named user of one named organisation, never a table scan),
--   * UPDATE only on the credential / lockout / enrolment columns of `users` and `patient_logins`: never `email`, `org_id`, `disabled`,
--     `is_system_account`, `full_name`, `registration_number`, `hospital` (so a compromised authenticator cannot re-enable a disabled account,
--     clear a system-account flag or move a user between organisations),
--   * on `organisations` only `org_id`, `name`, `disabled` (the login checks `disabled`; the password policy compares the organisation name).
-- What it keeps, and why that cannot be reduced further, is the accepted risk stated in docs/review/DATA11_INDEPENDENT_ASSESSMENT_PACKAGE.md
-- (it can read the credential columns of every organisation's users: it verifies every organisation's passwords).
GRANT SELECT (user_id, org_id, email, password_hash, password_reset_required, totp_secret, totp_enrolled_at, totp_last_used_step,
              failed_login_attempts, locked_until, disabled, is_system_account,
              mfa_enrolment_code_hash, mfa_enrolment_code_expires_at, mfa_recovery_requested_by, mfa_recovery_requested_at)
    ON users TO clinical_auth;
GRANT UPDATE (password_hash, password_changed_at, password_reset_required, totp_secret, totp_enrolled_at, totp_last_used_step,
              failed_login_attempts, locked_until, updated_at, auth_verified_at,
              mfa_enrolment_code_hash, mfa_enrolment_code_expires_at, mfa_recovery_requested_by, mfa_recovery_requested_at)
    ON users TO clinical_auth;
GRANT SELECT (patient_login_id, patient_id, org_id, email, password_hash, password_reset_required, failed_login_attempts, locked_until, disabled)
    ON patient_logins TO clinical_auth;
GRANT UPDATE (password_hash, password_changed_at, password_reset_required, failed_login_attempts, locked_until, updated_at, auth_verified_at)
    ON patient_logins TO clinical_auth;
GRANT SELECT (code_id, user_id, org_id, code_hash, used_at) ON totp_backup_codes TO clinical_auth;
GRANT INSERT (code_id, user_id, org_id, code_hash, created_at) ON totp_backup_codes TO clinical_auth;
GRANT UPDATE (used_at) ON totp_backup_codes TO clinical_auth;
GRANT SELECT (org_id, name, disabled) ON organisations TO clinical_auth;
GRANT INSERT ON audit_log TO clinical_auth;
GRANT USAGE, SELECT ON SEQUENCE audit_log_log_id_seq TO clinical_auth;

-- ── row-level security on every organisation-scoped table, derived from the catalogue ──

DO $$
DECLARE t TEXT; has_app BOOLEAN; has_ret BOOLEAN;
BEGIN
    FOR t IN
        SELECT c.table_name FROM information_schema.columns c
          JOIN information_schema.tables x ON x.table_schema = c.table_schema AND x.table_name = c.table_name AND x.table_type = 'BASE TABLE'
         WHERE c.table_schema = 'public' AND c.column_name = 'org_id' AND c.table_name <> 'tenant_binding'
         ORDER BY 1
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        SELECT EXISTS (SELECT 1 FROM pg_policies p WHERE p.schemaname = 'public' AND p.tablename = t AND 'clinical_app' = ANY (p.roles)) INTO has_app;
        SELECT EXISTS (SELECT 1 FROM pg_policies p WHERE p.schemaname = 'public' AND p.tablename = t AND 'clinical_retention' = ANY (p.roles)) INTO has_ret;
        -- the new roles: deny by default, allow exactly the bound organisation
        EXECUTE format('CREATE POLICY tenant_bound ON public.%I FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()))', t);
        -- the authenticator is not tenant-bound; its reach is its table privileges
        EXECUTE format('CREATE POLICY auth_all ON public.%I FOR ALL TO clinical_auth USING (true) WITH CHECK (true)', t);
        -- LEGACY, until cutover: the two existing roles behave as before this migration
        IF NOT has_app THEN
            EXECUTE format('CREATE POLICY legacy_app ON public.%I FOR ALL TO clinical_app USING (true) WITH CHECK (true)', t);
        END IF;
        IF NOT has_ret THEN
            EXECUTE format('CREATE POLICY legacy_retention ON public.%I FOR ALL TO clinical_retention USING (true) WITH CHECK (true)', t);
        END IF;
    END LOOP;
END
$$;

-- ── from 0023_application_cutover_legacy_role_retirement.sql ──
CREATE FUNCTION public.bound_principal() RETURNS TABLE (principal_kind TEXT, principal_id UUID)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT b.principal_kind, b.principal_id FROM clinical_private.tenant_binding b
     WHERE b.backend_pid = pg_catalog.pg_backend_pid() AND b.xact_id = pg_catalog.pg_current_xact_id()::text
$$;

-- the bound organisation and the acting Administrator, or an error. Internal: no application role executes it.
CREATE FUNCTION public._tenant_admin() RETURNS TABLE (org_id UUID, actor_id UUID)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_org UUID; v_kind TEXT; v_actor UUID;
BEGIN
    SELECT b.org_id, b.principal_kind, b.principal_id INTO v_org, v_kind, v_actor
      FROM clinical_private.tenant_binding b
     WHERE b.backend_pid = pg_catalog.pg_backend_pid() AND b.xact_id = pg_catalog.pg_current_xact_id()::text;
    IF v_org IS NULL OR v_kind IS DISTINCT FROM 'staff' OR v_actor IS NULL THEN
        RAISE EXCEPTION 'this transaction is not bound to a staff session' USING ERRCODE = '42501';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.role_assignments r
                    WHERE r.user_id = v_actor AND r.org_id = v_org AND r.role = 'Administrator' AND r.revoked_at IS NULL) THEN
        RAISE EXCEPTION 'the bound principal is not an Administrator of this organisation' USING ERRCODE = '42501';
    END IF;
    RETURN QUERY SELECT v_org, v_actor;
END;
$$;
REVOKE ALL ON FUNCTION public._tenant_admin() FROM PUBLIC;

CREATE FUNCTION public.tenant_session_terminate(p_session UUID) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; n INTEGER;
BEGIN
    SELECT * INTO a FROM public._tenant_admin();
    UPDATE public.sessions s SET terminated_at = pg_catalog.now(), terminated_by = a.actor_id
     WHERE s.session_id = p_session AND s.org_id = a.org_id AND s.terminated_at IS NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n > 0;
END;
$$;

CREATE FUNCTION public.tenant_sessions_terminate_user(p_user UUID) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; n INTEGER;
BEGIN
    SELECT * INTO a FROM public._tenant_admin();
    UPDATE public.sessions s SET terminated_at = pg_catalog.now(), terminated_by = a.actor_id
     WHERE s.user_id = p_user AND s.org_id = a.org_id AND s.terminated_at IS NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

CREATE FUNCTION public.tenant_patient_sessions_terminate_login(p_login UUID) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; n INTEGER;
BEGIN
    SELECT * INTO a FROM public._tenant_admin();
    UPDATE public.patient_sessions s SET terminated_at = pg_catalog.now(), terminated_by = a.actor_id
     WHERE s.patient_login_id = p_login AND s.org_id = a.org_id AND s.terminated_at IS NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

CREATE FUNCTION public.tenant_sessions_terminate_all() RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; n INTEGER; m INTEGER;
BEGIN
    SELECT * INTO a FROM public._tenant_admin();
    UPDATE public.sessions s SET terminated_at = pg_catalog.now(), terminated_by = a.actor_id
     WHERE s.org_id = a.org_id AND s.terminated_at IS NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    UPDATE public.patient_sessions s SET terminated_at = pg_catalog.now(), terminated_by = a.actor_id
     WHERE s.org_id = a.org_id AND s.terminated_at IS NULL;
    GET DIAGNOSTICS m = ROW_COUNT;
    RETURN n + m;
END;
$$;

-- replace one user's second factor atomically: the secret, the voiding of the old backup codes, the new code hashes
CREATE FUNCTION public.tenant_totp_enrol(p_user UUID, p_secret TEXT, p_enrolled_at TIMESTAMPTZ, p_code_hashes TEXT[]) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; n INTEGER;
BEGIN
    SELECT * INTO a FROM public._tenant_admin();
    IF p_secret IS NULL OR p_enrolled_at IS NULL OR p_code_hashes IS NULL THEN
        RAISE EXCEPTION 'tenant_totp_enrol: secret, time and code hashes are required' USING ERRCODE = '22023';
    END IF;
    UPDATE public.users u
       SET totp_secret = p_secret, totp_enrolled_at = p_enrolled_at, totp_last_used_step = NULL, updated_at = p_enrolled_at
     WHERE u.user_id = p_user AND u.org_id = a.org_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'tenant_totp_enrol: no such user in the bound organisation' USING ERRCODE = '42501';
    END IF;
    UPDATE public.totp_backup_codes c SET used_at = p_enrolled_at
     WHERE c.user_id = p_user AND c.org_id = a.org_id AND c.used_at IS NULL;
    INSERT INTO public.totp_backup_codes (code_id, user_id, org_id, code_hash, created_at)
    SELECT pg_catalog.gen_random_uuid(), p_user, a.org_id, h, p_enrolled_at FROM pg_catalog.unnest(p_code_hashes) AS h;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

-- the patient a live patient session belongs to, read from the session row itself (request validation never reads the credential table).
-- Takes the token's SHA-256, like the other request-path functions, so the raw token never reaches the server.
CREATE FUNCTION public.session_patient_by_hash(p_hash BYTEA) RETURNS UUID
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT s.patient_id FROM public.patient_sessions s
     WHERE s.token_hash = p_hash AND s.terminated_at IS NULL AND s.org_id = public.bound_tenant()
$$;

-- ── worker jobs: a worker acts for ONE organisation per job, and a job's organisation never changes ─────────────────────────────────
-- Before this, `clinical_worker` could bind any organisation it named. Now it cannot call `bind_system_tenant` at all: it binds through
-- `worker_job_bind(job, org)`, which (1) records the first organisation a job key was bound to and refuses every later attempt to bind
-- that job to another one, (2) refuses a job that was ended, (3) refuses an organisation that is not active, and (4) writes an audit row when a
-- job is first bound. Job keys come from the job itself (`submission:<submission id>`; the periodic loops use `org:<org>:<UTC date>`), and
-- the submission's organisation comes from the API key that created it -- so a bug, a replay or a mixed-up job id cannot move work to another
-- tenant. WHAT THIS DOES NOT DO, stated plainly: a worker process that is fully compromised can still start a NEW job for any organisation;
-- only a job registry written by a different credential than the worker's (an intake role at the API) would stop that, and that is an
-- architecture decision recorded in docs/review/DATA11_APPLICATION_CUTOVER.md section 8.
CREATE TABLE IF NOT EXISTS clinical_private.worker_jobs (
    job_key       TEXT        PRIMARY KEY CHECK (octet_length(job_key) BETWEEN 1 AND 200),
    org_id        UUID        NOT NULL,
    first_bound_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    last_bound_at  TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    ended_at       TIMESTAMPTZ
);
REVOKE ALL ON clinical_private.worker_jobs FROM PUBLIC, clinical_app, clinical_retention, clinical_web, clinical_worker, clinical_auth;

CREATE FUNCTION public.worker_job_bind(p_job TEXT, p_org UUID) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE j RECORD;
BEGIN
    IF p_job IS NULL OR pg_catalog.octet_length(p_job) NOT BETWEEN 1 AND 200 OR p_org IS NULL THEN
        RAISE EXCEPTION 'worker_job_bind: a job key and an organisation are required' USING ERRCODE = '22023';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.organisations o WHERE o.org_id = p_org AND NOT o.disabled) THEN
        RAISE EXCEPTION 'worker_job_bind: no such active organisation' USING ERRCODE = '28000';
    END IF;
    -- INSERT first: two transactions binding the SAME new job key (job keys such as org:<org>:<UTC date> are shared by design) cannot both
    -- see "no row" and then both INSERT (a row lock cannot lock a row that does not exist: the loser used to fail with 23505).
    INSERT INTO clinical_private.worker_jobs (job_key, org_id) VALUES (p_job, p_org) ON CONFLICT (job_key) DO NOTHING;
    IF FOUND THEN
        INSERT INTO public.audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details)
        VALUES (p_org, NULL, pg_catalog.now(), 'System', 'worker_job_started', 'worker_job', p_job, 'success', '{"source": "worker_job_bind"}'::jsonb);
    ELSE
        SELECT w.org_id, w.ended_at INTO j FROM clinical_private.worker_jobs w WHERE w.job_key = p_job FOR UPDATE;
        IF j.org_id <> p_org THEN
            RAISE EXCEPTION 'worker_job_bind: this job belongs to another organisation' USING ERRCODE = '42501';
        END IF;
        IF j.ended_at IS NOT NULL THEN
            RAISE EXCEPTION 'worker_job_bind: this job has ended' USING ERRCODE = '42501';
        END IF;
        UPDATE clinical_private.worker_jobs w SET last_bound_at = pg_catalog.clock_timestamp() WHERE w.job_key = p_job;
    END IF;
    PERFORM public._tenant_bind(p_org, 'system', NULL);
    RETURN p_org;
END;
$$;

CREATE FUNCTION public.worker_job_end(p_job TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE n INTEGER;
BEGIN
    UPDATE clinical_private.worker_jobs w SET ended_at = pg_catalog.clock_timestamp() WHERE w.job_key = p_job AND w.ended_at IS NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n > 0;
END;
$$;

-- the worker no longer binds an organisation of its own choosing
REVOKE EXECUTE ON FUNCTION public.bind_system_tenant(UUID) FROM clinical_worker;

-- after a SELF-SERVICE password change the authenticator ends the user's OTHER sessions (it holds no UPDATE on the session tables). Narrow on purpose:
-- one user (or one patient login) of one organisation, the calling session spared; nothing else can be ended through it.
CREATE FUNCTION public.auth_sessions_end_user(p_user UUID, p_org UUID, p_keep UUID) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE n INTEGER;
BEGIN
    UPDATE public.sessions s SET terminated_at = pg_catalog.now(), terminated_by = p_user
     WHERE s.user_id = p_user AND s.org_id = p_org AND s.terminated_at IS NULL AND s.session_id IS DISTINCT FROM p_keep;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

CREATE FUNCTION public.auth_patient_sessions_end_login(p_login UUID, p_org UUID, p_keep UUID) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE n INTEGER;
BEGIN
    UPDATE public.patient_sessions s SET terminated_at = pg_catalog.now(), terminated_by = p_login
     WHERE s.patient_login_id = p_login AND s.org_id = p_org AND s.terminated_at IS NULL AND s.session_id IS DISTINCT FROM p_keep;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

-- VF-14: the authenticator re-reads the CALLER'S roles for the credential routes that are gated by role (an Administrator resetting a password or
-- issuing / approving an MFA recovery code) and for the role named in an audit row. It holds no privilege on `role_assignments` (0022): this is the one
-- way it learns anything from that table, and it answers for ONE named user of ONE named organisation, never for a set of users or a table scan. The
-- result shape is exactly what `DataAccess.get_user_roles` returns, so the data-access layer reads it in place of the table when it runs as `auth`.
CREATE FUNCTION public.auth_role_assignments(p_user UUID, p_org UUID)
RETURNS TABLE (assignment_id UUID, user_id UUID, org_id UUID, role TEXT, assigned_by UUID, assigned_at TIMESTAMPTZ, basis TEXT)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT r.assignment_id, r.user_id, r.org_id, r.role, r.assigned_by, r.assigned_at, r.basis
      FROM public.role_assignments r
     WHERE r.org_id = p_org AND r.user_id = p_user AND r.revoked_at IS NULL
     ORDER BY r.assigned_at
$$;

-- VF-14 (found by the AUTH-15 / D-09 suite): approving an MFA recovery needs custodian 1's recorded identity-verification attestation, which is kept in
-- the `details` of the `mfa_recovery_requested` audit row. The authenticator holds no SELECT on `audit_log`; it reads exactly that one row through this
-- function (this organisation, this requester, this target, that action, success only) and nothing else of the trail.
CREATE FUNCTION public.auth_recovery_request_details(p_org UUID, p_requested_by UUID, p_target UUID) RETURNS JSONB
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT a.details FROM public.audit_log a
     WHERE a.org_id = p_org AND a.user_id = p_requested_by AND a.action = 'mfa_recovery_requested'
       AND a.outcome = 'success' AND a.resource_id = p_target::text
     ORDER BY a.log_id DESC LIMIT 1
$$;

-- ── 2. retention, bound per organisation ─────────────────────────────────────────────────────────────────────────────────────────────

CREATE FUNCTION public.bind_retention_tenant(p_org UUID) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.organisations o WHERE o.org_id = p_org) THEN
        RAISE EXCEPTION 'bind_retention_tenant: no such organisation' USING ERRCODE = '28000';
    END IF;
    PERFORM public._tenant_bind(p_org, 'system', NULL);
    RETURN p_org;
END;
$$;

-- the worker's organisation list (it processes every organisation's queue by design; it binds one per transaction afterwards)
CREATE FUNCTION public.worker_active_organisations() RETURNS TABLE (org_id UUID)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT o.org_id FROM public.organisations o WHERE NOT o.disabled ORDER BY o.org_id
$$;

-- the scheduler's work list: (organisation, artefact class, days). Only configuration, no clinical row.
CREATE FUNCTION public.retention_policy_schedule() RETURNS TABLE (org_id UUID, artefact_class TEXT, retention_days INTEGER)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT p.org_id, p.artefact_class, p.retention_days FROM public.retention_policies p
$$;

REVOKE ALL ON FUNCTION public.bound_principal()                       FROM PUBLIC;
REVOKE ALL ON FUNCTION public.session_patient_by_hash(BYTEA)         FROM PUBLIC;
REVOKE ALL ON FUNCTION public.worker_job_bind(TEXT, UUID)            FROM PUBLIC;
REVOKE ALL ON FUNCTION public.worker_job_end(TEXT)                   FROM PUBLIC;
REVOKE ALL ON FUNCTION public.auth_sessions_end_user(UUID, UUID, UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.auth_patient_sessions_end_login(UUID, UUID, UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.auth_role_assignments(UUID, UUID)       FROM PUBLIC;
REVOKE ALL ON FUNCTION public.auth_recovery_request_details(UUID, UUID, UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tenant_session_terminate(UUID)          FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tenant_sessions_terminate_user(UUID)    FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tenant_patient_sessions_terminate_login(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tenant_sessions_terminate_all()         FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tenant_totp_enrol(UUID, TEXT, TIMESTAMPTZ, TEXT[]) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.bind_retention_tenant(UUID)             FROM PUBLIC;
REVOKE ALL ON FUNCTION public.retention_policy_schedule()             FROM PUBLIC;
REVOKE ALL ON FUNCTION public.worker_active_organisations()           FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.bound_principal()                       TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.session_patient_by_hash(BYTEA)         TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.worker_job_bind(TEXT, UUID)            TO clinical_worker;
GRANT EXECUTE ON FUNCTION public.worker_job_end(TEXT)                   TO clinical_worker;
GRANT EXECUTE ON FUNCTION public.auth_sessions_end_user(UUID, UUID, UUID) TO clinical_auth;
GRANT EXECUTE ON FUNCTION public.auth_patient_sessions_end_login(UUID, UUID, UUID) TO clinical_auth;
GRANT EXECUTE ON FUNCTION public.auth_role_assignments(UUID, UUID)       TO clinical_auth;
GRANT EXECUTE ON FUNCTION public.auth_recovery_request_details(UUID, UUID, UUID) TO clinical_auth;
GRANT EXECUTE ON FUNCTION public.tenant_session_terminate(UUID)          TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.tenant_sessions_terminate_user(UUID)    TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.tenant_patient_sessions_terminate_login(UUID) TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.tenant_sessions_terminate_all()         TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.tenant_totp_enrol(UUID, TEXT, TIMESTAMPTZ, TEXT[]) TO clinical_web, clinical_worker;
GRANT EXECUTE ON FUNCTION public.bind_retention_tenant(UUID)             TO clinical_retention;
GRANT EXECUTE ON FUNCTION public.retention_policy_schedule()             TO clinical_retention;
GRANT EXECUTE ON FUNCTION public.worker_active_organisations()           TO clinical_worker;
GRANT EXECUTE ON FUNCTION public.bound_tenant()                          TO clinical_retention;

-- ── 3. the legacy policies are dropped; retention gets a bound one ──────────────────────────────────────────────────────────────────

DO $$
DECLARE t TEXT;
BEGIN
    FOR t IN
        SELECT c.table_name FROM information_schema.columns c
          JOIN information_schema.tables x ON x.table_schema = c.table_schema AND x.table_name = c.table_name AND x.table_type = 'BASE TABLE'
         WHERE c.table_schema = 'public' AND c.column_name = 'org_id' AND c.table_name <> 'tenant_binding'
         ORDER BY 1
    LOOP
        EXECUTE format('DROP POLICY IF EXISTS legacy_app ON public.%I', t);
        EXECUTE format('DROP POLICY IF EXISTS legacy_retention ON public.%I', t);
        EXECUTE format('DROP POLICY IF EXISTS org_isolation ON public.%I', t);
        EXECUTE format('DROP POLICY IF EXISTS org_isolation_read ON public.%I', t);
        EXECUTE format('DROP POLICY IF EXISTS org_isolation_insert ON public.%I', t);
        EXECUTE format('DROP POLICY IF EXISTS retention_read ON public.%I', t);
        EXECUTE format('DROP POLICY IF EXISTS retention_insert ON public.%I', t);
        EXECUTE format('CREATE POLICY tenant_bound_retention ON public.%I FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()))', t);
    END LOOP;
END
$$;

-- ── 4. clinical_app: snapshot, revoke, then the provisioning INSERTs ────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS clinical_private.legacy_app_grants (
    relname   TEXT NOT NULL,
    relkind   "char" NOT NULL,
    attname   TEXT,
    privilege TEXT NOT NULL
);
REVOKE ALL ON clinical_private.legacy_app_grants FROM PUBLIC, clinical_app, clinical_retention, clinical_web, clinical_worker, clinical_auth;
DELETE FROM clinical_private.legacy_app_grants;

INSERT INTO clinical_private.legacy_app_grants (relname, relkind, attname, privilege)
SELECT c.relname, c.relkind, NULL, a.privilege_type
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN LATERAL aclexplode(c.relacl) a
 WHERE n.nspname = 'public' AND c.relkind IN ('r', 'S') AND a.grantee = 'clinical_app'::regrole
UNION ALL
SELECT c.relname, c.relkind, att.attname, a.privilege_type
  FROM pg_attribute att JOIN pg_class c ON c.oid = att.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
  CROSS JOIN LATERAL aclexplode(att.attacl) a
 WHERE n.nspname = 'public' AND c.relkind = 'r' AND att.attacl IS NOT NULL AND a.grantee = 'clinical_app'::regrole;

DO $$
DECLARE r RECORD;
BEGIN
    FOR r IN SELECT DISTINCT relname, relkind, attname FROM clinical_private.legacy_app_grants
              WHERE relname <> 'schema_migrations' ORDER BY relname, attname NULLS FIRST
    LOOP
        IF r.attname IS NOT NULL THEN
            EXECUTE format('REVOKE ALL (%I) ON public.%I FROM clinical_app', r.attname, r.relname);
        ELSIF r.relkind = 'S' THEN
            EXECUTE format('REVOKE ALL ON SEQUENCE public.%I FROM clinical_app', r.relname);
        ELSE
            EXECUTE format('REVOKE ALL ON public.%I FROM clinical_app', r.relname);
        END IF;
    END LOOP;
END
$$;

-- INDEPENDENT-VERIFICATION FINDING (V1), fixed before this migration was applied anywhere. With `WITH CHECK (true)` on `users` and `role_assignments`
-- the INSERT-only provisioning credential could add a user, an ADMINISTRATOR assignment and a one-time enrolment-code hash to ANY EXISTING organisation, and
-- then enrol a second factor and log in as that Administrator (measured end to end through the HTTP application): a full takeover of the tenant, although
-- this migration describes the role as unable to "read or change any tenant's data". Provisioning legitimately creates a NEW organisation with its first user
-- and first Administrator assignment, so the two policies now admit a row only for an organisation that has none yet. The check cannot read those tables
-- as `clinical_app` (it holds no SELECT), hence a small definer function (the only privilege it gives `clinical_app` is the yes/no answer).
CREATE FUNCTION public.provisioning_may_insert(p_org UUID, p_what TEXT) RETURNS BOOLEAN
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT CASE p_what
        WHEN 'users'            THEN p_org IS NOT NULL AND NOT EXISTS (SELECT 1 FROM public.users u WHERE u.org_id = p_org)
        WHEN 'role_assignments' THEN p_org IS NOT NULL AND NOT EXISTS (SELECT 1 FROM public.role_assignments r WHERE r.org_id = p_org)
        ELSE false
    END
$$;
REVOKE ALL ON FUNCTION public.provisioning_may_insert(UUID, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.provisioning_may_insert(UUID, TEXT) TO clinical_app;

GRANT INSERT ON organisations, users, role_assignments, audit_log TO clinical_app;
GRANT USAGE  ON SEQUENCE audit_log_log_id_seq TO clinical_app;
CREATE POLICY provision_insert ON organisations    FOR INSERT TO clinical_app WITH CHECK (true);
CREATE POLICY provision_insert ON users            FOR INSERT TO clinical_app WITH CHECK (public.provisioning_may_insert(org_id, 'users'));
CREATE POLICY provision_insert ON role_assignments FOR INSERT TO clinical_app WITH CHECK (public.provisioning_may_insert(org_id, 'role_assignments'));
CREATE POLICY provision_insert ON audit_log        FOR INSERT TO clinical_app WITH CHECK (true);

-- ── 5. readiness: the history table, for the roles that now serve requests ─────────────────────────────────────────────────────────
-- schema.sql creates `schema_migrations` after this block on a fresh install and grants the same there; this covers an upgrade.

DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        GRANT SELECT ON public.schema_migrations TO clinical_web, clinical_worker, clinical_auth;
    END IF;
END
$$;

-- ── from 0024_platform_operators_and_onboarding.sql ──
DO $$
DECLARE r TEXT;
BEGIN
    FOREACH r IN ARRAY ARRAY['clinical_platform'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            BEGIN
                EXECUTE format('CREATE ROLE %I NOLOGIN', r);
            EXCEPTION WHEN insufficient_privilege THEN
                RAISE EXCEPTION 'role % does not exist and this role cannot create it: create it (CREATE ROLE % NOLOGIN) and rerun', r, r;
            END;
        END IF;
    END LOOP;
END
$$;

GRANT USAGE ON SCHEMA public TO clinical_platform;

-- ── 2. the operator namespace: no org_id, no tenant row ──────────────────────────────────────────────────────────────────────────

CREATE TABLE platform_operators (
    operator_id                UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    email                      TEXT        NOT NULL CHECK (char_length(email) BETWEEN 3 AND 320 AND email = lower(btrim(email))),
    display_name               TEXT        NOT NULL CHECK (char_length(display_name) BETWEEN 1 AND 200),
    role                       TEXT        NOT NULL CHECK (role IN ('operator', 'operator_admin')),
    status                     TEXT        NOT NULL DEFAULT 'pending_activation' CHECK (status IN ('pending_activation', 'active', 'disabled')),
    password_hash              TEXT,
    password_changed_at        TIMESTAMPTZ,
    totp_secret                TEXT,
    totp_enrolled_at           TIMESTAMPTZ,
    totp_last_used_step        BIGINT,
    failed_login_attempts      INTEGER     NOT NULL DEFAULT 0 CHECK (failed_login_attempts >= 0),
    locked_until               TIMESTAMPTZ,
    auth_verified_at           TIMESTAMPTZ,
    activation_code_hash       TEXT,
    activation_code_expires_at TIMESTAMPTZ,
    bootstrap_origin           BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by                 UUID        REFERENCES platform_operators (operator_id),
    approved_by                UUID        REFERENCES platform_operators (operator_id),
    approved_at                TIMESTAMPTZ,
    disabled_at                TIMESTAMPTZ,
    disabled_by                UUID        REFERENCES platform_operators (operator_id),
    disabled_reason            TEXT        CHECK (disabled_reason IS NULL OR char_length(disabled_reason) <= 500),
    recovery_requested_by      UUID        REFERENCES platform_operators (operator_id),
    recovery_requested_at      TIMESTAMPTZ,
    CONSTRAINT platform_operators_email_unique UNIQUE (email),
    -- an operator created by the two-custodian bootstrap has no creator; every other operator has one
    CONSTRAINT platform_operators_creator_known CHECK (bootstrap_origin = (created_by IS NULL)),
    -- two-person rule: nobody approves themselves and the approver is not the proposer
    CONSTRAINT platform_operators_two_person CHECK (approved_by IS NULL OR (approved_by <> operator_id AND approved_by IS DISTINCT FROM created_by)),
    CONSTRAINT platform_operators_approval_complete CHECK ((approved_by IS NULL) = (approved_at IS NULL)),
    CONSTRAINT platform_operators_active_has_password CHECK (status = 'pending_activation' OR password_hash IS NOT NULL OR status = 'disabled'),
    CONSTRAINT platform_operators_totp_complete CHECK ((totp_secret IS NULL) = (totp_enrolled_at IS NULL)),
    CONSTRAINT platform_operators_disabled_complete CHECK ((status = 'disabled') = (disabled_at IS NOT NULL AND disabled_by IS NOT NULL)),
    CONSTRAINT platform_operators_activation_complete CHECK ((activation_code_hash IS NULL) = (activation_code_expires_at IS NULL)),
    CONSTRAINT platform_operators_recovery_complete CHECK ((recovery_requested_by IS NULL) = (recovery_requested_at IS NULL))
);

CREATE TABLE platform_operator_backup_codes (
    code_id     UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    operator_id UUID        NOT NULL REFERENCES platform_operators (operator_id),
    code_hash   TEXT        NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    used_at     TIMESTAMPTZ
);
CREATE INDEX platform_operator_backup_codes_operator ON platform_operator_backup_codes (operator_id) WHERE used_at IS NULL;

CREATE TABLE platform_sessions (
    session_id           UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    operator_id          UUID        NOT NULL REFERENCES platform_operators (operator_id),
    token_hash           BYTEA       NOT NULL CHECK (octet_length(token_hash) = 32),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at           TIMESTAMPTZ NOT NULL,
    last_activity_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    idle_timeout_minutes INTEGER     NOT NULL DEFAULT 15 CHECK (idle_timeout_minutes BETWEEN 1 AND 60),
    terminated_at        TIMESTAMPTZ,
    terminated_by        UUID        REFERENCES platform_operators (operator_id),
    ip_address           INET,
    user_agent           TEXT,
    CONSTRAINT platform_sessions_token_hash_unique UNIQUE (token_hash),
    CONSTRAINT platform_sessions_termination_complete CHECK ((terminated_at IS NULL) = (terminated_by IS NULL)),
    CONSTRAINT platform_sessions_lifetime CHECK (expires_at > created_at AND expires_at <= created_at + INTERVAL '8 hours')
);
CREATE INDEX platform_sessions_live ON platform_sessions (operator_id) WHERE terminated_at IS NULL;

-- the binding: written only by the definer functions below, in the schema no application role can open (the twin of tenant_binding, 0022)
CREATE TABLE IF NOT EXISTS clinical_private.operator_binding (
    backend_pid INTEGER     NOT NULL,
    xact_id     TEXT        NOT NULL,
    operator_id UUID        NOT NULL,
    session_id  UUID        NOT NULL,
    bound_at    TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (backend_pid, xact_id)
);
REVOKE ALL ON clinical_private.operator_binding FROM PUBLIC, clinical_app, clinical_retention, clinical_web, clinical_worker, clinical_auth, clinical_platform;

-- ── 3. organisations: profile, status, provenance (every new column has a default: existing INSERTs stay valid) ──────────────────────

ALTER TABLE organisations ADD COLUMN org_code TEXT NOT NULL DEFAULT ('org-' || substr(replace(gen_random_uuid()::text, '-', ''), 1, 12));
ALTER TABLE organisations ADD COLUMN status   TEXT NOT NULL DEFAULT 'active';
ALTER TABLE organisations ADD COLUMN address_line1            TEXT;
ALTER TABLE organisations ADD COLUMN address_line2            TEXT;
ALTER TABLE organisations ADD COLUMN city                     TEXT;
ALTER TABLE organisations ADD COLUMN region                   TEXT;
ALTER TABLE organisations ADD COLUMN postal_code              TEXT;
ALTER TABLE organisations ADD COLUMN country                  CHAR(2);
ALTER TABLE organisations ADD COLUMN phone                    TEXT;
ALTER TABLE organisations ADD COLUMN general_email            TEXT;
ALTER TABLE organisations ADD COLUMN authorised_contact_name  TEXT;
ALTER TABLE organisations ADD COLUMN authorised_contact_email TEXT;
ALTER TABLE organisations ADD COLUMN authorised_contact_phone TEXT;
ALTER TABLE organisations ADD COLUMN external_reference       TEXT;
ALTER TABLE organisations ADD COLUMN deployment_label         TEXT;
ALTER TABLE organisations ADD COLUMN deployment_notes         TEXT;
ALTER TABLE organisations ADD COLUMN registration_channel     TEXT NOT NULL DEFAULT 'legacy';
ALTER TABLE organisations ADD COLUMN created_by_operator      UUID REFERENCES platform_operators (operator_id);
ALTER TABLE organisations ADD COLUMN updated_at               TIMESTAMPTZ;
ALTER TABLE organisations ADD COLUMN updated_by_kind          TEXT;
ALTER TABLE organisations ADD COLUMN updated_by               UUID;
ALTER TABLE organisations ADD COLUMN status_changed_at        TIMESTAMPTZ;
ALTER TABLE organisations ADD COLUMN status_changed_by_operator UUID REFERENCES platform_operators (operator_id);
ALTER TABLE organisations ADD COLUMN status_reason            TEXT;
ALTER TABLE organisations ADD COLUMN reactivation_requested_by UUID REFERENCES platform_operators (operator_id);
ALTER TABLE organisations ADD COLUMN reactivation_requested_at TIMESTAMPTZ;
ALTER TABLE organisations ADD COLUMN reactivation_reason       TEXT;

-- existing rows: an organisation already disabled is 'suspended' (the one state `disabled` expressed), and its last-change time is its creation
UPDATE organisations SET status = 'suspended' WHERE disabled;
UPDATE organisations SET updated_at = created_at;
ALTER TABLE organisations ALTER COLUMN updated_at SET DEFAULT now();
ALTER TABLE organisations ALTER COLUMN updated_at SET NOT NULL;

ALTER TABLE organisations ADD CONSTRAINT organisations_org_code_format CHECK (char_length(org_code) BETWEEN 3 AND 64 AND org_code ~ '^[a-z0-9]+(-[a-z0-9]+)*$');
ALTER TABLE organisations ADD CONSTRAINT organisations_status_known CHECK (status IN ('pending', 'active', 'suspended'));
-- the authoritative `disabled` and the descriptive `status` can never disagree (the trigger below keeps them in step, whichever the writer changed)
ALTER TABLE organisations ADD CONSTRAINT organisations_status_matches_disabled CHECK (disabled = (status <> 'active'));
ALTER TABLE organisations ADD CONSTRAINT organisations_registration_channel_known CHECK (registration_channel IN ('legacy', 'provision_cli', 'platform_operator'));
ALTER TABLE organisations ADD CONSTRAINT organisations_platform_channel_has_operator CHECK (registration_channel <> 'platform_operator' OR created_by_operator IS NOT NULL);
ALTER TABLE organisations ADD CONSTRAINT organisations_updated_by_kind_known CHECK (updated_by_kind IS NULL OR updated_by_kind IN ('operator', 'administrator', 'provisioning', 'system'));
ALTER TABLE organisations ADD CONSTRAINT organisations_country_code CHECK (country IS NULL OR country ~ '^[A-Z]{2}$');
ALTER TABLE organisations ADD CONSTRAINT organisations_name_length CHECK (char_length(name) BETWEEN 1 AND 200);
ALTER TABLE organisations ADD CONSTRAINT organisations_profile_lengths CHECK (
    (address_line1 IS NULL OR char_length(address_line1) <= 200) AND (address_line2 IS NULL OR char_length(address_line2) <= 200)
    AND (city IS NULL OR char_length(city) <= 100) AND (region IS NULL OR char_length(region) <= 100)
    AND (postal_code IS NULL OR char_length(postal_code) <= 20) AND (phone IS NULL OR char_length(phone) <= 40)
    AND (general_email IS NULL OR char_length(general_email) <= 320) AND (authorised_contact_name IS NULL OR char_length(authorised_contact_name) <= 200)
    AND (authorised_contact_email IS NULL OR char_length(authorised_contact_email) <= 320) AND (authorised_contact_phone IS NULL OR char_length(authorised_contact_phone) <= 40)
    AND (external_reference IS NULL OR char_length(external_reference) <= 200) AND (deployment_label IS NULL OR char_length(deployment_label) <= 100)
    AND (deployment_notes IS NULL OR char_length(deployment_notes) <= 2000) AND (status_reason IS NULL OR char_length(status_reason) <= 500)
    AND (reactivation_reason IS NULL OR char_length(reactivation_reason) <= 500)
);
ALTER TABLE organisations ADD CONSTRAINT organisations_reactivation_complete CHECK ((reactivation_requested_by IS NULL) = (reactivation_requested_at IS NULL));

-- "organisation identifier": unique, case-insensitively (the format check already forces lower case). `org_id` stays the key.
CREATE UNIQUE INDEX organisations_org_code_unique ON organisations (lower(org_code));
-- duplicate prevention ONLY on the platform path (the test fixtures and the CLI legitimately create same-named organisations)
CREATE UNIQUE INDEX organisations_platform_name_unique ON organisations (lower(btrim(name))) WHERE registration_channel = 'platform_operator';

-- Trigger 1 of 3. Keeps `status` and `disabled` in step (whichever the writer changed; `status` wins when both changed), makes `org_code` immutable,
-- stamps `updated_at` and `status_changed_at`, and refuses the tenant roles the one transition only an operator may make (a suspended organisation
-- becoming active again). `current_user` is the invoking role; inside a definer function it is the function owner.
CREATE FUNCTION public.organisations_maintain() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'active' THEN
            NEW.disabled := TRUE;
        ELSIF NEW.disabled THEN
            NEW.status := 'suspended';
        END IF;
        IF NEW.status <> 'active' AND NEW.status_changed_at IS NULL THEN
            NEW.status_changed_at := pg_catalog.now();
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.org_code IS DISTINCT FROM OLD.org_code THEN
        RAISE EXCEPTION 'organisations.org_code is immutable' USING ERRCODE = '23514';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        NEW.disabled := (NEW.status <> 'active');
    ELSIF NEW.disabled IS DISTINCT FROM OLD.disabled THEN
        IF NEW.disabled THEN
            NEW.status := CASE WHEN OLD.status = 'pending' THEN 'pending' ELSE 'suspended' END;
        ELSE
            NEW.status := 'active';
        END IF;
    END IF;
    IF (NEW.status IS DISTINCT FROM OLD.status OR NEW.disabled IS DISTINCT FROM OLD.disabled) AND NEW.status = 'active' AND OLD.status <> 'active'
       AND current_user IN ('clinical_web', 'clinical_worker', 'clinical_auth', 'clinical_app', 'clinical_retention') THEN
        RAISE EXCEPTION 'an organisation can be made active again only by the platform' USING ERRCODE = '42501';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        NEW.status_changed_at := pg_catalog.now();
    END IF;
    NEW.updated_at := pg_catalog.now();
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_organisations_maintain BEFORE INSERT OR UPDATE ON organisations
    FOR EACH ROW EXECUTE FUNCTION public.organisations_maintain();

-- Trigger 2 of 3. A session can only be created for an ACTIVE organisation (mint_session / mint_patient_session do not check it: the application does).
CREATE FUNCTION public.sessions_require_active_organisation() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.organisations o WHERE o.org_id = NEW.org_id AND o.status = 'active') THEN
        RAISE EXCEPTION 'no session can be created for an organisation that is not active' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_sessions_org_active         BEFORE INSERT ON sessions         FOR EACH ROW EXECUTE FUNCTION public.sessions_require_active_organisation();
CREATE TRIGGER trg_patient_sessions_org_active BEFORE INSERT ON patient_sessions FOR EACH ROW EXECUTE FUNCTION public.sessions_require_active_organisation();

-- Trigger 3 of 3. The database backstop for SelfRoleGrantError: an APPLICATION role cannot insert an Approver assignment whose assigner is the assignee.
-- (The owner, a DBA and the definer functions are not application roles; provisioning's Administrator self-assignment is another role value.)
CREATE FUNCTION public.role_assignments_no_self_approver() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NEW.role = 'Approver' AND NEW.assigned_by = NEW.user_id
       AND current_user IN ('clinical_web', 'clinical_worker', 'clinical_auth', 'clinical_app', 'clinical_platform') THEN
        RAISE EXCEPTION 'an Approver assignment cannot be made by the person it is made for' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_role_assignments_no_self_approver BEFORE INSERT ON role_assignments
    FOR EACH ROW EXECUTE FUNCTION public.role_assignments_no_self_approver();

-- ── 4. staff invitations ──────────────────────────────────────────────────────────────────────────────────────────────────────────

CREATE TABLE staff_invitations (
    invitation_id      UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id             UUID        NOT NULL REFERENCES organisations (org_id),
    email              TEXT        NOT NULL CHECK (char_length(email) BETWEEN 3 AND 320 AND email = btrim(email) AND email ~ '^[^@[:space:]]+@[^@[:space:]]+[.][^@[:space:]]+$'),
    email_key          TEXT        GENERATED ALWAYS AS (lower(email)) STORED,
    purpose            TEXT        NOT NULL CHECK (purpose IN ('initial_administrator', 'staff_member', 'password_reset')),
    target_user_id     UUID,
    proposed_roles     TEXT[]      NOT NULL DEFAULT '{}',
    approver_basis     TEXT        CHECK (approver_basis IS NULL OR char_length(btrim(approver_basis)) BETWEEN 1 AND 500),
    token_hash         BYTEA       NOT NULL CHECK (octet_length(token_hash) = 32),
    status             TEXT        NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted', 'revoked', 'expired')),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by_user     UUID,
    created_by_operator UUID       REFERENCES platform_operators (operator_id),
    expires_at         TIMESTAMPTZ NOT NULL,
    last_sent_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    resend_count       INTEGER     NOT NULL DEFAULT 0 CHECK (resend_count >= 0),
    accepted_at        TIMESTAMPTZ,
    accepted_user_id   UUID,
    revoked_at         TIMESTAMPTZ,
    revoked_by_user     UUID,
    revoked_by_operator UUID       REFERENCES platform_operators (operator_id),
    CONSTRAINT staff_invitations_token_hash_unique UNIQUE (token_hash),
    -- an invitation is created by exactly one actor: an operator (initial administrator) or a hospital Administrator (everything else)
    CONSTRAINT staff_invitations_one_creator CHECK ((created_by_user IS NULL) <> (created_by_operator IS NULL)),
    CONSTRAINT staff_invitations_creator_matches_purpose CHECK ((purpose = 'initial_administrator') = (created_by_operator IS NOT NULL)),
    CONSTRAINT staff_invitations_target_matches_purpose CHECK ((purpose = 'password_reset') = (target_user_id IS NOT NULL)),
    CONSTRAINT staff_invitations_roles_known CHECK (proposed_roles <@ ARRAY['Orderer', 'Lab technician', 'Interpreter', 'Approver', 'Administrator', 'Auditor', 'Legal and Privacy']::text[]),
    CONSTRAINT staff_invitations_roles_match_purpose CHECK (
        CASE purpose WHEN 'initial_administrator' THEN proposed_roles = ARRAY['Administrator']::text[]
                     WHEN 'password_reset' THEN cardinality(proposed_roles) = 0
                     ELSE TRUE END),
    CONSTRAINT staff_invitations_approver_needs_basis CHECK (NOT ('Approver' = ANY (proposed_roles)) OR approver_basis IS NOT NULL),
    CONSTRAINT staff_invitations_basis_only_for_approver CHECK (approver_basis IS NULL OR 'Approver' = ANY (proposed_roles)),
    -- at most 14 days from the last (re)send; at least one second
    CONSTRAINT staff_invitations_expiry_bounded CHECK (last_sent_at >= created_at AND expires_at > last_sent_at AND expires_at <= last_sent_at + INTERVAL '14 days'),
    CONSTRAINT staff_invitations_accepted_complete CHECK ((status = 'accepted') = (accepted_at IS NOT NULL AND accepted_user_id IS NOT NULL) AND (status = 'accepted' OR (accepted_at IS NULL AND accepted_user_id IS NULL))),
    CONSTRAINT staff_invitations_revoked_complete CHECK ((status = 'revoked') = (revoked_at IS NOT NULL) AND (status = 'revoked' OR (revoked_by_user IS NULL AND revoked_by_operator IS NULL))),
    CONSTRAINT staff_invitations_revoker_is_one CHECK (status <> 'revoked' OR ((revoked_by_user IS NULL) <> (revoked_by_operator IS NULL))),
    CONSTRAINT staff_invitations_creator_user_fk  FOREIGN KEY (org_id, created_by_user)  REFERENCES users (org_id, user_id),
    CONSTRAINT staff_invitations_target_user_fk   FOREIGN KEY (org_id, target_user_id)   REFERENCES users (org_id, user_id),
    CONSTRAINT staff_invitations_accepted_user_fk FOREIGN KEY (org_id, accepted_user_id) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_invitations_revoker_user_fk  FOREIGN KEY (org_id, revoked_by_user)  REFERENCES users (org_id, user_id)
);
-- ONE ACTIVE INVITATION PER ORGANISATION AND E-MAIL ADDRESS (every purpose). An expired-but-unswept row still holds the slot until the next
-- invite / resend for that address marks it 'expired' (the definer functions do that first); expiry is also derived for every read.
CREATE UNIQUE INDEX staff_invitations_one_pending_per_email ON staff_invitations (org_id, email_key) WHERE status = 'pending';
CREATE INDEX staff_invitations_org ON staff_invitations (org_id, created_at);

-- ── 5. login resolution: the lookup index, and the uniqueness it relies on (REFUSES if case-only duplicates exist; changes nothing then) ──

DO $$
DECLARE n BIGINT;
BEGIN
    SELECT count(*) INTO n FROM (SELECT 1 FROM users WHERE NOT is_system_account GROUP BY org_id, lower(email) HAVING count(*) > 1) d;
    IF n > 0 THEN
        RAISE EXCEPTION '0024 refused: % organisation/e-mail group(s) hold two or more accounts whose e-mail differs only in letter case; resolve them (data owner) and rerun. Run python -m clinical.migration_preflight --details 24 for the identifiers.', n
            USING ERRCODE = '23505';
    END IF;
END
$$;
CREATE INDEX users_lower_email ON users (lower(email)) WHERE NOT is_system_account;
CREATE UNIQUE INDEX users_org_lower_email_unique ON users (org_id, lower(email)) WHERE NOT is_system_account;

-- ── 6. internal helpers: no application role executes them ──────────────────────────────────────────────────────────────────────

-- one operator per transaction, bound only from a live platform session (the twin of _tenant_bind)
CREATE FUNCTION public._operator_bind(p_operator UUID, p_session UUID) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_xid  TEXT := pg_catalog.pg_current_xact_id()::text;
    v_prev UUID;
BEGIN
    SELECT b.operator_id INTO v_prev FROM clinical_private.operator_binding b
     WHERE b.backend_pid = pg_catalog.pg_backend_pid() AND b.xact_id = v_xid;
    IF v_prev IS NOT NULL AND v_prev <> p_operator THEN
        RAISE EXCEPTION 'this transaction is already bound to another operator' USING ERRCODE = '42501';
    END IF;
    IF v_prev IS NULL THEN
        -- IN-BAND CLEAN-UP: a backend runs one transaction at a time, so any OTHER row of this backend is from a finished transaction
        DELETE FROM clinical_private.operator_binding b WHERE b.backend_pid = pg_catalog.pg_backend_pid() AND b.xact_id <> v_xid;
        INSERT INTO clinical_private.operator_binding (backend_pid, xact_id, operator_id, session_id)
        VALUES (pg_catalog.pg_backend_pid(), v_xid, p_operator, p_session);
    END IF;
END;
$$;

-- the bound, ACTIVE operator, or 42501. The ONLY source of an operator's identity inside every platform function.
CREATE FUNCTION public._platform_operator() RETURNS TABLE (operator_id UUID, role TEXT)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE v_op UUID; v_role TEXT; v_status TEXT;
BEGIN
    SELECT b.operator_id INTO v_op FROM clinical_private.operator_binding b
     WHERE b.backend_pid = pg_catalog.pg_backend_pid() AND b.xact_id = pg_catalog.pg_current_xact_id()::text;
    IF v_op IS NULL THEN
        RAISE EXCEPTION 'this transaction is not bound to a platform operator' USING ERRCODE = '42501';
    END IF;
    SELECT o.role, o.status INTO v_role, v_status FROM public.platform_operators o WHERE o.operator_id = v_op;
    IF NOT FOUND OR v_status <> 'active' THEN
        RAISE EXCEPTION 'the bound platform operator is not active' USING ERRCODE = '42501';
    END IF;
    RETURN QUERY SELECT v_op, v_role;
END;
$$;

CREATE FUNCTION public._platform_operator_admin() RETURNS TABLE (operator_id UUID, role TEXT)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE a RECORD;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF a.role <> 'operator_admin' THEN
        RAISE EXCEPTION 'this act needs an operator_admin' USING ERRCODE = '42501';
    END IF;
    RETURN QUERY SELECT a.operator_id, a.role;
END;
$$;

-- THE ONE WAY a platform function writes an audit row. The details object may not carry a key that names a secret (a defence in depth: no function
-- passes one), so a later edit that puts a token, hash, code or password into an audit row fails here instead of reaching an append-only table.
CREATE FUNCTION public._platform_audit(
    p_org UUID, p_actor UUID, p_actor_role TEXT, p_action TEXT, p_resource_type TEXT, p_resource_id TEXT, p_outcome TEXT, p_details JSONB, p_ip INET
) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_details JSONB := COALESCE(p_details, '{}'::jsonb);
BEGIN
    IF pg_catalog.jsonb_path_exists(v_details, '$.** ? (@.type() == "object").keyvalue() ? (@.key like_regex "(passw|secret|token|hash|backup|totp|enrol|activation|credential)" flag "i")', '{}'::jsonb, TRUE) THEN
        RAISE EXCEPTION 'an audit detail may not carry a key that names a secret' USING ERRCODE = '22023';
    END IF;
    INSERT INTO public.audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address)
    VALUES (p_org, p_actor, pg_catalog.now(), p_actor_role, p_action, p_resource_type, p_resource_id, p_outcome, v_details, p_ip);
END;
$$;

-- an invitation whose time has passed stops holding the "one active invitation per address" slot
CREATE FUNCTION public._invitation_expire_stale(p_org UUID, p_email_key TEXT) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE n INTEGER;
BEGIN
    UPDATE public.staff_invitations i SET status = 'expired'
     WHERE i.org_id = p_org AND i.email_key = p_email_key AND i.status = 'pending' AND i.expires_at <= pg_catalog.now();
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

-- applies a profile patch (only the keys present; JSON null clears) to ONE organisation inside the caller's transaction and returns the audit-ready
-- change set. The caller supplies the allow-list of keys; anything else is refused. Authorised-contact fields are personal data: their NAMES are
-- recorded as changed, never their values.
CREATE FUNCTION public._organisation_apply_patch(p_org UUID, p_patch JSONB, p_allowed TEXT[], p_kind TEXT, p_actor UUID, p_expected TIMESTAMPTZ)
RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_old public.organisations%ROWTYPE;
    v_new public.organisations%ROWTYPE;
    v_key TEXT;
    v_changes JSONB := '{}'::jsonb;
    v_o JSONB; v_n JSONB;
    v_changed BOOLEAN := FALSE;
BEGIN
    IF p_patch IS NULL OR pg_catalog.jsonb_typeof(p_patch) <> 'object' THEN
        RAISE EXCEPTION 'field_patch_invalid: the patch must be a JSON object' USING ERRCODE = '22023';
    END IF;
    FOR v_key IN SELECT k FROM pg_catalog.jsonb_object_keys(p_patch) k LOOP
        IF NOT (v_key = ANY (p_allowed)) THEN
            RAISE EXCEPTION 'field_not_editable: %', v_key USING ERRCODE = '22023';
        END IF;
        IF pg_catalog.jsonb_typeof(p_patch -> v_key) NOT IN ('string', 'null') THEN
            RAISE EXCEPTION 'field_patch_invalid: % must be a string or null', v_key USING ERRCODE = '22023';
        END IF;
    END LOOP;
    -- WP1b: the two columns whose limit is a TYPE, not a CHECK, would raise 22001 (value too long) or 23502 (null name) instead of the CHECK refusal every
    -- other field-length violation gives (23514, the constraint named): `country` is char(2) and `name` is NOT NULL. Refused HERE, as 23514 naming the
    -- very constraint that already refuses a lower-case country (`organisations_country_code`) and a name outside 1..200 (`organisations_name_length`).
    IF pg_catalog.char_length(NULLIF(pg_catalog.btrim(p_patch ->> 'country'), '')) > 2 THEN
        RAISE EXCEPTION 'new row for relation "organisations" violates check constraint "organisations_country_code"'
            USING ERRCODE = '23514', CONSTRAINT = 'organisations_country_code', TABLE = 'organisations', SCHEMA = 'public';
    END IF;
    IF pg_catalog.jsonb_exists(p_patch, 'name') AND NULLIF(pg_catalog.btrim(p_patch ->> 'name'), '') IS NULL THEN
        RAISE EXCEPTION 'new row for relation "organisations" violates check constraint "organisations_name_length"'
            USING ERRCODE = '23514', CONSTRAINT = 'organisations_name_length', TABLE = 'organisations', SCHEMA = 'public';
    END IF;
    SELECT * INTO v_old FROM public.organisations o WHERE o.org_id = p_org FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such organisation' USING ERRCODE = 'P0002';
    END IF;
    IF p_expected IS NOT NULL AND v_old.updated_at IS DISTINCT FROM p_expected THEN
        RAISE EXCEPTION 'stale_organisation: the organisation changed since it was read' USING ERRCODE = '40001';
    END IF;
    -- a patch that changes nothing writes nothing (no `updated_at` movement, no `updated_by`, no audit row for the caller to write)
    FOR v_key IN SELECT k FROM pg_catalog.jsonb_object_keys(p_patch) k LOOP
        IF (pg_catalog.to_jsonb(v_old) ->> v_key) IS DISTINCT FROM NULLIF(pg_catalog.btrim(p_patch ->> v_key), '') THEN
            v_changed := TRUE;
        END IF;
    END LOOP;
    IF NOT v_changed THEN
        RETURN pg_catalog.jsonb_build_object('changes', '{}'::jsonb, 'updated_at', v_old.updated_at);
    END IF;
    UPDATE public.organisations o SET
        name                     = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'name') THEN pg_catalog.btrim(p_patch ->> 'name') ELSE o.name END,
        address_line1            = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'address_line1') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'address_line1'), '') ELSE o.address_line1 END,
        address_line2            = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'address_line2') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'address_line2'), '') ELSE o.address_line2 END,
        city                     = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'city') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'city'), '') ELSE o.city END,
        region                   = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'region') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'region'), '') ELSE o.region END,
        postal_code              = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'postal_code') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'postal_code'), '') ELSE o.postal_code END,
        country                  = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'country') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'country'), '') ELSE o.country END,
        phone                    = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'phone') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'phone'), '') ELSE o.phone END,
        general_email            = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'general_email') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'general_email'), '') ELSE o.general_email END,
        authorised_contact_name  = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'authorised_contact_name') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'authorised_contact_name'), '') ELSE o.authorised_contact_name END,
        authorised_contact_email = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'authorised_contact_email') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'authorised_contact_email'), '') ELSE o.authorised_contact_email END,
        authorised_contact_phone = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'authorised_contact_phone') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'authorised_contact_phone'), '') ELSE o.authorised_contact_phone END,
        external_reference       = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'external_reference') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'external_reference'), '') ELSE o.external_reference END,
        deployment_label         = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'deployment_label') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'deployment_label'), '') ELSE o.deployment_label END,
        deployment_notes         = CASE WHEN pg_catalog.jsonb_exists(p_patch, 'deployment_notes') THEN NULLIF(pg_catalog.btrim(p_patch ->> 'deployment_notes'), '') ELSE o.deployment_notes END,
        updated_by_kind          = p_kind,
        updated_by               = p_actor
     WHERE o.org_id = p_org
    RETURNING * INTO v_new;
    FOR v_key IN SELECT k FROM pg_catalog.jsonb_object_keys(p_patch) k LOOP
        v_o := pg_catalog.to_jsonb(v_old) -> v_key;
        v_n := pg_catalog.to_jsonb(v_new) -> v_key;
        IF v_o IS DISTINCT FROM v_n THEN
            IF v_key LIKE 'authorised\_contact\_%' THEN
                v_changes := v_changes || pg_catalog.jsonb_build_object(v_key, pg_catalog.jsonb_build_object('changed', TRUE));
            ELSE
                v_changes := v_changes || pg_catalog.jsonb_build_object(v_key, pg_catalog.jsonb_build_object('old', v_o, 'new', v_n));
            END IF;
        END IF;
    END LOOP;
    RETURN pg_catalog.jsonb_build_object('changes', v_changes, 'updated_at', v_new.updated_at);
END;
$$;

-- maintenance only (a DBA runs it, like purge_tenant_binding): a binding whose backend is gone, or older than a day
CREATE FUNCTION public.purge_operator_binding() RETURNS BIGINT
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE n BIGINT;
BEGIN
    DELETE FROM clinical_private.operator_binding b
     WHERE b.bound_at < pg_catalog.clock_timestamp() - INTERVAL '1 day'
        OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_stat_activity a WHERE a.pid = b.backend_pid);
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

-- ── 7. PLATFORM FUNCTIONS (EXECUTE: clinical_platform only) ───────────────────────────────────────────────────────────────────────
-- Error vocabulary (SQLSTATE: meaning): 42501 not bound / not allowed; 28000 no live session or no valid token; 22023 invalid argument (the message
-- starts with a stable token such as field_not_editable:); 23505 duplicate (constraint named in the diagnostics); P0002 no such row; 55000 wrong state;
-- 40001 stale organisation.

-- WP1b: the predicate of the platform's READ policies (organisations, audit_log, staff_invitations): TRUE only inside a transaction that is bound to an
-- operator who is STILL active (the same two facts `_platform_operator()` demands before any platform mutation), FALSE otherwise. It never raises: an
-- unbound read is zero rows, not an error, exactly like the tenant policies' `bound_tenant()` for an unbound request role. It reads the binding by
-- (backend pid, transaction id), so a binding left by an earlier transaction of the same connection never counts; it returns a boolean and discloses
-- nothing. EXECUTE: clinical_platform only (a policy expression runs with the privileges of the invoking role).
CREATE FUNCTION public.platform_operator_is_bound() RETURNS BOOLEAN
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT EXISTS (
        SELECT 1 FROM clinical_private.operator_binding b JOIN public.platform_operators o ON o.operator_id = b.operator_id
         WHERE b.backend_pid = pg_catalog.pg_backend_pid() AND b.xact_id = pg_catalog.pg_current_xact_id()::text AND o.status = 'active'
    )
$$;

-- live-session bind: the ONLY way a transaction acquires an operator identity. Takes the SHA-256 of the cookie token (the raw token never reaches the server)
CREATE FUNCTION public.platform_bind_session(p_hash BYTEA) RETURNS TABLE (operator_id UUID, role TEXT, session_id UUID)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE r RECORD;
BEGIN
    IF p_hash IS NULL OR pg_catalog.octet_length(p_hash) <> 32 THEN
        RAISE EXCEPTION 'platform_bind_session: no live session' USING ERRCODE = '28000';
    END IF;
    SELECT s.operator_id AS op, s.session_id AS sid, o.role AS rl INTO r
      FROM public.platform_sessions s JOIN public.platform_operators o ON o.operator_id = s.operator_id
     WHERE s.token_hash = p_hash AND s.terminated_at IS NULL AND s.expires_at > pg_catalog.now()
       AND s.last_activity_at + pg_catalog.make_interval(mins => s.idle_timeout_minutes) > pg_catalog.now()
       AND o.status = 'active';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'platform_bind_session: no live session' USING ERRCODE = '28000';
    END IF;
    PERFORM public._operator_bind(r.op, r.sid);
    RETURN QUERY SELECT r.op, r.rl, r.sid;
END;
$$;

CREATE FUNCTION public.platform_session_touch(p_hash BYTEA) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE n INTEGER;
BEGIN
    UPDATE public.platform_sessions s SET last_activity_at = pg_catalog.now()
     WHERE s.token_hash = p_hash AND s.terminated_at IS NULL AND s.expires_at > pg_catalog.now()
       AND s.last_activity_at + pg_catalog.make_interval(mins => s.idle_timeout_minutes) > pg_catalog.now();
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n > 0;
END;
$$;

CREATE FUNCTION public.platform_session_end(p_hash BYTEA) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_op UUID; v_sid UUID;
BEGIN
    UPDATE public.platform_sessions s SET terminated_at = pg_catalog.now(), terminated_by = s.operator_id
     WHERE s.token_hash = p_hash AND s.terminated_at IS NULL
    RETURNING s.operator_id, s.session_id INTO v_op, v_sid;
    IF v_op IS NULL THEN
        RETURN FALSE;
    END IF;
    PERFORM public._platform_audit(NULL, v_op, 'PlatformOperator', 'platform_session_ended', 'platform_session', v_sid::text, 'success',
                                   '{"actor_kind": "platform_operator"}'::jsonb, NULL);
    RETURN TRUE;
END;
$$;

-- minting: needs a fresh SINGLE-USE `auth_verified_at` mark (60 s) the platform wrote after it verified password and second factor
CREATE FUNCTION public.platform_mint_session(
    p_operator UUID, p_token_hash BYTEA, p_lifetime INTERVAL, p_idle_minutes INTEGER, p_ip INET, p_user_agent TEXT
) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_id UUID; o RECORD;
BEGIN
    IF p_token_hash IS NULL OR pg_catalog.octet_length(p_token_hash) <> 32 THEN
        RAISE EXCEPTION 'platform_mint_session: token_hash must be a 32-byte SHA-256' USING ERRCODE = '22023';
    END IF;
    IF p_lifetime IS NULL OR p_lifetime <= INTERVAL '0' OR p_lifetime > INTERVAL '8 hours' THEN
        RAISE EXCEPTION 'platform_mint_session: lifetime must be positive and at most 8 hours' USING ERRCODE = '22023';
    END IF;
    IF p_idle_minutes IS NULL OR p_idle_minutes < 1 OR p_idle_minutes > 60 THEN
        RAISE EXCEPTION 'platform_mint_session: idle timeout out of range' USING ERRCODE = '22023';
    END IF;
    SELECT x.status, x.locked_until, x.auth_verified_at, x.totp_enrolled_at INTO o
      FROM public.platform_operators x WHERE x.operator_id = p_operator FOR NO KEY UPDATE;
    IF NOT FOUND OR o.status <> 'active' THEN
        RAISE EXCEPTION 'platform_mint_session: no such active operator' USING ERRCODE = '28000';
    END IF;
    IF o.totp_enrolled_at IS NULL THEN
        RAISE EXCEPTION 'platform_mint_session: an operator without a second factor has no session' USING ERRCODE = '28000';
    END IF;
    IF o.locked_until IS NOT NULL AND o.locked_until > pg_catalog.now() THEN
        RAISE EXCEPTION 'platform_mint_session: the account is locked' USING ERRCODE = '28000';
    END IF;
    IF o.auth_verified_at IS NULL OR o.auth_verified_at < pg_catalog.now() - INTERVAL '60 seconds' OR o.auth_verified_at > pg_catalog.now() + INTERVAL '5 seconds' THEN
        RAISE EXCEPTION 'platform_mint_session: no fresh authentication of this operator' USING ERRCODE = '28000';
    END IF;
    IF (SELECT pg_catalog.count(*) FROM public.platform_sessions s WHERE s.operator_id = p_operator AND s.terminated_at IS NULL AND s.expires_at > pg_catalog.now()) >= 20 THEN
        RAISE EXCEPTION 'platform_mint_session: too many live sessions for this operator' USING ERRCODE = '54000';
    END IF;
    IF (SELECT pg_catalog.count(*) FROM public.platform_sessions s WHERE s.created_at > pg_catalog.now() - INTERVAL '1 minute') >= 120 THEN
        RAISE EXCEPTION 'platform_mint_session: session minting rate limit' USING ERRCODE = '54000';
    END IF;
    UPDATE public.platform_operators x SET auth_verified_at = NULL, failed_login_attempts = 0, locked_until = NULL WHERE x.operator_id = p_operator;
    INSERT INTO public.platform_sessions (operator_id, created_at, expires_at, last_activity_at, idle_timeout_minutes, ip_address, user_agent, token_hash)
    VALUES (p_operator, pg_catalog.now(), pg_catalog.now() + p_lifetime, pg_catalog.now(), p_idle_minutes, p_ip, p_user_agent, p_token_hash)
    RETURNING session_id INTO v_id;
    PERFORM public._platform_audit(NULL, p_operator, 'PlatformOperator', 'platform_session_minted', 'platform_session', v_id::text, 'success',
                                   '{"actor_kind": "platform_operator", "source": "platform_mint_session"}'::jsonb, p_ip);
    RETURN v_id;
END;
$$;

-- a failed operator login (the operator is not yet bound): audit only; the caller keeps the counters itself. A fixed vocabulary of reasons.
CREATE FUNCTION public.platform_audit_login_failure(p_operator UUID, p_reason TEXT, p_ip INET) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF p_reason IS NULL OR p_reason NOT IN ('invalid_credentials', 'locked', 'operator_disabled', 'operator_not_active', 'second_factor_enrolment_required',
                                            'invalid_second_factor', 'activation_failed', 'password_policy_refused') THEN
        RAISE EXCEPTION 'platform_audit_login_failure: unknown reason' USING ERRCODE = '22023';
    END IF;
    PERFORM public._platform_audit(NULL, NULL, 'PlatformOperator', 'platform_login_failed', 'platform_operator', p_operator::text, 'denied',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'reason', p_reason), p_ip);
END;
$$;

-- TWO-CUSTODIAN BOOTSTRAP: the first two operator_admins. No operator exists yet, so the actor is not a database principal: the audit row carries the
-- operating context (who ran it, from where) as bounded text. Closes for good once two bootstrap-origin operators exist.
CREATE FUNCTION public.platform_bootstrap_create_operator(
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
    VALUES (v_email, pg_catalog.btrim(p_display_name), 'operator_admin', 'pending_activation', p_activation_hash, p_activation_expires, TRUE)
    RETURNING operator_id INTO v_id;
    PERFORM public._platform_audit(NULL, NULL, 'PlatformBootstrap', 'platform_operator_bootstrapped', 'platform_operator', v_id::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'bootstrap_custodian', 'role', 'operator_admin', 'email', v_email, 'operating_context', v_ctx), NULL);
    RETURN v_id;
END;
$$;

-- an operator sets their own password and second factor with the activation code (the platform verified the code and wrote the fresh mark first).
-- Also completes a second-factor recovery (an ACTIVE operator whose factor was cleared by recovery approval). The code is consumed.
CREATE FUNCTION public.platform_operator_activate(
    p_operator UUID, p_password_hash TEXT, p_totp_secret TEXT, p_totp_step BIGINT, p_backup_hashes TEXT[], p_ip INET
) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE o RECORD;
BEGIN
    IF p_password_hash IS NULL OR p_totp_secret IS NULL OR p_backup_hashes IS NULL OR pg_catalog.cardinality(p_backup_hashes) < 1 THEN
        RAISE EXCEPTION 'platform_operator_activate: password hash, second factor and backup codes are required' USING ERRCODE = '22023';
    END IF;
    SELECT x.status, x.bootstrap_origin, x.approved_by, x.activation_code_hash, x.activation_code_expires_at, x.auth_verified_at, x.totp_enrolled_at INTO o
      FROM public.platform_operators x WHERE x.operator_id = p_operator FOR NO KEY UPDATE;
    IF NOT FOUND OR o.activation_code_hash IS NULL OR o.activation_code_expires_at <= pg_catalog.now()
       OR NOT ((o.status = 'pending_activation' AND (o.bootstrap_origin OR o.approved_by IS NOT NULL)) OR (o.status = 'active' AND o.totp_enrolled_at IS NULL)) THEN
        RAISE EXCEPTION 'platform_operator_activate: no valid activation for this operator' USING ERRCODE = '28000';
    END IF;
    IF o.auth_verified_at IS NULL OR o.auth_verified_at < pg_catalog.now() - INTERVAL '60 seconds' OR o.auth_verified_at > pg_catalog.now() + INTERVAL '5 seconds' THEN
        RAISE EXCEPTION 'platform_operator_activate: the activation code was not just verified' USING ERRCODE = '28000';
    END IF;
    UPDATE public.platform_operators x SET
        status = 'active', password_hash = p_password_hash, password_changed_at = pg_catalog.now(), totp_secret = p_totp_secret,
        totp_enrolled_at = pg_catalog.now(), totp_last_used_step = p_totp_step, failed_login_attempts = 0, locked_until = NULL,
        auth_verified_at = NULL, activation_code_hash = NULL, activation_code_expires_at = NULL, updated_at = pg_catalog.now()
     WHERE x.operator_id = p_operator;
    UPDATE public.platform_operator_backup_codes c SET used_at = pg_catalog.now() WHERE c.operator_id = p_operator AND c.used_at IS NULL;
    INSERT INTO public.platform_operator_backup_codes (operator_id, code_hash) SELECT p_operator, h FROM pg_catalog.unnest(p_backup_hashes) AS h;
    PERFORM public._platform_audit(NULL, p_operator, 'PlatformOperator', 'platform_operator_activated', 'platform_operator', p_operator::text, 'success',
                                   '{"actor_kind": "platform_operator"}'::jsonb, p_ip);
END;
$$;

-- the bound operator changes their own password (the platform verified the old one); their OTHER sessions end
CREATE FUNCTION public.platform_operator_change_password(p_password_hash TEXT, p_keep_session UUID) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; n INTEGER;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF p_password_hash IS NULL OR pg_catalog.char_length(p_password_hash) < 20 THEN
        RAISE EXCEPTION 'platform_operator_change_password: a password hash is required' USING ERRCODE = '22023';
    END IF;
    UPDATE public.platform_operators x SET password_hash = p_password_hash, password_changed_at = pg_catalog.now(), updated_at = pg_catalog.now()
     WHERE x.operator_id = a.operator_id;
    UPDATE public.platform_sessions s SET terminated_at = pg_catalog.now(), terminated_by = a.operator_id
     WHERE s.operator_id = a.operator_id AND s.terminated_at IS NULL AND s.session_id IS DISTINCT FROM p_keep_session;
    GET DIAGNOSTICS n = ROW_COUNT;
    PERFORM public._platform_audit(NULL, a.operator_id, 'PlatformOperator', 'platform_password_changed', 'platform_operator', a.operator_id::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'sessions_terminated', n), NULL);
    RETURN n;
END;
$$;

-- two-person operator management: an operator_admin PROPOSES, a DIFFERENT operator_admin APPROVES; only then can the operator activate
CREATE FUNCTION public.platform_operator_propose(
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
    IF p_role IS NULL OR p_role NOT IN ('operator', 'operator_admin') THEN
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

CREATE FUNCTION public.platform_operator_approve(p_operator UUID) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; o RECORD;
BEGIN
    SELECT * INTO a FROM public._platform_operator_admin();
    SELECT x.status, x.created_by, x.approved_by INTO o FROM public.platform_operators x WHERE x.operator_id = p_operator FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such operator' USING ERRCODE = 'P0002';
    END IF;
    IF o.status <> 'pending_activation' OR o.approved_by IS NOT NULL OR o.created_by IS NULL THEN
        RAISE EXCEPTION 'operator_not_awaiting_approval' USING ERRCODE = '55000';
    END IF;
    IF a.operator_id = p_operator OR a.operator_id = o.created_by THEN
        RAISE EXCEPTION 'two_person_rule: the approver must be another operator_admin than the proposer, and not the operator' USING ERRCODE = '42501';
    END IF;
    UPDATE public.platform_operators x SET approved_by = a.operator_id, approved_at = pg_catalog.now(), updated_at = pg_catalog.now() WHERE x.operator_id = p_operator;
    PERFORM public._platform_audit(NULL, a.operator_id, 'PlatformOperator', 'platform_operator_approved', 'platform_operator', p_operator::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'proposed_by', o.created_by), NULL);
    RETURN TRUE;
END;
$$;

-- a fresh activation code for an approved operator whose first one expired
CREATE FUNCTION public.platform_operator_issue_activation(p_operator UUID, p_activation_hash TEXT, p_activation_expires TIMESTAMPTZ) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; o RECORD;
BEGIN
    SELECT * INTO a FROM public._platform_operator_admin();
    IF p_activation_hash IS NULL OR pg_catalog.char_length(p_activation_hash) NOT BETWEEN 20 AND 200
       OR p_activation_expires IS NULL OR p_activation_expires <= pg_catalog.now() OR p_activation_expires > pg_catalog.now() + INTERVAL '72 hours' THEN
        RAISE EXCEPTION 'invalid_activation_code: a hash and an expiry within 72 hours are required' USING ERRCODE = '22023';
    END IF;
    SELECT x.status, x.bootstrap_origin, x.approved_by INTO o FROM public.platform_operators x WHERE x.operator_id = p_operator FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such operator' USING ERRCODE = 'P0002';
    END IF;
    IF o.status <> 'pending_activation' OR NOT (o.bootstrap_origin OR o.approved_by IS NOT NULL) THEN
        RAISE EXCEPTION 'operator_not_awaiting_activation' USING ERRCODE = '55000';
    END IF;
    UPDATE public.platform_operators x SET activation_code_hash = p_activation_hash, activation_code_expires_at = p_activation_expires, updated_at = pg_catalog.now()
     WHERE x.operator_id = p_operator;
    PERFORM public._platform_audit(NULL, a.operator_id, 'PlatformOperator', 'platform_operator_activation_reissued', 'platform_operator', p_operator::text, 'success',
                                   '{"actor_kind": "platform_operator"}'::jsonb, NULL);
    RETURN TRUE;
END;
$$;

CREATE FUNCTION public.platform_operator_set_disabled(p_operator UUID, p_disabled BOOLEAN, p_reason TEXT) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; o RECORD; n INTEGER := 0; v_reason TEXT := pg_catalog.btrim(p_reason);
BEGIN
    SELECT * INTO a FROM public._platform_operator_admin();
    IF p_disabled IS NULL OR v_reason IS NULL OR pg_catalog.char_length(v_reason) NOT BETWEEN 1 AND 500 THEN
        RAISE EXCEPTION 'invalid_reason: a reason of 1 to 500 characters is required' USING ERRCODE = '22023';
    END IF;
    IF a.operator_id = p_operator THEN
        RAISE EXCEPTION 'an operator cannot disable or enable themselves' USING ERRCODE = '42501';
    END IF;
    SELECT x.status INTO o FROM public.platform_operators x WHERE x.operator_id = p_operator FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such operator' USING ERRCODE = 'P0002';
    END IF;
    IF p_disabled THEN
        IF o.status = 'disabled' THEN
            RAISE EXCEPTION 'operator_already_disabled' USING ERRCODE = '55000';
        END IF;
        -- no "last operator_admin" guard is needed: the caller is an ACTIVE operator_admin other than the target (checked above), so one always remains
        UPDATE public.platform_operators x SET status = 'disabled', disabled_at = pg_catalog.now(), disabled_by = a.operator_id, disabled_reason = v_reason,
               updated_at = pg_catalog.now() WHERE x.operator_id = p_operator;
        UPDATE public.platform_sessions s SET terminated_at = pg_catalog.now(), terminated_by = a.operator_id WHERE s.operator_id = p_operator AND s.terminated_at IS NULL;
        GET DIAGNOSTICS n = ROW_COUNT;
    ELSE
        IF o.status <> 'disabled' THEN
            RAISE EXCEPTION 'operator_not_disabled' USING ERRCODE = '55000';
        END IF;
        UPDATE public.platform_operators x SET status = CASE WHEN x.password_hash IS NULL THEN 'pending_activation' ELSE 'active' END,
               disabled_at = NULL, disabled_by = NULL, disabled_reason = NULL, failed_login_attempts = 0, locked_until = NULL, updated_at = pg_catalog.now()
         WHERE x.operator_id = p_operator;
    END IF;
    PERFORM public._platform_audit(NULL, a.operator_id, 'PlatformOperator',
                                   CASE WHEN p_disabled THEN 'platform_operator_disabled' ELSE 'platform_operator_enabled' END,
                                   'platform_operator', p_operator::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'reason', v_reason, 'sessions_terminated', n), NULL);
    RETURN n;
END;
$$;

-- operator second-factor recovery, D-09: two DISTINCT operator_admins, each attesting how the person's identity was verified
CREATE FUNCTION public.platform_operator_recovery_request(p_operator UUID, p_method TEXT, p_reference TEXT, p_verified_by TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; o RECORD;
BEGIN
    SELECT * INTO a FROM public._platform_operator_admin();
    IF p_method IS NULL OR p_method NOT IN ('in_person_id_check', 'video_id_check', 'hospital_hr_confirmation')
       OR p_reference IS NULL OR pg_catalog.char_length(pg_catalog.btrim(p_reference)) NOT BETWEEN 1 AND 200
       OR p_verified_by IS NULL OR pg_catalog.char_length(pg_catalog.btrim(p_verified_by)) NOT BETWEEN 1 AND 120 THEN
        RAISE EXCEPTION 'invalid_identity_verification: a method in the fixed vocabulary, a reference and a verifier are required' USING ERRCODE = '22023';
    END IF;
    IF a.operator_id = p_operator THEN
        RAISE EXCEPTION 'two_person_rule: custodians cannot recover their own factor' USING ERRCODE = '42501';
    END IF;
    SELECT x.status INTO o FROM public.platform_operators x WHERE x.operator_id = p_operator FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such operator' USING ERRCODE = 'P0002';
    END IF;
    IF o.status <> 'active' THEN
        RAISE EXCEPTION 'operator_not_active' USING ERRCODE = '55000';
    END IF;
    UPDATE public.platform_operators x SET recovery_requested_by = a.operator_id, recovery_requested_at = pg_catalog.now(), updated_at = pg_catalog.now()
     WHERE x.operator_id = p_operator;
    PERFORM public._platform_audit(NULL, a.operator_id, 'PlatformOperator', 'platform_mfa_recovery_requested', 'platform_operator', p_operator::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'method', p_method, 'reference', pg_catalog.btrim(p_reference),
                                                                 'verified_by', pg_catalog.btrim(p_verified_by)), NULL);
    RETURN TRUE;
END;
$$;

CREATE FUNCTION public.platform_operator_recovery_approve(
    p_operator UUID, p_method TEXT, p_reference TEXT, p_verified_by TEXT, p_activation_hash TEXT, p_activation_expires TIMESTAMPTZ
) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; o RECORD; n INTEGER;
BEGIN
    SELECT * INTO a FROM public._platform_operator_admin();
    IF p_method IS NULL OR p_method NOT IN ('in_person_id_check', 'video_id_check', 'hospital_hr_confirmation')
       OR p_reference IS NULL OR pg_catalog.char_length(pg_catalog.btrim(p_reference)) NOT BETWEEN 1 AND 200
       OR p_verified_by IS NULL OR pg_catalog.char_length(pg_catalog.btrim(p_verified_by)) NOT BETWEEN 1 AND 120 THEN
        RAISE EXCEPTION 'invalid_identity_verification: a method in the fixed vocabulary, a reference and a verifier are required' USING ERRCODE = '22023';
    END IF;
    IF p_activation_hash IS NULL OR pg_catalog.char_length(p_activation_hash) NOT BETWEEN 20 AND 200
       OR p_activation_expires IS NULL OR p_activation_expires <= pg_catalog.now() OR p_activation_expires > pg_catalog.now() + INTERVAL '72 hours' THEN
        RAISE EXCEPTION 'invalid_activation_code: a hash and an expiry within 72 hours are required' USING ERRCODE = '22023';
    END IF;
    SELECT x.status, x.recovery_requested_by, x.recovery_requested_at INTO o FROM public.platform_operators x WHERE x.operator_id = p_operator FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such operator' USING ERRCODE = 'P0002';
    END IF;
    IF o.status <> 'active' OR o.recovery_requested_by IS NULL OR o.recovery_requested_at < pg_catalog.now() - INTERVAL '24 hours' THEN
        RAISE EXCEPTION 'no_open_recovery_request' USING ERRCODE = '55000';
    END IF;
    IF a.operator_id = p_operator OR a.operator_id = o.recovery_requested_by THEN
        RAISE EXCEPTION 'two_person_rule: the approver must be another operator_admin than the requester, and not the operator' USING ERRCODE = '42501';
    END IF;
    UPDATE public.platform_operators x SET totp_secret = NULL, totp_enrolled_at = NULL, totp_last_used_step = NULL, activation_code_hash = p_activation_hash,
           activation_code_expires_at = p_activation_expires, recovery_requested_by = NULL, recovery_requested_at = NULL, auth_verified_at = NULL,
           updated_at = pg_catalog.now()
     WHERE x.operator_id = p_operator;
    UPDATE public.platform_operator_backup_codes c SET used_at = pg_catalog.now() WHERE c.operator_id = p_operator AND c.used_at IS NULL;
    UPDATE public.platform_sessions s SET terminated_at = pg_catalog.now(), terminated_by = a.operator_id WHERE s.operator_id = p_operator AND s.terminated_at IS NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    PERFORM public._platform_audit(NULL, a.operator_id, 'PlatformOperator', 'platform_mfa_recovery_approved', 'platform_operator', p_operator::text, 'success',
                                   pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'method', p_method, 'reference', pg_catalog.btrim(p_reference),
                                                                 'verified_by', pg_catalog.btrim(p_verified_by), 'requested_by', o.recovery_requested_by,
                                                                 'sessions_terminated', n), NULL);
    RETURN n;
END;
$$;

-- REGISTER A HOSPITAL: status 'pending' (disabled) until its first administrator activates. Duplicate name / code: 23505 on the unique indexes
-- organisations_platform_name_unique / organisations_org_code_unique. Returns the new org_id.
CREATE FUNCTION public.platform_register_organisation(p_name TEXT, p_org_code TEXT, p_profile JSONB) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; v_id UUID := pg_catalog.gen_random_uuid(); v_name TEXT := pg_catalog.btrim(p_name); v_code TEXT := pg_catalog.lower(pg_catalog.btrim(p_org_code));
    v_profile JSONB := COALESCE(p_profile, '{}'::jsonb); v_key TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- operator-editable fields (name, profile, authorised contact, deployment metadata), optimistic concurrency on updated_at. Returns the new updated_at.
CREATE FUNCTION public.platform_update_organisation(p_org UUID, p_patch JSONB, p_expected_updated_at TIMESTAMPTZ) RETURNS TIMESTAMPTZ
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- D4 (recommended default): SUSPENSION is one operator; REACTIVATION needs a request by one operator and the act of a DIFFERENT one within 72 hours
CREATE FUNCTION public.platform_organisation_request_reactivation(p_org UUID, p_reason TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_status TEXT; v_reason TEXT := pg_catalog.btrim(p_reason);
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- suspend ('suspended': every live staff and patient session of the organisation ends in the same transaction) or reactivate ('active': needs the request
-- above by a different operator; the organisation returns to 'active' if it has an active Administrator, else to 'pending'). Returns sessions terminated.
CREATE FUNCTION public.platform_set_organisation_status(p_org UUID, p_status TEXT, p_reason TEXT) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; o public.organisations%ROWTYPE; n INTEGER := 0; m INTEGER := 0; v_reason TEXT := pg_catalog.btrim(p_reason); v_target TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- the initial-administrator invitation. The organisation must not be suspended and must have no active Administrator; the address must not already be a user
-- of it and must hold no pending invitation. Returns ONLY the invitation id (no user data). The caller generated the token and sends its SHA-256.
CREATE FUNCTION public.platform_invite_initial_administrator(p_org UUID, p_email TEXT, p_token_hash BYTEA, p_expires_at TIMESTAMPTZ) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v_status TEXT; v_id UUID; v_email TEXT := pg_catalog.btrim(p_email);
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

CREATE FUNCTION public.platform_revoke_invitation(p_invitation UUID) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; i RECORD;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- resend = ROTATE: the new hash replaces the old (the old token dies), a new expiry, the resend counter; also revives an expired (unaccepted) invitation
CREATE FUNCTION public.platform_rotate_invitation(p_invitation UUID, p_new_hash BYTEA, p_expires_at TIMESTAMPTZ) RETURNS TIMESTAMPTZ
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; i RECORD; v_org_status TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- ── 8. TENANT FUNCTIONS (EXECUTE: clinical_web). Gate: the bound principal is a staff Administrator of the bound organisation (_tenant_admin, 0023) ──

-- invite a member of staff. Returns the invitation id. ttl NULL = 72 hours; at most 14 days. The address must not be a user and must hold no pending invitation.
CREATE FUNCTION public.tenant_invitation_create(p_email TEXT, p_token_hash BYTEA, p_roles TEXT[], p_basis TEXT, p_ttl INTERVAL) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; v_email TEXT := pg_catalog.btrim(p_email); v_roles TEXT[] := COALESCE(p_roles, '{}'::text[]); v_ttl INTERVAL := COALESCE(p_ttl, INTERVAL '72 hours');
    v_basis TEXT := NULLIF(pg_catalog.btrim(p_basis), ''); v_id UUID; v_status TEXT;
BEGIN
    SELECT * INTO a FROM public._tenant_admin();
    IF p_token_hash IS NULL OR pg_catalog.octet_length(p_token_hash) <> 32 THEN
        RAISE EXCEPTION 'invalid_token_hash: a 32-byte SHA-256 is required' USING ERRCODE = '22023';
    END IF;
    IF v_ttl <= INTERVAL '0' OR v_ttl > INTERVAL '14 days' THEN
        RAISE EXCEPTION 'invalid_expiry: the invitation must expire within 14 days' USING ERRCODE = '22023';
    END IF;
    IF v_email IS NULL OR v_email !~ '^[^@[:space:]]+@[^@[:space:]]+[.][^@[:space:]]+$' OR pg_catalog.char_length(v_email) > 320 THEN
        RAISE EXCEPTION 'invalid_email' USING ERRCODE = '22023';
    END IF;
    IF NOT (v_roles <@ ARRAY['Orderer', 'Lab technician', 'Interpreter', 'Approver', 'Administrator', 'Auditor', 'Legal and Privacy']::text[]) THEN
        RAISE EXCEPTION 'invalid_role: a role is not assignable to a person' USING ERRCODE = '22023';
    END IF;
    IF 'Approver' = ANY (v_roles) AND v_basis IS NULL THEN
        RAISE EXCEPTION 'approver_basis_required' USING ERRCODE = '22023';
    END IF;
    IF NOT ('Approver' = ANY (v_roles)) AND v_basis IS NOT NULL THEN
        RAISE EXCEPTION 'approver_basis_not_applicable' USING ERRCODE = '22023';
    END IF;
    SELECT o.status INTO v_status FROM public.organisations o WHERE o.org_id = a.org_id;
    IF v_status IS DISTINCT FROM 'active' THEN
        RAISE EXCEPTION 'organisation_not_active' USING ERRCODE = '55000';
    END IF;
    IF EXISTS (SELECT 1 FROM public.users u WHERE u.org_id = a.org_id AND pg_catalog.lower(u.email) = pg_catalog.lower(v_email)) THEN
        RAISE EXCEPTION 'user_email_in_use' USING ERRCODE = '23505';
    END IF;
    PERFORM public._invitation_expire_stale(a.org_id, pg_catalog.lower(v_email));
    IF EXISTS (SELECT 1 FROM public.staff_invitations i WHERE i.org_id = a.org_id AND i.email_key = pg_catalog.lower(v_email) AND i.status = 'pending') THEN
        RAISE EXCEPTION 'invitation_already_pending' USING ERRCODE = '23505';
    END IF;
    INSERT INTO public.staff_invitations (org_id, email, purpose, proposed_roles, approver_basis, token_hash, created_by_user, expires_at)
    VALUES (a.org_id, v_email, 'staff_member', v_roles, v_basis, p_token_hash, a.actor_id, pg_catalog.now() + v_ttl)
    RETURNING invitation_id INTO v_id;
    PERFORM public._platform_audit(a.org_id, a.actor_id, 'Administrator', 'staff_invited', 'staff_invitation', v_id::text, 'success',
                                   pg_catalog.jsonb_build_object('invitation_id', v_id, 'purpose', 'staff_member', 'email', v_email, 'roles', pg_catalog.to_jsonb(v_roles),
                                                                 'expires_at', pg_catalog.now() + v_ttl), NULL);
    RETURN v_id;
END;
$$;

CREATE FUNCTION public.tenant_invitation_revoke(p_invitation UUID) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; i RECORD;
BEGIN
    SELECT * INTO a FROM public._tenant_admin();
    SELECT x.status, x.purpose INTO i FROM public.staff_invitations x
     WHERE x.invitation_id = p_invitation AND x.org_id = a.org_id AND x.purpose <> 'initial_administrator' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such invitation' USING ERRCODE = 'P0002';
    END IF;
    IF i.status <> 'pending' THEN
        RETURN FALSE;
    END IF;
    UPDATE public.staff_invitations x SET status = 'revoked', revoked_at = pg_catalog.now(), revoked_by_user = a.actor_id WHERE x.invitation_id = p_invitation;
    PERFORM public._platform_audit(a.org_id, a.actor_id, 'Administrator', 'invitation_revoked', 'staff_invitation', p_invitation::text, 'success',
                                   pg_catalog.jsonb_build_object('invitation_id', p_invitation, 'purpose', i.purpose), NULL);
    RETURN TRUE;
END;
$$;

CREATE FUNCTION public.tenant_invitation_rotate(p_invitation UUID, p_new_hash BYTEA, p_ttl INTERVAL) RETURNS TIMESTAMPTZ
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; i RECORD; v_ttl INTERVAL := COALESCE(p_ttl, INTERVAL '72 hours'); v_expires TIMESTAMPTZ; v_status TEXT;
BEGIN
    SELECT * INTO a FROM public._tenant_admin();
    IF p_new_hash IS NULL OR pg_catalog.octet_length(p_new_hash) <> 32 THEN
        RAISE EXCEPTION 'invalid_token_hash: a 32-byte SHA-256 is required' USING ERRCODE = '22023';
    END IF;
    IF v_ttl <= INTERVAL '0' OR v_ttl > INTERVAL '14 days' THEN
        RAISE EXCEPTION 'invalid_expiry: the invitation must expire within 14 days' USING ERRCODE = '22023';
    END IF;
    SELECT x.status, x.purpose, x.email_key INTO i FROM public.staff_invitations x
     WHERE x.invitation_id = p_invitation AND x.org_id = a.org_id AND x.purpose <> 'initial_administrator' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such invitation' USING ERRCODE = 'P0002';
    END IF;
    IF i.status NOT IN ('pending', 'expired') THEN
        RAISE EXCEPTION 'invitation_not_open' USING ERRCODE = '55000';
    END IF;
    SELECT o.status INTO v_status FROM public.organisations o WHERE o.org_id = a.org_id;
    IF v_status IS DISTINCT FROM 'active' THEN
        RAISE EXCEPTION 'organisation_not_active' USING ERRCODE = '55000';
    END IF;
    IF i.status = 'expired' AND EXISTS (SELECT 1 FROM public.staff_invitations y WHERE y.org_id = a.org_id AND y.email_key = i.email_key AND y.status = 'pending') THEN
        RAISE EXCEPTION 'invitation_already_pending' USING ERRCODE = '23505';
    END IF;
    v_expires := pg_catalog.now() + v_ttl;
    UPDATE public.staff_invitations x SET token_hash = p_new_hash, status = 'pending', last_sent_at = pg_catalog.now(), expires_at = v_expires, resend_count = x.resend_count + 1
     WHERE x.invitation_id = p_invitation;
    PERFORM public._platform_audit(a.org_id, a.actor_id, 'Administrator', 'invitation_resent', 'staff_invitation', p_invitation::text, 'success',
                                   pg_catalog.jsonb_build_object('invitation_id', p_invitation, 'purpose', i.purpose, 'expires_at', v_expires), NULL);
    RETURN v_expires;
END;
$$;

-- password-reset initiation WITHOUT the Administrator knowing the new password: an invitation for an existing user (not a system account, not the caller)
CREATE FUNCTION public.tenant_password_reset_invite(p_user UUID, p_token_hash BYTEA, p_ttl INTERVAL) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; u RECORD; v_ttl INTERVAL := COALESCE(p_ttl, INTERVAL '72 hours'); v_id UUID; v_status TEXT;
BEGIN
    SELECT * INTO a FROM public._tenant_admin();
    IF p_token_hash IS NULL OR pg_catalog.octet_length(p_token_hash) <> 32 THEN
        RAISE EXCEPTION 'invalid_token_hash: a 32-byte SHA-256 is required' USING ERRCODE = '22023';
    END IF;
    IF v_ttl <= INTERVAL '0' OR v_ttl > INTERVAL '14 days' THEN
        RAISE EXCEPTION 'invalid_expiry: the invitation must expire within 14 days' USING ERRCODE = '22023';
    END IF;
    SELECT x.email, x.disabled, x.is_system_account INTO u FROM public.users x WHERE x.user_id = p_user AND x.org_id = a.org_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such user' USING ERRCODE = 'P0002';
    END IF;
    IF u.is_system_account OR u.disabled OR p_user = a.actor_id THEN
        RAISE EXCEPTION 'user_not_resettable' USING ERRCODE = '55000';
    END IF;
    SELECT o.status INTO v_status FROM public.organisations o WHERE o.org_id = a.org_id;
    IF v_status IS DISTINCT FROM 'active' THEN
        RAISE EXCEPTION 'organisation_not_active' USING ERRCODE = '55000';
    END IF;
    PERFORM public._invitation_expire_stale(a.org_id, pg_catalog.lower(u.email));
    IF EXISTS (SELECT 1 FROM public.staff_invitations i WHERE i.org_id = a.org_id AND i.email_key = pg_catalog.lower(u.email) AND i.status = 'pending') THEN
        RAISE EXCEPTION 'invitation_already_pending' USING ERRCODE = '23505';
    END IF;
    INSERT INTO public.staff_invitations (org_id, email, purpose, target_user_id, token_hash, created_by_user, expires_at)
    VALUES (a.org_id, u.email, 'password_reset', p_user, p_token_hash, a.actor_id, pg_catalog.now() + v_ttl)
    RETURNING invitation_id INTO v_id;
    PERFORM public._platform_audit(a.org_id, a.actor_id, 'Administrator', 'password_reset_invited', 'staff_invitation', v_id::text, 'success',
                                   pg_catalog.jsonb_build_object('invitation_id', v_id, 'purpose', 'password_reset', 'target_user_id', p_user,
                                                                 'expires_at', pg_catalog.now() + v_ttl), NULL);
    RETURN v_id;
END;
$$;

-- the Administrator edits their OWN organisation's profile: an allow-list of columns IN SQL (address, phone, general e-mail, external reference). Anything
-- else (name, org_code, status, authorised contact, deployment metadata, org_id) is refused. Returns {"changes": {...}, "updated_at": ...}.
CREATE FUNCTION public.tenant_organisation_update_profile(p_patch JSONB) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r JSONB; v_status TEXT;
BEGIN
    SELECT * INTO a FROM public._tenant_admin();
    SELECT o.status INTO v_status FROM public.organisations o WHERE o.org_id = a.org_id;
    IF v_status IS DISTINCT FROM 'active' THEN
        RAISE EXCEPTION 'organisation_not_active' USING ERRCODE = '55000';
    END IF;
    r := public._organisation_apply_patch(a.org_id, p_patch,
        ARRAY['address_line1', 'address_line2', 'city', 'region', 'postal_code', 'country', 'phone', 'general_email', 'external_reference'],
        'administrator', a.actor_id, NULL);
    IF r -> 'changes' <> '{}'::jsonb THEN
        PERFORM public._platform_audit(a.org_id, a.actor_id, 'Administrator', 'organisation_profile_updated', 'organisation', a.org_id::text, 'success',
                                       pg_catalog.jsonb_build_object('updated_by_kind', 'administrator', 'changes', r -> 'changes'), NULL);
    END IF;
    RETURN r;
END;
$$;

-- ── 9. AUTHENTICATOR FUNCTIONS (EXECUTE: clinical_auth). Not tenant-bound: the invitation token IS the credential ──────────────────────

-- read-only: one PENDING, UNEXPIRED invitation of an organisation that is not suspended, by the SHA-256 of its token; zero rows otherwise (one answer for
-- unknown, used, revoked, expired and suspended: no reason is disclosed)
CREATE FUNCTION public.auth_invitation_lookup(p_hash BYTEA)
RETURNS TABLE (invitation_id UUID, org_id UUID, org_name TEXT, email TEXT, purpose TEXT, proposed_roles TEXT[], expires_at TIMESTAMPTZ, target_user_id UUID)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
BEGIN
    IF p_hash IS NULL OR pg_catalog.octet_length(p_hash) <> 32 THEN
        RETURN;
    END IF;
    RETURN QUERY
    SELECT i.invitation_id, i.org_id, o.name, i.email, i.purpose, i.proposed_roles, i.expires_at, i.target_user_id
      FROM public.staff_invitations i JOIN public.organisations o ON o.org_id = i.org_id
     WHERE i.token_hash = p_hash AND i.status = 'pending' AND i.expires_at > pg_catalog.now() AND o.status IN ('pending', 'active');
END;
$$;

-- ACTIVATE (initial_administrator or staff_member). ONE transaction, SINGLE USE: the user is created with the password hash and enrolled second factor the
-- invitee chose (the caller verified the first authenticator code and passes its step), the roles come from THE INVITATION ROW (never from the caller), the
-- invitation is consumed, an initial administrator's organisation goes pending -> active, and the audit rows are written. Every refusal is the same
-- SQLSTATE 28000 and message. Returns the new user and organisation; the caller then opens a session through the existing verification-mark + mint_session path.
CREATE FUNCTION public.auth_invitation_activate(
    p_hash BYTEA, p_password_hash TEXT, p_totp_secret TEXT, p_totp_step BIGINT, p_backup_hashes TEXT[], p_full_name TEXT, p_ip INET
) RETURNS TABLE (user_id UUID, org_id UUID)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    i RECORD; v_org_status TEXT; v_user UUID := pg_catalog.gen_random_uuid(); v_role TEXT; v_assigner UUID; v_name TEXT := NULLIF(pg_catalog.btrim(p_full_name), '');
BEGIN
    IF p_hash IS NULL OR pg_catalog.octet_length(p_hash) <> 32 THEN
        RAISE EXCEPTION 'auth_invitation_activate: invalid or expired invitation' USING ERRCODE = '28000';
    END IF;
    IF p_password_hash IS NULL OR p_totp_secret IS NULL OR p_backup_hashes IS NULL OR pg_catalog.cardinality(p_backup_hashes) < 1
       OR (v_name IS NOT NULL AND pg_catalog.char_length(v_name) > 200) THEN
        RAISE EXCEPTION 'auth_invitation_activate: password hash, second factor and backup codes are required' USING ERRCODE = '22023';
    END IF;
    SELECT x.invitation_id, x.org_id, x.email, x.purpose, x.proposed_roles, x.approver_basis, x.created_by_user INTO i
      FROM public.staff_invitations x
     WHERE x.token_hash = p_hash AND x.status = 'pending' AND x.expires_at > pg_catalog.now() AND x.purpose IN ('initial_administrator', 'staff_member') FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'auth_invitation_activate: invalid or expired invitation' USING ERRCODE = '28000';
    END IF;
    SELECT o.status INTO v_org_status FROM public.organisations o WHERE o.org_id = i.org_id FOR UPDATE;
    IF v_org_status NOT IN ('pending', 'active') OR (i.purpose = 'initial_administrator' AND v_org_status = 'active' AND EXISTS (
           SELECT 1 FROM public.role_assignments r JOIN public.users u ON u.user_id = r.user_id AND u.org_id = r.org_id
            WHERE r.org_id = i.org_id AND r.role = 'Administrator' AND r.revoked_at IS NULL AND NOT u.disabled)) THEN
        RAISE EXCEPTION 'auth_invitation_activate: invalid or expired invitation' USING ERRCODE = '28000';
    END IF;
    IF i.purpose = 'staff_member' AND NOT EXISTS (
           SELECT 1 FROM public.role_assignments r JOIN public.users u ON u.user_id = r.user_id AND u.org_id = r.org_id
            WHERE r.user_id = i.created_by_user AND r.org_id = i.org_id AND r.role = 'Administrator' AND r.revoked_at IS NULL AND NOT u.disabled) THEN
        RAISE EXCEPTION 'auth_invitation_activate: invalid or expired invitation' USING ERRCODE = '28000';
    END IF;
    IF EXISTS (SELECT 1 FROM public.users u WHERE u.org_id = i.org_id AND pg_catalog.lower(u.email) = pg_catalog.lower(i.email)) THEN
        RAISE EXCEPTION 'user_email_in_use' USING ERRCODE = '23505';
    END IF;
    INSERT INTO public.users (user_id, org_id, email, full_name, password_hash, password_changed_at, password_reset_required, totp_secret, totp_enrolled_at,
                              totp_last_used_step, created_at, updated_at)
    VALUES (v_user, i.org_id, i.email, v_name, p_password_hash, pg_catalog.now(), FALSE, p_totp_secret, pg_catalog.now(), p_totp_step, pg_catalog.now(), pg_catalog.now());
    INSERT INTO public.totp_backup_codes (code_id, user_id, org_id, code_hash, created_at)
    SELECT pg_catalog.gen_random_uuid(), v_user, i.org_id, h, pg_catalog.now() FROM pg_catalog.unnest(p_backup_hashes) AS h;
    v_assigner := CASE WHEN i.purpose = 'initial_administrator' THEN v_user ELSE i.created_by_user END;
    FOREACH v_role IN ARRAY i.proposed_roles LOOP
        INSERT INTO public.role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis)
        VALUES (v_user, i.org_id, v_role, v_assigner, pg_catalog.now(), CASE WHEN v_role = 'Approver' THEN i.approver_basis ELSE NULL END);
        PERFORM public._platform_audit(i.org_id, v_assigner, 'Administrator', 'role_assigned', 'role_assignment', v_user::text, 'success',
                                       pg_catalog.jsonb_build_object('target_user_id', v_user, 'role', v_role, 'source', 'invitation', 'invitation_id', i.invitation_id), p_ip);
    END LOOP;
    UPDATE public.staff_invitations x SET status = 'accepted', accepted_at = pg_catalog.now(), accepted_user_id = v_user WHERE x.invitation_id = i.invitation_id;
    IF i.purpose = 'initial_administrator' AND v_org_status = 'pending' THEN
        UPDATE public.organisations o SET status = 'active', updated_by_kind = 'system', updated_by = v_user WHERE o.org_id = i.org_id;
    END IF;
    PERFORM public._platform_audit(i.org_id, v_user, NULL, 'invitation_accepted', 'staff_invitation', i.invitation_id::text, 'success',
                                   pg_catalog.jsonb_build_object('invitation_id', i.invitation_id, 'purpose', i.purpose, 'roles', pg_catalog.to_jsonb(i.proposed_roles)), p_ip);
    PERFORM public._platform_audit(i.org_id, v_user, NULL, 'user_activated', 'user', v_user::text, 'success',
                                   pg_catalog.jsonb_build_object('invitation_id', i.invitation_id, 'purpose', i.purpose), p_ip);
    PERFORM public._platform_audit(i.org_id, v_user, NULL, 'second_factor_enrolled', 'user', v_user::text, 'success',
                                   '{"source": "invitation_activation"}'::jsonb, p_ip);
    RETURN QUERY SELECT v_user, i.org_id;
END;
$$;

-- COMPLETE A PASSWORD RESET: the person sets their own new password with the one-time token. Their factor is untouched; every session of theirs ends.
CREATE FUNCTION public.auth_password_reset_complete(p_hash BYTEA, p_password_hash TEXT, p_ip INET) RETURNS TABLE (user_id UUID, org_id UUID)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE i RECORD; v_org_status TEXT; v_dead BOOLEAN; n INTEGER;
BEGIN
    IF p_hash IS NULL OR pg_catalog.octet_length(p_hash) <> 32 THEN
        RAISE EXCEPTION 'auth_password_reset_complete: invalid or expired invitation' USING ERRCODE = '28000';
    END IF;
    IF p_password_hash IS NULL THEN
        RAISE EXCEPTION 'auth_password_reset_complete: a password hash is required' USING ERRCODE = '22023';
    END IF;
    SELECT x.invitation_id, x.org_id, x.target_user_id INTO i FROM public.staff_invitations x
     WHERE x.token_hash = p_hash AND x.status = 'pending' AND x.expires_at > pg_catalog.now() AND x.purpose = 'password_reset' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'auth_password_reset_complete: invalid or expired invitation' USING ERRCODE = '28000';
    END IF;
    SELECT o.status INTO v_org_status FROM public.organisations o WHERE o.org_id = i.org_id;
    SELECT (u.disabled OR u.is_system_account) INTO v_dead FROM public.users u WHERE u.user_id = i.target_user_id AND u.org_id = i.org_id FOR UPDATE;
    IF v_org_status IS DISTINCT FROM 'active' OR v_dead IS NULL OR v_dead THEN
        RAISE EXCEPTION 'auth_password_reset_complete: invalid or expired invitation' USING ERRCODE = '28000';
    END IF;
    UPDATE public.users u SET password_hash = p_password_hash, password_changed_at = pg_catalog.now(), password_reset_required = FALSE, failed_login_attempts = 0,
           locked_until = NULL, updated_at = pg_catalog.now()
     WHERE u.user_id = i.target_user_id AND u.org_id = i.org_id;
    UPDATE public.sessions s SET terminated_at = pg_catalog.now(), terminated_by = i.target_user_id WHERE s.user_id = i.target_user_id AND s.org_id = i.org_id AND s.terminated_at IS NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    UPDATE public.staff_invitations x SET status = 'accepted', accepted_at = pg_catalog.now(), accepted_user_id = i.target_user_id WHERE x.invitation_id = i.invitation_id;
    PERFORM public._platform_audit(i.org_id, i.target_user_id, NULL, 'password_reset_completed', 'user', i.target_user_id::text, 'success',
                                   pg_catalog.jsonb_build_object('invitation_id', i.invitation_id, 'sessions_terminated', n), p_ip);
    RETURN QUERY SELECT i.target_user_id, i.org_id;
END;
$$;

-- ── 10. EXECUTE: revoked from PUBLIC, granted per role exactly ───────────────────────────────────────────────────────────────────

REVOKE ALL ON FUNCTION public.organisations_maintain()                    FROM PUBLIC;
REVOKE ALL ON FUNCTION public.sessions_require_active_organisation()      FROM PUBLIC;
REVOKE ALL ON FUNCTION public.role_assignments_no_self_approver()         FROM PUBLIC;
REVOKE ALL ON FUNCTION public._operator_bind(UUID, UUID)                  FROM PUBLIC;
REVOKE ALL ON FUNCTION public._platform_operator()                        FROM PUBLIC;
REVOKE ALL ON FUNCTION public._platform_operator_admin()                  FROM PUBLIC;
REVOKE ALL ON FUNCTION public._platform_audit(UUID, UUID, TEXT, TEXT, TEXT, TEXT, TEXT, JSONB, INET) FROM PUBLIC;
REVOKE ALL ON FUNCTION public._invitation_expire_stale(UUID, TEXT)        FROM PUBLIC;
REVOKE ALL ON FUNCTION public._organisation_apply_patch(UUID, JSONB, TEXT[], TEXT, UUID, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.purge_operator_binding()                    FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_operator_is_bound()                FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_bind_session(BYTEA)                FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_session_touch(BYTEA)               FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_session_end(BYTEA)                 FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_mint_session(UUID, BYTEA, INTERVAL, INTEGER, INET, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_audit_login_failure(UUID, TEXT, INET) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_bootstrap_create_operator(TEXT, TEXT, TEXT, TIMESTAMPTZ, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_operator_activate(UUID, TEXT, TEXT, BIGINT, TEXT[], INET) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_operator_change_password(TEXT, UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_operator_propose(TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_operator_approve(UUID)             FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_operator_issue_activation(UUID, TEXT, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_operator_set_disabled(UUID, BOOLEAN, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_operator_recovery_request(UUID, TEXT, TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_operator_recovery_approve(UUID, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_register_organisation(TEXT, TEXT, JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_update_organisation(UUID, JSONB, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_organisation_request_reactivation(UUID, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_set_organisation_status(UUID, TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_invite_initial_administrator(UUID, TEXT, BYTEA, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_revoke_invitation(UUID)            FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_rotate_invitation(UUID, BYTEA, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tenant_invitation_create(TEXT, BYTEA, TEXT[], TEXT, INTERVAL) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tenant_invitation_revoke(UUID)              FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tenant_invitation_rotate(UUID, BYTEA, INTERVAL) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tenant_password_reset_invite(UUID, BYTEA, INTERVAL) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.tenant_organisation_update_profile(JSONB)   FROM PUBLIC;
REVOKE ALL ON FUNCTION public.auth_invitation_lookup(BYTEA)               FROM PUBLIC;
REVOKE ALL ON FUNCTION public.auth_invitation_activate(BYTEA, TEXT, TEXT, BIGINT, TEXT[], TEXT, INET) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.auth_password_reset_complete(BYTEA, TEXT, INET) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.platform_operator_is_bound()                TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_bind_session(BYTEA)                TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_session_touch(BYTEA)               TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_session_end(BYTEA)                 TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_mint_session(UUID, BYTEA, INTERVAL, INTEGER, INET, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_audit_login_failure(UUID, TEXT, INET) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_bootstrap_create_operator(TEXT, TEXT, TEXT, TIMESTAMPTZ, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_operator_activate(UUID, TEXT, TEXT, BIGINT, TEXT[], INET) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_operator_change_password(TEXT, UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_operator_propose(TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_operator_approve(UUID)             TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_operator_issue_activation(UUID, TEXT, TIMESTAMPTZ) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_operator_set_disabled(UUID, BOOLEAN, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_operator_recovery_request(UUID, TEXT, TEXT, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_operator_recovery_approve(UUID, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_register_organisation(TEXT, TEXT, JSONB) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_update_organisation(UUID, JSONB, TIMESTAMPTZ) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_organisation_request_reactivation(UUID, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_set_organisation_status(UUID, TEXT, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_invite_initial_administrator(UUID, TEXT, BYTEA, TIMESTAMPTZ) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_revoke_invitation(UUID)            TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_rotate_invitation(UUID, BYTEA, TIMESTAMPTZ) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.tenant_invitation_create(TEXT, BYTEA, TEXT[], TEXT, INTERVAL) TO clinical_web;
GRANT EXECUTE ON FUNCTION public.tenant_invitation_revoke(UUID)              TO clinical_web;
GRANT EXECUTE ON FUNCTION public.tenant_invitation_rotate(UUID, BYTEA, INTERVAL) TO clinical_web;
GRANT EXECUTE ON FUNCTION public.tenant_password_reset_invite(UUID, BYTEA, INTERVAL) TO clinical_web;
GRANT EXECUTE ON FUNCTION public.tenant_organisation_update_profile(JSONB)   TO clinical_web;
GRANT EXECUTE ON FUNCTION public.auth_invitation_lookup(BYTEA)               TO clinical_auth;
GRANT EXECUTE ON FUNCTION public.auth_invitation_activate(BYTEA, TEXT, TEXT, BIGINT, TEXT[], TEXT, INET) TO clinical_auth;
GRANT EXECUTE ON FUNCTION public.auth_password_reset_complete(BYTEA, TEXT, INET) TO clinical_auth;

-- ── 11. TABLE PRIVILEGES AND ROW-LEVEL SECURITY ────────────────────────────────────────────────────────────────────────────────

-- organisations: the request and background roles lose the table-wide INSERT/UPDATE they inherited from clinical_app (0022) and keep SELECT on the columns
-- that are not operator-only; clinical_web keeps UPDATE (disabled) -- the one write the application makes. The authenticator also reads `status`.
REVOKE ALL ON organisations FROM clinical_web, clinical_worker;
GRANT SELECT (org_id, name, created_at, disabled, org_code, status, address_line1, address_line2, city, region, postal_code, country, phone, general_email,
              authorised_contact_name, authorised_contact_email, authorised_contact_phone, external_reference, registration_channel, updated_at,
              updated_by_kind, updated_by, status_changed_at)
    ON organisations TO clinical_web, clinical_worker;
GRANT UPDATE (disabled) ON organisations TO clinical_web;
GRANT SELECT (status) ON organisations TO clinical_auth;

-- clinical_platform: every organisations column (none is a secret), the audit rows operators wrote, the initial-administrator invitations without the token
-- hash, and the operator tables as the platform service needs them (it verifies operator credentials: the accepted single-role residual)
GRANT SELECT (org_id, name, created_at, disabled, org_code, status, address_line1, address_line2, city, region, postal_code, country, phone, general_email,
              authorised_contact_name, authorised_contact_email, authorised_contact_phone, external_reference, deployment_label, deployment_notes,
              registration_channel, created_by_operator, updated_at, updated_by_kind, updated_by, status_changed_at, status_changed_by_operator, status_reason,
              reactivation_requested_by, reactivation_requested_at, reactivation_reason)
    ON organisations TO clinical_platform;
GRANT SELECT (log_id, org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address) ON audit_log TO clinical_platform;
GRANT SELECT (invitation_id, org_id, email, email_key, purpose, proposed_roles, status, created_at, created_by_operator, expires_at, last_sent_at, resend_count,
              accepted_at, accepted_user_id, revoked_at, revoked_by_operator)
    ON staff_invitations TO clinical_platform;
GRANT SELECT ON platform_operators TO clinical_platform;
GRANT UPDATE (failed_login_attempts, locked_until, auth_verified_at, totp_last_used_step, updated_at) ON platform_operators TO clinical_platform;
GRANT SELECT (code_id, operator_id, code_hash, created_at, used_at) ON platform_operator_backup_codes TO clinical_platform;
GRANT UPDATE (used_at) ON platform_operator_backup_codes TO clinical_platform;

-- staff_invitations: the request role reads it without the token hash; nobody writes it except the definer functions
GRANT SELECT (invitation_id, org_id, email, email_key, purpose, target_user_id, proposed_roles, approver_basis, status, created_at, created_by_user,
              created_by_operator, expires_at, last_sent_at, resend_count, accepted_at, accepted_user_id, revoked_at, revoked_by_user, revoked_by_operator)
    ON staff_invitations TO clinical_web;

ALTER TABLE staff_invitations ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON staff_invitations FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON staff_invitations FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON staff_invitations FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
-- WP1b: the platform role's READ reach is tied to the operator binding exactly like its mutations. The three policies below hold only inside a transaction
-- bound to an active operator (`platform_operator_is_bound()`); an unbound SELECT as clinical_platform returns zero rows. `(SELECT ...)` makes it one
-- evaluation per statement, the shape of the tenant policies.
CREATE POLICY platform_initial_administrator ON staff_invitations FOR SELECT TO clinical_platform
    USING (purpose = 'initial_administrator' AND (SELECT public.platform_operator_is_bound()));

-- the platform's read reach on two EXISTING organisation-scoped tables, as row policies (RLS stays deny-by-default for every other table)
CREATE POLICY platform_read ON organisations FOR SELECT TO clinical_platform USING ((SELECT public.platform_operator_is_bound()));
CREATE POLICY platform_read ON audit_log FOR SELECT TO clinical_platform
    USING (actor_role IN ('PlatformOperator', 'PlatformBootstrap') AND (SELECT public.platform_operator_is_bound()));

ALTER TABLE platform_operators             ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform_operator_backup_codes ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform_sessions              ENABLE ROW LEVEL SECURITY;
-- The operator tables keep `true` ON PURPOSE (WP1b, decided and documented): the platform service verifies credentials itself, so login, activation and the
-- failure counters read and update `platform_operators` / `platform_operator_backup_codes` BEFORE any session exists, i.e. before anything can be bound.
-- Tying these two to the binding would make login impossible; moving the whole credential check into definer functions would not remove the exposure
-- (the process holds the second-factor key and verifies the hash itself). The reach is column-limited by GRANT (UPDATE of five counters / `used_at` only).
CREATE POLICY platform_all ON platform_operators             FOR ALL TO clinical_platform USING (true) WITH CHECK (true);
CREATE POLICY platform_all ON platform_operator_backup_codes FOR ALL TO clinical_platform USING (true) WITH CHECK (true);
-- platform_sessions: no policy and no privilege for any role; only the definer functions read and write it

-- readiness: the platform service reads the applied history for its own /readyz (0023 section 5 grants the same to the other roles; schema.sql
-- creates the table after this block on a fresh install and grants the same there)
DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        GRANT SELECT ON public.schema_migrations TO clinical_platform;
    END IF;
END
$$;

-- ── from 0025_platform_credential_verifier_and_onboarding_audit.sql ──
-- clinical/migrations/0025_platform_credential_verifier_and_onboarding_audit.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- ONE COORDINATED MIGRATION FOR TWO FOUNDER DECISIONS OF 2026-12-02. ADDITIVE ON THE FROZEN 0024 (it edits no earlier migration and no earlier rollback).
-- GEPER prepares, tests and signs this package; the HOSPITAL DBA executes it and its rollback after hospital approval and ONLY AFTER 0024 HAS BEEN
-- INDEPENDENTLY ASSESSED. NOTHING HERE IS APPROVED OR ASSESSED, and no database but scratch ones has run it. Part A and part B are independent of each other
-- (neither reads what the other writes); they ship together because the founder decided one migration, and they are separated below so each is traceable.
--
--   PART A: ONB-51  the platform may read EXACTLY ONE hospital-side event, `invitation_accepted` of an INITIAL-ADMINISTRATOR invitation, through a
--                   data-minimised function (no user_id, no ip_address); the audit_log row policy is unchanged.
--   PART B: ONB-41  Option B. The platform service no longer reads or writes credential material. Password, backup-code and activation-code
--                   verification, the failed-attempt counters and the single-use marks move into SECURITY DEFINER functions; `clinical_platform` loses
--                   SELECT on `password_hash`, `totp_secret`, `activation_code_hash` and on the backup-code table, and UPDATE on the counters.
--
-- WHAT PART B DOES NOT DO (stated so it is not read as a box ticked): the authenticator (TOTP) secret is encrypted by a key the APPLICATION holds, so the
-- database cannot verify an authenticator code. The function that verifies the password therefore releases the ENCRYPTED secret, and only when the password
-- verified, the operator is active and the account is not locked. A stolen `clinical_platform` connection can no longer dump the hashes or the encrypted
-- secrets; it can still ask the database to check guesses (counted toward the lockout, exactly as the service's own guesses are). The plaintext password is
-- now a bind parameter of a statement the DATABASE executes: it must never be logged (`log_min_duration_statement`, `log_statement`, `pg_stat_statements`
-- with parameters, `auto_explain`); the hospital DBA checks that before go-live (docs/review/REMAINING_GAPS_EXECUTION_PLAN.md).
--
-- DATA PRESERVATION: no row of any table is rewritten except that ONE generated column (`activation_code_set`) is added to `platform_operators`. Every
-- existing bcrypt hash keeps verifying: `$2a$`, `$2y$` and `$2b$` (what the Python bcrypt library writes: pgcrypto's `crypt` reads `$2b$` as `$2a$`, a
-- prefix rewrite that does not change the result for a password of at most 72 bytes) and the AUTH-14 long-password form `$gs256$` (bcrypt of
-- base64(HMAC-SHA256 under the public domain key `geper.password.prehash.v1`), reproduced exactly with pgcrypto's `hmac`).
-- LOCK-OUT PREVENTION: 0025 is ONE transaction (the runner's); every grant it removes is replaced in the same transaction by the function that serves the
-- same read; the MIGRATION-ASSERT lines below fail the migration (and roll it back) if a replacement is missing or a privilege survived. The break-glass
-- CLI (`clinical/platform_bootstrap.py`) runs as the database OWNER and is untouched by these revokes (checked by test).
-- ROLLBACK: clinical/migrations_rollback/0025_platform_credential_verifier_and_onboarding_audit.rollback.sql restores the 0024 grants and policy.
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


-- ══ PART A — ONB-51 (DATA-MINIMISED: a function, NOT a wider row policy) ═══════════════════════════════════════════════════════════════════════════
-- The hospital-side `invitation_accepted` row (written by `auth_invitation_activate`, actor_role NULL, in the hospital's organisation) was invisible to the
-- operator who issued the invitation. A row policy cannot restrict COLUMNS, and `audit_log` is column-granted table-wide, so widening `platform_read` would
-- have exposed the row's `user_id` and `ip_address` (the new administrator's identifiers) as well. The workflow ("did the hospital's first administrator accept?")
-- needs neither, so the `platform_read` policy is LEFT EXACTLY AS 0024 MADE IT and the one event is served by a definer function that returns ONLY
-- (log_id, org_id, timestamp, invitation_id, outcome): `log_id` lets the hospital's own DBA / auditor find the full row. Rows qualify only when
-- action = 'invitation_accepted', resource_type = 'staff_invitation', actor_role IS NULL and resource_id names a staff_invitations row of the SAME
-- organisation whose purpose is 'initial_administrator'. Outside a transaction bound to an active operator it returns NO rows. EXECUTE: clinical_platform.
CREATE FUNCTION public.platform_initial_admin_acceptances(p_org_id UUID DEFAULT NULL, p_before_log_id BIGINT DEFAULT NULL, p_limit INTEGER DEFAULT 100)
RETURNS TABLE (log_id BIGINT, org_id UUID, "timestamp" TIMESTAMPTZ, invitation_id UUID, outcome TEXT)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT a.log_id, a.org_id, a."timestamp", i.invitation_id, a.outcome
      FROM public.audit_log a
      JOIN public.staff_invitations i ON i.invitation_id::text = a.resource_id AND i.org_id = a.org_id AND i.purpose = 'initial_administrator'
     WHERE public.platform_operator_is_bound()
       AND a.actor_role IS NULL AND a.action = 'invitation_accepted' AND a.resource_type = 'staff_invitation'
       AND (p_org_id IS NULL OR a.org_id = p_org_id)
       AND (p_before_log_id IS NULL OR a.log_id < p_before_log_id)
     ORDER BY a.log_id DESC
     LIMIT CASE WHEN COALESCE(p_limit, 100) < 1 THEN 1 WHEN p_limit > 500 THEN 500 ELSE COALESCE(p_limit, 100) END
$$;
REVOKE ALL ON FUNCTION public.platform_initial_admin_acceptances(UUID, BIGINT, INTEGER) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.platform_initial_admin_acceptances(UUID, BIGINT, INTEGER) TO clinical_platform;

-- ══ PART B — ONB-41 (Option B) ════════════════════════════════════════════════════════════════════════════════════════════════════════════
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- the one non-secret fact the service still needs about the activation code: whether one is set (the column itself stops being readable)
ALTER TABLE platform_operators ADD COLUMN activation_code_set BOOLEAN GENERATED ALWAYS AS (activation_code_hash IS NOT NULL) STORED;

-- the bcrypt comparison, once, for every credential kind. NOT granted to anyone: only the functions below call it. It never raises (a malformed stored
-- value is "no match") and a candidate longer than 72 bytes against a plain bcrypt hash is refused after the same amount of work (no silent truncation).
CREATE FUNCTION public._platform_bcrypt_matches(p_plain TEXT, p_stored TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_tail TEXT; v_cand TEXT; v_out TEXT;
BEGIN
    IF p_plain IS NULL OR p_stored IS NULL OR p_stored = '' THEN RETURN FALSE; END IF;
    IF pg_catalog.left(p_stored, 7) = '$gs256$' THEN
        v_tail := pg_catalog.substr(p_stored, 8);
        v_cand := pg_catalog.encode(public.hmac(pg_catalog.convert_to(p_plain, 'UTF8'), 'geper.password.prehash.v1'::bytea, 'sha256'), 'base64');
    ELSE
        v_tail := p_stored;
        v_cand := p_plain;
        IF pg_catalog.octet_length(pg_catalog.convert_to(p_plain, 'UTF8')) > 72 THEN
            PERFORM public.crypt('x', CASE WHEN pg_catalog.left(v_tail, 4) IN ('$2b$', '$2y$') THEN '$2a$' || pg_catalog.substr(v_tail, 5) ELSE v_tail END);  -- the same work as a real check; the answer is no
            RETURN FALSE;
        END IF;
    END IF;
    -- pgcrypto reads $2a$; the Python library writes $2b$ and some tools $2y$: the algorithm is the same for a password of at most 72 bytes, so the prefix
    -- is normalised on BOTH sides of the comparison (pgcrypto may rewrite it on output)
    IF pg_catalog.left(v_tail, 4) IN ('$2b$', '$2y$') THEN v_tail := '$2a$' || pg_catalog.substr(v_tail, 5); END IF;
    v_out := public.crypt(v_cand, v_tail);
    IF pg_catalog.left(v_out, 4) IN ('$2b$', '$2y$') THEN v_out := '$2a$' || pg_catalog.substr(v_out, 5); END IF;
    RETURN v_out = v_tail;
EXCEPTION WHEN OTHERS THEN
    RETURN FALSE;
END;
$$;

-- the work an unknown address (or a locked / password-less operator, or an operator with no backup code left) must still cost: ONE bcrypt operation at the cost
-- the most recently set operator password has (what the service's hasher currently produces; 12 when there is none), so the answer's time does not say which case it was.
-- The result is discarded. It never touches a credential: the candidate is hashed with a fresh salt.
CREATE FUNCTION public._platform_equalise(p_plain TEXT) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_cost INTEGER;
BEGIN
    SELECT pg_catalog.substring(x.password_hash, '^\$2[abxy]\$([0-9][0-9])\$')::integer INTO v_cost
      FROM public.platform_operators x WHERE x.password_hash LIKE '$2%' ORDER BY x.password_changed_at DESC NULLS LAST, x.updated_at DESC LIMIT 1;
    PERFORM public.crypt(COALESCE(p_plain, ''), public.gen_salt('bf', COALESCE(v_cost, 12)));
EXCEPTION WHEN OTHERS THEN
    PERFORM public.crypt(COALESCE(p_plain, ''), public.gen_salt('bf', 12));
END;
$$;

-- LOGIN, PART 1: the password. Returns facts, never a hash. The encrypted authenticator secret is released ONLY when the password verified, the operator is
-- active and the account is not locked at `p_now` (the service's clock, as for the lockout it computes). Exactly one bcrypt comparison on every path.
CREATE FUNCTION public.platform_cred_password_check(p_email TEXT, p_password TEXT, p_now TIMESTAMPTZ)
RETURNS TABLE (operator_id UUID, status TEXT, locked_until TIMESTAMPTZ, has_password BOOLEAN, password_ok BOOLEAN, second_factor_enrolled BOOLEAN, totp_secret TEXT)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE o RECORD; v_ok BOOLEAN; v_locked BOOLEAN;
BEGIN
    SELECT x.operator_id, x.status, x.locked_until, x.password_hash, x.totp_secret INTO o FROM public.platform_operators x WHERE x.email = p_email;
    IF NOT FOUND THEN
        PERFORM public._platform_equalise(p_password);
        RETURN;
    END IF;
    v_locked := o.locked_until IS NOT NULL AND o.locked_until > p_now;
    IF v_locked OR o.password_hash IS NULL OR o.password_hash = '' THEN
        PERFORM public._platform_equalise(p_password);   -- one comparison, whatever the reason
        v_ok := FALSE;
    ELSE
        v_ok := public._platform_bcrypt_matches(p_password, o.password_hash);
    END IF;
    RETURN QUERY SELECT o.operator_id, o.status, o.locked_until, (o.password_hash IS NOT NULL AND o.password_hash <> ''), v_ok, (o.totp_secret IS NOT NULL),
        CASE WHEN v_ok AND o.status = 'active' AND NOT v_locked THEN o.totp_secret ELSE NULL END;
END;
$$;

-- ACTIVATION: verifies the activation code of the operator named by the address. `eligible` is the service's rule (not locked, activatable status, a code
-- set and not expired); `code_ok` is true only when eligible AND the code matches; `fingerprint` (SHA-256 of the stored hash, the value the sealed
-- enrolment ticket binds to) is released only when code_ok. One bcrypt comparison on every path.
CREATE FUNCTION public.platform_cred_activation_check(p_email TEXT, p_code TEXT, p_now TIMESTAMPTZ)
RETURNS TABLE (operator_id UUID, email TEXT, eligible BOOLEAN, code_ok BOOLEAN, fingerprint TEXT)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE o RECORD; v_eligible BOOLEAN; v_ok BOOLEAN := FALSE;
BEGIN
    SELECT x.operator_id, x.email, x.status, x.locked_until, x.bootstrap_origin, x.approved_by, x.totp_secret, x.activation_code_hash, x.activation_code_expires_at
      INTO o FROM public.platform_operators x WHERE x.email = p_email;
    IF NOT FOUND THEN
        PERFORM public._platform_equalise(p_code);
        RETURN;
    END IF;
    v_eligible := NOT (o.locked_until IS NOT NULL AND o.locked_until > p_now)
        AND ((o.status = 'pending_activation' AND (o.bootstrap_origin OR o.approved_by IS NOT NULL)) OR (o.status = 'active' AND o.totp_secret IS NULL))
        AND o.activation_code_hash IS NOT NULL AND o.activation_code_expires_at IS NOT NULL AND o.activation_code_expires_at > p_now;
    IF v_eligible THEN
        v_ok := public._platform_bcrypt_matches(p_code, o.activation_code_hash);
    ELSE
        PERFORM public._platform_equalise(p_code);
    END IF;
    RETURN QUERY SELECT o.operator_id, o.email, v_eligible, v_ok,
        CASE WHEN v_ok THEN pg_catalog.encode(public.digest(pg_catalog.convert_to(o.activation_code_hash, 'UTF8'), 'sha256'), 'hex') ELSE NULL END;
END;
$$;

-- CHANGE PASSWORD: is this the bound operator's current password? (no hash leaves; the caller counts a miss with platform_cred_bump_failure)
CREATE FUNCTION public.platform_cred_current_password_ok(p_password TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_op UUID; v_hash TEXT;
BEGIN
    SELECT b.operator_id INTO v_op FROM public._platform_operator() b;
    SELECT x.password_hash INTO v_hash FROM public.platform_operators x WHERE x.operator_id = v_op;
    IF v_hash IS NULL OR v_hash = '' THEN
        PERFORM public._platform_equalise(p_password);
        RETURN FALSE;
    END IF;
    RETURN public._platform_bcrypt_matches(p_password, v_hash);
END;
$$;

-- STEP-UP: the encrypted authenticator secret of the BOUND operator, released only while active, enrolled and not locked
CREATE FUNCTION public.platform_cred_step_up_secret(p_now TIMESTAMPTZ) RETURNS TEXT
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_op UUID; o RECORD;
BEGIN
    SELECT b.operator_id INTO v_op FROM public._platform_operator() b;
    SELECT x.totp_secret, x.locked_until INTO o FROM public.platform_operators x WHERE x.operator_id = v_op AND x.status = 'active';
    IF NOT FOUND OR o.totp_secret IS NULL OR (o.locked_until IS NOT NULL AND o.locked_until > p_now) THEN RETURN NULL; END IF;
    RETURN o.totp_secret;
END;
$$;

-- the failed-attempt counter and the lockout (same arithmetic the service used: lock at `p_max` consecutive failures until `p_lock_until`)
CREATE FUNCTION public.platform_cred_bump_failure(p_operator UUID, p_max INTEGER, p_lock_until TIMESTAMPTZ) RETURNS VOID
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    UPDATE public.platform_operators SET failed_login_attempts = failed_login_attempts + 1,
        locked_until = CASE WHEN failed_login_attempts + 1 >= p_max THEN p_lock_until ELSE locked_until END, updated_at = pg_catalog.now()
     WHERE operator_id = p_operator
$$;

-- the single-use rule for an authenticator step (RFC 6238 5.2): accepted only if newer than the last accepted FOR THIS OPERATOR
CREATE FUNCTION public.platform_cred_spend_totp_step(p_operator UUID, p_step BIGINT) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE n INTEGER;
BEGIN
    UPDATE public.platform_operators SET totp_last_used_step = p_step, updated_at = pg_catalog.now()
     WHERE operator_id = p_operator AND (totp_last_used_step IS NULL OR totp_last_used_step < p_step);
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n = 1;
END;
$$;

-- a backup code: every unused code of the operator is compared (the same work whichever matches), the first match is consumed
CREATE FUNCTION public.platform_cred_consume_backup_code(p_operator UUID, p_code TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE r RECORD; v_match UUID; v_seen BOOLEAN := FALSE; n INTEGER;
BEGIN
    FOR r IN SELECT c.code_id, c.code_hash FROM public.platform_operator_backup_codes c WHERE c.operator_id = p_operator AND c.used_at IS NULL ORDER BY c.created_at LOOP
        v_seen := TRUE;
        IF public._platform_bcrypt_matches(p_code, r.code_hash) AND v_match IS NULL THEN v_match := r.code_id; END IF;
    END LOOP;
    IF NOT v_seen THEN PERFORM public._platform_equalise(p_code); END IF;
    IF v_match IS NULL THEN RETURN FALSE; END IF;
    UPDATE public.platform_operator_backup_codes SET used_at = pg_catalog.now() WHERE code_id = v_match AND used_at IS NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n = 1;
END;
$$;

-- the single-use "just authenticated" mark that `platform_mint_session` and `platform_operator_activate` demand
CREATE FUNCTION public.platform_cred_mark_verified(p_operator UUID) RETURNS VOID
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$ UPDATE public.platform_operators SET auth_verified_at = pg_catalog.now(), updated_at = pg_catalog.now() WHERE operator_id = p_operator $$;

REVOKE ALL ON FUNCTION public._platform_bcrypt_matches(TEXT, TEXT)                      FROM PUBLIC;
REVOKE ALL ON FUNCTION public._platform_equalise(TEXT)                                  FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_cred_password_check(TEXT, TEXT, TIMESTAMPTZ)     FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_cred_activation_check(TEXT, TEXT, TIMESTAMPTZ)   FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_cred_current_password_ok(TEXT)                   FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_cred_step_up_secret(TIMESTAMPTZ)                 FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_cred_bump_failure(UUID, INTEGER, TIMESTAMPTZ)    FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_cred_spend_totp_step(UUID, BIGINT)               FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_cred_consume_backup_code(UUID, TEXT)             FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_cred_mark_verified(UUID)                         FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.platform_cred_password_check(TEXT, TEXT, TIMESTAMPTZ)   TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_cred_activation_check(TEXT, TEXT, TIMESTAMPTZ) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_cred_current_password_ok(TEXT)                 TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_cred_step_up_secret(TIMESTAMPTZ)               TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_cred_bump_failure(UUID, INTEGER, TIMESTAMPTZ)  TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_cred_spend_totp_step(UUID, BIGINT)             TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_cred_consume_backup_code(UUID, TEXT)           TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_cred_mark_verified(UUID)                       TO clinical_platform;

-- THE REVOKES, last, after every replacement exists. The table-wide SELECT becomes a column list without the three secrets; the backup-code table and
-- the five counter columns are no longer reachable at all. Row policies `platform_all` stay (they only ever applied to the privileges that remain).
REVOKE SELECT ON platform_operators FROM clinical_platform;
DO $$
DECLARE v_cols TEXT;
BEGIN
    SELECT pg_catalog.string_agg(pg_catalog.quote_ident(a.attname), ', ' ORDER BY a.attnum) INTO v_cols
      FROM pg_catalog.pg_attribute a
     WHERE a.attrelid = 'public.platform_operators'::regclass AND a.attnum > 0 AND NOT a.attisdropped
       AND a.attname NOT IN ('password_hash', 'totp_secret', 'activation_code_hash');
    EXECUTE pg_catalog.format('GRANT SELECT (%s) ON public.platform_operators TO clinical_platform', v_cols);
END
$$;
REVOKE UPDATE (failed_login_attempts, locked_until, auth_verified_at, totp_last_used_step, updated_at) ON platform_operators FROM clinical_platform;
REVOKE SELECT (code_id, operator_id, code_hash, created_at, used_at) ON platform_operator_backup_codes FROM clinical_platform;
REVOKE UPDATE (used_at) ON platform_operator_backup_codes FROM clinical_platform;

-- ── from 0026_genomic_result_documents.sql ──
-- clinical/migrations/0026_genomic_result_documents.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- STORAGE FOR ANALYSIS-LAYER RESULT DOCUMENTS (`geper-genomic-result/1`): one immutable row per sequencing run and analysis layer
-- (small_variant, copy_number_variant, structural_variant, mitochondrial, repeat_expansion, rna, methylation). A re-analysis of the
-- same run and layer inserts a NEW row that SUPERSEDES the previous one; nothing is ever updated or deleted.
--
-- ADDITIVE. One new table, one trigger function and its two triggers, grants and row-level security. No existing table, column,
-- constraint, row, policy or grant is altered. GEPER prepares and tests this package; nothing here is approved or assessed, and no
-- database but scratch ones has run it. Design and threat notes: docs/engines/CLINICAL_GENOMIC_RESULT_STORAGE.md.
--
-- WHAT THE DATABASE ENFORCES
--   * TENANT ISOLATION exactly as every other organisation-scoped table since 0022/0024 (hand-written, as 0024 did for
--     `staff_invitations`, because 0022's loop only covered the tables that existed then): RLS enabled, `tenant_bound` for
--     clinical_web / clinical_worker, `tenant_bound_retention` for clinical_retention, `auth_all` for clinical_auth.
--   * LEAST PRIVILEGE: clinical_worker (the pipeline worker's System principal) may SELECT and INSERT (column-limited); clinical_web
--     may SELECT; nobody may UPDATE or DELETE; clinical_app, clinical_auth, clinical_retention and clinical_platform hold nothing.
--   * IMMUTABILITY: a BEFORE UPDATE / BEFORE DELETE trigger refuses every change, whatever the privilege (defence in depth beside the
--     grants; the table owner and a superuser can disable triggers and are outside every rule here, as for call_sets).
--   * THE ENVELOPE: the JSONB document is an object whose schema_version, analysis_type, sample_id, run_id, section_state,
--     validation_status.validation_state, digest_sha256 and `performed` agree with the row's columns; its text is bounded (32 MiB).
--   * ONE LIVE ROW PER (organisation, run, layer): a linear supersede chain. The first row of a (run, layer) has no predecessor and
--     is unique; every later row names the row it supersedes, of the SAME run and layer (composite foreign key), and a row can be
--     superseded at most once. The live row is the one nothing supersedes.
--
-- WHAT IT DOES NOT ENFORCE (the data layer does: clinical/data_access.py::record_genomic_result_documents): the digest itself
-- (recomputed from the canonical JSON by clinical/genomic_results.py before the insert and again on every read), the binding of the
-- document's pipeline sample identifier to the run's VCF sample, and the System-role gate.
--
-- NOT SETTLED HERE (policy, not mechanism): retention / erasure of these documents (they are not tombstoned or redacted by the
-- retention principal yet) and any patient exposure (there is none: no portal route reads this table).
--
-- ROLLBACK: clinical/migrations_rollback/0026_genomic_result_documents.rollback.sql (drops the table, its rows included).
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: to_regclass('public.genomic_result_documents') IS NOT NULL
-- MIGRATION-ASSERT: (SELECT relrowsecurity FROM pg_class WHERE oid = to_regclass('public.genomic_result_documents'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'genomic_result_documents') = 3 AND (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'genomic_result_documents' AND ((policyname = 'tenant_bound' AND roles = '{clinical_web,clinical_worker}') OR (policyname = 'tenant_bound_retention' AND roles = '{clinical_retention}')) AND cmd = 'ALL' AND qual LIKE '%bound_tenant()%' AND with_check LIKE '%bound_tenant()%') = 2 AND EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 'genomic_result_documents' AND policyname = 'auth_all' AND roles = '{clinical_auth}')
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'public.genomic_result_documents', 'SELECT') AND has_table_privilege('clinical_worker', 'public.genomic_result_documents', 'SELECT') AND has_column_privilege('clinical_worker', 'public.genomic_result_documents', 'document', 'INSERT')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_web', 'public.genomic_result_documents', 'INSERT') AND NOT has_any_column_privilege('clinical_web', 'public.genomic_result_documents', 'UPDATE') AND NOT has_any_column_privilege('clinical_worker', 'public.genomic_result_documents', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'public.genomic_result_documents', 'DELETE') AND NOT has_table_privilege('clinical_worker', 'public.genomic_result_documents', 'DELETE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_app', 'public.genomic_result_documents', 'SELECT') AND NOT has_any_column_privilege('clinical_app', 'public.genomic_result_documents', 'INSERT') AND NOT has_any_column_privilege('clinical_auth', 'public.genomic_result_documents', 'SELECT') AND NOT has_any_column_privilege('clinical_retention', 'public.genomic_result_documents', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'public.genomic_result_documents', 'SELECT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_trigger t WHERE t.tgrelid = to_regclass('public.genomic_result_documents') AND NOT t.tgisinternal AND t.tgenabled = 'O' AND t.tgfoid = to_regprocedure('public.genomic_result_documents_immutable()')) = 2
-- MIGRATION-ASSERT: (SELECT p.proconfig::text LIKE '%search_path=pg_catalog, public, pg_temp%' AND NOT p.prosecdef FROM pg_proc p WHERE p.oid = to_regprocedure('public.genomic_result_documents_immutable()'))

-- ─── preflight: refuse, and change nothing, if what this file builds on is not there ─────────────────────────────────────────────────
DO $$
DECLARE
    missing TEXT;
BEGIN
    SELECT string_agg(r, ', ') INTO missing
      FROM unnest(ARRAY['clinical_web', 'clinical_worker', 'clinical_auth', 'clinical_retention']) AS r
     WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r);
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0026 refused: role(s) % do not exist (migrations 0022/0023 first); nothing was changed', missing;
    END IF;
    IF to_regprocedure('public.bound_tenant()') IS NULL THEN
        RAISE EXCEPTION 'migration 0026 refused: public.bound_tenant() does not exist (migration 0022 first); nothing was changed';
    END IF;
    SELECT string_agg(t, ', ') INTO missing
      FROM unnest(ARRAY['public.sequencing_runs', 'public.users']) AS t
     WHERE to_regclass(t) IS NULL;
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0026 refused: parent table(s) % do not exist; nothing was changed', missing;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = to_regclass('public.sequencing_runs') AND i.indisunique
                    AND (SELECT array_agg(a.attname::text ORDER BY k.ord) FROM unnest(i.indkey) WITH ORDINALITY k(attnum, ord)
                           JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum) = ARRAY['org_id', 'id']) THEN
        RAISE EXCEPTION 'migration 0026 refused: sequencing_runs has no unique (org_id, id); nothing was changed';
    END IF;
    IF to_regclass('public.genomic_result_documents') IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0026 refused: a relation named genomic_result_documents already exists outside the migration mechanism; nothing was changed';
    END IF;
END
$$;

-- ─── genomic_result_documents: immutable, tenant-scoped, one live row per (organisation, run, layer) ─────────────────────────────────
CREATE TABLE public.genomic_result_documents (
    org_id              UUID        NOT NULL,
    id                  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sequencing_run_id   UUID        NOT NULL,
    analysis_type       TEXT        NOT NULL CHECK (analysis_type IN (
        'small_variant', 'copy_number_variant', 'structural_variant', 'mitochondrial', 'repeat_expansion', 'rna', 'methylation', 'roh', 'aneuploidy')),
    schema_version      TEXT        NOT NULL CHECK (schema_version = 'geper-genomic-result/1'),
    -- the pipeline's OPAQUE identifiers, as the document carries them (no patient identity); bound to the clinical run by the data layer
    pipeline_sample_id  TEXT        NOT NULL CHECK (pipeline_sample_id = btrim(pipeline_sample_id) AND length(pipeline_sample_id) BETWEEN 1 AND 200),
    pipeline_run_id     TEXT        NOT NULL CHECK (pipeline_run_id = btrim(pipeline_run_id) AND length(pipeline_run_id) BETWEEN 1 AND 200),
    section_state       TEXT        NOT NULL CHECK (section_state IN ('positive', 'negative', 'uncertain', 'unavailable', 'not_tested')),
    validation_state    TEXT        NOT NULL CHECK (validation_state IN (
        'not_validated', 'technically_tested', 'analytically_validated', 'clinically_validated')),
    digest_sha256       CHAR(64)    NOT NULL CHECK (digest_sha256 ~ '^[0-9a-f]{64}$'),
    document            JSONB       NOT NULL,
    supersedes_id       UUID,
    created_at          TIMESTAMPTZ NOT NULL,
    created_by          UUID        NOT NULL,

    CONSTRAINT fk_grd_run     FOREIGN KEY (org_id, sequencing_run_id) REFERENCES public.sequencing_runs (org_id, id),
    CONSTRAINT fk_grd_creator FOREIGN KEY (org_id, created_by)        REFERENCES public.users (org_id, user_id),
    CONSTRAINT uk_grd_org_id  UNIQUE (org_id, id),
    CONSTRAINT uk_grd_lineage UNIQUE (org_id, id, sequencing_run_id, analysis_type),
    -- a successor names a row of the SAME organisation, run and layer
    CONSTRAINT fk_grd_supersedes FOREIGN KEY (org_id, supersedes_id, sequencing_run_id, analysis_type)
        REFERENCES public.genomic_result_documents (org_id, id, sequencing_run_id, analysis_type),
    CONSTRAINT grd_not_self_superseding CHECK (supersedes_id IS NULL OR supersedes_id <> id),
    CONSTRAINT grd_document_envelope CHECK (
        jsonb_typeof(document) = 'object'
        AND document->>'schema_version' = schema_version
        AND document->>'analysis_type'  = analysis_type
        AND document->>'sample_id'      = pipeline_sample_id
        AND document->>'run_id'         = pipeline_run_id
        AND document->>'section_state'  = section_state
        AND document->'validation_status'->>'validation_state' = validation_state
        AND document->>'digest_sha256'  = digest_sha256::text
        AND jsonb_typeof(document->'performed') = 'boolean'
        AND (document->>'performed')::boolean = (section_state <> 'not_tested')
        AND octet_length(document::text) <= 33554432)
);
-- linear supersede chain: one first row per (organisation, run, layer), and each row superseded at most once
CREATE UNIQUE INDEX grd_one_first_per_layer ON public.genomic_result_documents (org_id, sequencing_run_id, analysis_type) WHERE supersedes_id IS NULL;
CREATE UNIQUE INDEX grd_one_successor       ON public.genomic_result_documents (org_id, supersedes_id) WHERE supersedes_id IS NOT NULL;
CREATE INDEX        grd_run                 ON public.genomic_result_documents (org_id, sequencing_run_id);

-- ─── TRIGGER: immutability. No column of any row ever changes, and no row is ever deleted. ─────────────────────────────────────────
CREATE FUNCTION public.genomic_result_documents_immutable() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'genomic_result_documents: rows are immutable; a re-analysis inserts a new row that supersedes this one (row %)', OLD.id
        USING ERRCODE = 'P0001';
END $$;
CREATE TRIGGER trg_grd_immutable_update BEFORE UPDATE ON public.genomic_result_documents
    FOR EACH ROW EXECUTE FUNCTION public.genomic_result_documents_immutable();
CREATE TRIGGER trg_grd_immutable_delete BEFORE DELETE ON public.genomic_result_documents
    FOR EACH ROW EXECUTE FUNCTION public.genomic_result_documents_immutable();

-- ─── GRANTS: the worker inserts (column-limited) and reads; the request role reads; nobody updates or deletes ──────────────────────
REVOKE ALL ON public.genomic_result_documents FROM PUBLIC;
GRANT SELECT ON public.genomic_result_documents TO clinical_web, clinical_worker;
GRANT INSERT (org_id, id, sequencing_run_id, analysis_type, schema_version, pipeline_sample_id, pipeline_run_id, section_state, validation_state,
              digest_sha256, document, supersedes_id, created_at, created_by)
    ON public.genomic_result_documents TO clinical_worker;

-- ─── ROW-LEVEL SECURITY: the 0022 policy set, written by hand (the 0024 pattern for a table created after 0022's loop) ─────────────
ALTER TABLE public.genomic_result_documents ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON public.genomic_result_documents FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON public.genomic_result_documents FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON public.genomic_result_documents FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0027_data_principal_requests.sql ──
-- clinical/migrations/0027_data_principal_requests.sql
-- ─────────────────────────────────────────────────────────────────────
-- INDIA READINESS, DPDP gap closure (docs/india_readiness/06_DPDP_GAP_CLOSURE.md, gaps G-2, G-4, G-5).
--
-- WHAT. A tracked record of every request a Data Principal (the patient) makes about their personal data: a grievance (DPDP Act s.13),
-- a request for correction or erasure (s.12), a request to withdraw consent (s.6(4)), a nomination (s.14), access (s.11) or other.
-- Each request is due within 90 days of submission (DPDP Rules 2025, Rule 14(3), the outer limit the Rules give for grievances;
-- applied to every request kind here until Legal sets shorter ones).
--
-- WHAT IT DOES NOT DO. It does not erase, correct or withdraw anything by itself. Those acts stay with the existing, separately
-- controlled paths (withdraw_consent, the retention purge, amendments), because erasure conflicts with NABL 112A record retention and
-- needs a Legal ruling (gap G-4). This table makes the request, its clock and its outcome auditable.
--
-- SHAPE. `data_principal_requests` is the immutable submission; `data_principal_request_events` is an append-only history of status
-- changes (acknowledged, resolved, rejected). Neither table can be updated or deleted by an application role, so the history is the
-- record. The current status is derived from the latest event.
--
-- ROLES. Post-cutover request role `clinical_web` reads and inserts both tables, bound to its organisation by the tenant policy;
-- `clinical_worker` reads (for an overdue report); `clinical_retention` reads. No role may UPDATE or DELETE.
--
-- ROLLBACK: clinical/migrations_rollback/0027_data_principal_requests.rollback.sql.
--
-- MIGRATION-ASSERT: to_regclass('data_principal_requests') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('data_principal_request_events') IS NOT NULL
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'data_principal_requests', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'data_principal_requests', 'DELETE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'data_principal_request_events', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'data_principal_request_events', 'DELETE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('data_principal_requests', 'data_principal_request_events') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 2

CREATE TABLE data_principal_requests (
    org_id             UUID        NOT NULL,
    request_id         UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    patient_id         UUID        NOT NULL,
    kind               TEXT        NOT NULL CHECK (kind IN ('grievance', 'access', 'correction', 'erasure', 'consent_withdrawal', 'nomination', 'other')),
    channel            TEXT        NOT NULL CHECK (channel IN ('portal', 'staff')),
    details            TEXT        NOT NULL CHECK (btrim(details) <> '' AND char_length(details) <= 4000),
    submitted_at       TIMESTAMPTZ NOT NULL,
    submitted_by_user  UUID,
    due_by             TIMESTAMPTZ NOT NULL,

    CONSTRAINT data_principal_requests_channel_actor CHECK ((channel = 'staff') = (submitted_by_user IS NOT NULL)),
    CONSTRAINT data_principal_requests_due_within_90_days CHECK (due_by > submitted_at AND due_by <= submitted_at + INTERVAL '90 days'),
    CONSTRAINT data_principal_requests_patient_fk FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT data_principal_requests_staff_fk FOREIGN KEY (org_id, submitted_by_user) REFERENCES users (org_id, user_id),
    CONSTRAINT data_principal_requests_org_unique UNIQUE (org_id, request_id)
);
CREATE INDEX data_principal_requests_by_patient ON data_principal_requests (org_id, patient_id, submitted_at);
CREATE INDEX data_principal_requests_by_due ON data_principal_requests (org_id, due_by);

CREATE TABLE data_principal_request_events (
    org_id       UUID        NOT NULL,
    event_id     UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    request_id   UUID        NOT NULL,
    event        TEXT        NOT NULL CHECK (event IN ('acknowledged', 'resolved', 'rejected')),
    actor_id     UUID        NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL,
    note         TEXT        NOT NULL CHECK (btrim(note) <> '' AND char_length(note) <= 4000),

    CONSTRAINT data_principal_request_events_request_fk FOREIGN KEY (org_id, request_id) REFERENCES data_principal_requests (org_id, request_id),
    CONSTRAINT data_principal_request_events_actor_fk FOREIGN KEY (org_id, actor_id) REFERENCES users (org_id, user_id)
);
-- a request is closed at most once
CREATE UNIQUE INDEX data_principal_request_closed_once ON data_principal_request_events (org_id, request_id) WHERE event IN ('resolved', 'rejected');
CREATE INDEX data_principal_request_events_by_request ON data_principal_request_events (org_id, request_id, recorded_at);

REVOKE ALL ON data_principal_requests, data_principal_request_events FROM PUBLIC;
GRANT SELECT, INSERT ON data_principal_requests, data_principal_request_events TO clinical_web, clinical_worker;
GRANT SELECT ON data_principal_requests, data_principal_request_events TO clinical_retention;

ALTER TABLE data_principal_requests       ENABLE ROW LEVEL SECURITY;
ALTER TABLE data_principal_request_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON data_principal_requests FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON data_principal_request_events FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON data_principal_requests FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON data_principal_request_events FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON data_principal_requests FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON data_principal_request_events FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0028_audit_log_anchoring.sql ──
-- clinical/migrations/0028_audit_log_anchoring.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- AUDIT-LOG TAMPER EVIDENCE (QA-FINDING-003, tracked as QA-BUG-003): append-only triggers on `audit_log`, an ordered batch ledger the
-- database seals, and the two least-privilege roles that seal and verify it. The ledger is only HALF of the control: the signed
-- copies of each batch live OUTSIDE PostgreSQL (clinical/audit_anchor*.py; docs/AUDIT_LOG_EXTERNAL_ANCHOR_DESIGN.md), and that external
-- copy is the only part a PostgreSQL superuser cannot rewrite. GEPER prepares and tests this package; nothing here is approved or
-- assessed, and no database but scratch ones has run it.
--
-- WHAT THIS ADDS
--   1. BEFORE UPDATE / BEFORE DELETE (row) and BEFORE TRUNCATE (statement) triggers on `audit_log` that refuse for everyone. Until now the
--      protection was grants only, so the table owner could rewrite history without any trigger firing.
--   2. `audit_anchor_batches`: one immutable row per sealed, ordered, contiguous range of audit_log rows -- (after_log_id, last_log_id] --
--      with the row count, a digest over the range, the previous batch's digest (a hash chain) and the sealing time.
--      `audit_anchor_receipts`: one immutable row per (batch, external store) saying the signed anchor was written there.
--      `audit_anchor_events`: an immutable log of publish failures, lag and conflict alarms. All three are append-only (same triggers).
--      A batch with no receipt is, by definition, PENDING: nothing is ever "marked failed" or deleted, so no event can vanish.
--   3. Two NOLOGIN roles (the DBA grants LOGIN):
--        clinical_audit_anchor   -- the sealing service. EXECUTE on six `audit_anchor_*` functions and SELECT on the three ledger tables.
--                                   NO privilege of any kind on `audit_log` or on any patient or tenant table, and no row policy.
--        clinical_audit_verifier -- the auditor. SELECT on `audit_log` (every organisation: that is what an audit is) and on the ledger.
--                                   NOT used by the sealing service. It exists so the independent verifier needs no superuser.
--   4. Seven SECURITY DEFINER functions (`audit_anchor_*` and the row-canonical form). The sealing service never sees an audit row's
--      content: it receives counts, ids and digests.
--
-- WHAT IT DOES NOT AND CANNOT DO. A PostgreSQL superuser, the table owner, and anyone who can `ALTER TABLE ... DISABLE TRIGGER`, set
-- `session_replication_role = replica`, redefine these functions or rewrite the ledger tables can still change this database. Nothing
-- in PostgreSQL stops them. What changes is that the change is DETECTED: every sealed batch is signed with a key the database
-- administrator does not hold and written to storage the database administrator cannot rewrite, and the independent verifier compares
-- the live table with those copies. Rows written after the newest anchor, and rows altered BEFORE they were sealed, are not covered.
--
-- ORDERING GUARANTEE THE SEALER RELIES ON (and why it checks it). log_id is a BIGSERIAL, so ids are assigned in the order of nextval()
-- but become visible in the order of COMMIT. A batch must never be cut below an id that a still-open transaction holds. The sealing
-- function (a) reads the highest visible id it will seal to, then (b) checks `pg_locks` for any other backend holding a row-exclusive
-- lock on audit_log (every in-flight INSERT holds one from the start of its statement until commit) and seals NOTHING while one exists.
-- An id handed out after (b) is larger than the bound read at (a). The check needs the sequence to have CACHE 1 (a larger cache lets one
-- session hold ids below another's); the migration refuses otherwise.
--
-- ROLLBACK: clinical/migrations_rollback/0028_audit_log_anchoring.rollback.sql (drops the three tables, the functions, the triggers and
-- the two roles' privileges; the roles themselves are left in place -- they are cluster-wide). It loses the ledger, NOT the audit rows.
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: to_regclass('public.audit_anchor_batches') IS NOT NULL AND to_regclass('public.audit_anchor_receipts') IS NOT NULL AND to_regclass('public.audit_anchor_events') IS NOT NULL
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_trigger t WHERE t.tgrelid = to_regclass('public.audit_log') AND NOT t.tgisinternal AND t.tgenabled = 'O' AND t.tgfoid = to_regprocedure('public.audit_log_append_only()')) = 3
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_trigger t WHERE t.tgrelid IN (to_regclass('public.audit_anchor_batches'), to_regclass('public.audit_anchor_receipts'), to_regclass('public.audit_anchor_events')) AND NOT t.tgisinternal AND t.tgenabled = 'O' AND t.tgfoid = to_regprocedure('public.audit_anchor_append_only()')) = 9
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_log', 'SELECT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_log', 'INSERT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_log', 'UPDATE') AND NOT has_table_privilege('clinical_audit_anchor', 'public.audit_log', 'DELETE') AND NOT has_table_privilege('clinical_audit_anchor', 'public.audit_log', 'TRUNCATE') AND NOT has_table_privilege('clinical_audit_anchor', 'public.audit_log', 'TRIGGER')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_audit_anchor', 'public.patients', 'SELECT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.reports', 'SELECT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.users', 'SELECT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.genomic_result_documents', 'SELECT')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_anchor_batches', 'INSERT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_anchor_batches', 'UPDATE') AND NOT has_table_privilege('clinical_audit_anchor', 'public.audit_anchor_batches', 'DELETE') AND NOT has_table_privilege('clinical_audit_anchor', 'public.audit_anchor_batches', 'TRUNCATE') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_anchor_receipts', 'INSERT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_anchor_events', 'INSERT')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_audit_verifier', 'public.audit_log', 'INSERT') AND NOT has_any_column_privilege('clinical_audit_verifier', 'public.audit_log', 'UPDATE') AND NOT has_table_privilege('clinical_audit_verifier', 'public.audit_log', 'DELETE') AND NOT has_table_privilege('clinical_audit_verifier', 'public.audit_log', 'TRUNCATE') AND NOT has_table_privilege('clinical_audit_verifier', 'public.audit_log', 'TRIGGER') AND NOT has_table_privilege('clinical_audit_verifier', 'public.patients', 'SELECT') AND NOT has_any_column_privilege('clinical_audit_verifier', 'public.reports', 'SELECT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ('audit_anchor_seal', 'audit_anchor_pending', 'audit_anchor_record_receipt', 'audit_anchor_record_event', 'audit_anchor_status', 'audit_anchor_recent_check') AND p.prosecdef AND p.proconfig::text LIKE '%search_path=pg_catalog, public, pg_temp%' AND has_function_privilege('clinical_audit_anchor', p.oid, 'EXECUTE') AND NOT has_function_privilege('clinical_web', p.oid, 'EXECUTE') AND NOT has_function_privilege('clinical_app', p.oid, 'EXECUTE') AND NOT has_function_privilege('clinical_retention', p.oid, 'EXECUTE') AND NOT has_function_privilege('clinical_platform', p.oid, 'EXECUTE')) = 6
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'public.audit_anchor_batches', 'SELECT') AND NOT has_table_privilege('clinical_worker', 'public.audit_anchor_receipts', 'SELECT') AND NOT has_table_privilege('clinical_app', 'public.audit_anchor_events', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'public.audit_anchor_batches', 'SELECT')
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 'audit_log' AND policyname = 'audit_verifier_read' AND roles = '{clinical_audit_verifier}' AND cmd = 'SELECT')
-- MIGRATION-ASSERT: (SELECT seqcache FROM pg_sequence WHERE seqrelid = 'public.audit_log_log_id_seq'::regclass) = 1

-- ─── preflight: refuse, and change nothing, if what this file builds on is not there or something stands in its way ─────────────────
DO $$
DECLARE
    missing TEXT;
    r TEXT;
BEGIN
    SELECT string_agg(x, ', ') INTO missing
      FROM unnest(ARRAY['clinical_web', 'clinical_worker', 'clinical_auth', 'clinical_app', 'clinical_retention', 'clinical_platform']) AS x
     WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = x);
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0028 refused: role(s) % do not exist (migrations 0022-0024 first); nothing was changed', missing;
    END IF;
    IF to_regclass('public.audit_log') IS NULL OR to_regclass('public.audit_log_log_id_seq') IS NULL THEN
        RAISE EXCEPTION 'migration 0028 refused: audit_log or its sequence does not exist; nothing was changed';
    END IF;
    IF (SELECT seqcache FROM pg_sequence WHERE seqrelid = 'public.audit_log_log_id_seq'::regclass) <> 1 THEN
        RAISE EXCEPTION 'migration 0028 refused: audit_log_log_id_seq has CACHE <> 1, so ids can become visible out of order across sessions and the sealing guarantee would not hold (ALTER SEQUENCE public.audit_log_log_id_seq CACHE 1, then rerun); nothing was changed';
    END IF;
    IF to_regclass('public.audit_anchor_batches') IS NOT NULL OR to_regclass('public.audit_anchor_receipts') IS NOT NULL
       OR to_regclass('public.audit_anchor_events') IS NOT NULL OR to_regprocedure('public.audit_log_append_only()') IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0028 refused: an audit_anchor_* relation or audit_log_append_only() already exists outside the migration mechanism; nothing was changed';
    END IF;
    FOREACH r IN ARRAY ARRAY['clinical_audit_anchor', 'clinical_audit_verifier'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            BEGIN
                EXECUTE format('CREATE ROLE %I NOLOGIN', r);
            EXCEPTION WHEN insufficient_privilege THEN
                RAISE EXCEPTION 'role % does not exist and this role cannot create it: create it (CREATE ROLE % NOLOGIN) and rerun', r, r;
            END;
        END IF;
    END LOOP;
END
$$;

-- ─── 1. audit_log is append-only for EVERY role, not just the ones without a grant ───────────────────────────────────────────────
CREATE FUNCTION public.audit_log_append_only() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only: % is refused (a correction is a new row)', TG_OP USING ERRCODE = '55000';
END $$;
CREATE TRIGGER trg_audit_log_no_update   BEFORE UPDATE   ON public.audit_log FOR EACH ROW       EXECUTE FUNCTION public.audit_log_append_only();
CREATE TRIGGER trg_audit_log_no_delete   BEFORE DELETE   ON public.audit_log FOR EACH ROW       EXECUTE FUNCTION public.audit_log_append_only();
CREATE TRIGGER trg_audit_log_no_truncate BEFORE TRUNCATE ON public.audit_log FOR EACH STATEMENT EXECUTE FUNCTION public.audit_log_append_only();

CREATE FUNCTION public.audit_anchor_append_only() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION '%: rows are append-only; % is refused', TG_TABLE_NAME, TG_OP USING ERRCODE = '55000';
END $$;

-- ─── 2. the ledger ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- Not tenant data: ids, counts, digests and times only. No organisation, user, resource or content column, so there is nothing to isolate.
CREATE TABLE audit_anchor_batches (
    seq               BIGINT      PRIMARY KEY CHECK (seq >= 1),
    -- the batch covers every audit_log row with after_log_id < log_id <= last_log_id (ids missing from it were never committed)
    after_log_id      BIGINT      NOT NULL CHECK (after_log_id >= 0),
    first_log_id      BIGINT      NOT NULL,
    last_log_id       BIGINT      NOT NULL,
    row_count         BIGINT      NOT NULL CHECK (row_count >= 1),
    range_digest      CHAR(64)    NOT NULL CHECK (range_digest      ~ '^[0-9a-f]{64}$'),
    prev_batch_digest CHAR(64)    NOT NULL CHECK (prev_batch_digest ~ '^[0-9a-f]{64}$'),
    batch_digest      CHAR(64)    NOT NULL UNIQUE CHECK (batch_digest ~ '^[0-9a-f]{64}$'),
    sealed_at         TIMESTAMPTZ NOT NULL,
    CONSTRAINT aab_ids_ordered CHECK (after_log_id < first_log_id AND first_log_id <= last_log_id),
    CONSTRAINT aab_count_fits  CHECK (row_count <= last_log_id - after_log_id)
);
CREATE TABLE audit_anchor_receipts (
    receipt_id    BIGSERIAL   PRIMARY KEY,
    seq           BIGINT      NOT NULL REFERENCES public.audit_anchor_batches (seq),
    store_id      TEXT        NOT NULL CHECK (length(store_id) BETWEEN 1 AND 300),
    object_key    TEXT        NOT NULL CHECK (length(object_key) BETWEEN 1 AND 1000),
    version_id    TEXT        NOT NULL CHECK (length(version_id) BETWEEN 1 AND 1000),
    object_sha256 CHAR(64)    NOT NULL CHECK (object_sha256 ~ '^[0-9a-f]{64}$'),
    signing_key_id TEXT       NOT NULL CHECK (length(signing_key_id) BETWEEN 1 AND 200),
    published_at  TIMESTAMPTZ NOT NULL,
    CONSTRAINT aar_one_per_store UNIQUE (seq, store_id)
);
CREATE TABLE audit_anchor_events (
    event_id    BIGSERIAL   PRIMARY KEY,
    seq         BIGINT,
    kind        TEXT        NOT NULL CHECK (kind IN (
        'seal_busy', 'publish_failed', 'publish_conflict', 'publish_adopted', 'late_rows_detected', 'anchor_lag', 'publish_backlog',
        'table_behind_anchor', 'verification_failed', 'store_unreachable', 'configuration_problem')),
    detail      JSONB       NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(detail) = 'object' AND octet_length(detail::text) <= 8192),
    recorded_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX aae_recorded ON public.audit_anchor_events (recorded_at);

CREATE TRIGGER trg_aab_append_only_u BEFORE UPDATE   ON public.audit_anchor_batches  FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aab_append_only_d BEFORE DELETE   ON public.audit_anchor_batches  FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aab_append_only_t BEFORE TRUNCATE ON public.audit_anchor_batches  FOR EACH STATEMENT EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aar_append_only_u BEFORE UPDATE   ON public.audit_anchor_receipts FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aar_append_only_d BEFORE DELETE   ON public.audit_anchor_receipts FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aar_append_only_t BEFORE TRUNCATE ON public.audit_anchor_receipts FOR EACH STATEMENT EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aae_append_only_u BEFORE UPDATE   ON public.audit_anchor_events   FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aae_append_only_d BEFORE DELETE   ON public.audit_anchor_events   FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aae_append_only_t BEFORE TRUNCATE ON public.audit_anchor_events   FOR EACH STATEMENT EXECUTE FUNCTION public.audit_anchor_append_only();

-- the chain: each batch continues exactly where the last one stopped (the only writer is audit_anchor_seal, which holds the advisory lock)
CREATE FUNCTION public.audit_anchor_batches_chain() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_prev public.audit_anchor_batches%ROWTYPE;
BEGIN
    SELECT * INTO v_prev FROM public.audit_anchor_batches ORDER BY seq DESC LIMIT 1;
    IF NOT FOUND THEN
        IF NEW.seq <> 1 OR NEW.after_log_id <> 0 OR NEW.prev_batch_digest <> repeat('0', 64) THEN
            RAISE EXCEPTION 'audit_anchor_batches: the first batch must be seq 1, after_log_id 0, with the zero previous digest' USING ERRCODE = '23514';
        END IF;
    ELSIF NEW.seq <> v_prev.seq + 1 OR NEW.after_log_id <> v_prev.last_log_id OR NEW.prev_batch_digest <> v_prev.batch_digest
          OR NEW.sealed_at < v_prev.sealed_at THEN
        RAISE EXCEPTION 'audit_anchor_batches: batch % does not continue batch % (seq, range, digest chain and time must follow on)', NEW.seq, v_prev.seq USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_aab_chain BEFORE INSERT ON public.audit_anchor_batches FOR EACH ROW EXECUTE FUNCTION public.audit_anchor_batches_chain();

-- ─── 3. the canonical form of an audit row (the one both the sealer and the independent verifier hash) ───────────────────────────
-- Every field is length-prefixed in UTF-8 bytes (NULL is '-'), so no value can shift a field boundary; the timestamp is UTC to the
-- microsecond. The verifier in clinical/audit_anchor.py rebuilds this byte for byte from raw columns and hashes it in Python, so it
-- does NOT depend on this function being unmodified; a test pins the two together.
CREATE FUNCTION public.audit_anchor_field(v TEXT) RETURNS TEXT
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp
AS $$ SELECT CASE WHEN v IS NULL THEN '-' ELSE pg_catalog.octet_length(pg_catalog.convert_to(v, 'UTF8'))::text || ':' || v END $$;

CREATE FUNCTION public.audit_log_row_canonical(a public.audit_log) RETURNS TEXT
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT 'geper-audit-row/1'
        || E'\n' || public.audit_anchor_field(a.log_id::text)
        || E'\n' || public.audit_anchor_field(a.org_id::text)
        || E'\n' || public.audit_anchor_field(a.user_id::text)
        || E'\n' || public.audit_anchor_field(pg_catalog.to_char(a."timestamp" AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
        || E'\n' || public.audit_anchor_field(a.actor_role)
        || E'\n' || public.audit_anchor_field(a.action)
        || E'\n' || public.audit_anchor_field(a.resource_type)
        || E'\n' || public.audit_anchor_field(a.resource_id)
        || E'\n' || public.audit_anchor_field(a.outcome)
        || E'\n' || public.audit_anchor_field(a.details::text)
        || E'\n' || public.audit_anchor_field(a.ip_address::text)
$$;

-- ─── 4. the functions the sealing service may call ───────────────────────────────────────────────────────────────────────────────
-- Seal the next contiguous range, if it is safe to. status: 'sealed' | 'nothing' (no new committed rows) | 'busy' (an INSERT into audit_log
-- is in flight, retry shortly) | 'locked' (another sealer holds the advisory lock). The caller runs it in READ COMMITTED.
CREATE FUNCTION public.audit_anchor_seal(p_max_rows INTEGER DEFAULT 50000)
RETURNS TABLE (status TEXT, seq BIGINT, after_log_id BIGINT, first_log_id BIGINT, last_log_id BIGINT, row_count BIGINT,
               range_digest TEXT, prev_batch_digest TEXT, batch_digest TEXT, sealed_at TIMESTAMPTZ)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_prev   public.audit_anchor_batches%ROWTYPE;
    v_after  BIGINT;
    v_hi     BIGINT;
    v_busy   INTEGER;
    v_count  BIGINT;
    v_first  BIGINT;
    v_last   BIGINT;
    v_range  TEXT;
    v_prevd  TEXT;
    v_now    TIMESTAMPTZ;
    v_seq    BIGINT;
    v_bd     TEXT;
BEGIN
    IF p_max_rows IS NULL OR p_max_rows < 1 OR p_max_rows > 1000000 THEN
        RAISE EXCEPTION 'audit_anchor_seal: p_max_rows must be between 1 and 1000000' USING ERRCODE = '22023';
    END IF;
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'audit_anchor_seal: run it in READ COMMITTED (it relies on each statement taking a fresh snapshot)' USING ERRCODE = '25000';
    END IF;
    IF (SELECT s.seqcache FROM pg_catalog.pg_sequence s WHERE s.seqrelid = 'public.audit_log_log_id_seq'::regclass) <> 1 THEN
        RAISE EXCEPTION 'audit_anchor_seal: audit_log_log_id_seq has CACHE <> 1; refusing to seal' USING ERRCODE = '55000';
    END IF;
    IF NOT pg_catalog.pg_try_advisory_xact_lock(7027001) THEN
        RETURN QUERY SELECT 'locked'::text, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::text, NULL::text, NULL::text, NULL::timestamptz;
        RETURN;
    END IF;

    SELECT * INTO v_prev FROM public.audit_anchor_batches b ORDER BY b.seq DESC LIMIT 1;
    v_after := COALESCE(v_prev.last_log_id, 0);
    v_prevd := COALESCE(v_prev.batch_digest, pg_catalog.repeat('0', 64));

    -- (a) the highest committed id we will seal to
    SELECT pg_catalog.max(s.log_id) INTO v_hi
      FROM (SELECT a.log_id FROM public.audit_log a WHERE a.log_id > v_after ORDER BY a.log_id LIMIT p_max_rows) s;
    IF v_hi IS NULL THEN
        RETURN QUERY SELECT 'nothing'::text, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::text, NULL::text, NULL::text, NULL::timestamptz;
        RETURN;
    END IF;
    -- (b) no other transaction may be in the middle of an INSERT into audit_log (it could still commit an id below v_hi)
    SELECT pg_catalog.count(*)::integer INTO v_busy
      FROM pg_catalog.pg_locks l
     WHERE l.locktype = 'relation' AND l.relation = 'public.audit_log'::regclass AND l.granted
       AND l.mode IN ('RowExclusiveLock', 'ShareRowExclusiveLock', 'ExclusiveLock', 'AccessExclusiveLock')
       AND l.pid IS DISTINCT FROM pg_catalog.pg_backend_pid();
    IF v_busy > 0 THEN
        RETURN QUERY SELECT 'busy'::text, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::text, NULL::text, NULL::text, NULL::timestamptz;
        RETURN;
    END IF;

    -- (c) read the range with a fresh snapshot, now that nothing below v_hi can still arrive
    SELECT pg_catalog.count(*), pg_catalog.min(x.log_id), pg_catalog.max(x.log_id),
           pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
               pg_catalog.string_agg(x.log_id::text || ':' || x.d, E'\n' ORDER BY x.log_id) || E'\n', 'UTF8')), 'hex')
      INTO v_count, v_first, v_last, v_range
      FROM (SELECT a.log_id, pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(public.audit_log_row_canonical(a), 'UTF8')), 'hex') AS d
              FROM public.audit_log a WHERE a.log_id > v_after AND a.log_id <= v_hi) x;
    IF v_count IS NULL OR v_count < 1 THEN
        RETURN QUERY SELECT 'nothing'::text, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::text, NULL::text, NULL::text, NULL::timestamptz;
        RETURN;
    END IF;

    v_now := pg_catalog.clock_timestamp();
    IF v_prev.sealed_at IS NOT NULL AND v_now < v_prev.sealed_at THEN
        v_now := v_prev.sealed_at;   -- the database clock went backwards: keep the ledger monotonic
    END IF;
    v_seq := COALESCE(v_prev.seq, 0) + 1;
    v_bd := public.audit_anchor_batch_digest(v_seq, v_after, v_first, v_last, v_count, v_range, v_prevd, v_now);
    INSERT INTO public.audit_anchor_batches (seq, after_log_id, first_log_id, last_log_id, row_count, range_digest, prev_batch_digest, batch_digest, sealed_at)
         VALUES (v_seq, v_after, v_first, v_last, v_count, v_range, v_prevd, v_bd, v_now);
    RETURN QUERY SELECT 'sealed'::text, v_seq, v_after, v_first, v_last, v_count, v_range, v_prevd, v_bd, v_now;
END $$;

-- the canonical header the signature covers; clinical/audit_anchor.py rebuilds it identically
CREATE FUNCTION public.audit_anchor_batch_digest(p_seq BIGINT, p_after BIGINT, p_first BIGINT, p_last BIGINT, p_count BIGINT,
                                                 p_range TEXT, p_prev TEXT, p_sealed TIMESTAMPTZ) RETURNS TEXT
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
           'geper-audit-batch/1' || E'\n' || 'seq=' || p_seq || E'\n' || 'after_log_id=' || p_after || E'\n' || 'first_log_id=' || p_first || E'\n'
        || 'last_log_id=' || p_last || E'\n' || 'row_count=' || p_count || E'\n' || 'range_digest=' || p_range || E'\n'
        || 'prev_batch_digest=' || p_prev || E'\n'
        || 'sealed_at_us=' || (extract(epoch FROM p_sealed) * 1000000)::numeric(40, 0)::text, 'UTF8')), 'hex')
$$;

-- batches with no receipt for this store, oldest first (the publisher retries these; a failure never removes one)
CREATE FUNCTION public.audit_anchor_pending(p_store_id TEXT)
RETURNS TABLE (seq BIGINT, after_log_id BIGINT, first_log_id BIGINT, last_log_id BIGINT, row_count BIGINT, range_digest TEXT,
               prev_batch_digest TEXT, batch_digest TEXT, sealed_at TIMESTAMPTZ)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT b.seq, b.after_log_id, b.first_log_id, b.last_log_id, b.row_count, b.range_digest::text, b.prev_batch_digest::text, b.batch_digest::text, b.sealed_at
      FROM public.audit_anchor_batches b
     WHERE NOT EXISTS (SELECT 1 FROM public.audit_anchor_receipts r WHERE r.seq = b.seq AND r.store_id = p_store_id)
     ORDER BY b.seq
$$;

-- idempotent: recording the SAME receipt again is a no-op, a DIFFERENT one for the same (seq, store) is refused and raised
CREATE FUNCTION public.audit_anchor_record_receipt(p_seq BIGINT, p_store_id TEXT, p_object_key TEXT, p_version_id TEXT, p_object_sha256 TEXT, p_signing_key_id TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_existing public.audit_anchor_receipts%ROWTYPE;
BEGIN
    SELECT * INTO v_existing FROM public.audit_anchor_receipts r WHERE r.seq = p_seq AND r.store_id = p_store_id;
    IF FOUND THEN
        IF v_existing.object_key = p_object_key AND v_existing.version_id = p_version_id AND v_existing.object_sha256 = p_object_sha256 THEN
            RETURN FALSE;
        END IF;
        RAISE EXCEPTION 'audit_anchor_record_receipt: batch % already has a different receipt in %', p_seq, p_store_id USING ERRCODE = '23505';
    END IF;
    INSERT INTO public.audit_anchor_receipts (seq, store_id, object_key, version_id, object_sha256, signing_key_id, published_at)
         VALUES (p_seq, p_store_id, p_object_key, p_version_id, p_object_sha256, p_signing_key_id, pg_catalog.clock_timestamp());
    RETURN TRUE;
END $$;

CREATE FUNCTION public.audit_anchor_record_event(p_seq BIGINT, p_kind TEXT, p_detail JSONB) RETURNS BIGINT
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    INSERT INTO public.audit_anchor_events (seq, kind, detail, recorded_at)
         VALUES (p_seq, p_kind, COALESCE(p_detail, '{}'::jsonb), pg_catalog.clock_timestamp()) RETURNING event_id
$$;

-- one row of facts for the lag and health checks. No audit row content: ids, counts and times.
CREATE FUNCTION public.audit_anchor_status()
RETURNS TABLE (last_seq BIGINT, last_sealed_log_id BIGINT, last_sealed_at TIMESTAMPTZ, max_log_id BIGINT, unanchored_rows BIGINT,
               oldest_unanchored_at TIMESTAMPTZ, unpublished_batches BIGINT, oldest_unpublished_at TIMESTAMPTZ, db_now TIMESTAMPTZ)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    WITH lb AS (SELECT b.seq, b.last_log_id, b.sealed_at FROM public.audit_anchor_batches b ORDER BY b.seq DESC LIMIT 1),
         lim  AS (SELECT COALESCE((SELECT last_log_id FROM lb), 0) AS id)
    SELECT (SELECT seq FROM lb), (SELECT id FROM lim), (SELECT sealed_at FROM lb),
           (SELECT pg_catalog.max(a.log_id) FROM public.audit_log a),
           (SELECT pg_catalog.count(*) FROM public.audit_log a WHERE a.log_id > (SELECT id FROM lim)),
           (SELECT a."timestamp" FROM public.audit_log a WHERE a.log_id > (SELECT id FROM lim) ORDER BY a.log_id LIMIT 1),
           (SELECT pg_catalog.count(*) FROM public.audit_anchor_batches b WHERE NOT EXISTS (SELECT 1 FROM public.audit_anchor_receipts r WHERE r.seq = b.seq)),
           (SELECT pg_catalog.min(b.sealed_at) FROM public.audit_anchor_batches b WHERE NOT EXISTS (SELECT 1 FROM public.audit_anchor_receipts r WHERE r.seq = b.seq)),
           pg_catalog.clock_timestamp()
$$;

-- database-side early warning (NOT the independent verification): re-count and re-digest the newest p_batches batches. A row that
-- committed late INTO an already sealed range, or any change, shows here. A superuser who also edits the ledger defeats THIS check; the
-- external signed copies are what the independent verifier compares against.
CREATE FUNCTION public.audit_anchor_recent_check(p_batches INTEGER DEFAULT 5)
RETURNS TABLE (seq BIGINT, expected_rows BIGINT, actual_rows BIGINT, digest_matches BOOLEAN)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT b.seq, b.row_count, c.n, (c.rd IS NOT DISTINCT FROM b.range_digest::text)
      FROM (SELECT * FROM public.audit_anchor_batches ORDER BY seq DESC LIMIT GREATEST(1, LEAST(COALESCE(p_batches, 5), 1000))) b
      CROSS JOIN LATERAL (
          SELECT pg_catalog.count(*) AS n,
                 pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
                     pg_catalog.string_agg(x.log_id::text || ':' || x.d, E'\n' ORDER BY x.log_id) || E'\n', 'UTF8')), 'hex') AS rd
            FROM (SELECT a.log_id, pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(public.audit_log_row_canonical(a), 'UTF8')), 'hex') AS d
                    FROM public.audit_log a WHERE a.log_id > b.after_log_id AND a.log_id <= b.last_log_id) x) c
     ORDER BY b.seq
$$;

-- ─── 5. privileges ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
REVOKE ALL ON public.audit_anchor_batches, public.audit_anchor_receipts, public.audit_anchor_events FROM PUBLIC;
REVOKE ALL ON SEQUENCE public.audit_anchor_receipts_receipt_id_seq, public.audit_anchor_events_event_id_seq FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO clinical_audit_anchor, clinical_audit_verifier;
GRANT SELECT ON public.audit_anchor_batches, public.audit_anchor_receipts, public.audit_anchor_events TO clinical_audit_anchor, clinical_audit_verifier;

REVOKE ALL ON FUNCTION public.audit_log_append_only(), public.audit_anchor_append_only(), public.audit_anchor_batches_chain(),
              public.audit_anchor_field(TEXT), public.audit_log_row_canonical(public.audit_log),
              public.audit_anchor_batch_digest(BIGINT, BIGINT, BIGINT, BIGINT, BIGINT, TEXT, TEXT, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.audit_anchor_seal(INTEGER), public.audit_anchor_pending(TEXT),
              public.audit_anchor_record_receipt(BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT), public.audit_anchor_record_event(BIGINT, TEXT, JSONB),
              public.audit_anchor_status(), public.audit_anchor_recent_check(INTEGER) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.audit_anchor_seal(INTEGER), public.audit_anchor_pending(TEXT),
              public.audit_anchor_record_receipt(BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT), public.audit_anchor_record_event(BIGINT, TEXT, JSONB),
              public.audit_anchor_status(), public.audit_anchor_recent_check(INTEGER) TO clinical_audit_anchor;
-- the verifier reads the table itself, so it needs the canonical-row function's inputs only through plain SELECT, and may run the checks
GRANT EXECUTE ON FUNCTION public.audit_anchor_status(), public.audit_anchor_recent_check(INTEGER) TO clinical_audit_verifier;

-- the verifier reads every organisation's audit rows (that is what an audit is); it can write nothing. Column list, as clinical_platform's.
GRANT SELECT (log_id, org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address)
    ON public.audit_log TO clinical_audit_verifier;
CREATE POLICY audit_verifier_read ON public.audit_log FOR SELECT TO clinical_audit_verifier USING (true);

-- ── from 0029_guardian_consent.sql ──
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

-- ── from 0030_data_principal_request_periods.sql ──
-- clinical/migrations/0030_data_principal_request_periods.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- INDIA READINESS, DPDP gap closure: a response period PER KIND of Data-Principal request, set by the organisation and published to the
-- patient (docs/india_readiness/20_LEGAL_TIMELINE_AND_DEADLINES.md section 3; DPDP Rules 2025, Rule 14).
--
-- WHY. Migration 0027 applied the Rule 14(3) outer limit for GRIEVANCES (a "reasonable period not exceeding ninety days") to every kind of
-- request. The Rules give a numeric limit for grievances only; no period was found for access, correction, erasure, consent withdrawal or
-- nomination. So: the 90-day ceiling stays, for grievances only, as a database CHECK; the period actually promised, per kind, is now DATA
-- (append-only versions) that the organisation sets, with a recorded basis, and that the portal shows the patient.
--
-- WHAT IT DOES NOT DO. It does not say what the right period for any kind is. The engineering defaults (code, not this table) are NOT
-- statutory periods and are not presented as such; the organisation sets its own with Legal. A flat outer limit of 365 days applies to the
-- kinds with no statutory ceiling, as a sanity bound that the organisation is not prevented from tightening, only from exceeding by accident.
--
-- ROLLBACK: clinical/migrations_rollback/0030_data_principal_request_periods.rollback.sql.
--
-- MIGRATION-ASSERT: to_regclass('data_principal_request_period_versions') IS NOT NULL
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'data_principal_request_period_versions', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'data_principal_request_period_versions', 'DELETE')
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'data_principal_requests_due_window') AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'data_principal_requests_due_within_90_days')

CREATE TABLE data_principal_request_period_versions (
    org_id      UUID        NOT NULL,
    period_id   UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    kind        TEXT        NOT NULL CHECK (kind IN ('grievance', 'access', 'correction', 'erasure', 'consent_withdrawal', 'nomination', 'other')),
    due_days    INTEGER     NOT NULL CHECK (due_days BETWEEN 1 AND 365),
    basis_note  TEXT        NOT NULL CHECK (btrim(basis_note) <> '' AND char_length(basis_note) <= 2000),
    set_by      UUID        NOT NULL,
    set_at      TIMESTAMPTZ NOT NULL,

    -- DPDP Rules 2025, Rule 14(3): a grievance is answered within a reasonable period NOT EXCEEDING NINETY DAYS
    CONSTRAINT data_principal_request_period_versions_grievance_cap CHECK (kind <> 'grievance' OR due_days <= 90),
    CONSTRAINT data_principal_request_period_versions_org_unique UNIQUE (org_id, period_id),
    CONSTRAINT data_principal_request_period_versions_user_fk FOREIGN KEY (org_id, set_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX data_principal_request_period_versions_current ON data_principal_request_period_versions (org_id, kind, set_at DESC);

-- the 90-day ceiling now binds GRIEVANCES; the other kinds are held to the sanity bound only
ALTER TABLE data_principal_requests DROP CONSTRAINT data_principal_requests_due_within_90_days;
ALTER TABLE data_principal_requests ADD CONSTRAINT data_principal_requests_due_window CHECK (
    due_by > submitted_at AND due_by <= submitted_at + (CASE WHEN kind = 'grievance' THEN INTERVAL '90 days' ELSE INTERVAL '365 days' END)
);

REVOKE ALL ON data_principal_request_period_versions FROM PUBLIC;
GRANT SELECT, INSERT ON data_principal_request_period_versions TO clinical_web, clinical_worker;
GRANT SELECT ON data_principal_request_period_versions TO clinical_retention;

ALTER TABLE data_principal_request_period_versions ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON data_principal_request_period_versions FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON data_principal_request_period_versions FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON data_principal_request_period_versions FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0031_breach_reporting_workflow.sql ──
-- clinical/migrations/0031_breach_reporting_workflow.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- INDIA READINESS, breach operations: record an incident, prepare and approve the reports, and RECORD (never send) their submission and
-- acknowledgement (docs/india_readiness/10_BREACH_RESPONSE_RUNBOOK.md; scripts/compliance/breach_clock.py, breach_notices.py).
--
-- WHAT THIS IS. A ledger. A person declares an incident (with the moment the organisation became aware, which starts the clocks), attaches
-- evidence by hash, records which patients are affected (the output of `python -m scripts.compliance.breach_impact`), prepares a report
-- (CERT-In, DPDP Board initial, DPDP Board detailed, or the notice to affected people), a DIFFERENT person approves it, and a person records
-- that it was submitted outside the system, and later that it was acknowledged. Every step carries who and when. Nothing is transmitted by
-- this system, and nothing here decides that an event is a reportable incident.
--
-- ROLLBACK: clinical/migrations_rollback/0031_breach_reporting_workflow.rollback.sql.
--
-- MIGRATION-ASSERT: to_regclass('breach_incidents') IS NOT NULL AND to_regclass('breach_evidence') IS NOT NULL AND to_regclass('breach_reports') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('breach_report_events') IS NOT NULL AND to_regclass('breach_affected_persons') IS NOT NULL AND to_regclass('breach_notice_deliveries') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('breach_incidents', 'breach_evidence', 'breach_reports', 'breach_report_events', 'breach_affected_persons', 'breach_notice_deliveries') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename LIKE 'breach\_%' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 6

CREATE TABLE breach_incidents (
    org_id         UUID        NOT NULL,
    incident_id    UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    title          TEXT        NOT NULL CHECK (btrim(title) <> '' AND char_length(title) <= 200),
    summary        TEXT        NOT NULL CHECK (btrim(summary) <> '' AND char_length(summary) <= 4000),
    incident_type  TEXT        NOT NULL CHECK (btrim(incident_type) <> '' AND char_length(incident_type) <= 200),
    occurred_at    TIMESTAMPTZ,
    aware_at       TIMESTAMPTZ NOT NULL,
    declared_by    UUID        NOT NULL,
    declared_at    TIMESTAMPTZ NOT NULL,

    CONSTRAINT breach_incidents_org_unique UNIQUE (org_id, incident_id),
    CONSTRAINT breach_incidents_user_fk FOREIGN KEY (org_id, declared_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX breach_incidents_by_aware ON breach_incidents (org_id, aware_at DESC);

CREATE TABLE breach_evidence (
    org_id       UUID        NOT NULL,
    evidence_id  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    incident_id  UUID        NOT NULL,
    description  TEXT        NOT NULL CHECK (btrim(description) <> '' AND char_length(description) <= 1000),
    sha256       TEXT        NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    location_ref TEXT        NOT NULL CHECK (btrim(location_ref) <> '' AND char_length(location_ref) <= 500),
    recorded_by  UUID        NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL,

    CONSTRAINT breach_evidence_incident_fk FOREIGN KEY (org_id, incident_id) REFERENCES breach_incidents (org_id, incident_id),
    CONSTRAINT breach_evidence_user_fk FOREIGN KEY (org_id, recorded_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX breach_evidence_by_incident ON breach_evidence (org_id, incident_id, recorded_at);

-- A prepared report. The content is frozen with its hash: what was approved is what was recorded as submitted.
CREATE TABLE breach_reports (
    org_id         UUID        NOT NULL,
    report_id      UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    incident_id    UUID        NOT NULL,
    regime         TEXT        NOT NULL CHECK (regime IN ('cert_in', 'dpdp_board_initial', 'dpdp_board_detailed', 'dpdp_principal_notice')),
    content        JSONB       NOT NULL,
    content_sha256 TEXT        NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    due_at         TIMESTAMPTZ,
    due_basis      TEXT        NOT NULL CHECK (btrim(due_basis) <> '' AND char_length(due_basis) <= 500),
    in_force       BOOLEAN     NOT NULL,
    prepared_by    UUID        NOT NULL,
    prepared_at    TIMESTAMPTZ NOT NULL,

    CONSTRAINT breach_reports_org_unique UNIQUE (org_id, report_id),
    CONSTRAINT breach_reports_incident_fk FOREIGN KEY (org_id, incident_id) REFERENCES breach_incidents (org_id, incident_id),
    CONSTRAINT breach_reports_user_fk FOREIGN KEY (org_id, prepared_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX breach_reports_by_incident ON breach_reports (org_id, incident_id, prepared_at);

-- approved / submitted / acknowledged / rejected, each recorded by a person. `reference` is whatever the receiving body gave (a CERT-In
-- ticket number, a Board acknowledgement number); it is a record of what a human typed, not something the system received.
CREATE TABLE breach_report_events (
    org_id       UUID        NOT NULL,
    event_id     UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    report_id    UUID        NOT NULL,
    event        TEXT        NOT NULL CHECK (event IN ('approved', 'rejected', 'submitted', 'acknowledged')),
    actor_id     UUID        NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL,
    happened_at  TIMESTAMPTZ NOT NULL,
    reference    TEXT        CHECK (reference IS NULL OR (btrim(reference) <> '' AND char_length(reference) <= 200)),
    note         TEXT        NOT NULL CHECK (btrim(note) <> '' AND char_length(note) <= 2000),

    CONSTRAINT breach_report_events_report_fk FOREIGN KEY (org_id, report_id) REFERENCES breach_reports (org_id, report_id),
    CONSTRAINT breach_report_events_actor_fk FOREIGN KEY (org_id, actor_id) REFERENCES users (org_id, user_id),
    -- an acknowledgement is meaningless without the receiving body's reference
    CONSTRAINT breach_report_events_ack_has_reference CHECK (event <> 'acknowledged' OR reference IS NOT NULL)
);
-- each step happens at most once per report (a rejected draft is superseded by preparing a new report)
CREATE UNIQUE INDEX breach_report_events_once ON breach_report_events (org_id, report_id, event) WHERE event IN ('approved', 'rejected', 'submitted', 'acknowledged');
CREATE INDEX breach_report_events_by_report ON breach_report_events (org_id, report_id, recorded_at);

CREATE TABLE breach_affected_persons (
    org_id       UUID        NOT NULL,
    incident_id  UUID        NOT NULL,
    patient_id   UUID        NOT NULL,
    basis        TEXT        NOT NULL CHECK (basis IN ('confirmed', 'possible')),
    recorded_by  UUID        NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL,

    PRIMARY KEY (org_id, incident_id, patient_id),
    CONSTRAINT breach_affected_persons_incident_fk FOREIGN KEY (org_id, incident_id) REFERENCES breach_incidents (org_id, incident_id),
    CONSTRAINT breach_affected_persons_patient_fk FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT breach_affected_persons_user_fk FOREIGN KEY (org_id, recorded_by) REFERENCES users (org_id, user_id)
);

-- A person records that the (approved) notice reached, or could not reach, one affected patient. Attempts accumulate; one 'delivered' per patient.
CREATE TABLE breach_notice_deliveries (
    org_id       UUID        NOT NULL,
    delivery_id  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    incident_id  UUID        NOT NULL,
    patient_id   UUID        NOT NULL,
    report_id    UUID        NOT NULL,
    outcome      TEXT        NOT NULL CHECK (outcome IN ('delivered', 'could_not_deliver')),
    channel      TEXT        NOT NULL CHECK (btrim(channel) <> '' AND char_length(channel) <= 100),
    recorded_by  UUID        NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL,
    note         TEXT        CHECK (note IS NULL OR char_length(note) <= 1000),

    CONSTRAINT breach_notice_deliveries_affected_fk FOREIGN KEY (org_id, incident_id, patient_id) REFERENCES breach_affected_persons (org_id, incident_id, patient_id),
    CONSTRAINT breach_notice_deliveries_report_fk FOREIGN KEY (org_id, report_id) REFERENCES breach_reports (org_id, report_id),
    CONSTRAINT breach_notice_deliveries_user_fk FOREIGN KEY (org_id, recorded_by) REFERENCES users (org_id, user_id)
);
CREATE UNIQUE INDEX breach_notice_delivered_once ON breach_notice_deliveries (org_id, incident_id, patient_id) WHERE outcome = 'delivered';

REVOKE ALL ON breach_incidents, breach_evidence, breach_reports, breach_report_events, breach_affected_persons, breach_notice_deliveries FROM PUBLIC;
GRANT SELECT, INSERT ON breach_incidents, breach_evidence, breach_reports, breach_report_events, breach_affected_persons, breach_notice_deliveries TO clinical_web, clinical_worker;
GRANT SELECT ON breach_incidents, breach_evidence, breach_reports, breach_report_events, breach_affected_persons, breach_notice_deliveries TO clinical_retention;

ALTER TABLE breach_incidents          ENABLE ROW LEVEL SECURITY;
ALTER TABLE breach_evidence           ENABLE ROW LEVEL SECURITY;
ALTER TABLE breach_reports            ENABLE ROW LEVEL SECURITY;
ALTER TABLE breach_report_events      ENABLE ROW LEVEL SECURITY;
ALTER TABLE breach_affected_persons   ENABLE ROW LEVEL SECURITY;
ALTER TABLE breach_notice_deliveries  ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON breach_incidents FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON breach_evidence FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON breach_reports FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON breach_report_events FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON breach_affected_persons FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON breach_notice_deliveries FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON breach_incidents FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON breach_evidence FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON breach_reports FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON breach_report_events FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON breach_affected_persons FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON breach_notice_deliveries FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON breach_incidents FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON breach_evidence FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON breach_reports FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON breach_report_events FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON breach_affected_persons FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON breach_notice_deliveries FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0032_shared_rate_limits.sql ──
-- clinical/migrations/0032_shared_rate_limits.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- BE-008: LOGIN THROTTLING THAT HOLDS ACROSS WORKERS AND INSTANCES. Until now every attempt counter lived in one process, so N uvicorn
-- workers (or N replicas) multiplied every limit by N and a restart cleared them. This adds ONE shared counter table and ONE function.
--
-- WHAT THIS ADDS
--   1. `rate_limit_windows`: one row per (scope, hashed key, fixed window) holding the number of attempts that window admitted.
--      The key is a SHA-256 of the throttled identity (source address, or account), computed by the application: no address is stored
--      in clear. (A hash of an IPv4 address is still guessable by enumeration: this is pseudonymised, not anonymous. Rows live for at
--      most two windows, then are deleted.) The table holds no organisation, no patient and no credential.
--   2. `rate_limit_hit(scope, key_hash, window_seconds, max_attempts)`: an atomic admit (insert-if-absent, then one conditional UPDATE). It takes the window from the DATABASE clock
--      (so workers with different clocks agree), admits the attempt only while the window's count is below the limit, and returns
--      0 (admitted) or the seconds until the window ends (refused). A refused attempt is NOT counted, so hammering a refused key does
--      not extend its lock-out. Exactly `max_attempts` of any number of concurrent callers are admitted: the row lock decides.
--      It also deletes a bounded handful of expired rows, so the table needs no cleanup job.
--
-- WHO MAY CALL IT. EXECUTE only to `clinical_auth` (the tenant process's credential-checking role) and `clinical_platform` (the operator
-- service). No role is given the table: the function is SECURITY DEFINER with a pinned search_path and can only count. It reads and
-- writes nothing else.
--
-- WHAT IT IS NOT. A fixed window admits up to twice the limit across a window boundary; the per-account lockout is unchanged and
-- sits behind it. It limits attempts; it is not a CAPTCHA or an anomaly detector.
--
-- ROLLBACK: clinical/migrations_rollback/0032_shared_rate_limits.rollback.sql (drops the function and the table; the application then
-- falls back to its in-process counters).
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: to_regclass('public.rate_limit_windows') IS NOT NULL AND to_regprocedure('public.rate_limit_hit(text, text, integer, integer)') IS NOT NULL
-- MIGRATION-ASSERT: has_function_privilege('clinical_auth', 'public.rate_limit_hit(text, text, integer, integer)', 'EXECUTE') AND has_function_privilege('clinical_platform', 'public.rate_limit_hit(text, text, integer, integer)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_function_privilege('clinical_web', 'public.rate_limit_hit(text, text, integer, integer)', 'EXECUTE') AND NOT has_function_privilege('clinical_worker', 'public.rate_limit_hit(text, text, integer, integer)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_auth', 'public.rate_limit_windows', 'SELECT') AND NOT has_any_column_privilege('clinical_auth', 'public.rate_limit_windows', 'INSERT') AND NOT has_any_column_privilege('clinical_platform', 'public.rate_limit_windows', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'public.rate_limit_windows', 'SELECT')

CREATE TABLE rate_limit_windows (
    scope        TEXT        NOT NULL CHECK (scope ~ '^[a-z_]{1,40}$'),
    key_hash     TEXT        NOT NULL CHECK (key_hash ~ '^[0-9a-f]{64}$'),
    window_start TIMESTAMPTZ NOT NULL,
    attempts     INTEGER     NOT NULL CHECK (attempts >= 0),
    PRIMARY KEY (scope, key_hash, window_start)
);
CREATE INDEX rate_limit_windows_by_start ON public.rate_limit_windows (scope, window_start);

CREATE FUNCTION public.rate_limit_hit(p_scope TEXT, p_key_hash TEXT, p_window_seconds INTEGER, p_max_attempts INTEGER)
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_now     TIMESTAMPTZ := clock_timestamp();
    v_start   TIMESTAMPTZ;
    v_admitted INTEGER;
BEGIN
    IF p_window_seconds IS NULL OR p_window_seconds < 1 OR p_window_seconds > 86400 THEN
        RAISE EXCEPTION 'rate_limit_hit: window_seconds out of range' USING ERRCODE = '22023';
    END IF;
    IF p_max_attempts IS NULL OR p_max_attempts < 1 OR p_max_attempts > 1000000 THEN
        RAISE EXCEPTION 'rate_limit_hit: max_attempts out of range' USING ERRCODE = '22023';
    END IF;
    v_start := to_timestamp(floor(date_part('epoch', v_now) / p_window_seconds) * p_window_seconds);

    -- Atomic admit. The row for this (scope, key, window) is made to exist, then ONE UPDATE adds the attempt only while the count is below the limit: the
    -- UPDATE locks the row and re-reads its latest committed value, so concurrent callers cannot all take the last slot, and no row comes back once the window
    -- is full. (A row created at 0 and never admitted is possible only for a limit of 0, which the range check above refuses.)
    INSERT INTO public.rate_limit_windows (scope, key_hash, window_start, attempts)
    VALUES (p_scope, p_key_hash, v_start, 0)
    ON CONFLICT (scope, key_hash, window_start) DO NOTHING;

    UPDATE public.rate_limit_windows AS w
       SET attempts = w.attempts + 1
     WHERE w.scope = p_scope AND w.key_hash = p_key_hash AND w.window_start = v_start AND w.attempts < p_max_attempts
    RETURNING w.attempts INTO v_admitted;

    IF v_admitted IS NOT NULL THEN
        -- Housekeeping, bounded: about one admitted attempt in fifty removes up to 200 rows older than two windows of this scope.
        IF random() < 0.02 THEN
            DELETE FROM public.rate_limit_windows
             WHERE ctid IN (SELECT ctid FROM public.rate_limit_windows
                             WHERE scope = p_scope AND window_start < v_start - make_interval(secs => 2 * p_window_seconds)
                             LIMIT 200);
        END IF;
        RETURN 0;
    END IF;
    RETURN greatest(1, ceil(extract(epoch FROM (v_start + make_interval(secs => p_window_seconds) - v_now)))::INTEGER);
END;
$$;

REVOKE ALL ON public.rate_limit_windows FROM PUBLIC;
REVOKE ALL ON FUNCTION public.rate_limit_hit(TEXT, TEXT, INTEGER, INTEGER) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.rate_limit_hit(TEXT, TEXT, INTEGER, INTEGER) TO clinical_auth, clinical_platform;

-- ── from 0033_breach_incident_fields.sql ──
-- clinical/migrations/0033_breach_incident_fields.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- BE-011: STRUCTURED INCIDENT FIELDS. Until now an incident carried one free-text `incident_type` and nothing that says WHAT was affected,
-- WHEN it was detected, or WHO reported it. This adds four OPTIONAL columns, all NULL for existing incidents:
--   incident_category   a short label from a list the application holds (clinical/data_access.py BREACH_INCIDENT_CATEGORIES_UNCONFIRMED).
--                       The list is a PLACEHOLDER pending counsel's confirmation of the CERT-In categories; the database therefore does
--                       NOT constrain the value to the list (changing the list must not need a migration), only its length.
--   affected_systems    the systems involved (names, never addresses or credentials), at most 50.
--   detected_at         when the organisation's tooling or staff first noticed the event (distinct from `aware_at`, which starts the clocks).
--   reporter_user_id    the person who reported it internally, when that is someone other than the person who declared it.
-- The table stays INSERT-only for every application role: these are supplied when the incident is declared and cannot be rewritten.
-- Nothing here decides that an incident is reportable, and no category list here is a statement of what CERT-In requires.
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_attribute WHERE attrelid = to_regclass('breach_incidents') AND attname IN ('incident_category', 'affected_systems', 'detected_at', 'reporter_user_id') AND NOT attisdropped) = 4
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'breach_incidents' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))

ALTER TABLE breach_incidents
    ADD COLUMN incident_category TEXT CHECK (incident_category IS NULL OR (btrim(incident_category) <> '' AND char_length(incident_category) <= 100)),
    ADD COLUMN affected_systems  TEXT[] CHECK (affected_systems IS NULL OR cardinality(affected_systems) <= 50),
    ADD COLUMN detected_at       TIMESTAMPTZ,
    ADD COLUMN reporter_user_id  UUID;

ALTER TABLE breach_incidents
    ADD CONSTRAINT breach_incidents_reporter_fk FOREIGN KEY (org_id, reporter_user_id) REFERENCES users (org_id, user_id);

-- ── from 0034_audit_log_client_context.sql ──
-- clinical/migrations/0034_audit_log_client_context.sql
--
-- QA-OBS-004: record the client (address + software) on audit rows. `audit_log.ip_address` already exists and is part of the tamper-evidence
-- digest; this migration adds the `user_agent` column next to it and makes it part of the digest TOO, so neither can be rewritten unnoticed.
--
--   * `user_agent TEXT`, nullable, at most 256 characters (CHECK). The application stores only sanitised, bounded text (clinical/request_context.py).
--   * `audit_log_row_canonical()` keeps producing BYTE-IDENTICAL `geper-audit-row/1` text for every row whose `user_agent` IS NULL -- which is
--     every row written before this migration -- so no already-sealed batch, signed anchor or verifier result changes. A row WITH a user_agent
--     hashes as `geper-audit-row/2` (the same fields, then the user_agent). The independent verifier (clinical/audit_anchor.py) does the same.
--   * the audit verifier role may read the new column (it hashes every field it is asked to verify); no other role gains anything, and the
--     append-only triggers already refuse UPDATE/DELETE/TRUNCATE for everyone, so the column cannot be edited after the fact.
--
-- ROLLBACK: clinical/migrations_rollback/0034_audit_log_client_context.rollback.sql (REFUSES while any row carries a user_agent: dropping the
-- column would change the digest of a sealed row and destroy evidence).
--
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = 'public.audit_log'::regclass AND a.attname = 'user_agent' AND a.atttypid = 'text'::regtype AND NOT a.attnotnull AND NOT a.attisdropped)
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.audit_log'::regclass AND conname = 'audit_log_user_agent_bounded')
-- MIGRATION-ASSERT: has_column_privilege('clinical_audit_verifier', 'public.audit_log', 'user_agent', 'SELECT')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_audit_verifier', 'public.audit_log', 'user_agent', 'UPDATE') AND NOT has_column_privilege('clinical_audit_verifier', 'public.audit_log', 'user_agent', 'INSERT')

ALTER TABLE public.audit_log ADD COLUMN user_agent TEXT;
ALTER TABLE public.audit_log ADD CONSTRAINT audit_log_user_agent_bounded CHECK (user_agent IS NULL OR char_length(user_agent) <= 256);

CREATE OR REPLACE FUNCTION public.audit_log_row_canonical(a public.audit_log) RETURNS TEXT
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT CASE WHEN a.user_agent IS NULL THEN 'geper-audit-row/1' ELSE 'geper-audit-row/2' END
        || E'\n' || public.audit_anchor_field(a.log_id::text)
        || E'\n' || public.audit_anchor_field(a.org_id::text)
        || E'\n' || public.audit_anchor_field(a.user_id::text)
        || E'\n' || public.audit_anchor_field(pg_catalog.to_char(a."timestamp" AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
        || E'\n' || public.audit_anchor_field(a.actor_role)
        || E'\n' || public.audit_anchor_field(a.action)
        || E'\n' || public.audit_anchor_field(a.resource_type)
        || E'\n' || public.audit_anchor_field(a.resource_id)
        || E'\n' || public.audit_anchor_field(a.outcome)
        || E'\n' || public.audit_anchor_field(a.details::text)
        || E'\n' || public.audit_anchor_field(a.ip_address::text)
        || CASE WHEN a.user_agent IS NULL THEN '' ELSE E'\n' || public.audit_anchor_field(a.user_agent) END
$$;

GRANT SELECT (user_agent) ON public.audit_log TO clinical_audit_verifier;

-- ── from 0035_sample_qc_failure_is_final.sql ──
-- clinical/migrations/0035_sample_qc_failure_is_final.sql
--
-- QA-BUG-010: a FAILED QC verdict used to be reversible with one ordinary call (`record_qc` simply overwrote the row), so a specimen that failed could
-- be sequenced after a quiet re-click, with the failure left in no record. After this migration:
--
--   * a sample whose `qc_status` is 'failed' is FINAL for the ordinary path. The `samples_failed_qc_is_final` trigger refuses (for every role, the
--     table owner included) any change of its `qc_status`, `qc_reason`, `qc_recorded_by` or `qc_recorded_at` -- the original verdict and its author are
--     never overwritten -- EXCEPT while applying a correction that a SECOND, DIFFERENT person approved (below);
--   * the only way back is a CORRECTION: `sample_qc_correction_requests` (who asks, why, and a frozen copy of the failed verdict being corrected) and
--     `sample_qc_correction_decisions` (a different person approves or rejects, with a reason). Both tables are append-only (no UPDATE / DELETE grant),
--     tenant-bound like every other table, and exactly one decision may exist per request;
--   * the two-person rule is enforced here too, not only in the application: the decision trigger refuses a decider who is the requester or the person
--     who recorded the failure. Which ROLE may decide ('Approver') is the application's gate (`DataAccess.decide_qc_correction`).
--
-- The original failed verdict stays in the request's `original_*` columns for ever; the audit log carries the three events separately
-- (`qc_correction_requested`, `qc_correction_decided`, and the `qc_recorded` row of the first verdict).
--
-- ROLLBACK: clinical/migrations_rollback/0035_sample_qc_failure_is_final.rollback.sql (DESTRUCTIVE for the two correction tables: export them first).
--
-- MIGRATION-ASSERT: to_regclass('sample_qc_correction_requests') IS NOT NULL AND to_regclass('sample_qc_correction_decisions') IS NOT NULL
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.samples'::regclass AND tgname = 'trg_samples_failed_qc_is_final' AND NOT tgisinternal)
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.sample_qc_correction_decisions'::regclass AND tgname = 'trg_qc_decision_two_person' AND NOT tgisinternal)
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('sample_qc_correction_requests', 'sample_qc_correction_decisions') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('sample_qc_correction_requests', 'sample_qc_correction_decisions') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 2

CREATE TABLE sample_qc_correction_requests (
    org_id                UUID        NOT NULL,
    request_id            UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sample_id             UUID        NOT NULL,
    -- the failed verdict being corrected, frozen when the request is made
    original_qc_status    TEXT        NOT NULL CHECK (original_qc_status = 'failed'),
    original_qc_reason    TEXT,
    original_recorded_by  UUID,
    original_recorded_at  TIMESTAMPTZ,
    proposed_qc_status    TEXT        NOT NULL CHECK (proposed_qc_status = 'passed'),
    reason                TEXT        NOT NULL CHECK (btrim(reason) <> '' AND char_length(reason) <= 2000),
    requested_by          UUID        NOT NULL,
    requested_at          TIMESTAMPTZ NOT NULL,

    CONSTRAINT sample_qc_correction_requests_org_unique UNIQUE (org_id, request_id),
    CONSTRAINT sample_qc_correction_requests_sample_fk FOREIGN KEY (org_id, sample_id) REFERENCES samples (org_id, sample_id),
    CONSTRAINT sample_qc_correction_requests_user_fk FOREIGN KEY (org_id, requested_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX sample_qc_correction_requests_by_sample ON sample_qc_correction_requests (org_id, sample_id, requested_at);

CREATE TABLE sample_qc_correction_decisions (
    org_id       UUID        NOT NULL,
    decision_id  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    request_id   UUID        NOT NULL,
    decision     TEXT        NOT NULL CHECK (decision IN ('approved', 'rejected')),
    reason       TEXT        NOT NULL CHECK (btrim(reason) <> '' AND char_length(reason) <= 2000),
    decided_by   UUID        NOT NULL,
    decided_at   TIMESTAMPTZ NOT NULL,

    CONSTRAINT sample_qc_correction_decisions_org_unique UNIQUE (org_id, decision_id),
    CONSTRAINT sample_qc_correction_decisions_one_per_request UNIQUE (request_id),
    CONSTRAINT sample_qc_correction_decisions_request_fk FOREIGN KEY (org_id, request_id) REFERENCES sample_qc_correction_requests (org_id, request_id),
    CONSTRAINT sample_qc_correction_decisions_user_fk FOREIGN KEY (org_id, decided_by) REFERENCES users (org_id, user_id)
);

-- the second person is a different person: not the requester and not the person who recorded the failure
CREATE FUNCTION public.qc_decision_two_person() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    r public.sample_qc_correction_requests%ROWTYPE;
BEGIN
    SELECT * INTO r FROM public.sample_qc_correction_requests WHERE org_id = NEW.org_id AND request_id = NEW.request_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'qc correction decision: no such request' USING ERRCODE = '23503';
    END IF;
    IF NEW.decided_by = r.requested_by OR (r.original_recorded_by IS NOT NULL AND NEW.decided_by = r.original_recorded_by) THEN
        RAISE EXCEPTION 'qc correction decision: the decider must be a different person from the requester and from the person who recorded the failed result' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_qc_decision_two_person BEFORE INSERT ON sample_qc_correction_decisions FOR EACH ROW EXECUTE FUNCTION public.qc_decision_two_person();

-- a failed verdict is final; the one exception is applying a correction that a second person approved (the application names the request in a
-- transaction-local setting, and the trigger checks it against the approved decision, so naming a request does nothing by itself)
CREATE FUNCTION public.samples_failed_qc_is_final() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_request TEXT := pg_catalog.current_setting('geper.qc_correction_request', true);
BEGIN
    IF OLD.qc_status = 'failed'
       AND (NEW.qc_status IS DISTINCT FROM OLD.qc_status OR NEW.qc_reason IS DISTINCT FROM OLD.qc_reason
            OR NEW.qc_recorded_by IS DISTINCT FROM OLD.qc_recorded_by OR NEW.qc_recorded_at IS DISTINCT FROM OLD.qc_recorded_at) THEN
        IF v_request IS NULL OR v_request = '' OR NOT EXISTS (
               SELECT 1
                 FROM public.sample_qc_correction_requests q
                 JOIN public.sample_qc_correction_decisions d ON d.org_id = q.org_id AND d.request_id = q.request_id
                WHERE q.request_id::text = v_request AND q.org_id = OLD.org_id AND q.sample_id = OLD.sample_id
                  AND d.decision = 'approved' AND NEW.qc_status = q.proposed_qc_status
           ) THEN
            RAISE EXCEPTION 'a failed QC result is final: it can only be corrected through an approved correction request (sample %)', OLD.sample_id USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_samples_failed_qc_is_final BEFORE UPDATE ON samples FOR EACH ROW EXECUTE FUNCTION public.samples_failed_qc_is_final();

REVOKE ALL ON sample_qc_correction_requests, sample_qc_correction_decisions FROM PUBLIC;
GRANT SELECT, INSERT ON sample_qc_correction_requests, sample_qc_correction_decisions TO clinical_web, clinical_worker;
GRANT SELECT ON sample_qc_correction_requests, sample_qc_correction_decisions TO clinical_retention;

ALTER TABLE sample_qc_correction_requests  ENABLE ROW LEVEL SECURITY;
ALTER TABLE sample_qc_correction_decisions ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON sample_qc_correction_requests FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON sample_qc_correction_decisions FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON sample_qc_correction_requests FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON sample_qc_correction_decisions FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON sample_qc_correction_requests FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON sample_qc_correction_decisions FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0036_patient_duplicate_decisions.sql ──
-- clinical/migrations/0036_patient_duplicate_decisions.sql
--
-- QA-BUG-002: registering the same person twice (same name, date of birth and sex) silently made two patient rows, and a result or consent could
-- then sit on the wrong one. After this migration the application DETECTS a possible duplicate inside the caller's own organisation and requires
-- an explicit, reasoned, AUDITED decision by the registering clinician before it goes on:
--
--   * `registered_anyway`  the clinician states the person is genuinely different (twins, a re-registration after a data-entry error, ...);
--   * `used_existing`      the clinician states this IS the person already registered, and no new row is made.
--
-- Nothing is merged automatically and nothing is hard-blocked: a legitimate duplicate-looking registration is always possible with a reason.
-- `patient_duplicate_decisions` is the append-only record of each decision (who, when, why, which patients matched); the audit log carries the
-- same event. The matching key is the NORMALISED name (NFKC, case-folded, punctuation removed, whitespace collapsed -- computed by the application)
-- plus date of birth plus sex; no MRN or other identifier is introduced. The supporting index is on (org_id, dob, sex), which is how candidates are
-- found; the name comparison happens on that short list.
--
-- ROLLBACK: clinical/migrations_rollback/0036_patient_duplicate_decisions.rollback.sql (refuses while any decision exists).
--
-- MIGRATION-ASSERT: to_regclass('patient_duplicate_decisions') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('patients_org_dob_sex') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'patient_duplicate_decisions' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'patient_duplicate_decisions' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE INDEX patients_org_dob_sex ON patients (org_id, dob, sex);

CREATE TABLE patient_duplicate_decisions (
    org_id               UUID        NOT NULL,
    decision_id          UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    decision             TEXT        NOT NULL CHECK (decision IN ('registered_anyway', 'used_existing')),
    -- the patient the registration ended up on: the NEW row for 'registered_anyway', the existing one for 'used_existing'
    patient_id           UUID        NOT NULL,
    -- the patients the match found (never empty: a decision exists only because a candidate did)
    matched_patient_ids  UUID[]      NOT NULL CHECK (cardinality(matched_patient_ids) >= 1),
    reason               TEXT        NOT NULL CHECK (btrim(reason) <> '' AND char_length(reason) <= 2000),
    decided_by           UUID        NOT NULL,
    decided_at           TIMESTAMPTZ NOT NULL,

    CONSTRAINT patient_duplicate_decisions_org_unique UNIQUE (org_id, decision_id),
    CONSTRAINT patient_duplicate_decisions_patient_fk FOREIGN KEY (org_id, patient_id) REFERENCES patients (org_id, patient_id),
    CONSTRAINT patient_duplicate_decisions_user_fk FOREIGN KEY (org_id, decided_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX patient_duplicate_decisions_patient ON patient_duplicate_decisions (org_id, patient_id);

REVOKE ALL ON patient_duplicate_decisions FROM PUBLIC;
GRANT SELECT, INSERT ON patient_duplicate_decisions TO clinical_web, clinical_worker;
GRANT SELECT ON patient_duplicate_decisions TO clinical_retention;

ALTER TABLE patient_duplicate_decisions ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON patient_duplicate_decisions FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON patient_duplicate_decisions FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON patient_duplicate_decisions FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0037_organisation_timezone.sql ──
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

-- ── from 0038_idempotent_writes.sql ──
-- clinical/migrations/0038_idempotent_writes.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- BE-019: AN `Idempotency-Key` FOR WRITES THAT A CLIENT MAY RETRY. A client that times out and retries a POST can create the thing twice.
-- With the header, a repeat of the SAME request returns the FIRST result and does nothing more; the same key with a DIFFERENT request is
-- refused. This adds the one table that remembers it. Keys are scoped to one organisation AND one user AND one route.
--
-- WHAT IS STORED: a SHA-256 of the key (never the key), a SHA-256 of the request, the route, the state, and, once finished, the status code
-- and the JSON response of a SUCCESSFUL call. Only routes whose responses carry no clinical content use it (see docs/india_readiness/38).
-- Rows are deleted once they are older than a time to live (an application setting, 24 hours unless changed).
-- TENANT ISOLATION: row-level security as on every other organisation table; the web and worker roles see only the organisation they are bound to.
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: to_regclass('idempotency_keys') IS NOT NULL
-- MIGRATION-ASSERT: (SELECT relrowsecurity FROM pg_class WHERE oid = to_regclass('idempotency_keys'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'idempotency_keys') = 3

CREATE TABLE idempotency_keys (
    org_id         UUID        NOT NULL,
    user_id        UUID        NOT NULL,
    route          TEXT        NOT NULL CHECK (btrim(route) <> '' AND char_length(route) <= 300),
    key_hash       TEXT        NOT NULL CHECK (key_hash ~ '^[0-9a-f]{64}$'),
    request_sha256 TEXT        NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    state          TEXT        NOT NULL CHECK (state IN ('in_progress', 'done')),
    status_code    INTEGER     CHECK (status_code IS NULL OR status_code BETWEEN 200 AND 299),
    response       JSONB,
    created_at     TIMESTAMPTZ NOT NULL,
    completed_at   TIMESTAMPTZ,

    PRIMARY KEY (org_id, user_id, route, key_hash),
    CONSTRAINT idempotency_keys_done_has_response CHECK ((state = 'done') = (status_code IS NOT NULL AND response IS NOT NULL AND completed_at IS NOT NULL)),
    CONSTRAINT idempotency_keys_user_fk FOREIGN KEY (org_id, user_id) REFERENCES users (org_id, user_id)
);
CREATE INDEX idempotency_keys_by_created ON idempotency_keys (org_id, created_at);

REVOKE ALL ON idempotency_keys FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON idempotency_keys TO clinical_web, clinical_worker;

ALTER TABLE idempotency_keys ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON idempotency_keys FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON idempotency_keys FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON idempotency_keys FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0039_order_cancellation_requests.sql ──
-- clinical/migrations/0039_order_cancellation_requests.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- A PATIENT CAN ASK FOR A TEST ORDER TO BE CANCELLED, AND STAFF DECIDE. The request is one more kind of Data Principal request (migration
-- 0027): the same record, the same acknowledged / resolved / rejected history, the same published response period. It adds one kind,
-- `order_cancellation`, and one nullable column, `order_id`, that names the order the patient is asking about. Submitting a request cancels
-- nothing: a member of staff reviews it and, if they agree, cancels the order through the existing staff route and then resolves the request.
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('data_principal_requests') AND attname = 'order_id' AND NOT attisdropped)
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'data_principal_requests_order_matches_kind')

ALTER TABLE data_principal_requests ADD COLUMN order_id UUID;

ALTER TABLE data_principal_requests DROP CONSTRAINT data_principal_requests_kind_check;
ALTER TABLE data_principal_requests ADD CONSTRAINT data_principal_requests_kind_check
    CHECK (kind IN ('grievance', 'access', 'correction', 'erasure', 'consent_withdrawal', 'nomination', 'other', 'order_cancellation'));

-- an order cancellation names its order; no other kind does
ALTER TABLE data_principal_requests ADD CONSTRAINT data_principal_requests_order_matches_kind
    CHECK ((kind = 'order_cancellation') = (order_id IS NOT NULL));
ALTER TABLE data_principal_requests ADD CONSTRAINT data_principal_requests_order_fk
    FOREIGN KEY (org_id, order_id) REFERENCES orders (org_id, order_id);
CREATE INDEX data_principal_requests_by_order ON data_principal_requests (org_id, order_id) WHERE order_id IS NOT NULL;

ALTER TABLE data_principal_request_period_versions DROP CONSTRAINT data_principal_request_period_versions_kind_check;
ALTER TABLE data_principal_request_period_versions ADD CONSTRAINT data_principal_request_period_versions_kind_check
    CHECK (kind IN ('grievance', 'access', 'correction', 'erasure', 'consent_withdrawal', 'nomination', 'other', 'order_cancellation'));
-- ── from 0040_patient_report_summaries.sql ──
-- clinical/migrations/0040_patient_report_summaries.sql
--
-- A PLAIN-LANGUAGE SUMMARY OF A REPORT FOR THE PATIENT (option B1 of docs/india_readiness/50_PATIENT_REPORT_AND_SUMMARY_OPTIONS.md). This migration adds the one table
-- that holds it and changes no behaviour by itself:
--
--   * `patient_report_summaries` -- one SEALED row per report. An Approver seals it (the application builds the text from FIXED sentences and the report's own
--     stored result documents; no free text, no gene name, no classification, no model-written text). `report_content_hash` is the report's `content_hash`
--     AT SEALING, so a summary can only ever be served while it still describes the document that was approved; `body_sha256` is the hash of the sealed body.
--     The row is append-only (no UPDATE or DELETE grant) and there is at most one per report.
--
-- The portal serves a summary only when the deployment switch CLINICAL_PATIENT_SUMMARY_ENABLED is on (default OFF), the report is released to the portal and
-- not withdrawn, and the hashes still match. Switching it on is a clinical and legal decision (Q1-Q4, Q8 of the options paper), not an engineering one.
--
-- ROLLBACK: clinical/migrations_rollback/0040_patient_report_summaries.rollback.sql (refuses while any summary exists).
--
-- MIGRATION-ASSERT: to_regclass('patient_report_summaries') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'patient_report_summaries' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'patient_report_summaries' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE patient_report_summaries (
    org_id               UUID        NOT NULL,
    summary_id           UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    report_id            UUID        NOT NULL,
    template_version     TEXT        NOT NULL CHECK (btrim(template_version) <> '' AND char_length(template_version) <= 64),
    -- reports.content_hash at the moment of sealing (a hex SHA-256); the summary is served only while the report still carries this hash
    report_content_hash  VARCHAR(64) NOT NULL CHECK (report_content_hash ~ '^[0-9a-f]{64}$'),
    body                 JSONB       NOT NULL CHECK (jsonb_typeof(body) = 'object'),
    body_sha256          VARCHAR(64) NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
    sealed_by            UUID        NOT NULL,
    sealed_at            TIMESTAMPTZ NOT NULL,

    CONSTRAINT patient_report_summaries_org_unique UNIQUE (org_id, summary_id),
    CONSTRAINT patient_report_summaries_one_per_report UNIQUE (org_id, report_id),
    CONSTRAINT patient_report_summaries_report_fk FOREIGN KEY (org_id, report_id) REFERENCES reports (org_id, id),
    CONSTRAINT patient_report_summaries_user_fk FOREIGN KEY (org_id, sealed_by) REFERENCES users (org_id, user_id)
);

REVOKE ALL ON patient_report_summaries FROM PUBLIC;
GRANT SELECT, INSERT ON patient_report_summaries TO clinical_web, clinical_worker;
GRANT SELECT ON patient_report_summaries TO clinical_retention;

ALTER TABLE patient_report_summaries ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON patient_report_summaries FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON patient_report_summaries FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON patient_report_summaries FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
-- ── from 0041_order_cancellation_reason.sql ──
-- clinical/migrations/0041_order_cancellation_reason.sql
-- Why an order was cancelled, in the words the hospital chose to record. ADDITIVE: no row changes (every existing cancellation has
-- no reason, and the patient portal says so instead of guessing). The reason is shown to the patient it concerns, so it is
-- written for them, and it can be set only by the cancellation itself and never changed afterwards.
-- ROLLBACK: clinical/migrations_rollback/0041_order_cancellation_reason.rollback.sql
--
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('orders') AND attname = 'cancellation_reason' AND NOT attisdropped)
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'orders', 'cancellation_reason', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'orders', 'order_id', 'UPDATE')

ALTER TABLE orders ADD COLUMN cancellation_reason TEXT
    CONSTRAINT orders_cancellation_reason_length CHECK (cancellation_reason IS NULL OR char_length(btrim(cancellation_reason)) BETWEEN 1 AND 300);
ALTER TABLE orders ADD CONSTRAINT orders_reason_only_when_cancelled CHECK (cancellation_reason IS NULL OR state = 'cancelled');
GRANT UPDATE (cancellation_reason) ON orders TO clinical_web, clinical_worker;

-- The reason is part of the record of the cancellation: once an order is cancelled it is not rewritten.
CREATE OR REPLACE FUNCTION enforce_order_transitions() RETURNS TRIGGER AS $$
DECLARE
    old_rank INTEGER;
    new_rank INTEGER;
BEGIN
    IF NEW.order_id IS DISTINCT FROM OLD.order_id
       OR NEW.org_id IS DISTINCT FROM OLD.org_id
       OR NEW.patient_id IS DISTINCT FROM OLD.patient_id
       OR NEW.test_id IS DISTINCT FROM OLD.test_id
       OR NEW.required_scope IS DISTINCT FROM OLD.required_scope
       OR NEW.consent_id IS DISTINCT FROM OLD.consent_id
       OR NEW.ordered_by IS DISTINCT FROM OLD.ordered_by
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
    THEN
        RAISE EXCEPTION 'orders: identity and provenance columns are immutable (order %)', OLD.order_id;
    END IF;
    IF OLD.state = 'cancelled' AND NEW.cancellation_reason IS DISTINCT FROM OLD.cancellation_reason THEN
        RAISE EXCEPTION 'orders: the reason a cancelled order was cancelled cannot change (order %)', OLD.order_id;
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF OLD.state IN ('reported', 'closed', 'cancelled') THEN
            RAISE EXCEPTION 'orders: a % order cannot change state (order %)', OLD.state, OLD.order_id;
        END IF;
        IF NEW.state <> 'cancelled' THEN
            old_rank := CASE OLD.state WHEN 'draft' THEN 0 WHEN 'placed' THEN 1 WHEN 'sample_awaited' THEN 2 WHEN 'in_progress' THEN 3 ELSE 4 END;
            new_rank := CASE NEW.state WHEN 'draft' THEN 0 WHEN 'placed' THEN 1 WHEN 'sample_awaited' THEN 2 WHEN 'in_progress' THEN 3 ELSE 4 END;
            IF new_rank < old_rank THEN
                RAISE EXCEPTION 'orders: state cannot move backwards, % -> % (order %)', OLD.state, NEW.state, OLD.order_id;
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
-- ── from 0042_patient_login_phone.sql ──
-- clinical/migrations/0042_patient_login_phone.sql
-- A patient's own mobile number for the text-message sign-in code. ADDITIVE and optional: nobody has one until they add it
-- and confirm it with a code sent to it, and the portal works exactly as before without. Only the authenticator reads or
-- writes these columns (column grants below); the request and worker roles never see them.
-- ROLLBACK: clinical/migrations_rollback/0042_patient_login_phone.rollback.sql
--
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('patient_logins') AND attname = 'phone' AND NOT attisdropped)
-- MIGRATION-ASSERT: has_column_privilege('clinical_auth', 'patient_logins', 'phone', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'patient_logins', 'phone', 'SELECT')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'patient_logins', 'phone', 'UPDATE')

ALTER TABLE patient_logins ADD COLUMN phone TEXT
    CONSTRAINT patient_logins_phone_e164 CHECK (phone IS NULL OR phone ~ '^\+[1-9][0-9]{7,14}$');
ALTER TABLE patient_logins ADD COLUMN phone_verified_at TIMESTAMPTZ;
ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_phone_verified_together CHECK ((phone IS NULL) = (phone_verified_at IS NULL));
GRANT SELECT (phone, phone_verified_at), UPDATE (phone, phone_verified_at) ON patient_logins TO clinical_auth;
-- ── from 0043_report_list_index.sql ──
-- clinical/migrations/0043_report_list_index.sql
-- Supports the staff report list (GET /review/reports): an organisation's reports, newest first, paged. ADDITIVE: one ordinary
-- B-tree index, no data change and no grant change. Without it the list sorts every report of the organisation on each page.
-- An operator with a large reports table can build the same index first with CREATE INDEX CONCURRENTLY under this name; the
-- migration then fails on the duplicate name, so drop that prebuilt copy or record the migration by hand after checking it.
-- ROLLBACK: clinical/migrations_rollback/0043_report_list_index.rollback.sql
--
-- MIGRATION-ASSERT: to_regclass('reports_org_created') IS NOT NULL

CREATE INDEX reports_org_created ON reports (org_id, created_at DESC, id DESC);

-- ── from 0044_hospital_directory.sql ──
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

-- ── from 0045_record_provenance.sql ──
-- clinical/migrations/0045_record_provenance.sql
-- Where a record came from: VERIFIED by a person, SYNTHETIC (test data) or REVOKED. ADDITIVE: no row changes, one new table.
-- NOTHING IS VERIFIED BY DEFAULT. No application role writes here; an operator records on the administrative DSN
-- (`python -m clinical.data_provenance`). The public hospital directory (0044) reads it through `_directory_synthetic` so that an
-- organisation marked synthetic is listed only in a database marked clinical.data_environment=non_production.
-- (The old branch also stamped `patient_reports.data_provenance` here; patient-facing reports are not ported, so that column is not.)
-- ROLLBACK: clinical/migrations_rollback/0045_record_provenance.rollback.sql

-- MIGRATION-ASSERT: to_regclass('record_provenance') IS NOT NULL
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'record_provenance', 'INSERT')

CREATE TABLE record_provenance (
    org_id          UUID        NOT NULL,
    id              UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    subject_type    TEXT        NOT NULL CHECK (subject_type IN ('organisation', 'laboratory', 'clinician', 'patient')),
    subject_id      UUID        NOT NULL,
    provenance      TEXT        NOT NULL CHECK (provenance IN ('verified', 'synthetic', 'revoked')),
    facts_sha256    TEXT        CHECK (facts_sha256 ~ '^[0-9a-f]{64}$'),
    method          TEXT        NOT NULL CHECK (char_length(method) BETWEEN 1 AND 200),
    reference       TEXT        NOT NULL CHECK (char_length(reference) BETWEEN 1 AND 200),
    recorded_by     TEXT        NOT NULL CHECK (char_length(recorded_by) BETWEEN 1 AND 120),
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),

    CONSTRAINT fk_record_provenance_org FOREIGN KEY (org_id) REFERENCES organisations (org_id),
    CONSTRAINT record_provenance_verified_covers_facts CHECK ((provenance = 'verified') = (facts_sha256 IS NOT NULL)),
    CONSTRAINT uk_record_provenance_org_id UNIQUE (org_id, id)
);

CREATE INDEX record_provenance_subject ON record_provenance (org_id, subject_type, subject_id, recorded_at DESC);

-- NO application role writes here: the request and background roles only read. An operator records on the administrative DSN.
REVOKE ALL ON record_provenance FROM PUBLIC;
GRANT SELECT ON record_provenance TO clinical_web, clinical_worker;

ALTER TABLE record_provenance ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON record_provenance FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON record_provenance FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON record_provenance FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0046_analysis_requests.sql ──
-- clinical/migrations/0046_analysis_requests.sql
--
-- A LAB ASKS FOR A SAMPLE TO BE ANALYSED (staff UI route 4). One table, `analysis_requests`: a Lab technician or Interpreter records that a
-- QC-passed sample's VCF is ready, and a background sender (geper/api/analysis_request_sender.py) hands it to the Bij AI interpretation
-- service (`POST /interpretations`), then follows it until the service reports the run complete or failed. Recording a request sends nothing
-- by itself; nothing is sent unless the sender is deployed and configured.
--
-- NOT FOR REAL PATIENT DATA YET: where the Bij AI service runs (in India or not, and who operates it) is an open DPDP processor / transfer
-- decision. Until it is recorded, requests are for synthetic data only.
--
-- Rows: `queued` (waiting to be sent, `next_attempt_at` says when), `dispatched` (the service accepted it, `submission_id` is its id),
-- `completed` (the service reported the interpretation, `interpretation_id`), `failed` (refused or out of attempts, `last_error_code`),
-- `cancelled` (the order was cancelled or the consent withdrawn before it was sent). At most one queued or dispatched request per sample.
-- The request and worker roles hold the SAME privileges (this repository's rule: the database separates the credential plane, the application
-- separates who may do what): read, insert, and update of the status columns only. A request's own fields (sample, order, VCF path, assembly,
-- sample name, requester, time) can never be changed, and no row can be deleted. Only the system principal changes a status (DataAccess).
--
-- ROLLBACK: clinical/migrations_rollback/0046_analysis_requests.rollback.sql (refuses while any request exists).
--
-- MIGRATION-ASSERT: to_regclass('analysis_requests') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('analysis_requests_one_active') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'analysis_requests' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'analysis_requests', 'vcf_path', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_worker', 'analysis_requests', 'vcf_path', 'UPDATE')
-- MIGRATION-ASSERT: has_column_privilege('clinical_worker', 'analysis_requests', 'status', 'UPDATE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'analysis_requests' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE analysis_requests (
    org_id            UUID        NOT NULL,
    request_id        UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sample_id         UUID        NOT NULL,
    order_id          UUID        NOT NULL,
    -- the VCF as the lab names it; the Bij AI service checks it lies inside the organisation's approved directory before reading it
    vcf_path          TEXT        NOT NULL CHECK (vcf_path ~ '^/' AND char_length(vcf_path) <= 1024 AND position('/../' IN vcf_path || '/') = 0),
    assembly          TEXT        NOT NULL CHECK (assembly IN ('GRCh37', 'GRCh38')),
    -- the sample name in the VCF header, which the service checks against the file
    sample_ref        TEXT        NOT NULL CHECK (btrim(sample_ref) <> '' AND char_length(sample_ref) <= 256),
    status            TEXT        NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'dispatched', 'completed', 'failed', 'cancelled')),
    attempts          INTEGER     NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at   TIMESTAMPTZ,
    submission_id     TEXT        CHECK (submission_id IS NULL OR char_length(submission_id) <= 128),
    interpretation_id UUID,
    last_error_code   TEXT        CHECK (last_error_code IS NULL OR last_error_code ~ '^[a-z0-9_]{1,64}$'),
    requested_by      UUID        NOT NULL,
    requested_at      TIMESTAMPTZ NOT NULL,
    updated_at        TIMESTAMPTZ NOT NULL,

    CONSTRAINT analysis_requests_org_unique UNIQUE (org_id, request_id),
    CONSTRAINT analysis_requests_sample_fk FOREIGN KEY (org_id, sample_id) REFERENCES samples (org_id, sample_id),
    CONSTRAINT analysis_requests_order_fk FOREIGN KEY (org_id, order_id) REFERENCES orders (org_id, order_id),
    CONSTRAINT analysis_requests_user_fk FOREIGN KEY (org_id, requested_by) REFERENCES users (org_id, user_id),
    CONSTRAINT analysis_requests_dispatched_has_submission CHECK (status NOT IN ('dispatched', 'completed') OR submission_id IS NOT NULL),
    CONSTRAINT analysis_requests_completed_has_interpretation CHECK ((status = 'completed') = (interpretation_id IS NOT NULL)),
    CONSTRAINT analysis_requests_failed_has_reason CHECK (status NOT IN ('failed', 'cancelled') OR last_error_code IS NOT NULL)
);

CREATE UNIQUE INDEX analysis_requests_one_active ON analysis_requests (org_id, sample_id) WHERE status IN ('queued', 'dispatched');
CREATE INDEX analysis_requests_due ON analysis_requests (status, next_attempt_at);
CREATE INDEX analysis_requests_by_sample ON analysis_requests (org_id, sample_id, requested_at DESC);

REVOKE ALL ON analysis_requests FROM PUBLIC;
GRANT SELECT, INSERT ON analysis_requests TO clinical_web, clinical_worker;
GRANT UPDATE (status, attempts, next_attempt_at, submission_id, interpretation_id, last_error_code, updated_at) ON analysis_requests TO clinical_web, clinical_worker;
GRANT SELECT ON analysis_requests TO clinical_retention;

ALTER TABLE analysis_requests ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON analysis_requests FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON analysis_requests FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON analysis_requests FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0047_knowledge_base.sql ──
-- clinical/migrations/0047_knowledge_base.sql
--
-- A HOSPITAL'S OWN KNOWLEDGE BASE FOR SOMA (the staff chatbot), PROTOTYPE. Two tables: `knowledge_documents` (one approved or draft
-- document, such as a sample-handling SOP) and `knowledge_chunks` (its passages, each with a full-text vector and a 1024-dimension
-- embedding from BGE-M3, made on GEPER's own servers). A staff member's search reads only their own organisation's APPROVED documents;
-- the organisation comes from the session, never from the request (RLS `tenant_bound`, as on every org-scoped table).
--
-- NOT FOR PATIENT DATA. A knowledge document is hospital procedure or reference text. Nothing here may hold a patient's name, record or
-- result; the ingestion path (soma-chatbot/scripts/ingest_knowledge.py) is for procedure documents only. Until a pilot hospital is chosen
-- and its documents are reviewed, only synthetic documents are loaded.
--
-- NEEDS THE pgvector EXTENSION. `CREATE EXTENSION vector` needs a role that may create it: pgvector is not marked trusted, so on a
-- self-managed server a DBA (superuser) runs `CREATE EXTENSION vector;` once before this migration, and on managed PostgreSQL the
-- provider's admin role does (scripts/managed_pg_preflight.py checks it is available). The statement below is IF NOT EXISTS, so once the
-- extension is present the migration role needs no extra privilege. The database image must ship pgvector (pgvector 0.5 or later, for HNSW).
--
-- Rows: a document is `draft` when uploaded (Administrator) and `approved` once an Approver has approved it; only `approved` documents are
-- searched. An Administrator REMOVES a document by retiring it (`retired`, with who and when): it leaves search at once, and the row stays
-- for the audit trail, because nothing here is ever deleted. A document's text and its chunks can never be changed, and no row can be deleted: a new version is a new document. The request
-- and worker roles hold the SAME privileges (this repository's rule): read and insert, and update of the document's status, approval and retirement columns only.
--
-- ROLLBACK: clinical/migrations_rollback/0047_knowledge_base.rollback.sql (refuses while any document exists; drops the extension).
--
-- MIGRATION-ASSERT: to_regclass('knowledge_documents') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('knowledge_chunks') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('knowledge_chunks_embedding_hnsw') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('knowledge_chunks_body_tsv') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('knowledge_documents', 'knowledge_chunks') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'knowledge_documents', 'title', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'knowledge_chunks', 'UPDATE')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'knowledge_documents', 'status', 'UPDATE')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'knowledge_documents', 'retired_at', 'UPDATE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('knowledge_documents', 'knowledge_chunks') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 2

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE knowledge_documents (
    org_id          UUID        NOT NULL,
    document_id     UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    title           TEXT        NOT NULL CHECK (btrim(title) <> '' AND char_length(title) <= 300),
    -- where the document comes from, as the hospital names it ("Hospital SOP", "Lab manual")
    source_label    TEXT        NOT NULL CHECK (btrim(source_label) <> '' AND char_length(source_label) <= 200),
    version_label   TEXT        NOT NULL CHECK (btrim(version_label) <> '' AND char_length(version_label) <= 100),
    language        TEXT        NOT NULL CHECK (language IN ('en', 'hi')),
    status          TEXT        NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved', 'retired')),
    chunk_count     INTEGER     NOT NULL CHECK (chunk_count BETWEEN 1 AND 200),
    uploaded_by     UUID        NOT NULL,
    uploaded_at     TIMESTAMPTZ NOT NULL,
    approved_by     UUID,
    approved_at     TIMESTAMPTZ,
    retired_by      UUID,
    retired_at      TIMESTAMPTZ,

    CONSTRAINT knowledge_documents_org_unique UNIQUE (org_id, document_id),
    CONSTRAINT knowledge_documents_uploader_fk FOREIGN KEY (org_id, uploaded_by) REFERENCES users (org_id, user_id),
    CONSTRAINT knowledge_documents_approver_fk FOREIGN KEY (org_id, approved_by) REFERENCES users (org_id, user_id),
    CONSTRAINT knowledge_documents_retirer_fk FOREIGN KEY (org_id, retired_by) REFERENCES users (org_id, user_id),
    -- an approval is whole or absent, and an approved document has one; a retired document may or may not have been approved first
    CONSTRAINT knowledge_documents_approval_complete CHECK ((approved_by IS NULL) = (approved_at IS NULL) AND (status <> 'approved' OR approved_by IS NOT NULL)),
    CONSTRAINT knowledge_documents_retirement_complete CHECK ((status = 'retired') = (retired_by IS NOT NULL AND retired_at IS NOT NULL))
);

CREATE INDEX knowledge_documents_by_status ON knowledge_documents (org_id, status, uploaded_at DESC);

CREATE TABLE knowledge_chunks (
    org_id          UUID        NOT NULL,
    chunk_id        UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    document_id     UUID        NOT NULL,
    chunk_index     INTEGER     NOT NULL CHECK (chunk_index >= 0 AND chunk_index < 200),
    heading         TEXT        CHECK (heading IS NULL OR char_length(heading) <= 500),
    body            TEXT        NOT NULL CHECK (btrim(body) <> '' AND char_length(body) <= 4000),
    -- 'simple' (no stemming) works the same for English and Hindi text; an English stemmer is a later tuning step
    body_tsv        TSVECTOR    GENERATED ALWAYS AS (to_tsvector('simple'::regconfig, coalesce(heading, '') || ' ' || body)) STORED,
    embedding       vector(1024) NOT NULL,

    CONSTRAINT knowledge_chunks_org_unique UNIQUE (org_id, chunk_id),
    CONSTRAINT knowledge_chunks_position_unique UNIQUE (document_id, chunk_index),
    CONSTRAINT knowledge_chunks_document_fk FOREIGN KEY (org_id, document_id) REFERENCES knowledge_documents (org_id, document_id)
);

CREATE INDEX knowledge_chunks_body_tsv ON knowledge_chunks USING gin (body_tsv);
CREATE INDEX knowledge_chunks_embedding_hnsw ON knowledge_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX knowledge_chunks_by_document ON knowledge_chunks (org_id, document_id, chunk_index);

REVOKE ALL ON knowledge_documents FROM PUBLIC;
REVOKE ALL ON knowledge_chunks FROM PUBLIC;
GRANT SELECT, INSERT ON knowledge_documents TO clinical_web, clinical_worker;
GRANT UPDATE (status, approved_by, approved_at, retired_by, retired_at) ON knowledge_documents TO clinical_web, clinical_worker;
GRANT SELECT, INSERT ON knowledge_chunks TO clinical_web, clinical_worker;
GRANT SELECT ON knowledge_documents TO clinical_retention;
GRANT SELECT ON knowledge_chunks TO clinical_retention;

ALTER TABLE knowledge_documents ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON knowledge_documents FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON knowledge_documents FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON knowledge_documents FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

ALTER TABLE knowledge_chunks ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON knowledge_chunks FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON knowledge_chunks FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON knowledge_chunks FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
-- ── from 0048_patient_detail_changes.sql ──
-- clinical/migrations/0048_patient_detail_changes.sql
--
-- STAFF CORRECT A PATIENT'S DETAILS (name, date of birth, sex). One table, `patient_detail_changes`: each correction an Orderer makes is
-- recorded with the details before and after, the reason given, who made it and when. The audit log names the patient and the fields that
-- changed but never the values (founder decision AUTH-07), so this table is where the earlier values are kept.
--
-- INSERT-ONLY: the request and background roles may read and insert, and no role may update or delete a row. The `patients` row itself is
-- updated in place by `DataAccess.update_patient_details` (clinical_app already holds UPDATE on `patients`).
--
-- ROLLBACK: clinical/migrations_rollback/0048_patient_detail_changes.rollback.sql (refuses while any change is recorded).
--
-- MIGRATION-ASSERT: to_regclass('patient_detail_changes') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'patient_detail_changes' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'patient_detail_changes', 'INSERT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'patient_detail_changes' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE patient_detail_changes (
    org_id          UUID        NOT NULL,
    change_id       UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    patient_id      UUID        NOT NULL,
    previous_name   TEXT        NOT NULL,
    previous_dob    DATE        NOT NULL,
    previous_sex    TEXT        NOT NULL,
    new_name        TEXT        NOT NULL,
    new_dob         DATE        NOT NULL,
    new_sex         TEXT        NOT NULL,
    reason          TEXT        NOT NULL CHECK (btrim(reason) <> '' AND char_length(reason) <= 1000),
    changed_by      UUID        NOT NULL,
    changed_at      TIMESTAMPTZ NOT NULL,

    CONSTRAINT patient_detail_changes_org_unique UNIQUE (org_id, change_id),
    CONSTRAINT patient_detail_changes_patient_fk FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT patient_detail_changes_user_fk FOREIGN KEY (org_id, changed_by) REFERENCES users (org_id, user_id),
    CONSTRAINT patient_detail_changes_something_changed CHECK (
        previous_name IS DISTINCT FROM new_name OR previous_dob IS DISTINCT FROM new_dob OR previous_sex IS DISTINCT FROM new_sex
    )
);

CREATE INDEX patient_detail_changes_by_patient ON patient_detail_changes (org_id, patient_id, changed_at DESC);

REVOKE ALL ON patient_detail_changes FROM PUBLIC;
GRANT SELECT, INSERT ON patient_detail_changes TO clinical_web, clinical_worker;
GRANT SELECT ON patient_detail_changes TO clinical_retention;

ALTER TABLE patient_detail_changes ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON patient_detail_changes FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON patient_detail_changes FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON patient_detail_changes FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
-- ── from 0049_support_tickets.sql ──
-- clinical/migrations/0049_support_tickets.sql
--
-- GEPER SUPPORT TICKETS. A hospital's Administrator raises a ticket with GEPER when something is wrong (`/admin/support/*` on the tenant
-- staff API), and GEPER's own staff, the platform operators, work it from the platform plane
-- (`/platform/support/*`, clinical/platform_app.py). Three tables, all organisation-scoped like every other table:
--   * `support_tickets`             one row per ticket: subject, category, priority, description, status, who raised it, the GEPER assignee;
--   * `support_ticket_messages`     the thread: replies from either side and every status change, with who and when;
--   * `support_ticket_attachments`  at most ONE small attachment per ticket (a screenshot or a log, 2 MB at most), kept in the database so
--                                   the offline on-site install needs no object store.
--
-- THE HOSPITAL SIDE (`clinical_web`, `clinical_worker`) reads and inserts its own organisation's rows (row-level security, the three usual
-- policies) and may change only a ticket's status columns; no row is ever deleted. Which status a hospital may set (close, reopen within a
-- window) is the application's rule (clinical/support_tickets.py, DataAccess).
--
-- THE PLATFORM SIDE (`clinical_platform`) holds NO privilege on any of the three tables (asserted below) and none on any clinical table. It
-- reaches tickets only through the `platform_support_*` SECURITY DEFINER functions, each of which requires the bound, active operator
-- (`_platform_operator()`), touches the three support tables and the organisation's name only, and writes its own audit row
-- (`_platform_audit`, actor_role 'PlatformOperator') with no ticket text in it. Working a ticket gives an operator no access to any patient,
-- order, sample or report.
--
-- SUPPORT ACCESS (`support_access_grants`). GEPER support has NO standing view of any hospital. When a ticket needs it, the hospital's
-- Administrator presses "Allow support access" on THAT ticket: one grant, for a few hours (the application's setting, 1 to 24 hours), which the
-- Administrator can end at any time and which ends by itself when it expires or the ticket is closed. While a grant is live, any active operator
-- can READ three things of that one hospital through `platform_support_access_*`: its settings (the organisation's profile), its staff accounts
-- (name, email, roles, disabled, locked, MFA enrolled; never a password, TOTP secret or code) and its error log (the audit rows whose outcome
-- is not `success`: when, which action, which kind of record, the outcome and the actor's role; never the record's id, the details or the
-- address). Nothing else: no function here reads a patient, order, sample, report, consent or interpretation table, and the platform role holds
-- no privilege on any of them, grant or no grant. Every read writes an audit row in the hospital's trail naming the ticket, the grant and the
-- operator; the grant and its end are audited on the hospital side (DataAccess).
--
-- PATIENT DATA. Tickets are not meant to hold patient data; the API shows a warning and the description is free text the database does not
-- inspect. The audit rows never carry a subject, description, reply or file name.
--
-- ROLLBACK: clinical/migrations_rollback/0049_support_tickets.rollback.sql (refuses while any ticket or grant exists).
--
-- MIGRATION-ASSERT: to_regclass('support_tickets') IS NOT NULL AND to_regclass('support_ticket_messages') IS NOT NULL AND to_regclass('support_ticket_attachments') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('support_tickets', 'support_ticket_messages', 'support_ticket_attachments') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'support_tickets', 'INSERT') AND has_table_privilege('clinical_web', 'support_ticket_messages', 'INSERT') AND has_table_privilege('clinical_web', 'support_ticket_attachments', 'INSERT')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'support_tickets', 'status', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'support_tickets', 'assigned_operator_id', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'support_tickets', 'description', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_platform', 'support_tickets', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'support_ticket_messages', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'support_ticket_attachments', 'SELECT')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_reply(uuid,text)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_reply(uuid,text)', 'EXECUTE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('support_tickets', 'support_ticket_messages', 'support_ticket_attachments') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 3
-- MIGRATION-ASSERT: to_regclass('support_access_grants') IS NOT NULL AND NOT has_any_column_privilege('clinical_platform', 'support_access_grants', 'SELECT') AND has_table_privilege('clinical_web', 'support_access_grants', 'INSERT') AND NOT has_table_privilege('clinical_web', 'support_access_grants', 'DELETE') AND has_column_privilege('clinical_web', 'support_access_grants', 'ended_at', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'support_access_grants', 'expires_at', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_platform', 'patients', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'reports', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'samples', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'users', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'audit_log', 'SELECT')

CREATE TABLE support_tickets (
    org_id                UUID        NOT NULL,
    ticket_id             UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    subject               TEXT        NOT NULL CHECK (btrim(subject) <> '' AND char_length(subject) <= 200),
    category              TEXT        NOT NULL CHECK (category IN ('sign_in_or_access', 'reports', 'lab_or_samples', 'analysis', 'integration', 'performance', 'other')),
    priority              TEXT        NOT NULL CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    description           TEXT        NOT NULL CHECK (btrim(description) <> '' AND char_length(description) <= 10000),
    status                TEXT        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed')),
    created_by            UUID        NOT NULL,
    -- the raiser's name as it was when the ticket was raised (GEPER's console cannot read `users`)
    created_by_name       TEXT        CHECK (char_length(created_by_name) <= 200),
    created_at            TIMESTAMPTZ NOT NULL,
    updated_at            TIMESTAMPTZ NOT NULL,
    status_changed_at     TIMESTAMPTZ NOT NULL,
    -- the GEPER operator working the ticket, and their display name as it was when assigned (the hospital cannot read `platform_operators`)
    assigned_operator_id  UUID        REFERENCES platform_operators (operator_id),
    assigned_name         TEXT        CHECK (char_length(assigned_name) <= 200),
    assigned_at           TIMESTAMPTZ,

    CONSTRAINT support_tickets_org_unique UNIQUE (org_id, ticket_id),
    CONSTRAINT support_tickets_created_by_fk FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT support_tickets_assignment_whole CHECK ((assigned_operator_id IS NULL) = (assigned_at IS NULL))
);

CREATE INDEX support_tickets_by_org ON support_tickets (org_id, updated_at DESC);
CREATE INDEX support_tickets_by_status ON support_tickets (status, updated_at DESC);

CREATE TABLE support_ticket_messages (
    org_id              UUID        NOT NULL,
    message_id          UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    ticket_id           UUID        NOT NULL,
    kind                TEXT        NOT NULL CHECK (kind IN ('reply', 'status_change')),
    body                TEXT        CHECK (btrim(body) <> '' AND char_length(body) <= 10000),
    from_status         TEXT        CHECK (from_status IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed')),
    to_status           TEXT        CHECK (to_status IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed')),
    author_kind         TEXT        NOT NULL CHECK (author_kind IN ('hospital', 'geper')),
    author_user_id      UUID,
    author_operator_id  UUID        REFERENCES platform_operators (operator_id),
    author_name         TEXT        CHECK (char_length(author_name) <= 200),
    created_at          TIMESTAMPTZ NOT NULL,

    CONSTRAINT support_ticket_messages_ticket_fk FOREIGN KEY (org_id, ticket_id) REFERENCES support_tickets (org_id, ticket_id),
    CONSTRAINT support_ticket_messages_author_fk FOREIGN KEY (org_id, author_user_id) REFERENCES users (org_id, user_id),
    CONSTRAINT support_ticket_messages_author_whole CHECK (
        (author_kind = 'hospital' AND author_user_id IS NOT NULL AND author_operator_id IS NULL)
        OR (author_kind = 'geper' AND author_operator_id IS NOT NULL AND author_user_id IS NULL)),
    CONSTRAINT support_ticket_messages_kind_whole CHECK (
        (kind = 'reply' AND body IS NOT NULL AND from_status IS NULL AND to_status IS NULL)
        OR (kind = 'status_change' AND body IS NULL AND from_status IS NOT NULL AND to_status IS NOT NULL AND from_status <> to_status))
);

CREATE INDEX support_ticket_messages_by_ticket ON support_ticket_messages (org_id, ticket_id, created_at);

CREATE TABLE support_ticket_attachments (
    org_id          UUID        NOT NULL,
    attachment_id   UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    ticket_id       UUID        NOT NULL,
    file_name       TEXT        NOT NULL CHECK (btrim(file_name) <> '' AND char_length(file_name) <= 200),
    content_type    TEXT        NOT NULL CHECK (content_type IN ('image/png', 'image/jpeg', 'text/plain')),
    size_bytes      INTEGER     NOT NULL CHECK (size_bytes BETWEEN 1 AND 2097152),
    content         BYTEA       NOT NULL CHECK (octet_length(content) BETWEEN 1 AND 2097152),
    uploaded_by     UUID        NOT NULL,
    uploaded_at     TIMESTAMPTZ NOT NULL,

    CONSTRAINT support_ticket_attachments_one_per_ticket UNIQUE (org_id, ticket_id),
    CONSTRAINT support_ticket_attachments_ticket_fk FOREIGN KEY (org_id, ticket_id) REFERENCES support_tickets (org_id, ticket_id),
    CONSTRAINT support_ticket_attachments_uploaded_by_fk FOREIGN KEY (org_id, uploaded_by) REFERENCES users (org_id, user_id)
);

REVOKE ALL ON support_tickets FROM PUBLIC;
REVOKE ALL ON support_ticket_messages FROM PUBLIC;
REVOKE ALL ON support_ticket_attachments FROM PUBLIC;
GRANT SELECT, INSERT ON support_tickets TO clinical_web, clinical_worker;
GRANT UPDATE (status, updated_at, status_changed_at) ON support_tickets TO clinical_web, clinical_worker;
GRANT SELECT, INSERT ON support_ticket_messages TO clinical_web, clinical_worker;
GRANT SELECT, INSERT ON support_ticket_attachments TO clinical_web, clinical_worker;
GRANT SELECT ON support_tickets TO clinical_retention;
GRANT SELECT ON support_ticket_messages TO clinical_retention;
GRANT SELECT ON support_ticket_attachments TO clinical_retention;

ALTER TABLE support_tickets ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON support_tickets FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON support_tickets FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON support_tickets FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
ALTER TABLE support_ticket_messages ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON support_ticket_messages FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON support_ticket_messages FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON support_ticket_messages FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
ALTER TABLE support_ticket_attachments ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON support_ticket_attachments FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON support_ticket_attachments FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON support_ticket_attachments FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── support access: the hospital lets GEPER look, on one ticket, for a few hours ───────────────────────────────────────────────

CREATE TABLE support_access_grants (
    org_id           UUID        NOT NULL,
    grant_id         UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    ticket_id        UUID        NOT NULL,
    granted_by       UUID        NOT NULL,
    -- the Administrator's name as it was when they granted it (GEPER's console cannot read `users`)
    granted_by_name  TEXT        CHECK (char_length(granted_by_name) <= 200),
    granted_at       TIMESTAMPTZ NOT NULL,
    expires_at       TIMESTAMPTZ NOT NULL,
    -- NULL while the grant runs to its expiry; set when the Administrator ends it or the ticket is closed
    ended_at         TIMESTAMPTZ,
    ended_by_kind    TEXT        CHECK (ended_by_kind IN ('hospital', 'geper')),
    ended_by_user    UUID,
    end_reason       TEXT        CHECK (end_reason IN ('revoked', 'ticket_closed')),

    CONSTRAINT support_access_grants_ticket_fk FOREIGN KEY (org_id, ticket_id) REFERENCES support_tickets (org_id, ticket_id),
    CONSTRAINT support_access_grants_granted_by_fk FOREIGN KEY (org_id, granted_by) REFERENCES users (org_id, user_id),
    CONSTRAINT support_access_grants_window CHECK (expires_at > granted_at AND expires_at <= granted_at + interval '24 hours'),
    CONSTRAINT support_access_grants_end_whole CHECK ((ended_at IS NULL) = (end_reason IS NULL) AND (ended_at IS NULL) = (ended_by_kind IS NULL))
);

CREATE INDEX support_access_grants_by_ticket ON support_access_grants (ticket_id, granted_at DESC);

GRANT SELECT, INSERT ON support_access_grants TO clinical_web, clinical_worker;
GRANT UPDATE (ended_at, ended_by_kind, ended_by_user, end_reason) ON support_access_grants TO clinical_web, clinical_worker;
GRANT SELECT ON support_access_grants TO clinical_retention;

ALTER TABLE support_access_grants ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON support_access_grants FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON support_access_grants FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON support_access_grants FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── internal helpers (no role may execute them) ──────────────────────────────────────────────────────────────────────────────

-- What an operator reads back about one ticket: its fields, the organisation's name, the attachment's description (never its bytes) and the
-- whole thread, oldest first. NULL for an unknown ticket.
CREATE FUNCTION public._support_ticket_view(p_ticket UUID) RETURNS JSONB
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT pg_catalog.jsonb_build_object(
               'ticket_id', t.ticket_id, 'org_id', t.org_id, 'organisation_name', o.name,
               'subject', t.subject, 'category', t.category, 'priority', t.priority, 'description', t.description, 'status', t.status,
               'created_by_name', t.created_by_name, 'created_at', t.created_at, 'updated_at', t.updated_at,
               'status_changed_at', t.status_changed_at, 'assigned_operator_id', t.assigned_operator_id,
               'assigned_name', t.assigned_name, 'assigned_at', t.assigned_at,
               -- for the email after a GEPER reply or status change (clinical/support_mail.py), never answered to the operator: the address
               -- of the Administrator who raised the ticket, while that account is enabled
               'notify_email', (SELECT u.email FROM public.users u WHERE u.org_id = t.org_id AND u.user_id = t.created_by AND NOT u.disabled),
               -- the live support-access grant on this ticket, or null (what the operator may open, and until when)
               'support_access', (SELECT pg_catalog.jsonb_build_object('grant_id', g.grant_id, 'granted_by_name', g.granted_by_name,
                                                                       'granted_at', g.granted_at, 'expires_at', g.expires_at)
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
                                         'author_name', m.author_name, 'created_at', m.created_at) ORDER BY m.created_at, (m.kind = 'status_change'), m.message_id)
                                       FROM public.support_ticket_messages m WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id),
                                    '[]'::jsonb))
      FROM public.support_tickets t JOIN public.organisations o ON o.org_id = t.org_id
     WHERE t.ticket_id = p_ticket
$$;

-- The live grant on one ticket (not ended, not expired), or 42501 `support_access_not_granted`; P0002 for an unknown ticket. The ONE gate of
-- every `platform_support_access_*` read.
CREATE FUNCTION public._support_access_grant(p_ticket UUID) RETURNS public.support_access_grants
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE g public.support_access_grants;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.support_tickets t WHERE t.ticket_id = p_ticket) THEN
        RAISE EXCEPTION 'no such ticket' USING ERRCODE = 'P0002';
    END IF;
    SELECT * INTO g FROM public.support_access_grants x
     WHERE x.ticket_id = p_ticket AND x.ended_at IS NULL AND x.expires_at > pg_catalog.clock_timestamp()
     ORDER BY x.granted_at DESC LIMIT 1;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'support_access_not_granted: the hospital has not allowed support access on this ticket' USING ERRCODE = '42501';
    END IF;
    RETURN g;
END;
$$;

-- lock one ticket for a change, or P0002 (an unknown ticket)
CREATE FUNCTION public._support_lock(p_ticket UUID) RETURNS public.support_tickets
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE r public.support_tickets;
BEGIN
    SELECT * INTO r FROM public.support_tickets t WHERE t.ticket_id = p_ticket FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such ticket' USING ERRCODE = 'P0002';
    END IF;
    RETURN r;
END;
$$;

-- ── the operator plane (any ACTIVE operator: GEPER's support staff are the platform operators) ───────────────────────────────────

-- Tickets of EVERY hospital, most recently changed first, filtered by status, organisation and assignee (`p_unassigned` = only tickets
-- nobody is working). A list read: no audit row (opening one ticket writes one).
CREATE FUNCTION public.platform_support_list(
    p_status TEXT, p_org UUID, p_assignee UUID, p_unassigned BOOLEAN, p_limit INTEGER, p_offset INTEGER
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF p_status IS NOT NULL AND p_status NOT IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed') THEN
        RAISE EXCEPTION 'invalid_support_status: unknown status' USING ERRCODE = '22023';
    END IF;
    SELECT COALESCE(pg_catalog.jsonb_agg(s.item ORDER BY s.updated_at DESC, s.ticket_id), '[]'::jsonb) INTO v FROM (
        SELECT t.updated_at, t.ticket_id, pg_catalog.jsonb_build_object(
                   'ticket_id', t.ticket_id, 'org_id', t.org_id, 'organisation_name', o.name, 'subject', t.subject,
                   'category', t.category, 'priority', t.priority, 'status', t.status, 'created_by_name', t.created_by_name,
                   'created_at', t.created_at, 'updated_at', t.updated_at, 'status_changed_at', t.status_changed_at,
                   'assigned_operator_id', t.assigned_operator_id, 'assigned_name', t.assigned_name,
                   'has_attachment', EXISTS (SELECT 1 FROM public.support_ticket_attachments x WHERE x.org_id = t.org_id AND x.ticket_id = t.ticket_id),
                   'reply_count', (SELECT pg_catalog.count(*) FROM public.support_ticket_messages m
                                    WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id AND m.kind = 'reply')) AS item
          FROM public.support_tickets t JOIN public.organisations o ON o.org_id = t.org_id
         WHERE (p_status IS NULL OR t.status = p_status)
           AND (p_org IS NULL OR t.org_id = p_org)
           AND (p_assignee IS NULL OR t.assigned_operator_id = p_assignee)
           AND (p_unassigned IS NOT TRUE OR t.assigned_operator_id IS NULL)
         ORDER BY t.updated_at DESC, t.ticket_id
         LIMIT LEAST(GREATEST(COALESCE(p_limit, 50), 1), 200) OFFSET LEAST(GREATEST(COALESCE(p_offset, 0), 0), 1000000)
    ) s;
    RETURN v;
END;
$$;

CREATE FUNCTION public.platform_support_get(p_ticket UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    v := public._support_ticket_view(p_ticket);
    IF v IS NULL THEN
        RAISE EXCEPTION 'no such ticket' USING ERRCODE = 'P0002';
    END IF;
    PERFORM public._platform_audit((v ->> 'org_id')::uuid, a.operator_id, 'PlatformOperator', 'support_ticket_viewed', 'support_ticket',
                                   p_ticket::text, 'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator'), NULL);
    RETURN v;
END;
$$;

CREATE FUNCTION public.platform_support_attachment(p_ticket UUID) RETURNS TABLE (file_name TEXT, content_type TEXT, content BYTEA)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE a RECORD; r public.support_ticket_attachments;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    SELECT * INTO r FROM public.support_ticket_attachments x WHERE x.ticket_id = p_ticket;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such attachment' USING ERRCODE = 'P0002';
    END IF;
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_attachment_read', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'content_type', r.content_type,
                                                                            'size_bytes', r.size_bytes), NULL);
    RETURN QUERY SELECT r.file_name, r.content_type, r.content;
END;
$$;

-- Assign the ticket to an ACTIVE operator (any operator may pick a ticket up or hand it on), or to nobody (p_assignee NULL).
CREATE FUNCTION public.platform_support_assign(p_ticket UUID, p_assignee UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_name TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    r := public._support_lock(p_ticket);
    IF p_assignee IS NOT NULL THEN
        SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = p_assignee AND o.status = 'active';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'invalid_assignee: not an active operator' USING ERRCODE = '22023';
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

-- A reply from GEPER, on any status but `closed` (a reply while `waiting_on_hospital` is fine and changes nothing else).
CREATE FUNCTION public.platform_support_reply(p_ticket UUID, p_body TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_body TEXT := pg_catalog.btrim(p_body); v_name TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- GEPER may set ANY status (closing included); the change is written to the thread with who and when.
CREATE FUNCTION public.platform_support_set_status(p_ticket UUID, p_status TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_name TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF p_status IS NULL OR p_status NOT IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed') THEN
        RAISE EXCEPTION 'invalid_support_status: unknown status' USING ERRCODE = '22023';
    END IF;
    r := public._support_lock(p_ticket);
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

-- ── support access reads (any ACTIVE operator, and ONLY while the hospital's grant on that ticket is live) ─────────────────────────
-- Each read: the bound operator, the live grant (`_support_access_grant`), the hospital of THAT ticket only, and one audit row in the
-- hospital's trail (`support_access_*_read`, with the ticket, the grant and the operator). Read only: nothing here changes the hospital.

-- The hospital's settings: the organisation's own profile (no patient, staff or report data).
CREATE FUNCTION public.platform_support_access_settings(p_ticket UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- The hospital's staff accounts: who, which roles, and the state support is asked about (disabled, locked, MFA, password reset due).
-- Never a password hash, TOTP secret, backup code, registration number or session.
CREATE FUNCTION public.platform_support_access_users(p_ticket UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

-- The hospital's error log: its audit rows whose outcome is not `success`, newest first (at most p_limit, 1 to 500, from the last p_days, 1 to
-- 30). Only when, which action, which kind of record, the outcome and the actor's role: never the record's id, the details, the user or the
-- address, which can name a patient or a sample.
CREATE FUNCTION public.platform_support_access_errors(p_ticket UUID, p_days INTEGER, p_limit INTEGER) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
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

REVOKE ALL ON FUNCTION public._support_access_grant(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_access_settings(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_access_users(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_access_errors(UUID, INTEGER, INTEGER) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.platform_support_access_settings(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_access_users(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_access_errors(UUID, INTEGER, INTEGER) TO clinical_platform;

REVOKE ALL ON FUNCTION public._support_ticket_view(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public._support_lock(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_list(TEXT, UUID, UUID, BOOLEAN, INTEGER, INTEGER) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_get(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_attachment(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_assign(UUID, UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_reply(UUID, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_set_status(UUID, TEXT) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.platform_support_list(TEXT, UUID, UUID, BOOLEAN, INTEGER, INTEGER) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_get(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_attachment(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_assign(UUID, UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_reply(UUID, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_set_status(UUID, TEXT) TO clinical_platform;

-- ── from 0050_support_ticket_files.sql ──
-- clinical/migrations/0050_support_ticket_files.sql
-- GEPER support tickets for hospitals that run GEPER on their own servers with no live link to GEPER (follows 0049).
--
-- Such a hospital raises the ticket on its own server; its Administrator exports it as a signed file (clinical/support_exchange.py) and
-- emails it to GEPER support, and an operator imports it here. GEPER's answer goes back the same way as a signed reply file. This server
-- holds neither the hospital's users nor (on the hospital's side) GEPER's operators, so an imported ticket has no `created_by` and an
-- imported message is known by its author's name only. A ticket raised on this server is never changed by a file.
--
-- ROLLBACK: clinical/migrations_rollback/0050_support_ticket_files.rollback.sql (refuses while any imported ticket or message exists).
--
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.support_tickets'::regclass AND attname = 'imported_at' AND NOT attisdropped) AND EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.support_ticket_messages'::regclass AND attname = 'imported' AND NOT attisdropped)
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'support_tickets_raiser_known')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_import(jsonb,jsonb)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_import(jsonb,jsonb)', 'EXECUTE')

-- the hospital user who raised it; NULL only on a ticket copied in from an offline hospital's file (`imported_at`)
ALTER TABLE support_tickets ALTER COLUMN created_by DROP NOT NULL;
-- when a ticket raised on an offline hospital's own server was first imported here; NULL for a ticket raised on this server
ALTER TABLE support_tickets ADD COLUMN imported_at TIMESTAMPTZ;
ALTER TABLE support_tickets ADD CONSTRAINT support_tickets_raiser_known CHECK (created_by IS NOT NULL OR imported_at IS NOT NULL);

-- copied in from the other side's signed file: the author is known by name only
ALTER TABLE support_ticket_messages ADD COLUMN imported BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE support_ticket_messages DROP CONSTRAINT support_ticket_messages_author_whole;
ALTER TABLE support_ticket_messages ADD CONSTRAINT support_ticket_messages_author_whole CHECK (
    (author_kind = 'hospital' AND (author_user_id IS NOT NULL OR imported) AND author_operator_id IS NULL)
    OR (author_kind = 'geper' AND (author_operator_id IS NOT NULL OR imported) AND author_user_id IS NULL));

-- the ticket view and the list now say which tickets and messages came from a file (grants and ownership are kept by CREATE OR REPLACE)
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
               -- the live support-access grant on this ticket, or null (what the operator may open, and until when)
               'support_access', (SELECT pg_catalog.jsonb_build_object('grant_id', g.grant_id, 'granted_by_name', g.granted_by_name,
                                                                       'granted_at', g.granted_at, 'expires_at', g.expires_at)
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
                                    '[]'::jsonb))
      FROM public.support_tickets t JOIN public.organisations o ON o.org_id = t.org_id
     WHERE t.ticket_id = p_ticket
$$;

CREATE OR REPLACE FUNCTION public.platform_support_list(
    p_status TEXT, p_org UUID, p_assignee UUID, p_unassigned BOOLEAN, p_limit INTEGER, p_offset INTEGER
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF p_status IS NOT NULL AND p_status NOT IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed') THEN
        RAISE EXCEPTION 'invalid_support_status: unknown status' USING ERRCODE = '22023';
    END IF;
    SELECT COALESCE(pg_catalog.jsonb_agg(s.item ORDER BY s.updated_at DESC, s.ticket_id), '[]'::jsonb) INTO v FROM (
        SELECT t.updated_at, t.ticket_id, pg_catalog.jsonb_build_object(
                   'ticket_id', t.ticket_id, 'org_id', t.org_id, 'organisation_name', o.name, 'subject', t.subject,
                   'category', t.category, 'priority', t.priority, 'status', t.status, 'created_by_name', t.created_by_name,
                   'created_at', t.created_at, 'updated_at', t.updated_at, 'status_changed_at', t.status_changed_at,
                   'assigned_operator_id', t.assigned_operator_id, 'assigned_name', t.assigned_name, 'imported_at', t.imported_at,
                   'has_attachment', EXISTS (SELECT 1 FROM public.support_ticket_attachments x WHERE x.org_id = t.org_id AND x.ticket_id = t.ticket_id),
                   'reply_count', (SELECT pg_catalog.count(*) FROM public.support_ticket_messages m
                                    WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id AND m.kind = 'reply')) AS item
          FROM public.support_tickets t JOIN public.organisations o ON o.org_id = t.org_id
         WHERE (p_status IS NULL OR t.status = p_status)
           AND (p_org IS NULL OR t.org_id = p_org)
           AND (p_assignee IS NULL OR t.assigned_operator_id = p_assignee)
           AND (p_unassigned IS NOT TRUE OR t.assigned_operator_id IS NULL)
         ORDER BY t.updated_at DESC, t.ticket_id
         LIMIT LEAST(GREATEST(COALESCE(p_limit, 50), 1), 200) OFFSET LEAST(GREATEST(COALESCE(p_offset, 0), 0), 1000000)
    ) s;
    RETURN v;
END;
$$;

-- ── offline hospitals: a ticket copied in from the hospital's signed file ───────────────────────────────────────────────────────────
-- clinical/support_exchange.py checks the signature BEFORE this is called (the database cannot hold the key). The first import creates the
-- ticket with the hospital's own ids; a later file of the same ticket adds only the messages this server does not have yet, and takes the
-- hospital's status only when its change is newer. The hospital must be registered here under the same id.
CREATE FUNCTION public.platform_support_import(p_ticket JSONB, p_messages JSONB) RETURNS JSONB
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
    SELECT * INTO a FROM public._platform_operator();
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

REVOKE ALL ON FUNCTION public.platform_support_import(JSONB, JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.platform_support_import(JSONB, JSONB) TO clinical_platform;

-- ── from 0051_staff_network_ranges.sql ──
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
-- ── from 0052_staff_requests.sql ──
-- clinical/migrations/0052_staff_requests.sql
--
-- ASK AN ADMINISTRATOR. Only a hospital's Administrator can raise a support ticket with GEPER (migration 0049). Every other member of staff
-- (an interpreter, a lab technician, an orderer, an approver, an auditor, legal) had no way, inside the product, to reach the Administrator
-- of their own hospital. Two tables give them one, organisation-scoped like every other table:
--   * `staff_requests`          one row per request a member of staff sends to their hospital's Administrators: subject, category, the
--                               text, its status, who sent it and, when an Administrator handed it on to GEPER, the support ticket it became;
--   * `staff_request_messages`  the thread: replies from either side and every status change, with who and when.
--
-- WHO SEES WHAT is the application's rule (DataAccess): a member of staff reads only the requests they sent; an Administrator reads every
-- request of their organisation. The database holds both sides to the organisation (row-level security, the three usual policies); no row is
-- ever deleted, and a request's text is never changed after it was sent (only its status columns and the link to a support ticket).
--
-- THE PLATFORM SIDE (`clinical_platform`) holds NO privilege on either table: GEPER never reads a hospital's internal requests. When an
-- Administrator hands a request on, GEPER sees only the support ticket the Administrator wrote (0049), never the request.
--
-- PATIENT DATA. Requests are not meant to hold patient data; the API shows the same warning as a support ticket. The audit rows never carry a
-- subject, body or reply.
--
-- ROLLBACK: clinical/migrations_rollback/0052_staff_requests.rollback.sql (refuses while any request exists).
--
-- MIGRATION-ASSERT: to_regclass('staff_requests') IS NOT NULL AND to_regclass('staff_request_messages') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('staff_requests', 'staff_request_messages') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'staff_requests', 'INSERT') AND has_table_privilege('clinical_web', 'staff_request_messages', 'INSERT')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'staff_requests', 'status', 'UPDATE') AND has_column_privilege('clinical_web', 'staff_requests', 'support_ticket_id', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'staff_requests', 'body', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'staff_requests', 'created_by', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_platform', 'staff_requests', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'staff_request_messages', 'SELECT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('staff_requests', 'staff_request_messages') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 2

CREATE TABLE staff_requests (
    org_id             UUID        NOT NULL,
    request_id         UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    subject            TEXT        NOT NULL CHECK (btrim(subject) <> '' AND char_length(subject) <= 200),
    category           TEXT        NOT NULL CHECK (category IN ('access', 'how_to', 'problem', 'change', 'other')),
    body               TEXT        NOT NULL CHECK (btrim(body) <> '' AND char_length(body) <= 5000),
    -- open: waiting on an Administrator; answered: an Administrator replied and waits on the sender; resolved: done (either side may reopen
    -- it with a reply)
    status             TEXT        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'resolved')),
    created_by         UUID        NOT NULL,
    -- the sender's name as it was when they sent it
    created_by_name    TEXT        CHECK (char_length(created_by_name) <= 200),
    created_at         TIMESTAMPTZ NOT NULL,
    updated_at         TIMESTAMPTZ NOT NULL,
    status_changed_at  TIMESTAMPTZ NOT NULL,
    -- the GEPER support ticket an Administrator raised from this request, and when (once, never undone)
    support_ticket_id  UUID,
    escalated_at       TIMESTAMPTZ,

    CONSTRAINT staff_requests_org_unique UNIQUE (org_id, request_id),
    CONSTRAINT staff_requests_created_by_fk FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_requests_ticket_fk FOREIGN KEY (org_id, support_ticket_id) REFERENCES support_tickets (org_id, ticket_id),
    CONSTRAINT staff_requests_escalation_whole CHECK ((support_ticket_id IS NULL) = (escalated_at IS NULL))
);

CREATE INDEX staff_requests_by_org ON staff_requests (org_id, updated_at DESC);
CREATE INDEX staff_requests_by_sender ON staff_requests (org_id, created_by, updated_at DESC);

CREATE TABLE staff_request_messages (
    org_id           UUID        NOT NULL,
    message_id       UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    request_id       UUID        NOT NULL,
    kind             TEXT        NOT NULL CHECK (kind IN ('reply', 'status_change')),
    body             TEXT        CHECK (btrim(body) <> '' AND char_length(body) <= 5000),
    from_status      TEXT        CHECK (from_status IN ('open', 'answered', 'resolved')),
    to_status        TEXT        CHECK (to_status IN ('open', 'answered', 'resolved')),
    -- 'administrator' when an Administrator wrote it on the organisation's behalf, 'sender' when the member of staff who sent the request did
    author_side      TEXT        NOT NULL CHECK (author_side IN ('sender', 'administrator')),
    author_user_id   UUID        NOT NULL,
    author_name      TEXT        CHECK (char_length(author_name) <= 200),
    created_at       TIMESTAMPTZ NOT NULL,

    CONSTRAINT staff_request_messages_request_fk FOREIGN KEY (org_id, request_id) REFERENCES staff_requests (org_id, request_id),
    CONSTRAINT staff_request_messages_author_fk FOREIGN KEY (org_id, author_user_id) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_request_messages_kind_whole CHECK (
        (kind = 'reply' AND body IS NOT NULL AND from_status IS NULL AND to_status IS NULL)
        OR (kind = 'status_change' AND body IS NULL AND from_status IS NOT NULL AND to_status IS NOT NULL AND from_status <> to_status))
);

CREATE INDEX staff_request_messages_by_request ON staff_request_messages (org_id, request_id, created_at);

REVOKE ALL ON staff_requests FROM PUBLIC;
REVOKE ALL ON staff_request_messages FROM PUBLIC;
GRANT SELECT, INSERT ON staff_requests TO clinical_web, clinical_worker;
GRANT UPDATE (status, updated_at, status_changed_at, support_ticket_id, escalated_at) ON staff_requests TO clinical_web, clinical_worker;
GRANT SELECT, INSERT ON staff_request_messages TO clinical_web, clinical_worker;
GRANT SELECT ON staff_requests TO clinical_retention;
GRANT SELECT ON staff_request_messages TO clinical_retention;

ALTER TABLE staff_requests ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON staff_requests FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON staff_requests FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON staff_requests FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
ALTER TABLE staff_request_messages ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON staff_request_messages FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON staff_request_messages FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON staff_request_messages FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0053_support_access_actions.sql ──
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

-- ── from 0054_support_team_roles.sql ──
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

-- ── from 0055_hospital_setup_support_admins.sql ──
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

-- ── from 0056_staff_alerts.sql ──
-- clinical/migrations/0056_staff_alerts.sql
--
-- STAFF ALERTS. Three moments in a hospital's work needed somebody to keep checking a screen: a sample's analysis by the Bij AI service
-- FAILED, a report is READY for sign-off, and a NEW ORDER was placed for the laboratory. One table tells the right people instead:
--   * `staff_alerts`  one row per alert per person: which of the three it is, what it is about (the analysis request, the report or the
--                     order, by id only), when it was raised and when that person marked it read.
--
-- WHO GETS WHICH (the application's rule, clinical/staff_alerts.py): a failed analysis goes to the organisation's Lab technicians and to
-- whoever asked for the analysis; a report ready for sign-off goes to its Approvers (never to the Interpreter who submitted it); a new order
-- goes to its Lab technicians. Each person reads and marks only their own alerts; the database holds every row to the organisation
-- (row-level security, the three usual policies).
--
-- ONE ALERT PER EVENT. `occurrence` counts how many times the same thing happened to the same subject (a report returned to its
-- Interpreter and submitted again is ready a second time); the unique key turns a retried act into no second alert.
--
-- NO PATIENT DATA. An alert holds a kind, a subject id and times: never a patient's name, an order's clinical indication or a result. The
-- screen that opens the subject applies its own role rules. The platform side (`clinical_platform`) holds NO privilege on the table.
--
-- No row is ever deleted by the application; only `read_at` changes (the request and background roles hold the same rights, as on
-- every other table; only the request role's routes mark an alert read).
--
-- ROLLBACK: clinical/migrations_rollback/0056_staff_alerts.rollback.sql.
--
-- MIGRATION-ASSERT: to_regclass('staff_alerts') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'staff_alerts' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'staff_alerts', 'INSERT') AND has_table_privilege('clinical_worker', 'staff_alerts', 'INSERT')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'staff_alerts', 'read_at', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'staff_alerts', 'recipient_user_id', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'staff_alerts', 'kind', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_platform', 'staff_alerts', 'SELECT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'staff_alerts' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE staff_alerts (
    org_id             UUID        NOT NULL,
    alert_id           UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    recipient_user_id  UUID        NOT NULL,
    kind               TEXT        NOT NULL CHECK (kind IN ('analysis_failed', 'report_ready', 'new_order')),
    -- what the alert is about, by id only: an analysis request (0046), a report or an order
    subject_type       TEXT        NOT NULL CHECK (subject_type IN ('analysis_request', 'report', 'order')),
    subject_id         UUID        NOT NULL,
    -- the order the subject belongs to, when there is one, so the screen can open it
    order_id           UUID,
    occurrence         INTEGER     NOT NULL DEFAULT 1 CHECK (occurrence BETWEEN 1 AND 1000),
    created_at         TIMESTAMPTZ NOT NULL,
    read_at            TIMESTAMPTZ,

    CONSTRAINT staff_alerts_org_unique UNIQUE (org_id, alert_id),
    CONSTRAINT staff_alerts_once UNIQUE (org_id, recipient_user_id, kind, subject_id, occurrence),
    CONSTRAINT staff_alerts_recipient_fk FOREIGN KEY (org_id, recipient_user_id) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_alerts_kind_subject CHECK (
        (kind = 'analysis_failed' AND subject_type = 'analysis_request')
        OR (kind = 'report_ready' AND subject_type = 'report')
        OR (kind = 'new_order' AND subject_type = 'order'))
);

CREATE INDEX staff_alerts_by_recipient ON staff_alerts (org_id, recipient_user_id, created_at DESC);

REVOKE ALL ON staff_alerts FROM PUBLIC;
GRANT SELECT, INSERT ON staff_alerts TO clinical_web, clinical_worker;
GRANT UPDATE (read_at) ON staff_alerts TO clinical_web, clinical_worker;
GRANT SELECT ON staff_alerts TO clinical_retention;

ALTER TABLE staff_alerts ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON staff_alerts FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON staff_alerts FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON staff_alerts FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0057_pipeline_runs.sql ──
-- clinical/migrations/0057_pipeline_runs.sql
--
-- FROM SEQUENCER FILES TO A DRAFT REPORT. The FASTQ scanner (clinical/ingestion.py) records each complete pair of sequencer files it
-- finds as a `fastq_sets` row; until now nothing ran the pipeline on them, and a lab had to type a VCF's path into an analysis request
-- by hand. One table, `pipeline_runs`: a Lab technician or Interpreter presses Start analysis on a QC-passed sample that has a FASTQ set,
-- and a background worker (geper/api/pipeline_run_starter.py, system principal) runs the FASTQ-to-VCF pipeline (kim_pipeline) on it,
-- follows it, and when it finishes puts the VCF in the organisation's approved VCF directory and records the analysis request
-- (`analysis_requests`, migration 0046) in the name of the person who pressed Start. From there the analysis-request sender takes over,
-- unchanged. Recording a run starts nothing by itself; nothing runs unless the worker is deployed and configured.
--
-- CONSENT (Policy C) is checked when the run is recorded, before the pipeline is started, on every poll while it runs (a withdrawal
-- stops the pipeline: the run is CANCELLED with `consent_withdrawn`), and again when the analysis request is recorded.
--
-- Rows: `queued` (waiting for the worker, `next_attempt_at` says when), `running` (the pipeline accepted it, `pipeline_run_ref` is its
-- run id; `stage` and `progress_pct` are what it last reported), `completed` (the VCF is in place, `vcf_path`, and the analysis request
-- is recorded, `analysis_request_id`), `failed` (the pipeline refused or failed, or out of attempts, `last_error_code`), `cancelled`
-- (the order was cancelled or the consent withdrawn, `last_error_code`). At most one queued or running run per sample.
-- The request and worker roles hold the SAME privileges (this repository's rule: the database separates the credential plane, the
-- application separates who may do what): read, insert, and update of the progress columns only. A run's own fields (sample, order,
-- FASTQ set, assembly, the pipeline's sample name, requester, time) can never be changed, and no row can be deleted. Only the system
-- principal changes a status (DataAccess).
--
-- ROLLBACK: clinical/migrations_rollback/0057_pipeline_runs.rollback.sql (refuses while any run exists).
--
-- MIGRATION-ASSERT: to_regclass('pipeline_runs') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('pipeline_runs_one_active') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'pipeline_runs' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'pipeline_runs', 'fastq_set_id', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_worker', 'pipeline_runs', 'requested_by', 'UPDATE')
-- MIGRATION-ASSERT: has_column_privilege('clinical_worker', 'pipeline_runs', 'status', 'UPDATE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'pipeline_runs' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE pipeline_runs (
    org_id              UUID          NOT NULL,
    run_id              UUID          PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sample_id           UUID          NOT NULL,
    order_id            UUID          NOT NULL,
    fastq_set_id        UUID          NOT NULL,
    assembly            TEXT          NOT NULL CHECK (assembly IN ('GRCh37', 'GRCh38')),
    -- the sample name the pipeline is given, and so writes into the VCF header; one per run, so two runs never share the pipeline's
    -- working directory
    pipeline_sample_ref TEXT          NOT NULL CHECK (pipeline_sample_ref ~ '^[A-Za-z0-9_-]{1,64}$'),
    status              TEXT          NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    attempts            INTEGER       NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at     TIMESTAMPTZ,
    pipeline_run_ref    TEXT          CHECK (pipeline_run_ref IS NULL OR (char_length(pipeline_run_ref) BETWEEN 1 AND 128)),
    stage               TEXT          CHECK (stage IS NULL OR stage ~ '^[a-z0-9_]{1,64}$'),
    progress_pct        NUMERIC(5, 2) CHECK (progress_pct IS NULL OR (progress_pct >= 0 AND progress_pct <= 100)),
    vcf_path            TEXT          CHECK (vcf_path IS NULL OR (vcf_path ~ '^/' AND char_length(vcf_path) <= 1024 AND position('/../' IN vcf_path || '/') = 0)),
    analysis_request_id UUID,
    last_error_code     TEXT          CHECK (last_error_code IS NULL OR last_error_code ~ '^[a-z0-9_]{1,64}$'),
    requested_by        UUID          NOT NULL,
    requested_at        TIMESTAMPTZ   NOT NULL,
    updated_at          TIMESTAMPTZ   NOT NULL,
    finished_at         TIMESTAMPTZ,

    CONSTRAINT pipeline_runs_org_unique UNIQUE (org_id, run_id),
    CONSTRAINT pipeline_runs_sample_fk FOREIGN KEY (org_id, sample_id) REFERENCES samples (org_id, sample_id),
    CONSTRAINT pipeline_runs_order_fk FOREIGN KEY (org_id, order_id) REFERENCES orders (org_id, order_id),
    CONSTRAINT pipeline_runs_fastq_set_fk FOREIGN KEY (org_id, fastq_set_id) REFERENCES fastq_sets (org_id, fastq_set_id),
    CONSTRAINT pipeline_runs_user_fk FOREIGN KEY (org_id, requested_by) REFERENCES users (org_id, user_id),
    CONSTRAINT pipeline_runs_analysis_request_fk FOREIGN KEY (org_id, analysis_request_id) REFERENCES analysis_requests (org_id, request_id),
    CONSTRAINT pipeline_runs_running_has_ref CHECK (status NOT IN ('running', 'completed') OR pipeline_run_ref IS NOT NULL),
    CONSTRAINT pipeline_runs_completed_is_whole CHECK ((status = 'completed') = (vcf_path IS NOT NULL AND analysis_request_id IS NOT NULL)),
    CONSTRAINT pipeline_runs_ended_has_reason CHECK (status NOT IN ('failed', 'cancelled') OR last_error_code IS NOT NULL),
    CONSTRAINT pipeline_runs_finished_when_ended CHECK ((status IN ('completed', 'failed', 'cancelled')) = (finished_at IS NOT NULL))
);

CREATE UNIQUE INDEX pipeline_runs_one_active ON pipeline_runs (org_id, sample_id) WHERE status IN ('queued', 'running');
CREATE INDEX pipeline_runs_due ON pipeline_runs (status, next_attempt_at);
CREATE INDEX pipeline_runs_by_sample ON pipeline_runs (org_id, sample_id, requested_at DESC);

REVOKE ALL ON pipeline_runs FROM PUBLIC;
GRANT SELECT, INSERT ON pipeline_runs TO clinical_web, clinical_worker;
GRANT UPDATE (status, attempts, next_attempt_at, pipeline_run_ref, stage, progress_pct, vcf_path, analysis_request_id, last_error_code, updated_at, finished_at) ON pipeline_runs TO clinical_web, clinical_worker;
GRANT SELECT ON pipeline_runs TO clinical_retention;

ALTER TABLE pipeline_runs ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON pipeline_runs FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON pipeline_runs FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON pipeline_runs FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── from 0058_staff_computers.sql ──
-- clinical/migrations/0058_staff_computers.sql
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
-- ROLLBACK: clinical/migrations_rollback/0058_staff_computers.rollback.sql (refuses while any computer is recorded).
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

-- ── from 0059_support_desk.sql ──
-- clinical/migrations/0059_support_desk.sql
--
-- THE SUPPORT DESK'S BASICS FOR GEPER'S OWN TEAM (follows 0049, 0050, 0053, 0054). Four things a help desk needs that the ticket tables did not
-- have, all on the platform side only:
--
--   * INTERNAL NOTES (`support_ticket_notes`). A note on a ticket that only GEPER's support team reads: what was tried, who to ask, why a
--     ticket waits. A note is NOT a reply: no hospital role holds any privilege on the table (asserted below), the hospital's own ticket
--     view (DataAccess) never reads it, and it is NOT part of `_support_ticket_view`, the view GEPER's emails and the signed reply file of an
--     offline hospital are built from. Notes are read with their own function and route, written by a support agent, lead or admin
--     (`ticket_work`), and never changed or deleted. The audit row names the ticket, never the note's text.
--   * SEARCH. `platform_support_search` is the queue's list with a text query on top: the subject, the description, the replies, the
--     internal notes, the hospital's name and the ticket reference (GS- and the first characters of the ticket id).
--   * RESPONSE-TIME TARGETS. Each ticket carries two clocks from the moment it was raised: the FIRST RESPONSE (GEPER's first reply) and the
--     RESOLUTION (the ticket reaching resolved or closed). The targets per priority are the application's setting
--     (clinical/support_tickets.py `sla_targets`, CLINICAL_SUPPORT_SLA_TARGETS), passed in as JSON: the database holds no policy, only the
--     arithmetic. A ticket waiting on the hospital is `paused`: its clock is not counted against GEPER. The list can be filtered to
--     overdue or due-soon tickets.
--   * METRICS. `platform_support_metrics`: counts and medians over a period (tickets raised and solved, open by status and priority,
--     first response and resolution times, how many met their target, open tickets by hospital and by assignee). Aggregates of the
--     support tables only: no ticket text, no patient data.
--
-- WHAT STAYS UNREACHABLE. As in 0049: the platform role still holds NO privilege on any support table (notes included) and none on any
-- clinical table; every function here is a SECURITY DEFINER function that requires the bound, active operator whose role holds the
-- permission (`_platform_operator_may`, 0054) and touches the support tables and the organisation's name only.
--
-- ROLLBACK: clinical/migrations_rollback/0059_support_desk.rollback.sql (refuses while any internal note exists).
--
-- MIGRATION-ASSERT: to_regclass('support_ticket_notes') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'support_ticket_notes' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform'))
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_platform', 'support_ticket_notes', 'SELECT') AND NOT has_any_column_privilege('clinical_web', 'support_ticket_notes', 'SELECT') AND NOT has_any_column_privilege('clinical_worker', 'support_ticket_notes', 'SELECT')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_note_add(uuid,text)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_note_add(uuid,text)', 'EXECUTE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_notes(uuid)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_notes(uuid)', 'EXECUTE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_search(text,uuid,uuid,boolean,text,text,jsonb,integer,integer)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_search(text,uuid,uuid,boolean,text,text,jsonb,integer,integer)', 'EXECUTE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_metrics(integer,jsonb)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_metrics(integer,jsonb)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_function_privilege('clinical_platform', 'public._support_sla(public.support_tickets,jsonb,timestamptz)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_platform', 'patients', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'reports', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'users', 'SELECT')

-- ── 1. internal notes ────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- Platform-side only, like `platform_operators`: the table has NO `org_id` of its own (it is not an organisation-scoped table a hospital role
-- could ever be bound to); the hospital is the ticket's, read through `ticket_id` by the definer functions below.
CREATE TABLE support_ticket_notes (
    note_id       UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    ticket_id     UUID        NOT NULL,
    body          TEXT        NOT NULL CHECK (btrim(body) <> '' AND char_length(body) <= 5000),
    operator_id   UUID        NOT NULL REFERENCES platform_operators (operator_id),
    -- the operator's display name as it was when they wrote the note
    author_name   TEXT        CHECK (char_length(author_name) <= 200),
    created_at    TIMESTAMPTZ NOT NULL,

    CONSTRAINT support_ticket_notes_ticket_fk FOREIGN KEY (ticket_id) REFERENCES support_tickets (ticket_id)
);

CREATE INDEX support_ticket_notes_by_ticket ON support_ticket_notes (ticket_id, created_at);

-- No role holds any privilege: the definer functions below are the only way in, and none of them is executable by a hospital role.
REVOKE ALL ON support_ticket_notes FROM PUBLIC;
-- Row-level security with NO policy: even a role that were granted the table by mistake would read nothing.
ALTER TABLE support_ticket_notes ENABLE ROW LEVEL SECURITY;

-- ── 2. the response-time clock of one ticket ─────────────────────────────────────────────────────────────────────────────────────
--
-- `p_targets`: {"urgent": {"first_response_minutes": 60, "resolution_minutes": 480}, "high": {...}, "normal": {...}, "low": {...}}, the
-- application's setting. A priority missing from it has no target (state `none`). Answer:
--   first_response_at        GEPER's first reply (null while none)
--   first_response_due_at    raised + the first-response target
--   resolution_due_at        raised + the resolution target
--   resolved_at              when the ticket last reached resolved or closed (null while open)
--   stage                    'first_response' until GEPER has replied, then 'resolution', 'done' once resolved or closed
--   due_at                   the due time of the current stage
--   state                    on_track | due_soon (a quarter of the target or less is left) | overdue | paused (waiting on the hospital) |
--                            met | missed (resolved or closed, against the resolution target) | none (no target for this priority)

CREATE FUNCTION public._support_sla(p_row public.support_tickets, p_targets JSONB, p_now TIMESTAMPTZ) RETURNS JSONB
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_first_min NUMERIC := NULLIF(p_targets -> p_row.priority ->> 'first_response_minutes', '')::numeric;
    v_res_min   NUMERIC := NULLIF(p_targets -> p_row.priority ->> 'resolution_minutes', '')::numeric;
    v_first_at  TIMESTAMPTZ;
    v_resolved  TIMESTAMPTZ;
    v_first_due TIMESTAMPTZ;
    v_res_due   TIMESTAMPTZ;
    v_stage     TEXT;
    v_due       TIMESTAMPTZ;
    v_span      INTERVAL;
    v_state     TEXT;
BEGIN
    SELECT pg_catalog.min(m.created_at) INTO v_first_at FROM public.support_ticket_messages m
     WHERE m.org_id = p_row.org_id AND m.ticket_id = p_row.ticket_id AND m.kind = 'reply' AND m.author_kind = 'geper';
    IF p_row.status IN ('resolved', 'closed') THEN
        SELECT pg_catalog.max(m.created_at) INTO v_resolved FROM public.support_ticket_messages m
         WHERE m.org_id = p_row.org_id AND m.ticket_id = p_row.ticket_id AND m.kind = 'status_change' AND m.to_status IN ('resolved', 'closed');
        v_resolved := COALESCE(v_resolved, p_row.status_changed_at);
    END IF;
    IF v_first_min IS NOT NULL AND v_first_min > 0 THEN
        v_first_due := p_row.created_at + pg_catalog.make_interval(mins => v_first_min::integer);
    END IF;
    IF v_res_min IS NOT NULL AND v_res_min > 0 THEN
        v_res_due := p_row.created_at + pg_catalog.make_interval(mins => v_res_min::integer);
    END IF;

    IF p_row.status IN ('resolved', 'closed') THEN
        v_stage := 'done';
        v_due := v_res_due;
        v_state := CASE WHEN v_res_due IS NULL THEN 'none' WHEN v_resolved <= v_res_due THEN 'met' ELSE 'missed' END;
    ELSE
        IF v_first_at IS NULL THEN
            v_stage := 'first_response'; v_due := v_first_due; v_span := pg_catalog.make_interval(mins => COALESCE(v_first_min, 0)::integer);
        ELSE
            v_stage := 'resolution'; v_due := v_res_due; v_span := pg_catalog.make_interval(mins => COALESCE(v_res_min, 0)::integer);
        END IF;
        IF v_due IS NULL THEN
            v_state := 'none';
        ELSIF p_row.status = 'waiting_on_hospital' THEN
            v_state := 'paused';
        ELSIF p_now > v_due THEN
            v_state := 'overdue';
        ELSIF v_due - p_now <= v_span / 4 THEN
            v_state := 'due_soon';
        ELSE
            v_state := 'on_track';
        END IF;
    END IF;

    RETURN pg_catalog.jsonb_build_object(
        'first_response_at', v_first_at, 'first_response_due_at', v_first_due, 'resolution_due_at', v_res_due,
        'resolved_at', v_resolved, 'stage', v_stage, 'due_at', v_due, 'state', v_state);
END;
$$;

-- ── 3. the queue with search and response-time state ─────────────────────────────────────────────────────────────────────────────
--
-- 0050's `platform_support_list` (kept, unchanged, for Soma's similar-ticket scan) plus: `p_query` (case-insensitive, matched as plain
-- text: % and _ are not wildcards) against the subject, description, replies, internal notes, hospital name and reference; `p_sla`
-- (overdue | due_soon | at_risk = either of the two); `p_targets` (see `_support_sla`). Each item carries `sla`. A list read: no audit row.

CREATE FUNCTION public.platform_support_search(
    p_status TEXT, p_org UUID, p_assignee UUID, p_unassigned BOOLEAN, p_query TEXT, p_sla TEXT, p_targets JSONB,
    p_limit INTEGER, p_offset INTEGER
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; v JSONB;
    v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
    v_q TEXT := NULLIF(pg_catalog.btrim(p_query), '');
    v_like TEXT;
    v_ref TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_read');
    IF p_status IS NOT NULL AND p_status NOT IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed') THEN
        RAISE EXCEPTION 'invalid_support_status: unknown status' USING ERRCODE = '22023';
    END IF;
    IF p_sla IS NOT NULL AND p_sla NOT IN ('overdue', 'due_soon', 'at_risk') THEN
        RAISE EXCEPTION 'invalid_support_sla: unknown response-time filter' USING ERRCODE = '22023';
    END IF;
    IF v_q IS NOT NULL THEN
        IF pg_catalog.char_length(v_q) > 200 THEN
            RAISE EXCEPTION 'invalid_support_query: at most 200 characters' USING ERRCODE = '22023';
        END IF;
        v_like := '%' || pg_catalog.replace(pg_catalog.replace(pg_catalog.replace(v_q, '\', '\\'), '%', '\%'), '_', '\_') || '%';
        -- a reference: GS-1A2B3C4D (or part of one) is the start of the ticket id without dashes
        IF v_q ~* '^(gs-?)?[0-9a-f]{4,32}$' THEN
            v_ref := pg_catalog.lower(pg_catalog.regexp_replace(v_q, '^(gs-?)', '', 'i'));
        END IF;
    END IF;
    SELECT COALESCE(pg_catalog.jsonb_agg(s.item ORDER BY s.updated_at DESC, s.ticket_id), '[]'::jsonb) INTO v FROM (
        SELECT t.updated_at, t.ticket_id, pg_catalog.jsonb_build_object(
                   'ticket_id', t.ticket_id, 'org_id', t.org_id, 'organisation_name', o.name, 'subject', t.subject,
                   'category', t.category, 'priority', t.priority, 'status', t.status, 'created_by_name', t.created_by_name,
                   'created_at', t.created_at, 'updated_at', t.updated_at, 'status_changed_at', t.status_changed_at,
                   'assigned_operator_id', t.assigned_operator_id, 'assigned_name', t.assigned_name, 'imported_at', t.imported_at,
                   'has_attachment', EXISTS (SELECT 1 FROM public.support_ticket_attachments x WHERE x.org_id = t.org_id AND x.ticket_id = t.ticket_id),
                   'reply_count', (SELECT pg_catalog.count(*) FROM public.support_ticket_messages m
                                    WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id AND m.kind = 'reply'),
                   'note_count', (SELECT pg_catalog.count(*) FROM public.support_ticket_notes n WHERE n.ticket_id = t.ticket_id),
                   'sla', c.sla) AS item
          FROM public.support_tickets t
          JOIN public.organisations o ON o.org_id = t.org_id
          CROSS JOIN LATERAL (SELECT public._support_sla(t, COALESCE(p_targets, '{}'::jsonb), v_now) AS sla) c
         WHERE (p_status IS NULL OR t.status = p_status)
           AND (p_org IS NULL OR t.org_id = p_org)
           AND (p_assignee IS NULL OR t.assigned_operator_id = p_assignee)
           AND (p_unassigned IS NOT TRUE OR t.assigned_operator_id IS NULL)
           AND (p_sla IS NULL
                OR (p_sla = 'overdue' AND c.sla ->> 'state' = 'overdue')
                OR (p_sla = 'due_soon' AND c.sla ->> 'state' = 'due_soon')
                OR (p_sla = 'at_risk' AND c.sla ->> 'state' IN ('overdue', 'due_soon')))
           AND (v_q IS NULL
                OR t.subject ILIKE v_like OR t.description ILIKE v_like OR o.name ILIKE v_like
                OR (v_ref IS NOT NULL AND pg_catalog.replace(t.ticket_id::text, '-', '') LIKE v_ref || '%')
                OR EXISTS (SELECT 1 FROM public.support_ticket_messages m
                            WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id AND m.kind = 'reply' AND m.body ILIKE v_like)
                OR EXISTS (SELECT 1 FROM public.support_ticket_notes n WHERE n.ticket_id = t.ticket_id AND n.body ILIKE v_like))
         ORDER BY t.updated_at DESC, t.ticket_id
         LIMIT LEAST(GREATEST(COALESCE(p_limit, 50), 1), 200) OFFSET LEAST(GREATEST(COALESCE(p_offset, 0), 0), 1000000)
    ) s;
    RETURN v;
END;
$$;

-- ── 4. internal notes: read and add ──────────────────────────────────────────────────────────────────────────────────────────────

-- The notes of one ticket, oldest first. Any support role reads them (the viewer included): they are GEPER's own working notes.
CREATE FUNCTION public.platform_support_notes(p_ticket UUID) RETURNS JSONB
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_read');
    IF NOT EXISTS (SELECT 1 FROM public.support_tickets t WHERE t.ticket_id = p_ticket) THEN
        RAISE EXCEPTION 'no such ticket' USING ERRCODE = 'P0002';
    END IF;
    SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
               'note_id', n.note_id, 'body', n.body, 'operator_id', n.operator_id, 'author_name', n.author_name, 'created_at', n.created_at)
               ORDER BY n.created_at, n.note_id), '[]'::jsonb)
      INTO v FROM public.support_ticket_notes n WHERE n.ticket_id = p_ticket;
    RETURN v;
END;
$$;

-- Add a note (a support agent, lead or admin). On any status, closed included: a note changes nothing the hospital sees, so the ticket's
-- `updated_at` is left alone. One audit row in the hospital's trail with the ticket, never the text.
CREATE FUNCTION public.platform_support_note_add(p_ticket UUID, p_body TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_body TEXT := pg_catalog.btrim(p_body); v_name TEXT; v_id UUID;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_work');
    IF v_body IS NULL OR pg_catalog.char_length(v_body) NOT BETWEEN 1 AND 5000 THEN
        RAISE EXCEPTION 'invalid_support_note: a note of 1 to 5000 characters is required' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO r FROM public.support_tickets t WHERE t.ticket_id = p_ticket;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such ticket' USING ERRCODE = 'P0002';
    END IF;
    SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = a.operator_id;
    INSERT INTO public.support_ticket_notes (ticket_id, body, operator_id, author_name, created_at)
    VALUES (p_ticket, v_body, a.operator_id, v_name, pg_catalog.clock_timestamp())
    RETURNING note_id INTO v_id;
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_note_added', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'note_id', v_id), NULL);
    RETURN public.platform_support_notes(p_ticket);
END;
$$;

-- ── 5. metrics ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
--
-- Over the last `p_days` days (1 to 365): tickets raised, tickets solved (reached resolved or closed), the median minutes to GEPER's first
-- reply and to solving, and how many of the tickets raised in the period met each target (a ticket still unanswered after its first-response
-- target counts as missed). Right now: open tickets by status and priority, unassigned, overdue and due soon, and open tickets by hospital
-- and by assignee. Aggregates only; no audit row.

CREATE FUNCTION public.platform_support_metrics(p_days INTEGER, p_targets JSONB) RETURNS JSONB
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD;
    v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
    v_days INTEGER := LEAST(GREATEST(COALESCE(p_days, 30), 1), 365);
    v_since TIMESTAMPTZ;
    v_targets JSONB := COALESCE(p_targets, '{}'::jsonb);
    v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_read');
    v_since := v_now - pg_catalog.make_interval(days => v_days);
    WITH t AS (
        SELECT x.*, public._support_sla(x, v_targets, v_now) AS sla FROM public.support_tickets x
    ), solved AS (
        SELECT m.ticket_id, pg_catalog.min(m.created_at) AS solved_at FROM public.support_ticket_messages m
         WHERE m.kind = 'status_change' AND m.to_status IN ('resolved', 'closed') GROUP BY m.ticket_id
    ), raised AS (
        SELECT t.*, (t.sla ->> 'first_response_at')::timestamptz AS first_at, (t.sla ->> 'first_response_due_at')::timestamptz AS first_due,
               s.solved_at
          FROM t LEFT JOIN solved s ON s.ticket_id = t.ticket_id
         WHERE t.created_at >= v_since
    ), open_t AS (
        SELECT * FROM t WHERE t.status <> 'closed' AND t.status <> 'resolved'
    )
    SELECT pg_catalog.jsonb_build_object(
        'days', v_days,
        'since', v_since,
        'generated_at', v_now,
        'raised', (SELECT pg_catalog.count(*) FROM raised),
        'solved', (SELECT pg_catalog.count(DISTINCT m.ticket_id) FROM public.support_ticket_messages m
                    WHERE m.kind = 'status_change' AND m.to_status IN ('resolved', 'closed') AND m.created_at >= v_since),
        'median_first_response_minutes', (SELECT pg_catalog.round((pg_catalog.percentile_cont(0.5) WITHIN GROUP (
                                               ORDER BY EXTRACT(EPOCH FROM (r.first_at - r.created_at)) / 60))::numeric, 1)
                                            FROM raised r WHERE r.first_at IS NOT NULL),
        'median_resolution_minutes', (SELECT pg_catalog.round((pg_catalog.percentile_cont(0.5) WITHIN GROUP (
                                           ORDER BY EXTRACT(EPOCH FROM (r.solved_at - r.created_at)) / 60))::numeric, 1)
                                        FROM raised r WHERE r.solved_at IS NOT NULL),
        'first_response_met', (SELECT pg_catalog.count(*) FROM raised r
                                WHERE r.first_due IS NOT NULL AND r.first_at IS NOT NULL AND r.first_at <= r.first_due),
        'first_response_missed', (SELECT pg_catalog.count(*) FROM raised r
                                   WHERE r.first_due IS NOT NULL AND ((r.first_at IS NOT NULL AND r.first_at > r.first_due)
                                                                     OR (r.first_at IS NULL AND v_now > r.first_due))),
        'resolution_met', (SELECT pg_catalog.count(*) FROM raised r WHERE r.sla ->> 'state' = 'met'),
        'resolution_missed', (SELECT pg_catalog.count(*) FROM raised r
                               WHERE r.sla ->> 'state' = 'missed'
                                  OR (r.sla ->> 'stage' <> 'done' AND (r.sla ->> 'resolution_due_at')::timestamptz < v_now)),
        'open_by_status', (SELECT COALESCE(pg_catalog.jsonb_object_agg(g.status, g.n), '{}'::jsonb)
                             FROM (SELECT status, pg_catalog.count(*) AS n FROM open_t GROUP BY status) g),
        'open_by_priority', (SELECT COALESCE(pg_catalog.jsonb_object_agg(g.priority, g.n), '{}'::jsonb)
                               FROM (SELECT priority, pg_catalog.count(*) AS n FROM open_t GROUP BY priority) g),
        'open_total', (SELECT pg_catalog.count(*) FROM open_t),
        'unassigned_open', (SELECT pg_catalog.count(*) FROM open_t WHERE assigned_operator_id IS NULL),
        'overdue_now', (SELECT pg_catalog.count(*) FROM open_t WHERE sla ->> 'state' = 'overdue'),
        'due_soon_now', (SELECT pg_catalog.count(*) FROM open_t WHERE sla ->> 'state' = 'due_soon'),
        'open_by_hospital', (SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('org_id', g.org_id, 'organisation_name', g.name,
                                                                                               'open', g.n) ORDER BY g.n DESC, g.name), '[]'::jsonb)
                               FROM (SELECT o.org_id, o.name, pg_catalog.count(*) AS n FROM open_t JOIN public.organisations o ON o.org_id = open_t.org_id
                                     GROUP BY o.org_id, o.name ORDER BY pg_catalog.count(*) DESC, o.name LIMIT 20) g),
        'open_by_assignee', (SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('operator_id', g.assigned_operator_id,
                                                                                               'name', g.assigned_name, 'open', g.n)
                                                                  ORDER BY g.n DESC, g.assigned_name NULLS FIRST), '[]'::jsonb)
                               FROM (SELECT assigned_operator_id, pg_catalog.max(assigned_name) AS assigned_name, pg_catalog.count(*) AS n
                                       FROM open_t GROUP BY assigned_operator_id) g),
        'replies_by_operator', (SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('operator_id', g.author_operator_id,
                                                                                                  'name', g.author_name, 'replies', g.n)
                                                                     ORDER BY g.n DESC, g.author_name), '[]'::jsonb)
                                  FROM (SELECT m.author_operator_id, pg_catalog.max(m.author_name) AS author_name, pg_catalog.count(*) AS n
                                          FROM public.support_ticket_messages m
                                         WHERE m.kind = 'reply' AND m.author_kind = 'geper' AND m.created_at >= v_since
                                         GROUP BY m.author_operator_id) g)
    ) INTO v;
    RETURN v;
END;
$$;

REVOKE ALL ON FUNCTION public._support_sla(public.support_tickets, JSONB, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_search(TEXT, UUID, UUID, BOOLEAN, TEXT, TEXT, JSONB, INTEGER, INTEGER) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_notes(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_note_add(UUID, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_metrics(INTEGER, JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.platform_support_search(TEXT, UUID, UUID, BOOLEAN, TEXT, TEXT, JSONB, INTEGER, INTEGER) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_notes(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_note_add(UUID, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_metrics(INTEGER, JSONB) TO clinical_platform;

-- ── from 0060_india_privacy.sql ──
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

-- ─── schema_migrations ───────────────────────────────────────────────────────
--
-- THE ONE OBJECT THIS FILE GAINS FOR THE MIGRATION MECHANISM (w126m), and the
-- only schema change in that wave. Its DDL is not written out here: it is
-- `clinical/migrations/0001_schema_migrations.sql`, reproduced below so that
-- this file stays what it has always been -- the complete, self-contained
-- description of a NEW database -- while the migration file stays what a
-- migration has to be, the operation that reaches this state from the one
-- before it. The two are kept in step by
-- `clinical/tests/test_w126m_schema_equivalence.py`, which builds a database
-- from THIS file and another from the migrations and fails on any catalog
-- difference. That test, not a convention, is what stops them drifting.
--
-- Read `clinical/migrations/0001_schema_migrations.sql` for why the columns
-- are what they are.
-- ── 0061: a portal login may be reached by a mobile number instead of an e-mail address ───────────────────────────────────────
--
-- `email` becomes optional, so a patient who has only a mobile number can hold a login. 0060's e-mail uniqueness was
-- UNIQUE NULLS NOT DISTINCT (org_id, email, guardian_id), under which two NULLs are EQUAL -- it would have allowed exactly ONE
-- phone-only login per hospital -- so it becomes a PARTIAL unique index that does not see a row without an address, and the same
-- shape is added for the number. `guardian_id` stays in both keys with NULLS NOT DISTINCT, preserving 0060's guardian rule.
-- `patient_logins_phone_verified_together` and `patient_logins_one_per_patient` are deliberately untouched.

ALTER TABLE patient_logins ALTER COLUMN email DROP NOT NULL;
ALTER TABLE patient_logins DROP CONSTRAINT patient_logins_org_email_unique;
CREATE UNIQUE INDEX patient_logins_org_email_unique_idx
    ON patient_logins (org_id, email, guardian_id) NULLS NOT DISTINCT
    WHERE email IS NOT NULL;
CREATE UNIQUE INDEX patient_logins_org_phone_unique_idx
    ON patient_logins (org_id, phone, guardian_id) NULLS NOT DISTINCT
    WHERE phone IS NOT NULL;
ALTER TABLE patient_logins ADD CONSTRAINT patient_logins_has_a_contact
    CHECK (email IS NOT NULL OR phone IS NOT NULL);

CREATE TABLE schema_migrations (
    version     INTEGER     PRIMARY KEY,
    name        TEXT        NOT NULL,
    checksum    TEXT        NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    applied_by  TEXT        NOT NULL DEFAULT current_user
);

REVOKE ALL                    ON schema_migrations FROM PUBLIC;
GRANT  SELECT                 ON schema_migrations TO clinical_app;
REVOKE INSERT, UPDATE, DELETE ON schema_migrations FROM clinical_app;
-- DATA-11 cutover (0023 section 5 grants the same on an upgraded database): the roles that now serve requests read the applied history for /readyz.
GRANT  SELECT                 ON schema_migrations TO clinical_web, clinical_worker, clinical_auth;
-- 0024 (onboarding): the platform role reads the applied history for its own /readyz (0024 grants the same on an upgraded database)
GRANT  SELECT                 ON schema_migrations TO clinical_platform;
-- 0043 (hospital directory): the public directory service reads the applied history for its own /readyz
GRANT  SELECT                 ON schema_migrations TO clinical_directory;

-- A FRESH DATABASE IS ALREADY AT THE LATEST VERSION, AND SAYS SO.
--
-- This file creates the CURRENT state directly -- it does not replay the
-- migrations -- so a database built from it has never run migration 1 or 2
-- and yet holds exactly what they produce. Without these two rows it would
-- report "2 pending" for ever, and the next deploy would try to run the
-- baseline against a database that already has it.
--
-- They are INSERTed here rather than by the application, or by a later step,
-- because `clinical/bootstrap.py --apply-schema` sends this whole file as one
-- statement inside one transaction: the stamps land in the same transaction
-- as the tables they describe, or neither lands. A stamp written afterwards
-- could be lost while the schema survived, which is the falsely-ready
-- database this mechanism exists to prevent.
--
-- THE CHECKSUMS ARE THE MIGRATION FILES' BYTES, SHA-256 OVER LF-NORMALISED
-- CONTENT (clinical/migrate.py::checksum_of; the normalisation is why a
-- Windows CRLF checkout and the Linux CI container agree). Adding a migration
-- means adding its DDL above AND its stamp here;
-- test_w126m_migration_mechanism.py::test_schema_sql_stamps_exactly_the_migration_set
-- reads these rows back OUT OF A DATABASE and fails if they do not match the
-- files on disk, so the pair cannot be half-done.
INSERT INTO schema_migrations (version, name, checksum) VALUES
    (1, 'schema_migrations', '00d8c90bb0eaba561d843cde7a45eca5af4d594aca6a3e230938aef27286f559'),
    (2, 'baseline',          'cc842c3943b7aa1e5786d638eff742f63fd47ce5a5048d7321036234a5290af8'),
    (3, 'report_retraction', 'd0e0ae8d149aa20aea64e18e47424f48efb63d0a7ccdd5cbfd9b3f8016202204'),
    (4, 'exception_amendment', 'a379abc3cf0a81da3af438f4bc092648ab196d1c53e5039cef106a02200743a0'),
    (5, 'exception_amendment_vocabulary', 'b2569f6f9927c82e8dd3c66142b053cd25efa8100abeeec607fc625fcc626de0'),
    (6, 'totp_replay_guard', '3db752c93973912b85076708d08f120b7062dcb6e8d949720fee43ff03fead94'),
    (7, 'order_test_same_org', '848b0c0cb9a4e2c19aecd28aeea694cbdbc8eb83a3f397a2bd5502ecf3fd7c02'),
    (8, 'active_test_name_unique', '0b8f520d74afc140175dfcd6218f8c441a1b5b80c35fe5c03cc292acf33546a1'),
    (9, 'portal_release_once', '4110a7fe900eeac745be879280387fd6e74b96b41221d70258740e651a2aae15'),
    (10, 'call_sets', '99ea97ec440ea04ffa254f172f2be1dc6aef3b223fc4b3d7d8b2ba6bce07fc71'),
    (11, 'consents_patient_scope_latest', '4921f8b7ead841fcc074a1d70415d13909220be55c5f541e621504d7e4b72d35'),
    (12, 'report_chain_uniqueness', '4a82f7e997232ea1f3ee6babe87bc5c12a82b674b045d774641a01554d1c492a'),
    (13, 'actor_integrity_and_list_indexes', '7c05d4e7ce6048b9fe529c83dd4da8be6c70ae1d39fd80e8745731749e22232b'),
    (14, 'report_review_workflow', '9cba23cfba2b21f865889fa4bcad0fbf62de133fa0caff1734a3fb1565b8377b'),
    (15, 'retraction_notification_worklist', 'b0dfc437b09b7e472cbbcd866dcb331ecd0a7bdeddb3318b31dab93f60c0c88f'),
    (16, 'report_presented_artifacts', '059c78e3a86c7b5ae97ae8227f31177f242b96e72d284d8327e2ea0f31bdaba5'),
    (17, 'least_privilege_grants', 'b8f124bac6801a2fae4ed1fe9cc5e5d0d3b30e9adfc6c58c240b5d5f1dd98a49'),
    (18, 'retraction_clinical_review', '566b5faf3984481f19d4f4d1df4f1f6f0a022f14ab41fe1080a51a53310e62e7'),
    (19, 'report_final_artifacts', '335798d95585cf465ab3a1e46ab6e64a1313d79d02209689a6e7e3c72f869d55'),
    (20, 'legal_hold_workflow', '0137de2ab40a01fbaf13164a7b35738ba77e90673a9b9c002c4e6ee7796370f1'),
    (21, 'tenant_isolation_and_least_privilege', '41fc498e6968be5454c180e7730ecde90f8efc4e91aaad836b67bfa87e26fd89'),
    (22, 'database_authenticated_tenant_isolation', 'b4f4e9266160229ad5bd7c3c44e7d6b3c3fc53e3ec832fdaf05ca2609e10ac2f'),
    (23, 'application_cutover_legacy_role_retirement', 'c922d8f58f3554698e4abfb7abbdde7838d42aea513855ab9307ea0fb7b9e1fd'),
    (24, 'platform_operators_and_onboarding', '9b72fbb9ba80aebdc88f719213416b32c456965f58fd6a1885ba413ecb23d242'),
    (25, 'platform_credential_verifier_and_onboarding_audit', '162fb77c4de5474e92bf0e82751fe718756ea52f409c8e47a882b996b280c629'),
    (26, 'genomic_result_documents', '4a21e5742ef6785029598e85873456e6eb855e480f2004ec690a7bb8e0b7ccdb'),
    (27, 'data_principal_requests', 'edd767a1f436dca829e9fa32cffe7340504ec3e0eb3d5a848da3f6f8dfaeb87e'),
    (28, 'audit_log_anchoring', '56748b143559cf62574e3ad34c353174635e4eceb8f990dd80fca8a96aa4f79a'),
    (29, 'guardian_consent', '6dadede12aa28a024f184eefba327c00ea1278023f421dddfc3da232d90b01fc'),
    (30, 'data_principal_request_periods', 'd9b73bcc44d160d524c0b10a5ecfd12fe006c5e92c10f3258fbab10c2a6f08f2'),
    (31, 'breach_reporting_workflow', 'a99b7b2cc4c4696dae965f95836030823155e4e1affdb3b347e7dbdfb0840cb3'),
    (32, 'shared_rate_limits', 'f41396841ebd230347c472b3cd552682f69b68fcb4daa3e0ad820b1eb4e1b3f3'),
    (33, 'breach_incident_fields', '94528c0254237fc703e25f181084062d2701e7db40241c3f8e4bde4da4fe6702'),
    (34, 'audit_log_client_context', 'beff5706ebf2e0e5138024d27c0b7c297ac4ce190656701ff278b639b440c59d'),
    (35, 'sample_qc_failure_is_final', '9d7e775d4c976709ff55842388c331808ce0be61ba78874030e091ede725346c'),
    (36, 'patient_duplicate_decisions', '58ba728f8edecb45dd0a0d394eda5e67ac36a1ea6340f74dd1d05f6712aafacc'),
    (37, 'organisation_timezone', '240529789f179f1b665ff17246621a21778ab1c791712aac370697fca7b0c122'),
    (38, 'idempotent_writes', 'bdd90dbd2a5a2b983bebf3fda58f5d7bc58cecbfec9fbd3da7ad46a1271de14a'),
    (39, 'order_cancellation_requests', '0aac9db02475f6d284af7f81f64d329cb77a3da88cdf120cbdfc8f5697bfd5ee'),
    (40, 'patient_report_summaries', 'db67acce37999ecd5270b4fc9ba4416205929459d94509b9ab1bd5e3ebe9d855'),
    (41, 'order_cancellation_reason', '6782e75fff5fa7283b51bd3c93713dbbb5f76483c30331d77974aa8d493a20da'),
    (42, 'patient_login_phone', 'b95e504f1a5664f66bec87e9f2e52c3a8f4aa9e510ba28e3a1511b067fc91275'),
    (43, 'report_list_index', '298818463dbfe35a52091f059a0506be2323ca6f3eee0488a6fac7595d38406f'),
    (44, 'hospital_directory', '31675b670deeeaf690a99b0e8f9b8e5ffee0b1a2f7f5f3cd6690762304bc04ed'),
    (45, 'record_provenance', 'cf1bd71b727a69a6aec46f3dc761785ed3d73ba0ae3b310f965ee3503c52ebfe'),
    (46, 'analysis_requests', '257c7d3639b11804240ddac6713e9a35d2121b00e08494eded8c47e74c4b45a0'),
    (47, 'knowledge_base', '20c8fcfc405da77083d0e0884d372a64cde17fef8e4a1c528886145d0c87f3dc'),
    (48, 'patient_detail_changes', 'c9cd0959f3d8a66f1c7ed1a10cc356458df856d8371793f3203b3d8862c5205b'),
    (49, 'support_tickets', 'b84b09d798344e76ba48a1ba9f6744a1ea528c7385b4f286c8442707adf6a929'),
    (50, 'support_ticket_files', 'e09e77f0f90139a7f33126c0751ffed03681073e33045bec5da012575f04907b'),
    (51, 'staff_network_ranges', 'ddc3b779e2429d4047258e80210b5664e1cdce83ab0f713e31d94211e420c16d'),
    (52, 'staff_requests', '38c915c9fb014e47853a03fa6a78881b57a94ef865e8ce89dc45c09ffafea73c'),
    (53, 'support_access_actions', '11e649f020cb07d0e48fcf5781e7a3e682d392131601abd0705aa57e2f425095'),
    (54, 'support_team_roles', '3d9fc1d4139d8f45735a716dff28daa172c03fcd2c44804b7f85073b1b3b8a3b'),
    (55, 'hospital_setup_support_admins', 'eef0040da8fcece5f9cc812a7ec205a95333c2d52cf03e29181b5ab744f49a68'),
    (56, 'staff_alerts', '4cbd506f009cebd21564773bc34e8da6066425e29284b85fb5f0c39fb1111fb7'),
    (57, 'pipeline_runs', '59b1f7d432c6bae90ab8bd39efc383e736145f80fb0b99e04bee172183316b0e'),
    (58, 'staff_computers', 'c1ce9fabe1485418f08af0503e00369a353573abfc327be4f827c170bdd85c70'),
    (59, 'support_desk', 'e2a2bcad381cadb218cdb46f2914a2f50d47be6d6067f0ad3e309a47e43c9d37'),
    (60, 'india_privacy', 'b101f4be962d50c173b436023ca3b629a3ee842908cbca168f2f401dd19bad93'),
    (61, 'patient_login_mobile_first', '200b1fbb85f389e95b447ad181a0f75f6ed6ef01f5e88de70a5e3b19a7ea1850');
