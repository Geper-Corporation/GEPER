"""
ASK AN ADMINISTRATOR (migration 0052, clinical/staff_requests.py, clinical/staff_request_endpoints.py).

Part A (no database): the rules and the emails (who hears what; never the text).

Part B (the REAL app over a REAL scratch database): any member of staff sees who their Administrators are and asks them; they see only
their own requests; an Administrator sees, answers, resolves and hands a request on to GEPER as a support ticket; one organisation never
sees another's; nothing a request says reaches the audit trail.
"""

# ruff: noqa: F811  (the repo idiom: fixtures are imported by name and requested by parameter)
from __future__ import annotations

import uuid

from clinical import staff_request_mail as mail
from clinical import staff_requests as sr

# ── A. no database ───────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_every_refusal_code_has_a_fixed_message():
    assert set(sr.MESSAGES) >= sr.BAD_REQUEST_CODES
    for code, message in sr.MESSAGES.items():
        assert message and "{" not in message, code
    assert set(sr.CATEGORY_LABELS) == set(sr.CATEGORIES)


def test_the_reply_moves_the_request_to_the_other_side():
    assert sr.status_after_reply("open", True) == "answered"
    assert sr.status_after_reply("answered", True) is None
    assert sr.status_after_reply("resolved", True) == "answered"
    assert sr.status_after_reply("answered", False) == "open"
    assert sr.status_after_reply("resolved", False) == "open"
    assert sr.status_after_reply("open", False) is None


def test_the_emails_name_the_request_and_never_carry_its_text():
    request = {
        "request_id": uuid.uuid4(),
        "subject": "Cannot see the worklist\nBcc: evil@x.test",
        "body": "SECRET BODY TEXT",
        "status": "open",
        "created_by_name": "Asha Rao",
        "organisation_name": "City Hospital",
        "notify_email": "asha@hospital.test",
        "notify_admins": ["admin@hospital.test", "ADMIN@hospital.test", "bad\naddress@x.test", "other@hospital.test"],
        "messages": [{"body": "SECRET REPLY"}],
    }
    subject, body = mail.compose(mail.CREATED, request, {})
    assert sr.reference(request["request_id"]) in subject and "\n" not in subject
    assert "SECRET" not in body and "Cannot see the worklist Bcc" in body and "City Hospital" in body
    assert sr.PATIENT_DATA_WARNING in body
    assert mail.recipients(mail.CREATED, request) == ["admin@hospital.test", "other@hospital.test"]
    assert mail.recipients(mail.SENDER_REPLIED, request) == ["admin@hospital.test", "other@hospital.test"]
    for event in (mail.ADMIN_REPLIED, mail.ADMIN_RESOLVED, mail.ESCALATED):
        assert mail.recipients(event, request) == ["asha@hospital.test"]
    assert mail.recipients(mail.ADMIN_REPLIED, {**request, "notify_email": None}) == []
    assert mail.strip_notice_fields(request).keys().isdisjoint({"notify_email", "notify_admins"})
    assert mail.notify(mail.CREATED, request) == 0  # mail is not configured in a test run: nothing is sent, nothing fails


# ── B. the real app ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

from clinical.tests.onb_http_support import (  # noqa: E402,F401  (fixtures)
    COOKIE,
    Hospital,
    app_env,
    env,
    make_client,
)

IP = "203.0.113.91"
NON_ADMIN_ROLES = ("Orderer", "Approver", "Lab technician", "Auditor", "Interpreter")


def _client(make_client, session):
    client = make_client(IP)
    client.cookies.set(COOKIE, str(session.token or session.session_id))
    return client


