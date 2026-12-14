"""
SAFE FIXES BY GEPER SUPPORT, WITH THE HOSPITAL'S PERMISSION (migration 0053's `platform_support_action_*` functions,
clinical/support_actions.py, clinical/platform_access.py, clinical/platform_endpoints.py `/platform/support/tickets/{id}/actions/*`).

Against the real platform app and a real scratch PostgreSQL with the real roles: with a "read and fix" grant an operator unlocks a staff
account, resets a staff member's sign-in (their sessions end and THEY are emailed a link; the operator never sees it) and changes one
allow-listed setting, each with a fresh authenticator code, each in the hospital's audit trail and on the ticket, each emailing both sides.
The refusals: no grant, a read-only grant, an ended or expired grant, a wrong code, an Administrator or the granting Administrator as the
target, a setting outside the allow-list, mail not set up. And the database side: the functions name no patient table, the platform role
holds no privilege on the tables they change, and the hospital cannot widen a grant or write an action row.

The hospital's side of the grant (choosing read and fix) is in clinical/tests/test_support_tickets.py.
"""

from __future__ import annotations

import hashlib
import re
import uuid

import pytest

from clinical.tests.onb_db_support import fresh_org
from clinical.tests.platform_support import PlatformStack, audit_for, last_log_id
from clinical.tests.verify_data11_support import PASSWORD, PLATFORM, WEB, insert_session

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

RESET_URL = "https://staff.hospital.example/staff/reset-password"
#: every table that holds or points at patient or clinical data; no action function may name one
CLINICAL_TABLES = (
    "patients",
    "reports",
    "samples",
    "orders",
    "consents",
    "sequencing_runs",
    "genomic_result_documents",
    "interpretations",
    "report_approvals",
    "report_signoffs",
    "patient_logins",
    "patient_sessions",
    "staff_network_ranges",
    "retention_policies",
)
ACTION_FUNCTIONS = (
    "platform_support_action_unlock",
    "platform_support_action_reset_sign_in",
    "platform_support_action_set_setting",
    "_support_action_grant",
)


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="module")
def cast(stack):
    a1 = stack.admin("actions-admin-one")
    a2 = stack.admin("actions-admin-two")
    op = stack.operator(a1, a2, "ravi", role="support_lead")  # safe fixes are a support lead's (migration 0054)
    return a1, a2, op


@pytest.fixture()
def mail(monkeypatch):
    """Outgoing mail and the reset page configured; every email captured in line instead of sent."""
    from clinical import support_actions as sa
    from clinical import support_mail as sm

    sent: list = []
    for key, value in {"HOST": "smtp.example.org", "USER": "bot@example.org", "PASSWORD": "x"}.items():
        monkeypatch.setenv(f"CLINICAL_SMTP_{key}", value)
    monkeypatch.setenv(sa.RESET_URL_ENV, RESET_URL)
    monkeypatch.setattr(sm, "_deliver", lambda to, subject, body: sent.append(("ticket", to, subject, body)))
    monkeypatch.setattr(sm, "_BACKGROUND", False)
    monkeypatch.setattr(sa, "_deliver", lambda to, subject, body: sent.append(("reset", to, subject, body)))
    monkeypatch.setattr(sa, "_BACKGROUND", False)
    return sent


