"""
HOSPITAL ONBOARDING, migration 0024 (work package WP1): THE TWO-CUSTODIAN BOOTSTRAP AND OPERATOR ACTIVATION, as REAL LOGINS (`clinical_platform`) on the
final schema, starting from an installation with NO operator at all. Scratch PostgreSQL only.

  * the two custodians are created `pending_activation`, the e-mail is lower-cased, the audit row carries the operating context (who ran it, from where)
    and no secret; a THIRD attempt is refused for good (42501 `bootstrap_closed`), even if a custodian is later disabled;
  * invalid input (address, context, activation expiry) is refused and creates nothing; a duplicate address is refused by the unique key;
  * activation by code needs the fresh single-use verification mark the platform writes after it verified the code, consumes the code, stores the
    password hash, the encrypted factor, its last used step and the backup-code hashes; an expired code or a stale mark is refused; a proposed operator
    cannot activate before a DIFFERENT operator_admin approves.
"""

import pytest

from clinical.tests.onb_db_support import (
    audit_rows,
    hours,
    last_log_id,
    new_operator,
    new_platform_session,
    platform_conn,
    run,
)
from clinical.tests.verify_data11_support import world  # noqa: F401  (fixture)

# ruff: noqa: F811

HASH20 = "h" * 30  # an activation-code hash: the database only checks its length (20..200)


def _err(got, sqlstate, prefix=""):
    assert got[0] == "err" and got[1] == sqlstate and prefix in got[2], got


@pytest.fixture()
def empty_platform(world):
    """No operator at all (the state of a new installation). Function-scoped; organisations that refer to operators are removed first."""
    conn = world.conn
    conn.execute(
        "UPDATE organisations SET created_by_operator = NULL, status_changed_by_operator = NULL, reactivation_requested_by = NULL"
    )
    conn.execute(
        "DELETE FROM organisations WHERE registration_channel = 'platform_operator' AND org_id NOT IN (SELECT org_id FROM users)"
    )
    conn.execute("DELETE FROM staff_invitations WHERE purpose = 'initial_administrator'")
    for table in ("platform_sessions", "platform_operator_backup_codes", "platform_operators"):
        conn.execute(f"DELETE FROM {table}")  # noqa: S608
    yield conn


def _mark(connection, operator):
    """What the platform does after verifying a credential: the fresh, single-use verification mark (its own column UPDATE)."""
    return run(
        connection, "SELECT public.platform_cred_mark_verified(%s)", (operator,)
    )


def _bootstrap(connection, email, expires=None, context="run by the test by custodian one on host h1"):
    return run(
        connection,
        "SELECT public.platform_bootstrap_create_operator(%s, %s, %s, %s, %s)",
        (email, "Custodian " + email.split("@")[0], HASH20, expires or hours(24), context),
    )


class TestTheTwoCustodianBootstrap:
    def test_two_custodians_are_created_pending_and_a_third_attempt_is_refused_for_good(self, world, empty_platform):
        before = last_log_id(world.conn)
        with platform_conn() as c:
            first = _bootstrap(c, "Custodian.One@Platform.Test")
            second = _bootstrap(c, "custodian.two@platform.test")
            assert first[0] == second[0] == "ok"
            c.commit()
            _err(_bootstrap(c, "custodian.three@platform.test"), "42501", "bootstrap_closed")
        rows = world.conn.execute(
            "SELECT email, role, status, bootstrap_origin, created_by, approved_by, activation_code_hash IS NOT NULL, password_hash IS NULL "
            "FROM platform_operators ORDER BY email"
        ).fetchall()
        assert rows == [
            ("custodian.one@platform.test", "support_admin", "pending_activation", True, None, None, True, True),
            ("custodian.two@platform.test", "support_admin", "pending_activation", True, None, None, True, True),
        ]  # the address is stored lower-cased; both are admins; neither has a password yet
        logged = audit_rows(world.conn, "platform_operator_bootstrapped", since=before)
        assert len(logged) == 2 and all(r[3] == "PlatformBootstrap" and r[2] is None for r in logged)
        assert all("custodian one" in r[8]["operating_context"] for r in logged)
        assert all("activation" not in str(r[8]).lower() and HASH20 not in str(r[8]) for r in logged)

    def test_the_bootstrap_stays_closed_even_if_a_custodian_is_later_disabled_or_removed_from_view(
        self, world, empty_platform
    ):
        with platform_conn() as c:
            assert _bootstrap(c, "a@platform.test")[0] == "ok" and _bootstrap(c, "b@platform.test")[0] == "ok"
            c.commit()
        world.conn.execute(
            "UPDATE platform_operators SET status = 'disabled', disabled_at = now(), disabled_by = operator_id, password_hash = 'x' WHERE email = 'a@platform.test'"
        )
        with platform_conn() as c:
            _err(
                _bootstrap(c, "c@platform.test"), "42501", "bootstrap_closed"
            )  # the count is of bootstrap-origin rows, whatever their state

    @pytest.mark.parametrize(
        "kwargs, state, prefix",
        (
            ({"email": "not-an-address"}, "22023", "invalid_email"),
            ({"email": "   "}, "22023", "invalid_email"),
            ({"context": ""}, "22023", "invalid_operating_context"),
            ({"context": "x" * 501}, "22023", "invalid_operating_context"),
            ({"expires": hours(-1)}, "22023", "invalid_activation_code"),
            ({"expires": hours(73)}, "22023", "invalid_activation_code"),
        ),
    )
    def test_invalid_input_is_refused_and_nothing_is_created(self, world, empty_platform, kwargs, state, prefix):
        with platform_conn() as c:
            _err(_bootstrap(c, **{"email": "ok@platform.test", **kwargs}), state, prefix)
        assert world.conn.execute("SELECT count(*) FROM platform_operators").fetchone()[0] == 0

    def test_a_duplicate_address_is_refused_by_the_unique_key(self, world, empty_platform):
        with platform_conn() as c:
            assert _bootstrap(c, "dup@platform.test")[0] == "ok"
            got = _bootstrap(c, "DUP@platform.test")
            assert got[0] == "err" and got[1] == "23505"


