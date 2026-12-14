"""
GEPER SUPPORT, GEPER'S SIDE (migration 0049's `platform_support_*` functions, clinical/platform_access.py, clinical/platform_endpoints.py
`/platform/support/...`, docs/onboarding/PLATFORM_OPERATOR_GUIDE.md "Support tickets").

Against the real platform app and a real scratch PostgreSQL with the real roles: an operator sees every hospital's tickets, reads one (audited),
downloads its attachment (audited), assigns it, replies as GEPER and moves its status (each audited with no ticket text); the refusals; and the
platform role reaches the tickets ONLY through the definer functions (no table privilege on any support table).

The hospital side is clinical/tests/test_support_tickets.py.
"""

from __future__ import annotations

import re
import uuid

import pytest

from clinical.tests.onb_db_support import fresh_org
from clinical.tests.platform_support import PlatformStack, audit_for, last_log_id
from clinical.tests.verify_data11_support import PLATFORM, WEB, login_as

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 32
TABLES = ("support_tickets", "support_ticket_messages", "support_ticket_attachments")


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="module")
def cast(stack):
    a1 = stack.admin("support-admin-one")
    a2 = stack.admin("support-admin-two")
    op = stack.operator(a1, a2, "asha", role="support_lead")  # closes tickets (a support lead; migration 0054)
    return a1, a2, op


def seed_ticket(su, org=None, *, status="open", attachment: bytes | None = None, marker: str | None = None):
    """SETUP ONLY: a ticket raised by the organisation's Administrator (written as the owner, as the hospital's API would write it)."""
    if org is None:
        org, user, _token = fresh_org(su)
    else:
        user = su.execute(
            "SELECT user_id FROM role_assignments WHERE org_id = %s AND role = 'Administrator' LIMIT 1", (org,)
        ).fetchone()[0]
    marker = marker or uuid.uuid4().hex
    ticket = uuid.uuid4()
    su.execute(
        "INSERT INTO support_tickets (org_id, ticket_id, subject, category, priority, description, status, created_by, created_by_name, "
        "created_at, updated_at, status_changed_at) VALUES (%s, %s, %s, 'reports', 'high', %s, %s, %s, 'Dr Admin', now(), now(), now())",
        (org, ticket, f"Reports page empty {marker}", f"Nothing shows {marker}", status, user),
    )
    if attachment is not None:
        su.execute(
            "INSERT INTO support_ticket_attachments (org_id, ticket_id, file_name, content_type, size_bytes, content, uploaded_by, uploaded_at) "
            "VALUES (%s, %s, %s, 'image/png', %s, %s, %s, now())",
            (org, ticket, f"screen {marker}.png", len(attachment), attachment, user),
        )
    return org, ticket, marker


def audit_text(su, since: int) -> str:
    return "\n".join(
        str(r)
        for r in su.execute(
            "SELECT action, details::text, resource_id FROM audit_log WHERE log_id > %s", (since,)
        ).fetchall()
    )


