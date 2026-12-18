"""
B11 -- the classification the bound-role harness (`clinical/tests/bound_roles.py`) reads. The ONE place a test module, a test or a
data-access method is declared exempt from, or routed differently under, `CLINICAL_TEST_BOUND_ROLES=1`. Every entry carries its reason.
`docs/review/B11_BOUND_ROLE_SUITE_COVERAGE.md` is generated from this file plus a measured run.

Classes:
  RUN-BOUND-OK       runs unchanged under the bound roles (nothing here)
  ADAPTED            runs under the bound roles through a harness adaptation (token registry, legacy-session adoption, cookie translation)
  EXEMPT-WITH-REASON the module is not run bound: the harness is not installed for it, it runs exactly as in the default run
"""

from __future__ import annotations

# ── data-access methods and the database role the harness runs them as ───────────────────────────────────────────────────────────
# Default: every public method runs as `clinical_web` (tenant_mode='web') for a staff/patient session, and as `clinical_worker` when
# its session is the worker's system principal. The sets below are the exceptions, each with the production fact that justifies it.

#: production runs these on the authenticator connection (`_get_auth_data_access`, clinical/auth_endpoints.py, credential_endpoints.py)
AUTH_METHODS = frozenset(
    {
        "login",
        "patient_login",
        "patient_login_resolving",
        "patient_login_verified_email",
        "patient_login_email",
        "patient_login_phone",
        "set_own_patient_phone",
        "begin_second_factor_enrolment",
        "complete_second_factor_enrolment",
        "change_own_password",
        "change_own_patient_password",
        # the patient's own "forgot my password" (a code, then a new password): the credential plane, like the change above
        "patient_reset_accounts",
        # 0061: the same lookup by MOBILE NUMBER, for a patient who holds a login with a number and no address. Same
        # plane, same reason: it reads a credential before anyone is signed in.
        "patient_reset_accounts_by_phone",
        "reset_own_patient_password_by_code",
        "reset_user_password",
        "issue_mfa_enrolment_code",
        "request_mfa_recovery",
        "approve_mfa_recovery",
        # MIGRATION 0024 / hospital onboarding (WP3, docs/review/ONBOARDING_DESIGN.md section 9): the methods of the credential plane. The login that names no
        # organisation, the invitation lookup / activation / password-reset completion (the token is the credential; they call `auth_*` functions and read the
        # factor) and the step-up ticket (it verifies the Administrator's own authenticator code) run on the AUTHENTICATOR connection in production.
        "login_resolving",
        "inspect_invitation",
        "begin_invitation_activation",
        "complete_invitation_activation",
        "complete_password_reset",
        "issue_admin_step_up",
        # MIGRATION 0051 (hospital network only): the sign-in pre-check reads every organisation's network list BEFORE any credential
        # (`auth_endpoints._staff_network_verdict`, on the authenticator connection, which holds SELECT on three columns of the table)
        "staff_network_precheck",
    }
)

#: production runs this through the operator provisioning CLI as the INSERT-only role `clinical_app` (tenant_mode='provision')
PROVISION_METHODS = frozenset({"provision_organisation"})

#: SETUP calls. No served route reaches them: production creates organisations and users through the provisioning CLI and the
#: Administrator route `create_staff_user`; the suite uses these as FIXTURE builders. They run as the database owner (not exercised
#: under a restricted role) and are listed in the coverage document with their call counts so the gap is visible.
OWNER_METHODS = frozenset(
    {
        "create_organisation",
        "create_user",
    }
)

#: worker-only database functions (`worker_active_organisations`, `worker_job_bind`): production calls these from the two workers
WORKER_METHODS = frozenset({"list_active_organisation_ids", "_create_system_session"})

# ── modules not run under the bound roles ────────────────────────────────────────────────────────────────────────────────────────
# module basename (without .py) -> reason. EVERY entry is a statement that the module's subject is not reachable, or not meaningful,
# through a restricted role; none is "it failed".
EXEMPT_MODULES: dict[str, str] = {
    "test_db_guard": "spawns a nested pytest process to test the disposable-database guard; the nested process inherits the option and has no restricted roles to install",
}

