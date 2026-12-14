"""
HOSPITAL ONBOARDING, migration 0024 AS AMENDED BY WP1b: (A) THE PLATFORM ROLE'S READS ARE TIED TO THE OPERATOR BINDING and (B) THE PROFILE FUNCTIONS REFUSE A
VALUE THAT DOES NOT FIT ITS COLUMN AS A CHECK REFUSAL (23514), never as a type error (22001) or a NOT NULL error (23502).

Real logins on the final schema (0001..0024, from schema.sql); scratch PostgreSQL only.

  A. Before WP1b `clinical_platform` read `organisations`, `audit_log` (operator rows) and `staff_invitations` (initial-administrator rows) through row
     policies that did not depend on the binding: only the application's bind protected READS, while every mutation was bound (finding F-1 of WP2.md).
     Now the three policies require `platform_operator_is_bound()`: TRUE only in a transaction bound (by `platform_bind_session`) to an operator who is
     STILL active. Unbound = zero rows (not an error: the shape of the tenant policies). The two operator tables and `schema_migrations` keep their
     unbound reach ON PURPOSE (login reads the operator row before any session exists): that residual is pinned below, so nobody mistakes it for a gap
     that was forgotten and nobody closes it by accident.
  B. `country` is char(2) and `name` is NOT NULL: the patch and registration functions now check them before the assignment.
"""

import json
import uuid

import pytest

from clinical.tests.onb_db_support import (
    digest,
    fresh_org,
    make_ops,
    new_operator,
    new_platform_session,
    platform_conn,
    run,
    sha,
    web_conn,
)
from clinical.tests.verify_data11_support import (  # noqa: F401  (fixtures and helpers)
    APP,
    AUTH,
    RETENTION,
    WEB,
    WORKER,
    login_as,
    world,
)

# ruff: noqa: F811


@pytest.fixture(scope="module")
def ops(world):
    return make_ops(world.conn)


@pytest.fixture(scope="module")
def seeded(world, ops):
    """One organisation (registered by an operator through the real function, so an operator audit row and an invitation exist), one tenant audit row,
    one non-initial-administrator invitation. Returns the facts the reads are compared with."""
    conn = world.conn
    with platform_conn(ops.t1) as c:
        org = run(c, "SELECT public.platform_register_organisation('Bound Reads Hospital', NULL, '{}'::jsonb)")[1][0][0]
        assert (
            run(
                c,
                "SELECT public.platform_invite_initial_administrator(%s, 'first.admin@h.test', %s, now() + interval '2 days')",
                (org, sha(b"bound-reads-token")),
            )[0]
            == "ok"
        )
        c.commit()
    other, admin, _token = fresh_org(conn, "Bound Reads Tenant")
    conn.execute(
        "INSERT INTO audit_log (org_id, \"timestamp\", actor_role, action, outcome) VALUES (%s, now(), 'Administrator', 'bound_reads_tenant_event', 'success')",
        (other,),
    )
    conn.execute(
        "INSERT INTO staff_invitations (org_id, email, purpose, proposed_roles, token_hash, expires_at, created_by_user) "
        "VALUES (%s, 'staff@h.test', 'staff_member', ARRAY['Interpreter'], %s, now() + interval '1 day', %s)",
        (other, sha(b"staff-member-token"), admin),
    )
    return {"org": org, "tenant_org": other}


READS = (
    ("organisations", "SELECT count(*) FROM public.organisations"),
    ("audit_log", "SELECT count(*) FROM public.audit_log"),
    ("staff_invitations", "SELECT count(*) FROM public.staff_invitations"),
)


def _count(c, sql):
    got = run(c, sql)
    assert got[0] == "ok", got
    return got[1][0][0]


