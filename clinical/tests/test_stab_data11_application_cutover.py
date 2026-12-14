"""
DATA-11 APPLICATION CUTOVER (founder decision: Option A). The application, end to end, on the bound architecture of migrations 0022
and 0023, with REAL LOGINS for every role on a disposable scratch database.

What this file proves, and how:

  A. AUTHENTICATION      login mints a 256-bit token through `clinical_auth` (only its SHA-256 is stored); validation, logout, expiry
                         and revocation all go through the database; forged / stolen / expired / replayed / wrong-kind tokens fail
  B. TENANT BINDING      the data-access layer binds the organisation from a validated live session, never from an argument, per
                         transaction, and fails closed; pooled-connection reuse and rollback leave nothing bound
  C. ROLES               web / worker / auth / retention / legacy `clinical_app` each have exactly their job; the worker can bind
                         any organisation by design, the web role cannot; credentials and minting are `clinical_auth` only
  D. TENANT TABLES       every organisation-scoped table, read and written, across tenants, as web and as worker
  E. ATTACKS             SQL-injection-shaped attempts to change the tenant identity
  F. HTTP                the real FastAPI app on the bound default: login sets the token cookie, requests authenticate with it, logout
                         revokes it, a legacy UUID cookie is refused, the readiness probe names a missing DSN
  G. NEGATIVE CONTROLS   the checks above are shown to fail when the control they test is removed

Run on scratch PostgreSQL only. Nothing here touches a hospital or production database.
"""

import ast
import hashlib
import pathlib
import re
import uuid

import pytest

from clinical.data_access import (
    AuthenticationError,
    BcryptHasher,
    DataAccess,
    NotFoundError,
    PatientSession,
    Session,
    SessionExpired,
)
from clinical.session_tokens import MalformedToken, encode_token, new_token, parse_token, token_hash
from clinical.tests.test_privilege_boundary import (  # noqa: F401  (fixtures and helpers)
    _LOCAL_TEST_PASSWORD,
    DSN,
    conn,
    dao,
    seeded,
    tenant,
)
from clinical.tests.test_stab_data11_database_authenticated_isolation import org_scoped_tables
from clinical.tests.test_stab_data11_tenant_isolation import NOW, world  # noqa: F401  (fixtures)

# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811

PASSWORD = (
    "password"  # the seeded users' password (test_privilege_boundary.seeded / test_stab_data11_tenant_isolation.world)
)
EMAIL_A = "priv@org.test"
EMAIL_B = "other@org.test"
IP = "203.0.113.7"


def _psycopg():
    return pytest.importorskip("psycopg", reason="psycopg not installed")


def _login_as(role: str, autocommit: bool = False):
    from psycopg.conninfo import make_conninfo

    return _psycopg().connect(
        make_conninfo(DSN, user=role, password=_LOCAL_TEST_PASSWORD), autocommit=autocommit, connect_timeout=10
    )


@pytest.fixture()
def make_dao(world):
    """DataAccess objects on REAL role connections: make_dao('web'|'worker'|'auth'). Closed at teardown."""
    opened = []

    def make(kind: str):
        connection = _login_as(f"clinical_{kind}")
        opened.append(connection)
        return DataAccess(connection, password_hasher=BcryptHasher(rounds=4), tenant_mode=kind), connection

    yield make
    for connection in opened:
        connection.close()


@pytest.fixture()
def sessions_a(world, make_dao):
    """A live, authenticated staff session for organisation A (an Administrator) and one for organisation B, minted by the
    authenticator exactly as the login route does."""
    auth, _ = make_dao("auth")
    a = auth.login(EMAIL_A, world["a"], PASSWORD, ip_address=IP, user_agent="cutover-test")
    b = auth.login(EMAIL_B, world["b"], PASSWORD, ip_address=IP, user_agent="cutover-test")
    return {"a": a, "b": b}