class Hospital:
    """SETUP ONLY (written as the owner): an organisation with its Administrator, an open ticket raised by them, and helpers for staff."""

    def __init__(self, su):
        from clinical.data_access import BcryptHasher, DataAccess

        self.su = su
        self.org, self.admin, _token = fresh_org(su)
        su.execute("UPDATE organisations SET status = 'active' WHERE org_id = %s", (self.org,))
        self.dao = DataAccess(su, password_hasher=BcryptHasher(rounds=4))
        self.ticket = uuid.uuid4()
        su.execute(
            "INSERT INTO support_tickets (org_id, ticket_id, subject, category, priority, description, status, created_by, created_by_name, "
            "created_at, updated_at, status_changed_at) VALUES (%s, %s, 'Cannot sign in', 'sign_in_or_access', 'high', 'Locked out', 'open', "
            "%s, 'Dr Admin', now(), now(), now())",
            (self.org, self.ticket, self.admin),
        )

    def staff(self, role: str = "Interpreter", *, locked: bool = False, sessions: int = 1) -> tuple[uuid.UUID, str]:
        email = f"staff-{uuid.uuid4().hex[:8]}@org.test"
        user = self.dao.create_user(self.org, email, PASSWORD)
        self.su.execute("UPDATE users SET full_name = 'Dr Staff' WHERE user_id = %s", (user,))
        self.su.execute(
            "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) VALUES (%s, %s, %s, %s, now())",
            (user, self.org, role, self.admin),
        )
        if locked:
            self.su.execute(
                "UPDATE users SET failed_login_attempts = 5, locked_until = now() + interval '15 minutes' WHERE user_id = %s", (user,)
            )
        for _ in range(sessions):
            insert_session(self.su, user, self.org)
        return user, email

    def grant(self, *, actions: bool = True, hours: int = 4) -> uuid.UUID:
        return self.su.execute(
            "INSERT INTO support_access_grants (org_id, ticket_id, granted_by, granted_by_name, granted_at, expires_at, allows_actions) "
            "VALUES (%s, %s, %s, 'Dr Admin', now(), now() + %s * interval '1 hour', %s) RETURNING grant_id",
            (self.org, self.ticket, self.admin, hours, actions),
        ).fetchone()[0]

    def admin_email(self) -> str:
        return self.su.execute("SELECT email FROM users WHERE user_id = %s", (self.admin,)).fetchone()[0]


def act(op, ticket, kind: str, **body):
    return op.client.post(f"/platform/support/tickets/{ticket}/actions/{kind}", json=op.step(**{k: str(v) if isinstance(v, uuid.UUID) else v for k, v in body.items()}))