class TestActivationByCode:
    def _custodian(self, world):
        with platform_conn() as c:
            op = _bootstrap(c, "act@platform.test")[1][0][0]
            c.commit()
        return op

    def _activate(self, c, op, step=7):
        return run(
            c,
            "SELECT public.platform_operator_activate(%s, %s, %s, %s, %s, NULL)",
            (op, "$2b$04$" + "p" * 53, "enc-totp-secret", step, ["bc1", "bc2", "bc3"]),
        )

    def test_it_needs_the_fresh_verification_mark_then_sets_password_and_factor_and_consumes_the_code(
        self, world, empty_platform
    ):
        op = self._custodian(world)
        with platform_conn() as c:
            _err(self._activate(c, op), "28000", "not just verified")  # no mark: the activation code was not verified
            assert _mark(c, op)[0] == "ok"
            assert self._activate(c, op)[0] == "ok"
            c.commit()
            row = world.conn.execute(
                "SELECT status, password_hash IS NOT NULL, totp_secret, totp_enrolled_at IS NOT NULL, totp_last_used_step, activation_code_hash, "
                "activation_code_expires_at, auth_verified_at FROM platform_operators WHERE operator_id = %s",
                (op,),
            ).fetchone()
            assert row == ("active", True, "enc-totp-secret", True, 7, None, None, None)
            assert (
                world.conn.execute(
                    "SELECT count(*) FROM platform_operator_backup_codes WHERE operator_id = %s AND used_at IS NULL",
                    (op,),
                ).fetchone()[0]
                == 3
            )
            assert _mark(c, op)[0] == "ok"
            _err(
                self._activate(c, op), "28000", "no valid activation"
            )  # the code is single use: an active operator with a factor cannot re-activate
        assert any(
            r[4] == "platform_operator_activated" and r[2] == op
            for r in audit_rows(world.conn, "platform_operator_activated")
        )

    def test_an_expired_code_and_a_stale_mark_are_refused(self, world, empty_platform):
        op = self._custodian(world)
        world.conn.execute(
            "UPDATE platform_operators SET activation_code_expires_at = now() - interval '1 minute' WHERE operator_id = %s",
            (op,),
        )
        with platform_conn() as c:
            _mark(c, op)
            _err(self._activate(c, op), "28000", "no valid activation")
            c.rollback()
        world.conn.execute(
            "UPDATE platform_operators SET activation_code_expires_at = now() + interval '1 hour', auth_verified_at = now() - interval '2 minutes' WHERE operator_id = %s",
            (op,),
        )
        with platform_conn() as c:
            _err(self._activate(c, op), "28000", "not just verified")  # a mark older than 60 seconds does not count

    def test_a_proposed_operator_cannot_activate_before_a_second_admin_approves(self, world, empty_platform):
        a1 = new_operator(world.conn, "p.a1@platform.test", "support_admin", bootstrap=True)
        a2 = new_operator(world.conn, "p.a2@platform.test", "support_admin", bootstrap=True)
        t1, t2 = new_platform_session(world.conn, a1), new_platform_session(world.conn, a2)
        with platform_conn(t1) as c:
            x = run(
                c,
                "SELECT public.platform_operator_propose('x@platform.test', 'Xavier', 'support_agent', %s, now() + interval '1 day')",
                (HASH20,),
            )[1][0][0]
            c.commit()
        with platform_conn() as c:
            _mark(c, x)
            _err(self._activate(c, x), "28000", "no valid activation")  # not approved yet
            c.rollback()
        with platform_conn(t1) as c:
            _err(
                run(c, "SELECT public.platform_operator_approve(%s)", (x,)), "42501", "two_person_rule"
            )  # the proposer cannot approve
        with platform_conn(t2) as c:
            assert run(c, "SELECT public.platform_operator_approve(%s)", (x,))[1] == [(True,)]
            c.commit()
        with platform_conn() as c:
            _mark(c, x)
            assert self._activate(c, x)[0] == "ok"
            c.commit()
        assert world.conn.execute(
            "SELECT status, role, created_by, approved_by FROM platform_operators WHERE operator_id = %s", (x,)
        ).fetchone() == ("active", "support_agent", a1, a2)