class TestTheConsole:
    def test_an_operator_sees_every_hospitals_tickets(self, stack, cast):
        *_, op = cast
        org_a, ticket_a, _ = seed_ticket(stack.su)
        org_b, ticket_b, _ = seed_ticket(stack.su, attachment=PNG)
        since = last_log_id(stack.su)
        listed = op.client.get("/platform/support/tickets")
        assert listed.status_code == 200, listed.text
        by_id = {t["ticket_id"]: t for t in listed.json()["tickets"]}
        assert {str(ticket_a), str(ticket_b)} <= set(by_id)
        assert by_id[str(ticket_a)]["org_id"] == str(org_a) and by_id[str(ticket_b)]["org_id"] == str(org_b)
        assert by_id[str(ticket_b)]["has_attachment"] is True and by_id[str(ticket_a)]["reply_count"] == 0
        assert by_id[str(ticket_a)]["reference"] == "GS-" + ticket_a.hex[:8].upper()
        assert "description" not in by_id[str(ticket_a)]  # the list carries no ticket body
        only_b = op.client.get(f"/platform/support/tickets?org_id={org_b}").json()["tickets"]
        assert [t["ticket_id"] for t in only_b] == [str(ticket_b)]
        assert op.client.get("/platform/support/tickets?status=nonsense").status_code == 422
        assert not audit_for(stack.su, since=since)  # listing is not audited: it shows subjects only

    def test_read_download_assign_reply_and_status(self, stack, cast):
        a1, _a2, op = cast
        org, ticket, marker = seed_ticket(stack.su, attachment=PNG)
        since = last_log_id(stack.su)

        read = op.client.get(f"/platform/support/tickets/{ticket}")
        assert read.status_code == 200, read.text
        body = read.json()
        assert body["description"].endswith(marker) and body["attachment"]["size_bytes"] == len(PNG)
        assert body["created_by_name"] == "Dr Admin" and body["messages"] == []

        download = op.client.get(f"/platform/support/tickets/{ticket}/attachment")
        assert download.status_code == 200 and download.content == PNG
        assert download.headers["x-content-type-options"] == "nosniff"
        assert download.headers["content-disposition"].startswith("attachment;")

        assignees = op.client.get("/platform/support/assignees").json()["assignees"]
        assert str(op.operator_id) in [a["operator_id"] for a in assignees]
        assigned = op.client.post(
            f"/platform/support/tickets/{ticket}/assignment", json={"assignee_id": str(op.operator_id)}
        )
        assert assigned.status_code == 200, assigned.text
        assert (
            assigned.json()["assigned_operator_id"] == str(op.operator_id)
            and assigned.json()["assigned_name"] == "asha"
        )
        same = op.client.post(
            f"/platform/support/tickets/{ticket}/assignment", json={"assignee_id": str(op.operator_id)}
        )
        assert same.status_code == 409 and same.json() == {"detail": "support_assignment_unchanged"}
        nobody = op.client.post(
            f"/platform/support/tickets/{ticket}/assignment", json={"assignee_id": str(uuid.uuid4())}
        )
        assert nobody.status_code == 422 and nobody.json() == {"detail": "invalid_assignee"}

        moving = op.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "in_progress"})
        assert moving.status_code == 200 and moving.json()["status"] == "in_progress"
        replied = op.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": f"Looking now {marker}"})
        assert replied.status_code == 200, replied.text
        message = replied.json()["messages"][-1]
        assert message["kind"] == "reply" and message["author_kind"] == "geper"
        assert message["author_operator_id"] == str(op.operator_id) and message["author_name"] == "asha"
        waiting = op.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "waiting_on_hospital"})
        assert waiting.json()["status"] == "waiting_on_hospital"
        unchanged = op.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "waiting_on_hospital"})
        assert unchanged.status_code == 409 and unchanged.json() == {"detail": "support_status_unchanged"}
        bad = op.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "done"})
        assert bad.status_code == 422 and bad.json() == {"detail": "invalid_support_status"}

        # another operator (an operator_admin) may work the same ticket: any active operator may
        closed = a1.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "closed"})
        assert closed.status_code == 200 and closed.json()["status"] == "closed"
        refused = op.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": "one more thing"})
        assert refused.status_code == 409 and refused.json() == {"detail": "support_ticket_closed"}

        # the thread records who and when, in order
        thread = stack.su.execute(
            "SELECT kind, from_status, to_status, author_kind, author_operator_id FROM support_ticket_messages WHERE ticket_id = %s "
            "ORDER BY created_at, message_id",
            (ticket,),
        ).fetchall()
        assert [(r[0], r[1], r[2]) for r in thread] == [
            ("status_change", "open", "in_progress"),
            ("reply", None, None),
            ("status_change", "in_progress", "waiting_on_hospital"),
            ("status_change", "waiting_on_hospital", "closed"),
        ]
        assert thread[-1][4] == a1.operator_id and all(r[3] == "geper" for r in thread)

        # every act is audited, in the hospital's trail, as the platform operator, naming the ticket and holding no ticket text
        expected = {
            "support_ticket_viewed": 1,
            "support_attachment_read": 1,
            "support_ticket_assigned": 1,
            "support_ticket_replied": 1,
            "support_ticket_status_changed": 3,
        }
        for action, count in expected.items():
            rows = audit_for(stack.su, action, since)
            assert len(rows) == count, (action, rows)
            for row in rows:
                assert row[1] == org and row[3] == "PlatformOperator" and row[5] == "support_ticket"
                assert row[6] == str(ticket) and row[7] == "success"
                assert row[8]["actor_kind"] == "platform_operator"
        assert audit_for(stack.su, "support_attachment_read", since)[0][8]["size_bytes"] == len(PNG)
        assert [r[8]["to"] for r in audit_for(stack.su, "support_ticket_status_changed", since)] == [
            "in_progress",
            "waiting_on_hospital",
            "closed",
        ]
        assert marker not in audit_text(stack.su, since)  # neither subject, description, reply nor file name

    def test_refusals(self, stack, cast):
        *_, op = cast
        _org, ticket, _ = seed_ticket(stack.su)
        assert op.client.get(f"/platform/support/tickets/{uuid.uuid4()}").status_code == 404
        assert op.client.get(f"/platform/support/tickets/{ticket}/attachment").status_code == 404  # this one has none
        assert op.client.get("/platform/support/tickets/not-a-uuid").status_code == 422
        assert op.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": ""}).status_code == 422
        assert (
            op.client.post(
                f"/platform/support/tickets/{ticket}/replies", json={"body": "x", "org_id": str(uuid.uuid4())}
            ).status_code
            == 422
        )
        blank = op.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": "   "})
        assert blank.status_code == 422 and blank.json() == {"detail": "invalid_support_reply"}
        anonymous = stack.new_client()
        for response in (
            anonymous.get("/platform/support/tickets"),
            anonymous.get(f"/platform/support/tickets/{ticket}"),
            anonymous.post(f"/platform/support/tickets/{ticket}/status", json={"status": "resolved"}),
        ):
            assert response.status_code == 401
        anonymous.close()
        assert (
            stack.su.execute("SELECT status FROM support_tickets WHERE ticket_id = %s", (ticket,)).fetchone()[0]
            == "open"
        )

    def test_geper_replies_and_status_changes_email_the_raiser_with_no_ticket_text(self, stack, cast, monkeypatch):
        from clinical import support_mail as sm

        sent = []
        for key, value in {"HOST": "smtp.example.org", "USER": "bot@example.org", "PASSWORD": "x"}.items():
            monkeypatch.setenv(f"CLINICAL_SMTP_{key}", value)
        monkeypatch.setattr(sm, "_deliver", lambda to, subject, body: sent.append((to, subject, body)))
        monkeypatch.setattr(sm, "_BACKGROUND", False)
        *_, op = cast
        _org, ticket, marker = seed_ticket(stack.su)
        raiser = stack.su.execute(
            "SELECT u.email FROM support_tickets t JOIN users u ON u.org_id = t.org_id AND u.user_id = t.created_by WHERE t.ticket_id = %s",
            (ticket,),
        ).fetchone()[0]

        read = op.client.get(f"/platform/support/tickets/{ticket}")
        assigned = op.client.post(f"/platform/support/tickets/{ticket}/assignment", json={"assignee_id": str(op.operator_id)})
        moving = op.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "in_progress"})
        assert read.status_code == assigned.status_code == moving.status_code == 200
        assert sent == []  # reading, assigning and `in_progress` tell nobody
        for response in (read, assigned, moving):
            assert "notify_email" not in response.json() and raiser not in response.text

        replied = op.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": f"Fixed on our side {marker}"})
        waiting = op.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "waiting_on_hospital"})
        resolved = op.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "resolved"})
        assert replied.status_code == waiting.status_code == resolved.status_code == 200
        assert "notify_email" not in resolved.json()
        assert [to for to, _, _ in sent] == [raiser] * 3
        for _, subject, body in sent:
            assert "Fixed on our side" not in body and f"Nothing shows {marker}" not in body
            assert sm.reference(ticket) in subject

        stack.su.execute(
            "UPDATE users SET disabled = TRUE WHERE (org_id, user_id) = (SELECT org_id, created_by FROM support_tickets WHERE ticket_id = %s)",
            (ticket,),
        )
        del sent[:]
        assert op.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "closed"}).status_code == 200
        assert sent == []  # a disabled account is not emailed