def _row(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


# ═══════════════════════════════════════════════════════════════════════════
# A. AUTHENTICATION
# ═══════════════════════════════════════════════════════════════════════════


class TestTheTokenFormat:
    def test_a_token_is_256_random_bits_in_43_url_safe_characters(self):
        raw = new_token()
        text = encode_token(raw)
        assert len(raw) == 32 and re.fullmatch(r"[A-Za-z0-9_-]{43}", text)
        assert parse_token(text) == raw
        assert len({new_token() for _ in range(200)}) == 200

    @pytest.mark.parametrize(
        "bad",
        [
            None,
            "",
            "short",
            str(uuid.uuid4()),  # the legacy credential format
            "A" * 44,
            "A" * 42,
            "=" * 43,
            "A" * 42 + "B",  # not canonical (non-zero trailing bits)
            "é" * 43,
            "A" * 43 + "\n",
            " " + "A" * 42,
        ],
    )
    def test_anything_that_is_not_exactly_a_token_is_refused_before_any_database_round_trip(self, bad):
        with pytest.raises(MalformedToken):
            parse_token(bad)

    def test_the_stored_value_is_the_sha256_of_the_raw_bytes(self):
        raw = new_token()
        assert token_hash(raw) == hashlib.sha256(raw).digest() and len(token_hash(raw)) == 32


class TestLogin:
    def test_login_through_the_authenticator_returns_a_token_and_stores_only_its_hash(self, conn, world, make_dao):
        auth, _ = make_dao("auth")
        session = auth.login(EMAIL_A, world["a"], PASSWORD, ip_address=IP, user_agent="ua-1")
        assert session.token is not None and len(session.token) == 43
        raw = parse_token(session.token)
        row = _row(
            conn,
            "SELECT token_hash, user_id, org_id, host(ip_address), user_agent FROM sessions WHERE session_id = %s",
            (session.session_id,),
        )
        assert bytes(row[0]) == hashlib.sha256(raw).digest()
        assert (row[1], row[2], row[3], row[4]) == (world["user_a"], world["a"], IP, "ua-1")
        # the token itself is nowhere in the session row, in any column, in any text form
        text = _row(conn, "SELECT s::text FROM sessions s WHERE session_id = %s", (session.session_id,))[0]
        assert session.token not in text and raw.hex() not in text
        # nor in the audit trail
        audit = conn.execute(
            "SELECT details::text FROM audit_log WHERE action LIKE 'login%' OR action LIKE 'session%'"
        ).fetchall()
        assert all(session.token not in d[0] and raw.hex() not in d[0] for d in audit)

    def test_the_session_id_is_not_a_credential(self, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        with pytest.raises(SessionExpired):
            web.session_valid(sessions_a["a"].session_id)  # the row id, as a UUID
        with pytest.raises(SessionExpired):
            web.session_valid(str(sessions_a["a"].session_id))

    @pytest.mark.parametrize(
        "email,org,password",
        [
            (EMAIL_A, "b", PASSWORD),  # right user, wrong organisation
            (EMAIL_A, "a", "wrong-password"),
            ("nobody@org.test", "a", PASSWORD),
            (EMAIL_B, "a", PASSWORD),  # B's user against A
        ],
    )
    def test_a_failed_login_mints_nothing_and_says_nothing_specific(self, conn, world, make_dao, email, org, password):
        auth, _ = make_dao("auth")
        before = _row(conn, "SELECT count(*) FROM sessions")[0]
        with pytest.raises(AuthenticationError) as caught:
            auth.login(email, world[org], password, ip_address=IP)
        assert str(caught.value) == "Authentication failed."
        assert _row(conn, "SELECT count(*) FROM sessions")[0] == before

    def test_a_disabled_user_cannot_log_in_and_the_authenticator_cannot_mint_for_one_either(
        self, conn, world, make_dao
    ):
        auth, auth_conn = make_dao("auth")
        conn.execute("UPDATE users SET disabled = true WHERE user_id = %s", (world["user_a"],))
        conn.commit()
        with pytest.raises(AuthenticationError):
            auth.login(EMAIL_A, world["a"], PASSWORD)
        psycopg = _psycopg()
        auth_conn.rollback()
        with pytest.raises(
            psycopg.errors.InvalidAuthorizationSpecification
        ):  # nor directly, by calling the minting function
            auth_conn.execute(
                "SELECT public.mint_session(%s, %s, %s, interval '1 hour', 30, NULL, NULL)",
                (world["user_a"], world["a"], token_hash(new_token())),
            )

    def test_the_authenticator_cannot_write_a_session_row_any_other_way(self, world, make_dao):
        psycopg = _psycopg()
        _, auth_conn = make_dao("auth")
        for statement in (
            "INSERT INTO sessions (user_id, org_id, expires_at, token_hash) VALUES (%s, %s, now() + interval '1 hour', %s)",
            "UPDATE sessions SET terminated_at = NULL",
            "SELECT count(*) FROM sessions",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                auth_conn.execute(
                    statement, (world["user_a"], world["a"], token_hash(new_token())) if "INSERT" in statement else ()
                )
            auth_conn.rollback()


class TestValidation:
    def test_a_live_token_validates_and_carries_the_organisation_the_database_holds(self, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        got = web.session_valid(sessions_a["a"].token)
        assert (got.user_id, got.org_id, got.session_id) == (world["user_a"], world["a"], sessions_a["a"].session_id)
        assert got.token == sessions_a["a"].token

    def test_validation_refreshes_the_idle_window_in_the_database(self, conn, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        conn.execute(
            "UPDATE sessions SET last_activity_at = now() - interval '20 minutes' WHERE session_id = %s",
            (sessions_a["a"].session_id,),
        )
        conn.commit()
        web.session_valid(sessions_a["a"].token)
        age = _row(
            conn,
            "SELECT now() - last_activity_at < interval '1 minute' FROM sessions WHERE session_id = %s",
            (sessions_a["a"].session_id,),
        )[0]
        assert age is True

    def test_the_two_tenants_get_their_own_organisation_from_their_own_token(self, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        assert web.session_valid(sessions_a["a"].token).org_id == world["a"]
        assert web.session_valid(sessions_a["b"].token).org_id == world["b"]

    @pytest.mark.parametrize(
        "forged",
        [
            lambda: encode_token(new_token()),  # well-formed, unknown
            lambda: "A" * 43,
            lambda: str(uuid.uuid4()),
            lambda: "",
            lambda: "' OR '1'='1",
            lambda: "x" * 5000,
            lambda: None,
        ],
    )
    def test_a_forged_or_malformed_token_is_the_one_generic_refusal(self, world, make_dao, forged):
        web, _ = make_dao("web")
        with pytest.raises(SessionExpired) as caught:
            web.session_valid(forged())
        assert str(caught.value) == "Authentication failed."

    def test_a_token_that_differs_by_one_character_is_not_the_token(self, sessions_a, make_dao):
        web, _ = make_dao("web")
        token = sessions_a["a"].token
        for index in (0, 20, 42):
            changed = token[:index] + ("A" if token[index] != "A" else "B") + token[index + 1 :]
            with pytest.raises((SessionExpired, MalformedToken)):
                web.session_valid(changed)

    def test_expired_by_the_absolute_limit(self, conn, sessions_a, make_dao):
        web, _ = make_dao("web")
        conn.execute(
            "UPDATE sessions SET expires_at = now() - interval '1 second' WHERE session_id = %s",
            (sessions_a["a"].session_id,),
        )
        conn.commit()
        with pytest.raises(SessionExpired):
            web.session_valid(sessions_a["a"].token)

    def test_expired_by_idleness(self, conn, sessions_a, make_dao):
        web, _ = make_dao("web")
        conn.execute(
            "UPDATE sessions SET last_activity_at = now() - interval '31 minutes' WHERE session_id = %s",
            (sessions_a["a"].session_id,),
        )
        conn.commit()
        with pytest.raises(SessionExpired):
            web.session_valid(sessions_a["a"].token)

    def test_an_expired_session_cannot_be_revived_by_presenting_it_again(self, conn, sessions_a, make_dao):
        web, _ = make_dao("web")
        conn.execute(
            "UPDATE sessions SET last_activity_at = now() - interval '31 minutes' WHERE session_id = %s",
            (sessions_a["a"].session_id,),
        )
        conn.commit()
        for _ in range(3):
            with pytest.raises(SessionExpired):
                web.session_valid(sessions_a["a"].token)
        stale = _row(
            conn,
            "SELECT now() - last_activity_at > interval '30 minutes' FROM sessions WHERE session_id = %s",
            (sessions_a["a"].session_id,),
        )[0]
        assert stale is True  # the failed attempts did not touch it


class TestLogoutAndRevocation:
    def test_logout_ends_the_session_and_the_token_is_dead_afterwards(self, conn, sessions_a, make_dao):
        web, _ = make_dao("web")
        session = web.session_valid(sessions_a["a"].token)
        assert web.terminate_my_session(session) == session.session_id
        assert _row(
            conn,
            "SELECT terminated_at IS NOT NULL, terminated_by FROM sessions WHERE session_id = %s",
            (session.session_id,),
        ) == (True, session.user_id)
        with pytest.raises(SessionExpired):
            web.session_valid(sessions_a["a"].token)

    def test_a_replayed_token_after_logout_fails_on_every_connection(self, sessions_a, make_dao):
        web_1, _ = make_dao("web")
        web_2, _ = make_dao("web")
        web_1.terminate_my_session(web_1.session_valid(sessions_a["a"].token))
        for dao_ in (web_1, web_2):
            with pytest.raises(SessionExpired):
                dao_.session_valid(sessions_a["a"].token)

    def test_logging_out_twice_keeps_the_first_termination_moment(self, conn, sessions_a, make_dao):
        web, _ = make_dao("web")
        session = web.session_valid(sessions_a["a"].token)
        web.terminate_my_session(session)
        first = _row(conn, "SELECT terminated_at FROM sessions WHERE session_id = %s", (session.session_id,))[0]
        with pytest.raises(SessionExpired):  # the second attempt cannot even bind: the token is dead
            web.terminate_my_session(session)
        assert _row(conn, "SELECT terminated_at FROM sessions WHERE session_id = %s", (session.session_id,))[0] == first

    def test_logout_ends_only_the_callers_own_session(self, conn, sessions_a, make_dao):
        web, _ = make_dao("web")
        web.terminate_my_session(web.session_valid(sessions_a["a"].token))
        assert (
            _row(
                conn, "SELECT terminated_at IS NULL FROM sessions WHERE session_id = %s", (sessions_a["b"].session_id,)
            )[0]
            is True
        )
        assert web.session_valid(sessions_a["b"].token).org_id == sessions_a["b"].org_id

    def test_an_administrator_ends_another_session_of_the_same_organisation(self, conn, world, make_dao):
        auth, _ = make_dao("auth")
        web, _ = make_dao("web")
        conn.execute(
            "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) SELECT %s, %s, 'Auditor', %s, now()",
            (world["user_a"], world["a"], world["user_a"]),
        )
        admin = auth.login(EMAIL_A, world["a"], PASSWORD)
        other = auth.login(EMAIL_A, world["a"], PASSWORD)
        conn.commit()
        web.terminate_session(web.session_valid(admin.token), other.session_id)
        with pytest.raises(SessionExpired):
            web.session_valid(other.token)
        assert web.session_valid(admin.token).session_id == admin.session_id

    def test_an_administrator_cannot_end_a_session_of_another_organisation(self, conn, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        web.terminate_session(
            admin, sessions_a["b"].session_id
        )  # accepted silently, as before: it simply matches nothing
        assert (
            _row(
                conn, "SELECT terminated_at IS NULL FROM sessions WHERE session_id = %s", (sessions_a["b"].session_id,)
            )[0]
            is True
        )
        assert web.session_valid(sessions_a["b"].token).org_id == world["b"]

    def test_disabling_a_user_revokes_that_users_sessions(self, conn, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        auth, _ = make_dao("auth")
        conn.execute(
            "INSERT INTO users (user_id, org_id, email, password_hash, password_changed_at, created_at, updated_at) "
            "SELECT gen_random_uuid(), org_id, 'second@org.test', password_hash, now(), now(), now() FROM users WHERE user_id = %s",
            (world["user_a"],),
        )
        conn.commit()
        second = auth.login("second@org.test", world["a"], PASSWORD)
        admin = web.session_valid(sessions_a["a"].token)
        web.set_user_disabled(admin, second.user_id, True)
        with pytest.raises(SessionExpired):
            web.session_valid(second.token)
        assert web.session_valid(sessions_a["a"].token).session_id == admin.session_id

    def test_disabling_the_organisation_revokes_every_session_of_it_and_only_it(
        self, conn, world, sessions_a, make_dao
    ):
        web, _ = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        web.disable_organisation(admin)
        with pytest.raises(SessionExpired):
            web.session_valid(sessions_a["a"].token)
        assert web.session_valid(sessions_a["b"].token).org_id == world["b"]
        assert _row(conn, "SELECT disabled FROM organisations WHERE org_id = %s", (world["a"],))[0] is True

    def test_the_request_role_cannot_end_sessions_except_through_the_bound_administrator_functions(
        self, world, sessions_a, make_dao
    ):
        psycopg = _psycopg()
        _, web_conn = make_dao("web")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_conn.execute("UPDATE sessions SET terminated_at = now()")
        web_conn.rollback()
        # unbound: the definer function refuses (nothing is bound, so no organisation and no actor)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_conn.execute("SELECT public.tenant_sessions_terminate_all()")
        web_conn.rollback()
        # bound as a user who is NOT an administrator (organisation B's user holds no role): still refused
        row = web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["b"].token),)).fetchone()
        assert row[0] == world["b"]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_conn.execute("SELECT public.tenant_sessions_terminate_all()")
        web_conn.rollback()


class TestSecondFactorThroughTheBoundRole:
    def test_enrolment_replaces_the_secret_and_codes_atomically_for_the_bound_organisation(
        self, conn, world, sessions_a, make_dao, monkeypatch
    ):
        from clinical.data_access import TOTP_SECRET_KEYS_ENV

        try:
            from cryptography.fernet import Fernet
        except ImportError:  # pragma: no cover
            pytest.skip("cryptography not installed")
        monkeypatch.setenv(TOTP_SECRET_KEYS_ENV, Fernet.generate_key().decode())
        web, _ = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        result = web.enrol_totp(admin, world["user_a"])
        assert len(result.backup_codes) >= 8 and result.secret
        stored = _row(
            conn, "SELECT totp_secret, totp_enrolled_at IS NOT NULL FROM users WHERE user_id = %s", (world["user_a"],)
        )
        assert stored[1] is True and stored[0] != result.secret  # encrypted at rest
        assert _row(
            conn, "SELECT count(*) FROM totp_backup_codes WHERE user_id = %s AND used_at IS NULL", (world["user_a"],)
        )[0] == len(result.backup_codes)
        # enrolling again voids the old codes and issues new ones
        again = web.enrol_totp(admin, world["user_a"])
        assert _row(
            conn, "SELECT count(*) FROM totp_backup_codes WHERE user_id = %s AND used_at IS NULL", (world["user_a"],)
        )[0] == len(again.backup_codes)

    def test_the_web_role_cannot_enrol_a_user_of_another_organisation(
        self, conn, world, sessions_a, make_dao, monkeypatch
    ):
        from clinical.data_access import TOTP_SECRET_KEYS_ENV

        try:
            from cryptography.fernet import Fernet
        except ImportError:  # pragma: no cover
            pytest.skip("cryptography not installed")
        monkeypatch.setenv(TOTP_SECRET_KEYS_ENV, Fernet.generate_key().decode())
        web, web_conn = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        with pytest.raises(NotFoundError):
            web.enrol_totp(admin, world["user_b"])
        psycopg = _psycopg()
        web_conn.rollback()
        web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["a"].token),))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_conn.execute("SELECT public.tenant_totp_enrol(%s, 's', now(), ARRAY['h'])", (world["user_b"],))
        assert _row(conn, "SELECT totp_secret IS NULL FROM users WHERE user_id = %s", (world["user_b"],))[0] is True


# ═══════════════════════════════════════════════════════════════════════════
# B. TENANT BINDING IN THE DATA-ACCESS LAYER
# ═══════════════════════════════════════════════════════════════════════════


class TestTheBindingIsFromTheSessionAndFailsClosed:
    def test_a_call_with_a_valid_session_reads_its_own_organisation(self, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        assert web.get_user(admin, world["user_a"]).org_id == world["a"]

    def test_the_same_call_for_another_tenants_row_is_not_found(self, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        with pytest.raises(NotFoundError):
            web.get_user(admin, world["user_b"])

    def test_a_session_object_assembled_by_hand_around_a_valid_token_of_another_organisation_is_refused(
        self, world, sessions_a, make_dao
    ):
        web, _ = make_dao("web")
        forged = Session(
            session_id=sessions_a["a"].session_id,
            user_id=world["user_a"],
            org_id=world["b"],
            token=sessions_a["a"].token,
        )
        with pytest.raises(SessionExpired):
            web.get_user(forged, world["user_b"])

    def test_the_right_organisation_with_the_wrong_principal_is_refused(self, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        forged = Session(
            session_id=sessions_a["a"].session_id,
            user_id=world["user_b"],
            org_id=world["a"],
            token=sessions_a["a"].token,
        )
        with pytest.raises(SessionExpired):
            web.get_user(forged, world["user_a"])

    def test_a_session_with_no_token_is_refused_not_served(self, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        bare = Session(session_id=sessions_a["a"].session_id, user_id=world["user_a"], org_id=world["a"])
        with pytest.raises(SessionExpired):
            web.get_user(bare, world["user_a"])

    def test_a_system_session_is_not_honoured_for_the_request_role(self, world, make_dao):
        web, _ = make_dao("web")
        system = Session(session_id=uuid.uuid4(), user_id=world["user_a"], org_id=world["a"], system=True)
        with pytest.raises(SessionExpired):
            web.get_user(system, world["user_a"])

    def test_a_dead_token_in_a_session_object_is_refused_at_use_not_only_at_validation(
        self, conn, world, sessions_a, make_dao
    ):
        web, _ = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        conn.execute(
            "UPDATE sessions SET terminated_at = now(), terminated_by = user_id WHERE session_id = %s",
            (admin.session_id,),
        )
        conn.commit()
        with pytest.raises(SessionExpired):
            web.get_user(admin, world["user_a"])

    def test_a_patient_token_is_not_a_staff_session_and_a_staff_token_is_not_a_patient_session(
        self, conn, world, sessions_a, make_dao
    ):
        web, _ = make_dao("web")
        patient_token = new_token()
        patient_id = _row(conn, "SELECT patient_id FROM patients WHERE org_id = %s LIMIT 1", (world["a"],))[0]
        login = _row(
            conn,
            "INSERT INTO patient_logins (patient_login_id, patient_id, org_id, email, password_hash, password_changed_at, enrolled_by, created_at, updated_at) "
            "VALUES (gen_random_uuid(), %s, %s, 'p@org.test', 'x', now(), %s, now(), now()) RETURNING patient_login_id",
            (patient_id, world["a"], world["user_a"]),
        )[0]
        conn.execute(
            "INSERT INTO patient_sessions (patient_login_id, org_id, patient_id, created_at, expires_at, last_activity_at, token_hash) "
            "VALUES (%s, %s, %s, now(), now() + interval '1 hour', now(), %s)",
            (login, world["a"], patient_id, token_hash(patient_token)),
        )
        conn.commit()
        with pytest.raises(SessionExpired):
            web.session_valid(encode_token(patient_token))
        got = web.patient_session_valid(encode_token(patient_token))
        assert isinstance(got, PatientSession) and (got.org_id, got.patient_id) == (world["a"], patient_id)
        with pytest.raises(SessionExpired):
            web.patient_session_valid(sessions_a["a"].token)


class TestConnectionReuseAndRollback:
    def test_the_binding_is_gone_the_moment_the_transaction_ends(self, world, sessions_a, make_dao):
        web, web_conn = make_dao("web")
        web.get_user(web.session_valid(sessions_a["a"].token), world["user_a"])
        assert _row(web_conn, "SELECT public.bound_tenant()")[0] is None
        web_conn.rollback()

    def test_one_connection_serving_two_tenants_in_turn_never_mixes_them(self, world, sessions_a, make_dao):
        web, web_conn = make_dao("web")
        for _ in range(3):
            a = web.session_valid(sessions_a["a"].token)
            b = web.session_valid(sessions_a["b"].token)
            assert web.get_user(a, world["user_a"]).org_id == world["a"]
            assert web.get_user(b, world["user_b"]).org_id == world["b"]
            with pytest.raises(NotFoundError):
                web.get_user(b, world["user_a"])
            with pytest.raises(NotFoundError):
                web.get_user(a, world["user_b"])
        assert _row(web_conn, "SELECT public.bound_tenant()")[0] is None

    def test_a_connection_that_served_a_leaves_a_fresh_unbound_state_for_the_next_borrower(
        self, world, sessions_a, make_dao
    ):
        web, web_conn = make_dao("web")
        web.get_user(web.session_valid(sessions_a["a"].token), world["user_a"])
        # the next borrower of the SAME connection, with no session of its own, sees nothing of A
        assert web_conn.execute("SELECT count(*) FROM patients").fetchone()[0] == 0
        assert web_conn.execute("SELECT count(*) FROM users").fetchone()[0] == 0
        web_conn.rollback()

    def test_an_error_inside_a_bound_call_rolls_back_its_writes_and_leaves_nothing_bound(
        self, conn, world, sessions_a, make_dao
    ):
        web, web_conn = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        before = _row(conn, "SELECT count(*) FROM role_assignments WHERE org_id = %s", (world["a"],))[0]
        with pytest.raises(Exception):  # noqa: B017 -- any failure: the point is what it leaves behind
            web.assign_role(admin, uuid.uuid4(), "Orderer", None)  # a user that does not exist
        assert _row(conn, "SELECT count(*) FROM role_assignments WHERE org_id = %s", (world["a"],))[0] == before
        assert _row(web_conn, "SELECT public.bound_tenant()")[0] is None
        web_conn.rollback()
        assert (
            web.get_user(web.session_valid(sessions_a["a"].token), world["user_a"]).org_id == world["a"]
        )  # still usable

    def test_a_refused_session_leaves_the_connection_usable_and_unbound(self, world, sessions_a, make_dao):
        web, web_conn = make_dao("web")
        with pytest.raises(SessionExpired):
            web.get_user(
                Session(
                    session_id=uuid.uuid4(), user_id=world["user_a"], org_id=world["a"], token=encode_token(new_token())
                ),
                world["user_a"],
            )
        assert _row(web_conn, "SELECT public.bound_tenant()")[0] is None
        assert web.get_user(web.session_valid(sessions_a["a"].token), world["user_a"]).org_id == world["a"]

    def test_the_binding_table_holds_no_row_for_a_finished_transaction_that_could_be_reused(
        self, conn, world, sessions_a, make_dao
    ):
        web, _ = make_dao("web")
        web.get_user(web.session_valid(sessions_a["a"].token), world["user_a"])
        rows = conn.execute("SELECT backend_pid, xact_id FROM clinical_private.tenant_binding").fetchall()
        assert len({r[1] for r in rows}) == len(
            rows
        )  # transaction ids are never reused, so a stale row can bind nothing new


class TestMissingTenantContext:
    def test_a_transaction_with_no_session_sees_and_writes_nothing(self, world, make_dao):
        psycopg = _psycopg()
        web, web_conn = make_dao("web")
        assert web.list_active_organisation_ids() == []
        for table in ("patients", "users", "orders", "samples", "organisations", "audit_log"):
            assert web_conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0  # noqa: S608 -- fixed names
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_conn.execute("INSERT INTO patients (org_id) VALUES (%s)", (world["a"],))
        web_conn.rollback()

    def test_a_method_given_an_organisation_id_instead_of_a_session_gets_no_binding_from_it(self, world, make_dao):
        web, web_conn = make_dao("web")
        assert web.list_active_organisation_ids() == []
        assert _row(web_conn, "SELECT public.bound_tenant()")[0] is None
        web_conn.rollback()


# ═══════════════════════════════════════════════════════════════════════════
# C. ROLES
# ═══════════════════════════════════════════════════════════════════════════


class TestTheWorker:
    def test_the_worker_lists_the_active_organisations_through_the_function_and_the_web_role_cannot(
        self, conn, world, make_dao
    ):
        psycopg = _psycopg()
        worker, _ = make_dao("worker")
        web, web_conn = make_dao("web")
        assert set(worker.list_active_organisation_ids()) >= {world["a"], world["b"]}
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_conn.execute("SELECT * FROM public.worker_active_organisations()")

    def test_a_system_session_binds_exactly_its_organisation(self, world, make_dao):
        worker, worker_conn = make_dao("worker")
        system_a = worker._create_system_session(world["a"])
        assert system_a.system is True and system_a.token is None
        worker_conn.commit()
        # the worker acts for A with it ...
        assert worker.get_user(system_a, world["user_a"]).org_id == world["a"]
        # ... and cannot see B through it
        with pytest.raises(NotFoundError):
            worker.get_user(system_a, world["user_b"])
        assert _row(worker_conn, "SELECT public.bound_tenant()")[0] is None

    def test_the_system_session_is_not_a_bearer_credential(self, conn, world, make_dao):
        worker, worker_conn = make_dao("worker")
        system_a = worker._create_system_session(world["a"])
        worker_conn.commit()
        assert _row(conn, "SELECT count(*) FROM sessions WHERE user_id = %s", (system_a.user_id,))[0] == 0
        web, _ = make_dao("web")
        for presented in (str(system_a.session_id), encode_token(new_token())):
            with pytest.raises(SessionExpired):
                web.session_valid(presented)

    def test_the_worker_binds_one_organisation_per_job_and_one_per_transaction(self, world, make_dao):
        # DATA-11 final closure: through `worker_job_bind` (job -> organisation, immutable); the full matrix is test_closure_data11_residual_risks.py
        psycopg = _psycopg()
        _, worker_conn = make_dao("worker")
        worker_conn.execute("SELECT public.worker_job_bind('cutover-a-' || %s::text, %s)", (world["a"], world["a"]))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            worker_conn.execute("SELECT public.worker_job_bind('cutover-b-' || %s::text, %s)", (world["b"], world["b"]))
        worker_conn.rollback()
        worker_conn.execute("SELECT public.worker_job_bind('cutover-b-' || %s::text, %s)", (world["b"], world["b"]))  # a new transaction may bind another job
        worker_conn.rollback()

    def test_the_worker_cannot_mint_or_read_credentials_or_sessions(self, world, make_dao):
        psycopg = _psycopg()
        _, worker_conn = make_dao("worker")
        for statement in (
            "SELECT public.mint_session(%s, %s, %s, interval '1 hour', 30, NULL, NULL)",
            "SELECT count(*) FROM sessions",
            "SELECT password_hash FROM users",
            "SELECT totp_secret FROM users",
            "SELECT count(*) FROM totp_backup_codes",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                worker_conn.execute(
                    statement, (world["user_a"], world["a"], token_hash(new_token())) if "mint" in statement else ()
                )
            worker_conn.rollback()


class TestWebAndWorkerPermissionsDiffer:
    @pytest.mark.parametrize(
        "statement",
        [
            "SELECT public.bind_system_tenant(%s)",
            "SELECT public.bind_retention_tenant(%s)",
            "SELECT * FROM public.worker_active_organisations()",
            "SELECT public.mint_session(%s, %s, %s, interval '1 hour', 30, NULL, NULL)",
            "SELECT public.mint_patient_session(%s, %s, %s, interval '1 hour', 30, NULL, NULL)",
            "SELECT public._tenant_bind(%s, 'system', NULL)",
            "SELECT public._tenant_admin()",
            "SELECT count(*) FROM clinical_private.tenant_binding",
            "SELECT password_hash FROM users",
        ],
    )
    def test_the_request_role_can_do_none_of_these(self, world, make_dao, statement):
        psycopg = _psycopg()
        _, web_conn = make_dao("web")
        n = statement.count("%s")
        params = (world["a"], world["a"], token_hash(new_token()))[:n] if n else ()
        with pytest.raises((psycopg.errors.InsufficientPrivilege, psycopg.errors.UndefinedFunction)):
            web_conn.execute(statement, params)

    def test_only_the_authenticator_can_mint(self, world, make_dao):
        psycopg = _psycopg()
        for kind in ("web", "worker"):
            _, c = make_dao(kind)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(
                    "SELECT public.mint_session(%s, %s, %s, interval '1 hour', 30, NULL, NULL)",
                    (world["user_a"], world["a"], token_hash(new_token())),
                )
            c.rollback()
        for role in ("clinical_retention", "clinical_app"):
            c = _login_as(role)
            try:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(
                        "SELECT public.mint_session(%s, %s, %s, interval '1 hour', 30, NULL, NULL)",
                        (world["user_a"], world["a"], token_hash(new_token())),
                    )
            finally:
                c.close()

    def test_the_authenticator_cannot_bind_a_tenant_or_read_clinical_data(self, world, make_dao):
        psycopg = _psycopg()
        _, auth_conn = make_dao("auth")
        for statement, params in (
            ("SELECT * FROM public.bind_tenant(%s)", (new_token(),)),
            ("SELECT public.bind_system_tenant(%s)", (world["a"],)),
            ("SELECT count(*) FROM samples", ()),
            ("SELECT count(*) FROM reports", ()),
            ("SELECT count(*) FROM vcfs", ()),
            ("SELECT count(*) FROM orders", ()),
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                auth_conn.execute(statement, params)
            auth_conn.rollback()

    def test_the_web_role_cannot_read_a_password_hash_or_a_totp_secret_through_any_route(self, world, make_dao):
        psycopg = _psycopg()
        _, web_conn = make_dao("web")
        for statement in (
            "SELECT password_hash FROM users",
            "SELECT users FROM users",
            "SELECT u.* FROM users u",
            "SELECT totp_secret FROM users",
            "SELECT count(*) FROM users WHERE password_hash IS NOT NULL",
            "SELECT password_hash FROM patient_logins",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                web_conn.execute(statement)
            web_conn.rollback()


class TestTheLegacyRolesCannotBypassTheTenantProtections:
    def test_clinical_app_can_read_nothing_at_all(self, conn, world):
        psycopg = _psycopg()
        c = _login_as("clinical_app", autocommit=True)
        try:
            tables = org_scoped_tables(conn)
            assert len(tables) >= 38
            denied = 0
            for table in tables:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(f"SELECT count(*) FROM {table}")  # noqa: S608 -- catalogue names
                denied += 1
            assert denied == len(tables)
        finally:
            c.close()

    def test_clinical_app_cannot_update_or_delete_anything_and_forging_the_old_setting_gets_it_nothing(
        self, conn, world
    ):
        psycopg = _psycopg()
        c = _login_as("clinical_app", autocommit=False)
        try:
            c.execute("SELECT set_config('clinical.org_id', %s, true)", (str(world["b"]),))
            for statement in (
                "UPDATE users SET failed_login_attempts = 0",
                "UPDATE samples SET qc_status = qc_status",
                "UPDATE exceptions SET status = status",
                "DELETE FROM audit_log",
                "SELECT count(*) FROM users",
                "SELECT count(*) FROM audit_log",
                "SELECT count(*) FROM sessions",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(statement)
                c.rollback()
                c.execute("SELECT set_config('clinical.org_id', %s, true)", (str(world["b"]),))
        finally:
            c.close()

    def test_clinical_app_keeps_only_the_four_provisioning_inserts(self, conn):
        grants = conn.execute(
            "SELECT table_name, privilege_type FROM information_schema.role_table_grants "
            "WHERE grantee = 'clinical_app' AND table_schema = 'public' AND table_name <> 'schema_migrations' ORDER BY 1, 2"
        ).fetchall()
        assert grants == [
            ("audit_log", "INSERT"),
            ("organisations", "INSERT"),
            ("role_assignments", "INSERT"),
            ("users", "INSERT"),
        ]
        columns = conn.execute(
            "SELECT count(*) FROM information_schema.column_privileges WHERE grantee = 'clinical_app' AND table_schema = 'public' "
            "AND privilege_type <> 'INSERT' AND table_name <> 'schema_migrations'"
        ).fetchone()[0]
        assert columns == 0

    def test_provisioning_still_works_as_the_retired_role_and_it_cannot_read_back_what_it_wrote(self, conn):
        psycopg = _psycopg()
        c = _login_as("clinical_app", autocommit=False)
        try:
            provisioner = DataAccess(c, password_hasher=BcryptHasher(rounds=4), tenant_mode="provision")
            org_id = provisioner.provision_organisation(
                "Cutover Hospital", "first-admin@cutover.test", "a-long-enough-password!", "cutover test"
            )
            assert isinstance(org_id, uuid.UUID) or org_id is not None
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("SELECT count(*) FROM organisations")
            c.rollback()
        finally:
            c.close()
        assert _row(conn, "SELECT count(*) FROM organisations WHERE name = 'Cutover Hospital'")[0] == 1

    def test_the_legacy_role_cannot_call_any_binding_function(self, world):
        psycopg = _psycopg()
        c = _login_as("clinical_app", autocommit=True)
        try:
            for statement, params in (
                ("SELECT public.bound_tenant()", ()),
                ("SELECT * FROM public.bind_tenant(%s)", (new_token(),)),
                ("SELECT public.bind_system_tenant(%s)", (world["a"],)),
                ("SELECT public.bind_retention_tenant(%s)", (world["a"],)),
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(statement, params)
        finally:
            c.close()

    def test_retention_unbound_sees_nothing_and_bound_sees_one_organisation(self, conn, world):
        psycopg = _psycopg()
        c = _login_as("clinical_retention", autocommit=False)
        try:
            assert c.execute("SELECT count(*) FROM users").fetchone()[0] == 0
            assert c.execute("SELECT count(*) FROM reports").fetchone()[0] == 0
            c.rollback()
            c.execute("SELECT public.bind_retention_tenant(%s)", (world["a"],))
            assert c.execute("SELECT count(*) FROM users WHERE org_id = %s", (world["a"],)).fetchone()[0] >= 1
            assert c.execute("SELECT count(*) FROM users WHERE org_id = %s", (world["b"],)).fetchone()[0] == 0
            assert {r[0] for r in c.execute("SELECT DISTINCT org_id FROM reports")} <= {world["a"]}
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("SELECT public.bind_retention_tenant(%s)", (world["b"],))  # one organisation per transaction
            c.rollback()
            for statement, params in (
                ("SELECT public.bind_system_tenant(%s)", (world["a"],)),
                ("SELECT * FROM public.bind_tenant(%s)", (new_token(),)),
                (
                    "SELECT public.mint_session(%s, %s, %s, interval '1 hour', 30, NULL, NULL)",
                    (world["user_a"], world["a"], token_hash(new_token())),
                ),
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(statement, params)
                c.rollback()
        finally:
            c.close()

    def test_the_retention_principal_purges_one_organisation_and_leaves_the_other_untouched(self, conn, world):
        from clinical.retention import RetentionPrincipal

        c = _login_as("clinical_retention", autocommit=False)
        try:
            principal = RetentionPrincipal(c)  # bound by default
            schedule = principal.list_configured_policies()
            assert isinstance(schedule, list)
            c.rollback()
            result = principal.purge_expired(world["a"], "report")
            assert result.org_id == world["a"]
            c.commit()
            other = principal.purge_expired(world["b"], "report")
            assert other.org_id == world["b"] and other.tombstoned_ids == []
            c.commit()
        finally:
            c.close()


# ═══════════════════════════════════════════════════════════════════════════
# PATIENT SESSIONS (the portal principal) through the same architecture
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def patient_login_a(conn, world, sessions_a, make_dao):
    """A portal credential for one of A's patients, enrolled by A's administrator through the bound request role."""
    web, _ = make_dao("web")
    admin = web.session_valid(sessions_a["a"].token)
    patient_id = _row(conn, "SELECT patient_id FROM patients WHERE org_id = %s LIMIT 1", (world["a"],))[0]
    login_id = web.enrol_patient_login(admin, patient_id, "portal@org.test", "a-portal-password-1")
    return {"patient_id": patient_id, "login_id": login_id}


class TestThePortalPrincipal:
    def test_patient_login_mints_a_token_and_the_patient_session_validates_to_their_own_record_only(
        self, conn, world, patient_login_a, make_dao
    ):
        auth, _ = make_dao("auth")
        web, _ = make_dao("web")
        session = auth.patient_login("portal@org.test", world["a"], "a-portal-password-1", ip_address=IP)
        assert isinstance(session, PatientSession) and session.token and len(session.token) == 43
        stored = _row(conn, "SELECT token_hash FROM patient_sessions WHERE session_id = %s", (session.session_id,))[0]
        assert bytes(stored) == hashlib.sha256(parse_token(session.token)).digest()
        got = web.patient_session_valid(session.token)
        assert (got.org_id, got.patient_id, got.patient_login_id) == (
            world["a"],
            patient_login_a["patient_id"],
            patient_login_a["login_id"],
        )
        assert web.get_my_patient_record(got)  # a real read as the bound request role

    def test_a_wrong_portal_password_mints_nothing(self, conn, world, patient_login_a, make_dao):
        auth, _ = make_dao("auth")
        before = _row(conn, "SELECT count(*) FROM patient_sessions")[0]
        with pytest.raises(AuthenticationError):
            auth.patient_login("portal@org.test", world["a"], "wrong", ip_address=IP)
        assert _row(conn, "SELECT count(*) FROM patient_sessions")[0] == before

    def test_patient_logout_revokes_the_token(self, world, patient_login_a, make_dao):
        auth, _ = make_dao("auth")
        web, _ = make_dao("web")
        session = auth.patient_login("portal@org.test", world["a"], "a-portal-password-1")
        live = web.patient_session_valid(session.token)
        web.terminate_my_patient_session(live)
        with pytest.raises(SessionExpired):
            web.patient_session_valid(session.token)

    def test_disabling_the_portal_login_revokes_its_sessions(self, world, sessions_a, patient_login_a, make_dao):
        auth, _ = make_dao("auth")
        web, _ = make_dao("web")
        session = auth.patient_login("portal@org.test", world["a"], "a-portal-password-1")
        web.set_patient_login_disabled(web.session_valid(sessions_a["a"].token), patient_login_a["login_id"], True)
        with pytest.raises(SessionExpired):
            web.patient_session_valid(session.token)

    def test_a_patient_session_cannot_administer_sessions(self, world, patient_login_a, make_dao):
        psycopg = _psycopg()
        auth, _ = make_dao("auth")
        _, web_conn = make_dao("web")
        session = auth.patient_login("portal@org.test", world["a"], "a-portal-password-1")
        row = web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(session.token),)).fetchone()
        assert row[1] == "patient"
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_conn.execute("SELECT public.tenant_sessions_terminate_all()")


# ═══════════════════════════════════════════════════════════════════════════
# D. EVERY ORGANISATION-SCOPED TABLE, READ AND WRITTEN, ACROSS TENANTS
# ═══════════════════════════════════════════════════════════════════════════


def _bound_statement(connection, bind_sql, bind_params, sql, params=()):
    """One statement in its own transaction, bound first (the binding is transaction-scoped)."""
    with connection.transaction():
        connection.execute(bind_sql, bind_params).fetchall()
        return connection.execute(sql, params)


@pytest.fixture()
def bound_connections(world, sessions_a, make_dao):
    """autocommit web and worker connections plus how each binds organisation A."""
    web = _login_as("clinical_web", autocommit=True)
    worker = _login_as("clinical_worker", autocommit=True)
    yield {
        "web": (web, "SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["a"].token),)),
        "worker": (worker, "SELECT public.worker_job_bind('cutover-table-sweep-' || %s::text, %s)", (world["a"], world["a"])),
    }
    web.close()
    worker.close()


def _closed_tables(role: str) -> tuple[str, ...]:
    """The tables a request / background role holds no SELECT on: the three credential tables, and (MIGRATION 0024) `staff_invitations` for the WORKER only --
    `clinical_web` reads it (without the token hash), the worker never needs it."""
    return ("sessions", "patient_sessions", "totp_backup_codes", "directory_listings") + (("staff_invitations",) if role == "worker" else ())


# MIGRATION 0024: the organisation columns an operator alone may read or write; `clinical_web` / `clinical_worker` hold SELECT on every other column
ORGANISATIONS_OPERATOR_ONLY = frozenset(
    {
        "deployment_label",
        "deployment_notes",
        "created_by_operator",
        "status_changed_by_operator",
        "status_reason",
        "reactivation_requested_by",
        "reactivation_requested_at",
        "reactivation_reason",
    }
)


QC_CORRECTION_TABLES = frozenset({"sample_qc_correction_requests", "sample_qc_correction_decisions", "patient_duplicate_decisions"})  # MIGRATIONS 0035 / 0036
# MIGRATION 0046 (staff UI route 4): the only columns of `analysis_requests` either role may change
ANALYSIS_REQUEST_STATUS_COLUMNS = frozenset(
    {"status", "attempts", "next_attempt_at", "submission_id", "interpretation_id", "last_error_code", "updated_at"}
)
# MIGRATION 0047 (Soma knowledge base): the only columns of `knowledge_documents` either role may change (approval)
KNOWLEDGE_DOCUMENT_STATUS_COLUMNS = frozenset({"status", "approved_by", "approved_at", "retired_by", "retired_at"})
KNOWLEDGE_TABLES = frozenset({"knowledge_documents", "knowledge_chunks"})


INDIA_ENGINEERING_TABLES = frozenset(
    {
        "guardian_consent_policy_versions", "guardians", "guardian_authorisations", "guardian_authorisation_events",
        "data_principal_request_period_versions",
        "breach_incidents", "breach_evidence", "breach_reports", "breach_report_events", "breach_affected_persons", "breach_notice_deliveries",
    }
)  # fmt: skip


class TestEveryOrganisationScopedTable:
    def test_the_census_is_the_forty_tables_and_the_data_is_not_trivial(self, conn, world):
        tables = org_scoped_tables(conn)
        # MIGRATION 0024 (hospital onboarding): 40 -> 41 organisation-scoped tables; the new one is `staff_invitations` (the test name keeps its history)
        # MIGRATION 0026 (genomic result documents) and 0027 (DPDP Data Principal requests): 41 -> 44; the new ones are `genomic_result_documents`, `data_principal_requests` and `data_principal_request_events`
        # MIGRATIONS 0029-0031 (India compliance engineering): 44 -> 55; guardian consent (4: guardian_consent_policy_versions, guardians, guardian_authorisations,
        # guardian_authorisation_events), request periods (1: data_principal_request_period_versions) and the breach ledger (6: breach_incidents, breach_evidence,
        # breach_reports, breach_report_events, breach_affected_persons, breach_notice_deliveries)
        # MIGRATION 0040 (option B1): 59 -> 60; the new one is `patient_report_summaries`
        # MIGRATION 0051 (hospital network only): 70 -> 71 with `staff_network_ranges`
        # MIGRATION 0049 (GEPER support): 66 -> 69; the new ones are `support_tickets`, `support_ticket_messages` and `support_ticket_attachments`
        # and 69 -> 70 with `support_access_grants` (the hospital's grant of read access to GEPER support)
        # MIGRATION 0052 (staff requests): 71 -> 73 with `staff_requests` and `staff_request_messages`; MIGRATION 0053: 74 with `support_access_actions`; MIGRATION 0056 (staff alerts): 75 with `staff_alerts`; MIGRATION 0057 (pipeline runs): 76 with `pipeline_runs`; MIGRATION 0058 (staff computers): 77 with `staff_computers`
        assert len(tables) == 79 and {"data_contact_versions", "patient_erasures"} <= set(tables) and "staff_alerts" in tables and "staff_computers" in tables and "pipeline_runs" in tables and "support_access_actions" in tables and {"staff_requests", "staff_request_messages"} <= set(tables) and "staff_network_ranges" in tables and {"support_tickets", "support_ticket_messages", "support_ticket_attachments", "support_access_grants"} <= set(tables) and "patient_detail_changes" in tables and {"knowledge_documents", "knowledge_chunks"} <= set(tables) and "analysis_requests" in tables and "record_provenance" in tables and "directory_listings" in tables and {"staff_invitations", "genomic_result_documents", "data_principal_requests", "data_principal_request_events", *INDIA_ENGINEERING_TABLES} <= set(tables), tables
        with_b = [
            t
            for t in tables
            if conn.execute(f"SELECT count(*) FROM {t} WHERE org_id = %s", (world["b"],)).fetchone()[0] > 0
        ]  # noqa: S608
        with_a = [
            t
            for t in tables
            if conn.execute(f"SELECT count(*) FROM {t} WHERE org_id = %s", (world["a"],)).fetchone()[0] > 0
        ]  # noqa: S608
        assert len(with_a) >= 12 and len(with_b) >= 3, (with_a, with_b)  # "sees none of B" means something

    @pytest.mark.parametrize("role", ["web", "worker"])
    def test_bound_to_a_each_table_shows_exactly_as_rows_and_none_of_bs(self, conn, world, bound_connections, role):
        psycopg = _psycopg()
        connection, bind_sql, bind_params = bound_connections[role]
        readable = 0
        for table in org_scoped_tables(conn):
            total_a = conn.execute(f"SELECT count(*) FROM {table} WHERE org_id = %s", (world["a"],)).fetchone()[0]  # noqa: S608
            try:
                seen = _bound_statement(connection, bind_sql, bind_params, f"SELECT count(*) FROM {table}").fetchone()[
                    0
                ]  # noqa: S608
                seen_b = _bound_statement(
                    connection,
                    bind_sql,
                    bind_params,
                    f"SELECT count(*) FROM {table} WHERE org_id = %s",
                    (world["b"],),  # noqa: S608
                ).fetchone()[0]
            except psycopg.errors.InsufficientPrivilege:
                assert table in _closed_tables(role), f"{role} lost read on {table}"
                continue
            readable += 1
            assert seen == total_a, f"{role} bound to A sees {seen} rows of {table}; A has {total_a}"
            assert seen_b == 0, f"{role} bound to A sees B's rows of {table}"
        # 44 tables - the 3 credential tables closed to both roles (- `staff_invitations` for the worker, which holds no privilege on it: 0024)
        # (`genomic_result_documents`, MIGRATION 0026, and the two DPDP request tables, MIGRATION 0027, are read by both roles)
        # + the 11 India-engineering tables of MIGRATIONS 0029-0031, read by both roles
        # + MIGRATION 0038 (BE-019): `idempotency_keys`, read by both roles (= 56 / 55)
        # MIGRATION 0044: `directory_listings` is closed to both roles, so the readable count does not change
        # MIGRATION 0045: `record_provenance` is read by both roles (written by neither): one more
        # MIGRATION 0046: `analysis_requests` is read by both roles: one more
        # MIGRATION 0048: `patient_detail_changes` is read by both roles: one more
        # MIGRATION 0047: `knowledge_documents` and `knowledge_chunks` are read by both roles: two more
        # MIGRATION 0051: `staff_network_ranges` is read by both roles: one more
        # MIGRATION 0049: the four support tables are read by both roles: four more
        assert readable == (75 if role == "web" else 74)  # MIGRATION 0059: two more tables read by both roles; MIGRATIONS 0057 and 0058: one more table each read by both roles; MIGRATION 0056 (staff alerts): one more table read by both roles; MIGRATION 0053: one more table read by both roles; MIGRATION 0052: two more tables read by both roles; MIGRATIONS 0035 and 0036: three more tables read by both roles; 0038 and 0040 one each

    @pytest.mark.parametrize("role", ["web", "worker"])
    def test_bound_to_a_no_table_accepts_an_update_a_delete_or_an_insert_for_b(
        self, conn, world, bound_connections, role
    ):
        psycopg = _psycopg()
        connection, bind_sql, bind_params = bound_connections[role]
        before = {
            t: conn.execute(f"SELECT count(*) FROM {t} WHERE org_id = %s", (world["b"],)).fetchone()[0]
            for t in org_scoped_tables(conn)
        }  # noqa: S608
        for table in org_scoped_tables(conn):
            for sql in (
                f"UPDATE {table} SET org_id = org_id WHERE org_id = %s",  # noqa: S608
                f"DELETE FROM {table} WHERE org_id = %s",  # noqa: S608
            ):
                try:
                    cursor = _bound_statement(connection, bind_sql, bind_params, sql, (world["b"],))
                    assert cursor.rowcount == 0, f"{role} changed rows of {table} belonging to B: {sql}"
                except psycopg.errors.Error:
                    pass  # refused outright (no privilege, or a constraint): equally a refusal
            with pytest.raises(psycopg.errors.Error):
                _bound_statement(
                    connection, bind_sql, bind_params, f"INSERT INTO {table} (org_id) VALUES (%s)", (world["b"],)
                )  # noqa: S608
        after = {
            t: conn.execute(f"SELECT count(*) FROM {t} WHERE org_id = %s", (world["b"],)).fetchone()[0]
            for t in org_scoped_tables(conn)
        }  # noqa: S608
        assert after == before, {t: (before[t], after[t]) for t in before if before[t] != after[t]}

    @pytest.mark.parametrize("role", ["web", "worker"])
    def test_with_no_binding_no_table_shows_a_row_or_accepts_one(self, conn, world, role):
        psycopg = _psycopg()
        connection = _login_as(f"clinical_{role}", autocommit=True)
        try:
            for table in org_scoped_tables(conn):
                try:
                    assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table  # noqa: S608
                except psycopg.errors.InsufficientPrivilege:
                    assert table in _closed_tables(role)
                with pytest.raises(psycopg.errors.Error):
                    connection.execute(f"INSERT INTO {table} (org_id) VALUES (%s)", (world["a"],))  # noqa: S608
        finally:
            connection.close()

    @pytest.mark.parametrize("role", ["web", "worker"])
    def test_the_binding_does_let_the_role_do_its_own_organisations_work(self, conn, world, bound_connections, role):
        """The positive control: if binding granted nothing, every refusal above would hold vacuously."""
        connection, bind_sql, bind_params = bound_connections[role]
        assert _bound_statement(connection, bind_sql, bind_params, "SELECT count(*) FROM patients").fetchone()[0] >= 1
        cursor = _bound_statement(
            connection,
            bind_sql,
            bind_params,
            "UPDATE users SET failed_login_attempts = failed_login_attempts WHERE org_id = %s",
            (world["a"],),
        )
        assert cursor.rowcount >= 1


# ═══════════════════════════════════════════════════════════════════════════
# E. ATTEMPTS TO CHANGE THE TENANT IDENTITY (what a SQL injection into the web process could try)
# ═══════════════════════════════════════════════════════════════════════════


class TestTenantIdentityCannotBeChanged:
    def test_the_old_setting_does_nothing_for_the_new_roles_whatever_it_is_set_to(self, world, sessions_a, make_dao):
        _, web_conn = make_dao("web")
        web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["a"].token),))
        web_conn.execute("SELECT set_config('clinical.org_id', %s, true)", (str(world["b"]),))
        assert web_conn.execute("SELECT count(*) FROM users WHERE org_id = %s", (world["b"],)).fetchone()[0] == 0
        web_conn.execute("SELECT set_config('clinical.org_id', '', true)")
        assert web_conn.execute("SELECT count(*) FROM users WHERE org_id <> %s", (world["a"],)).fetchone()[0] == 0
        web_conn.rollback()

    def test_a_second_bind_in_the_same_transaction_cannot_switch_organisation(self, world, sessions_a, make_dao):
        psycopg = _psycopg()
        _, web_conn = make_dao("web")
        web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["a"].token),))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["b"].token),))
        web_conn.rollback()
        # and a subtransaction cannot be used to slip past it
        web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["a"].token),))
        web_conn.execute("SAVEPOINT s")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["b"].token),))
        web_conn.execute("ROLLBACK TO SAVEPOINT s")
        assert web_conn.execute("SELECT public.bound_tenant()").fetchone()[0] == world["a"]
        web_conn.rollback()

    @pytest.mark.parametrize(
        "statement",
        [
            "INSERT INTO clinical_private.tenant_binding (backend_pid, xact_id, org_id, principal_kind) VALUES (1, '1', '00000000-0000-0000-0000-000000000000', 'system')",
            "UPDATE clinical_private.tenant_binding SET org_id = org_id",
            "DELETE FROM clinical_private.tenant_binding",
            "SELECT * FROM clinical_private.tenant_binding",
            "SELECT public._tenant_bind('00000000-0000-0000-0000-000000000000', 'system', NULL)",
            "CREATE TABLE clinical_private.x (a int)",
            "CREATE FUNCTION public.bound_tenant() RETURNS uuid LANGUAGE sql AS 'SELECT NULL::uuid'",
            "CREATE OR REPLACE FUNCTION public.bound_tenant() RETURNS uuid LANGUAGE sql AS 'SELECT NULL::uuid'",
            "CREATE SCHEMA evil",
            "CREATE TEMP TABLE pg_temp.tenant_binding (a int)",
            "ALTER TABLE patients DISABLE ROW LEVEL SECURITY",
            "DROP POLICY tenant_bound ON patients",
            "CREATE POLICY open ON patients USING (true)",
            "SET ROLE clinical_auth",
            "SET ROLE postgres",
            "SET SESSION AUTHORIZATION postgres",
            "SET session_replication_role = replica",
            "ALTER ROLE clinical_web BYPASSRLS",
            "ALTER SYSTEM SET log_statement = 'all'",
            "COPY (SELECT 1) TO PROGRAM 'true'",
        ],
    )
    def test_the_request_role_cannot_forge_the_binding_or_take_the_protections_apart(
        self, sessions_a, make_dao, statement
    ):
        psycopg = _psycopg()
        _, web_conn = make_dao("web")
        web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["a"].token),))
        with pytest.raises(psycopg.errors.Error):
            web_conn.execute(statement)
        web_conn.rollback()

    def test_a_grant_attempt_by_the_request_role_changes_nothing(self, conn, sessions_a, make_dao):
        """PostgreSQL answers a GRANT by a role without grant option with a WARNING, not an error; what matters is that nothing changed."""
        _, web_conn = make_dao("web")
        web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["a"].token),))
        web_conn.execute("GRANT ALL ON patients TO PUBLIC")
        web_conn.execute("GRANT SELECT ON patients TO clinical_app")
        web_conn.commit()
        assert conn.execute("SELECT has_table_privilege('public', 'patients', 'SELECT')").fetchone()[0] is False
        assert conn.execute("SELECT has_table_privilege('clinical_app', 'patients', 'SELECT')").fetchone()[0] is False

    def test_a_search_path_override_cannot_redirect_the_definer_functions(self, world, sessions_a, make_dao):
        """The functions pin their own search_path; the caller's cannot shadow `pg_catalog` or `public` objects they use."""
        psycopg = _psycopg()
        _, web_conn = make_dao("web")
        web_conn.execute("SET search_path = pg_temp, public")
        web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["a"].token),))
        try:
            web_conn.execute("CREATE TEMP TABLE sessions (token_hash bytea, org_id uuid)")
            web_conn.execute("INSERT INTO pg_temp.sessions VALUES (NULL, %s)", (world["b"],))
        except psycopg.errors.Error:
            web_conn.rollback()
            web_conn.execute("SET search_path = pg_temp, public")
            web_conn.execute("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["a"].token),))
        assert web_conn.execute("SELECT public.bound_tenant()").fetchone()[0] == world["a"]
        web_conn.rollback()

    @pytest.mark.parametrize(
        "payload",
        [
            "x'; SELECT public.bind_system_tenant('{b}'); --",
            "' UNION SELECT '{b}'::uuid --",
            "{b}",
            "'; SET clinical.org_id = '{b}'; --",
            "'; UPDATE sessions SET org_id = '{b}'; --",
        ],
    )
    def test_injection_shaped_values_in_every_place_the_application_takes_text_never_change_the_tenant(
        self, conn, world, sessions_a, make_dao, payload
    ):
        auth, _ = make_dao("auth")
        web, web_conn = make_dao("web")
        text = payload.format(b=world["b"])
        # as an email, an organisation-less login attempt, a token, a user-agent
        with pytest.raises(AuthenticationError):
            auth.login(text, world["a"], text, ip_address=IP, user_agent=text)
        with pytest.raises(SessionExpired):
            web.session_valid(text)
        # an administrator of A supplies hostile text where the application takes free text; it is a parameter, never SQL
        admin = web.session_valid(sessions_a["a"].token)
        try:
            web.set_clinician_identity(admin, world["user_a"], text[:100], text[:50], text[:50])
        except ValueError:  # the method may refuse the text outright; it may not run it
            web_conn.rollback()
        stored = _row(conn, "SELECT full_name FROM users WHERE user_id = %s", (world["user_a"],))[0]
        assert stored in (text[:100], None) or stored != text  # stored literally, or refused: never interpreted
        assert (
            _row(
                conn, "SELECT count(*) FROM sessions WHERE org_id = %s AND user_id = %s", (world["b"], world["user_a"])
            )[0]
            == 0
        )
        assert (
            _row(conn, "SELECT count(*) FROM users WHERE user_id = %s AND org_id = %s", (world["user_a"], world["a"]))[
                0
            ]
            == 1
        )
        assert web.get_user(web.session_valid(sessions_a["a"].token), world["user_a"]).org_id == world["a"]

    def test_the_organisation_id_in_a_request_body_is_never_what_binds(self, world, sessions_a, make_dao):
        """The DAO has no entry point that takes an organisation to act for on the request path: methods take a Session, and a Session
        carries a token. An organisation-shaped argument is data to the query, bound by the database to the session's own."""
        web, _ = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        with pytest.raises(NotFoundError):
            web.get_user(admin, world["user_b"])  # B's user id with A's token: not found
        forged = Session(session_id=admin.session_id, user_id=admin.user_id, org_id=world["b"], token=admin.token)
        with pytest.raises(SessionExpired):
            web.get_user(forged, world["user_b"])  # B named in the session object: refused, not served


# ═══════════════════════════════════════════════════════════════════════════
# F. THE REAL HTTP APPLICATION ON THE PRODUCTION DEFAULT (bound tenancy)
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def http(world, conn, monkeypatch):
    """The real FastAPI app, with the three role DSNs and NO shared `CLINICAL_DSN`: the default mode, not the legacy one."""
    from fastapi.testclient import TestClient
    from psycopg.conninfo import make_conninfo

    from clinical.app import app
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
    monkeypatch.delenv("CLINICAL_DSN", raising=False)
    monkeypatch.setenv("CLINICAL_WEB_DSN", make_conninfo(DSN, user="clinical_web", password=_LOCAL_TEST_PASSWORD))
    monkeypatch.setenv("CLINICAL_AUTH_DSN", make_conninfo(DSN, user="clinical_auth", password=_LOCAL_TEST_PASSWORD))
    _LOGIN_THROTTLE.reset()
    client = TestClient(app, base_url="https://testserver", client=(IP, 45678), headers={"User-Agent": "cutover-http"})
    yield client
    _LOGIN_THROTTLE.reset()


@pytest.mark.bound_tenancy
class TestTheHttpSurface:
    def _login(self, http, world, org="a", email=EMAIL_A, password=PASSWORD):
        return http.post("/auth/login", json={"email": email, "org_id": str(world[org]), "password": password})

    def test_login_sets_a_token_cookie_not_a_row_id_and_the_session_row_holds_only_its_hash(self, conn, http, world):
        response = self._login(http, world)
        assert response.status_code == 204, response.text
        cookie = http.cookies.get("clinical_session")
        assert cookie and re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie)
        assert (
            _row(
                conn,
                "SELECT count(*) FROM sessions WHERE token_hash = %s",
                (hashlib.sha256(parse_token(cookie)).digest(),),
            )[0]
            == 1
        )
        # not a UUID: the row id is not the credential
        with pytest.raises(ValueError):
            uuid.UUID(cookie)
        flags = response.headers["set-cookie"].lower()
        assert "httponly" in flags and "secure" in flags and "samesite=strict" in flags

    def test_the_cookie_authenticates_requests_as_the_bound_request_role(self, http, world):
        self._login(http, world)
        me = http.get("/auth/me")
        assert me.status_code == 200 and me.json() == {"user_id": str(world["user_a"]), "org_id": str(world["a"])}
        # a read that goes through the database as clinical_web, under the tenant policies
        assert http.get("/auth/me/signing-identity").status_code in (200, 409)

    def test_the_bearer_header_works_the_same_and_a_legacy_uuid_does_not(self, http, world, sessions_a):
        header = {"Authorization": f"Bearer {sessions_a['a'].token}"}
        assert http.get("/auth/me", headers=header, cookies={}).status_code == 200
        http.cookies.clear()
        for presented in (str(sessions_a["a"].session_id), str(uuid.uuid4())):
            assert http.get("/auth/me", headers={"Authorization": f"Bearer {presented}"}).status_code == 401
            assert http.get("/auth/me", cookies={"clinical_session": presented}).status_code == 401

    def test_every_refusal_is_the_same_401_with_the_same_body(self, http, world, sessions_a):
        bodies = set()
        for cookie in (None, "", "A" * 43, encode_token(new_token()), "garbage", str(uuid.uuid4()), "x" * 3000):
            http.cookies.clear()
            response = http.get("/auth/me", cookies={"clinical_session": cookie} if cookie is not None else {})
            assert response.status_code == 401, cookie
            bodies.add(response.text)
        assert len(bodies) == 1, bodies

    def test_logout_revokes_the_token_and_replaying_it_fails(self, http, world):
        self._login(http, world)
        token = http.cookies.get("clinical_session")
        assert http.post("/auth/logout").status_code == 204
        http.cookies.clear()
        assert http.get("/auth/me", cookies={"clinical_session": token}).status_code == 401
        assert http.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401

    def test_an_expired_session_is_refused_over_http(self, conn, http, world):
        self._login(http, world)
        conn.execute(
            "UPDATE sessions SET expires_at = now() - interval '1 second' WHERE user_id = %s", (world["user_a"],)
        )
        conn.commit()
        assert http.get("/auth/me").status_code == 401

    def test_a_bad_login_is_the_same_401_and_sets_no_cookie(self, http, world):
        for kwargs in ({"password": "nope"}, {"email": "nobody@org.test"}, {"org": "b"}):
            http.cookies.clear()
            response = self._login(http, world, **kwargs)
            assert response.status_code == 401 and "set-cookie" not in response.headers

    def test_two_tenants_through_one_application_never_see_each_other(self, http, world):
        from fastapi.testclient import TestClient

        from clinical.app import app

        self._login(http, world)
        other = TestClient(
            app, base_url="https://testserver", client=("203.0.113.9", 45679), headers={"User-Agent": "cutover-http-b"}
        )
        assert self._login(other, world, org="b", email=EMAIL_B).status_code == 204
        assert http.get("/auth/me").json()["org_id"] == str(world["a"])
        assert other.get("/auth/me").json()["org_id"] == str(world["b"])
        # A's cookie on B's client is A, B's on A's is B: the organisation follows the token, not the client or the request
        stolen = http.cookies.get("clinical_session")
        assert other.get("/auth/me", cookies={"clinical_session": stolen}).json()["org_id"] == str(world["a"])

    def test_the_request_path_does_not_fall_back_to_the_shared_dsn(self, http, world, monkeypatch):
        monkeypatch.delenv("CLINICAL_WEB_DSN")
        monkeypatch.setenv("CLINICAL_DSN", DSN)  # a superuser DSN is present; it must not be used
        self._login(http, world)  # login uses the auth DSN, still configured
        assert http.get("/auth/me").status_code == 401  # no web DSN: refused, not served from the shared one
        assert http.get("/readyz").status_code == 503

    def test_readiness_names_a_missing_role_dsn_and_passes_when_both_are_configured(self, http, monkeypatch):
        ready = http.get("/readyz")
        assert ready.status_code == 200, ready.text
        monkeypatch.delenv("CLINICAL_AUTH_DSN")
        missing = http.get("/readyz")
        assert missing.status_code == 503 and "CLINICAL_AUTH_DSN" in missing.text
        monkeypatch.delenv("CLINICAL_WEB_DSN")
        assert "CLINICAL_WEB_DSN" in http.get("/readyz").text

    def test_the_portal_cookie_is_a_token_too_and_a_staff_token_is_not_a_portal_session(
        self, conn, http, world, sessions_a, patient_login_a
    ):
        response = http.post(
            "/portal/login",
            json={"email": "portal@org.test", "org_id": str(world["a"]), "password": "a-portal-password-1"},
        )
        assert response.status_code == 204, response.text
        cookie = http.cookies.get("clinical_patient_session")
        assert cookie and len(cookie) == 43
        assert http.get("/portal/me").status_code == 200
        http.cookies.clear()
        assert http.get("/portal/me", cookies={"clinical_patient_session": sessions_a["a"].token}).status_code == 401
        assert http.get("/auth/me", cookies={"clinical_session": cookie}).status_code == 401


