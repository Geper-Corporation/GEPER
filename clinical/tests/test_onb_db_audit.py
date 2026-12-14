"""
HOSPITAL ONBOARDING, migration 0024 (work package WP1): THE AUDIT TRAIL OF THE NEW FUNCTIONS, scenario H of the design ("real actor ids; a missing actor fails
closed; no secret in the trail"). Real logins on the final schema; scratch PostgreSQL only.

One scripted run of the WHOLE onboarding path through the database's own functions (two-custodian bootstrap, activation, session minting, registration of a
hospital, an initial-administrator invitation and its activation, a staff invitation and its activation, a password-reset invitation and completion, suspension
and two-person reactivation, an operator recovery, a login failure) with UNIQUE MARKER values for every secret that passes through (password hashes, encrypted
factors, backup-code hashes, activation-code hashes, token hashes and the raw tokens). Then, over every audit row the run wrote:

  * every operator act names the BOUND operator as actor (a row of an operator that exists), the bootstrap names nobody and records its operating context,
    every tenant act names the Administrator, every activation names the new user;
  * NO marker, in any column of any audit row; no key of any details object names a secret (checked here independently of the database's own guard);
  * the database's own guard refuses an audit detail that would carry a secret, at any depth, and accepts the ones the functions write;
  * the actions written are exactly the catalogue of the design (2f) for this run: nothing silently missing, nothing unexpected.
"""

import re

import pytest

from clinical.tests.onb_db_support import (
    audit_rows,
    hours,
    last_log_id,
    platform_conn,
    run,
    sha,
    tokens,
    web_conn,
)
from clinical.tests.verify_data11_support import AUTH, login_as, world  # noqa: F401  (fixtures and helpers)

# ruff: noqa: F811

M_PASSWORD = "$2b$04$MARKERPASSWORDHASHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
M_TOTP = "MARKER-ENCRYPTED-TOTP-SECRET"
M_BACKUPS = ["MARKER-BACKUP-CODE-HASH-1", "MARKER-BACKUP-CODE-HASH-2"]
M_ACTIVATION = [
    "MARKER-ACTIVATION-CODE-HASH-0000001",
    "MARKER-ACTIVATION-CODE-HASH-0000002",
    "MARKER-ACTIVATION-CODE-HASH-0000003",
    "MARKER-ACTIVATION-CODE-HASH-0000004",
]
SECRET_KEY = re.compile(r"passw|secret|token|hash|backup|totp|enrol|activation|credential", re.I)


