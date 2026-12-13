"""
AUTH-14, FOUNDER DECISION (Option A, final): the password policy and the forced reset.

  * MINIMUM 12 characters (Unicode code points after NFKC), long passphrases up to 1024 bytes (stored under a versioned pre-hash:
    nothing truncated, every older hash still verifies), a LOCAL common/compromised-password blocklist (no outbound call), refusal of the
    account e-mail / local part / organisation name, NO arbitrary expiry;
  * ENFORCED PASSWORD RESET BEFORE NORMAL ACCESS: a session whose account has `password_reset_required` set may call ONLY change-own-
    password and logout; everything else is a 403 with the fixed body `password_change_required`, centrally, in legacy and bound mode;
  * the policy is applied on EVERY path that sets a password.

Every test here runs on the production state (`_policy_on`); the rest of the suite pins the policy OFF in the two conftests because it is
about other things (see clinical/tests/conftest.py::_password_policy_is_off_unless_asked).

Run on scratch PostgreSQL only.
"""

import datetime as dt
import pathlib
import re
import subprocess
import sys
import uuid

import pytest

from clinical import password_policy
from clinical.data_access import (
    LONG_PASSWORD_HASH_PREFIX,
    AuthenticationError,
    BcryptHasher,
    DataAccess,
    InvalidPasswordError,
    validate_password,
)
from clinical.password_policy import (
    MESSAGE_COMMON,
    MESSAGE_IDENTITY,
    MESSAGE_REPEATED,
    MESSAGE_TOO_LONG,
    MESSAGE_TOO_SHORT,
    PasswordPolicyError,
    PasswordPolicyUnavailableError,
)
from clinical.tests.test_closure_auth15_mandatory_mfa import (  # noqa: F401  (fixtures and helpers)
    KEY,
    Clock,
    _enrol,
    _issue,
    _unenrolled,
    admins,
    clock,
    code_at,
    mdao,
)
from clinical.tests.test_privilege_boundary import DSN, conn, dao, seeded, tenant  # noqa: F401  (fixtures)
from clinical.tests.test_stab_auth14_credential_lifecycle import (  # noqa: F401  (fixtures and helpers)
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    IP,
    _add_user,
    _login,
    _scalar,
    _whole_audit_log_text,
    legacy_http,
    people,
)
from clinical.tests.test_stab_data11_application_cutover import (  # noqa: F401  (fixtures)
    EMAIL_A,
    PASSWORD,
    http,
    make_dao,
    patient_login_a,
    sessions_a,
)
from clinical.tests.test_stab_data11_tenant_isolation import world  # noqa: F401  (fixtures)

# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811

ROOT = pathlib.Path(__file__).resolve().parents[2]
GOOD = "a-sound-passphrase-1"  # 20 characters, not common
GOOD2 = "another-sound-passphrase-2"
LONG_A = "the quick brown fox jumps over the lazy dog while the ward round continues " + "A" * 10  # > 72 bytes
LONG_B = LONG_A[:72] + "different tail beyond the seventy-second byte"  # equal to LONG_A in its first 72 bytes


@pytest.fixture(autouse=True)
def _policy_on(seeded, world, people, monkeypatch):
    """The production state for every test in this file. The shared fixtures above create users with short throw-away passwords, so
    they are built FIRST (with the suite's pin) and the policy is switched ON immediately before the test body runs. (The first-enrolment
    test switches the mandatory second factor on for itself.)"""
    monkeypatch.setattr(password_policy, "PASSWORD_POLICY_ENFORCED", True)


def _fresh_dao(conn):
    return DataAccess(conn, password_hasher=BcryptHasher(rounds=4))


# ═══════════════════════════════════════════════════════════════════════════
# 1. THE POLICY, AS A PURE FUNCTION
# ═══════════════════════════════════════════════════════════════════════════