class TestTheActions:
    def test_unlock_a_locked_account(self, stack, cast, mail):
        *_, op = cast
        h = Hospital(stack.su)
        grant = h.grant()
        user, _email = h.staff(locked=True)
        since = last_log_id(stack.su)

        done = act(op, h.ticket, "unlock", staff_account_id=user)
        assert done.status_code == 200, done.text
        body = done.json()
        assert body["action"] == "staff_unlocked" and body["target_user_id"] == str(user) and body["target_name"] == "Dr Staff"
        assert body["ticket"]["support_actions"][-1]["action_id"] == body["action_id"]
        assert body["ticket"]["support_access"]["allows_actions"] is True
        assert "notify_email" not in done.text
        state = stack.su.execute("SELECT failed_login_attempts, locked_until FROM users WHERE user_id = %s", (user,)).fetchone()
        assert tuple(state) == (0, None)
        # nothing else changed: the session is still live, the password and roles are untouched
        assert stack.su.execute("SELECT count(*) FROM sessions WHERE user_id = %s AND terminated_at IS NULL", (user,)).fetchone()[0] == 1

        rows = audit_for(stack.su, "support_action_staff_unlocked", since)
        assert len(rows) == 1
        row = rows[0]
        assert row[1] == h.org and row[2] == op.operator_id and row[3] == "PlatformOperator"
        assert row[5] == "support_ticket" and row[6] == str(h.ticket) and row[7] == "success"
        assert row[8] == {
            "actor_kind": "platform_operator",
            "grant_id": str(grant),
            "action_id": body["action_id"],
            "target_user_id": str(user),
        }
        recorded = stack.su.execute(
            "SELECT action, grant_id, operator_id, operator_name, target_user_id FROM support_access_actions WHERE action_id = %s",
            (body["action_id"],),
        ).fetchone()
        assert tuple(recorded) == ("staff_unlocked", grant, op.operator_id, "ravi", user)

        # both sides hear about it, and no ticket text travels
        ticket_mail = [m for m in mail if m[0] == "ticket"]
        assert sorted(m[1] for m in ticket_mail) == sorted(["support@geper.in", h.admin_email()])
        for _, _to, _subject, text in ticket_mail:
            assert "unlocked a staff account" in text and "Locked out" not in text

        again = act(op, h.ticket, "unlock", staff_account_id=user)
        assert again.status_code == 409 and again.json() == {"detail": "support_action_unchanged"}

    def test_reset_sign_in_emails_the_person_and_never_the_operator(self, stack, cast, mail):
        from clinical.session_tokens import parse_token, token_hash

        *_, op = cast
        h = Hospital(stack.su)
        grant = h.grant()
        user, email = h.staff(locked=True, sessions=2)
        before_hash = stack.su.execute("SELECT password_hash FROM users WHERE user_id = %s", (user,)).fetchone()[0]
        since = last_log_id(stack.su)

        done = act(op, h.ticket, "reset-sign-in", staff_account_id=user)
        assert done.status_code == 200, done.text
        body = done.json()
        assert body["action"] == "staff_sign_in_reset" and body["sent_to"] == email and body["sessions_ended"] == 2
        assert body["link_expires_at"]
        # the person's sessions ended and the lock is cleared; the password and the second factor are untouched
        assert stack.su.execute("SELECT count(*) FROM sessions WHERE user_id = %s AND terminated_at IS NULL", (user,)).fetchone()[0] == 0
        state = stack.su.execute(
            "SELECT failed_login_attempts, locked_until, password_hash, password_reset_required FROM users WHERE user_id = %s", (user,)
        ).fetchone()
        assert (state[0], state[1], state[2]) == (0, None, before_hash)

        resets = [m for m in mail if m[0] == "reset"]
        assert len(resets) == 1 and resets[0][1] == email
        link = re.search(re.escape(RESET_URL) + r"#token=([A-Za-z0-9_-]{43})", resets[0][3])
        assert link, resets[0][3]
        token = link.group(1)
        # the operator's answer, the ticket emails and the audit trail never carry the link
        assert token not in done.text
        assert not [m for m in mail if m[0] == "ticket" and token in m[3]]
        assert token not in str(audit_for(stack.su, since=since))
        # the stored hash is the link's: the existing completion (/auth/password-reset/complete) accepts it
        invitation = stack.su.execute(
            "SELECT purpose, status, target_user_id, token_hash, created_by_user, created_by_operator, expires_at - created_at "
            "FROM staff_invitations WHERE org_id = %s AND target_user_id = %s AND status = 'pending'",
            (h.org, user),
        ).fetchall()
        assert len(invitation) == 1
        inv = invitation[0]
        assert (inv[0], inv[1], inv[2]) == ("password_reset", "pending", user)
        assert bytes(inv[3]) == token_hash(parse_token(token)) and bytes(inv[3]) != hashlib.sha256(token.encode()).digest()
        assert inv[4] == h.admin and inv[5] is None  # on the granting Administrator's authority; the action row names the operator
        rows = audit_for(stack.su, "support_action_sign_in_reset", since)
        assert len(rows) == 1 and rows[0][2] == op.operator_id and rows[0][8]["grant_id"] == str(grant)
        assert rows[0][8]["sessions_ended"] == 2 and "sent_to" not in rows[0][8]

        # a second reset revokes the first link
        again = act(op, h.ticket, "reset-sign-in", staff_account_id=user)
        assert again.status_code == 200, again.text
        states = stack.su.execute(
            "SELECT status FROM staff_invitations WHERE org_id = %s AND target_user_id = %s ORDER BY created_at", (h.org, user)
        ).fetchall()
        assert [r[0] for r in states] == ["revoked", "pending"]

    def test_reset_is_refused_for_administrators_and_disabled_accounts(self, stack, cast, mail):
        *_, op = cast
        h = Hospital(stack.su)
        h.grant()
        other_admin, _ = h.staff("Administrator")
        disabled, _ = h.staff()
        stack.su.execute("UPDATE users SET disabled = TRUE WHERE user_id = %s", (disabled,))
        since = last_log_id(stack.su)
        for target in (h.admin, other_admin, disabled):
            refused = act(op, h.ticket, "reset-sign-in", staff_account_id=target)
            assert refused.status_code == 403 and refused.json() == {"detail": "support_action_target_not_allowed"}, refused.text
        assert act(op, h.ticket, "reset-sign-in", staff_account_id=uuid.uuid4()).status_code == 404
        assert not [m for m in mail if m[0] == "reset"]
        assert not [r for r in audit_for(stack.su, since=since) if r[4].startswith("support_action_")]
        assert stack.su.execute("SELECT count(*) FROM support_access_actions WHERE ticket_id = %s", (h.ticket,)).fetchone()[0] == 0

    def test_reset_needs_mail_and_the_reset_page(self, stack, cast, monkeypatch):
        from clinical import support_actions as sa

        *_, op = cast
        h = Hospital(stack.su)
        h.grant()
        user, _ = h.staff()
        for key in ("HOST", "USER", "PASSWORD"):
            monkeypatch.delenv(f"CLINICAL_SMTP_{key}", raising=False)
        monkeypatch.setenv(sa.RESET_URL_ENV, RESET_URL)
        refused = act(op, h.ticket, "reset-sign-in", staff_account_id=user)
        assert refused.status_code == 409 and refused.json() == {"detail": "support_reset_needs_mail"}
        for key, value in {"HOST": "smtp.example.org", "USER": "bot@example.org", "PASSWORD": "x"}.items():
            monkeypatch.setenv(f"CLINICAL_SMTP_{key}", value)
        for bad in ("", "http://staff.example/reset", "https://staff.example/reset?x=1", "https://staff.example/reset#a"):
            monkeypatch.setenv(sa.RESET_URL_ENV, bad)
            assert act(op, h.ticket, "reset-sign-in", staff_account_id=user).json() == {"detail": "support_reset_needs_mail"}, bad
        assert stack.su.execute("SELECT count(*) FROM sessions WHERE user_id = %s AND terminated_at IS NULL", (user,)).fetchone()[0] == 1

    def test_change_an_allowed_setting(self, stack, cast, mail):
        *_, op = cast
        h = Hospital(stack.su)
        grant = h.grant()
        since = last_log_id(stack.su)
        done = act(op, h.ticket, "setting", setting="city", value="Chennai")
        assert done.status_code == 200, done.text
        body = done.json()
        assert (body["action"], body["setting"], body["new_value"]) == ("setting_changed", "city", "Chennai")
        row = stack.su.execute("SELECT city, updated_by_kind, updated_by FROM organisations WHERE org_id = %s", (h.org,)).fetchone()
        assert tuple(row) == ("Chennai", "operator", op.operator_id)
        audit = audit_for(stack.su, "support_action_setting_changed", since)
        assert len(audit) == 1 and audit[0][8]["grant_id"] == str(grant) and audit[0][8]["setting"] == "city"
        same = act(op, h.ticket, "setting", setting="city", value="Chennai")
        assert same.status_code == 409 and same.json() == {"detail": "support_action_unchanged"}
        cleared = act(op, h.ticket, "setting", setting="city", value=None)
        assert cleared.status_code == 200 and cleared.json()["old_value"] == "Chennai" and cleared.json()["new_value"] is None

    @pytest.mark.parametrize(
        "setting",
        ["name", "org_code", "status", "phone", "general_email", "authorised_contact_email", "deployment_label", "external_reference",
         "timezone", "mfa_required", "network_ranges", "retention_days"],
    )
    def test_any_other_setting_is_refused(self, stack, cast, setting):
        *_, op = cast
        h = Hospital(stack.su)
        h.grant()
        refused = act(op, h.ticket, "setting", setting=setting, value="x")
        assert refused.status_code == 422 and refused.json() == {"detail": "field_not_editable"}, refused.text

    def test_a_multi_line_value_is_refused(self, stack, cast):
        *_, op = cast
        h = Hospital(stack.su)
        h.grant()
        assert act(op, h.ticket, "setting", setting="city", value="a\nb").json() == {"detail": "field_patch_invalid"}