def _ask(client, marker, **over):
    body = {"subject": f"Need report access {marker}", "category": "access", "body": f"I cannot open reports. {marker}", **over}
    response = client.post("/help/requests", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _named(env, user, name):
    env.conn.execute("UPDATE users SET full_name = %s WHERE user_id = %s", (name, user))
    env.conn.commit()


class TestWhoToAsk:
    def test_every_role_sees_the_administrators_name_and_address_only(self, env, make_client):
        hospital = Hospital(env)
        _named(env, hospital.admin, "Dr Meera Admin")
        second, second_email, _s, _sess = hospital.staff("Administrator")
        _named(env, second, "Ravi Second")
        gone, _gone_email, _s2, _sess2 = hospital.staff("Administrator")
        env.conn.execute("UPDATE users SET disabled = true WHERE user_id = %s", (gone,))
        env.conn.commit()
        for role in NON_ADMIN_ROLES:
            _u, _e, _x, session = hospital.staff(role)
            response = _client(make_client, session).get("/help/administrators")
            assert response.status_code == 200, (role, response.text)
            body = response.json()
            assert body["administrators"] == [
                {"name": "Dr Meera Admin", "email": hospital.admin_email},
                {"name": "Ravi Second", "email": second_email},
            ], role
            assert body["you_are_administrator"] is False
            assert [c["value"] for c in body["categories"]] == list(sr.CATEGORIES)
            assert body["patient_data_warning"] == sr.PATIENT_DATA_WARNING
        # an Administrator is told they are one, and is not listed to themselves
        mine = _client(make_client, hospital.session).get("/help/administrators").json()
        assert mine["you_are_administrator"] is True
        assert [a["email"] for a in mine["administrators"]] == [second_email]

    def test_another_organisations_administrators_are_never_listed(self, env, make_client):
        a, b = Hospital(env, "Hospital A"), Hospital(env, "Hospital B")
        _u, _e, _x, session = a.staff("Orderer")
        emails = [x["email"] for x in _client(make_client, session).get("/help/administrators").json()["administrators"]]
        assert a.admin_email in emails and b.admin_email not in emails

    def test_without_a_session_it_is_401(self, make_client):
        assert make_client(IP).get("/help/administrators").status_code == 401


class TestAskAndAnswer:
    def test_the_whole_conversation(self, env, make_client):
        hospital = Hospital(env)
        user, _email, _secret, session = hospital.staff("Lab technician")
        _named(env, user, "Tara Tech")
        staff = _client(make_client, session)
        admin = _client(make_client, hospital.session)
        marker = uuid.uuid4().hex
        since = env.last_log()

        created = _ask(staff, marker)
        rid = created["request_id"]
        assert created["status"] == "open" and created["created_by_name"] == "Tara Tech" and created["messages"] == []
        assert created["reference"] == "REQ-" + rid.replace("-", "")[:8].upper()
        assert created["can_escalate"] is False and created["patient_data_warning"] == sr.PATIENT_DATA_WARNING
        assert "notify_email" not in created and "notify_admins" not in created

        listed = staff.get("/help/requests")
        assert listed.status_code == 200, listed.text
        assert [r["request_id"] for r in listed.json()["requests"]] == [rid]
        inbox = admin.get("/admin/staff-requests").json()["requests"]
        assert rid in [r["request_id"] for r in inbox]
        assert admin.get(f"/admin/staff-requests/{rid}").json()["can_escalate"] is True

        answered = admin.post(f"/admin/staff-requests/{rid}/replies", json={"body": f"Done, try again {marker}"})
        assert answered.status_code == 200 and answered.json()["status"] == "answered"
        reply, change = answered.json()["messages"]
        assert reply["author_side"] == "administrator" and reply["kind"] == "reply"
        assert (change["from_status"], change["to_status"]) == ("open", "answered")

        back = staff.post(f"/help/requests/{rid}/replies", json={"body": "Still blank"})
        assert back.status_code == 200 and back.json()["status"] == "open"
        assert back.json()["messages"][-2]["author"] == "Tara Tech"

        resolved = staff.post(f"/help/requests/{rid}/resolve")
        assert resolved.status_code == 200 and resolved.json()["status"] == "resolved" and not resolved.json()["can_resolve"]
        again = admin.post(f"/admin/staff-requests/{rid}/resolve")
        assert again.status_code == 409 and again.json()["code"] == sr.ALREADY_RESOLVED
        assert staff.get("/help/requests?status=resolved").json()["requests"][0]["request_id"] == rid
        bad = staff.get("/help/requests?status=nonsense")
        assert bad.status_code == 400 and bad.json()["code"] == sr.INVALID_STATUS

        for action in ("staff_request_created", "staff_request_answered", "staff_request_replied", "staff_request_resolved"):
            assert env.audit(hospital.org, action, since), action
        assert marker not in env.whole_audit_text()

    def test_validation_is_coded_and_echoes_nothing(self, env, make_client):
        hospital = Hospital(env)
        _u, _e, _x, session = hospital.staff("Orderer")
        staff = _client(make_client, session)
        cases = [
            ({"subject": " ", "category": "access", "body": "x"}, sr.INVALID_SUBJECT),
            ({"subject": "s" * 201, "category": "access", "body": "x"}, sr.INVALID_SUBJECT),
            ({"subject": "s", "category": "billing", "body": "x"}, sr.INVALID_CATEGORY),
            ({"subject": "s", "category": "access", "body": ""}, sr.INVALID_BODY),
            ({"subject": "s", "category": "access", "body": "b" * 5001}, sr.INVALID_BODY),
        ]
        for body, code in cases:
            response = staff.post("/help/requests", json=body)
            assert response.status_code == 400 and response.json() == {"detail": sr.MESSAGES[code], "code": code}, (body, response.text)
        foreign = str(uuid.uuid4())
        extra = staff.post("/help/requests", json={"subject": "s", "category": "access", "body": "b", "org_id": foreign})
        assert extra.status_code == 422 and foreign not in extra.text

    def test_an_organisation_with_no_other_administrator_refuses_the_request(self, env, make_client):
        hospital = Hospital(env)
        env.conn.execute("UPDATE users SET disabled = true WHERE user_id = %s", (hospital.admin,))
        env.conn.commit()
        _u, _e, _x, session = hospital.staff("Orderer")
        response = _client(make_client, session).post("/help/requests", json={"subject": "s", "category": "other", "body": "b"})
        assert response.status_code == 409 and response.json()["code"] == sr.NO_ADMINISTRATOR


class TestWhoSeesWhat:
    def test_a_member_of_staff_sees_only_their_own_requests(self, env, make_client):
        hospital = Hospital(env)
        _a, _e, _x, mine = hospital.staff("Orderer")
        _b, _e2, _x2, theirs = hospital.staff("Orderer")
        rid = _ask(_client(make_client, mine), "m")["request_id"]
        other = _client(make_client, theirs)
        assert rid not in [r["request_id"] for r in other.get("/help/requests").json()["requests"]]
        for call in (
            other.get(f"/help/requests/{rid}"),
            other.post(f"/help/requests/{rid}/replies", json={"body": "x"}),
            other.post(f"/help/requests/{rid}/resolve"),
            other.get("/help/requests/not-a-uuid"),
        ):
            assert call.status_code == 404, call.text

    def test_only_an_administrator_works_the_inbox(self, env, make_client):
        hospital = Hospital(env)
        _a, _e, _x, session = hospital.staff("Orderer")
        staff = _client(make_client, session)
        rid = _ask(staff, "x")["request_id"]
        for role in NON_ADMIN_ROLES:
            _u, _e3, _x3, s = hospital.staff(role)
            c = _client(make_client, s)
            calls = [
                c.get("/admin/staff-requests"),
                c.get(f"/admin/staff-requests/{rid}"),
                c.post(f"/admin/staff-requests/{rid}/replies", json={"body": "x"}),
                c.post(f"/admin/staff-requests/{rid}/resolve"),
                c.post(f"/admin/staff-requests/{rid}/escalate", json={}),
            ]
            assert [x.status_code for x in calls] == [403] * 5, (role, [x.text for x in calls])

    def test_another_organisations_request_is_not_found(self, env, make_client):
        a, b = Hospital(env, "Hospital A"), Hospital(env, "Hospital B")
        _u, _e, _x, session = a.staff("Orderer")
        rid = _ask(_client(make_client, session), "x")["request_id"]
        other_admin = _client(make_client, b.session)
        assert rid not in [r["request_id"] for r in other_admin.get("/admin/staff-requests").json()["requests"]]
        assert other_admin.get(f"/admin/staff-requests/{rid}").status_code == 404
        assert other_admin.post(f"/admin/staff-requests/{rid}/replies", json={"body": "x"}).status_code == 404


class TestHandOnToGeper:
    def test_an_administrator_raises_a_linked_support_ticket_once(self, env, make_client):
        hospital = Hospital(env)
        _u, _e, _x, session = hospital.staff("Interpreter")
        staff = _client(make_client, session)
        admin = _client(make_client, hospital.session)
        rid = _ask(staff, "x")["request_id"]
        ticket_body = {"subject": "Report list empty", "category": "reports", "priority": "high", "description": "Staff see no reports."}
        done = admin.post(f"/admin/staff-requests/{rid}/escalate", json=ticket_body)
        assert done.status_code == 200, done.text
        request, ticket = done.json()["request"], done.json()["ticket"]
        assert ticket["status"] == "open" and ticket["subject"] == "Report list empty"
        assert request["support_ticket"]["ticket_id"] == ticket["ticket_id"] and request["status"] == "answered"
        assert ticket["reference"] in request["messages"][0]["body"] and request["can_escalate"] is False
        # the sender sees the link; the ticket is the Administrator's own (GEPER never reads the request)
        mine = staff.get(f"/help/requests/{rid}").json()
        assert mine["support_ticket"]["reference"] == ticket["reference"]
        assert staff.get(f"/admin/support/tickets/{ticket['ticket_id']}").status_code == 403
        twice = admin.post(f"/admin/staff-requests/{rid}/escalate", json=ticket_body)
        assert twice.status_code == 409 and twice.json()["code"] == sr.ALREADY_ESCALATED

    def test_an_invalid_ticket_leaves_the_request_as_it_was(self, env, make_client):
        hospital = Hospital(env)
        _u, _e, _x, session = hospital.staff("Orderer")
        rid = _ask(_client(make_client, session), "x")["request_id"]
        admin = _client(make_client, hospital.session)
        bad = admin.post(
            f"/admin/staff-requests/{rid}/escalate", json={"subject": "s", "category": "nope", "priority": "high", "description": "d"}
        )
        assert bad.status_code == 400 and bad.json()["code"] == "invalid_support_category"
        view = admin.get(f"/admin/staff-requests/{rid}").json()
        assert view["support_ticket"] is None and view["status"] == "open" and view["messages"] == []