def seed_grant(su, org, ticket, *, hours=4):
    """SETUP ONLY: the hospital's Administrator allows support access on the ticket (as the hospital's API writes it)."""
    admin = su.execute("SELECT created_by FROM support_tickets WHERE ticket_id = %s", (ticket,)).fetchone()[0]
    return su.execute(
        "INSERT INTO support_access_grants (org_id, ticket_id, granted_by, granted_by_name, granted_at, expires_at) "
        "VALUES (%s, %s, %s, 'Dr Admin', now(), now() + %s * interval '1 hour') RETURNING grant_id",
        (org, ticket, admin, hours),
    ).fetchone()[0]


ACCESS_READS = ("settings", "users", "errors")
#: every table that holds or points at patient data; the support-access functions must not name any of them
PATIENT_TABLES = ("patients", "reports", "samples", "orders", "consents", "sequencing_runs", "genomic_result_documents")


class TestSupportAccess:
    def test_without_a_grant_every_read_is_refused(self, stack, cast):
        *_, op = cast
        _org, ticket, _ = seed_ticket(stack.su)
        since = last_log_id(stack.su)
        assert op.client.get(f"/platform/support/tickets/{ticket}").json()["support_access"] is None
        for read in ACCESS_READS:
            refused = op.client.get(f"/platform/support/tickets/{ticket}/access/{read}")
            assert refused.status_code == 403 and refused.json() == {"detail": "support_access_not_granted"}, (read, refused.text)
        assert op.client.get(f"/platform/support/tickets/{uuid.uuid4()}/access/users").status_code == 404
        assert not [r for r in audit_for(stack.su, since=since) if r[4].startswith("support_access_")]

    def test_with_a_grant_the_three_reads_answer_and_each_is_audited_in_the_hospitals_trail(self, stack, cast):
        *_, op = cast
        org, ticket, _ = seed_ticket(stack.su)
        grant = seed_grant(stack.su, org, ticket)
        since = last_log_id(stack.su)

        shown = op.client.get(f"/platform/support/tickets/{ticket}").json()["support_access"]
        assert shown["grant_id"] == str(grant) and shown["granted_by_name"] == "Dr Admin"
        settings = op.client.get(f"/platform/support/tickets/{ticket}/access/settings")
        assert settings.status_code == 200 and settings.json()["org_id"] == str(org), settings.text
        users = op.client.get(f"/platform/support/tickets/{ticket}/access/users")
        assert users.status_code == 200, users.text
        listed = users.json()["users"]
        assert listed and all(u for u in listed)
        assert not [k for u in listed for k in u if "hash" in k or "secret" in k or "token" in k]
        assert "password_hash" not in users.text and "totp_secret" not in users.text
        errors = op.client.get(f"/platform/support/tickets/{ticket}/access/errors?days=30&limit=5")
        assert errors.status_code == 200, errors.text
        for row in errors.json()["errors"]:
            assert set(row) == {"timestamp", "action", "resource_type", "outcome", "actor_role"}  # no record id, details or address
        assert op.client.get(f"/platform/support/tickets/{ticket}/access/errors?days=31").status_code == 422

        for action in ("support_access_settings_read", "support_access_users_read", "support_access_errors_read"):
            rows = audit_for(stack.su, action, since)
            assert len(rows) == 1, (action, rows)
            row = rows[0]
            assert row[1] == org and row[2] == op.operator_id and row[3] == "PlatformOperator"
            assert row[5] == "support_ticket" and row[6] == str(ticket) and row[7] == "success"
            assert row[8] == {"actor_kind": "platform_operator", "grant_id": str(grant)}

    def test_a_grant_reaches_only_its_own_hospital(self, stack, cast):
        *_, op = cast
        org_a, ticket_a, _ = seed_ticket(stack.su)
        org_b, _ticket_b, _ = seed_ticket(stack.su)
        seed_grant(stack.su, org_a, ticket_a)
        settings = op.client.get(f"/platform/support/tickets/{ticket_a}/access/settings").json()
        assert settings["org_id"] == str(org_a) != str(org_b)
        emails_b = {
            r[0] for r in stack.su.execute("SELECT email FROM users WHERE org_id = %s", (org_b,)).fetchall()
        }
        users = op.client.get(f"/platform/support/tickets/{ticket_a}/access/users").json()["users"]
        assert emails_b and not emails_b & {u["email"] for u in users}

    def test_an_expired_grant_is_refused(self, stack, cast):
        *_, op = cast
        org, ticket, _ = seed_ticket(stack.su)
        grant = seed_grant(stack.su, org, ticket, hours=1)
        assert op.client.get(f"/platform/support/tickets/{ticket}/access/settings").status_code == 200
        stack.su.execute(
            "UPDATE support_access_grants SET granted_at = granted_at - interval '2 hours', expires_at = expires_at - interval '2 hours' "
            "WHERE grant_id = %s",
            (grant,),
        )
        refused = op.client.get(f"/platform/support/tickets/{ticket}/access/settings")
        assert refused.status_code == 403 and refused.json() == {"detail": "support_access_not_granted"}
        assert op.client.get(f"/platform/support/tickets/{ticket}").json()["support_access"] is None

    def test_a_revoked_grant_is_refused(self, stack, cast):
        *_, op = cast
        org, ticket, _ = seed_ticket(stack.su)
        grant = seed_grant(stack.su, org, ticket)
        assert op.client.get(f"/platform/support/tickets/{ticket}/access/users").status_code == 200
        stack.su.execute(
            "UPDATE support_access_grants SET ended_at = now(), ended_by_kind = 'hospital', end_reason = 'revoked' WHERE grant_id = %s",
            (grant,),
        )
        assert op.client.get(f"/platform/support/tickets/{ticket}/access/users").status_code == 403

    def test_closing_the_ticket_ends_the_grant(self, stack, cast):
        *_, op = cast
        org, ticket, _ = seed_ticket(stack.su)
        grant = seed_grant(stack.su, org, ticket)
        assert op.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "closed"}).status_code == 200
        ended = stack.su.execute(
            "SELECT ended_at IS NOT NULL, ended_by_kind, end_reason FROM support_access_grants WHERE grant_id = %s", (grant,)
        ).fetchone()
        assert tuple(ended) == (True, "geper", "ticket_closed")
        assert op.client.get(f"/platform/support/tickets/{ticket}/access/errors").status_code == 403

    def test_a_grant_longer_than_a_day_is_refused_by_the_database(self, stack):
        org, ticket, _ = seed_ticket(stack.su)
        with pytest.raises(Exception) as caught:
            seed_grant(stack.su, org, ticket, hours=25)
        assert getattr(caught.value, "sqlstate", None) == "23514"

    def test_patient_data_is_never_reachable(self, stack):
        # the platform role holds no privilege on any patient table, nor on the grants themselves
        for table in PATIENT_TABLES + ("users", "audit_log", "support_access_grants"):
            if stack.su.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is None:
                continue
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                held = stack.su.execute("SELECT has_table_privilege(%s, %s, %s)", (PLATFORM, table, privilege)).fetchone()[0]
                assert held is False, (table, privilege)
        # the definer functions that run with the owner's rights read only the organisation, its users and roles, and its audit rows
        sources = stack.su.execute(
            "SELECT proname, prosrc FROM pg_proc WHERE proname LIKE 'platform_support_access_%' OR proname = '_support_access_grant'"
        ).fetchall()
        assert {r[0] for r in sources} == {
            "platform_support_access_settings",
            "platform_support_access_users",
            "platform_support_access_errors",
            "_support_access_grant",
        }
        for name, source in sources:
            named = set(re.findall(r"public\.([a-z_]+)", source))
            assert not named & set(PATIENT_TABLES), (name, named)
            assert named <= {
                "_platform_operator",
                "_platform_operator_may",  # migration 0054: the role gate
                "_platform_role_allows",
                "_support_access_grant",
                "_platform_audit",
                "support_tickets",
                "support_access_grants",
                "organisations",
                "users",
                "role_assignments",
                "audit_log",
            }, (name, named)
        # and the console's access routes are exactly the three reads, none of them a write
        from clinical.platform_endpoints import router

        access_routes = sorted(
            (sorted(r.methods), r.path) for r in router.routes if "/access" in getattr(r, "path", "")
        )
        assert access_routes == [
            (["GET"], "/platform/support/tickets/{ticket_id}/access/errors"),
            (["GET"], "/platform/support/tickets/{ticket_id}/access/settings"),
            (["GET"], "/platform/support/tickets/{ticket_id}/access/users"),
        ], access_routes

    def test_the_hospital_role_cannot_call_the_access_functions(self, stack):
        for signature in (
            "platform_support_access_settings(uuid)",
            "platform_support_access_users(uuid)",
            "platform_support_access_errors(uuid,integer,integer)",
            "_support_access_grant(uuid)",
        ):
            assert stack.su.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (WEB, signature)).fetchone()[0] is False
        assert stack.su.execute("SELECT has_function_privilege(%s, '_support_access_grant(uuid)', 'EXECUTE')", (PLATFORM,)).fetchone()[0] is False


