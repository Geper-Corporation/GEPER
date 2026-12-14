"""
THE SUPPORT DESK'S BASICS (migration 0057; clinical/platform_access.py, clinical/platform_endpoints.py `/platform/support/...`,
clinical/support_tickets.py `sla_targets`, clinical/support_soma.py `list_help_notes`).

Against the real platform app and a real scratch PostgreSQL with the real roles:
  * internal notes: a support agent adds one, every support role reads them, a viewer cannot add one; the audit row carries no text; no
    hospital role holds any privilege on the table, and a note is in neither the ticket view (emails, reply files) nor the hospital's API;
  * search: by subject, description, reply, internal note, hospital name and reference; % and _ are plain text;
  * response-time targets: each ticket's state (on track, due soon, overdue, paused, met, missed) and the overdue filter;
  * metrics, the targets route and the help-note review list.
"""

from __future__ import annotations

import uuid

import pytest

from clinical import support_soma
from clinical import support_tickets as st
from clinical.tests.platform_support import PlatformStack, audit_for, last_log_id
from clinical.tests.test_support_platform import seed_ticket

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="module")
def team(stack):
    a1 = stack.admin("desk-admin-one")
    a2 = stack.admin("desk-admin-two")
    agent = stack.operator(a1, a2, "desk-agent", role="support_agent")
    viewer = stack.operator(a1, a2, "desk-viewer", role="support_viewer")
    return {"admin": a1, "agent": agent, "viewer": viewer}


def _age(su, ticket, *, minutes: int):
    """SETUP ONLY: pretend the ticket was raised `minutes` ago."""
    su.execute(
        "UPDATE support_tickets SET created_at = now() - make_interval(mins => %s), updated_at = now(), status_changed_at = now() "
        "WHERE ticket_id = %s",
        (minutes, ticket),
    )


def _priority(su, ticket, priority):
    su.execute("UPDATE support_tickets SET priority = %s WHERE ticket_id = %s", (priority, ticket))


def _find(client, ticket, **params):
    r = client.get("/platform/support/tickets", params={"limit": 200, **params})
    assert r.status_code == 200, r.text
    return next((t for t in r.json()["tickets"] if t["ticket_id"] == str(ticket)), None)


class TestInternalNotes:
    def test_an_agent_adds_a_note_and_every_role_reads_it(self, stack, team):
        _org, ticket, _ = seed_ticket(stack.su)
        since = last_log_id(stack.su)
        secret = f"Asked their IT about the proxy {uuid.uuid4().hex}"
        r = team["agent"].client.post(f"/platform/support/tickets/{ticket}/notes", json={"body": secret})
        assert r.status_code == 201, r.text
        assert [n["body"] for n in r.json()["notes"]] == [secret]
        assert r.json()["notes"][0]["author_name"]
        for who in ("viewer", "admin"):
            got = team[who].client.get(f"/platform/support/tickets/{ticket}/notes")
            assert got.status_code == 200 and got.json()["notes"][0]["body"] == secret
        rows = audit_for(stack.su, "support_note_added", since)
        assert len(rows) == 1 and secret not in str(rows)

    def test_a_viewer_cannot_add_one_and_the_database_agrees(self, stack, team):
        _org, ticket, _ = seed_ticket(stack.su)
        r = team["viewer"].client.post(f"/platform/support/tickets/{ticket}/notes", json={"body": "hello"})
        assert r.status_code == 403 and r.json() == {"detail": "role_not_permitted"}
        # the HTTP refusal is the application's; the database holds the same gate
        src = stack.su.execute("SELECT prosrc FROM pg_proc WHERE proname = 'platform_support_note_add'").fetchone()[0]
        assert "_platform_operator_may('ticket_work')" in src

    def test_a_note_is_not_in_the_ticket_view_or_the_reply_file(self, stack, team):
        _org, ticket, _ = seed_ticket(stack.su)
        marker = f"internal-{uuid.uuid4().hex}"
        assert team["agent"].client.post(f"/platform/support/tickets/{ticket}/notes", json={"body": marker}).status_code == 201
        view = team["agent"].client.get(f"/platform/support/tickets/{ticket}")
        assert view.status_code == 200 and marker not in view.text
        raw = stack.su.execute("SELECT public._support_ticket_view(%s)::text", (ticket,)).fetchone()[0]
        assert marker not in raw

    def test_no_hospital_role_and_not_the_platform_role_holds_the_table(self, stack):
        for role in ("clinical_web", "clinical_worker", "clinical_retention", "clinical_auth", "clinical_platform"):
            held = stack.su.execute(
                "SELECT has_any_column_privilege(%s, 'support_ticket_notes', 'SELECT') OR has_table_privilege(%s, 'support_ticket_notes', 'INSERT')",
                (role, role),
            ).fetchone()[0]
            assert held is False, role
        assert stack.su.execute("SELECT relrowsecurity FROM pg_class WHERE relname = 'support_ticket_notes'").fetchone()[0] is True

    def test_an_empty_or_too_long_note_is_refused(self, stack, team):
        _org, ticket, _ = seed_ticket(stack.su)
        assert team["agent"].client.post(f"/platform/support/tickets/{ticket}/notes", json={"body": ""}).status_code == 422
        assert team["agent"].client.post(f"/platform/support/tickets/{ticket}/notes", json={"body": "x" * 5001}).status_code == 422
        r = team["agent"].client.post(f"/platform/support/tickets/{ticket}/notes", json={"body": "   "})
        assert r.status_code == 422 and r.json() == {"detail": "invalid_support_note"}

    def test_an_unknown_ticket_is_404(self, team):
        missing = uuid.uuid4()
        assert team["agent"].client.get(f"/platform/support/tickets/{missing}/notes").status_code == 404
        assert team["agent"].client.post(f"/platform/support/tickets/{missing}/notes", json={"body": "x"}).status_code == 404