class TestThePolicyItself:
    @pytest.mark.parametrize(
        "bad,message",
        [
            ("a", MESSAGE_TOO_SHORT),
            ("x" * 11, MESSAGE_TOO_SHORT),
            ("abcdefghijk", MESSAGE_TOO_SHORT),
            ("é" * 11, MESSAGE_TOO_SHORT),  # 11 code points although 22 bytes
            ("é" * 5, MESSAGE_TOO_SHORT),  # five composed characters: 5 code points after NFKC, 10 before
            ("ﬁ" * 5, MESSAGE_TOO_SHORT),  # five ligature code points; NFKC expands each to 2 -> 10, still short
            ("a" * 12, MESSAGE_REPEATED),
            ("!" * 40, MESSAGE_REPEATED),
            ("password1234", MESSAGE_COMMON),
            ("Password1234!", MESSAGE_COMMON),
            ("PASSWORD1234", MESSAGE_COMMON),  # case-insensitive
            ("ｐａｓｓｗｏｒｄ１２３４", MESSAGE_COMMON),  # full-width: NFKC folds it to the common password
            ("i love you 99", MESSAGE_COMMON),
            ("qwertyuiop12", MESSAGE_COMMON),
            ("iloveyou2024!!", MESSAGE_COMMON),
        ],
    )
    def test_a_password_that_breaks_the_policy_is_refused_with_fixed_text(self, bad, message):
        with pytest.raises(PasswordPolicyError) as refused:
            password_policy.check_password(bad)
        assert str(refused.value) == message
        assert len(bad) < 4 or bad not in str(refused.value)

    @pytest.mark.parametrize(
        "good",
        [
            GOOD,
            "x" * 11 + "y",  # exactly 12, not repeated
            "é" * 11 + "e",  # 12 code points
            "é" * 6 + "abc",  # 6 composed + 3 = 9 after NFKC: SHORT (control for the case below)
        ][:3],
    )
    def test_twelve_code_points_and_not_common_is_accepted(self, good):
        password_policy.check_password(good)

    def test_the_length_is_counted_in_code_points_after_nfkc_not_in_bytes_or_raw_code_points(self):
        assert password_policy.code_point_count("é" * 12) == 12  # 24 bytes, 12 code points
        assert password_policy.code_point_count("é" * 6) == 6  # composed by NFKC: 12 raw code points count as 6
        with pytest.raises(PasswordPolicyError):
            password_policy.check_password("é" * 6)
        password_policy.check_password("é" * 6 + "z" * 6)

    def test_the_identity_rules(self):
        email, org = "jane.doe@hospital.example", "Saint Elsewhere General"
        for bad in (
            "jane.doe@hospital.example",
            "JANE.DOE@hospital.example",
            "jane.doe2024!!",  # the local part with a trailing run of digits and punctuation
            "saint elsewhere general",
            "SaintElsewhereGeneral",
            "Saint Elsewhere General 2025",
        ):
            with pytest.raises(PasswordPolicyError) as refused:
                password_policy.check_password(bad, email=email, org_name=org)
            assert str(refused.value) == MESSAGE_IDENTITY, bad
        password_policy.check_password("jane.doe is on ward nine tonight", email=email, org_name=org)  # contains, does not equal
        password_policy.check_password(GOOD, email=email, org_name=org)

    def test_the_blocklist_is_the_documented_public_list_not_an_invented_one(self):
        header = [ln for ln in pathlib.Path(password_policy.BLOCKLIST_PATH).read_text(encoding="utf-8").split("\n")[:40] if ln.startswith("#")]
        text = "\n".join(header)
        for needle in (
            "https://github.com/danielmiessler/SecLists",
            "ba0ab4140247b1a1d31bd829053fe70df2d40bbd",
            "MIT",
            "c2e5696882c603b76bb67a47ee970897e5a76fc4c3f5547abe3d0ca340c576e0",  # sha256 of the NCSC 100k source file
            "68782d6a4a19a4768d5f15dd66bd534e7a33055cc755411e33f16d18c50fdcce",  # sha256 of the 10k source file
            "body-sha256",
        ):
            assert needle in text, needle
        assert len(password_policy.blocklist()) > 90000

    def test_the_blocklist_fails_closed_when_it_is_missing_or_altered(self, tmp_path):
        good = pathlib.Path(password_policy.BLOCKLIST_PATH).read_text(encoding="utf-8")
        missing = tmp_path / "gone.txt"
        with pytest.raises(PasswordPolicyUnavailableError):
            password_policy._read_blocklist(missing)
        altered = tmp_path / "altered.txt"
        altered.write_text(good + "one-entry-added-by-hand\n", encoding="utf-8")
        with pytest.raises(PasswordPolicyUnavailableError):
            password_policy._read_blocklist(altered)
        emptied = tmp_path / "emptied.txt"
        emptied.write_text("\n".join(good.split("\n")[:25]) + "\n", encoding="utf-8")
        with pytest.raises(PasswordPolicyUnavailableError):
            password_policy._read_blocklist(emptied)
        intact = tmp_path / "intact.txt"
        intact.write_text(good, encoding="utf-8")
        assert len(password_policy._read_blocklist(intact)) == len(password_policy.blocklist())

    def test_a_service_whose_blocklist_cannot_be_read_sets_no_password(self, monkeypatch, conn, world):
        def broken():
            raise PasswordPolicyUnavailableError("test")

        monkeypatch.setattr(password_policy, "blocklist", broken)
        with pytest.raises(PasswordPolicyUnavailableError):
            _fresh_dao(conn).create_user(world["a"], "nobody@org.test", GOOD)
        assert _scalar(conn, "SELECT count(*) FROM users WHERE email = 'nobody@org.test'") == 0

    def test_no_outbound_call_is_possible_from_the_policy_module(self):
        import ast

        tree = ast.parse((ROOT / "clinical" / "password_policy.py").read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert not imported & {"socket", "urllib", "http", "requests", "httpx", "ssl", "ftplib", "smtplib", "aiohttp"}, imported


# ═══════════════════════════════════════════════════════════════════════════
# 2. LONG PASSPHRASES
# ═══════════════════════════════════════════════════════════════════════════


class TestLongPassphrases:
    def test_the_storage_forms(self):
        hasher = BcryptHasher(rounds=4)
        short = hasher.hash("p" * 72)
        long = hasher.hash("p" * 73)
        assert short.startswith("$2b$") and long.startswith(LONG_PASSWORD_HASH_PREFIX + "$2b$")
        assert hasher.verify("p" * 72, short) and hasher.verify("p" * 73, long)
        # an older hash is plain bcrypt and still verifies exactly as before; nothing changed for it
        import bcrypt

        legacy = bcrypt.hashpw(b"an old password", bcrypt.gensalt(4)).decode("ascii")
        assert hasher.verify("an old password", legacy) and not hasher.verify("an old passwore", legacy)

    def test_nothing_is_truncated_two_passphrases_equal_in_their_first_72_bytes_are_different(self):
        hasher = BcryptHasher(rounds=4)
        assert LONG_A.encode()[:72] == LONG_B.encode()[:72] and LONG_A != LONG_B
        stored = hasher.hash(LONG_A)
        assert hasher.verify(LONG_A, stored)
        assert not hasher.verify(LONG_B, stored)  # the TRUNCATION ATTACK: same first 72 bytes, different passphrase
        assert not hasher.verify(LONG_A[:72], stored)  # and the 72-byte prefix alone does not open it
        import bcrypt

        plain_of_prefix = bcrypt.hashpw(LONG_A.encode()[:72], bcrypt.gensalt(4)).decode("ascii")
        assert not hasher.verify(LONG_A, plain_of_prefix)  # nor does the full passphrase open a hash of its own prefix
        assert not hasher.verify(LONG_B, plain_of_prefix)

    def test_the_ceiling_is_1024_bytes(self):
        validate_password("a" * 1024)
        validate_password("é" * 512)
        for too_long in ("a" * 1025, "é" * 513):
            with pytest.raises(InvalidPasswordError) as refused:
                validate_password(too_long)
            assert str(refused.value) == MESSAGE_TOO_LONG

    def test_verification_costs_one_bcrypt_whatever_the_form(self, monkeypatch):
        """AUTH-16: every path spends the same single bcrypt check (the timing discipline is unchanged)."""
        import bcrypt

        calls = []
        real = bcrypt.checkpw
        monkeypatch.setattr(bcrypt, "checkpw", lambda p, h: calls.append(len(p)) or real(p, h))
        hasher = BcryptHasher(rounds=4)
        plain, long = hasher.hash("short password"), hasher.hash(LONG_A)
        for candidate, stored in (
            ("short password", plain),
            ("wrong password", plain),
            (LONG_A, plain),  # over 72 bytes against a plain hash: refused, but the work is still spent
            ("short password", long),
            (LONG_A, long),
            (LONG_B, long),
        ):
            calls.clear()
            hasher.verify(candidate, stored)
            assert len(calls) == 1, (candidate[:12], len(calls))
        calls.clear()
        hasher.verify(LONG_A, "not-a-hash")  # garbage in the stored column: refused, never an exception
        assert not hasher.verify(LONG_A, LONG_A)

    def test_end_to_end_change_login_prefix_wrong_passphrase_and_truncation(self, conn, dao, world, people):
        a = world["a"]
        session = dao.login("target@org.test", a, "target-pass-1")
        dao.change_own_password(session, "target-pass-1", LONG_A)
        stored = _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["target"],))
        assert stored.startswith("$gs256$$2b$")
        assert dao.login("target@org.test", a, LONG_A).user_id == people["target"]
        for wrong in (LONG_B, LONG_A + "x", LONG_A[:72], "target-pass-1"):  # four: five would lock the account
            with pytest.raises(AuthenticationError):
                dao.login("target@org.test", a, wrong)
        # a wrong CURRENT passphrase that equals the real one in its first 72 bytes cannot authorise a change either
        again = dao.login("target@org.test", a, LONG_A)
        with pytest.raises(AuthenticationError):
            dao.change_own_password(again, LONG_B, GOOD2)
        dao.change_own_password(again, LONG_A, GOOD)  # and the real one can
        assert _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (people["target"],)).startswith("$2b$")
        assert LONG_A not in _whole_audit_log_text(conn)

    def test_every_path_stores_a_long_passphrase_losslessly(self, conn, dao, world, people):
        a = world["a"]
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        uid = dao.create_staff_user(admin, "long-created@org.test", LONG_A)
        assert dao.login("long-created@org.test", a, LONG_A).user_id == uid
        with pytest.raises(AuthenticationError):
            dao.login("long-created@org.test", a, LONG_B)
        dao.reset_user_password(admin, people["target"], LONG_B)
        assert dao.login("target@org.test", a, LONG_B).user_id == people["target"]
        with pytest.raises(AuthenticationError):
            dao.login("target@org.test", a, LONG_A)