class TestTheReadsAreTiedToTheBinding:
    @pytest.mark.parametrize("table, sql", READS)
    def test_unbound_the_platform_role_sees_zero_rows_and_bound_it_sees_them(self, world, ops, seeded, table, sql):
        with platform_conn() as c:  # a real login, NO binding
            assert _count(c, sql) == 0, table
        with platform_conn(ops.t1) as c:  # the same role, bound
            assert _count(c, sql) >= 1, table

    def test_every_column_and_every_shape_of_unbound_read_is_empty_not_just_the_count(self, world, ops, seeded):
        with platform_conn() as c:
            for sql in (
                "SELECT org_id, name FROM public.organisations",
                "SELECT * FROM public.organisations WHERE org_id = %(o)s",
                "SELECT log_id, action FROM public.audit_log ORDER BY log_id",
                "SELECT invitation_id, email FROM public.staff_invitations",
                "SELECT o.name FROM public.organisations o JOIN public.staff_invitations i ON i.org_id = o.org_id",
                "SELECT (SELECT count(*) FROM public.audit_log), (SELECT count(*) FROM public.organisations)",
            ):
                got = run(c, sql, {"o": seeded["org"]})
                assert got[0] == "ok", (sql, got)
                assert got[1] == [] or got[1] == [(0, 0)], (sql, got)

    def test_bound_the_row_filters_are_unchanged_operator_audit_rows_and_initial_administrator_invitations_only(
        self, world, ops, seeded
    ):
        with platform_conn(ops.t1) as c:
            assert {r[0] for r in c.execute("SELECT DISTINCT actor_role FROM public.audit_log")} <= {
                "PlatformOperator",
                "PlatformBootstrap",
            }
            assert _count(c, "SELECT count(*) FROM public.audit_log WHERE action = 'bound_reads_tenant_event'") == 0
            assert (
                _count(c, "SELECT count(*) FROM public.staff_invitations WHERE purpose <> 'initial_administrator'") == 0
            )
            assert (
                _count(c, "SELECT count(*) FROM public.staff_invitations WHERE purpose = 'initial_administrator'") >= 1
            )
            assert run(c, "SELECT count(*) FROM public.organisations WHERE org_id = %s", (seeded["org"],)) == (
                "ok",
                [(1,)],
            )

    def test_the_binding_does_not_outlive_its_transaction(self, world, ops, seeded):
        with platform_conn(ops.t1) as c:
            assert _count(c, "SELECT count(*) FROM public.organisations") >= 1
            c.commit()  # the next statement opens a NEW transaction on the same connection: unbound again
            assert _count(c, "SELECT count(*) FROM public.organisations") == 0
            c.rollback()
            c.execute("SELECT * FROM public.platform_bind_session(%s)", (sha(ops.t1),)).fetchall()
            assert _count(c, "SELECT count(*) FROM public.organisations") >= 1

    def test_an_operator_disabled_after_the_bind_sees_nothing_in_the_same_transaction(self, world):
        operator = new_operator(world.conn, role="support_admin", bootstrap=True)
        token = new_platform_session(world.conn, operator)
        with platform_conn(token) as c:
            assert _count(c, "SELECT count(*) FROM public.organisations") >= 1
            # the superuser (a DBA, or the disable function in another transaction) disables the operator: the predicate re-reads the operator row
            world.conn.execute(
                "UPDATE platform_operators SET status = 'disabled', disabled_at = now(), disabled_by = %s WHERE operator_id = %s",
                (operator, operator),
            )
            assert _count(c, "SELECT count(*) FROM public.organisations") == 0
            assert _count(c, "SELECT count(*) FROM public.audit_log") == 0
            assert _count(c, "SELECT count(*) FROM public.staff_invitations") == 0

    def test_a_pending_or_never_bound_operator_cannot_be_bound_so_it_never_reads(self, world):
        pending = new_operator(world.conn, status="pending_activation", created_by=None, bootstrap=True)
        token = new_platform_session(
            world.conn, pending
        )  # a session row for a pending operator (a DBA-made inconsistency)
        with platform_conn() as c:
            assert run(c, "SELECT * FROM public.platform_bind_session(%s)", (sha(token),))[0] == "err"
            assert _count(c, "SELECT count(*) FROM public.organisations") == 0

    def test_another_connection_of_the_same_operator_is_bound_separately(self, world, ops, seeded):
        """The binding key is (backend pid, transaction id): a bound connection does not bind any other."""
        with platform_conn(ops.t1) as bound, platform_conn() as unbound:
            assert _count(bound, "SELECT count(*) FROM public.organisations") >= 1
            assert _count(unbound, "SELECT count(*) FROM public.organisations") == 0

    def test_nothing_changes_for_any_other_role(self, world, ops, seeded):
        """The amended policies are `TO clinical_platform` only: the tenant roles' policies are exactly what they were."""
        org, _admin, token = fresh_org(world.conn, "Bound Reads Web Probe")
        with web_conn(token) as c:
            assert _count(c, "SELECT count(*) FROM public.staff_invitations") >= 0
            assert run(c, "SELECT count(*) FROM public.organisations WHERE org_id = %s", (org,)) == ("ok", [(1,)])
        for role in (WORKER, RETENTION, APP):
            c = login_as(role)
            try:
                got = run(c, "SELECT count(*) FROM public.organisations")
                assert got[0] == "ok" or got[1] == "42501", (role, got)
            finally:
                c.close()

    def test_the_policies_are_exactly_these_and_carry_the_predicate(self, world):
        rows = world.conn.execute(
            "SELECT tablename, policyname, cmd, roles::text[], qual FROM pg_policies WHERE schemaname = 'public' AND roles::text[] @> ARRAY['clinical_platform'] ORDER BY 1, 2"
        ).fetchall()
        by = {(r[0], r[1]): r for r in rows}
        assert set(by) == {
            ("organisations", "platform_read"),
            ("audit_log", "platform_read"),
            ("staff_invitations", "platform_initial_administrator"),
            ("platform_operators", "platform_all"),
            ("platform_operator_backup_codes", "platform_all"),
        }, set(by)
        for key in (
            ("organisations", "platform_read"),
            ("audit_log", "platform_read"),
            ("staff_invitations", "platform_initial_administrator"),
        ):
            _t, _n, cmd, roles, qual = by[key]
            assert cmd == "SELECT" and roles == ["clinical_platform"] and "platform_operator_is_bound()" in qual, (
                key,
                qual,
            )
        assert "actor_role" in by[("audit_log", "platform_read")][4]
        assert "initial_administrator" in by[("staff_invitations", "platform_initial_administrator")][4]
        for key in (("platform_operators", "platform_all"), ("platform_operator_backup_codes", "platform_all")):
            assert by[key][2] == "ALL" and by[key][4] == "true", (key, by[key])  # the documented residual, below

    def test_the_predicate_is_a_stable_definer_function_only_the_platform_role_may_execute(self, world):
        row = world.conn.execute(
            "SELECT p.prosecdef, p.provolatile, p.prorettype::regtype::text, p.proconfig, p.proowner::regrole::text, p.proacl::text "
            "FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname = 'platform_operator_is_bound'"
        ).fetchone()
        assert row[0] is True and row[1] == "s" and row[2] == "boolean"
        assert row[3] == ["search_path=pg_catalog, public, pg_temp"], row[3]
        assert not any(e.startswith("=") for e in row[5].strip("{}").split(",")), row[5]  # PUBLIC holds nothing
        for role in (WEB, WORKER, AUTH, APP, RETENTION):
            c = login_as(role)
            try:
                got = run(c, "SELECT public.platform_operator_is_bound()")
                assert got[0] == "err" and got[1] == "42501", (role, got)
            finally:
                c.close()
        with platform_conn() as c:
            assert run(c, "SELECT public.platform_operator_is_bound()") == ("ok", [(False,)])
        with platform_conn(world_token(world)) as c:
            assert run(c, "SELECT public.platform_operator_is_bound()") == ("ok", [(True,)])

    def test_the_function_reads_no_binding_of_another_transaction_of_the_same_connection(self, world):
        token = world_token(world)
        with platform_conn(token) as c:
            c.commit()  # the binding row of the finished transaction is still in the private table
            assert run(c, "SELECT public.platform_operator_is_bound()") == ("ok", [(False,)])