def _keys(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _keys(v)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


@pytest.fixture(scope="module")
def run_log(world):
    """The whole path, once. Returns the facts the tests below check."""
    conn = world.conn
    start = last_log_id(conn)
    markers = [M_PASSWORD, M_TOTP, *M_BACKUPS, *M_ACTIVATION]
    facts: dict = {"start": start}

    # 1. two custodians (no operator exists yet in THIS module's world), activated by their codes
    with platform_conn() as c:
        ids = []
        for i, email in enumerate(("cust.one@platform.test", "cust.two@platform.test")):
            got = run(
                c,
                "SELECT public.platform_bootstrap_create_operator(%s, %s, %s, %s, 'audit scenario on host h1')",
                (email, f"Custodian {i + 1}", M_ACTIVATION[i], hours(24)),
            )
            assert got[0] == "ok", got
            ids.append(got[1][0][0])
        c.commit()
        for op in ids:
            run(c, "SELECT public.platform_cred_mark_verified(%s)", (op,))
            assert (
                run(
                    c,
                    "SELECT public.platform_operator_activate(%s, %s, %s, 9, %s, NULL)",
                    (op, M_PASSWORD, M_TOTP, M_BACKUPS),
                )[0]
                == "ok"
            )
        c.commit()
    c1, c2 = ids
    sessions = {}
    for op in ids:
        raw, digest_ = tokens()
        markers += [raw.hex(), digest_.hex()]
        with platform_conn() as c:
            run(c, "SELECT public.platform_cred_mark_verified(%s)", (op,))
            assert (
                run(
                    c,
                    "SELECT public.platform_mint_session(%s, %s, interval '1 hour', 15, '203.0.113.5', 'agent')",
                    (op, digest_),
                )[0]
                == "ok"
            )
            c.commit()
        sessions[op] = raw

    # 2. custodian one registers a hospital and invites its first administrator; custodian one proposes an operator that custodian two approves
    first_raw, first_hash = tokens()
    markers += [first_raw.hex(), first_hash.hex()]
    with platform_conn(sessions[c1]) as c:
        org = run(
            c,
            'SELECT public.platform_register_organisation(\'Audit Scenario Hospital\', NULL, \'{"city": "Lyon", "authorised_contact_name": "Contact Person"}\'::jsonb)',
        )[1][0][0]
        assert (
            run(
                c,
                "SELECT public.platform_invite_initial_administrator(%s, 'first.admin@h.test', %s, %s)",
                (org, first_hash, hours(72)),
            )[0]
            == "ok"
        )
        x = run(
            c,
            "SELECT public.platform_operator_propose('x@platform.test', 'Xavier', 'support_agent', %s, %s)",
            (M_ACTIVATION[2], hours(24)),
        )[1][0][0]
        c.commit()
    with platform_conn(sessions[c2]) as c:
        assert run(c, "SELECT public.platform_operator_approve(%s)", (x,))[0] == "ok"
        c.commit()

    # 3. the first administrator activates (password, factor and backup codes: all markers), is given a session, and invites staff, then resets a password
    a = login_as(AUTH)
    try:
        admin = run(
            a,
            "SELECT * FROM public.auth_invitation_activate(%s, %s, %s, 5, %s::text[], 'First Admin', '203.0.113.9')",
            (first_hash, M_PASSWORD, M_TOTP, M_BACKUPS),
        )[1][0][0]
        a.commit()
        sess_raw, sess_hash = tokens()
        markers += [sess_raw.hex(), sess_hash.hex()]
        world.conn.execute("UPDATE users SET auth_verified_at = now() WHERE user_id = %s", (admin,))
        assert (
            run(
                a, "SELECT public.mint_session(%s, %s, %s, interval '1 hour', 30, NULL, NULL)", (admin, org, sess_hash)
            )[0]
            == "ok"
        )
        a.commit()
    finally:
        a.close()
    staff_raw, staff_hash = tokens()
    reset_raw, reset_hash = tokens()
    markers += [staff_raw.hex(), staff_hash.hex(), reset_raw.hex(), reset_hash.hex()]
    with web_conn(sess_raw) as c:
        assert (
            run(
                c,
                "SELECT public.tenant_invitation_create('staff.one@h.test', %s, ARRAY['Interpreter'], NULL, '2 days')",
                (staff_hash,),
            )[0]
            == "ok"
        )
        c.commit()
    a = login_as(AUTH)
    try:
        staff = run(
            a,
            "SELECT * FROM public.auth_invitation_activate(%s, %s, %s, 6, %s::text[], 'Staff One', NULL)",
            (staff_hash, M_PASSWORD, M_TOTP, M_BACKUPS),
        )[1][0][0]
        a.commit()
    finally:
        a.close()
    with web_conn(sess_raw) as c:
        assert run(c, "SELECT public.tenant_password_reset_invite(%s, %s, NULL)", (staff, reset_hash))[0] == "ok"
        assert run(c, 'SELECT public.tenant_organisation_update_profile(\'{"city": "Paris"}\'::jsonb)')[0] == "ok"
        c.commit()
    a = login_as(AUTH)
    try:
        assert (
            run(a, "SELECT * FROM public.auth_password_reset_complete(%s, %s, NULL)", (reset_hash, M_PASSWORD))[0]
            == "ok"
        )
        a.commit()
    finally:
        a.close()

    # 4. suspension, two-person reactivation, a recovery, a disable, a password change, a logout and a login failure
    with platform_conn(
        sessions[c1]
    ) as c:  # the proposed operator lost their first code: a fresh one is issued, and they activate with it
        assert (
            run(c, "SELECT public.platform_operator_issue_activation(%s, %s, %s)", (x, M_ACTIVATION[3], hours(24)))[0]
            == "ok"
        )
        c.commit()
    with platform_conn() as c:
        run(c, "SELECT public.platform_cred_mark_verified(%s)", (x,))
        assert (
            run(
                c,
                "SELECT public.platform_operator_activate(%s, %s, %s, 11, %s, NULL)",
                (x, M_PASSWORD, M_TOTP, M_BACKUPS),
            )[0]
            == "ok"
        )
        c.commit()
    with platform_conn(sessions[c1]) as c:
        assert run(c, "SELECT public.platform_set_organisation_status(%s, 'suspended', 'scenario')", (org,))[0] == "ok"
        assert run(c, "SELECT public.platform_organisation_request_reactivation(%s, 'scenario')", (org,))[0] == "ok"
        assert (
            run(
                c,
                "SELECT public.platform_operator_recovery_request(%s, 'video_id_check', 'ticket-1', 'verifier')",
                (x,),
            )[0]
            == "ok"
        )
        c.commit()
    with platform_conn(sessions[c2]) as c:
        assert run(c, "SELECT public.platform_set_organisation_status(%s, 'active', 'scenario')", (org,))[0] == "ok"
        assert (
            run(
                c,
                "SELECT public.platform_operator_recovery_approve(%s, 'in_person_id_check', 'ticket-1', 'verifier', %s, %s)",
                (x, M_ACTIVATION[3], hours(24)),
            )[0]
            == "ok"
        )
        assert run(c, "SELECT public.platform_operator_set_disabled(%s, true, 'scenario')", (x,))[0] == "ok"
        assert (
            run(
                c,
                "SELECT public.platform_operator_change_password(%s, NULL)",
                ("$2b$04$MARKERPASSWORDHASHnew" + "y" * 30,),
            )[0]
            == "ok"
        )
        c.commit()
    markers.append("$2b$04$MARKERPASSWORDHASHnew")
    with platform_conn() as c:
        assert (
            run(c, "SELECT public.platform_audit_login_failure(%s, 'invalid_second_factor', '203.0.113.7')", (c1,))[0]
            == "ok"
        )
        assert run(c, "SELECT public.platform_session_end(%s)", (sha(sessions[c1]),))[0] == "ok"
        c.commit()

    facts.update(
        org=org,
        c1=c1,
        c2=c2,
        x=x,
        admin=admin,
        staff=staff,
        markers=markers,
        raw_tokens=[first_raw, staff_raw, reset_raw, sess_raw],
    )
    facts["rows"] = audit_rows(conn, since=start)
    return facts


EXPECTED_ACTIONS = {
    "platform_operator_bootstrapped", "platform_operator_activated", "platform_session_minted", "organisation_registered", "initial_administrator_invited",
    "platform_operator_proposed", "platform_operator_approved", "role_assigned", "invitation_accepted", "user_activated", "second_factor_enrolled", "session_minted",
    "staff_invited", "password_reset_invited", "organisation_profile_updated", "password_reset_completed", "organisation_suspended",
    "organisation_reactivation_requested", "platform_mfa_recovery_requested", "platform_operator_activation_reissued", "organisation_reactivated",
    "platform_mfa_recovery_approved", "platform_operator_disabled", "platform_password_changed", "platform_login_failed", "platform_session_ended",
}  # fmt: skip


class TestTheAuditTrailOfTheWholePath:
    def test_the_actions_written_are_exactly_the_catalogue_of_the_design(self, run_log):
        actions = {r[4] for r in run_log["rows"]}
        assert actions == EXPECTED_ACTIONS, actions ^ EXPECTED_ACTIONS

    def test_every_operator_act_names_an_operator_that_exists_and_the_right_organisation(self, world, run_log):
        operators = {r[0] for r in world.conn.execute("SELECT operator_id FROM platform_operators")}
        operator_rows = [r for r in run_log["rows"] if r[3] == "PlatformOperator"]
        assert len(operator_rows) >= 18
        for log_id, org, user, role, action, rtype, rid, outcome, details in operator_rows:
            assert details.get("actor_kind") == "platform_operator", (action, details)
            if action == "platform_login_failed":
                assert (
                    user is None and outcome == "denied"
                )  # nobody was authenticated: the attempted operator is the RESOURCE, not the actor
                assert rid == str(run_log["c1"])
            else:
                assert user in operators, (action, user)
                assert outcome == "success"
        by_action = {r[4]: r for r in operator_rows}
        assert (
            by_action["organisation_registered"][2] == run_log["c1"]
            and by_action["organisation_registered"][1] == run_log["org"]
        )
        assert by_action["platform_operator_approved"][2] == run_log["c2"] and by_action["platform_operator_approved"][
            8
        ]["proposed_by"] == str(run_log["c1"])
        assert by_action["organisation_reactivated"][2] == run_log["c2"] and by_action["organisation_reactivated"][8][
            "requested_by"
        ] == str(run_log["c1"])
        assert by_action["organisation_suspended"][2] == run_log["c1"]
        # the two persons of every two-person act are two rows with two different actors
        pairs = [
            ("platform_mfa_recovery_requested", "platform_mfa_recovery_approved"),
            ("organisation_reactivation_requested", "organisation_reactivated"),
        ]
        for first, second in pairs:
            assert by_action[first][2] != by_action[second][2], (first, second)

    def test_the_bootstrap_names_nobody_and_records_the_operating_context(self, run_log):
        rows = [r for r in run_log["rows"] if r[4] == "platform_operator_bootstrapped"]
        assert len(rows) == 2 and all(r[3] == "PlatformBootstrap" and r[2] is None and r[1] is None for r in rows)
        assert all(
            r[8]["operating_context"] == "audit scenario on host h1" and r[8]["actor_kind"] == "bootstrap_custodian"
            for r in rows
        )

    def test_tenant_acts_name_the_administrator_and_activations_name_the_new_user(self, run_log):
        by_action = {}
        for r in run_log["rows"]:
            by_action.setdefault(r[4], []).append(r)
        for action in ("staff_invited", "password_reset_invited", "organisation_profile_updated"):
            tenant_rows = [r for r in by_action[action] if r[3] == "Administrator"]
            assert tenant_rows and all(r[2] == run_log["admin"] and r[1] == run_log["org"] for r in tenant_rows), action
        for action in ("invitation_accepted", "user_activated", "second_factor_enrolled", "password_reset_completed"):
            assert all(r[3] is None and r[1] == run_log["org"] for r in by_action[action]), action
        assert {r[2] for r in by_action["user_activated"]} == {run_log["admin"], run_log["staff"]}
        assert by_action["password_reset_completed"][0][2] == run_log["staff"]
        # the role assignments: the first administrator is their own assigner, the staff member's role was assigned by the Administrator who invited them
        assigned = {r[8]["target_user_id"]: r[2] for r in by_action["role_assigned"]}
        assert assigned == {str(run_log["admin"]): run_log["admin"], str(run_log["staff"]): run_log["admin"]}

    def test_no_secret_appears_in_any_column_of_any_audit_row(self, run_log):
        for row in run_log["rows"]:
            text = " ".join(str(v) for v in row)
            for marker in run_log["markers"]:
                assert marker not in text, (row[4], marker)
        assert len(run_log["markers"]) >= 20  # the run really did pass that many secrets through the functions

    def test_no_details_key_names_a_secret_and_the_free_text_the_functions_accept_is_bounded(self, run_log):
        for row in run_log["rows"]:
            for key in _keys(row[8]):
                assert not SECRET_KEY.search(key), (row[4], key)
        # personal data of the authorised contact never reached the trail
        text = str([r[8] for r in run_log["rows"]])
        assert "Contact Person" not in text

    def test_no_marker_is_in_the_tables_either_where_it_should_not_be_the_invitation_stores_only_a_hash(
        self, world, run_log
    ):
        rows = world.conn.execute(
            "SELECT token_hash FROM staff_invitations WHERE org_id = %s", (run_log["org"],)
        ).fetchall()
        assert rows and all(len(bytes(r[0])) == 32 for r in rows)
        text = repr(
            world.conn.execute(
                "SELECT i::text FROM staff_invitations i WHERE org_id = %s", (run_log["org"],)
            ).fetchall()
        )
        for raw in run_log["raw_tokens"]:
            assert (
                raw.hex() not in text and raw not in str(text).encode()
            )  # the token is never stored: only its SHA-256 (bytea) is


class TestTheAuditHelperRefusesASecretAtAnyDepth:
    """The helper is internal (no role executes it); the superuser calls it here only to prove its guard."""

    CALL = "SELECT public._platform_audit(NULL, NULL, 'PlatformOperator', 'probe', 'probe', 'x', 'success', %s::jsonb, NULL)"

    @pytest.mark.parametrize(
        "details",
        (
            '{"password_hash": "x"}', '{"Token": "x"}', '{"a": {"b": {"my_secret": 1}}}', '{"list": [{"backup_codes": 1}]}', '{"x": [[{"TOTP_secret": 1}]]}',
            '{"activation_code": "x"}', '{"enrolment_code": "x"}', '{"credential": "x"}', '{"token_hash": "x"}',
        ),
    )  # fmt: skip
    def test_a_details_object_with_a_secret_named_key_is_refused_and_nothing_is_written(self, world, details):
        psycopg = pytest.importorskip("psycopg")
        before = last_log_id(world.conn)
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            world.conn.execute(self.CALL, (details,))
        assert last_log_id(world.conn) == before

    @pytest.mark.parametrize(
        "details",
        ('{}', '{"org_code": "x", "changes": {"city": {"old": null, "new": "Lyon"}}}', '{"roles": ["Administrator"], "expires_at": "2026-01-01", "email": "a@b.cc"}', '[]', 'null'),
    )  # fmt: skip
    def test_the_details_the_functions_actually_write_are_accepted(self, world, details):
        before = last_log_id(world.conn)
        world.conn.execute(self.CALL, (details,))
        assert last_log_id(world.conn) == before + 1

    def test_the_helper_is_not_executable_by_any_role_so_an_application_cannot_forge_an_operator_row(self, world):
        for role in (
            "clinical_web",
            "clinical_worker",
            "clinical_auth",
            "clinical_app",
            "clinical_retention",
            "clinical_platform",
        ):
            c = login_as(role)
            try:
                got = run(c, self.CALL, ("{}",))
                assert got[0] == "err" and got[1] == "42501", (role, got)
            finally:
                c.close()