class TestThePlatformRole:
    def test_no_table_privilege_on_any_support_table(self, stack):
        for table in TABLES:
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                held = stack.su.execute(
                    "SELECT has_table_privilege(%s, %s, %s)", (PLATFORM, table, privilege)
                ).fetchone()[0]
                assert held is False, (table, privilege)
        with login_as(PLATFORM) as conn:
            with pytest.raises(Exception) as caught:
                conn.execute("SELECT count(*) FROM support_tickets").fetchone()
            assert getattr(caught.value, "sqlstate", None) == "42501"

    def test_an_unbound_platform_connection_is_refused_by_the_functions(self, stack):
        _org, ticket, _ = seed_ticket(stack.su)
        with login_as(PLATFORM) as conn:
            with pytest.raises(Exception) as caught:
                conn.execute("SELECT public.platform_support_get(%s)", (ticket,)).fetchone()
            assert getattr(caught.value, "sqlstate", None) == "42501"

    def test_the_hospital_role_cannot_call_the_platform_functions(self, stack):
        for signature in (
            "platform_support_list(text,uuid,uuid,boolean,integer,integer)",
            "platform_support_get(uuid)",
            "platform_support_attachment(uuid)",
            "platform_support_assign(uuid,uuid)",
            "platform_support_reply(uuid,text)",
            "platform_support_set_status(uuid,text)",
            "_support_ticket_view(uuid)",
            "_support_lock(uuid)",
        ):
            assert (
                stack.su.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (WEB, signature)).fetchone()[0]
                is False
            ), signature
        assert (
            stack.su.execute(
                "SELECT has_function_privilege(%s, '_support_ticket_view(uuid)', 'EXECUTE')", (PLATFORM,)
            ).fetchone()[0]
            is False
        )