# ── single tests not run under the bound roles ───────────────────────────────────────────────────────────────────────────────────
# pytest nodeid fragment ("module.py::Class::test" or "module.py::test") -> reason. Only the tests below are exempt; every other test of the
# same module runs bound. The reasons are the four kinds the triage found (docs/review/B11_BOUND_ROLE_SUITE_COVERAGE.md section 4).
_COOKIE = (
    "legacy session-id contract: asserts the login cookie IS the session id (a UUID), or reads / ages / audits the session row by it; under the bound mode the "
    "cookie is a 256-bit token and the row id is an internal key that authenticates nothing (the bound behaviour is asserted in test_stab_data11_application_cutover.py "
    "TestLogin and test_b11_http_real_login_bound_roles.py)"
)
_DSN = (
    "legacy wiring: breaks the database or the configuration by editing CLINICAL_DSN to test /readyz or the anonymous refusal; the bound mode connects with "
    "CLINICAL_WEB_DSN / CLINICAL_AUTH_DSN (the bound equivalents are in test_stab_data11_application_cutover.py section F and test_verify_data11_http_surface.py)"
)
_CLOCK = (
    "injected clock: drives the idle / absolute session timers with a fake clock; a bound session takes its timestamps from the DATABASE clock "
    "(DATA11_APPLICATION_CUTOVER.md section 7, stated limit); bound expiry is asserted in test_verify_data11_sessions_and_authenticator.py"
)
_BOUND_SEMANTICS = "the bound mode refuses by design what the legacy mode allowed: {}"
_WORKER_DSN = (
    "legacy wiring: asserts what the worker does when CLINICAL_DSN is unset; under the bound mode the worker reads CLINICAL_WORKER_DSN (clinical/tenancy.py), which the "
    "harness sets, so unsetting CLINICAL_DSN changes nothing (the bound equivalents are in test_stab_data11_application_cutover.py section F)"
)

