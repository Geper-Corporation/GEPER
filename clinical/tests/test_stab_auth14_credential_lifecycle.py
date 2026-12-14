"""
AUTH-14. Nothing wrote `password_hash` except an INSERT: no change, no reset, no unlock, no way for an Administrator to create a
staff account. This file proves the part that does not depend on a policy decision (the policy parts -- password rules beyond the
existing minimum, an e-mail reset, refusing a session while a change is pending -- are NOT here, and are recorded as blocked).

  A. THE DOMAIN METHODS, on the explicit legacy owner connection the pre-cutover suite uses: change own, reset, unlock, end sessions,
     create staff, and the three patient equivalents. Every refusal, every audit row, no password anywhere in the audit log.
  B. THE HTTP SURFACE, legacy mode: the seven routes, the one refusal vocabulary, the throttle, the hostile inputs.
  C. THE PRODUCTION DEFAULT (bound tenancy, real `clinical_web` / `clinical_auth` logins): the same flows end to end through two
     connections, the grant boundary that forces the split, cross-tenant refusals, and the sessions each flow does and does not end.
  D. STRUCTURE, from the syntax tree: which methods run on which connection; no route takes an organisation.

Run on scratch PostgreSQL only.
"""

import ast
import pathlib
import re
import uuid

import pytest

from clinical.data_access import (
    GENERIC_AUTH_ERROR,
    MAX_FAILED_LOGIN_ATTEMPTS,
    AuthenticationError,
    AuthorizationError,
    BcryptHasher,
    ConfigurationError,
    DataAccess,
    InvalidPasswordError,
    NotFoundError,
    PasswordUnchangedError,
    SelfPasswordResetError,
    SessionExpired,
    UserEmailInUseError,
)
from clinical.tests.test_privilege_boundary import DSN, conn, dao, seeded, tenant  # noqa: F401  (fixtures and helpers)
from clinical.tests.test_stab_data11_application_cutover import (  # noqa: F401  (fixtures)
    http,
    make_dao,
    patient_login_a,
    sessions_a,
)
from clinical.tests.test_stab_data11_tenant_isolation import world  # noqa: F401  (fixtures)

# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811

ROOT = pathlib.Path(__file__).resolve().parents[2]
ADMIN_EMAIL = "priv@org.test"  # organisation A's Administrator (seeded by the shared fixtures); password "password"
ADMIN_PASSWORD = "password"
IP = "203.0.113.7"
NEW = "a-new-password-1"
NEWER = "a-newer-password-2"


def _owner_dao(conn) -> DataAccess:
    return DataAccess(conn, password_hasher=BcryptHasher(rounds=4))


def _add_user(conn, dao, org, email, password, roles=()):
    user_id = dao.create_user(org, email, password)
    with conn.cursor() as cur:
        for role in roles:
            cur.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) "
                "VALUES (%s, %s, %s, %s, now(), %s)",
                (user_id, org, role, user_id, "fixture" if role == "Approver" else None),
            )
    conn.commit()
    return user_id


def _scalar(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
    conn.rollback()
    return row[0] if row else None


def _audit_actions(conn, org, action, outcome=None):
    if outcome is None:
        return _scalar(conn, "SELECT count(*) FROM audit_log WHERE org_id = %s AND action = %s", (org, action))
    return _scalar(
        conn,
        "SELECT count(*) FROM audit_log WHERE org_id = %s AND action = %s AND outcome = %s",
        (org, action, outcome),
    )


def _whole_audit_log_text(conn) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT coalesce(resource_id, '') || ' ' || coalesce(details::text, '') FROM audit_log")
        rows = cur.fetchall()
    conn.rollback()
    return "\n".join(r[0] for r in rows)


@pytest.fixture()
def people(conn, dao, world):
    """Organisation A: its Administrator (`priv@org.test`), a plain Orderer, a user who will be reset, an Auditor. Organisation B:
    its user (`other@org.test`, no roles) and an Administrator of its own."""
    a, b = world["a"], world["b"]
    ids = {
        "orderer": _add_user(conn, dao, a, "orderer@org.test", "orderer-pass-1", ("Orderer",)),
        "auditor": _add_user(conn, dao, a, "auditor@org.test", "auditor-pass-1", ("Auditor",)),
        "target": _add_user(conn, dao, a, "target@org.test", "target-pass-1", ("Orderer",)),
        "b_admin": _add_user(conn, dao, b, "badmin@org.test", "badmin-pass-1", ("Administrator",)),
        "b_user": world["user_b"],
    }
    ids["admin"] = world["user_a"]
    return ids


# ═══════════════════════════════════════════════════════════════════════════
# A. THE DOMAIN METHODS
# ═══════════════════════════════════════════════════════════════════════════


class TestChangeOwnPassword:
    def test_it_changes_the_password_ends_the_other_sessions_and_leaves_one_audit_row_without_the_password(
        self, conn, dao, world, people
    ):
        a = world["a"]
        mine = dao.login("target@org.test", a, "target-pass-1")
        other = dao.login("target@org.test", a, "target-pass-1")
        before = _scalar(conn, "SELECT password_changed_at FROM users WHERE user_id = %s", (people["target"],))
        assert dao.change_own_password(mine, "target-pass-1", NEW) == people["target"]
        # the new password works, the old one does not
        assert dao.login("target@org.test", a, NEW).user_id == people["target"]
        with pytest.raises(AuthenticationError):
            dao.login("target@org.test", a, "target-pass-1")
        # the other session of the same user ended in the same transaction; the calling one is the route's to end
        with pytest.raises(SessionExpired):
            dao.session_valid(other.session_id)
        assert dao.session_valid(mine.session_id).user_id == people["target"]
        assert _scalar(conn, "SELECT password_changed_at FROM users WHERE user_id = %s", (people["target"],)) > before
        assert (
            _scalar(conn, "SELECT password_reset_required FROM users WHERE user_id = %s", (people["target"],)) is False
        )
        assert _audit_actions(conn, a, "password_changed") == 1
        log = _whole_audit_log_text(conn)
        for secret in ("target-pass-1", NEW):
            assert secret not in log

    def test_a_wrong_current_password_is_the_generic_refusal_counts_toward_lockout_and_survives_the_refusal(
        self, conn, dao, world, people
    ):
        a = world["a"]
        session = dao.login("target@org.test", a, "target-pass-1")
        for attempt in range(1, MAX_FAILED_LOGIN_ATTEMPTS + 1):
            with pytest.raises(AuthenticationError) as refused:
                dao.change_own_password(session, "not-the-password", NEW)
            assert str(refused.value) == GENERIC_AUTH_ERROR
            # the counter was COMMITTED although the call was refused: an atomic audit decorator would have rolled it back
            assert (
                _scalar(conn, "SELECT failed_login_attempts FROM users WHERE user_id = %s", (people["target"],))
                == attempt
            )
        assert _scalar(conn, "SELECT locked_until FROM users WHERE user_id = %s", (people["target"],)) is not None
        assert _audit_actions(conn, a, "password_change_failed") == MAX_FAILED_LOGIN_ATTEMPTS
        # locked: even the CORRECT current password is refused, and so is login; nothing changed
        with pytest.raises(AuthenticationError):
            dao.change_own_password(session, "target-pass-1", NEW)
        with pytest.raises(AuthenticationError):
            dao.login("target@org.test", a, "target-pass-1")
        assert dao.login  # (the lock is cleared by an Administrator below, not by waiting)
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        dao.unlock_user(admin, people["target"])
        dao.change_own_password(session, "target-pass-1", NEW)
        assert dao.login("target@org.test", a, NEW)

    def test_the_new_password_is_judged_before_the_old_one_and_costs_no_attempt(self, conn, dao, world, people):
        session = dao.login("target@org.test", world["a"], "target-pass-1")
        for bad, error in (
            ("", InvalidPasswordError),
            ("é" * 513, InvalidPasswordError),  # AUTH-14: was "x" * 73 under the 72-byte ceiling; now the 1024-byte ceiling
            ("target-pass-1", PasswordUnchangedError),
            ("bad\x00nul", ValueError),
        ):
            with pytest.raises(error) as refused:
                dao.change_own_password(session, "target-pass-1", bad)
            assert "target-pass-1" not in str(refused.value)
        # and a wrong current password with a bad new one is the NEW password's refusal: nothing about the old one was consulted
        with pytest.raises(InvalidPasswordError):
            dao.change_own_password(session, "wrong", "")
        assert _scalar(conn, "SELECT failed_login_attempts FROM users WHERE user_id = %s", (people["target"],)) == 0

    def test_a_disabled_account_a_system_account_and_a_session_naming_no_such_user_are_the_same_refusal(
        self, conn, dao, world, people
    ):
        from clinical.data_access import Session

        a = world["a"]
        victim = dao.login("orderer@org.test", a, "orderer-pass-1")
        dao.set_user_disabled(dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD), people["orderer"], True)
        with pytest.raises(AuthenticationError) as disabled:
            dao.change_own_password(victim, "orderer-pass-1", NEW)
        ghost = Session(session_id=uuid.uuid4(), user_id=uuid.uuid4(), org_id=a)
        with pytest.raises(AuthenticationError) as nobody:
            dao.change_own_password(ghost, "x", NEW)
        # a real user id carried by a session of ANOTHER organisation does not reach the row either
        cross = Session(session_id=uuid.uuid4(), user_id=people["target"], org_id=world["b"])
        with pytest.raises(AuthenticationError) as crossed:
            dao.change_own_password(cross, "target-pass-1", NEW)
        assert {str(e.value) for e in (disabled, nobody, crossed)} == {GENERIC_AUTH_ERROR}
        assert dao.login("target@org.test", a, "target-pass-1")  # untouched

    def test_a_patient_session_is_refused_by_the_staff_method(self, dao, world, people):
        from clinical.data_access import PatientSession

        patient = PatientSession(
            session_id=uuid.uuid4(), patient_login_id=uuid.uuid4(), patient_id=uuid.uuid4(), org_id=world["a"]
        )
        with pytest.raises(AuthorizationError):
            dao.change_own_password(patient, "a", "b")