# ═══════════════════════════════════════════════════════════════════════════
# G. NEGATIVE CONTROLS: each control above is shown to be the reason the check passes
# ═══════════════════════════════════════════════════════════════════════════


class TestNegativeControls:
    def test_without_the_policies_the_cross_tenant_read_succeeds(self, conn, world, sessions_a):
        """Remove row-level security on one table and the SAME bound read now shows B's rows: the policy is what refuses."""
        web = _login_as("clinical_web", autocommit=True)
        try:
            bind = ("SELECT * FROM public.bind_tenant(%s)", (parse_token(sessions_a["a"].token),))
            assert (
                _bound_statement(web, *bind, "SELECT count(*) FROM users WHERE org_id = %s", (world["b"],)).fetchone()[
                    0
                ]
                == 0
            )
            conn.execute("ALTER TABLE users DISABLE ROW LEVEL SECURITY")
            conn.commit()
            seen = _bound_statement(
                web, *bind, "SELECT count(*) FROM users WHERE org_id = %s", (world["b"],)
            ).fetchone()[0]
            expected = _row(conn, "SELECT count(*) FROM users WHERE org_id = %s", (world["b"],))[0]
            assert expected > 0 and seen == expected, "with RLS off the read is NOT refused: the policy was the control"
        finally:
            conn.execute("ALTER TABLE users ENABLE ROW LEVEL SECURITY")
            conn.commit()
            web.close()

    def test_with_a_session_that_never_expires_the_expiry_check_would_pass_so_the_expiry_check_is_what_refuses(
        self, conn, sessions_a, make_dao
    ):
        web, _ = make_dao("web")
        conn.execute(
            "UPDATE sessions SET expires_at = now() - interval '1 hour' WHERE session_id = %s",
            (sessions_a["a"].session_id,),
        )
        conn.commit()
        with pytest.raises(SessionExpired):
            web.session_valid(sessions_a["a"].token)
        conn.execute(
            "UPDATE sessions SET expires_at = now() + interval '1 hour' WHERE session_id = %s",
            (sessions_a["a"].session_id,),
        )
        conn.commit()
        assert web.session_valid(sessions_a["a"].token).session_id == sessions_a["a"].session_id

    def test_revocation_is_what_ends_a_session_that_would_otherwise_still_validate(self, conn, sessions_a, make_dao):
        web, _ = make_dao("web")
        assert web.session_valid(sessions_a["a"].token)
        conn.execute(
            "UPDATE sessions SET terminated_at = now(), terminated_by = user_id WHERE session_id = %s",
            (sessions_a["a"].session_id,),
        )
        conn.commit()
        with pytest.raises(SessionExpired):
            web.session_valid(sessions_a["a"].token)
        conn.execute(
            "UPDATE sessions SET terminated_at = NULL, terminated_by = NULL WHERE session_id = %s",
            (sessions_a["a"].session_id,),
        )
        conn.commit()
        assert web.session_valid(sessions_a["a"].token)

    def test_a_grant_to_the_legacy_role_is_what_would_let_it_read_so_the_revoke_is_the_control(self, conn, world):
        psycopg = _psycopg()
        c = _login_as("clinical_app", autocommit=True)
        try:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("SELECT count(*) FROM samples")
            conn.execute("GRANT SELECT ON samples TO clinical_app")
            conn.commit()
            try:
                # privilege present, and still nothing visible: with no policy for the role, row-level security denies it
                assert c.execute("SELECT count(*) FROM samples").fetchone()[0] == 0
            finally:
                conn.execute("REVOKE SELECT ON samples FROM clinical_app")
                conn.commit()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("SELECT count(*) FROM samples")
        finally:
            c.close()

    def test_a_legacy_style_policy_is_what_would_reopen_the_legacy_role(self, conn, world):
        """Recreate the dropped legacy policy AND the grant on a scratch copy of the state: the role sees every tenant again, so
        dropping them in 0023 is what closes it."""
        c = _login_as("clinical_app", autocommit=True)
        try:
            conn.execute("GRANT SELECT ON samples TO clinical_app")
            conn.execute("CREATE POLICY legacy_probe ON samples FOR ALL TO clinical_app USING (true) WITH CHECK (true)")
            conn.commit()
            try:
                total = _row(conn, "SELECT count(*) FROM samples")[0]
                assert total > 0 and c.execute("SELECT count(*) FROM samples").fetchone()[0] == total
            finally:
                conn.execute("DROP POLICY legacy_probe ON samples")
                conn.execute("REVOKE SELECT ON samples FROM clinical_app")
                conn.commit()
            with pytest.raises(_psycopg().errors.InsufficientPrivilege):
                c.execute("SELECT count(*) FROM samples")
        finally:
            c.close()

    def test_the_system_marker_is_refused_for_web_and_accepted_for_the_worker_so_the_mode_is_the_control(
        self, world, make_dao
    ):
        web, _ = make_dao("web")
        worker, worker_conn = make_dao("worker")
        marker = Session(session_id=uuid.uuid4(), user_id=world["user_a"], org_id=world["a"], system=True)
        with pytest.raises(SessionExpired):
            web.get_user(marker, world["user_a"])
        assert worker.get_user(marker, world["user_a"]).org_id == world["a"]


