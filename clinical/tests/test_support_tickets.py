"""
GEPER SUPPORT, THE HOSPITAL SIDE (migration 0049, clinical/support_tickets.py, clinical/support_endpoints.py, docs/CLINICAL_DEPLOYMENT.md).

Part A (no database): the support-contact setting (default, validation, start-up refusal, /readyz, compose and .env example) and the
attachment rules.

Part B (the REAL app over a REAL scratch database): an Administrator raises, reads, lists, replies to, closes and reopens a ticket; any other
role is refused and the refusal is audited; one organisation never sees another's tickets; the attachment's size and type limits; the
reopen window; how a GEPER reply is shown to the hospital; and no ticket text in any audit row.

The platform side (GEPER's operators) is clinical/tests/test_support_platform.py.
"""

# ruff: noqa: F811  (the repo idiom: fixtures are imported by name and requested by parameter)
from __future__ import annotations

import base64
import datetime as _datetime
import pathlib
import subprocess
import sys
import uuid

import pytest

from clinical import support_tickets as st

ROOT = pathlib.Path(__file__).resolve().parents[2]
ENV = st.SUPPORT_EMAIL_ENV
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


# ── A1. the support contact setting ──────────────────────────────────────────────────────────────────────────────────────────────


def test_the_default_is_support_at_geper_in_and_there_is_no_phone():
    assert st.support_email({}) == "support@geper.in"
    assert st.support_email({ENV: "  "}) == "support@geper.in"
    assert st.support_email({ENV: "Help@Example.org"}) == "help@example.org"
    contact = st.contact({})
    assert contact["email"] == "support@geper.in"
    assert not [k for k in contact if "phone" in k or "mobile" in k or "tel" in k]
    assert contact["patient_data_warning"] == "Do not include patient names, MRNs, dates of birth or report contents."


@pytest.mark.parametrize(
    "bad",
    [
        "not-an-address",
        "a@b",
        "two@one.in, three@one.in",
        "Name <support@geper.in>",
        "a..b@geper.in",
        "x@" + "y" * 260 + ".in",
    ],
)
def test_an_invalid_support_email_is_a_named_problem(bad):
    found = st.configuration_problems({ENV: bad})
    assert found and all(p.startswith(ENV) for p in found), found
    with pytest.raises(st.SupportConfigError) as caught:
        st.require_valid_configuration({ENV: bad})
    assert ENV in str(caught.value) and "Refusing to start" in str(caught.value)
    assert bad not in str(caught.value)  # the value is never echoed


@pytest.mark.parametrize("good", ["", "support@geper.in", "help.desk+lab@hospital.example.org"])
def test_a_valid_or_empty_support_email_is_accepted(good):
    assert st.configuration_problems({ENV: good}) == []
    st.require_valid_configuration({ENV: good})