class TestResetUserPassword:
    def test_an_administrator_hands_over_a_password_and_everything_that_should_follows(self, conn, dao, world, people):
        a = world["a"]
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        live = dao.login("target@org.test", a, "target-pass-1")
        # lock the target first: a reset is also an unlock
        for _ in range(MAX_FAILED_LOGIN_ATTEMPTS):
            with pytest.raises(AuthenticationError):
                dao.login("target@org.test", a, "wrong")
        assert _scalar(conn, "SELECT locked_until FROM users WHERE user_id = %s", (people["target"],)) is not None

        assert dao.reset_user_password(admin, people["target"], NEW) is None
        state = _scalar(
            conn,
            "SELECT password_reset_required AND failed_login_attempts = 0 AND locked_until IS NULL "
            "FROM users WHERE user_id = %s",
            (people["target"],),
        )
        assert state is True  # flagged for change, counter and lock cleared
        assert dao.login("target@org.test", a, NEW).user_id == people["target"]
        with pytest.raises(AuthenticationError):
            dao.login("target@org.test", a, "target-pass-1")
        with pytest.raises(SessionExpired):
            dao.session_valid(live.session_id)
        # the audit row names the administrator and the target, in the administrator's organisation; no password
        with conn.cursor() as cur:
            cur.execute(
                "SELECT user_id, resource_id, outcome FROM audit_log WHERE org_id = %s AND action = 'user_password_reset'",
                (a,),
            )
            rows = cur.fetchall()
        conn.rollback()
        assert [(r[0], r[1], r[2]) for r in rows] == [(people["admin"], str(people["target"]), "success")]
        log = _whole_audit_log_text(conn)
        assert NEW not in log and "target-pass-1" not in log

    def test_self_change_clears_the_flag_a_reset_set(self, conn, dao, world, people):
        a = world["a"]
        dao.reset_user_password(dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD), people["target"], NEW)
        session = dao.login("target@org.test", a, NEW)
        dao.change_own_password(session, NEW, NEWER)
        assert (
            _scalar(conn, "SELECT password_reset_required FROM users WHERE user_id = %s", (people["target"],)) is False
        )

    @pytest.mark.parametrize("who", ["orderer", "auditor"])
    def test_only_an_administrator_may_and_the_password_is_untouched_otherwise(self, conn, dao, world, people, who):
        a = world["a"]
        email, password = {
            "orderer": ("orderer@org.test", "orderer-pass-1"),
            "auditor": ("auditor@org.test", "auditor-pass-1"),
        }[who]
        session = dao.login(email, a, password)
        before = _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["target"],))
        with pytest.raises(AuthorizationError):
            dao.reset_user_password(session, people["target"], NEW)
        assert _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["target"],)) == before
        assert _audit_actions(conn, a, "user_password_reset") == 1  # the denial, recorded
        assert (
            _scalar(conn, "SELECT outcome FROM audit_log WHERE org_id = %s AND action = 'user_password_reset'", (a,))
            == "denied"
        )

    def test_a_user_of_another_organisation_and_an_invented_id_are_the_same_refusal(self, conn, dao, world, people):
        admin = dao.login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD)
        before = _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["b_user"],))
        messages = set()
        for target in (people["b_user"], people["b_admin"], uuid.uuid4()):
            with pytest.raises(NotFoundError) as refused:
                dao.reset_user_password(admin, target, NEW)
            messages.add(re.sub(r"[0-9a-f-]{36}", "<id>", str(refused.value)))
        assert len(messages) == 1
        assert _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["b_user"],)) == before

    def test_an_administrator_cannot_reset_their_own_password_this_way(self, conn, dao, world, people):
        admin = dao.login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD)
        before = _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["admin"],))
        with pytest.raises(SelfPasswordResetError):
            dao.reset_user_password(admin, people["admin"], NEW)
        assert _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["admin"],)) == before
        assert isinstance(SelfPasswordResetError("x"), AuthorizationError)  # so it is audited as a denial

    def test_a_system_account_is_not_a_person_and_reads_as_not_found(self, conn, dao, world, people):
        a = world["a"]
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET is_system_account = TRUE WHERE user_id = %s", (people["target"],))
        conn.commit()
        with pytest.raises(NotFoundError):
            dao.reset_user_password(dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD), people["target"], NEW)

    # AUTH-14: was "y" * 73 under the 72-byte ceiling (long passphrase support replaced it; ceiling now 1024 bytes)
    @pytest.mark.parametrize("bad", ["", "é" * 513, "nul\x00byte"])
    def test_a_password_the_service_cannot_store_changes_nothing(self, conn, dao, world, people, bad):
        before = _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["target"],))
        with pytest.raises((InvalidPasswordError, ValueError)) as refused:
            dao.reset_user_password(dao.login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD), people["target"], bad)
        assert bad not in str(refused.value) or bad == ""
        assert _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["target"],)) == before
        assert _audit_actions(conn, world["a"], "user_password_reset") == 1  # the error is recorded, not a success
        assert _scalar(conn, "SELECT outcome FROM audit_log WHERE action = 'user_password_reset'") == "error"