def world_token(world):
    operator = new_operator(world.conn, role="support_agent", bootstrap=True)
    return new_platform_session(world.conn, operator)


class TestWhatStaysReadableWithoutABindingAndWhy:
    """ONB-41 (migration 0025) TURNED THE 0024 RESIDUAL INTO ITS OPPOSITE, ON PURPOSE. The operator row is still readable before any session exists (login
    looks the operator up), but ONLY in the columns that are not credentials; the three credential columns and the backup-code table are unreadable and the
    counters are unwritable for the platform role, whatever the binding. `schema_migrations` stays readable by the unauthenticated /readyz probe."""

    def test_unbound_the_operator_row_is_readable_without_its_credentials_and_the_migration_history_is_readable(self, world, ops):
        with platform_conn() as c:
            assert _count(c, "SELECT count(*) FROM public.platform_operators") >= 3
            assert _count(c, "SELECT count(*) FROM public.schema_migrations") >= 25
            assert run(c, "SELECT email, status, locked_until, activation_code_set FROM public.platform_operators LIMIT 1")[0] == "ok"
            for sql in (
                "SELECT password_hash FROM public.platform_operators LIMIT 1",
                "SELECT totp_secret FROM public.platform_operators LIMIT 1",
                "SELECT activation_code_hash FROM public.platform_operators LIMIT 1",
                "SELECT * FROM public.platform_operators LIMIT 1",
                "SELECT count(*) FROM public.platform_operator_backup_codes",
            ):
                got = run(c, sql)
                assert got[0] == "err" and got[1] == "42501", (sql, got)
                c.rollback()

    def test_unbound_the_platform_role_can_update_nothing_on_the_operator_tables(self, world, ops):
        with platform_conn() as c:
            for sql in (
                "UPDATE public.platform_operators SET failed_login_attempts = failed_login_attempts WHERE false",
                "UPDATE public.platform_operators SET auth_verified_at = now()",
                "UPDATE public.platform_operators SET role = 'support_admin'",
                "UPDATE public.platform_operators SET password_hash = 'x'",
                "UPDATE public.platform_operators SET status = 'active'",
                "UPDATE public.platform_operator_backup_codes SET used_at = now()",
            ):
                got = run(c, sql)
                assert got[0] == "err" and got[1] == "42501", (sql, got)
                c.rollback()


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# B. COUNTRY AND NAME: A CHECK REFUSAL, NEVER A TYPE ERROR
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