class TestTheGate:
    def test_without_a_grant_or_with_a_read_only_one_every_action_is_refused(self, stack, cast, mail):
        *_, op = cast
        h = Hospital(stack.su)
        user, _ = h.staff(locked=True)
        cases = (("unlock", {"staff_account_id": user}), ("reset-sign-in", {"staff_account_id": user}), ("setting", {"setting": "city", "value": "X"}))
        for kind, body in cases:
            refused = act(op, h.ticket, kind, **body)
            assert refused.status_code == 403 and refused.json() == {"detail": "support_access_not_granted"}, (kind, refused.text)
        h.grant(actions=False)
        # read only still reads
        assert op.client.get(f"/platform/support/tickets/{h.ticket}/access/users").status_code == 200
        assert op.client.get(f"/platform/support/tickets/{h.ticket}").json()["support_access"]["allows_actions"] is False
        for kind, body in cases:
            refused = act(op, h.ticket, kind, **body)
            assert refused.status_code == 403 and refused.json() == {"detail": "support_actions_not_allowed"}, (kind, refused.text)
        assert stack.su.execute("SELECT locked_until IS NOT NULL FROM users WHERE user_id = %s", (user,)).fetchone()[0] is True
        assert not [m for m in mail if m[0] == "reset"]

    def test_an_ended_or_expired_grant_stops_the_actions(self, stack, cast, mail):
        *_, op = cast
        h = Hospital(stack.su)
        grant = h.grant()
        user, _ = h.staff(locked=True)
        stack.su.execute(
            "UPDATE support_access_grants SET ended_at = now(), ended_by_kind = 'hospital', end_reason = 'revoked' WHERE grant_id = %s",
            (grant,),
        )
        assert act(op, h.ticket, "unlock", staff_account_id=user).json() == {"detail": "support_access_not_granted"}
        expired = h.grant(hours=1)
        stack.su.execute(
            "UPDATE support_access_grants SET granted_at = granted_at - interval '2 hours', expires_at = expires_at - interval '2 hours' "
            "WHERE grant_id = %s",
            (expired,),
        )
        assert act(op, h.ticket, "unlock", staff_account_id=user).json() == {"detail": "support_access_not_granted"}

    def test_closing_the_ticket_stops_the_actions(self, stack, cast, mail):
        *_, op = cast
        h = Hospital(stack.su)
        h.grant()
        user, _ = h.staff(locked=True)
        assert op.client.post(f"/platform/support/tickets/{h.ticket}/status", json={"status": "closed"}).status_code == 200
        assert act(op, h.ticket, "unlock", staff_account_id=user).json() == {"detail": "support_access_not_granted"}

    def test_every_action_needs_a_fresh_code(self, stack, cast, mail):
        *_, op = cast
        h = Hospital(stack.su)
        h.grant()
        user, _ = h.staff(locked=True)
        url = f"/platform/support/tickets/{h.ticket}/actions/unlock"
        assert op.client.post(url, json={"staff_account_id": str(user)}).status_code == 422  # no code at all
        wrong = op.client.post(url, json={"staff_account_id": str(user), "totp_code": "000000"})
        assert wrong.status_code == 403 and wrong.json() == {"detail": "step_up_failed"}
        code = op.code()
        assert op.client.post(url, json={"staff_account_id": str(user), "totp_code": code}).status_code == 200
        stack.su.execute("UPDATE users SET locked_until = now() + interval '5 minutes' WHERE user_id = %s", (user,))
        replay = op.client.post(url, json={"staff_account_id": str(user), "totp_code": code})
        assert replay.status_code == 403 and replay.json() == {"detail": "step_up_failed"}

    def test_an_action_reaches_only_the_grants_hospital(self, stack, cast, mail):
        *_, op = cast
        a = Hospital(stack.su)
        b = Hospital(stack.su)
        a.grant()
        user_b, _ = b.staff(locked=True)
        refused = act(op, a.ticket, "unlock", staff_account_id=user_b)
        assert refused.status_code == 404
        assert stack.su.execute("SELECT locked_until IS NOT NULL FROM users WHERE user_id = %s", (user_b,)).fetchone()[0] is True
        assert act(op, b.ticket, "unlock", staff_account_id=user_b).json() == {"detail": "support_access_not_granted"}