class TestUnlockAndEndSessions:
    def _lock(self, dao, email, org):
        for _ in range(MAX_FAILED_LOGIN_ATTEMPTS):
            with pytest.raises(AuthenticationError):
                dao.login(email, org, "wrong")

    def test_an_administrator_clears_a_lockout_and_nothing_else(self, conn, dao, world, people):
        a = world["a"]
        self._lock(dao, "target@org.test", a)
        with pytest.raises(AuthenticationError):
            dao.login("target@org.test", a, "target-pass-1")  # locked, even with the right password
        hash_before = _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["target"],))
        dao.unlock_user(dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD), people["target"])
        assert dao.login("target@org.test", a, "target-pass-1").user_id == people["target"]
        assert _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["target"],)) == hash_before
        assert _audit_actions(conn, a, "user_unlocked") == 1
        # unlocking an account that is not locked is a successful no-op
        dao.unlock_user(dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD), people["target"])

    def test_the_gate_and_the_organisation_hold(self, conn, dao, world, people):
        a = world["a"]
        self._lock(dao, "target@org.test", a)
        orderer = dao.login("orderer@org.test", a, "orderer-pass-1")
        with pytest.raises(AuthorizationError):
            dao.unlock_user(orderer, people["target"])
        locked = _scalar(conn, "SELECT locked_until FROM users WHERE user_id = %s", (people["target"],))
        assert locked is not None
        self._lock(dao, "other@org.test", world["b"])
        b_locked = _scalar(conn, "SELECT locked_until FROM users WHERE user_id = %s", (people["b_user"],))
        with pytest.raises(NotFoundError):
            dao.unlock_user(dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD), people["b_user"])
        assert _scalar(conn, "SELECT locked_until FROM users WHERE user_id = %s", (people["b_user"],)) == b_locked

    def test_end_user_sessions_ends_every_live_session_of_one_user_in_this_organisation_only(
        self, conn, dao, world, people
    ):
        a = world["a"]
        s1 = dao.login("target@org.test", a, "target-pass-1")
        s2 = dao.login("target@org.test", a, "target-pass-1")
        keep = dao.login("orderer@org.test", a, "orderer-pass-1")
        b_session = dao.login("other@org.test", world["b"], "password")
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        assert dao.end_user_sessions(admin, people["target"]) == 2
        for dead in (s1, s2):
            with pytest.raises(SessionExpired):
                dao.session_valid(dead.session_id)
        assert dao.session_valid(keep.session_id) and dao.session_valid(b_session.session_id)
        assert dao.end_user_sessions(admin, people["target"]) == 0  # idempotent
        with pytest.raises(NotFoundError):
            dao.end_user_sessions(admin, people["b_user"])
        with pytest.raises(AuthorizationError):
            dao.end_user_sessions(keep, people["target"])
        assert dao.session_valid(b_session.session_id)


class TestCreateStaffUser:
    def test_an_administrator_creates_an_account_in_their_own_organisation_with_no_role(self, conn, dao, world, people):
        a = world["a"]
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        new_id = dao.create_staff_user(admin, "new.clinician@org.test", "first-pass-1", "Dr New", "REG-1", "General")
        assert _scalar(conn, "SELECT org_id FROM users WHERE user_id = %s", (new_id,)) == a
        assert _scalar(conn, "SELECT password_reset_required FROM users WHERE user_id = %s", (new_id,)) is True
        assert _scalar(conn, "SELECT is_system_account FROM users WHERE user_id = %s", (new_id,)) is False
        assert _scalar(conn, "SELECT count(*) FROM role_assignments WHERE user_id = %s", (new_id,)) == 0
        assert dao.login("new.clinician@org.test", a, "first-pass-1").user_id == new_id
        with conn.cursor() as cur:
            cur.execute(
                "SELECT user_id, resource_id FROM audit_log WHERE org_id = %s AND action = 'user_created' ORDER BY log_id DESC LIMIT 1",
                (a,),
            )
            actor, resource = cur.fetchone()
        conn.rollback()
        assert actor == people["admin"] and resource == str(new_id)
        assert "first-pass-1" not in _whole_audit_log_text(conn)

    def test_the_same_address_may_exist_in_another_organisation_but_not_twice_in_this_one(
        self, conn, dao, world, people
    ):
        admin = dao.login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD)
        dao.create_staff_user(admin, "dup@org.test", "first-pass-1")
        with pytest.raises(UserEmailInUseError) as refused:
            dao.create_staff_user(admin, "dup@org.test", "first-pass-2")
        assert "dup@org.test" not in str(refused.value)
        dao.create_user(world["b"], "dup@org.test", "other-org-pass")  # organisation B may hold the same address

    @pytest.mark.parametrize("who", ["orderer", "auditor"])
    def test_only_an_administrator_may(self, conn, dao, world, people, who):
        email, password = {
            "orderer": ("orderer@org.test", "orderer-pass-1"),
            "auditor": ("auditor@org.test", "auditor-pass-1"),
        }[who]
        with pytest.raises(AuthorizationError):
            dao.create_staff_user(dao.login(email, world["a"], password), "x@org.test", "first-pass-1")
        assert _scalar(conn, "SELECT count(*) FROM users WHERE email = 'x@org.test'") == 0

    @pytest.mark.parametrize(
        "email,password,error",
        [
            ("", "first-pass-1", ValueError),
            ("no-at-sign", "first-pass-1", ValueError),
            ("a@org.test", "", InvalidPasswordError),
            ("a@org.test", "é" * 513, InvalidPasswordError),  # AUTH-14: was "z" * 73 under the 72-byte ceiling
            ("a@org.test\x00", "first-pass-1", ValueError),
            ("a" * 400 + "@org.test", "first-pass-1", ValueError),
        ],
    )
    def test_an_address_or_password_that_cannot_be_stored_creates_nothing(
        self, conn, dao, world, people, email, password, error
    ):
        before = _scalar(conn, "SELECT count(*) FROM users")
        with pytest.raises(error):
            dao.create_staff_user(dao.login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD), email, password)
        assert _scalar(conn, "SELECT count(*) FROM users") == before