class TestSearch:
    def test_finds_by_subject_description_hospital_and_reference(self, stack, team):
        _org, ticket, marker = seed_ticket(stack.su)
        c = team["viewer"].client
        assert _find(c, ticket, q=f"empty {marker}")  # subject
        assert _find(c, ticket, q=f"nothing shows {marker}".upper())  # description, case-insensitive
        ref = "GS-" + str(ticket).replace("-", "")[:8].upper()
        assert _find(c, ticket, q=ref) and _find(c, ticket, q=ref[3:9].lower())
        assert _find(c, ticket, q=f"no such words {uuid.uuid4().hex}") is None

    def test_finds_by_reply_and_by_internal_note(self, stack, team):
        _org, ticket, _ = seed_ticket(stack.su)
        a = team["agent"]
        reply, note = f"cleared cache {uuid.uuid4().hex}", f"note word {uuid.uuid4().hex}"
        assert a.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": reply}).status_code == 200
        assert a.client.post(f"/platform/support/tickets/{ticket}/notes", json={"body": note}).status_code == 201
        assert _find(a.client, ticket, q=reply.split()[-1]) and _find(a.client, ticket, q=note.split()[-1])
        found = _find(a.client, ticket, q=note.split()[-1])
        assert found["note_count"] == 1 and found["reply_count"] == 1

    def test_wildcards_are_plain_text(self, stack, team):
        _org, ticket, _ = seed_ticket(stack.su)
        assert _find(team["agent"].client, ticket, q="%") is None
        assert _find(team["agent"].client, ticket, q="_") is None

    def test_a_long_query_is_refused(self, team):
        assert team["agent"].client.get("/platform/support/tickets", params={"q": "x" * 201}).status_code == 422