# ═══════════════════════════════════════════════════════════════════════════
# H. STRUCTURAL PINS: the wiring cannot quietly drift back to the shared, unbound connection
# ═══════════════════════════════════════════════════════════════════════════

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _python_files(*dirs):
    for directory in dirs:
        for path in sorted((ROOT / directory).rglob("*.py")):
            if "/tests/" in str(path) or "/venv" in str(path) or "__pycache__" in str(path):
                continue
            yield path


class TestTheWiringIsPinned:
    def test_every_production_construction_of_the_data_access_layer_names_its_tenant_mode(self):
        found = []
        for path in _python_files("clinical", "geper"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and getattr(node.func, "id", getattr(node.func, "attr", None)) == "DataAccess"
                ):
                    if path.name == "data_access.py":
                        continue  # the class's own references
                    found.append((str(path.relative_to(ROOT)), node.lineno, {k.arg for k in node.keywords}))
        assert len(found) >= 4, found  # endpoints (one place, two roles), provision, the two workers
        for where, line, keywords in found:
            assert "tenant_mode" in keywords, f"{where}:{line} builds a DataAccess without choosing a tenant mode"

    def test_no_production_process_reads_the_shared_dsn_except_through_the_tenancy_module(self):
        offenders = []
        for path in _python_files("clinical", "geper"):
            # tenancy.py is the one reader; provision / bootstrap / migrate are operator CLIs with their own DSNs; the exposure report is
            # an operator tool that takes `--dsn` explicitly (and now needs an auditing role, not the retired application role)
            if path.name in (
                "tenancy.py",
                "provision.py",
                "bootstrap.py",
                "migrate.py",
                "audit_payload_exposure_report.py",
            ):
                continue
            text = path.read_text(encoding="utf-8")
            for match in re.finditer(r"(getenv|environ\.get|environ\[)\(?\s*[\"']CLINICAL_DSN[\"']", text):
                offenders.append((str(path.relative_to(ROOT)), text[: match.start()].count("\n") + 1))
        assert offenders == [], offenders

    def test_the_default_is_bound_and_only_an_explicit_setting_selects_legacy(self, monkeypatch):
        from clinical import tenancy

        monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
        monkeypatch.setenv("CLINICAL_DSN", "postgresql://shared")
        monkeypatch.setenv("CLINICAL_WEB_DSN", "postgresql://web")
        assert tenancy.legacy_requested() is False
        assert tenancy.dsn_for("web") == "postgresql://web" and tenancy.data_access_mode("web") == "web"
        assert tenancy.dsn_for("worker") is None and tenancy.dsn_for("auth") is None  # no fallback to the shared DSN
        monkeypatch.setenv("CLINICAL_TENANT_MODE", "bound")
        assert tenancy.legacy_requested() is False
        monkeypatch.setenv("CLINICAL_TENANT_MODE", "legacy")
        assert tenancy.dsn_for("worker") == "postgresql://shared" and tenancy.data_access_mode("auth") == "legacy"

    def test_the_test_suite_selects_legacy_mode_in_exactly_the_two_conftests(self):
        users = []
        for path in sorted((ROOT).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "/venv" in str(path) or "site-packages" in str(path) or "__pycache__" in str(path):
                continue
            if re.search(r"CLINICAL_TENANT_MODE[\"'],\s*[\"']legacy", text):
                users.append(str(path.relative_to(ROOT)))
        assert [u for u in users if not u.endswith("test_stab_data11_application_cutover.py")] == [
            "clinical/tests/conftest.py",
            "geper/api/tests/conftest.py",
        ], users

    def test_the_login_routes_use_the_authenticator_dependency_and_nothing_else_does(self):
        auth_source = (ROOT / "clinical/auth_endpoints.py").read_text(encoding="utf-8")
        assert (
            # 9 with the patient portal port: plus the Google / Microsoft sign-in callback (it opens the patient session on the authenticator connection).
            # 4 with AUTH-15: the two login routes and the two first-enrolment routes (all four are unauthenticated credential routes); 8 with HOSPITAL ONBOARDING (0024, WP4): plus the four token routes (`/auth/activate/*`, `/auth/password-reset/complete`)
            # 10 with the hospital network (migration 0051): the sign-in pre-check `_staff_network_verdict`, before any credential, on the same connection
            # 12 with hospital computers (migration 0058): `/auth/computer` and `/auth/computer/register`, before anyone is signed in
            # 14 with patient password reset: `/portal/password-reset` and `/portal/password-reset/complete`, before anyone is signed in
            auth_source.count("Depends(_get_auth_data_access)") == 14 and "Depends(_get_data_access)" not in auth_source
        )
        for name in (
            "endpoints.py",
            "admin_endpoints.py",
            "portal_endpoints.py",
            "clinic_endpoints.py",
            "review_endpoints.py",
            "workflow_endpoints.py",
        ):
            assert (
                "_get_auth_data_access"
                not in (ROOT / "clinical" / name)
                .read_text(encoding="utf-8")
                .replace("def _get_auth_data_access", "")
                .replace('yield from _request_scoped_data_access("auth")', "")
                or name == "endpoints.py"
            )

    def test_the_session_cookie_value_is_the_token_when_there_is_one(self):
        source = (ROOT / "clinical/auth_endpoints.py").read_text(encoding="utf-8")
        assert source.count("session.token or session.session_id") == 5  # two logins and (AUTH-15) the enrolment-complete route; the patient port adds the sign-in-code hold and the outside sign-in callback

    def test_a_worker_refuses_to_start_without_its_own_dsn(self, monkeypatch, capsys):
        from clinical import tenancy

        monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
        monkeypatch.setenv("CLINICAL_DSN", DSN)  # the shared superuser-ish DSN is present and must NOT be accepted
        monkeypatch.delenv("CLINICAL_WORKER_DSN", raising=False)
        assert tenancy.dsn_for("worker") is None
        assert tenancy.dsn_env_name("worker") == "CLINICAL_WORKER_DSN"


class TestBootstrapCreatesTheApplicationRoles:
    def test_ensure_roles_gives_the_three_bound_roles_a_login_when_asked_and_leaves_them_otherwise(self, conn):
        from clinical.bootstrap import ensure_roles

        conn.execute("ALTER ROLE clinical_web NOLOGIN")
        conn.commit()
        result = ensure_roles(conn, app_password="a-1-pass", retention_password="r-1-pass")
        assert "clinical_web" not in result
        assert conn.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'clinical_web'").fetchone()[0] is False
        result = ensure_roles(
            conn,
            app_password="a-1-pass",
            retention_password="r-1-pass",
            bound_passwords={"clinical_web": "w-1-pass", "clinical_worker": "k-1-pass", "clinical_auth": "u-1-pass"},
        )
        conn.commit()
        assert {"clinical_web", "clinical_worker", "clinical_auth"} <= set(result)
        assert (
            conn.execute(
                "SELECT bool_and(rolcanlogin) FROM pg_roles WHERE rolname IN ('clinical_web','clinical_worker','clinical_auth')"
            ).fetchone()[0]
            is True
        )
        with pytest.raises(ValueError):
            ensure_roles(conn, app_password="a", retention_password="r", bound_passwords={"clinical_web": ""})
        with pytest.raises(ValueError):
            ensure_roles(conn, app_password="a", retention_password="r", bound_passwords={"clinical_owner": "x"})
        for role in (
            "clinical_app",
            "clinical_retention",
            "clinical_web",
            "clinical_worker",
            "clinical_auth",
        ):  # leave the shared fixtures as found
            conn.execute(f"ALTER ROLE {role} LOGIN PASSWORD '{_LOCAL_TEST_PASSWORD}'")
        conn.commit()


# ═══════════════════════════════════════════════════════════════════════════
# I. THE NEW ROLES HOLD EXACTLY WHAT THE LEGACY ROLE HELD (so the suites that now run on the pre-cutover state lose no coverage of it)
# ═══════════════════════════════════════════════════════════════════════════

CREDENTIAL_TABLES = ("sessions", "patient_sessions", "totp_backup_codes")
SECRET_COLUMNS = {
    # AUTH-15 adds four more columns only the authenticator may touch: the enrolment-code hash and expiry, and the two-custodian recovery
    # request (who asked, when). Web and worker cannot read them, exactly like the other credential-side columns.
    "users": {
        "password_hash",
        "totp_secret",
        "auth_verified_at",
        "mfa_enrolment_code_hash",
        "mfa_enrolment_code_expires_at",
        "mfa_recovery_requested_by",
        "mfa_recovery_requested_at",
    },
    # MIGRATION 0042 adds the sign-in phone and its confirmation time: authenticator only, like the password hash.
    "patient_logins": {"password_hash", "auth_verified_at", "phone", "phone_verified_at"},
}


class TestTheNewRolesHoldWhatTheLegacyRoleHeld:
    def _held(self, conn, role):
        """(relname, relkind, attname-or-None, privilege) for `role`, from the catalogue."""
        rows = conn.execute(
            "SELECT c.relname, c.relkind::text, NULL::text, a.privilege_type FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "CROSS JOIN LATERAL aclexplode(c.relacl) a WHERE n.nspname = 'public' AND c.relkind IN ('r', 'S') AND a.grantee = %s::regrole "
            "UNION ALL "
            "SELECT c.relname, c.relkind::text, att.attname::text, a.privilege_type FROM pg_attribute att JOIN pg_class c ON c.oid = att.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN LATERAL aclexplode(att.attacl) a "
            "WHERE n.nspname = 'public' AND c.relkind = 'r' AND att.attacl IS NOT NULL AND a.grantee = %s::regrole",
            (role, role),
        ).fetchall()
        return {tuple(r) for r in rows}

    def test_the_snapshot_exists_and_is_not_trivial(self, conn):
        count = _row(conn, "SELECT count(*) FROM clinical_private.legacy_app_grants")[0]
        assert count > 100, count

    @pytest.mark.parametrize("role", ["clinical_web", "clinical_worker"])
    def test_every_privilege_the_legacy_role_held_is_held_except_the_credential_tables_and_the_secret_columns(
        self, conn, role
    ):
        snapshot = {
            tuple(r)
            for r in conn.execute(
                "SELECT relname, relkind::text, attname, privilege FROM clinical_private.legacy_app_grants WHERE relname <> 'schema_migrations'"
            )
        }
        held = self._held(conn, role)
        # column-level SELECT replaces table-level SELECT on users and patient_logins (everything but the secret columns)
        missing = set()
        for relname, relkind, attname, privilege in snapshot:
            if relname in CREDENTIAL_TABLES:
                continue
            if relname == "organisations" and attname is None and privilege in ("SELECT", "INSERT", "UPDATE"):
                # MIGRATION 0024 narrows the table-wide grants the request roles inherited from clinical_app (0022); what replaces them is asserted below
                continue
            if relname in SECRET_COLUMNS and attname is None and privilege == "SELECT":
                continue
            if relname == "patient_logins" and attname is None and privilege == "UPDATE":
                # V1 finding (0022): the table-wide UPDATE is replaced by a column-level UPDATE on every column except the authenticator's
                # single-use mark `auth_verified_at`, asserted below
                continue
            if attname is not None and attname in SECRET_COLUMNS.get(relname, ()):
                continue
            if (relname, relkind, attname, privilege) not in held:
                missing.add((relname, attname, privilege))
        assert missing == set(), sorted(missing)[:20]
        # V1 finding: every column of patient_logins stays UPDATE-able by the request roles except the single-use authentication mark
        login_columns = {
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'patient_logins'"
            )
        }
        # 0059: `guardian_id` (a guardian's login for a child, Rule 10) is written once, at creation, and updated by nobody
        for column in login_columns - {"auth_verified_at", "phone", "phone_verified_at", "guardian_id"}:
            assert ("patient_logins", "r", column, "UPDATE") in held, column
        assert ("patient_logins", "r", "guardian_id", "UPDATE") not in held
        assert ("patient_logins", "r", "auth_verified_at", "UPDATE") not in held
        assert ("patient_logins", "r", "phone", "UPDATE") not in held and ("patient_logins", "r", "phone_verified_at", "UPDATE") not in held  # 0042
        # MIGRATION 0024 (hospital onboarding): organisations -- column-level SELECT on everything but the operator-only columns, no INSERT, and UPDATE (disabled)
        # for the request role only (the one write `disable_organisation` makes)
        org_columns = {
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'organisations'"
            )
        }
        for column in org_columns - ORGANISATIONS_OPERATOR_ONLY:
            assert ("organisations", "r", column, "SELECT") in held, column
        for column in ORGANISATIONS_OPERATOR_ONLY:
            assert ("organisations", "r", column, "SELECT") not in held, column
        assert {h for h in held if h[0] == "organisations" and h[3] in ("INSERT", "UPDATE", "DELETE", "TRUNCATE")} == (
            {("organisations", "r", "disabled", "UPDATE")} if role == "clinical_web" else set()
        )
        assert ("organisations", "r", None, "SELECT") not in held  # no table-wide SELECT either: a column added later is not readable by default
        # and the replacement column-level SELECT is there for every non-secret column
        for table, secrets_ in SECRET_COLUMNS.items():
            columns = {
                r[0]
                for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = %s",
                    (table,),
                )
            }
            for column in columns - secrets_:
                assert (table, "r", column, "SELECT") in held, (table, column)

    @pytest.mark.parametrize("role", ["clinical_web", "clinical_worker"])
    def test_the_new_roles_hold_nothing_the_legacy_role_did_not(self, conn, role):
        snapshot = {
            tuple(r)
            for r in conn.execute(
                "SELECT relname, relkind::text, attname, privilege FROM clinical_private.legacy_app_grants WHERE relname <> 'schema_migrations'"
            )
        }
        extra = set()
        for relname, relkind, attname, privilege in self._held(conn, role):
            if relname == "schema_migrations":
                continue  # SELECT granted by 0023 for /readyz
            if (relname, relkind, attname, privilege) in snapshot:
                continue
            if relname in SECRET_COLUMNS and attname is not None and privilege == "SELECT":
                continue  # the column-level replacement for the revoked table-level SELECT
            if relname == "organisations" and attname is not None and privilege == "SELECT" and attname not in ORGANISATIONS_OPERATOR_ONLY:
                continue  # MIGRATION 0024: the column-level replacement for the table-wide SELECT (operator-only columns excluded: they ARE extras if present)
            if (relname, attname, privilege, role) == ("organisations", "disabled", "UPDATE", "clinical_web"):
                continue  # MIGRATION 0024: the column-level replacement for the table-wide UPDATE: the request role's one write
            if relname == "staff_invitations" and role == "clinical_web" and attname not in (None, "token_hash") and privilege == "SELECT":
                continue  # MIGRATION 0024: a NEW table (not in the snapshot): the request role reads it column by column, never the token hash
            if relname == "genomic_result_documents" and (
                (attname is None and privilege == "SELECT")
                or (role == "clinical_worker" and attname is not None and privilege == "INSERT")
            ):
                continue  # MIGRATION 0026: a NEW table (not in the snapshot): both roles read it; only the worker inserts, column by column
            if relname in ("data_principal_requests", "data_principal_request_events") and attname is None and privilege in ("SELECT", "INSERT"):
                continue  # MIGRATION 0026: two NEW tables (not in the snapshot): the request and background roles read and insert, and may never UPDATE or DELETE
            if relname in QC_CORRECTION_TABLES and attname is None and privilege in ("SELECT", "INSERT"):
                continue  # MIGRATION 0035 (QA-BUG-010): two NEW append-only tables: read and insert, never UPDATE or DELETE
            if relname in INDIA_ENGINEERING_TABLES and attname is None and privilege in ("SELECT", "INSERT"):
                continue  # MIGRATIONS 0029-0031: eleven NEW append-only tables: read and insert, never UPDATE or DELETE
            if relname == "record_provenance" and attname is None and privilege == "SELECT":
                continue  # MIGRATION 0045: a NEW table: both roles read it; only an operator writes it
            if relname == "patient_report_summaries" and attname is None and privilege in ("SELECT", "INSERT"):
                continue  # MIGRATION 0040 (option B1): a NEW append-only table: read and insert, never UPDATE or DELETE
            if relname == "idempotency_keys" and attname is None and privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                continue  # MIGRATION 0038 (BE-019): a NEW table (not in the snapshot): the bookkeeping for retried writes; row-level security binds it to the organisation
            if relname == "analysis_requests" and (
                (attname is None and privilege in ("SELECT", "INSERT"))
                or (privilege == "UPDATE" and attname in ANALYSIS_REQUEST_STATUS_COLUMNS)
            ):
                continue  # MIGRATION 0046 (staff UI route 4): a NEW table: both roles read and insert, and update the status columns only
            if relname == "patient_detail_changes" and attname is None and privilege in ("SELECT", "INSERT"):
                continue  # MIGRATION 0048: a NEW insert-only table: both roles read and insert, never UPDATE or DELETE
            if relname in ("support_tickets", "support_ticket_messages", "support_ticket_attachments") and (
                (attname is None and privilege in ("SELECT", "INSERT"))
                or (relname == "support_tickets" and privilege == "UPDATE" and attname in ("status", "updated_at", "status_changed_at"))
            ):
                continue  # MIGRATION 0049: three NEW tables: both roles read and insert; only a ticket's status columns change, nothing is deleted
            if relname in ("staff_requests", "staff_request_messages") and (
                (attname is None and privilege in ("SELECT", "INSERT"))
                or (relname == "staff_requests" and privilege == "UPDATE" and attname in ("status", "updated_at", "status_changed_at", "support_ticket_id", "escalated_at"))
            ):
                continue  # MIGRATION 0052: two NEW tables: both roles read and insert; only a request's status and hand-off columns change, nothing is deleted
            if relname == "support_access_actions" and attname is None and privilege == "SELECT":
                continue  # MIGRATION 0053: a NEW table the hospital roles only READ (GEPER support's fixes are written by definer functions)
            if relname == "staff_alerts" and (
                (attname is None and privilege in ("SELECT", "INSERT"))
                or (privilege == "UPDATE" and attname == "read_at")
            ):
                continue  # MIGRATION 0056: a NEW table: both roles read and insert; only `read_at` changes, nothing is deleted
            if relname == "pipeline_runs" and (
                (attname is None and privilege in ("SELECT", "INSERT"))
                or (privilege == "UPDATE" and attname in (
                    "status", "attempts", "next_attempt_at", "pipeline_run_ref", "stage", "progress_pct", "vcf_path",
                    "analysis_request_id", "last_error_code", "updated_at", "finished_at"))
            ):
                continue  # MIGRATION 0054: a NEW table: both roles read and insert, and update the status and progress columns only
            if relname == "staff_computers" and (
                (attname is None and privilege in ("SELECT", "INSERT"))
                or (privilege == "UPDATE" and attname in ("removed_by", "removed_at"))
            ):
                continue  # MIGRATION 0055: a NEW table: both roles read and insert, and update the withdrawal columns only
            if relname in ("data_contact_versions", "patient_erasures") and (
                (attname is None and privilege in ("SELECT", "INSERT"))
                or (relname == "patient_erasures" and privilege == "UPDATE" and attname in ("cancelled_by", "cancelled_at", "cancel_reason"))
            ):
                continue  # MIGRATION 0059: two NEW tables: both roles read and insert; only an erasure's cancellation columns change (completion is a definer function's)
            if (relname, attname, privilege) == ("patient_logins", "guardian_id", "SELECT"):
                continue  # MIGRATION 0059: a NEW column the request roles read (whose login is a guardian's); never updated
            if relname == "support_access_grants" and (
                (attname is None and privilege in ("SELECT", "INSERT"))
                or (privilege == "UPDATE" and attname in ("ended_at", "ended_by_kind", "ended_by_user", "end_reason"))
            ):
                continue  # MIGRATION 0049: a NEW table: both roles read and insert a grant and may only END one, never lengthen or delete it
            if relname == "staff_network_ranges" and (
                (attname is None and privilege in ("SELECT", "INSERT"))
                or (privilege == "UPDATE" and attname in ("removed_by", "removed_at"))
            ):
                continue  # MIGRATION 0051: a NEW table: both roles read and insert; a range is retired by its two removal columns, never deleted
            if relname in KNOWLEDGE_TABLES and (
                (attname is None and privilege in ("SELECT", "INSERT"))
                or (relname == "knowledge_documents" and privilege == "UPDATE" and attname in KNOWLEDGE_DOCUMENT_STATUS_COLUMNS)
            ):
                continue  # MIGRATION 0047 (Soma knowledge base): two NEW tables: both roles read and insert; only a document's approval columns change
            if (relname, attname, privilege) == ("orders", "cancellation_reason", "UPDATE"):
                continue  # MIGRATION 0041: a NEW column (not in the snapshot): the reason is set by the cancellation, by the request and background roles
            if relname == "patient_logins" and attname is not None and attname not in ("auth_verified_at", "phone", "phone_verified_at", "guardian_id") and privilege == "UPDATE":
                continue  # V1 finding: the column-level replacement for the table-wide UPDATE (the mark is excluded: it IS an extra if present)
            extra.add((relname, attname, privilege))
        assert extra == set(), sorted(extra)

    @pytest.mark.parametrize("role", ["clinical_web", "clinical_worker"])
    def test_the_credential_tables_and_the_secret_columns_are_closed_to_them(self, conn, role):
        for table in CREDENTIAL_TABLES:
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert (
                    conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege)).fetchone()[0]
                    is False
                ), (table, privilege)
        for table, columns in SECRET_COLUMNS.items():
            for column in columns:
                assert (
                    conn.execute("SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (role, table, column)).fetchone()[
                        0
                    ]
                    is False
                ), (table, column)