# ═══════════════════════════════════════════════════════════════════════════
# 3. EVERY PATH THAT SETS A PASSWORD APPLIES THE POLICY
# ═══════════════════════════════════════════════════════════════════════════

BAD_PASSWORDS = ("a", "x" * 11, "password1234", "a" * 14)


def _no_change(conn, user_id, table="users", key="user_id"):
    return _scalar(conn, f"SELECT password_hash FROM {table} WHERE {key} = %s", (user_id,))


class TestEveryPathAppliesThePolicy:
    @pytest.mark.parametrize("bad", BAD_PASSWORDS)
    def test_create_staff_user(self, conn, dao, world, bad):
        admin = dao.login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD)
        with pytest.raises(InvalidPasswordError):
            dao.create_staff_user(admin, "policy-new@org.test", bad)
        assert _scalar(conn, "SELECT count(*) FROM users WHERE email = 'policy-new@org.test'") == 0
        dao.create_staff_user(admin, "policy-new@org.test", GOOD)

    @pytest.mark.parametrize("bad", BAD_PASSWORDS)
    def test_change_own_password(self, conn, dao, world, people, bad):
        before = _no_change(conn, people["target"])
        session = dao.login("target@org.test", world["a"], "target-pass-1")
        with pytest.raises(InvalidPasswordError) as refused:
            dao.change_own_password(session, "target-pass-1", bad)
        assert len(bad) < 4 or bad not in str(refused.value)
        assert _no_change(conn, people["target"]) == before

    @pytest.mark.parametrize("bad", BAD_PASSWORDS)
    def test_reset_user_password(self, conn, dao, world, people, bad):
        before = _no_change(conn, people["target"])
        admin = dao.login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD)
        with pytest.raises(InvalidPasswordError):
            dao.reset_user_password(admin, people["target"], bad)
        assert _no_change(conn, people["target"]) == before

    def test_the_identity_rules_apply_to_the_account_concerned(self, conn, dao, world, people):
        a = world["a"]
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        with pytest.raises(PasswordPolicyError):  # an administrator may not hand over the TARGET's own address as the password
            dao.reset_user_password(admin, people["target"], "target@org.test")
        with pytest.raises(PasswordPolicyError):
            dao.reset_user_password(admin, people["target"], "target@org.test12")
        mine = dao.login("target@org.test", a, "target-pass-1")
        with pytest.raises(PasswordPolicyError):
            dao.change_own_password(mine, "target-pass-1", "target@org.test")
        org_name = _scalar(conn, "SELECT name FROM organisations WHERE org_id = %s", (a,))
        with pytest.raises(PasswordPolicyError):
            dao.change_own_password(mine, "target-pass-1", f"{org_name} 2026"[:60].ljust(14, "!"))
        with pytest.raises(PasswordPolicyError):
            dao.create_staff_user(admin, "someone.else@org.test", "someone.else@org.test")
        with pytest.raises(PasswordPolicyError):
            dao.create_user(a, "plain@org.test", "plain@org.test")

    @pytest.mark.parametrize("bad", BAD_PASSWORDS)
    def test_create_user(self, conn, world, bad):
        with pytest.raises(InvalidPasswordError):
            _fresh_dao(conn).create_user(world["a"], "created@org.test", bad)
        assert _scalar(conn, "SELECT count(*) FROM users WHERE email = 'created@org.test'") == 0
        _fresh_dao(conn).create_user(world["a"], "created@org.test", GOOD)

    @pytest.mark.parametrize("bad", BAD_PASSWORDS)
    def test_provision_organisation_and_the_cli_validator(self, conn, bad):
        from clinical import provision

        with pytest.raises(InvalidPasswordError):
            _fresh_dao(conn).provision_organisation("Policy Hospital", "first@policy.test", bad, "policy test")
        assert _scalar(conn, "SELECT count(*) FROM organisations WHERE name = 'Policy Hospital'") == 0
        with pytest.raises(provision.ProvisionError):
            provision.validate_password(bad, email="first@policy.test", org_name="Policy Hospital")
        with pytest.raises(InvalidPasswordError):  # the identity rules reach provisioning: the organisation name and the e-mail
            _fresh_dao(conn).provision_organisation("Policy Hospital", "first@policy.test", "Policy Hospital", "policy test")
        with pytest.raises(provision.ProvisionError):
            provision.validate_password("first@policy.test", email="first@policy.test", org_name="x")
        provision.validate_password(GOOD, email="first@policy.test", org_name="Policy Hospital")
        assert _fresh_dao(conn).provision_organisation("Policy Hospital", "first@policy.test", GOOD, "policy test")

    def test_the_provisioning_cli_accepts_a_long_passphrase_and_refuses_the_rest(self):
        from clinical import provision

        provision.validate_password(LONG_A)
        for bad in ("", "short", "x" * 1025, " leading space passphrase", "trailing space passphrase ", "password1234"):
            with pytest.raises(provision.ProvisionError) as refused:
                provision.validate_password(bad)
            assert bad.strip() == "" or bad not in str(refused.value)

    @pytest.mark.parametrize("bad", BAD_PASSWORDS)
    def test_patient_paths(self, conn, dao, world, people, bad):
        a = world["a"]
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        patient = dao.create_patient(admin, "Policy Patient", dt.date(1990, 1, 1), "F")
        with pytest.raises(InvalidPasswordError):
            dao.enrol_patient_login(admin, patient, "policy.patient@mail.test", bad)
        assert _scalar(conn, "SELECT count(*) FROM patient_logins WHERE email = 'policy.patient@mail.test'") == 0
        with pytest.raises(PasswordPolicyError):
            dao.enrol_patient_login(admin, patient, "policy.patient@mail.test", "policy.patient@mail.test")
        login_id = dao.enrol_patient_login(admin, patient, "policy.patient@mail.test", GOOD)
        before = _scalar(conn, "SELECT password_hash FROM patient_logins WHERE patient_login_id = %s", (login_id,))
        with pytest.raises(InvalidPasswordError):
            dao.reset_patient_password(admin, login_id, bad)
        with pytest.raises(PasswordPolicyError):
            dao.reset_patient_password(admin, login_id, "policy.patient@mail.test9")
        psession = dao.patient_login("policy.patient@mail.test", a, GOOD)
        with pytest.raises(InvalidPasswordError):
            dao.change_own_patient_password(psession, GOOD, bad)
        with pytest.raises(PasswordPolicyError):
            dao.change_own_patient_password(psession, GOOD, "policy.patient@mail.test")
        assert _scalar(conn, "SELECT password_hash FROM patient_logins WHERE patient_login_id = %s", (login_id,)) == before
        dao.change_own_patient_password(psession, GOOD, LONG_A)  # and a long passphrase is stored losslessly for a patient too
        assert dao.patient_login("policy.patient@mail.test", a, LONG_A).patient_login_id == login_id
        with pytest.raises(AuthenticationError):
            dao.patient_login("policy.patient@mail.test", a, LONG_B)

    def test_the_first_enrolment_new_password(self, conn, mdao, world, clock, admins, monkeypatch):
        import clinical.data_access as data_access_module

        monkeypatch.setattr(data_access_module, "_STAFF_MFA_MANDATORY", True)
        a = world["a"]
        import pyotp  # noqa: F401

        admin = mdao.login("priv@org.test", a, "password", code_at(admins["admin"][3], clock, 1))
        uid, email, password = _unenrolled(conn, mdao, a, "first-enrol@org.test", GOOD)
        conn.execute("UPDATE users SET password_reset_required = TRUE WHERE user_id = %s", (uid,))
        conn.commit()
        issued = _issue(mdao, admin, uid)
        begun = mdao.begin_second_factor_enrolment(email, a, password, issued.code)
        clock.advance(seconds=1)
        good_code = code_at(begun.secret, clock)
        for bad in ("a", "x" * 11, "password1234", "first-enrol@org.test"):
            with pytest.raises(AuthenticationError):  # the enrolment's one generic refusal; nothing changed
                mdao.complete_second_factor_enrolment(email, a, password, issued.code, begun.ticket, good_code, new_password=bad)
        assert _scalar(conn, "SELECT totp_secret IS NULL FROM users WHERE user_id = %s", (uid,)) is True
        assert "new_password_rejected" in _whole_audit_log_text(conn)
        session = mdao.complete_second_factor_enrolment(
            email, a, password, issued.code, begun.ticket, good_code, new_password=LONG_A
        )
        assert session.user_id == uid
        assert _scalar(conn, "SELECT password_hash FROM users WHERE user_id = %s", (uid,)).startswith("$gs256$")

    def test_a_pinned_off_policy_switches_the_rules_off_but_not_the_ceiling_or_the_long_storage(self, conn, world, monkeypatch):
        monkeypatch.setattr(password_policy, "PASSWORD_POLICY_ENFORCED", False)
        dao = _fresh_dao(conn)
        dao.create_user(world["a"], "pinned@org.test", "x")  # no minimum, no blocklist while the suite's pin is in place
        with pytest.raises(InvalidPasswordError):
            dao.create_user(world["a"], "pinned2@org.test", "x" * 1025)
        dao.create_user(world["a"], "pinned3@org.test", LONG_A)
        assert _scalar(conn, "SELECT password_hash FROM users WHERE email = 'pinned3@org.test'").startswith("$gs256$")