class TestSoma:
    """Soma for support staff (clinical/support_soma.py): the three routes read the ticket through the operator's own session, write the
    usual read audit row, never write a message, and need a signed-in operator. The model is off here (no SUPPORT_SOMA_OLLAMA_URL)."""

    def test_summary_similar_and_draft_write_nothing(self, stack, cast, monkeypatch):
        *_, op = cast
        monkeypatch.delenv("SUPPORT_SOMA_OLLAMA_URL", raising=False)
        org, ticket, marker = seed_ticket(stack.su)
        _, solved, _ = seed_ticket(stack.su, org, status="resolved", marker=f"{marker}-old")
        since = last_log_id(stack.su)

        summary = op.client.post(f"/platform/support/tickets/{ticket}/soma/summary")
        assert summary.status_code == 200, summary.text
        # the model is off: the summary is the ticket's own words, redacted (a random marker can look like a record number, so it is not checked)
        assert summary.json()["used_model"] is False and summary.json()["summary"].startswith("The hospital asked: Nothing shows")

        similar = op.client.get(f"/platform/support/tickets/{ticket}/soma/similar")
        assert similar.status_code == 200, similar.text
        found = similar.json()["tickets"]
        assert [t["ticket_id"] for t in found][:1] == [str(solved)] and found[0]["same_hospital"] is True
        assert str(ticket) not in [t["ticket_id"] for t in found]

        draft = op.client.post(f"/platform/support/tickets/{ticket}/soma/reply-draft")
        assert draft.status_code == 200, draft.text
        assert set(draft.json()) == {"draft", "sources", "used_model", "reason"}

        assert stack.su.execute("SELECT count(*) FROM support_ticket_messages WHERE ticket_id = %s", (ticket,)).fetchone()[0] == 0
        assert audit_for(stack.su, since=since)  # each read of the ticket is audited, as an ordinary open is

    def test_needs_a_signed_in_operator_and_a_real_ticket(self, stack, cast):
        *_, op = cast
        _, ticket, _ = seed_ticket(stack.su)
        anonymous = stack.new_client()
        assert anonymous.post(f"/platform/support/tickets/{ticket}/soma/summary").status_code == 401
        assert anonymous.get(f"/platform/support/tickets/{ticket}/soma/similar").status_code == 401
        missing = op.client.post(f"/platform/support/tickets/{uuid.uuid4()}/soma/reply-draft")
        assert missing.status_code == 404


class TestSomaRoles:
    """Migration 0054: a support viewer may read Soma's summary and similar tickets, but not ask for a draft reply."""

    def test_a_viewer_reads_but_cannot_draft(self, stack, cast):
        a1, a2, _ = cast
        viewer = stack.operator(a1, a2, "soma-viewer", role="support_viewer")
        _, ticket, _ = seed_ticket(stack.su)
        assert viewer.client.post(f"/platform/support/tickets/{ticket}/soma/summary").status_code == 200
        assert viewer.client.get(f"/platform/support/tickets/{ticket}/soma/similar").status_code == 200
        refused = viewer.client.post(f"/platform/support/tickets/{ticket}/soma/reply-draft")
        assert refused.status_code == 403 and refused.json() == {"detail": "role_not_permitted"}