def _import_app(value):
    return subprocess.run(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, %r); import clinical.app" % str(ROOT)],
        env={"PATH": "/usr/bin:/bin", ENV: value, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_the_service_refuses_to_start_on_an_invalid_support_email():
    done = _import_app("not-an-address")
    assert done.returncode != 0
    assert "SupportConfigError" in done.stderr and ENV in done.stderr, done.stderr[-600:]
    assert _import_app("support@geper.in").returncode == 0


def test_readyz_fails_by_name_on_an_invalid_support_email(monkeypatch):
    from fastapi.testclient import TestClient

    from clinical.app import app

    monkeypatch.delenv("CLINICAL_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("CLINICAL_STAFF_SETUP_NETWORKS", raising=False)
    monkeypatch.setenv(ENV, "not-an-address")
    response = TestClient(app).get("/readyz")
    assert response.status_code == 503
    assert response.json()["reason"] == "support_email_invalid", response.json()


def test_the_compose_file_and_env_example_carry_the_setting():
    import yaml

    compose = yaml.safe_load((ROOT / "docker-compose.clinical.yml").read_text(encoding="utf-8"))
    for name, service in compose["services"].items():
        environment = service.get("environment") or {}
        if name in ("clinical-api", "clinical-platform"):
            assert environment[ENV] == "${CLINICAL_SUPPORT_EMAIL:-}"
            for other in ("CLINICAL_SUPPORT_MAIL_FROM", "CLINICAL_SUPPORT_CONSOLE_URL", "CLINICAL_STAFF_CONSOLE_URL"):
                assert environment[other] == "${%s:-}" % other, (name, other)
        else:
            assert ENV not in environment, name
    example = (ROOT / ".env.clinical.example").read_text(encoding="utf-8")
    assert f"# {ENV}=support@geper.in" in example


# ── A2. the attachment rules ─────────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_support_access_length_and_the_offline_switch():
    assert st.access_hours({}) == 4 and st.access_hours({st.ACCESS_HOURS_ENV: "8"}) == 8
    assert st.access_hours({st.ACCESS_HOURS_ENV: "25"}) == 4  # invalid: the default (and a named problem below)
    assert st.tickets_enabled({}) is True and st.tickets_enabled({st.TICKETS_ENV: "on"}) is True
    assert st.tickets_enabled({st.TICKETS_ENV: "off"}) is False and st.tickets_enabled({st.TICKETS_ENV: "OFF "}) is False
    for bad in ("0", "25", "two", "-1", "4.5"):
        found = st.configuration_problems({st.ACCESS_HOURS_ENV: bad})
        assert found and found[0].startswith(st.ACCESS_HOURS_ENV), bad
    assert st.configuration_problems({st.TICKETS_ENV: "maybe"})[0].startswith(st.TICKETS_ENV)
    assert st.configuration_problems({st.ACCESS_HOURS_ENV: "24", st.TICKETS_ENV: "off"}) == []
    contact = st.contact({st.TICKETS_ENV: "off"})
    assert contact["tickets_enabled"] is False and contact["email"] == "support@geper.in"
    assert contact["support_access_default_hours"] == 4 and contact["support_access_max_hours"] == 24


def test_the_attachment_rules():
    assert st.attachment_problem("image/png", PNG) is None
    assert st.attachment_problem("image/jpeg", JPEG) is None
    assert st.attachment_problem("text/plain", "log line é\n".encode("utf-8")) is None
    assert (
        st.attachment_problem("image/png", JPEG) == st.ATTACHMENT_TYPE_REFUSED
    )  # the bytes must match the declared type
    assert st.attachment_problem("image/jpeg", b"MZ\x90\x00 an executable") == st.ATTACHMENT_TYPE_REFUSED
    assert st.attachment_problem("text/plain", b"\xff\xfe not utf-8") == st.ATTACHMENT_TYPE_REFUSED
    assert st.attachment_problem("text/plain", b"a\x00b") == st.ATTACHMENT_TYPE_REFUSED
    assert st.attachment_problem("application/pdf", b"%PDF-1.7") == st.ATTACHMENT_TYPE_REFUSED
    assert st.attachment_problem("image/png", PNG + b"\x00" * st.ATTACHMENT_MAX_BYTES) == st.ATTACHMENT_TOO_LARGE
    assert st.attachment_problem("text/plain", b"x" * st.ATTACHMENT_MAX_BYTES) is None  # exactly 2 MB is allowed
    assert st.attachment_problem("text/plain", b"") == st.INVALID_ATTACHMENT


def test_every_refusal_code_has_a_fixed_message_and_a_status():
    assert set(st.MESSAGES) >= st.BAD_REQUEST_CODES
    for code, message in st.MESSAGES.items():
        assert message and "{" not in message, code


# ── B. the real app ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

from clinical.tests.onb_http_support import (  # noqa: E402,F401  (fixtures)
    COOKIE,
    Hospital,
    app_env,
    env,
    make_client,
)

IP = "203.0.113.90"


def _client(make_client, session):
    client = make_client(IP)
    client.cookies.set(COOKIE, str(session.token or session.session_id))
    return client


def _ticket_body(marker: str, **over):
    return {
        "subject": f"Reports page empty {marker}",
        "category": "reports",
        "priority": "high",
        "description": f"Since this morning the report list shows nothing. {marker}",
        **over,
    }


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _raise(client, marker, **over):
    response = client.post("/admin/support/tickets", json=_ticket_body(marker, **over))
    assert response.status_code == 201, response.text
    return response.json()


class TestTheAdministrator:
    def test_the_contact_route(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        since = env.last_log()
        response = client.get("/admin/support/contact")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["email"] == "support@geper.in"
        assert body["patient_data_warning"] == st.PATIENT_DATA_WARNING
        assert body["categories"] == list(st.CATEGORIES) and body["priorities"] == list(st.PRIORITIES)
        assert not [k for k in body if "phone" in k or "mobile" in k]
        rows = env.audit(hospital.org, "support_contact_read", since)
        assert rows and rows[-1][1] == hospital.admin and rows[-1][3] == "success"

    def test_raise_read_list_reply_close_and_reopen(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        marker = uuid.uuid4().hex
        since = env.last_log()

        created = _raise(client, marker)
        assert created["status"] == "open" and created["category"] == "reports" and created["priority"] == "high"
        assert created["patient_data_warning"] == st.PATIENT_DATA_WARNING
        assert (
            created["created_by"] == str(hospital.admin) and created["attachment"] is None and created["messages"] == []
        )
        assert created["reference"] == "GS-" + created["ticket_id"].replace("-", "")[:8].upper()
        assert created["can_reply"] and created["can_close"] and not created["can_reopen"]
        ticket = created["ticket_id"]

        listed = client.get("/admin/support/tickets").json()["tickets"]
        assert [t["ticket_id"] for t in listed if t["ticket_id"] == ticket] == [ticket]
        assert ticket not in [
            t["ticket_id"] for t in client.get("/admin/support/tickets?status=closed").json()["tickets"]
        ]
        bad_filter = client.get("/admin/support/tickets?status=nonsense")
        assert bad_filter.status_code == 400 and bad_filter.json()["code"] == st.INVALID_STATUS

        read = client.get(f"/admin/support/tickets/{ticket}")
        assert read.status_code == 200 and read.json()["description"].endswith(marker)

        replied = client.post(f"/admin/support/tickets/{ticket}/replies", json={"body": f"More detail {marker}"})
        assert replied.status_code == 200, replied.text
        [message] = replied.json()["messages"]
        assert message["kind"] == "reply" and message["author_kind"] == "hospital" and message["body"].endswith(marker)

        closed = client.post(f"/admin/support/tickets/{ticket}/close")
        assert closed.status_code == 200 and closed.json()["status"] == "closed"
        assert closed.json()["can_reopen"] and not closed.json()["can_reply"]
        change = closed.json()["messages"][-1]
        assert (change["kind"], change["from_status"], change["to_status"]) == ("status_change", "open", "closed")
        again = client.post(f"/admin/support/tickets/{ticket}/close")
        assert again.status_code == 409 and again.json()["code"] == st.ALREADY_CLOSED

        refused = client.post(f"/admin/support/tickets/{ticket}/replies", json={"body": "hello?"})
        assert refused.status_code == 409 and refused.json()["code"] == st.NOT_OPEN

        reopened = client.post(f"/admin/support/tickets/{ticket}/reopen")
        assert reopened.status_code == 200 and reopened.json()["status"] == "open"
        not_reopenable = client.post(f"/admin/support/tickets/{ticket}/reopen")
        assert not_reopenable.status_code == 409 and not_reopenable.json()["code"] == st.NOT_REOPENABLE

        # who and when are recorded on the thread and on the ticket
        rows = env.rows(
            "SELECT kind, author_kind, author_user_id, from_status, to_status FROM support_ticket_messages WHERE ticket_id = %s "
            "ORDER BY created_at, message_id",
            (ticket,),
        )
        assert [r[0] for r in rows] == ["reply", "status_change", "status_change"]
        assert all(r[1] == "hospital" and r[2] == hospital.admin for r in rows)

        # every act is audited under the caller, naming the ticket, with no ticket text in it
        for action in (
            "support_ticket_created",
            "support_ticket_read",
            "support_ticket_replied",
            "support_ticket_closed",
            "support_ticket_reopened",
        ):
            found = env.audit(hospital.org, action, since)
            assert found and found[0][1] == hospital.admin and str(found[0][4]) == ticket, action
        created_row = env.audit(hospital.org, "support_ticket_created", since)[0]
        assert {"category": "reports", "priority": "high", "has_attachment": False}.items() <= (
            created_row[5] or {}
        ).items()
        assert env.audit(hospital.org, "support_tickets_list", since)
        assert marker not in env.whole_audit_text()

    def test_validation_is_coded_and_echoes_nothing(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        cases = [
            (_ticket_body("x", subject="   "), st.INVALID_SUBJECT),
            (_ticket_body("x", subject="s" * 201), st.INVALID_SUBJECT),
            (_ticket_body("x", category="billing"), st.INVALID_CATEGORY),
            (_ticket_body("x", priority="critical"), st.INVALID_PRIORITY),
            (_ticket_body("x", description=""), st.INVALID_DESCRIPTION),
            (_ticket_body("x", description="d" * 10001), st.INVALID_DESCRIPTION),
        ]
        for body, code in cases:
            response = client.post("/admin/support/tickets", json=body)
            assert response.status_code == 400 and response.json() == {"detail": st.MESSAGES[code], "code": code}, (
                code,
                response.text,
            )
        unknown_field = client.post(
            "/admin/support/tickets", json={**_ticket_body("secret-marker"), "org_id": str(uuid.uuid4())}
        )
        assert unknown_field.status_code == 422 and "secret-marker" not in unknown_field.text
        assert env.scalar("SELECT count(*) FROM support_tickets WHERE org_id = %s", (hospital.org,)) == 0

    def test_a_reply_while_geper_waits_hands_the_ticket_back_and_a_geper_author_is_shown_as_geper_support(
        self, env, make_client
    ):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        ticket = _raise(client, uuid.uuid4().hex)["ticket_id"]
        operator = uuid.uuid4()
        env.execute(
            "INSERT INTO platform_operators (operator_id, email, display_name, role, bootstrap_origin) VALUES (%s, %s, 'Asha', 'support_agent', TRUE)",
            (operator, f"op-{uuid.uuid4().hex[:8]}@platform.test"),
        )
        env.execute(
            "INSERT INTO support_ticket_messages (org_id, ticket_id, kind, body, author_kind, author_operator_id, author_name, created_at) "
            "VALUES (%s, %s, 'reply', 'Please send a screenshot.', 'geper', %s, 'Asha', now())",
            (hospital.org, ticket, operator),
        )
        env.execute(
            "UPDATE support_tickets SET status = 'waiting_on_hospital', assigned_operator_id = %s, assigned_name = 'Asha', assigned_at = now() "
            "WHERE ticket_id = %s",
            (operator, ticket),
        )
        view = client.get(f"/admin/support/tickets/{ticket}").json()
        geper = view["messages"][0]
        assert geper["author"] == "GEPER support (Asha)" and geper["author_kind"] == "geper"
        assert view["assigned_to"] == "GEPER support (Asha)"
        assert (
            str(operator) not in client.get(f"/admin/support/tickets/{ticket}").text
        )  # the operator's id never reaches the hospital

        replied = client.post(f"/admin/support/tickets/{ticket}/replies", json={"body": "Attached now."}).json()
        assert replied["status"] == "in_progress"  # assigned, so back to GEPER as in progress
        assert replied["messages"][-1]["to_status"] == "in_progress"

    def test_the_reopen_window(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        ticket = _raise(client, uuid.uuid4().hex)["ticket_id"]
        assert client.post(f"/admin/support/tickets/{ticket}/close").status_code == 200
        env.execute(
            "UPDATE support_tickets SET status_changed_at = status_changed_at - %s * interval '1 day' WHERE ticket_id = %s",
            (st.REOPEN_WINDOW_DAYS + 1, ticket),
        )
        late = client.post(f"/admin/support/tickets/{ticket}/reopen")
        assert late.status_code == 409 and late.json()["code"] == st.REOPEN_WINDOW_PASSED
        assert client.get(f"/admin/support/tickets/{ticket}").json()["can_reopen"] is False


class TestTheAttachment:
    def test_a_png_is_stored_and_downloaded_and_the_read_is_audited(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        marker = uuid.uuid4().hex
        since = env.last_log()
        created = _raise(
            client,
            marker,
            attachment={"file_name": f"screen {marker}.png", "content_type": "image/png", "content_base64": _b64(PNG)},
        )
        assert created["attachment"]["content_type"] == "image/png" and created["attachment"]["size_bytes"] == len(PNG)
        ticket = created["ticket_id"]
        download = client.get(f"/admin/support/tickets/{ticket}/attachment")
        assert download.status_code == 200 and download.content == PNG
        assert download.headers["content-type"].startswith("image/png")
        assert download.headers["x-content-type-options"] == "nosniff"
        assert download.headers["content-disposition"].startswith("attachment;")
        rows = env.audit(hospital.org, "support_attachment_read", since)
        assert (
            rows
            and str(rows[0][4]) == ticket
            and {"content_type": "image/png", "size_bytes": len(PNG)}.items() <= (rows[0][5] or {}).items()
        )
        assert env.audit(hospital.org, "support_ticket_created", since)[0][5]["has_attachment"] is True
        assert marker not in env.whole_audit_text()  # neither the file name nor the text

    def test_the_limits(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        cases = [
            (
                {
                    "file_name": "big.txt",
                    "content_type": "text/plain",
                    "content_base64": _b64(b"x" * (st.ATTACHMENT_MAX_BYTES + 1)),
                },
                st.ATTACHMENT_TOO_LARGE,
            ),
            (
                {"file_name": "fake.png", "content_type": "image/png", "content_base64": _b64(b"GIF89a....")},
                st.ATTACHMENT_TYPE_REFUSED,
            ),
            (
                {"file_name": "a.pdf", "content_type": "application/pdf", "content_base64": _b64(b"%PDF-1.7")},
                st.ATTACHMENT_TYPE_REFUSED,
            ),
            (
                {"file_name": "log.txt", "content_type": "text/plain", "content_base64": "not base64!!"},
                st.INVALID_ATTACHMENT,
            ),
            ({"file_name": "", "content_type": "text/plain", "content_base64": _b64(b"x")}, st.INVALID_ATTACHMENT),
        ]
        for attachment, code in cases:
            response = client.post("/admin/support/tickets", json=_ticket_body("x", attachment=attachment))
            assert response.status_code == 400 and response.json()["code"] == code, (code, response.text[:200])
        assert env.scalar("SELECT count(*) FROM support_tickets WHERE org_id = %s", (hospital.org,)) == 0
        no_file = _raise(client, "no-file")["ticket_id"]
        missing = client.get(f"/admin/support/tickets/{no_file}/attachment")
        assert missing.status_code == 404


class TestSupportAccess:
    """The Administrator lets GEPER support READ this hospital's settings, staff accounts and error log while it works one ticket. GEPER's
    side of the same grant (the reads themselves, and that patient data is never reachable) is in test_support_platform.py."""

    def test_grant_show_and_revoke_each_audited(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        ticket = _raise(client, uuid.uuid4().hex)
        assert ticket["support_access"] is None and ticket["can_grant_access"] is True
        since = env.last_log()

        granted = client.post(f"/admin/support/tickets/{ticket['ticket_id']}/access", json={})
        assert granted.status_code == 200, granted.text
        access = granted.json()["support_access"]
        assert access and granted.json()["can_grant_access"] is False
        length = _datetime.datetime.fromisoformat(access["expires_at"]) - _datetime.datetime.fromisoformat(access["granted_at"])
        assert length == _datetime.timedelta(hours=st.DEFAULT_ACCESS_HOURS)
        assert "granted_hours" not in granted.json()
        assert client.get(f"/admin/support/tickets/{ticket['ticket_id']}").json()["support_access"]["grant_id"] == access["grant_id"]
        row = env.audit(hospital.org, "support_access_granted", since)
        assert row and row[0][1] == hospital.admin and str(row[0][4]) == ticket["ticket_id"] and row[0][3] == "success"
        assert row[0][5] == {"grant_id": access["grant_id"], "hours": st.DEFAULT_ACCESS_HOURS} or (
            {"grant_id": access["grant_id"], "hours": st.DEFAULT_ACCESS_HOURS}.items() <= (row[0][5] or {}).items()
        )

        again = client.post(f"/admin/support/tickets/{ticket['ticket_id']}/access", json={"hours": 2})
        assert again.status_code == 409 and again.json()["code"] == st.ACCESS_ALREADY_GRANTED

        revoked = client.post(f"/admin/support/tickets/{ticket['ticket_id']}/access/revoke")
        assert revoked.status_code == 200 and revoked.json()["support_access"] is None and revoked.json()["can_grant_access"] is True
        ended = env.rows(
            "SELECT ended_by_kind, ended_by_user, end_reason FROM support_access_grants WHERE grant_id = %s", (access["grant_id"],)
        )
        assert [tuple(r) for r in ended] == [("hospital", hospital.admin, "revoked")]
        rows = env.audit(hospital.org, "support_access_revoked", since)
        assert rows and rows[0][1] == hospital.admin and (rows[0][5] or {}).get("grant_id") == access["grant_id"]
        nothing = client.post(f"/admin/support/tickets/{ticket['ticket_id']}/access/revoke")
        assert nothing.status_code == 409 and nothing.json()["code"] == st.ACCESS_NOT_ACTIVE

        shorter = client.post(f"/admin/support/tickets/{ticket['ticket_id']}/access", json={"hours": 2})
        assert shorter.status_code == 200, shorter.text
        span = shorter.json()["support_access"]
        assert _datetime.datetime.fromisoformat(span["expires_at"]) - _datetime.datetime.fromisoformat(
            span["granted_at"]
        ) == _datetime.timedelta(hours=2)

    def test_read_only_is_the_default_and_read_and_fix_is_a_choice(self, env, make_client):
        """Migration 0053: the Administrator chooses read only (the default) or read and fix; the choice is shown and audited, and the
        fixes GEPER makes are listed on the ticket by operator name (never by id)."""
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        plain = _raise(client, uuid.uuid4().hex)["ticket_id"]
        shown = client.post(f"/admin/support/tickets/{plain}/access", json={}).json()
        assert shown["support_access"]["allows_actions"] is False and shown["support_actions"] == []

        ticket = _raise(client, uuid.uuid4().hex)["ticket_id"]
        since = env.last_log()
        granted = client.post(f"/admin/support/tickets/{ticket}/access", json={"allow_actions": True})
        assert granted.status_code == 200, granted.text
        grant = granted.json()["support_access"]
        assert grant["allows_actions"] is True
        row = env.audit(hospital.org, "support_access_granted", since)
        assert row and (row[0][5] or {}).get("allows_actions") is True

        operator = uuid.uuid4()
        env.execute(
            "INSERT INTO platform_operators (operator_id, email, display_name, role, bootstrap_origin) VALUES (%s, %s, 'Ravi', 'support_agent', TRUE)",
            (operator, f"op-{uuid.uuid4().hex[:8]}@platform.test"),
        )
        env.execute(
            "INSERT INTO support_access_actions (org_id, ticket_id, grant_id, action, operator_id, operator_name, setting, old_value, new_value, "
            "created_at) VALUES (%s, %s, %s, 'setting_changed', %s, 'Ravi', 'city', NULL, 'Chennai', now())",
            (hospital.org, ticket, grant["grant_id"], operator),
        )
        view = client.get(f"/admin/support/tickets/{ticket}")
        assert view.status_code == 200
        actions = view.json()["support_actions"]
        assert [(a["action"], a["by"], a["setting"], a["new_value"]) for a in actions] == [
            ("setting_changed", "GEPER support (Ravi)", "city", "Chennai")
        ]
        assert str(operator) not in view.text

    def test_the_read_and_fix_choice_is_checked(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        ticket = _raise(client, uuid.uuid4().hex)["ticket_id"]
        for value in ("yes", 1, None, "true"):
            refused = client.post(f"/admin/support/tickets/{ticket}/access", json={"allow_actions": value})
            assert refused.status_code == 400 and refused.json()["code"] == st.INVALID_ALLOW_ACTIONS, (value, refused.text)
        assert env.scalar("SELECT count(*) FROM support_access_grants WHERE ticket_id = %s", (ticket,)) == 0

    def test_the_length_is_checked(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        ticket = _raise(client, uuid.uuid4().hex)["ticket_id"]
        for hours in (0, 25, -1, "3", 2.5, True):
            refused = client.post(f"/admin/support/tickets/{ticket}/access", json={"hours": hours})
            assert refused.status_code == 400 and refused.json()["code"] == st.INVALID_ACCESS_HOURS, (hours, refused.text)
        assert client.post(f"/admin/support/tickets/{ticket}/access", json={"hours": 2, "org_id": "x"}).status_code == 422
        assert env.scalar("SELECT count(*) FROM support_access_grants WHERE ticket_id = %s", (ticket,)) == 0
        assert client.post(f"/admin/support/tickets/{uuid.uuid4()}/access", json={}).status_code == 404

    def test_an_expired_grant_is_not_shown_and_may_be_granted_again(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        ticket = _raise(client, uuid.uuid4().hex)["ticket_id"]
        assert client.post(f"/admin/support/tickets/{ticket}/access", json={"hours": 1}).status_code == 200
        env.execute(
            "UPDATE support_access_grants SET granted_at = granted_at - interval '2 hours', expires_at = expires_at - interval '2 hours' "
            "WHERE ticket_id = %s",
            (ticket,),
        )
        view = client.get(f"/admin/support/tickets/{ticket}").json()
        assert view["support_access"] is None and view["can_grant_access"] is True
        assert client.post(f"/admin/support/tickets/{ticket}/access/revoke").json()["code"] == st.ACCESS_NOT_ACTIVE
        assert client.post(f"/admin/support/tickets/{ticket}/access", json={}).status_code == 200

    def test_closing_ends_it_and_a_closed_ticket_cannot_grant_it(self, env, make_client):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        ticket = _raise(client, uuid.uuid4().hex)["ticket_id"]
        grant = client.post(f"/admin/support/tickets/{ticket}/access", json={}).json()["support_access"]["grant_id"]
        closed = client.post(f"/admin/support/tickets/{ticket}/close")
        assert closed.status_code == 200 and closed.json()["support_access"] is None and closed.json()["can_grant_access"] is False
        ended = env.rows("SELECT ended_by_kind, end_reason FROM support_access_grants WHERE grant_id = %s", (grant,))
        assert [tuple(r) for r in ended] == [("hospital", "ticket_closed")]
        refused = client.post(f"/admin/support/tickets/{ticket}/access", json={})
        assert refused.status_code == 409 and refused.json()["code"] == st.ACCESS_TICKET_NOT_OPEN


class TestAnOfflineInstallation:
    def test_tickets_off_still_shows_the_address_and_refuses_a_ticket(self, env, make_client, monkeypatch):
        monkeypatch.setenv(st.TICKETS_ENV, "off")
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        contact = client.get("/admin/support/contact").json()
        assert contact["tickets_enabled"] is False and contact["email"] == "support@geper.in"
        before = env.scalar("SELECT count(*) FROM support_tickets WHERE org_id = %s", (hospital.org,))
        refused = client.post("/admin/support/tickets", json=_ticket_body(uuid.uuid4().hex))
        assert refused.status_code == 409 and refused.json()["code"] == st.TICKETS_OFF
        assert env.scalar("SELECT count(*) FROM support_tickets WHERE org_id = %s", (hospital.org,)) == before


class TestWhoMay:
    def test_any_other_role_is_refused_and_the_refusal_is_audited(self, env, make_client):
        hospital = Hospital(env)
        ticket = _raise(_client(make_client, hospital.session), uuid.uuid4().hex)["ticket_id"]
        for role in ("Orderer", "Approver", "Lab technician", "Auditor"):
            user, _email, _secret, session = hospital.staff(role)
            client = _client(make_client, session)
            since = env.last_log()
            calls = [
                client.get("/admin/support/contact"),
                client.get("/admin/support/tickets"),
                client.post("/admin/support/tickets", json=_ticket_body("x")),
                client.get(f"/admin/support/tickets/{ticket}"),
                client.get(f"/admin/support/tickets/{ticket}/attachment"),
                client.post(f"/admin/support/tickets/{ticket}/replies", json={"body": "x"}),
                client.post(f"/admin/support/tickets/{ticket}/close"),
                client.post(f"/admin/support/tickets/{ticket}/reopen"),
                client.post(f"/admin/support/tickets/{ticket}/access", json={}),
                client.post(f"/admin/support/tickets/{ticket}/access/revoke"),
            ]
            assert [c.status_code for c in calls] == [403] * 10, (role, [c.text for c in calls])
            denied = env.rows(
                "SELECT action FROM audit_log WHERE org_id = %s AND user_id = %s AND outcome = 'denied' AND log_id > %s",
                (hospital.org, user, since),
            )
            assert len(denied) == 10, (role, denied)
        assert env.scalar("SELECT status FROM support_tickets WHERE ticket_id = %s", (ticket,)) == "open"

    def test_an_anonymous_caller_gets_the_one_refusal(self, make_client):
        client = make_client(IP)
        assert client.get("/admin/support/contact").status_code == 401
        assert client.post("/admin/support/tickets", json=_ticket_body("x")).status_code == 401


class TestOrganisationIsolation:
    def test_one_hospital_never_sees_or_touches_anothers_ticket(self, env, make_client):
        a, b = Hospital(env), Hospital(env)
        client_a, client_b = _client(make_client, a.session), _client(make_client, b.session)
        ticket = _raise(
            client_a,
            uuid.uuid4().hex,
            attachment={"file_name": "log.txt", "content_type": "text/plain", "content_base64": _b64(b"log")},
        )["ticket_id"]
        assert ticket not in [t["ticket_id"] for t in client_b.get("/admin/support/tickets").json()["tickets"]]
        since = env.last_log()
        for response in (
            client_b.get(f"/admin/support/tickets/{ticket}"),
            client_b.get(f"/admin/support/tickets/{ticket}/attachment"),
            client_b.post(f"/admin/support/tickets/{ticket}/replies", json={"body": "x"}),
            client_b.post(f"/admin/support/tickets/{ticket}/close"),
            client_b.post(f"/admin/support/tickets/{ticket}/access", json={}),
            client_b.post(f"/admin/support/tickets/{ticket}/access/revoke"),
        ):
            assert response.status_code == 404 and response.json() == {"detail": "Not found."}, response.text
        # the same answer as an id that names nothing
        assert client_b.get(f"/admin/support/tickets/{uuid.uuid4()}").json() == {"detail": "Not found."}
        assert client_b.get("/admin/support/tickets/not-a-uuid").status_code == 404
        # B's refusals are written in B's own trail, and A's ticket is untouched
        assert not env.rows(
            "SELECT 1 FROM audit_log WHERE org_id = %s AND user_id = %s AND log_id > %s", (a.org, b.admin, since)
        )
        assert env.rows(
            "SELECT 1 FROM audit_log WHERE org_id = %s AND user_id = %s AND outcome = 'denied' AND log_id > %s",
            (b.org, b.admin, since),
        )
        assert env.scalar("SELECT status FROM support_tickets WHERE ticket_id = %s", (ticket,)) == "open"
        assert env.scalar("SELECT count(*) FROM support_ticket_messages WHERE ticket_id = %s", (ticket,)) == 0


class TestTheEmails:
    """Migration 0049 (clinical/support_mail.py): the hospital's acts email GEPER support, and raising a ticket confirms it to the raiser.
    Sent in line here (`_BACKGROUND` off) to a stand-in for the SMTP server; the answer never carries the address used for the email."""

    @pytest.fixture
    def outbox(self, monkeypatch):
        from clinical import support_mail as sm

        sent = []
        for key, value in {"HOST": "smtp.example.org", "USER": "bot@example.org", "PASSWORD": "x"}.items():
            monkeypatch.setenv(f"CLINICAL_SMTP_{key}", value)
        monkeypatch.delenv(ENV, raising=False)
        monkeypatch.setattr(sm, "_deliver", lambda to, subject, body: sent.append((to, subject, body)))
        monkeypatch.setattr(sm, "_BACKGROUND", False)
        return sent

    def test_raise_reply_close_and_reopen_send_the_right_emails_and_no_ticket_text(self, env, make_client, outbox):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        marker = uuid.uuid4().hex
        name = env.scalar("SELECT name FROM organisations WHERE org_id = %s", (hospital.org,))

        created = _raise(client, marker)
        assert "notify_email" not in created and "organisation_name" not in created
        assert len(outbox) == 2 and outbox[0][0] == "support@geper.in" and outbox[1][0].lower() == hospital.admin_email.lower()
        assert name in outbox[0][1] and created["reference"] in outbox[0][1]
        ticket = created["ticket_id"]

        del outbox[:]
        replied = client.post(f"/admin/support/tickets/{ticket}/replies", json={"body": f"More detail {marker}"})
        assert replied.status_code == 200 and "notify_email" not in replied.json()
        assert client.post(f"/admin/support/tickets/{ticket}/close").status_code == 200
        assert client.post(f"/admin/support/tickets/{ticket}/reopen").status_code == 200
        assert [to for to, _, _ in outbox] == ["support@geper.in"] * 3

        assert client.post(f"/admin/support/tickets/{ticket}/close").status_code == 200 and len(outbox) == 4  # closing again after the reopen is a new act
        assert client.post(f"/admin/support/tickets/{ticket}/close").status_code == 409 and len(outbox) == 4  # a refusal sends nothing

        for _, subject, body in outbox:
            assert marker not in body.replace(f"Reports page empty {marker}", "") and "Since this morning" not in body

    def test_a_read_sends_nothing(self, env, make_client, outbox):
        hospital = Hospital(env)
        client = _client(make_client, hospital.session)
        ticket = _raise(client, uuid.uuid4().hex)["ticket_id"]
        del outbox[:]
        assert client.get(f"/admin/support/tickets/{ticket}").status_code == 200
        assert client.get("/admin/support/tickets").status_code == 200
        assert outbox == []