class TestTheDatabase:
    def test_the_action_functions_name_no_clinical_table(self, stack):
        sources = stack.su.execute(
            "SELECT proname, prosrc FROM pg_proc WHERE proname = ANY(%s)", (list(ACTION_FUNCTIONS),)
        ).fetchall()
        assert {r[0] for r in sources} == set(ACTION_FUNCTIONS)
        allowed = {
            "_platform_operator",
            "_platform_operator_may",  # migration 0054: the role gate
            "_platform_role_allows",
            "_support_access_grant",
            "_support_action_grant",
            "_support_ticket_view",
            "_platform_audit",
            "_organisation_apply_patch",
            "_invitation_expire_stale",
            "support_access_actions",
            "support_access_grants",
            "organisations",
            "users",
            "role_assignments",
            "sessions",
            "staff_invitations",
            "platform_operators",
        }
        for name, source in sources:
            named = set(re.findall(r"public\.([a-z_]+)", source))
            assert not named & set(CLINICAL_TABLES), (name, named)
            assert named <= allowed, (name, named - allowed)

    def test_the_platform_role_holds_no_privilege_on_what_the_actions_change(self, stack):
        for table in ("users", "sessions", "staff_invitations", "organisations", "role_assignments", "support_access_actions",
                      "support_access_grants") + CLINICAL_TABLES:
            if stack.su.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is None:
                continue
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                held = stack.su.execute("SELECT has_table_privilege(%s, %s, %s)", (PLATFORM, table, privilege)).fetchone()[0]
                assert held is False, (table, privilege)

    def test_the_hospital_cannot_widen_a_grant_or_write_an_action(self, stack):
        assert stack.su.execute(
            "SELECT has_column_privilege(%s, 'support_access_grants', 'allows_actions', 'UPDATE')", (WEB,)
        ).fetchone()[0] is False
        for privilege in ("INSERT", "UPDATE", "DELETE"):
            assert stack.su.execute(
                "SELECT has_table_privilege(%s, 'support_access_actions', %s)", (WEB, privilege)
            ).fetchone()[0] is False
        for signature in (
            "platform_support_action_unlock(uuid,uuid)",
            "platform_support_action_reset_sign_in(uuid,uuid,bytea)",
            "platform_support_action_set_setting(uuid,text,text)",
            "_support_action_grant(uuid)",
        ):
            assert stack.su.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (WEB, signature)).fetchone()[0] is False
        assert stack.su.execute(
            "SELECT has_function_privilege(%s, '_support_action_grant(uuid)', 'EXECUTE')", (PLATFORM,)
        ).fetchone()[0] is False

    def test_the_console_has_exactly_three_action_routes_all_writes(self, stack):
        from clinical.platform_endpoints import router

        routes = sorted((sorted(r.methods), r.path) for r in router.routes if "/actions/" in getattr(r, "path", ""))
        assert routes == [
            (["POST"], "/platform/support/tickets/{ticket_id}/actions/reset-sign-in"),
            (["POST"], "/platform/support/tickets/{ticket_id}/actions/setting"),
            (["POST"], "/platform/support/tickets/{ticket_id}/actions/unlock"),
        ], routes

    def test_the_settings_lists_agree(self):
        from clinical import support_actions as sa

        source = (
            __import__("pathlib").Path(__file__).resolve().parents[1] / "migrations" / "0053_support_access_actions.sql"
        ).read_text(encoding="utf-8")
        listed = re.search(r"v_allowed CONSTANT TEXT\[\] := ARRAY\[([^\]]+)\]", source).group(1)
        assert tuple(re.findall(r"'([a-z_0-9]+)'", listed)) == sa.SETTINGS