class TestPatientCredentials:
    @pytest.fixture()
    def patient(self, conn, dao, world, people):
        a = world["a"]
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        patient_id = _scalar(conn, "SELECT patient_id FROM patients WHERE org_id = %s LIMIT 1", (a,))
        login_id = dao.enrol_patient_login(admin, patient_id, "patient@org.test", "patient-pass-1")
        return {"login_id": login_id, "patient_id": patient_id}

    def test_a_patient_changes_their_own_password_with_the_same_discipline(self, conn, dao, world, patient):
        a = world["a"]
        mine = dao.patient_login("patient@org.test", a, "patient-pass-1")
        other = dao.patient_login("patient@org.test", a, "patient-pass-1")
        for _ in range(2):
            with pytest.raises(AuthenticationError) as refused:
                dao.change_own_patient_password(mine, "wrong", NEW)
            assert str(refused.value) == GENERIC_AUTH_ERROR
        assert (
            _scalar(
                conn,
                "SELECT failed_login_attempts FROM patient_logins WHERE patient_login_id = %s",
                (patient["login_id"],),
            )
            == 2
        )
        with pytest.raises(PasswordUnchangedError):
            dao.change_own_patient_password(mine, "patient-pass-1", "patient-pass-1")
        assert dao.change_own_patient_password(mine, "patient-pass-1", NEW) == patient["login_id"]
        assert dao.patient_login("patient@org.test", a, NEW).patient_id == patient["patient_id"]
        with pytest.raises(AuthenticationError):
            dao.patient_login("patient@org.test", a, "patient-pass-1")
        from clinical.data_access import SessionExpired as Expired

        with pytest.raises(Expired):
            dao.patient_session_valid(other.session_id)
        assert _audit_actions(conn, a, "patient_password_changed", "success") == 1
        assert _audit_actions(conn, a, "patient_password_change_failed") == 2
        assert NEW not in _whole_audit_log_text(conn) and "patient-pass-1" not in _whole_audit_log_text(conn)

    def test_a_staff_session_is_refused_by_the_patient_method(self, dao, world, people):
        staff = dao.login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD)
        with pytest.raises(AuthorizationError):
            dao.change_own_patient_password(staff, "a", "b")

    def test_an_administrator_resets_and_unlocks_a_patient_credential(self, conn, dao, world, people, patient):
        a = world["a"]
        live = dao.patient_login("patient@org.test", a, "patient-pass-1")
        for _ in range(MAX_FAILED_LOGIN_ATTEMPTS):
            with pytest.raises(AuthenticationError):
                dao.patient_login("patient@org.test", a, "wrong")
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        dao.unlock_patient_login(admin, patient["login_id"])
        assert dao.patient_login("patient@org.test", a, "patient-pass-1")
        dao.reset_patient_password(admin, patient["login_id"], NEW)
        assert dao.patient_login("patient@org.test", a, NEW).patient_id == patient["patient_id"]
        with pytest.raises(AuthenticationError):
            dao.patient_login("patient@org.test", a, "patient-pass-1")
        with pytest.raises(SessionExpired):
            dao.patient_session_valid(live.session_id)
        assert (
            _scalar(
                conn,
                "SELECT password_reset_required FROM patient_logins WHERE patient_login_id = %s",
                (patient["login_id"],),
            )
            is True
        )
        assert (
            _audit_actions(conn, a, "patient_password_reset") == 1
            and _audit_actions(conn, a, "patient_login_unlocked") == 1
        )
        assert NEW not in _whole_audit_log_text(conn)

    def test_the_gate_and_the_organisation_hold_for_the_patient_routes(self, conn, dao, world, people, patient):
        a, b = world["a"], world["b"]
        orderer = dao.login("orderer@org.test", a, "orderer-pass-1")
        with pytest.raises(AuthorizationError):
            dao.reset_patient_password(orderer, patient["login_id"], NEW)
        with pytest.raises(AuthorizationError):
            dao.unlock_patient_login(orderer, patient["login_id"])
        b_admin = dao.login("badmin@org.test", b, "badmin-pass-1")
        before = _scalar(
            conn, "SELECT password_hash FROM patient_logins WHERE patient_login_id = %s", (patient["login_id"],)
        )
        with pytest.raises(NotFoundError):
            dao.reset_patient_password(b_admin, patient["login_id"], NEW)
        with pytest.raises(NotFoundError):
            dao.unlock_patient_login(b_admin, patient["login_id"])
        assert (
            _scalar(
                conn, "SELECT password_hash FROM patient_logins WHERE patient_login_id = %s", (patient["login_id"],)
            )
            == before
        )


# ═══════════════════════════════════════════════════════════════════════════
# B. THE HTTP SURFACE, legacy mode
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def legacy_http(conn, dao, world, people, monkeypatch):
    from fastapi.testclient import TestClient

    from clinical.app import app
    from clinical.auth_endpoints import _LOGIN_THROTTLE
    from clinical.credential_endpoints import _PASSWORD_THROTTLE

    monkeypatch.setenv("CLINICAL_DSN", DSN)
    _LOGIN_THROTTLE.reset()
    _PASSWORD_THROTTLE.reset()
    client = TestClient(app, base_url="https://testserver", client=(IP, 45678))
    yield client
    _LOGIN_THROTTLE.reset()
    _PASSWORD_THROTTLE.reset()


def _login(client, org, email, password, expect=204):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    response = client.post("/auth/login", json={"email": email, "org_id": str(org), "password": password})
    assert response.status_code == expect, response.text
    return response