EXEMPT_TESTS: dict[str, str] = {
    # cookie / session id
    "test_w132_staff_login_route.py::TestTheCookie::test_the_value_is_a_real_session_id_the_route_minted": _COOKIE,
    "test_w132_staff_login_route.py::TestTheSessionRecordsWhoConnected::test_the_route_fills_ip_address_and_user_agent_with_what_the_client_presented": _COOKIE,
    "test_vf07_trusted_proxies.py::test_through_the_route_an_untrusted_peer_cannot_write_its_own_address_into_the_session_or_the_audit": _COOKIE,
    "test_vf07_trusted_proxies.py::test_through_the_route_a_configured_proxy_names_the_client_and_a_spoofed_left_hop_is_ignored": _COOKIE,
    "test_vf07_trusted_proxies.py::test_through_the_route_with_nothing_configured_the_header_is_ignored_even_from_a_proxy_address": _COOKIE,
    "test_w173_session_ids_not_in_audit.py::TestStaffLoginAndLogout::test_neither_row_holds_the_session_id_and_they_correlate": _COOKIE,
    "test_w173_session_ids_not_in_audit.py::TestStaffLoginAndLogout::test_two_sessions_carry_two_references": _COOKIE,
    "test_w173_session_ids_not_in_audit.py::TestPatientLoginAndLogout::test_neither_row_holds_the_session_id_and_they_correlate": _COOKIE,
    "test_w173_session_ids_not_in_audit.py::TestAdministratorEndsASession::test_the_target_is_recorded_as_a_reference_only": _COOKIE,
    "test_w137_patient_backend.py::TestThePatientLogoutIsAuditedInItsOwnOrganisation::test_the_organisations_own_auditor_finds_the_patient_logout": _COOKIE,
    "test_w137_patient_backend.py::TestThePatientLogoutIsAuditedInItsOwnOrganisation::test_the_positive_twin_each_organisation_sees_exactly_its_own": _COOKIE,
    "test_w121_audit_optin_identifier.py::TestTheCreatorsStillRecordTheirIds::test_login_records_the_session_id_not_the_session_repr": _COOKIE,
    "test_w138_patient_portal_api.py::TestAnExpiredPatientSessionIsRefusedAtEveryPortalRoute": _COOKIE,
    "test_w138_patient_portal_api.py::TestEveryPortalRefusalIsOnePairOnEveryRoute": _COOKIE,
    "test_w139_remaining_w132_items.py::TestEveryStaffRefusalIsOnePairOnEveryRouteIncludingLogout": _COOKIE,
    # configuration wiring
    "test_w126m_readiness_reports_schema_state.py::TestReadinessConsultsMigrationState": _DSN,
    "test_w143_adoption_proves_the_generation.py::TestARealPreSecurityDatabaseIsRefused::test_readiness_refuses_the_historical_database_after_a_refused_adoption": _DSN,
    "test_w143_adoption_proves_the_generation.py::TestARealPreSecurityDatabaseIsRefused::test_readiness_refuses_a_historical_database_whose_history_says_current": _DSN,
    "test_w147_migration_0003_retraction.py::TestReadinessCannotReportHealthyForTheWrongGeneration": _DSN,
    "test_w149_migration_0004_amendment.py::TestReadinessCannotReportHealthyForTheWrongGeneration": _DSN,
    "test_service_probes.py::TestReadinessTouchesTheDatabase": _DSN,
    "test_w132_database_state_is_not_disclosed.py": _DSN,
    "test_w132_login_refusal_parity.py::TestEveryRefusalIsOneAnswer::test_the_three_database_states_are_indistinguishable": _DSN,
    "test_w139_remaining_w132_items.py::TestTheOrgIdInTheLoginBodyIsLoadBearingAndNotAnOracle::test_the_known_gap_a_malformed_body_still_discriminates_DATABASE_state": _DSN,
    "test_stab_data11_application_cutover.py::TestTheWiringIsPinned::test_the_default_is_bound_and_only_an_explicit_setting_selects_legacy": (
        "asserts that NO role DSN is configured in the process environment; the harness configures them (that is the point of the option)"
    ),
    "test_processing_services.py::test_the_api_starts_and_is_ready_without_the_clinical_database_setting": _WORKER_DSN,
    "test_processing_services.py::test_each_missing_or_invalid_setting_is_named": _WORKER_DSN,
    "test_worker_clinical_dsn_fail_closed.py::TestSubmissionWorkerFailsClosed::test_refuses_to_start_when_clinical_dsn_unset": _WORKER_DSN,
    "test_worker_clinical_dsn_fail_closed.py::TestExceptionRetryWorkerFailsClosed::test_refuses_and_exits_nonzero_when_clinical_dsn_unset": _WORKER_DSN,
    # clocks
    "test_identity.py::TestSessions::test_idle_timeout_expires_and_activity_refreshes_it": _CLOCK,
    "test_identity.py::TestSessions::test_absolute_cap_is_not_extended_by_activity": _CLOCK,
    "test_patient_identity.py::TestPatientSessionPolicy::test_the_idle_window_expires_at_exactly_the_timeout": _CLOCK,
    "test_patient_identity.py::TestPatientSessionPolicy::test_activity_never_extends_the_absolute_cap": _CLOCK,
    "test_w133_revocation.py::TestTheRevokedCredentialsLiveSessionsAreDead::test_r7_revoking_twice_keeps_the_first_instant": _CLOCK,
    "test_w133_staff_revocation.py::TestStaffRevocationReachesLiveSessions::test_disabling_twice_keeps_the_first_instant": _CLOCK,
    # the bound mode's documented differences
    "test_w132_logout.py::TestAStaffSessionCanEndItself::test_logging_out_twice_does_not_rewrite_the_record": _BOUND_SEMANTICS.format(
        "a token that has been ended can no longer bind, so a second logout with it is the generic refusal, not an idempotent no-op (replay is asserted in test_stab_data11_application_cutover.py)"
    ),
    "test_w132_logout.py::TestAPatientSessionCanEndItself::test_logging_out_twice_does_not_rewrite_the_record": _BOUND_SEMANTICS.format(
        "a token that has been ended can no longer bind, so a second logout with it is the generic refusal, not an idempotent no-op"
    ),
    "test_stab_auth14_credential_lifecycle.py::TestResetUserPassword::test_an_administrator_hands_over_a_password_and_everything_that_should_follows": _BOUND_SEMANTICS.format(
        "`reset_user_password` runs on the authenticator, which holds no UPDATE on `sessions`; the target's sessions are ended by the route in a SECOND call on the request role "
        "(DATA11_APPLICATION_CUTOVER.md section 3; asserted over HTTP in test_verify_data11_http_surface.py AUTH-14)"
    ),
    "test_w133_revocation.py::TestAtomicity::test_r12_a_failure_inside_the_body_leaves_no_success_row_and_no_revocation": (
        "injects a failure at the SQL statement `UPDATE patient_sessions`; the bound path ends patient sessions through the definer function "
        "`tenant_patient_sessions_terminate_login`, so the seam the test patches does not exist there (atomicity of the bound path: test_stab_data11_application_cutover.py TestLogoutAndRevocation)"
    ),
    "test_clinical_db_fixture.py::test_dsn_without_opt_in_stops_the_geper_session_before_any_connection": (
        "spawns a nested pytest process to test the disposable-database guard (the same reason as test_db_guard); the nested process inherits the option and has no restricted roles to install"
    ),
    "test_closure_auth15_mandatory_mfa.py::TestUnenrolledUsersGetNothing::test_the_system_principal_is_not_staff_and_is_exempt": (
        "in the bound mode a system principal is a worker marker bound through `worker_job_bind`, not a `sessions` row, so `session_valid` of its id is refused by design "
        "(test_stab_data11_application_cutover.py TestTheWorker)"
    ),
}

