"""
GEPER SUPPORT, GEPER'S SIDE (migration 0049's `platform_support_*` functions, clinical/platform_access.py, clinical/platform_endpoints.py
`/platform/support/...`, docs/onboarding/PLATFORM_OPERATOR_GUIDE.md "Support tickets").

Against the real platform app and a real scratch PostgreSQL with the real roles: an operator sees every hospital's tickets, reads one (audited),
downloads its attachment (audited), assigns it, replies as GEPER and moves its status (each audited with no ticket text); the refusals; and the
platform role reaches the tickets ONLY through the definer functions (no table privilege on any support table).

The hospital side is clinical/tests/test_support_tickets.py.
"""

from __future__ import annotations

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
    op = stack.operator(a1, a2, "asha")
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