# ═══════════════════════════════════════════════════════════════════════════
# 4. THE HTTP SURFACE
# ═══════════════════════════════════════════════════════════════════════════


class TestHttpRules:
    def test_a_refused_password_is_a_400_with_the_fixed_rule_text_and_is_never_echoed(self, legacy_http, world, people):
        a = world["a"]
        _login(legacy_http, a, "target@org.test", "target-pass-1")
        expected = {
            "a": MESSAGE_TOO_SHORT,
            "x" * 11: MESSAGE_TOO_SHORT,
            "Password1234!": MESSAGE_COMMON,
            "z" * 20: MESSAGE_REPEATED,
            "target@org.test": MESSAGE_IDENTITY,
        }
        for bad, text in expected.items():
            r = legacy_http.post("/auth/password", json={"current_password": "target-pass-1", "new_password": bad})
            assert r.status_code == 400 and r.json() == {"detail": text}, (bad, r.text)
            assert len(bad) < 4 or bad not in r.json()["detail"]  # (the detail IS the fixed rule text; the password is never in it)
        _login(legacy_http, a, ADMIN_EMAIL, ADMIN_PASSWORD)
        for bad, text in {**expected, "orderer@org.test": MESSAGE_IDENTITY}.items():
            if bad == "target@org.test":
                continue  # (that is the identity of a different account than the one reset here)
            r = legacy_http.post(f"/admin/users/{people['orderer']}/password", json={"password": bad})
            assert r.status_code == 400 and r.json() == {"detail": text}, (bad, r.text)
            if "@" in bad:
                continue  # (an address is only refused for the account it belongs to; the create route is checked with the new address below)
            r = legacy_http.post("/admin/users", json={"email": "http-new@org.test", "password": bad})
            assert r.status_code == 400, (bad, r.text)
            assert len(bad) < 4 or bad not in r.json()["detail"]  # (the detail IS the fixed rule text; the password is never in it)
        same = legacy_http.post("/admin/users", json={"email": "http-same@org.test", "password": "http-same@org.test"})
        assert same.status_code == 400 and same.json() == {"detail": MESSAGE_IDENTITY}
        r = legacy_http.post("/admin/users", json={"email": "http-new@org.test", "password": LONG_A})
        assert r.status_code == 201, r.text