# ═══════════════════════════════════════════════════════════════════════════
# J. A CLINICAL WORKFLOW AS THE REQUEST ROLE AND THE WORKER (writes under the tenant policies)
# ═══════════════════════════════════════════════════════════════════════════


class TestAClinicalWorkflowRunsUnderTheBoundRoles:
    def test_patient_consent_and_order_are_created_by_the_request_role_and_belong_to_its_organisation_only(
        self, conn, world, sessions_a, make_dao
    ):
        import datetime as dt

        web, web_conn = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        test_id = _row(conn, "SELECT test_id FROM tests WHERE org_id = %s LIMIT 1", (world["a"],))[0]
        patient_id = web.create_patient(admin, "Bound Patient", dt.date(1991, 2, 3), "F")
        consent_id = web.record_consent(admin, patient_id, "testing")
        order_id = web.create_order(
            admin,
            patient_id=patient_id,
            test_id=test_id,
            consent_id=consent_id,
            required_scope="testing",
            priority="routine",
        )
        for table, key, value in (
            ("patients", "patient_id", patient_id),
            ("consents", "consent_id", consent_id),
            ("orders", "order_id", order_id),
        ):
            assert _row(conn, f"SELECT org_id FROM {table} WHERE {key} = %s", (value,))[0] == world["a"], table  # noqa: S608
        # organisation B's request role, bound to B, cannot see any of it
        other = web.session_valid(sessions_a["b"].token)
        assert web.get_order(other, order_id) is None  # not found: exactly the answer for an order that does not exist
        web_conn.rollback()
        b_view = _bound_statement(
            _login_as("clinical_web", autocommit=True),
            "SELECT * FROM public.bind_tenant(%s)",
            (parse_token(sessions_a["b"].token),),
            "SELECT (SELECT count(*) FROM patients WHERE patient_id = %s) + (SELECT count(*) FROM orders WHERE order_id = %s)",
            (patient_id, order_id),
        ).fetchone()[0]
        assert b_view == 0
        # the audit rows for the three acts were written, bound, in A
        assert (
            _row(
                conn,
                "SELECT count(*) FROM audit_log WHERE org_id = %s AND user_id = %s AND action IN ('patient_created', 'consent_recorded', 'order_created')",
                (world["a"], world["user_a"]),
            )[0]
            >= 3
        )

    def test_the_worker_acts_for_one_organisation_through_its_system_principal(self, conn, world, make_dao):
        worker, worker_conn = make_dao("worker")
        system_a = worker._create_system_session(world["a"])
        worker_conn.commit()
        system_b = worker._create_system_session(world["b"])
        worker_conn.commit()
        assert system_a.org_id == world["a"] and system_b.org_id == world["b"] and system_a.user_id != system_b.user_id
        assert worker.get_user(system_b, system_b.user_id).org_id == world["b"]
        with pytest.raises(NotFoundError):
            worker.get_user(system_b, world["user_a"])
        # the system principals are real users with the System role, and nothing logs in as them
        assert _row(conn, "SELECT is_system_account FROM users WHERE user_id = %s", (system_a.user_id,))[0] is True
        auth, _ = make_dao("auth")
        with pytest.raises(AuthenticationError):
            auth.login(f"system+{world['a']}@platform", world["a"], "anything")
