"""
OPERATOR AUTHENTICATION of the platform plane, over HTTP against the real platform app and a real scratch PostgreSQL (WP2; design 2a).

What is proved here: login = password AND second factor (mandatory, not switchable); the cookie; logout; single-use codes; backup codes; lock-out;
the in-process throttle; ONE refusal for every failure with the SAME bcrypt work whether the operator exists or not; the activation flow (code +
chosen password + first authenticator code; nothing stored until the last step); change of password; session bounds; disabled operator mid-session;
CSRF/Origin; and that no request body can name an actor.
"""

from __future__ import annotations

import datetime as dt
import statistics
import time
import uuid

import pytest

from clinical.auth_endpoints import _InProcessLoginThrottle
from clinical.data_access import BcryptHasher
from clinical.tests.platform_support import COOKIE, PlatformStack, audit_for, last_log_id, strong_password

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="module")
def cast(stack):
    a1 = stack.admin("custodian-one")
    a2 = stack.admin("custodian-two")
    return a1, a2


def fresh_operator(stack, cast, name="op"):
    a1, a2 = cast
    return stack.operator(a1, a2, name, role="support_admin")  # its acts set up hospitals: a support admin's (0054)


GENERIC = {"detail": "Authentication failed."}


def login_body(op, **override):
    body = {"email": op.email, "password": op.password, "totp_code": op.code()}
    body.update(override)
    return body