# ═══════════════════════════════════════════════════════════════════════════
# 5. ENFORCED PASSWORD RESET BEFORE NORMAL ACCESS
# ═══════════════════════════════════════════════════════════════════════════

STAFF_COOKIE = "clinical_session"
PATIENT_COOKIE = "clinical_patient_session"
ALLOWED_WHILE_RESET_IS_REQUIRED = {("POST", "/auth/password"), ("POST", "/auth/logout"), ("POST", "/portal/password"), ("POST", "/portal/logout")}
GATE_BODY = {"detail": "password_change_required"}


LOGOUTS = {("POST", "/auth/logout"), ("POST", "/portal/logout")}


def _logout_last(operations):
    """The census calls every operation with ONE session; logout ends it, so logout is left out of the sweep (it is proved on its own,
    `test_a_flagged_session_can_log_out` and the portal twin) and the sweep asserts it is among the operations the app mounts."""
    operations = set(operations)
    assert operations & LOGOUTS, "the census does not see a logout route"
    return sorted(operations - LOGOUTS)


def _authenticated_operations(client, cookie_name):
    from clinical.app import app

    document = app.openapi()
    for path, operations in document["paths"].items():
        for method, operation in operations.items():
            if method.upper() not in {"GET", "POST", "PATCH", "PUT", "DELETE"}:
                continue
            if any(p.get("in") == "cookie" and p.get("name") == cookie_name for p in operation.get("parameters", [])):
                yield method.upper(), path


def _fill(path):
    return re.sub(r"\{[^}:]+(?::[^}]+)?\}", str(uuid.uuid4()), path)


