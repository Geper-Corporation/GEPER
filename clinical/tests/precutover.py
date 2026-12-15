"""
DATA-11 cutover (migration 0023) retires the legacy `clinical_app` login and binds `clinical_retention` to one organisation per
transaction. Test modules whose subject is something OTHER than that -- the call-set rules, the report state machine, the FASTQ
registry, an upgrade path -- were written to run the data-access layer as `clinical_app` under its real grants. They keep doing that on
the database as it stood BEFORE the cutover migration: the schema is built, then the 0023 rollback script (which restores the legacy
roles exactly, from the snapshot the migration itself takes) is applied.

What each such module verifies is unchanged; what is NOT verified there is the final state's privileges, and that is asserted
elsewhere: `test_privilege_boundary.py` (the request role under every historical privilege assertion, bound as the application binds it),
`test_stab_data11_application_cutover.py` (all five roles, all 40 tables, the HTTP application) and
`TestTheNewRolesHoldWhatTheLegacyRoleHeld` there, which proves from the snapshot that `clinical_web` and `clinical_worker` hold every
privilege `clinical_app` held, minus exactly the credential tables and the two secret columns.
"""

import pathlib

ROLLBACK_0023 = (
    pathlib.Path(__file__).resolve().parent.parent
    / "migrations_rollback"
    / "0023_application_cutover_legacy_role_retirement.rollback.sql"
)
# MIGRATION 0024 (hospital onboarding) sits ON TOP of 0023: the state "before the cutover" is reached by rolling the migrations back in REVERSE order,
# 0024 first (it narrows `organisations` for the request roles and adds tables whose policies the 0023 rollback would otherwise meet), then 0023.
ROLLBACK_0024 = (
    pathlib.Path(__file__).resolve().parent.parent
    / "migrations_rollback"
    / "0024_platform_operators_and_onboarding.rollback.sql"
)
# MIGRATION 0044 (hospital directory) references `platform_operators`, so it is rolled back before 0024.
ROLLBACK_0044 = ROLLBACK_0023.with_name("0044_hospital_directory.rollback.sql")
# MIGRATION 0045 (record provenance) is newer still and is rolled back next.
ROLLBACK_0045 = ROLLBACK_0023.with_name("0045_record_provenance.rollback.sql")
# MIGRATION 0049 (support tickets) references `platform_operators` too and is the newest of these, so it is rolled back first.
ROLLBACK_0049 = ROLLBACK_0023.with_name("0049_support_tickets.rollback.sql")
# MIGRATION 0052 (staff requests) references `support_tickets`, so it is rolled back before 0049.
ROLLBACK_0052 = ROLLBACK_0023.with_name("0052_staff_requests.rollback.sql")
# MIGRATION 0053 (support actions) references `support_tickets` and `support_access_grants`, so it is rolled back before 0049 too.
ROLLBACK_0053 = ROLLBACK_0023.with_name("0053_support_access_actions.rollback.sql")
# MIGRATION 0054 (support team roles) redefines functions of 0024 to 0053, so it is rolled back first of all.
ROLLBACK_0054 = ROLLBACK_0023.with_name("0054_support_team_roles.rollback.sql")
# MIGRATION 0055 (hospital setup for support admins) replaces 0054's permission table, so it is rolled back before 0054.
ROLLBACK_0055 = ROLLBACK_0023.with_name("0055_hospital_setup_support_admins.rollback.sql")
# MIGRATION 0056 (staff alerts) is rolled back next.
ROLLBACK_0056 = ROLLBACK_0023.with_name("0056_staff_alerts.rollback.sql")
# MIGRATION 0059 (support desk) is the newest, so it is rolled back first.
ROLLBACK_0059 = ROLLBACK_0023.with_name("0059_support_desk.rollback.sql")


# MIGRATIONS 0029-0031 (guardian consent, request periods, breach ledger) are newer than the cutover, so the snapshot the 0023 rollback restores
# `clinical_app` from cannot contain them. The DAO paths these pre-cutover modules exercise now reach some of those objects (`record_consent`
# consults the guardian policy and writes `consents.authorised_by`), and the readiness check reads their catalogue entries. The legacy role is
# therefore given the same SELECT/INSERT the request roles hold on them -- no more -- so those modules keep running the DAO under a role of
# the pre-cutover shape. Row-level policies need nothing here: the 0023 rollback's own loop gives `clinical_app` a permissive policy on every
# org-scoped table that exists when it runs, these included. The final state's privileges are asserted by the data11 cutover tests, not here.
POST_CUTOVER_GRANTS = """
DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'guardian_consent_policy_versions', 'guardians', 'guardian_authorisations', 'guardian_authorisation_events',
        'data_principal_request_period_versions', 'breach_incidents', 'breach_evidence', 'breach_reports', 'breach_report_events',
        'breach_affected_persons', 'breach_notice_deliveries'
    ]
    LOOP
        IF to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE format('GRANT SELECT, INSERT ON public.%I TO clinical_app', t);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'consents' AND column_name = 'authorised_by') THEN
        GRANT SELECT (authorised_by), INSERT (authorised_by) ON public.consents TO clinical_app;
    END IF;
    -- migration 0060 (India privacy): the two new tables, the consent's notice columns, whose login is a guardian's, and the three functions
    IF to_regclass('public.patient_erasures') IS NOT NULL THEN
        GRANT SELECT, INSERT ON public.data_contact_versions, public.patient_erasures TO clinical_app;
        GRANT UPDATE (cancelled_by, cancelled_at, cancel_reason) ON public.patient_erasures TO clinical_app;
        GRANT SELECT (notice_version, notice_sha256), INSERT (notice_version, notice_sha256) ON public.consents TO clinical_app;
        GRANT SELECT (guardian_id), INSERT (guardian_id) ON public.patient_logins TO clinical_app;
        GRANT EXECUTE ON FUNCTION public.patient_login_guardian(UUID, UUID, TIMESTAMPTZ) TO clinical_app;
        GRANT EXECUTE ON FUNCTION public.erasure_complete_due(UUID) TO clinical_app;
    END IF;
END
$$;
"""


def sql() -> str:
    return (
        ROLLBACK_0059.read_text(encoding="utf-8")
        + "\n"
        + ROLLBACK_0056.read_text(encoding="utf-8")
        + "\n"
        + ROLLBACK_0055.read_text(encoding="utf-8")
        + "\n"
        + ROLLBACK_0054.read_text(encoding="utf-8")
        + "\n"
        + ROLLBACK_0053.read_text(encoding="utf-8")
        + "\n"
        + ROLLBACK_0052.read_text(encoding="utf-8")
        + "\n"
        + ROLLBACK_0049.read_text(encoding="utf-8")
        + "\n"
        + ROLLBACK_0045.read_text(encoding="utf-8")
        + "\n"
        + ROLLBACK_0044.read_text(encoding="utf-8")
        + "\n"
        + ROLLBACK_0024.read_text(encoding="utf-8")
        + "\n"
        + ROLLBACK_0023.read_text(encoding="utf-8")
        + "\n"
        + POST_CUTOVER_GRANTS
    )


def apply(connection) -> None:
    """Return the schema in `connection` to the state before the cutover migration (a no-op if it already is). Does not commit."""
    with connection.cursor() as cur:
        cur.execute("SELECT to_regclass('clinical_private.legacy_app_grants') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute(sql())


def apply_dsn(dsn: str) -> None:
    """The same, for a test that is already running and only needs the legacy roles back before it connects as them."""
    import psycopg

    with psycopg.connect(dsn, autocommit=False) as connection:
        apply(connection)
        connection.commit()
