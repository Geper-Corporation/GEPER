"""
FAIL CLOSED (WP2; design 2a, 7.1): every platform request is ONE transaction whose FIRST statement binds it; the actor is the database's; an unbound
transaction, a forged session object, an operator disabled mid-transaction and a binding that outlived its transaction all write NOTHING.

Two layers are exercised on purpose and each is shown to hold WITHOUT the other:
  * the application layer (`PlatformAccess._bound`): a `PlatformSession` that is not the one of the open transaction is refused before any statement;
  * the database layer (`_platform_operator()` inside every mutator, SQLSTATE 42501): reached by setting the application's own guard aside.
"""

from __future__ import annotations

import inspect
import uuid

import pytest

from clinical.platform_access import (
    PlatformAccess,
    PlatformAuthenticationError,
    PlatformSession,
    translate_database_error,
)
from clinical.session_tokens import encode_token, new_token, token_hash
from clinical.tests.platform_support import COOKIE, PlatformStack, last_log_id
from clinical.tests.verify_data11_support import PLATFORM, login_as

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="module")
def cast(stack):
    a1 = stack.admin("fc-one")
    a2 = stack.admin("fc-two")
    return a1, a2, stack.operator(a1, a2, "fc-op", role="support_admin")  # sets up hospitals: a support admin (0054)


def digest(su):
    return su.execute(
        "SELECT (SELECT count(*) FROM organisations), (SELECT count(*) FROM audit_log), (SELECT count(*) FROM staff_invitations), "
        "(SELECT count(*) FROM platform_operators), (SELECT count(*) FROM platform_sessions), "
        "(SELECT md5(string_agg(o::text, '|' ORDER BY o::text)) FROM organisations o), (SELECT md5(string_agg(p::text, '|' ORDER BY p::text)) FROM platform_operators p)"
    ).fetchone()


def forged_for(op) -> PlatformSession:
    return PlatformSession(
        operator_id=op.operator_id, role="support_admin", session_id=uuid.uuid4(), token_hash=token_hash(new_token())
    )


def login_token(op) -> str:
    """A NEW live session of the operator (its own cookie jar): the raw cookie token."""
    client = op.stack.new_client()
    op.login(client)
    return client.cookies.get(COOKIE)


def mutator_calls(ctx):
    """(name, call) for every method that changes something and acts through the database's bound operator. `ctx` holds real ids so that the
    application's own existence checks pass and it is the DATABASE'S bind check that answers."""
    import datetime

    now = datetime.datetime.now(datetime.timezone.utc)
    org, inv, target, password = ctx["org"], ctx["inv"], ctx["target"], ctx["password"]
    return [
        ("register_organisation", lambda a, s: a.register_organisation(s, "Forged Hospital", None, {})),
        ("update_organisation", lambda a, s: a.update_organisation(s, org, {"city": "x"}, now)),
        ("suspend_organisation", lambda a, s: a.suspend_organisation(s, org, "r", "123456")),
        ("request_reactivation", lambda a, s: a.request_reactivation(s, org, "r", "123456")),
        ("reactivate_organisation", lambda a, s: a.reactivate_organisation(s, org, "r", "123456")),
        (
            "invite_initial_administrator",
            lambda a, s: a.invite_initial_administrator(s, org, "x@h.test", None, "123456"),
        ),
        ("revoke_invitation", lambda a, s: a.revoke_invitation(s, org, inv)),
        ("resend_invitation", lambda a, s: a.resend_invitation(s, org, inv, None, "123456")),
        ("propose_operator", lambda a, s: a.propose_operator(s, "f@platform.test", "F", "support_agent", "123456")),
        ("approve_operator", lambda a, s: a.approve_operator(s, target, "123456")),
        ("issue_activation_code", lambda a, s: a.issue_activation_code(s, target, "123456")),
        ("set_operator_disabled", lambda a, s: a.set_operator_disabled(s, target, True, "r", "123456")),
        (
            "request_mfa_recovery",
            lambda a, s: a.request_mfa_recovery(s, target, "in_person_id_check", "r", "v", "123456"),
        ),
        (
            "approve_mfa_recovery",
            lambda a, s: a.approve_mfa_recovery(s, target, "in_person_id_check", "r", "v", "123456"),
        ),
        ("change_password", lambda a, s: a.change_password(s, password, "Another-Pass-99-xyz")),
    ]


@pytest.fixture(scope="module")
def ctx(stack, cast):
    a1, a2, op = cast
    op.login()
    org = op.client.post("/platform/organisations", json={"name": "Target Hospital"}).json()
    inv = op.client.post(
        f"/platform/organisations/{org['org_id']}/initial-administrator-invitations",
        json=op.step(email="t@target.test"),
    ).json()
    return {
        "org": uuid.UUID(org["org_id"]),
        "inv": uuid.UUID(inv["invitation_id"]),
        "target": a2.operator_id,
        "password": op.password,
    }