# ── W9: modules / tests not run with the mandatory second factor ON (CLINICAL_TEST_BOUND_ROLES_MFA=1) ─────────────────────────────────
# They still run bound exactly as in the plain bound run (the MFA pin of the suite applies). Each entry says why the module's subject cannot be
# meaningful with the harness enrolling its users; none is "it failed". Filled from the measured run (see docs/review/B11_BOUND_ROLE_SUITE_COVERAGE.md).
_FACTOR_ITSELF = (
    "the subject is the second factor itself (enrolment, replay / one-time use, backup codes, recovery, injected cipher / verifier faults): enrolling the "
    "account and supplying its code, which is what the option does, would remove the property the test asserts; it runs as in the plain bound run (the suite's pin), "
    "and the production policy is exercised by test_closure_auth15_mandatory_mfa.py and test_b11_http_real_login_bound_roles.py"
)
_UNENROLLED = (
    "asserts what an account WITHOUT an enrolled factor gets (refused login, no session, a 'no factor' flag, a failure reason that only exists when a code is "
    "missing): the option enrols the account at creation / first use, which removes the state the test asserts; the same refusals are asserted with the policy ON "
    "by test_closure_auth15_mandatory_mfa.py and test_b11_http_real_login_bound_roles.py"
)
_MINTED = (
    "hand-minted session: the test inserts / mints a session by SQL for an account that never logs in, so the option never gets the chance to enrol it; under "
    "the mandatory policy the session of an unenrolled account is refused on its first request (AUTH-15), which is correct and is the test's only difference"
)
MFA_EXEMPT_MODULES: dict[str, str] = {
    "test_w164_mfa": _FACTOR_ITSELF,
    "test_closure_auth15_mandatory_mfa": "runs the production policy ON by itself (`_policy_on`) with deliberately unenrolled accounts; "
    + _FACTOR_ITSELF,
    "test_stab_auth15_second_factor_switch": _FACTOR_ITSELF,
    "test_onb52_enrolment_without_org": "runs the production policy ON by itself (`_policy_on`) with deliberately unenrolled accounts; "
    + _FACTOR_ITSELF,
}
MFA_EXEMPT_TESTS: dict[str, str] = {
    "test_identity.py::TestTotp": _FACTOR_ITSELF,
    "test_w121_audit_optin_identifier.py::TestBackupCodesAreNotWrittenToTheAuditLog": _FACTOR_ITSELF,
    "test_w121_audit_optin_identifier.py::TestTheExposureReportCountsRealRows::test_the_report_finds_nothing_after_the_fix": _FACTOR_ITSELF,
    "test_stab_auth03_data07_login_races.py::TestOneTimeCodesAreSpentOnce": _FACTOR_ITSELF,
    "test_stab_data11_application_cutover.py::TestSecondFactorThroughTheBoundRole": _FACTOR_ITSELF,
    "test_verify_data11_http_surface.py::TestAuth14OnTheBoundRoles::test_staff_creation_gives_a_user_who_cannot_log_in_until_a_second_factor_is_enrolled": _UNENROLLED,
    "test_verify_data11_http_surface.py::TestSensitiveValuesAreWhereTheyShouldBeAndNowhereElse::test_the_whole_enrolment_login_and_credential_lifecycle_with_the_server_logging_every_statement": _FACTOR_ITSELF,
    "test_staff_directory_endpoints.py::TestFieldVisibility::test_mfa_is_a_flag_only": _UNENROLLED,
    # MIGRATION 0024 / hospital onboarding (WP3): the directory test that asserts the derived state `mfa_pending` (an account with NO factor, which cannot log in)
    "test_onb_dao_profile.py::TestTheDirectory::test_the_states": _UNENROLLED,
    "test_closure_auth14_password_policy.py::TestEveryPathAppliesThePolicy::test_the_first_enrolment_new_password": _UNENROLLED,
    "test_w139_remaining_w132_items.py::TestEveryFailurePathSpendsTheSamePasswordWork::test_all_eight_staff_failure_reasons_spend_exactly_one_verification": _UNENROLLED,
    "test_verify_data11_pooling_and_transactions.py::TestTheBindingTableLifecycle::test_the_real_data_access_layer_on_one_pooled_connection_serves_a_b_and_nobody_in_any_order": _MINTED,
    "test_verify_data11_http_surface.py::TestEveryOperationAgainstHostileInput::test_the_credential_presented_in_the_wrong_place_or_form_authenticates_nobody": _MINTED,
}