class TestLogin:
    def test_password_and_authenticator_open_a_session_and_the_cookie_is_the_only_credential(self, stack, cast):
        op = fresh_operator(stack, cast)
        client = stack.new_client()
        r = client.post("/platform/auth/login", json=login_body(op))
        assert r.status_code == 204 and r.content == b""
        assert client.get("/platform/auth/me").json()["email"] == op.email
        # the credential is the COOKIE only: the same token as a bearer header or a query parameter is nothing
        token = client.cookies.get(COOKIE)
        assert token
        bare = stack.new_client()
        assert bare.get("/platform/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
        assert bare.get("/platform/auth/me", params={"token": token, "platform_session": token}).status_code == 401
        assert (
            bare.get("/platform/auth/me", cookies={"platform_session": token}).status_code == 401
        )  # no `__Host-` prefix: another name

    def test_no_second_factor_means_no_session_and_the_field_is_required(self, stack, cast):
        op = fresh_operator(stack, cast)
        client = stack.new_client()
        body = {"email": op.email, "password": op.password}
        assert (
            client.post("/platform/auth/login", json=body).status_code == 422
        )  # the field is required: there is no password-only path
        for code in ("000000", "123456", "x"):
            assert client.post("/platform/auth/login", json={**body, "totp_code": code}).status_code == 401
        assert COOKIE not in client.cookies

    def test_an_authenticator_code_is_single_use(self, stack, cast):
        op = fresh_operator(stack, cast)
        code = op.code()
        first = stack.new_client().post(
            "/platform/auth/login", json={"email": op.email, "password": op.password, "totp_code": code}
        )
        assert first.status_code == 204
        replay = stack.new_client().post(
            "/platform/auth/login", json={"email": op.email, "password": op.password, "totp_code": code}
        )
        assert replay.status_code == 401 and replay.json() == GENERIC

    def test_a_backup_code_works_once(self, stack, cast):
        op = fresh_operator(stack, cast)
        backup = op.backup_codes[0]
        ok = stack.new_client().post(
            "/platform/auth/login", json={"email": op.email, "password": op.password, "totp_code": backup}
        )
        assert ok.status_code == 204
        again = stack.new_client().post(
            "/platform/auth/login", json={"email": op.email, "password": op.password, "totp_code": backup}
        )
        assert again.status_code == 401
        used = stack.su.execute(
            "SELECT count(*) FROM platform_operator_backup_codes WHERE operator_id = %s AND used_at IS NOT NULL",
            (op.operator_id,),
        ).fetchone()[0]
        assert used == 1

    def test_credentials_are_stored_only_as_hashes_and_ciphertext(self, stack, cast):
        op = fresh_operator(stack, cast)
        row = stack.su.execute(
            "SELECT password_hash, totp_secret FROM platform_operators WHERE operator_id = %s", (op.operator_id,)
        ).fetchone()
        assert row[0].startswith("$2") and op.password not in row[0]
        assert op.secret not in row[1] and row[1].startswith("gAAAA")  # a Fernet token, not the base32 secret
        hashes = [
            r[0]
            for r in stack.su.execute(
                "SELECT code_hash FROM platform_operator_backup_codes WHERE operator_id = %s", (op.operator_id,)
            )
        ]
        assert len(hashes) == 8 and all(h.startswith("$2") for h in hashes)
        assert not set(op.backup_codes) & set(hashes)

    def test_logout_ends_the_session_and_clears_the_cookie_on_the_same_path(self, stack, cast):
        op = fresh_operator(stack, cast)
        token = op.client.cookies.get(COOKIE)
        r = op.client.post("/platform/auth/logout")
        assert r.status_code == 204
        cleared = r.headers["set-cookie"].lower()
        assert (
            cleared.startswith(f"{COOKIE.lower()}=")
            and "path=/" in cleared
            and "secure" in cleared
            and "max-age=0" in cleared
        )
        stale = stack.new_client()
        stale.cookies.set(COOKIE, token)
        assert (
            stale.get("/platform/auth/me").status_code == 401
        )  # the server-side row is ended, not just the browser's copy
        assert (
            stack.su.execute(
                "SELECT count(*) FROM platform_sessions WHERE operator_id = %s AND terminated_at IS NULL",
                (op.operator_id,),
            ).fetchone()[0]
            == 0
        )


class TestOneRefusal:
    def test_every_failure_is_the_same_401_body(self, stack, cast):
        a1, a2 = cast
        ok = fresh_operator(stack, cast, "uniform-ok")
        locked = fresh_operator(stack, cast, "uniform-locked")
        stack.su.execute(
            "UPDATE platform_operators SET locked_until = now() + interval '1 hour' WHERE operator_id = %s",
            (locked.operator_id,),
        )
        disabled = fresh_operator(stack, cast, "uniform-disabled")
        r = a1.client.post(
            f"/platform/operators/{disabled.operator_id}/disabled",
            json=a1.step(disabled=True, reason="left the company"),
        )
        assert r.status_code == 200, r.text
        attempts = {
            "unknown operator": {"email": "nobody@platform.test", "password": strong_password(), "totp_code": "123456"},
            "wrong password": {"email": ok.email, "password": "wrong-password-xx", "totp_code": ok.code()},
            "wrong second factor": {"email": ok.email, "password": ok.password, "totp_code": "000000"},
            "locked": login_body(locked),
            "disabled": login_body(disabled),
        }
        seen = set()
        for name, body in attempts.items():
            response = stack.new_client().post("/platform/auth/login", json=body)
            assert response.status_code == 401, name
            assert COOKIE not in response.headers.get("set-cookie", "")
            seen.add((response.status_code, response.content))
        assert seen == {(401, b'{"detail":"Authentication failed."}')}

    def test_an_unknown_operator_and_a_wrong_password_are_the_one_answer_and_the_application_verifies_no_bcrypt_itself(
        self, stack, cast, monkeypatch
    ):
        """ONB-41 (migration 0025): the bcrypt comparison of an operator credential is the DATABASE's, one operation on every path
        (`platform_cred_password_check`). The application's hasher is no longer asked to verify anything at login; the equal cost of the two
        refusals is measured by the timing test below."""
        op = fresh_operator(stack, cast, "count")

        class Counting(BcryptHasher):
            verifies = 0

            def verify(self, plaintext, hashed):
                Counting.verifies += 1
                return super().verify(plaintext, hashed)

        monkeypatch.setattr(stack, "new_access", lambda conn: _access_with(stack, conn, Counting(rounds=4)))
        monkeypatch.setattr(stack.endpoints, "_new_access", stack.new_access)
        seen = set()
        for body in (
            {"email": "ghost@platform.test", "password": "whatever-123456", "totp_code": "123456"},
            {"email": op.email, "password": "whatever-123456", "totp_code": "123456"},
        ):
            response = stack.new_client().post("/platform/auth/login", json=body)
            assert response.status_code == 401
            seen.add(response.content)
        assert len(seen) == 1 and Counting.verifies == 0, (seen, Counting.verifies)
        # the audit rows differ (the log learns the reason), the answer does not
        reasons = [r[8]["reason"] for r in audit_for(stack.su, "platform_login_failed")[-2:]]
        assert reasons == ["invalid_credentials", "invalid_credentials"]

    def test_the_response_time_does_not_separate_an_unknown_operator_from_a_wrong_password(
        self, stack, cast, monkeypatch
    ):
        """Bounded timing, measured at a bcrypt cost (10) high enough that the work factor dominates the round trip. The deterministic proof is the
        verification count above; this guards the wall clock: the two medians must be within a factor of three either way, tolerant of a loaded machine (a skipped bcrypt is ~50x apart)."""
        hasher = BcryptHasher(rounds=10)
        monkeypatch.setattr(stack, "new_access", lambda conn: _access_with(stack, conn, hasher))
        monkeypatch.setattr(stack.endpoints, "_new_access", stack.new_access)
        op = fresh_operator(stack, cast, "timing")
        # store a hash of the SAME cost as the dummy: change the password once under the cost-10 hasher
        new = strong_password()
        r = op.client.post("/platform/auth/password", json={"current_password": op.password, "new_password": new})
        assert r.status_code == 200, r.text
        op.password = new
        samples = {"unknown": [], "wrong": []}
        for i in range(7):
            for name, email in (("unknown", f"ghost{i}@platform.test"), ("wrong", op.email)):
                t = time.perf_counter()
                response = stack.new_client().post(
                    "/platform/auth/login",
                    json={"email": email, "password": "not-the-password-1", "totp_code": "123456"},
                )
                samples[name].append(time.perf_counter() - t)
                assert response.status_code == 401
            # keep the wrong-password operator below the lock-out: reset the counter
            stack.su.execute(
                "UPDATE platform_operators SET failed_login_attempts = 0, locked_until = NULL WHERE operator_id = %s",
                (op.operator_id,),
            )
        unknown, wrong = statistics.median(samples["unknown"]), statistics.median(samples["wrong"])
        assert unknown > 0.02 and wrong > 0.02, (unknown, wrong)  # the bcrypt work really ran in both
        assert 0.33 < unknown / wrong < 3.0, (unknown, wrong)


def _access_with(stack, connection, hasher):
    from clinical.platform_access import PlatformAccess

    return PlatformAccess(connection, hasher=hasher, cipher=stack.cipher(), clock=stack.clock)


class TestLockoutAndThrottle:
    def test_five_wrong_passwords_lock_the_operator_and_the_right_ones_are_refused_while_locked(self, stack, cast):
        op = fresh_operator(stack, cast, "lock")
        since = last_log_id(stack.su)
        client = stack.new_client()
        for _ in range(5):
            assert (
                client.post(
                    "/platform/auth/login",
                    json={"email": op.email, "password": "wrong-password-xx", "totp_code": "123456"},
                ).status_code
                == 401
            )
        row = stack.su.execute(
            "SELECT failed_login_attempts, locked_until FROM platform_operators WHERE operator_id = %s",
            (op.operator_id,),
        ).fetchone()
        assert row[0] == 5 and row[1] is not None
        assert client.post("/platform/auth/login", json=login_body(op)).status_code == 401  # right credentials, locked
        reasons = [r[8]["reason"] for r in audit_for(stack.su, "platform_login_failed", since)]
        assert reasons.count("invalid_credentials") == 5 and reasons[-1] == "locked"
        # the lock ends (simulated by the DBA clearing it): the same credentials now work and the counter resets
        stack.su.execute("UPDATE platform_operators SET locked_until = NULL WHERE operator_id = %s", (op.operator_id,))
        assert client.post("/platform/auth/login", json=login_body(op)).status_code == 204
        assert (
            stack.su.execute(
                "SELECT failed_login_attempts FROM platform_operators WHERE operator_id = %s", (op.operator_id,)
            ).fetchone()[0]
            == 0
        )

    def test_a_wrong_second_factor_counts_like_a_wrong_password(self, stack, cast):
        op = fresh_operator(stack, cast, "lock2")
        client = stack.new_client()
        for _ in range(5):
            assert (
                client.post(
                    "/platform/auth/login", json={"email": op.email, "password": op.password, "totp_code": "000000"}
                ).status_code
                == 401
            )
        assert client.post("/platform/auth/login", json=login_body(op)).status_code == 401

    def test_the_throttle_refuses_before_any_connection_is_opened(self, stack, cast, monkeypatch):
        monkeypatch.setattr(stack.endpoints, "_LOGIN_THROTTLE", _InProcessLoginThrottle(3, 60, 8))
        opened = []
        real = stack.new_access
        monkeypatch.setattr(stack.endpoints, "_new_access", lambda conn: (opened.append(1), real(conn))[1])
        client = stack.new_client()
        statuses = [
            client.post(
                "/platform/auth/login",
                json={"email": "nobody@platform.test", "password": "x" * 12, "totp_code": "123456"},
            ).status_code
            for _ in range(5)
        ]
        assert statuses == [401, 401, 401, 429, 429]
        assert len(opened) == 3  # the two refused requests opened no connection and spent no bcrypt
        refused = client.post(
            "/platform/auth/login", json={"email": "nobody@platform.test", "password": "x" * 12, "totp_code": "123456"}
        )
        assert int(refused.headers["retry-after"]) >= 1


class TestSessionBounds:
    def test_an_idle_session_dies_after_fifteen_minutes(self, stack, cast):
        op = fresh_operator(stack, cast, "idle")
        assert op.client.get("/platform/auth/me").status_code == 200
        stack.su.execute(
            "UPDATE platform_sessions SET last_activity_at = now() - interval '16 minutes' WHERE operator_id = %s",
            (op.operator_id,),
        )
        assert op.client.get("/platform/auth/me").status_code == 401

    def test_an_activity_inside_the_window_extends_it(self, stack, cast):
        op = fresh_operator(stack, cast, "active")
        stack.su.execute(
            "UPDATE platform_sessions SET last_activity_at = now() - interval '14 minutes' WHERE operator_id = %s",
            (op.operator_id,),
        )
        assert op.client.get("/platform/auth/me").status_code == 200
        stack.su.execute(
            "UPDATE platform_sessions SET last_activity_at = last_activity_at - interval '14 minutes' WHERE operator_id = %s",
            (op.operator_id,),
        )
        assert op.client.get("/platform/auth/me").status_code == 200  # touched 14 minutes ago, not 28

    def test_the_absolute_lifetime_is_eight_hours(self, stack, cast):
        op = fresh_operator(stack, cast, "abs")
        row = stack.su.execute(
            "SELECT expires_at - created_at, idle_timeout_minutes FROM platform_sessions WHERE operator_id = %s ORDER BY created_at DESC LIMIT 1",
            (op.operator_id,),
        ).fetchone()
        assert row[0] == dt.timedelta(hours=8) and row[1] == 15
        stack.su.execute(
            "UPDATE platform_sessions SET created_at = now() - interval '9 hours', expires_at = now() - interval '1 hour' WHERE operator_id = %s",
            (op.operator_id,),
        )
        assert op.client.get("/platform/auth/me").status_code == 401

    def test_a_disabled_operator_is_refused_on_the_next_request_and_cannot_log_in(self, stack, cast):
        a1, _ = cast
        op = fresh_operator(stack, cast, "gone")
        assert op.client.get("/platform/auth/me").status_code == 200
        r = a1.client.post(
            f"/platform/operators/{op.operator_id}/disabled",
            json=a1.step(disabled=True, reason="no longer with the company"),
        )
        assert r.status_code == 200 and r.json()["sessions_terminated"] >= 1
        assert op.client.get("/platform/auth/me").status_code == 401
        assert stack.new_client().post("/platform/auth/login", json=login_body(op)).status_code == 401
        # even a session that somehow survived is refused while the operator is disabled (the database binds only an ACTIVE operator)
        stack.su.execute(
            "UPDATE platform_sessions SET terminated_at = NULL, terminated_by = NULL WHERE operator_id = %s",
            (op.operator_id,),
        )
        assert op.client.get("/platform/auth/me").status_code == 401


class TestActivation:
    def proposed(self, stack, cast, approve=True):
        a1, a2 = cast
        email = f"new-{uuid.uuid4().hex[:8]}@platform.test"
        r = a1.client.post("/platform/operators", json=a1.step(email=email, display_name="New Person", role="support_agent"))
        assert r.status_code == 201, r.text
        operator_id = r.json()["operator_id"]
        if approve:
            assert a2.client.post(f"/platform/operators/{operator_id}/approval", json=a2.step()).status_code == 204
        return email, operator_id

    def test_a_proposed_operator_cannot_activate_before_approval_and_the_proposer_is_never_given_a_code(
        self, stack, cast
    ):
        a1, a2 = cast
        email, operator_id = self.proposed(stack, cast, approve=False)
        # no code was returned to anyone: the stored one is an unissued placeholder that cannot verify
        assert (
            stack.su.execute(
                "SELECT activation_code_hash FROM platform_operators WHERE operator_id = %s", (operator_id,)
            )
            .fetchone()[0]
            .startswith("unissued$")
        )
        guess = stack.new_client().post(
            "/platform/auth/activate/begin",
            json={"email": email, "activation_code": "unissued$", "password": strong_password()},
        )
        assert guess.status_code == 401 and guess.json() == GENERIC
        # the proposer cannot approve their own proposal, a different admin can; a code exists only after approval and is returned once
        r = a1.client.post(f"/platform/operators/{operator_id}/approval", json=a1.step())
        assert r.status_code == 403 and r.json() == {"detail": "two_person_rule"}
        assert a2.client.post(f"/platform/operators/{operator_id}/approval", json=a2.step()).status_code == 204
        issued = a2.client.post(f"/platform/operators/{operator_id}/activation-code", json=a2.step())
        assert issued.status_code == 201 and len(issued.json()["activation_code"]) >= 30

    def test_begin_stores_nothing_and_the_wrong_code_or_ticket_is_refused(self, stack, cast):
        a1, a2 = cast
        email, operator_id = self.proposed(stack, cast)
        code = a2.client.post(f"/platform/operators/{operator_id}/activation-code", json=a2.step()).json()[
            "activation_code"
        ]
        password = strong_password()
        before = stack.su.execute(
            "SELECT password_hash, totp_secret, status FROM platform_operators WHERE operator_id = %s", (operator_id,)
        ).fetchone()
        client = stack.new_client()
        wrong = client.post(
            "/platform/auth/activate/begin",
            json={"email": email, "activation_code": "not-the-code", "password": password},
        )
        assert wrong.status_code == 401 and wrong.json() == GENERIC
        begin = client.post(
            "/platform/auth/activate/begin", json={"email": email, "activation_code": code, "password": password}
        )
        assert begin.status_code == 200
        body = begin.json()
        assert (
            len(body["backup_codes"]) == 8
            and body["provisioning_uri"].startswith("otpauth://totp/")
            and body["secret"] in body["provisioning_uri"]
        )
        after = stack.su.execute(
            "SELECT password_hash, totp_secret, status FROM platform_operators WHERE operator_id = %s", (operator_id,)
        ).fetchone()
        assert after == before == (None, None, "pending_activation")  # nothing stored, nothing consumed
        import pyotp

        stack.clock.advance(30)
        good_code = pyotp.TOTP(body["secret"]).at(stack.clock.now())
        base = {
            "email": email,
            "activation_code": code,
            "password": password,
            "ticket": body["ticket"],
            "totp_code": good_code,
        }
        # a wrong first code, a tampered ticket, a ticket of another operator's begin: each is the one 401
        assert client.post("/platform/auth/activate/complete", json={**base, "totp_code": "000000"}).status_code == 401
        assert (
            client.post(
                "/platform/auth/activate/complete", json={**base, "ticket": body["ticket"][:-4] + "AAAA"}
            ).status_code
            == 401
        )
        other = client.post(
            "/platform/auth/activate/begin", json={"email": email, "activation_code": code, "password": password}
        ).json()
        assert (
            client.post("/platform/auth/activate/complete", json={**base, "ticket": other["ticket"]}).status_code == 401
        )  # secret differs: code fails
        assert COOKIE not in client.cookies
        ok = client.post(
            "/platform/auth/activate/complete",
            json={**base, "totp_code": pyotp.TOTP(body["secret"]).at(stack.clock.now())},
        )
        assert ok.status_code == 204 and COOKIE in client.cookies, ok.text
        # the code is consumed: a replay of the whole activation is refused
        again = stack.new_client().post(
            "/platform/auth/activate/begin", json={"email": email, "activation_code": code, "password": password}
        )
        assert again.status_code == 401
        row = stack.su.execute(
            "SELECT status, activation_code_hash FROM platform_operators WHERE operator_id = %s", (operator_id,)
        ).fetchone()
        assert row == ("active", None)

    def test_an_expired_activation_code_is_refused(self, stack, cast):
        a1, a2 = cast
        email, operator_id = self.proposed(stack, cast)
        code = a2.client.post(f"/platform/operators/{operator_id}/activation-code", json=a2.step()).json()[
            "activation_code"
        ]
        stack.su.execute(
            "UPDATE platform_operators SET activation_code_expires_at = now() - interval '1 second' WHERE operator_id = %s",
            (operator_id,),
        )
        r = stack.new_client().post(
            "/platform/auth/activate/begin",
            json={"email": email, "activation_code": code, "password": strong_password()},
        )
        assert r.status_code == 401 and r.json() == GENERIC

    def test_wrong_activation_codes_count_toward_the_lockout(self, stack, cast):
        a1, a2 = cast
        email, operator_id = self.proposed(stack, cast)
        code = a2.client.post(f"/platform/operators/{operator_id}/activation-code", json=a2.step()).json()[
            "activation_code"
        ]
        client = stack.new_client()
        for _ in range(5):
            assert (
                client.post(
                    "/platform/auth/activate/begin",
                    json={"email": email, "activation_code": "guess", "password": strong_password()},
                ).status_code
                == 401
            )
        # locked: even the right code is refused now
        assert (
            client.post(
                "/platform/auth/activate/begin",
                json={"email": email, "activation_code": code, "password": strong_password()},
            ).status_code
            == 401
        )

    @pytest.mark.password_policy
    def test_the_password_policy_is_applied_to_the_chosen_password(self, stack, cast):
        a1, a2 = cast
        email, operator_id = self.proposed(stack, cast)
        code = a2.client.post(f"/platform/operators/{operator_id}/activation-code", json=a2.step()).json()[
            "activation_code"
        ]
        client = stack.new_client()
        for weak in ("short", "password1234!", email, email.split("@")[0], "aaaaaaaaaaaaaaaa"):
            r = client.post(
                "/platform/auth/activate/begin", json={"email": email, "activation_code": code, "password": weak}
            )
            assert r.status_code == 422 and r.json() == {"detail": "password_policy_refused"}, (weak, r.text)
        assert (
            client.post(
                "/platform/auth/activate/begin",
                json={"email": email, "activation_code": code, "password": strong_password()},
            ).status_code
            == 200
        )


class TestChangePassword:
    def test_a_new_password_replaces_the_old_and_ends_the_other_sessions(self, stack, cast):
        op = fresh_operator(stack, cast, "chpw")
        second = stack.new_client()
        op.login(second)
        assert second.get("/platform/auth/me").status_code == 200
        new = strong_password()
        r = op.client.post("/platform/auth/password", json={"current_password": op.password, "new_password": new})
        assert r.status_code == 200 and r.json()["sessions_terminated"] == 1
        assert op.client.get("/platform/auth/me").status_code == 200  # this session continues
        assert second.get("/platform/auth/me").status_code == 401  # the other one ended
        assert (
            stack.new_client().post("/platform/auth/login", json=login_body(op)).status_code == 401
        )  # the old password is dead
        op.password = new
        assert stack.new_client().post("/platform/auth/login", json=login_body(op)).status_code == 204

    def test_a_wrong_current_password_is_refused_and_counted(self, stack, cast):
        op = fresh_operator(stack, cast, "chpw2")
        r = op.client.post(
            "/platform/auth/password", json={"current_password": "not-my-password", "new_password": strong_password()}
        )
        assert r.status_code == 403 and r.json() == {"detail": "invalid_current_password"}
        assert (
            stack.su.execute(
                "SELECT failed_login_attempts FROM platform_operators WHERE operator_id = %s", (op.operator_id,)
            ).fetchone()[0]
            == 1
        )
        same = op.client.post(
            "/platform/auth/password", json={"current_password": op.password, "new_password": op.password}
        )
        assert same.status_code == 422

    @pytest.mark.password_policy
    def test_the_policy_applies_to_a_change(self, stack, cast):
        op = fresh_operator(stack, cast, "chpw3")
        r = op.client.post("/platform/auth/password", json={"current_password": op.password, "new_password": "short"})
        assert r.status_code == 422 and r.json() == {"detail": "password_policy_refused"}


class TestCsrfAndNoActorInBody:
    def test_a_cross_origin_state_change_is_refused_even_with_a_valid_cookie(self, stack, cast):
        op = fresh_operator(stack, cast, "csrf")
        body = {"name": "Csrf Hospital"}
        n = stack.su.execute("SELECT count(*) FROM organisations").fetchone()[0]
        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
        ):
            r = op.client.post("/platform/organisations", json=body, headers=headers)
            assert r.status_code == 403 and r.json() == {"detail": "forbidden_origin"}, headers
        assert stack.su.execute("SELECT count(*) FROM organisations").fetchone()[0] == n
        # the same origin the request was sent to (and a browser's own same-origin marker) is accepted
        ok = op.client.post(
            "/platform/organisations",
            json=body,
            headers={"Origin": "https://testserver", "Sec-Fetch-Site": "same-origin"},
        )
        assert ok.status_code == 201
        # a safe method is never refused for its Origin
        assert op.client.get("/platform/auth/me", headers={"Origin": "https://evil.example"}).status_code == 200
        # login is protected too (login CSRF)
        assert (
            stack.new_client()
            .post("/platform/auth/login", json=login_body(op), headers={"Origin": "https://evil.example"})
            .status_code
            == 403
        )

    def test_the_allow_list_can_only_add_an_origin(self, stack, cast, monkeypatch):
        op = fresh_operator(stack, cast, "csrf2")
        monkeypatch.setenv("CLINICAL_PLATFORM_ALLOWED_ORIGINS", "https://console.example.org")
        assert (
            op.client.post(
                "/platform/organisations",
                json={"name": "Allow Listed"},
                headers={"Origin": "https://console.example.org"},
            ).status_code
            == 201
        )
        assert (
            op.client.post(
                "/platform/organisations", json={"name": "Not Listed"}, headers={"Origin": "https://evil.example"}
            ).status_code
            == 403
        )

    def test_no_request_body_can_name_an_actor_or_a_target_organisation(self, stack, cast):
        op = fresh_operator(stack, cast, "actor")
        other = fresh_operator(stack, cast, "victim")
        n = stack.su.execute("SELECT count(*) FROM organisations").fetchone()[0]
        forged = [
            {"name": "Forged One", "operator_id": str(other.operator_id)},
            {"name": "Forged Two", "created_by_operator": str(other.operator_id)},
            {"name": "Forged Three", "actor": str(other.operator_id), "actor_role": "support_admin"},
            {"name": "Forged Four", "org_id": str(uuid.uuid4()), "status": "active"},
        ]
        for body in forged:
            r = op.client.post("/platform/organisations", json=body)
            assert r.status_code == 422, body
        assert stack.su.execute("SELECT count(*) FROM organisations").fetchone()[0] == n
        # and the one that is accepted is attributed to the SESSION's operator
        ok = op.client.post("/platform/organisations", json={"name": "Honest Hospital"})
        assert ok.status_code == 201
        creator = stack.su.execute(
            "SELECT created_by_operator FROM organisations WHERE name = 'Honest Hospital'"
        ).fetchone()[0]
        assert creator == op.operator_id and creator != other.operator_id

    def test_nul_bytes_and_huge_strings_are_a_422_not_a_500(self, stack, cast):
        op = fresh_operator(stack, cast, "hostile")
        for body in (
            {"name": "Bad\x00Name"},
            {"name": "x" * 300_000},
            {"name": "Fine Name", "city": "a\x00b"},
            {"name": ["list"]},
            {"name": None},
        ):
            assert op.client.post("/platform/organisations", json=body).status_code == 422, str(body)[:50]
        assert (
            stack.new_client()
            .post("/platform/auth/login", json={"email": "a\x00@b.test", "password": "x\x00y", "totp_code": "1"})
            .status_code
            == 422
        )
        assert op.client.get("/platform/organisations", params={"q": "a\x00b"}).status_code == 422
        assert op.client.get("/platform/organisations/not-a-uuid").status_code == 422
        assert op.client.get("/platform/organisations", params={"limit": 100000}).status_code == 422