class TestApplicationLayer:
    def test_a_forged_or_foreign_session_is_refused_before_any_statement_by_every_method(self, stack, cast):
        """A census over the class: every public method that takes an operator session refuses a forged one, WITHOUT touching the connection."""
        *_, op = cast

        class Tripwire:
            def execute(self, *a, **k):
                raise AssertionError("a statement was sent for a session that is not bound")

            def rollback(self):
                pass

            def commit(self):
                pass

        access = PlatformAccess(Tripwire())
        forged = forged_for(op)
        checked = []
        for name, member in inspect.getmembers(PlatformAccess, inspect.isfunction):
            params = list(inspect.signature(member).parameters.values())
            if name.startswith("_") or len(params) < 2 or params[1].name != "op":
                continue
            args = [forged] + [
                None
                for p in params[2:]
                if p.default is inspect.Parameter.empty and p.kind is not inspect.Parameter.KEYWORD_ONLY
            ]
            with pytest.raises(PlatformAuthenticationError):
                getattr(access, name)(*args)
            checked.append(name)
        assert len(checked) >= 22, checked  # not vacuous: every operator-acting method was reached
        assert {
            "register_organisation",
            "suspend_organisation",
            "approve_operator",
            "list_operators",
            "read_audit",
            "end_session",
        } <= set(checked)

    def test_the_session_of_a_finished_transaction_is_not_reusable(self, stack, cast):
        *_, op = cast
        token = login_token(op)
        before = digest(stack.su)
        with stack.access() as access:
            with access.operator_transaction(token) as session:
                assert access.me(session)["email"] == op.email
            with pytest.raises(PlatformAuthenticationError):
                access.register_organisation(
                    session, "Reused Session Hospital", None, {}
                )  # the proof of a CLOSED transaction proves nothing
        assert digest(stack.su) == before

    def test_the_first_statement_of_every_http_request_is_the_bind(self, stack, cast, monkeypatch):
        *_, op = cast
        seen = []

        class Recording:
            def __init__(self, connection):
                self._c = connection

            def execute(self, sql, params=None):
                seen.append(" ".join(sql.split())[:70])
                return self._c.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self._c, name)

        real = stack.new_access
        monkeypatch.setattr(stack.endpoints, "_new_access", lambda conn: real(Recording(conn)))
        for verb, path, body in (
            ("get", "/platform/auth/me", None),
            ("post", "/platform/organisations", {"name": "First Statement Hospital"}),
            ("get", "/platform/organisations", None),
            ("get", "/platform/audit", None),
            ("post", "/platform/auth/logout", None),
        ):
            op.login()
            seen.clear()
            r = getattr(op.client, verb)(path, **({"json": body} if body else {}))
            assert r.status_code in (200, 201, 204), (path, r.text)
            assert seen[0].startswith("SELECT operator_id, role, session_id FROM platform_bind_session"), (
                path,
                seen[:3],
            )
            assert sum("platform_bind_session" in s for s in seen) == 1