class TestHttpLegacy:
    def test_change_own_password_over_http_ends_the_session_and_clears_the_cookie(self, legacy_http, world, people):
        a = world["a"]
        _login(legacy_http, a, "target@org.test", "target-pass-1")
        assert legacy_http.get("/auth/me").status_code == 200
        response = legacy_http.post("/auth/password", json={"current_password": "target-pass-1", "new_password": NEW})
        assert response.status_code == 204 and response.content == b""
        assert "clinical_session=" in response.headers["set-cookie"] and "Max-Age=0" in response.headers["set-cookie"]
        assert legacy_http.get("/auth/me").status_code == 401  # the calling session is gone
        _login(legacy_http, a, "target@org.test", "target-pass-1", expect=401)
        _login(legacy_http, a, "target@org.test", NEW, expect=204)

    def test_every_failure_of_the_current_password_is_the_one_401_and_the_new_password_rules_are_400s(
        self, legacy_http, world, people
    ):
        a = world["a"]
        _login(legacy_http, a, "target@org.test", "target-pass-1")
        seen = set()
        for _ in range(3):
            wrong = legacy_http.post("/auth/password", json={"current_password": "nope", "new_password": NEW})
            seen.add((wrong.status_code, wrong.text))
        anonymous = legacy_http.get("/auth/me", cookies={"clinical_session": str(uuid.uuid4())})
        seen.add((anonymous.status_code, anonymous.text))
        assert len(seen) == 1 and next(iter(seen))[0] == 401 and GENERIC_AUTH_ERROR in next(iter(seen))[1]
        # AUTH-14: ("q" * 73, "72") pinned the 72-byte ceiling; the ceiling is now 1024 bytes
        for new, fragment in (("", "empty"), ("é" * 513, "1024"), ("target-pass-1", "differ")):
            bad = legacy_http.post("/auth/password", json={"current_password": "target-pass-1", "new_password": new})
            assert bad.status_code == 400 and fragment in bad.json()["detail"], (new, bad.text)
            assert "target-pass-1" not in bad.text

    def test_an_unauthenticated_caller_gets_the_generic_401_and_spends_no_throttle(self, legacy_http, world, people):
        a = world["a"]
        for _ in range(30):
            r = legacy_http.post("/auth/password", json={"current_password": "x", "new_password": NEW})
            assert r.status_code == 401 and GENERIC_AUTH_ERROR in r.text
        _login(legacy_http, a, "target@org.test", "target-pass-1")
        assert (
            legacy_http.post(
                "/auth/password", json={"current_password": "target-pass-1", "new_password": NEW}
            ).status_code
            == 204
        )

    def test_guessing_the_current_password_is_throttled_per_account_and_is_lockout_bounded_too(
        self, legacy_http, world, people, conn
    ):
        a = world["a"]
        _login(legacy_http, a, "target@org.test", "target-pass-1")
        codes = [
            legacy_http.post("/auth/password", json={"current_password": f"g{i}", "new_password": NEW}).status_code
            for i in range(14)
        ]
        assert set(codes[:10]) == {401}
        assert 429 in codes[10:]
        throttled = legacy_http.post("/auth/password", json={"current_password": "g", "new_password": NEW})
        assert throttled.status_code == 429 and int(throttled.headers["retry-after"]) >= 1
        # the lockout counter, not just the throttle, is what stopped the guessing
        assert (
            _scalar(conn, "SELECT failed_login_attempts FROM users WHERE user_id = %s", (people["target"],))
            == MAX_FAILED_LOGIN_ATTEMPTS
        )
        # another account of the same organisation, from the same address, is not throttled by it
        other = legacy_http.__class__(legacy_http.app, base_url="https://testserver", client=(IP, 45678))
        _login(other, a, "orderer@org.test", "orderer-pass-1")
        assert (
            other.post("/auth/password", json={"current_password": "orderer-pass-1", "new_password": NEW}).status_code
            == 204
        )

    def test_unknown_and_organisation_fields_are_refused(self, legacy_http, world, people):
        _login(legacy_http, world["a"], "target@org.test", "target-pass-1")
        for extra in ({"org_id": str(world["b"])}, {"user_id": str(people["admin"])}, {"password": "x"}):
            r = legacy_http.post(
                "/auth/password", json={"current_password": "target-pass-1", "new_password": NEW, **extra}
            )
            assert r.status_code == 422
        r = legacy_http.post("/auth/password", json={"current_password": "x" * 5000, "new_password": NEW})
        assert r.status_code == 422

    def test_the_administrator_flow_end_to_end(self, legacy_http, world, people, conn):
        a = world["a"]
        _login(legacy_http, a, ADMIN_EMAIL, ADMIN_PASSWORD)
        created = legacy_http.post(
            "/admin/users", json={"email": "hired@org.test", "password": "first-pass-1", "full_name": "Dr Hired"}
        )
        assert created.status_code == 201
        new_id = created.json()["user_id"]
        assert (
            legacy_http.post("/admin/users", json={"email": "hired@org.test", "password": "other-pass-9"}).status_code
            == 409
        )
        grant = legacy_http.post(f"/admin/users/{new_id}/roles", json={"role": "Orderer"})
        assert grant.status_code == 201
        # the new user signs in on a second client, is reset, and is signed out by it
        user = legacy_http.__class__(legacy_http.app, base_url="https://testserver", client=("203.0.113.9", 4000))
        _login(user, a, "hired@org.test", "first-pass-1")
        assert user.get("/auth/me").status_code == 200
        assert legacy_http.post(f"/admin/users/{new_id}/password", json={"password": NEW}).status_code == 204
        assert user.get("/auth/me").status_code == 401
        _login(user, a, "hired@org.test", "first-pass-1", expect=401)
        _login(user, a, "hired@org.test", NEW)
        # lock, then unlock over HTTP
        for _ in range(MAX_FAILED_LOGIN_ATTEMPTS):
            _login(user, a, "hired@org.test", "wrong", expect=401)
        _login(user, a, "hired@org.test", NEW, expect=401)
        assert legacy_http.post(f"/admin/users/{new_id}/unlock").status_code == 204
        _login(user, a, "hired@org.test", NEW)

    def test_the_administrative_refusals_are_one_vocabulary_and_do_not_depend_on_the_target(
        self, legacy_http, world, people
    ):
        a = world["a"]
        targets = (str(people["target"]), str(people["b_user"]), str(uuid.uuid4()), "not-a-uuid")
        # a non-administrator: the same 403 whatever the target is
        _login(legacy_http, a, "orderer@org.test", "orderer-pass-1")
        forbidden = set()
        for target in targets:
            for path, body in (
                (f"/admin/users/{target}/password", {"password": NEW}),
                (f"/admin/users/{target}/unlock", None),
                (f"/admin/patient-logins/{target}/password", {"password": NEW}),
                (f"/admin/patient-logins/{target}/unlock", None),
            ):
                r = legacy_http.post(path, json=body) if body is not None else legacy_http.post(path)
                forbidden.add((r.status_code, r.text))
        r = legacy_http.post("/admin/users", json={"email": "z@org.test", "password": "first-pass-1"})
        forbidden.add((r.status_code, r.text))
        assert forbidden == {(403, '{"detail":"Not permitted."}')}
        # an administrator: another organisation's user and an invented one are the same 404
        _login(legacy_http, a, ADMIN_EMAIL, ADMIN_PASSWORD)
        missing = set()
        for target in (str(people["b_user"]), str(uuid.uuid4()), "not-a-uuid"):
            for path, body in (
                (f"/admin/users/{target}/password", {"password": NEW}),
                (f"/admin/users/{target}/unlock", None),
                (f"/admin/patient-logins/{target}/password", {"password": NEW}),
                (f"/admin/patient-logins/{target}/unlock", None),
            ):
                r = legacy_http.post(path, json=body) if body is not None else legacy_http.post(path)
                missing.add((r.status_code, r.text))
        assert missing == {(404, '{"detail":"Not found."}')}

    def test_an_administrator_resetting_their_own_account_is_told_to_use_the_self_service_route(
        self, legacy_http, world, people
    ):
        _login(legacy_http, world["a"], ADMIN_EMAIL, ADMIN_PASSWORD)
        r = legacy_http.post(f"/admin/users/{people['admin']}/password", json={"password": NEW})
        assert r.status_code == 403 and "self-service" in r.json()["detail"]
        assert legacy_http.get("/auth/me").status_code == 200  # nothing ended

    def test_a_password_the_service_cannot_store_is_a_400_after_the_gate_and_never_echoed(
        self, legacy_http, world, people
    ):
        _login(legacy_http, world["a"], ADMIN_EMAIL, ADMIN_PASSWORD)
        for bad in ("", "é" * 513):  # AUTH-14: was "w" * 73 under the 72-byte ceiling
            r = legacy_http.post(f"/admin/users/{people['target']}/password", json={"password": bad})
            assert r.status_code == 400 and (bad == "" or bad not in r.text)
        r = legacy_http.post("/admin/users", json={"email": "ok@org.test", "password": ""})
        assert r.status_code == 400

    def test_the_patient_routes_over_http(self, legacy_http, world, people, conn, dao):
        a = world["a"]
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        patient_id = _scalar(conn, "SELECT patient_id FROM patients WHERE org_id = %s LIMIT 1", (a,))
        login_id = dao.enrol_patient_login(admin, patient_id, "patient@org.test", "patient-pass-1")
        portal = legacy_http.__class__(legacy_http.app, base_url="https://testserver", client=("203.0.113.20", 5000))
        ok = portal.post(
            "/portal/login", json={"email": "patient@org.test", "org_id": str(a), "password": "patient-pass-1"}
        )
        assert ok.status_code == 204 and portal.get("/portal/me").status_code == 200
        wrong = portal.post("/portal/password", json={"current_password": "no", "new_password": NEW})
        assert wrong.status_code == 401 and GENERIC_AUTH_ERROR in wrong.text
        done = portal.post("/portal/password", json={"current_password": "patient-pass-1", "new_password": NEW})
        assert done.status_code == 204 and "clinical_patient_session=" in done.headers["set-cookie"]
        assert portal.get("/portal/me").status_code == 401
        # a STAFF cookie is not a patient session here, and a portal cookie is not a staff session on the admin routes
        _login(legacy_http, a, ADMIN_EMAIL, ADMIN_PASSWORD)
        assert (
            legacy_http.post("/portal/password", json={"current_password": "x", "new_password": NEW}).status_code == 401
        )
        # admin reset and unlock of the patient credential
        assert (
            legacy_http.post(f"/admin/patient-logins/{login_id}/password", json={"password": NEWER}).status_code == 204
        )
        assert (
            portal.post(
                "/portal/login", json={"email": "patient@org.test", "org_id": str(a), "password": NEWER}
            ).status_code
            == 204
        )
        assert legacy_http.post(f"/admin/patient-logins/{login_id}/unlock").status_code == 204

    def test_the_credential_routes_are_not_on_the_anonymous_surface(self, legacy_http):
        for path in ("/auth/password", "/portal/password", "/admin/users"):
            assert legacy_http.post(path, json={}).status_code in (401, 422)
        # a malformed body from an anonymous caller is the same 401 the well-formed one gets: the session is checked first
        r1 = legacy_http.post("/auth/password", json={"current_password": "a", "new_password": "b"})
        r2 = legacy_http.post("/auth/password", json={"current_password": "a" * 5000})
        assert r1.status_code == 401
        assert r2.status_code in (401, 422)