class TestResponseTimes:
    def test_the_states_move_with_the_clock(self, stack, team):
        a = team["agent"]
        _org, fresh, _ = seed_ticket(stack.su)
        _priority(stack.su, fresh, "urgent")  # first reply within 60 minutes
        assert _find(a.client, fresh)["sla"]["state"] == "on_track"
        assert _find(a.client, fresh)["sla"]["stage"] == "first_response"

        _org, soon, _ = seed_ticket(stack.su)
        _priority(stack.su, soon, "urgent")
        _age(stack.su, soon, minutes=50)
        assert _find(a.client, soon)["sla"]["state"] == "due_soon"

        _org, late, _ = seed_ticket(stack.su)
        _priority(stack.su, late, "urgent")
        _age(stack.su, late, minutes=90)
        assert _find(a.client, late)["sla"]["state"] == "overdue"
        assert _find(a.client, late, sla="overdue") and _find(a.client, late, sla="at_risk")
        assert _find(a.client, fresh, sla="overdue") is None

    def test_a_reply_moves_the_clock_to_resolution_and_waiting_pauses_it(self, stack, team):
        a = team["agent"]
        _org, ticket, _ = seed_ticket(stack.su)
        _priority(stack.su, ticket, "urgent")
        _age(stack.su, ticket, minutes=90)
        assert a.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": "Looking now"}).status_code == 200
        sla = _find(a.client, ticket)["sla"]
        assert sla["stage"] == "resolution" and sla["first_response_at"] and sla["state"] == "on_track"
        assert a.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "waiting_on_hospital"}).status_code == 200
        assert _find(a.client, ticket)["sla"]["state"] == "paused"

    def test_a_solved_ticket_is_met_or_missed(self, stack, team):
        a = team["agent"]
        _org, quick, _ = seed_ticket(stack.su)
        assert a.client.post(f"/platform/support/tickets/{quick}/status", json={"status": "resolved"}).status_code == 200
        assert _find(a.client, quick)["sla"]["state"] == "met"
        _org, slow, _ = seed_ticket(stack.su)
        _priority(stack.su, slow, "urgent")
        _age(stack.su, slow, minutes=10 * 60)
        assert a.client.post(f"/platform/support/tickets/{slow}/status", json={"status": "resolved"}).status_code == 200
        assert _find(a.client, slow)["sla"]["state"] == "missed"

    def test_an_unknown_filter_is_refused(self, team):
        assert team["agent"].client.get("/platform/support/tickets", params={"sla": "late"}).status_code == 422

    def test_the_targets_route(self, team):
        r = team["viewer"].client.get("/platform/support/sla-targets")
        assert r.status_code == 200 and r.json()["targets"] == st.DEFAULT_SLA_TARGETS


class TestMetrics:
    def test_counts_what_happened(self, stack, team):
        a = team["agent"]
        before = a.client.get("/platform/support/metrics", params={"days": 7})
        assert before.status_code == 200, before.text
        _org, ticket, _ = seed_ticket(stack.su)
        assert a.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": "On it"}).status_code == 200
        assert a.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "resolved"}).status_code == 200
        after = team["viewer"].client.get("/platform/support/metrics", params={"days": 7}).json()
        assert after["raised"] == before.json()["raised"] + 1
        assert after["solved"] == before.json()["solved"] + 1
        assert after["first_response_met"] >= before.json()["first_response_met"] + 1
        assert after["median_first_response_minutes"] is not None
        assert set(after["targets"]) == set(st.PRIORITIES)
        assert any(r["replies"] >= 1 for r in after["replies_by_operator"])

    def test_days_are_bounded(self, team):
        assert team["agent"].client.get("/platform/support/metrics", params={"days": 0}).status_code == 422
        assert team["agent"].client.get("/platform/support/metrics", params={"days": 366}).status_code == 422


class TestHelpNotes:
    def test_lists_every_note_with_its_status(self, team, tmp_path, monkeypatch):
        (tmp_path / "a.md").write_text("---\ntitle: Approved one\nstatus: approved\n---\n\n## Step\nDo this.\n", encoding="utf-8")
        (tmp_path / "b.md").write_text("---\ntitle: Draft one\nstatus: draft\n---\n\nNot yet.\n", encoding="utf-8")
        monkeypatch.setenv(support_soma.HELP_DIR_ENV, str(tmp_path))
        r = team["viewer"].client.get("/platform/support/help-notes")
        assert r.status_code == 200, r.text
        notes = {n["file"]: n for n in r.json()["notes"]}
        assert notes["a.md"]["approved"] is True and notes["b.md"]["approved"] is False
        assert notes["b.md"]["status"] == "draft" and "Not yet." in notes["b.md"]["text"]

    def test_the_repository_notes_are_listed(self):
        notes = support_soma.list_help_notes(support_soma.HELP_DIR_DEFAULT)
        assert len(notes) >= 12 and all(n["file"].endswith(".md") for n in notes)


class TestTheTargetsSetting:
    def test_defaults_and_overrides(self):
        assert st.sla_targets({}) == st.DEFAULT_SLA_TARGETS
        got = st.sla_targets({st.SLA_TARGETS_ENV: "urgent=30/240, low=600/9000"})
        assert got["urgent"] == {"first_response_minutes": 30, "resolution_minutes": 240}
        assert got["high"] == st.DEFAULT_SLA_TARGETS["high"]

    @pytest.mark.parametrize("raw", ["urgent=60", "rush=1/2", "urgent=0/10", "urgent=20/10", "urgent=a/b", f"low=1/{st.SLA_MAX_MINUTES + 1}"])
    def test_a_bad_value_refuses_to_start(self, raw):
        assert any(st.SLA_TARGETS_ENV in p for p in st.configuration_problems({st.SLA_TARGETS_ENV: raw}))