class TestEnforcedPasswordReset:
    def test_the_gate_is_in_the_dependencies_not_in_the_routes(self):
        """Structural: the two dependencies carry the check; the allowed routes use the `..._password_change_allowed` variants; no route
        handler mentions the flag; and the allowed set is exactly the four routes."""
        import ast

        endpoints = (ROOT / "clinical" / "endpoints.py").read_text(encoding="utf-8")
        portal = (ROOT / "clinical" / "portal_endpoints.py").read_text(encoding="utf-8")
        assert "dao.password_change_required(session)" in endpoints and "dao.patient_password_change_required(patient_session)" in portal
        users_of_exempt = {}
        for path in sorted((ROOT / "clinical").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.args.args is not None:
                    text = ast.unparse(node)
                    for name in ("_get_session_password_change_allowed", "_get_patient_session_password_change_allowed"):
                        if f"Depends({name})" in ast.unparse(node.args) or f"Depends({name})" in text.split("\n")[0]:
                            users_of_exempt.setdefault(name, set()).add(node.name)
        assert users_of_exempt["_get_session_password_change_allowed"] == {"change_own_password", "staff_logout", "_rate_limit_staff_password_change", "_get_session"}
        assert users_of_exempt["_get_patient_session_password_change_allowed"] == {
            "change_own_portal_password", "patient_logout", "_rate_limit_patient_password_change", "_get_patient_session"
        }

    def test_every_other_route_refuses_a_session_that_must_change_its_password_legacy_mode(self, conn, dao, legacy_http, world, people):
        a = world["a"]
        _login(legacy_http, a, "target@org.test", "target-pass-1")
        conn.execute("UPDATE users SET password_reset_required = TRUE WHERE user_id = %s", (people["target"],))
        conn.commit()
        operations = _logout_last(set(_authenticated_operations(legacy_http, STAFF_COOKIE)))
        assert len(operations) > 60, f"the census saw only {len(operations)} staff operations"
        routers_seen = {path.split("/")[1] for _, path in operations}
        assert {"exceptions", "auth", "admin", "lab", "clinic", "review"} <= routers_seen, routers_seen
        refused, reachable = 0, []
        for method, path in operations:
            r = legacy_http.request(method, _fill(path), json={} if method != "GET" else None)
            if (method, path) in ALLOWED_WHILE_RESET_IS_REQUIRED:
                reachable.append((method, path, r.status_code))
                assert not (r.content and r.json() == GATE_BODY), (method, path)
                continue
            assert r.status_code == 403 and r.json() == GATE_BODY, (method, path, r.status_code, r.text[:120])
            refused += 1
        assert refused == len(operations) - 1
        assert {(m, p) for m, p, _ in reachable} == {("POST", "/auth/password")}
        # the refusal never says why beyond the one phrase, and it writes no audit row of its own
        assert "password" not in legacy_http.get("/auth/me").text.replace("password_change_required", "")

    def test_the_forced_change_then_normal_access_and_the_gate_leaves_everyone_else_alone(self, conn, dao, legacy_http, world, people):
        a = world["a"]
        # an Administrator hands target a new password: the flag is set, target's sessions are ended
        _login(legacy_http, a, ADMIN_EMAIL, ADMIN_PASSWORD)
        assert legacy_http.post(f"/admin/users/{people['target']}/password", json={"password": GOOD2}).status_code == 204
        assert legacy_http.get("/auth/me").status_code == 200  # the Administrator is not flagged: normal access
        legacy_http.cookies.clear()
        _login(legacy_http, a, "target@org.test", GOOD2)
        r = legacy_http.get("/auth/me")
        assert r.status_code == 403 and r.json() == GATE_BODY
        assert legacy_http.get("/auth/me/signing-identity").json() == GATE_BODY
        # a wrong new password is refused 400 and the gate stays; the change route needs the current password as ever
        bad = legacy_http.post("/auth/password", json={"current_password": GOOD2, "new_password": "short"})
        assert bad.status_code == 400
        assert legacy_http.post("/auth/password", json={"current_password": "nope-nope-nope", "new_password": GOOD}).status_code == 401
        assert legacy_http.get("/auth/me").status_code == 403
        done = legacy_http.post("/auth/password", json={"current_password": GOOD2, "new_password": GOOD})
        assert done.status_code == 204
        assert _scalar(conn, "SELECT password_reset_required FROM users WHERE user_id = %s", (people["target"],)) is False
        _login(legacy_http, a, "target@org.test", GOOD)
        assert legacy_http.get("/auth/me").status_code == 200  # normal access after the change

    def test_a_flagged_session_can_log_out(self, conn, legacy_http, world, people):
        a = world["a"]
        _login(legacy_http, a, "orderer@org.test", "orderer-pass-1")
        conn.execute("UPDATE users SET password_reset_required = TRUE WHERE user_id = %s", (people["orderer"],))
        conn.commit()
        assert legacy_http.get("/auth/me").status_code == 403
        assert legacy_http.post("/auth/logout").status_code == 204
        assert legacy_http.get("/auth/me").status_code == 401

    def test_an_unauthenticated_caller_still_gets_the_generic_401_not_the_gate(self, legacy_http):
        for method, path in (("GET", "/auth/me"), ("POST", "/auth/password")):
            r = legacy_http.request(method, path, json={} if method == "POST" else None)
            assert r.status_code == 401 and r.json() != GATE_BODY

    def test_the_patient_portal_gate_legacy_mode(self, conn, dao, legacy_http, world, people):
        a = world["a"]
        admin = dao.login(ADMIN_EMAIL, a, ADMIN_PASSWORD)
        patient = dao.create_patient(admin, "Gate Patient", dt.date(1991, 2, 2), "F")
        login_id = dao.enrol_patient_login(admin, patient, "gate.patient@mail.test", GOOD)
        dao.reset_patient_password(admin, login_id, GOOD2)
        r = legacy_http.post("/portal/login", json={"email": "gate.patient@mail.test", "org_id": str(a), "password": GOOD2})
        assert r.status_code == 204, r.text
        operations = _logout_last(set(_authenticated_operations(legacy_http, PATIENT_COOKIE)))
        assert len(operations) >= 6, operations
        for method, path in operations:
            resp = legacy_http.request(method, _fill(path), json={} if method != "GET" else None)
            if (method, path) in ALLOWED_WHILE_RESET_IS_REQUIRED:
                assert not (resp.content and resp.json() == GATE_BODY), (method, path)
                continue
            assert resp.status_code == 403 and resp.json() == GATE_BODY, (method, path, resp.status_code)
        assert legacy_http.get("/portal/me").json() == GATE_BODY
        assert legacy_http.post("/portal/password", json={"current_password": GOOD2, "new_password": "short"}).status_code == 400
        assert legacy_http.post("/portal/password", json={"current_password": GOOD2, "new_password": GOOD}).status_code == 204
        r = legacy_http.post("/portal/login", json={"email": "gate.patient@mail.test", "org_id": str(a), "password": GOOD})
        assert r.status_code == 204
        assert legacy_http.get("/portal/me").status_code == 200  # normal access after the change
        legacy_http.cookies.clear()
        # a flagged patient can also log out
        dao.reset_patient_password(admin, login_id, GOOD2)
        legacy_http.post("/portal/login", json={"email": "gate.patient@mail.test", "org_id": str(a), "password": GOOD2})
        assert legacy_http.post("/portal/logout").status_code == 204


@pytest.mark.bound_tenancy
class TestEnforcedPasswordResetBoundMode:
    """The production default: the request role (`clinical_web`) reads the flag and nothing else about the credential; the change is made
    by the authenticator (`clinical_auth`). Real role logins, real tokens."""

    def test_staff_gate_with_the_real_roles(self, conn, http, world, sessions_a):
        r = http.post("/auth/login", json={"email": EMAIL_A, "org_id": str(world["a"]), "password": PASSWORD})
        assert r.status_code == 204, r.text
        assert http.get("/auth/me").status_code == 200
        conn.execute("UPDATE users SET password_reset_required = TRUE WHERE email = %s AND org_id = %s", (EMAIL_A, world["a"]))
        conn.commit()
        operations = _logout_last(set(_authenticated_operations(http, STAFF_COOKIE)))
        assert len(operations) > 60
        for method, path in operations:
            resp = http.request(method, _fill(path), json={} if method != "GET" else None)
            if (method, path) in ALLOWED_WHILE_RESET_IS_REQUIRED:
                assert not (resp.content and resp.json() == GATE_BODY), (method, path)
                continue
            assert resp.status_code == 403 and resp.json() == GATE_BODY, (method, path, resp.status_code, resp.text[:100])
        done = http.post("/auth/password", json={"current_password": PASSWORD, "new_password": GOOD})
        assert done.status_code == 204, done.text
        assert conn.execute("SELECT password_reset_required FROM users WHERE email = %s AND org_id = %s", (EMAIL_A, world["a"])).fetchone()[0] is False
        http.cookies.clear()
        assert http.post("/auth/login", json={"email": EMAIL_A, "org_id": str(world["a"]), "password": GOOD}).status_code == 204
        assert http.get("/auth/me").status_code == 200

    def test_the_request_role_can_read_the_flag_and_not_the_credential(self, conn, world, sessions_a, make_dao):
        web, web_conn = make_dao("web")
        conn.execute("UPDATE users SET password_reset_required = TRUE WHERE email = %s AND org_id = %s", (EMAIL_A, world["a"]))
        conn.commit()
        session = web.session_valid(sessions_a["a"].token)
        assert web.password_change_required(session) is True
        conn.execute("UPDATE users SET password_reset_required = FALSE WHERE email = %s AND org_id = %s", (EMAIL_A, world["a"]))
        conn.commit()
        assert web.password_change_required(session) is False
        with pytest.raises(Exception) as denied:
            web_conn.execute("SELECT password_hash FROM users LIMIT 1")
        assert getattr(denied.value, "sqlstate", "") == "42501"
        web_conn.rollback()

    def test_the_portal_gate_with_the_real_roles(self, conn, http, world, sessions_a, patient_login_a):
        a = world["a"]
        r = http.post("/portal/login", json={"email": "portal@org.test", "org_id": str(a), "password": "a-portal-password-1"})
        assert r.status_code == 204, r.text
        # QA round 4: the Administrator chose this password at enrolment, so the gate is already on (AUTH-14);
        # before the fix the patient got straight in with the hand-over password.
        assert http.get("/portal/me").status_code == 403
        flag = conn.execute(
            "SELECT password_reset_required FROM patient_logins WHERE patient_login_id = %s", (patient_login_a["login_id"],)
        ).fetchone()[0]
        assert flag is True, "a newly enrolled patient must replace the Administrator's password first"
        for method, path in _logout_last(set(_authenticated_operations(http, PATIENT_COOKIE))):
            resp = http.request(method, _fill(path), json={} if method != "GET" else None)
            if (method, path) in ALLOWED_WHILE_RESET_IS_REQUIRED:
                assert not (resp.content and resp.json() == GATE_BODY), (method, path)
                continue
            assert resp.status_code == 403 and resp.json() == GATE_BODY, (method, path, resp.status_code)
        assert http.post("/portal/password", json={"current_password": "a-portal-password-1", "new_password": GOOD}).status_code == 204
        http.cookies.clear()
        assert http.post("/portal/login", json={"email": "portal@org.test", "org_id": str(a), "password": GOOD}).status_code == 204
        assert http.get("/portal/me").status_code == 200

    def test_the_policy_applies_through_the_bound_roles(self, conn, http, world, sessions_a, make_dao):
        web, _ = make_dao("web")
        admin = web.session_valid(sessions_a["a"].token)
        for bad in ("short", "password1234", "z" * 20):
            with pytest.raises(InvalidPasswordError):
                web.create_staff_user(admin, "bound-new@org.test", bad)
        assert web.create_staff_user(admin, "bound-new@org.test", GOOD)
        with pytest.raises(PasswordPolicyError):  # the organisation name is read through the request role's own grant
            web.create_staff_user(admin, "bound-new2@org.test", conn.execute("SELECT name FROM organisations WHERE org_id = %s", (world["a"],)).fetchone()[0].ljust(13, "!"))


# ═══════════════════════════════════════════════════════════════════════════
# 6. NO ARBITRARY EXPIRY
# ═══════════════════════════════════════════════════════════════════════════


class TestNoExpiry:
    def test_a_ten_year_old_password_still_logs_in_and_a_session_still_works(self, conn, dao, world, people):
        a = world["a"]
        conn.execute("UPDATE users SET password_changed_at = now() - interval '3650 days' WHERE user_id = %s", (people["orderer"],))
        conn.commit()
        session = dao.login("orderer@org.test", a, "orderer-pass-1")
        assert dao.session_valid(session.session_id).user_id == people["orderer"]
        assert dao.password_change_required(session) is False

    def test_nothing_in_the_code_reads_password_changed_at_to_age_a_credential(self):
        """Structural: every mention of the column is a write (INSERT / UPDATE SET), a plain column in a SELECT list, a field of the
        user record, or this policy's own comments. None is compared, subtracted, used in a WHERE/HAVING/ORDER clause or added to an
        interval, anywhere in the service code."""
        comparators = re.compile(r"password_changed_at\s*(<|>|<=|>=|=\s*now|\+|-|::|\)\s*(<|>))|interval[^\n]{0,80}password_changed_at|(WHERE|AND|OR|HAVING|ORDER BY)[^\n]{0,60}password_changed_at")
        offenders = []
        for path in sorted((ROOT / "clinical").glob("*.py")) + sorted((ROOT / "geper").rglob("*.py")):
            if "/tests/" in str(path):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if "password_changed_at" in line and comparators.search(line) and "UPDATE users SET" not in line and "UPDATE patient_logins SET" not in line:
                    offenders.append((path.name, number, line.strip()[:100]))
        assert offenders == [], offenders
        for sql in (ROOT / "clinical").glob("schema.sql"):
            text = sql.read_text(encoding="utf-8")
            assert not re.search(r"password_changed_at\s*[<>]|interval[^\n]{0,60}password_changed_at", text)

    def test_the_twin_the_comparator_would_catch_an_expiry(self):
        comparators = re.compile(r"password_changed_at\s*(<|>|<=|>=|=\s*now|\+|-|::|\)\s*(<|>))|interval[^\n]{0,80}password_changed_at|(WHERE|AND|OR|HAVING|ORDER BY)[^\n]{0,60}password_changed_at")
        assert comparators.search("WHERE password_changed_at < now() - interval '90 days'")
        assert comparators.search("AND now() - password_changed_at > interval '30 days'")


# ═══════════════════════════════════════════════════════════════════════════
# 7. THE SWITCH: PRODUCTION DEFAULT ON, NO ENVIRONMENT VARIABLE, PINS ONLY IN THE CONFTESTS
# ═══════════════════════════════════════════════════════════════════════════


class TestThereIsNoSwitch:
    def test_the_production_default_is_on_in_a_clean_interpreter(self):
        """A fresh process (no conftest, no pin) imports the module and reads the shipped value."""
        env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}
        out = subprocess.run(
            [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); import clinical.password_policy as p; print(p.PASSWORD_POLICY_ENFORCED)"],
            capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=60,
        )
        assert out.stdout.strip() == "True", out.stdout + out.stderr
        source = (ROOT / "clinical" / "password_policy.py").read_text(encoding="utf-8")
        assert re.search(r"^PASSWORD_POLICY_ENFORCED = True$", source, re.M)

    def test_no_environment_variable_or_setting_reads_it(self):
        offenders = []
        for path in sorted((ROOT / "clinical").glob("*.py")) + sorted((ROOT / "geper").rglob("*.py")):
            if "/tests/" in str(path):
                continue
            text = path.read_text(encoding="utf-8")
            for number, line in enumerate(text.splitlines(), start=1):
                if "PASSWORD_POLICY_ENFORCED" in line:
                    if "os.environ" in line or "getenv" in line or "environ.get" in line:
                        offenders.append((path.name, number))
        assert offenders == [], offenders
        source = (ROOT / "clinical" / "password_policy.py").read_text(encoding="utf-8")
        assert "os.environ" not in source and "getenv" not in source and "import os" not in source
        for deployment_file in ("docker-compose.clinical.yml", ".env.clinical.example", ".env.example", "clinical/Dockerfile", "clinical/docker-entrypoint.sh"):
            path = ROOT / deployment_file
            if path.exists():
                assert "PASSWORD_POLICY" not in path.read_text(encoding="utf-8"), deployment_file

    def test_the_suite_pins_live_only_in_the_two_conftests(self):
        places = []
        for path in sorted(ROOT.glob("*/tests/*.py")) + sorted(ROOT.glob("*/api/tests/*.py")):
            text = path.read_text(encoding="utf-8")
            if re.search(r"""pin\.setattr\([^)]*"PASSWORD_POLICY_ENFORCED""", text):
                places.append(str(path.relative_to(ROOT)))
        assert places == ["clinical/tests/conftest.py", "geper/api/tests/conftest.py"], places

    def test_the_pins_use_their_own_monkeypatch_so_undo_cannot_drop_them(self):
        for name in ("clinical/tests/conftest.py", "geper/api/tests/conftest.py"):
            text = (ROOT / name).read_text(encoding="utf-8")
            assert "pin = pytest.MonkeyPatch()" in text and '"PASSWORD_POLICY_ENFORCED"' in text, name


# ═══════════════════════════════════════════════════════════════════════════
# 8. THE BLOCKLIST SHIPS WITH THE SERVICE
# ═══════════════════════════════════════════════════════════════════════════


class TestTheBlocklistShipsInTheImages:
    def test_both_images_carry_the_blocklist_so_the_service_does_not_fail_closed_in_production(self):
        slim = (ROOT / "clinical" / "Dockerfile.slim").read_text(encoding="utf-8")
        ignore = (ROOT / "clinical" / "Dockerfile.slim.dockerignore").read_text(encoding="utf-8")
        full = (ROOT / "clinical" / "Dockerfile").read_text(encoding="utf-8")
        assert "COPY clinical/blocked_credentials.txt /app/clinical/blocked_credentials.txt" in slim  # the slim image copies explicit files
        assert "!clinical/blocked_credentials.txt" in ignore  # and its build context is an allow-list
        assert "COPY clinical /app/clinical" in full  # the full image copies the whole package
        root_ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
        assert not re.search(r"^\*\.txt\s*$|^clinical/common_passwords", root_ignore, re.M)
        assert (ROOT / "clinical" / "blocked_credentials.txt").stat().st_size > 500_000