# ═══════════════════════════════════════════════════════════════════════════
# C. THE PRODUCTION DEFAULT: bound tenancy, real roles
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.bound_tenancy
class TestBoundTenancy:
    @pytest.fixture()
    def hired(self, conn, dao, world):
        return _add_user(conn, dao, world["a"], "target@org.test", "target-pass-1", ("Orderer",))

    def _admin_client(self, http, world):
        assert (
            http.post(
                "/auth/login", json={"email": ADMIN_EMAIL, "org_id": str(world["a"]), "password": ADMIN_PASSWORD}
            ).status_code
            == 204
        )
        return http

    def _other_client(self, http):
        from fastapi.testclient import TestClient

        return TestClient(http.app, base_url="https://testserver", client=("203.0.113.9", 4000))

    def test_the_request_role_cannot_write_or_read_a_staff_password_hash_which_is_why_there_are_two_connections(
        self, conn, world, make_dao
    ):
        psycopg = pytest.importorskip("psycopg")
        web, raw = make_dao("web")
        admin = make_dao("auth")[0].login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD)
        for statement in (
            "SELECT password_hash FROM users LIMIT 1",
            "UPDATE users SET password_hash = 'x' WHERE org_id = %s",
            "UPDATE users SET password_reset_required = TRUE WHERE org_id = %s",
        ):
            raw.rollback()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                web.session_valid(admin.token)  # binds the transaction
                params = (world["a"],) if "%s" in statement else ()
                raw.execute(statement, params)
            raw.rollback()
        # the methods that need it refuse to run there rather than fail halfway
        validated = web.session_valid(admin.token)
        with pytest.raises(ConfigurationError):
            web.change_own_password(validated, "a", "b")
        with pytest.raises(ConfigurationError):
            web.reset_user_password(validated, world["user_b"], NEW)

    def test_the_whole_staff_lifecycle_through_two_connections(self, conn, http, world, hired):
        a = world["a"]
        admin = self._admin_client(http, world)
        user = self._other_client(http)
        created = admin.post("/admin/users", json={"email": "hired@org.test", "password": "first-pass-1"})
        assert created.status_code == 201, created.text
        new_id = created.json()["user_id"]
        assert admin.post(f"/admin/users/{new_id}/roles", json={"role": "Orderer"}).status_code == 201
        assert (
            user.post(
                "/auth/login", json={"email": "hired@org.test", "org_id": str(a), "password": "first-pass-1"}
            ).status_code
            == 204
        )
        old_token = user.cookies.get("clinical_session")
        assert user.get("/auth/me").status_code == 200

        # Administrator reset: written by the authenticator, sessions ended by the bound Administrator function
        assert admin.post(f"/admin/users/{new_id}/password", json={"password": NEW}).status_code == 204
        assert user.get("/auth/me", cookies={"clinical_session": old_token}).status_code == 401
        assert (
            _scalar(
                conn, "SELECT count(*) FROM sessions WHERE user_id = %s AND terminated_at IS NULL", (uuid.UUID(new_id),)
            )
            == 0
        )
        assert (
            user.post(
                "/auth/login", json={"email": "hired@org.test", "org_id": str(a), "password": "first-pass-1"}
            ).status_code
            == 401
        )
        assert (
            user.post("/auth/login", json={"email": "hired@org.test", "org_id": str(a), "password": NEW}).status_code
            == 204
        )

        # self-service change by the user: verified against the stored hash by the authenticator, the calling session ends
        wrong = user.post("/auth/password", json={"current_password": "nope", "new_password": NEWER})
        assert wrong.status_code == 401 and GENERIC_AUTH_ERROR in wrong.text
        assert _scalar(conn, "SELECT failed_login_attempts FROM users WHERE user_id = %s", (uuid.UUID(new_id),)) == 1
        done = user.post("/auth/password", json={"current_password": NEW, "new_password": NEWER})
        assert done.status_code == 204
        assert user.get("/auth/me").status_code == 401
        assert (
            _scalar(conn, "SELECT password_reset_required FROM users WHERE user_id = %s", (uuid.UUID(new_id),)) is False
        )
        assert (
            user.post("/auth/login", json={"email": "hired@org.test", "org_id": str(a), "password": NEWER}).status_code
            == 204
        )

        # lock and unlock
        from clinical.auth_endpoints import _LOGIN_THROTTLE

        _LOGIN_THROTTLE.reset()  # (the per-source login window is not what is under test here)
        for _ in range(MAX_FAILED_LOGIN_ATTEMPTS):
            assert (
                user.post(
                    "/auth/login", json={"email": "hired@org.test", "org_id": str(a), "password": "wrong"}
                ).status_code
                == 401
            )
        assert (
            user.post("/auth/login", json={"email": "hired@org.test", "org_id": str(a), "password": NEWER}).status_code
            == 401
        )
        assert admin.post(f"/admin/users/{new_id}/unlock").status_code == 204
        _LOGIN_THROTTLE.reset()
        assert (
            user.post("/auth/login", json={"email": "hired@org.test", "org_id": str(a), "password": NEWER}).status_code
            == 204
        )

        # the audit trail, read as the owner: every step recorded, no password anywhere
        for action in (
            "user_created",
            "user_password_reset",
            "user_sessions_ended",
            "password_changed",
            "password_change_failed",
            "user_unlocked",
        ):
            assert _audit_actions(conn, a, action) >= 1, action
        log = _whole_audit_log_text(conn)
        for secret in ("first-pass-1", NEW, NEWER, "nope"):
            assert secret not in log

    def test_the_other_sessions_of_a_self_changing_user_ARE_ended_under_the_bound_roles(
        self, conn, http, world, hired
    ):
        """The limit that once needed a migration is closed by `auth_sessions_end_user` (0023): the authenticator holds no UPDATE on
        `sessions`, and a self-service password change now ends the user's OTHER sessions through that narrow definer function."""
        a = world["a"]
        mine, other = self._other_client(http), self._other_client(http)
        for client in (mine, other):
            assert (
                client.post(
                    "/auth/login", json={"email": "target@org.test", "org_id": str(a), "password": "target-pass-1"}
                ).status_code
                == 204
            )
        assert (
            mine.post("/auth/password", json={"current_password": "target-pass-1", "new_password": NEW}).status_code
            == 204
        )
        assert mine.get("/auth/me").status_code == 401
        assert other.get("/auth/me").status_code == 401  # ended by the change, through the authenticator's definer function

    def test_cross_tenant_the_administrator_of_one_organisation_cannot_touch_another(self, conn, http, world, hired):
        admin = self._admin_client(http, world)
        before = _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (world["user_b"],))
        for path, body in (
            (f"/admin/users/{world['user_b']}/password", {"password": NEW}),
            (f"/admin/users/{world['user_b']}/unlock", None),
        ):
            r = admin.post(path, json=body) if body else admin.post(path)
            assert r.status_code == 404 and r.json() == {"detail": "Not found."}
        assert _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (world["user_b"],)) == before
        # a created user lands in the caller's organisation whatever the body says (the field is refused outright)
        r = admin.post(
            "/admin/users", json={"email": "x@org.test", "password": "first-pass-1", "org_id": str(world["b"])}
        )
        assert r.status_code == 422
        ok = admin.post("/admin/users", json={"email": "x@org.test", "password": "first-pass-1"})
        assert (
            _scalar(conn, "SELECT org_id FROM users WHERE user_id = %s", (uuid.UUID(ok.json()["user_id"]),))
            == world["a"]
        )

    def test_a_non_administrator_is_refused_on_every_administrative_route_with_real_roles(
        self, conn, http, world, hired
    ):
        user = self._other_client(http)
        assert (
            user.post(
                "/auth/login", json={"email": "target@org.test", "org_id": str(world["a"]), "password": "target-pass-1"}
            ).status_code
            == 204
        )
        before = _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (world["user_a"],))
        for path, body in (
            (f"/admin/users/{world['user_a']}/password", {"password": NEW}),
            (f"/admin/users/{world['user_a']}/unlock", None),
            ("/admin/users", {"email": "q@org.test", "password": "first-pass-1"}),
        ):
            r = user.post(path, json=body) if body else user.post(path)
            assert r.status_code == 403 and r.json() == {"detail": "Not permitted."}
        assert _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (world["user_a"],)) == before

    def test_the_patient_lifecycle_through_the_real_roles(self, conn, http, world, patient_login_a):
        a = world["a"]
        admin = self._admin_client(http, world)
        patient = self._other_client(http)
        login = {"email": "portal@org.test", "org_id": str(a)}
        assert patient.post("/portal/login", json={**login, "password": "a-portal-password-1"}).status_code == 204
        old = patient.cookies.get("clinical_patient_session")
        assert (
            patient.post("/portal/password", json={"current_password": "wrong", "new_password": NEW}).status_code == 401
        )
        assert (
            patient.post(
                "/portal/password", json={"current_password": "a-portal-password-1", "new_password": NEW}
            ).status_code
            == 204
        )
        assert patient.get("/portal/me", cookies={"clinical_patient_session": old}).status_code == 401
        assert patient.post("/portal/login", json={**login, "password": NEW}).status_code == 204
        # reset by the administrator ends the patient's sessions through the bound function, in the same transaction
        live = patient.cookies.get("clinical_patient_session")
        assert (
            admin.post(
                f"/admin/patient-logins/{patient_login_a['login_id']}/password", json={"password": NEWER}
            ).status_code
            == 204
        )
        assert patient.get("/portal/me", cookies={"clinical_patient_session": live}).status_code == 401
        assert patient.post("/portal/login", json={**login, "password": NEWER}).status_code == 204
        for _ in range(MAX_FAILED_LOGIN_ATTEMPTS):
            assert patient.post("/portal/login", json={**login, "password": "wrong"}).status_code == 401
        assert patient.post("/portal/login", json={**login, "password": NEWER}).status_code == 401
        assert admin.post(f"/admin/patient-logins/{patient_login_a['login_id']}/unlock").status_code == 204
        assert patient.post("/portal/login", json={**login, "password": NEWER}).status_code == 204
        assert _audit_actions(conn, a, "patient_password_reset") == 1
        assert _audit_actions(conn, a, "patient_password_changed") == 1
        assert NEW not in _whole_audit_log_text(conn) and NEWER not in _whole_audit_log_text(conn)