TENANT_PATCH = "SELECT public.tenant_organisation_update_profile(%s::jsonb)"


def _is_check_refusal(got, constraint):
    assert got[0] == "err" and got[1] == "23514" and constraint in got[2], got


class TestCountryAndNameAreRefusedAsChecksByEveryFunctionThatWritesThem:
    @pytest.mark.parametrize(
        "country",
        ("FRA", "usa", " FRA ", "F", "F" * 100, "FR1", "ééé", "\U0001f600\U0001f600\U0001f600"),
    )
    def test_the_operator_update_refuses_every_bad_country_with_23514_and_changes_nothing(self, world, ops, country):
        with platform_conn(ops.t1) as c:
            org = run(
                c,
                'SELECT public.platform_register_organisation(%s, NULL, \'{"country": "FR"}\'::jsonb)',
                (f"Country {uuid.uuid4().hex[:8]}",),
            )[1][0][0]
            c.commit()
        stamp = world.conn.execute("SELECT updated_at FROM organisations WHERE org_id = %s", (org,)).fetchone()[0]
        before = digest(world.conn, ("organisations", "audit_log"))
        with platform_conn(ops.t2) as c:
            got = run(
                c,
                "SELECT public.platform_update_organisation(%s, %s::jsonb, %s)",
                (org, json.dumps({"country": country}), stamp),
            )
            _is_check_refusal(got, "organisations_country_code")
            assert got[1] != "22001"
        assert digest(world.conn, ("organisations", "audit_log")) == before

    def test_the_administrator_update_refuses_a_long_country_and_a_valid_one_is_still_accepted(self, world):
        org, _user, token = fresh_org(world.conn, "Country Tenant")
        before = digest(world.conn, ("organisations", "audit_log"))
        with web_conn(token) as c:
            _is_check_refusal(
                run(c, TENANT_PATCH, (json.dumps({"city": "Lyon", "country": "FRA"}),)), "organisations_country_code"
            )
        assert (
            digest(world.conn, ("organisations", "audit_log")) == before
        )  # the valid city sent alongside was not applied either
        with web_conn(token) as c:
            got = run(c, TENANT_PATCH, (json.dumps({"country": "FR", "city": "Lyon"}),))
            assert got[0] == "ok" and set(got[1][0][0]["changes"]) == {"country", "city"}
            c.commit()
        assert world.conn.execute("SELECT country FROM organisations WHERE org_id = %s", (org,)).fetchone()[0] == "FR"

    def test_json_null_and_blank_still_clear_the_country_and_two_letters_are_stored_as_sent(self, world, ops):
        with platform_conn(ops.t1) as c:
            org = run(
                c,
                'SELECT public.platform_register_organisation(%s, NULL, \'{"country": "GB"}\'::jsonb)',
                (f"Clear {uuid.uuid4().hex[:8]}",),
            )[1][0][0]
            c.commit()
        for patch, expected in (({"country": None}, None), ({"country": "  "}, None), ({"country": " DE "}, "DE")):
            stamp = world.conn.execute("SELECT updated_at FROM organisations WHERE org_id = %s", (org,)).fetchone()[0]
            with platform_conn(ops.t1) as c:
                got = run(
                    c, "SELECT public.platform_update_organisation(%s, %s::jsonb, %s)", (org, json.dumps(patch), stamp)
                )
                assert got[0] == "ok", (patch, got)
                c.commit()
            assert (
                world.conn.execute("SELECT country FROM organisations WHERE org_id = %s", (org,)).fetchone()[0]
                == expected
            )

    def test_every_other_profile_field_over_its_limit_is_the_same_class_of_refusal(self, world, ops):
        """The audit of the other length-limited columns of `_organisation_apply_patch`: each is TEXT limited by `organisations_profile_lengths` or
        `organisations_name_length`, which already refuse with 23514, so no value reaches a type error. One boundary pair per column proves it."""
        limits = {
            "address_line1": 200, "address_line2": 200, "city": 100, "region": 100, "postal_code": 20, "phone": 40, "general_email": 320,
            "authorised_contact_name": 200, "authorised_contact_email": 320, "authorised_contact_phone": 40, "external_reference": 200,
            "deployment_label": 100, "deployment_notes": 2000,
        }  # fmt: skip
        with platform_conn(ops.t1) as c:
            org = run(
                c,
                "SELECT public.platform_register_organisation(%s, NULL, '{}'::jsonb)",
                (f"Limits {uuid.uuid4().hex[:8]}",),
            )[1][0][0]
            c.commit()
        for field, limit in limits.items():
            for length, ok in ((limit, True), (limit + 1, False)):
                stamp = world.conn.execute("SELECT updated_at FROM organisations WHERE org_id = %s", (org,)).fetchone()[
                    0
                ]
                with platform_conn(ops.t1) as c:
                    got = run(
                        c,
                        "SELECT public.platform_update_organisation(%s, %s::jsonb, %s)",
                        (org, json.dumps({field: "x" * length}), stamp),
                    )
                    if ok:
                        assert got[0] == "ok", (field, length, got)
                        c.commit()
                    else:
                        _is_check_refusal(got, "organisations_profile_lengths")

    @pytest.mark.parametrize("bad", (None, "", "   "))
    def test_a_name_that_is_null_or_blank_is_refused_as_the_name_check_not_as_a_null_violation(self, world, ops, bad):
        with platform_conn(ops.t1) as c:
            org = run(
                c,
                "SELECT public.platform_register_organisation(%s, NULL, '{}'::jsonb)",
                (f"Name {uuid.uuid4().hex[:8]}",),
            )[1][0][0]
            c.commit()
        stamp = world.conn.execute("SELECT updated_at FROM organisations WHERE org_id = %s", (org,)).fetchone()[0]
        before = digest(world.conn, ("organisations", "audit_log"))
        with platform_conn(ops.t1) as c:
            got = run(
                c,
                "SELECT public.platform_update_organisation(%s, %s::jsonb, %s)",
                (org, json.dumps({"name": bad}), stamp),
            )
            _is_check_refusal(got, "organisations_name_length")
            assert got[1] != "23502"
        assert digest(world.conn, ("organisations", "audit_log")) == before

    def test_a_name_of_201_characters_is_still_the_name_check(self, world, ops):
        with platform_conn(ops.t1) as c:
            org = run(
                c,
                "SELECT public.platform_register_organisation(%s, NULL, '{}'::jsonb)",
                (f"Long {uuid.uuid4().hex[:8]}",),
            )[1][0][0]
            c.commit()
        stamp = world.conn.execute("SELECT updated_at FROM organisations WHERE org_id = %s", (org,)).fetchone()[0]
        with platform_conn(ops.t1) as c:
            _is_check_refusal(
                run(
                    c,
                    "SELECT public.platform_update_organisation(%s, %s::jsonb, %s)",
                    (org, json.dumps({"name": "n" * 201}), stamp),
                ),
                "organisations_name_length",
            )

    def test_the_refusal_carries_the_constraint_name_in_the_diagnostics(self, world, ops):
        """The application layers read `diag.constraint_name`: the raised error must carry it exactly like a real CHECK violation."""
        import psycopg

        with platform_conn(ops.t1) as c:
            with pytest.raises(psycopg.errors.CheckViolation) as info:
                c.execute(
                    'SELECT public.platform_register_organisation(%s, NULL, \'{"country": "FRA"}\'::jsonb)',
                    (f"Diag {uuid.uuid4().hex[:8]}",),
                )
            assert info.value.diag.constraint_name == "organisations_country_code"
            assert info.value.diag.table_name == "organisations" and info.value.sqlstate == "23514"