class TestDatabaseLayer:
    def test_an_unbound_transaction_cannot_write_through_any_mutator(self, stack, cast, ctx, monkeypatch):
        """The application's own guards are set aside (`_active` forced, step-up skipped): the transaction was never bound, so the DATABASE refuses every
        mutator with 42501 -> the one 401 (`PlatformAuthenticationError`), and nothing at all is written (rows, audit, operators, sessions)."""
        *_, op = cast
        monkeypatch.setattr(PlatformAccess, "_step_up", lambda self, o, code: None)
        before = digest(stack.su)
        marker = last_log_id(stack.su)
        calls = mutator_calls(ctx)
        assert len(calls) == 15
        for name, call in calls:
            with stack.access() as access:
                access._conn.rollback()
                session = forged_for(op)
                access._active = session  # satisfied; but no bind statement was ever sent on this connection
                with pytest.raises(PlatformAuthenticationError):
                    call(access, session)
                access._conn.rollback()
        assert digest(stack.su) == before
        assert last_log_id(stack.su) == marker

    def test_every_mutator_function_itself_raises_42501_when_unbound(self, stack, cast):
        """Called DIRECTLY as clinical_platform in a transaction that never bound: each `platform_*` mutator refuses with SQLSTATE 42501 and a message
        that translates to the generic 401, and writes nothing."""
        import psycopg

        org = uuid.uuid4()
        cases = [
            ("SELECT platform_register_organisation('Unbound Hospital', NULL, '{}'::jsonb)", ()),
            ("SELECT platform_update_organisation(%s, '{}'::jsonb, now())", (org,)),
            ("SELECT platform_set_organisation_status(%s, 'suspended', 'r')", (org,)),
            ("SELECT platform_organisation_request_reactivation(%s, 'r')", (org,)),
            (
                "SELECT platform_invite_initial_administrator(%s, 'u@h.test', %s, now() + interval '1 day')",
                (org, token_hash(new_token())),
            ),
            ("SELECT platform_revoke_invitation(%s)", (uuid.uuid4(),)),
            (
                "SELECT platform_rotate_invitation(%s, %s, now() + interval '1 day')",
                (uuid.uuid4(), token_hash(new_token())),
            ),
            (
                "SELECT platform_operator_propose('u@platform.test', 'U', 'support_agent', 'unissued$0123456789012345678', now() + interval '1 day')",
                (),
            ),
            ("SELECT platform_operator_approve(%s)", (uuid.uuid4(),)),
            (
                "SELECT platform_operator_issue_activation(%s, 'unissued$0123456789012345678', now() + interval '1 day')",
                (uuid.uuid4(),),
            ),
            ("SELECT platform_operator_set_disabled(%s, true, 'r')", (uuid.uuid4(),)),
            ("SELECT platform_operator_recovery_request(%s, 'in_person_id_check', 'r', 'v')", (uuid.uuid4(),)),
            (
                "SELECT platform_operator_recovery_approve(%s, 'in_person_id_check', 'r', 'v', 'unissued$0123456789012345678', now() + interval '1 day')",
                (uuid.uuid4(),),
            ),
            ("SELECT platform_operator_change_password('$2b$04$abcdefghijklmnopqrstuv', NULL)", ()),
        ]
        before = digest(stack.su)
        conn = login_as(PLATFORM)
        try:
            for sql, params in cases:
                with pytest.raises(psycopg.Error) as raised:
                    with conn.transaction():
                        conn.execute(sql, params)
                assert raised.value.sqlstate == "42501", (sql, raised.value)
                assert isinstance(translate_database_error(raised.value), PlatformAuthenticationError), sql
        finally:
            conn.close()
        assert digest(stack.su) == before

    def test_a_binding_does_not_outlive_its_transaction_on_a_reused_connection(self, stack, cast):
        import psycopg

        *_, op = cast
        token = login_token(op)
        conn = login_as(PLATFORM)
        try:
            conn.execute("SELECT * FROM platform_bind_session(%s)", (token_hash(_parse(token)),)).fetchall()
            assert conn.execute(
                "SELECT platform_register_organisation('Bound Once Hospital', NULL, '{}'::jsonb)"
            ).fetchone()[0]
            conn.commit()  # the transaction ends: the binding dies with it
            with pytest.raises(psycopg.Error) as raised:
                conn.execute("SELECT platform_register_organisation('Unbound Again Hospital', NULL, '{}'::jsonb)")
            assert raised.value.sqlstate == "42501"
            conn.rollback()
        finally:
            conn.close()
        assert (
            stack.su.execute("SELECT count(*) FROM organisations WHERE name = 'Bound Once Hospital'").fetchone()[0] == 1
        )
        assert (
            stack.su.execute("SELECT count(*) FROM organisations WHERE name = 'Unbound Again Hospital'").fetchone()[0]
            == 0
        )

    def test_an_operator_disabled_after_the_bind_but_before_the_act_is_refused_and_nothing_is_written(
        self, stack, cast
    ):
        a1, a2, _ = cast
        victim = stack.operator(a1, a2, "disabled-midway", role="support_admin")
        token = login_token(victim)
        before = digest(stack.su)
        with stack.access() as access:
            with pytest.raises(PlatformAuthenticationError):
                with access.operator_transaction(token) as session:
                    assert access.me(session)["email"] == victim.email  # bound and working
                    # an administrator disables the operator while this transaction is open (committed at once, on another connection)
                    stack.su.execute(
                        "UPDATE platform_operators SET status = 'disabled', disabled_at = now(), disabled_by = %s, disabled_reason = 'midway' WHERE operator_id = %s",
                        (a1.operator_id, victim.operator_id),
                    )
                    access.register_organisation(session, "Disabled Midway Hospital", None, {})
        assert (
            stack.su.execute("SELECT count(*) FROM organisations WHERE name = 'Disabled Midway Hospital'").fetchone()[0]
            == 0
        )
        after = digest(stack.su)
        assert (after[0], after[1]) == (before[0], before[1])  # no organisation, no audit row
        assert victim.client.get("/platform/auth/me").status_code == 401  # and the next request is refused at the bind

    def test_http_with_the_bind_removed_every_mutating_route_is_the_401_and_writes_nothing(
        self, stack, cast, ctx, monkeypatch
    ):
        """The NEGATIVE CONTROL for the binding check, kept as a permanent test: with the bind statement removed from `operator_transaction` (a session
        object is still handed out, step-up skipped) every route that changes anything is refused by the DATABASE with the one 401."""
        from contextlib import contextmanager

        *_, op = cast

        @contextmanager
        def no_bind(self, token_text):
            session = PlatformSession(
                operator_id=op.operator_id,
                role="support_admin",
                session_id=uuid.uuid4(),
                token_hash=token_hash(new_token()),
            )
            self._conn.rollback()
            self._active = session
            try:
                yield session
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
            finally:
                self._active = None

        monkeypatch.setattr(PlatformAccess, "operator_transaction", no_bind)
        monkeypatch.setattr(PlatformAccess, "_step_up", lambda self, o, code: None)
        org_id, inv_id = ctx["org"], ctx["inv"]
        before = digest(stack.su)
        marker = last_log_id(stack.su)
        calls = [
            ("post", "/platform/organisations", {"name": "No Bind Hospital"}),
            ("post", f"/platform/organisations/{org_id}/suspension", {"reason": "r", "totp_code": "1"}),
            ("post", f"/platform/organisations/{org_id}/reactivation-requests", {"reason": "r", "totp_code": "1"}),
            ("post", f"/platform/organisations/{org_id}/reactivation", {"reason": "r", "totp_code": "1"}),
            (
                "post",
                f"/platform/organisations/{org_id}/initial-administrator-invitations",
                {"email": "nb@h.test", "totp_code": "1"},
            ),
            ("post", f"/platform/organisations/{org_id}/initial-administrator-invitations/{inv_id}/revocation", None),
            (
                "post",
                f"/platform/organisations/{org_id}/initial-administrator-invitations/{inv_id}/resend",
                {"totp_code": "1"},
            ),
            (
                "post",
                "/platform/operators",
                {"email": "nb@platform.test", "display_name": "N", "role": "support_agent", "totp_code": "1"},
            ),
            ("post", f"/platform/operators/{ctx['target']}/approval", {"totp_code": "1"}),
            (
                "post",
                f"/platform/operators/{ctx['target']}/disabled",
                {"disabled": True, "reason": "r", "totp_code": "1"},
            ),
            (
                "post",
                "/platform/auth/password",
                {"current_password": ctx["password"], "new_password": "Another-Pass-99-xyz"},
            ),
        ]
        for verb, path, body in calls:
            r = getattr(op.client, verb)(path, **({"json": body} if body is not None else {}))
            assert r.status_code == 401 and r.json() == {"detail": "Authentication failed."}, (
                path,
                r.status_code,
                r.text,
            )
        assert digest(stack.su) == before and last_log_id(stack.su) == marker

    def test_reads_without_the_bind_are_refused_or_empty_the_database_gates_them_too(self, stack, cast, monkeypatch):
        """WP1b: THE OPPOSITE OF THE PIN THIS TEST REPLACES (`test_documented_residual_reads_are_gated_by_the_applications_bind_only`, finding F-1 of
        WP2.md). Before WP1b `clinical_platform` held SELECT on `organisations` / `audit_log` / `staff_invitations` through row policies that did not
        depend on the binding, so a platform process that skipped the bind still READ them (`GET /platform/organisations` answered 200 with every
        hospital). Migration 0024 now ties those policies to the operator binding (`platform_operator_is_bound()`): with the application's bind removed
        the database shows the platform role NOTHING, so the list is empty and a single hospital / invitation is the one 401 (an unbound 'no row' is an
        authentication failure, `PlatformAccess._nothing_found`), never the data. The positive control first: the same request WITH the bind returns the
        hospitals."""
        from contextlib import contextmanager

        *_, op = cast
        bound = op.client.get("/platform/organisations")
        assert bound.status_code == 200 and len(bound.json()["items"]) >= 1, bound.text
        some_org = bound.json()["items"][0]["org_id"]

        @contextmanager
        def no_bind(self, token_text):
            session = PlatformSession(
                operator_id=op.operator_id, role="support_agent", session_id=uuid.uuid4(), token_hash=token_hash(new_token())
            )
            self._conn.rollback()
            self._active = session
            try:
                yield session
            finally:
                self._conn.rollback()
                self._active = None

        monkeypatch.setattr(PlatformAccess, "operator_transaction", no_bind)
        listed = op.client.get("/platform/organisations")
        assert listed.status_code == 200 and listed.json()["items"] == [], listed.text  # was: every hospital
        single = op.client.get(f"/platform/organisations/{some_org}")
        assert single.status_code == 401 and single.json() == {"detail": "Authentication failed."}, single.text
        invitations = op.client.get(f"/platform/organisations/{some_org}/initial-administrator-invitations")
        assert invitations.status_code == 401 and invitations.json() == {"detail": "Authentication failed."}, (
            invitations.text
        )


def _parse(token: str) -> bytes:
    from clinical.session_tokens import parse_token

    return parse_token(token)


def test_the_session_token_helpers_round_trip():
    raw = new_token()
    assert _parse(encode_token(raw)) == raw