# ═══════════════════════════════════════════════════════════════════════════
# D. STRUCTURE (syntax tree; no database)
# ═══════════════════════════════════════════════════════════════════════════


def _methods(path: str) -> dict:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    out = {}
    for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "DataAccess"]:
        for node in cls.body:
            if isinstance(node, ast.FunctionDef):
                out[node.name] = node
    return out


class TestStructure:
    AUTHENTICATOR_ONLY = ("change_own_password", "reset_user_password", "change_own_patient_password", "reset_own_patient_password_by_code")

    def test_the_methods_that_touch_a_hash_say_so_before_anything_else_and_nothing_else_writes_one(self):
        methods = _methods("clinical/data_access.py")
        for name in self.AUTHENTICATOR_ONLY:
            body = ast.unparse(methods[name])
            assert f"self._require_authenticator('{name}')" in body
            first_sql = min(body.index(call) for call in ("self._execute(", "self._query") if call in body)
            assert body.index("self._require_authenticator(") < first_sql
        # no OTHER method writes password_hash: the only writers are the INSERTs (creation) and these four
        writers = sorted(name for name, node in methods.items() if "SET password_hash" in ast.unparse(node))
        # AUTH-15: `complete_second_factor_enrolment` also writes a hash, and only when a hand-over password must be replaced at the
        # end of a first enrolment; it is an authenticator-only method too (it opens with `_require_authenticator`, asserted below).
        assert writers == sorted(
            self.AUTHENTICATOR_ONLY + ("reset_patient_password", "complete_second_factor_enrolment")
        ), writers
        assert "self._require_authenticator('complete_second_factor_enrolment')" in ast.unparse(
            methods["complete_second_factor_enrolment"]
        )

    def test_the_gated_methods_gate_first(self):
        methods = _methods("clinical/data_access.py")
        for name in (
            "reset_user_password",
            "end_user_sessions",
            "unlock_user",
            "unlock_patient_login",
            "reset_patient_password",
            "create_staff_user",
        ):
            body = ast.unparse(methods[name])
            assert "self._require_role(session, 'Administrator')" in body, name
            assert body.index("_require_role") < body.index("UPDATE") if "UPDATE" in body else True

    def test_no_request_model_or_route_signature_names_an_organisation_an_actor_or_a_role(self):
        tree = ast.parse((ROOT / "clinical/credential_endpoints.py").read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name.endswith("Request"):
                names.update(
                    t.target.id for t in node.body if isinstance(t, ast.AnnAssign) and isinstance(t.target, ast.Name)
                )
        assert names.isdisjoint(
            {"org_id", "actor", "user_id", "created_by", "role", "roles", "disabled", "is_system_account"}
        ), names
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name.endswith("Request"):
                assert any(
                    isinstance(kw.value, ast.Constant) and kw.value.value == "forbid"
                    for stmt in node.body
                    if isinstance(stmt, ast.Assign)
                    for call in [stmt.value]
                    if isinstance(call, ast.Call)
                    for kw in call.keywords
                    if kw.arg == "extra"
                ), node.name

    def test_every_route_authenticates_through_a_session_dependency_and_only_the_two_that_need_it_use_the_authenticator(
        self,
    ):
        source = (ROOT / "clinical/credential_endpoints.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        routes = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef)
            and any(isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "post" for d in n.decorator_list)
        ]
        assert len(routes) == 14  # 7 AUTH-14 routes, with AUTH-15 the enrolment-code and two recovery routes, the patient portal port's two phone POSTs, and the two POSTs of the permission a phone change needs
        uses_auth = set()
        for fn in routes:
            text = ast.unparse(fn)
            # AUTH-14 (enforced password reset): the two change-own-password routes use the `..._password_change_allowed` variants of the
            # session dependencies (the only routes that must stay reachable for a session whose account must change its password)
            assert (
                "Depends(_get_session)" in text
                or "Depends(_get_patient_session)" in text
                or "Depends(_get_session_password_change_allowed)" in text
                or "Depends(_get_patient_session_password_change_allowed)" in text
            ), fn.name
            if "_get_auth_data_access" in text:
                uses_auth.add(fn.name)
        # AUTH-15: the three new admin routes read or write the enrolment-code hash and the factor, which only the authenticator can
        assert uses_auth == {
            "change_own_password",
            "change_own_portal_password",
            "reset_user_password",
            "issue_mfa_enrolment_code",
            "request_mfa_recovery",
            "approve_mfa_recovery",
            # the patient portal port: confirming the patient's own sign-in phone writes columns only the authenticator may touch
            # (`portal_phone_start` only sends the code and keeps it in memory; it writes nothing, so it uses the session's own connection)
            "portal_phone_confirm",
            # asking for the permission code reads the CURRENT verified number, a column only the authenticator may read
            "portal_phone_authorise_start",
        }
        # the login routes' pinned count is untouched: this module is where the other authenticator users live
        auth_source = (ROOT / "clinical/auth_endpoints.py").read_text(encoding="utf-8")
        # 4 + AUTH-15: the two enrolment routes; 8 with HOSPITAL ONBOARDING (migration 0024, WP4): the four token routes (`/auth/activate/inspect|begin|
        # complete`, `/auth/password-reset/complete`) also run on the authenticator connection. Each carries NO session dependency, which is right: the
        # one-time token is the credential (extended, never loosened).
        # 10 with the hospital network (migration 0051): the sign-in pre-check `_staff_network_verdict` reads the network lists on the authenticator connection
        # 12 with registered computers (migration 0058): the sign-in pre-check `/auth/computer` and the code redemption `/auth/computer/register`
        assert auth_source.count("Depends(_get_auth_data_access)") == 14  # 14 with the patient's "forgot my password" (two routes); 10 before migration 0054; 9 before migration 0051; 8 before the patient portal port, which adds the outside sign-in callback

    def test_no_route_handler_catches_everything_or_echoes_a_password(self):
        source = (ROOT / "clinical/credential_endpoints.py").read_text(encoding="utf-8")
        assert "except Exception" not in source and "except:" not in source
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "HTTPException":
                for kw in node.keywords:
                    if kw.arg == "detail":
                        assert "password" not in ast.unparse(kw.value).replace("detail=", "").split("Too many")[
                            0
                        ] or isinstance(kw.value, ast.Constant), ast.unparse(node)
