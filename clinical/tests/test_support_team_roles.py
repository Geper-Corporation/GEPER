"""
GEPER'S SUPPORT TEAM ROLES (migration 0054, clinical/platform_access.py `ROLE_PERMISSIONS`).

Four roles replace operator / operator_admin: support_admin (runs the team), support_lead (assigns and closes tickets, takes a hospital's
allowed safe fixes), support_agent (works tickets, sets up hospitals as a plain operator did) and support_viewer (reads only).

Verified against the real platform app and a real scratch PostgreSQL:
  * the application's permission table equals the database's (`_platform_role_allows`) for every role and permission;
  * what each role may and may not do over HTTP, and that the DATABASE refuses the same acts when the application's check is removed;
  * the upgrade maps operator_admin -> support_admin and operator -> support_agent, the rollback maps them back and refuses while a support
    lead or viewer exists.
"""

from __future__ import annotations

import uuid

import pytest

from clinical import migrate
from clinical import platform_access as pa
from clinical.tests.migration_db import connect, scratch_database
from clinical.tests.platform_support import PlatformStack
from clinical.tests.test_support_platform import seed_ticket

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

def _rollback_sql(name: str = "0054_support_team_roles") -> str:
    import pathlib

    return (pathlib.Path(migrate.__file__).resolve().parent / "migrations_rollback" / f"{name}.rollback.sql").read_text(encoding="utf-8")


def _allows(c, role, permission):
    return c.execute("SELECT public._platform_role_allows(%s, %s)", (role, permission)).fetchone()[0]


def _upto(version):
    return tuple(m for m in migrate.discover() if m.version <= version)


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="module")
def team(stack):
    a1 = stack.admin("roles-admin-one")
    a2 = stack.admin("roles-admin-two")
    lead = stack.operator(a1, a2, "lead", role="support_lead")
    agent = stack.operator(a1, a2, "agent", role="support_agent")
    agent2 = stack.operator(a1, a2, "agent-two", role="support_agent")
    viewer = stack.operator(a1, a2, "viewer", role="support_viewer")
    return {"admin": a1, "admin2": a2, "lead": lead, "agent": agent, "agent2": agent2, "viewer": viewer}


class TestThePermissionTable:
    def test_the_application_table_equals_the_database_table(self, stack):
        for role in (*pa.SUPPORT_ROLES, "operator", "operator_admin", "nobody"):
            for permission in (*pa.PERMISSIONS, "anything_else"):
                db = stack.su.execute("SELECT public._platform_role_allows(%s, %s)", (role, permission)).fetchone()[0]
                assert db is pa.role_allows(role, permission), (role, permission)

    def test_the_four_roles_nest(self):
        admin, lead, agent, viewer = (pa.ROLE_PERMISSIONS[r] for r in pa.SUPPORT_ROLES)
        assert viewer == {"ticket_read"} and viewer < agent < lead < admin and admin == set(pa.PERMISSIONS)
        assert "staff_manage" not in lead and {"ticket_assign", "ticket_close", "support_fix"} <= lead - agent
        assert {r for r in pa.SUPPORT_ROLES if "hospital_manage" in pa.ROLE_PERMISSIONS[r]} == {"support_admin"}

    def test_the_platform_role_cannot_call_the_helpers(self, stack):
        for sig in ("_platform_role_allows(text,text)", "_platform_operator_may(text)"):
            for role in ("clinical_platform", "clinical_web", "clinical_worker"):
                assert not stack.su.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, "public." + sig)).fetchone()[0]

    def test_me_answers_the_role_and_what_it_may_do(self, team):
        for name, role in (("admin", "support_admin"), ("lead", "support_lead"), ("agent", "support_agent"), ("viewer", "support_viewer")):
            me = team[name].client.get("/platform/auth/me")
            assert me.status_code == 200, me.text
            assert me.json()["role"] == role and set(me.json()["permissions"]) == pa.ROLE_PERMISSIONS[role]


class TestTheViewer:
    def test_reads_the_queue_a_ticket_and_the_hospitals(self, stack, team):
        v = team["viewer"]
        _org, ticket, _ = seed_ticket(stack.su)
        assert v.client.get("/platform/support/tickets").status_code == 200
        assert v.client.get(f"/platform/support/tickets/{ticket}").status_code == 200
        assert v.client.get("/platform/organisations").status_code == 200
        assert v.client.get("/platform/support/inbox").status_code == 200

    def test_changes_nothing(self, stack, team):
        v = team["viewer"]
        _org, ticket, _ = seed_ticket(stack.su)
        refused = [
            v.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": "hello"}),
            v.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "in_progress"}),
            v.client.post(f"/platform/support/tickets/{ticket}/assignment", json={"assignee_id": str(v.operator_id)}),
            v.client.get(f"/platform/support/tickets/{ticket}/access/users"),
            v.client.post("/platform/support/inbox/import"),
            v.client.post("/platform/organisations", json={"name": f"Hospital {uuid.uuid4().hex[:8]}"}),
            v.client.post("/platform/operators", json=v.step(email="x@platform.test", display_name="X", role="support_viewer")),
        ]
        for r in refused:
            assert r.status_code == 403 and r.json() == {"detail": "role_not_permitted"}, (r.request.url, r.text)
        row = stack.su.execute("SELECT status, assigned_operator_id FROM support_tickets WHERE ticket_id = %s", (ticket,)).fetchone()
        assert tuple(row) == ("open", None)
        assert not stack.su.execute(
            "SELECT count(*) FROM support_ticket_messages WHERE ticket_id = %s", (ticket,)
        ).fetchone()[0]

    def test_is_never_an_assignee(self, stack, team):
        lead, v = team["lead"], team["viewer"]
        listed = [a["operator_id"] for a in lead.client.get("/platform/support/assignees").json()["assignees"]]
        assert str(v.operator_id) not in listed and str(team["agent"].operator_id) in listed
        _org, ticket, _ = seed_ticket(stack.su)
        r = lead.client.post(f"/platform/support/tickets/{ticket}/assignment", json={"assignee_id": str(v.operator_id)})
        assert r.status_code == 422 and r.json() == {"detail": "invalid_assignee"}, r.text


class TestTheAgent:
    def test_replies_and_moves_a_ticket_short_of_closed(self, stack, team):
        a = team["agent"]
        _org, ticket, _ = seed_ticket(stack.su)
        assert a.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": "Looking now"}).status_code == 200
        for s in ("in_progress", "waiting_on_hospital", "resolved"):
            r = a.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": s})
            assert r.status_code == 200, (s, r.text)
        closed = a.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "closed"})
        assert closed.status_code == 403 and closed.json() == {"detail": "role_not_permitted"}

    def test_cannot_reopen_a_closed_ticket(self, stack, team):
        _org, ticket, _ = seed_ticket(stack.su, status="closed")
        r = team["agent"].client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "open"})
        assert r.status_code == 403 and r.json() == {"detail": "role_not_permitted"}
        assert team["lead"].client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "open"}).status_code == 200

    def test_picks_up_a_free_ticket_and_hands_back_their_own_but_assigns_nobody_else(self, stack, team):
        a, other = team["agent"], team["agent2"]
        _org, ticket, _ = seed_ticket(stack.su)
        url = f"/platform/support/tickets/{ticket}/assignment"
        to_other = a.client.post(url, json={"assignee_id": str(other.operator_id)})
        assert to_other.status_code == 403 and to_other.json() == {"detail": "role_not_permitted"}
        assert a.client.post(url, json={"assignee_id": str(a.operator_id)}).status_code == 200
        taken = other.client.post(url, json={"assignee_id": str(other.operator_id)})
        assert taken.status_code == 403  # another agent cannot take it from them
        unassign_other = other.client.post(url, json={"assignee_id": None})
        assert unassign_other.status_code == 403
        assert a.client.post(url, json={"assignee_id": None}).status_code == 200
        # a lead hands it to anyone
        assert team["lead"].client.post(url, json={"assignee_id": str(other.operator_id)}).status_code == 200

    def test_sets_up_no_hospital_and_neither_does_a_lead(self, team):
        """Hospital setup is the support admin's alone (Kislay's choice): inviting a first Administrator hands over a whole hospital."""
        for who in ("agent", "lead"):
            r = team[who].client.post("/platform/organisations", json={"name": f"Hospital {uuid.uuid4().hex[:8]}"})
            assert r.status_code == 403 and r.json() == {"detail": "role_not_permitted"}, (who, r.text)
        r = team["admin"].client.post("/platform/organisations", json={"name": f"Hospital {uuid.uuid4().hex[:8]}"})
        assert r.status_code == 201, r.text
        assert team["agent"].client.get("/platform/organisations").status_code == 200  # reading hospitals stays open to every role

    def test_takes_no_safe_fix_and_manages_nobody(self, stack, team):
        a = team["agent"]
        _org, ticket, _ = seed_ticket(stack.su)
        fix = a.client.post(
            f"/platform/support/tickets/{ticket}/actions/unlock", json=a.step(staff_account_id=str(uuid.uuid4()))
        )
        assert fix.status_code == 403 and fix.json() == {"detail": "role_not_permitted"}, fix.text
        listed = a.client.get("/platform/operators")
        assert listed.status_code == 403


class TestTheLeadAndTheAdmin:
    def test_a_lead_closes_and_manages_nobody(self, stack, team):
        lead = team["lead"]
        _org, ticket, _ = seed_ticket(stack.su)
        assert lead.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "closed"}).status_code == 200
        propose = lead.client.post("/platform/operators", json=lead.step(email="y@platform.test", display_name="Y", role="support_agent"))
        assert propose.status_code == 403 and propose.json() == {"detail": "role_not_permitted"}

    def test_an_admin_proposes_each_of_the_four_roles(self, stack, team):
        for role in pa.SUPPORT_ROLES:
            email = f"{role}-{uuid.uuid4().hex[:6]}@platform.test"
            r = team["admin"].client.post("/platform/operators", json=team["admin"].step(email=email, display_name=role, role=role))
            assert r.status_code == 201, (role, r.text)
        old = team["admin"].client.post(
            "/platform/operators", json=team["admin"].step(email="old@platform.test", display_name="Old", role="operator")
        )
        assert old.status_code == 422  # the names before 0054 are gone from the API


class TestTheDatabaseHoldsTheRolesWithoutTheApplication:
    """DEFENCE IN DEPTH, proved by removing the outer layer: the application's role check is switched off and the database still refuses."""

    @pytest.fixture()
    def no_app_check(self, monkeypatch):
        monkeypatch.setattr(pa.PlatformAccess, "_may", lambda self, op, permission: self._bound(op))

    def test_a_viewer_is_refused_by_the_database(self, stack, team, no_app_check):
        v = team["viewer"]
        _org, ticket, _ = seed_ticket(stack.su)
        for r in (
            v.client.post(f"/platform/support/tickets/{ticket}/replies", json={"body": "hello"}),
            v.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "in_progress"}),
            v.client.get(f"/platform/support/tickets/{ticket}/access/settings"),
            v.client.post("/platform/organisations", json={"name": f"Hospital {uuid.uuid4().hex[:8]}"}),
        ):
            assert r.status_code == 403 and r.json() == {"detail": "role_not_permitted"}, (r.request.url, r.text)

    def test_an_agent_is_refused_closing_assigning_others_and_fixing(self, stack, team, no_app_check):
        a = team["agent"]
        _org, ticket, _ = seed_ticket(stack.su)
        for r in (
            a.client.post(f"/platform/support/tickets/{ticket}/status", json={"status": "closed"}),
            a.client.post(f"/platform/support/tickets/{ticket}/assignment", json={"assignee_id": str(team["agent2"].operator_id)}),
            a.client.post(f"/platform/support/tickets/{ticket}/actions/unlock", json=a.step(staff_account_id=str(uuid.uuid4()))),
        ):
            assert r.status_code == 403 and r.json() == {"detail": "role_not_permitted"}, (r.request.url, r.text)


class TestTheUpgradeAndTheRollback:
    def test_operator_admins_become_support_admins_and_operators_support_agents(self):
        with scratch_database("roles54") as dsn, connect(dsn) as c:
            migrate.migrate(c, _upto(53))
            c.commit()
            admin = c.execute(
                "INSERT INTO platform_operators (email, display_name, role, status, bootstrap_origin) "
                "VALUES ('a@p.test', 'A', 'operator_admin', 'pending_activation', true) RETURNING operator_id"
            ).fetchone()[0]
            plain = c.execute(
                "INSERT INTO platform_operators (email, display_name, role, status, created_by) "
                "VALUES ('o@p.test', 'O', 'operator', 'pending_activation', %s) RETURNING operator_id",
                (admin,),
            ).fetchone()[0]
            c.commit()
            migrate.migrate(c)
            c.commit()
            roles = dict(c.execute("SELECT operator_id, role FROM platform_operators").fetchall())
            assert roles == {admin: "support_admin", plain: "support_agent"}
            # 0055: hospital setup is the support admin's alone; its rollback gives it back to leads and agents (0054's table)
            assert _allows(c, "support_admin", "hospital_manage") and not _allows(c, "support_agent", "hospital_manage")
            assert not _allows(c, "support_lead", "hospital_manage")
            c.execute(_rollback_sql("0055_hospital_setup_support_admins"))
            c.execute("DELETE FROM schema_migrations WHERE version = 55")
            c.commit()
            assert _allows(c, "support_agent", "hospital_manage") and _allows(c, "support_lead", "hospital_manage")

            # a lead blocks the rollback (the old roles cannot hold one), and nothing changes
            lead = c.execute(
                "INSERT INTO platform_operators (email, display_name, role, status, created_by) "
                "VALUES ('l@p.test', 'L', 'support_lead', 'pending_activation', %s) RETURNING operator_id",
                (admin,),
            ).fetchone()[0]
            c.commit()
            with pytest.raises(Exception, match="cannot roll back 0054"):
                c.execute(_rollback_sql())
            c.rollback()
            c.execute("DELETE FROM platform_operators WHERE operator_id = %s", (lead,))
            c.commit()

            c.execute(_rollback_sql())
            c.execute("DELETE FROM schema_migrations WHERE version = 54")
            c.commit()
            roles = dict(c.execute("SELECT operator_id, role FROM platform_operators").fetchall())
            assert roles == {admin: "operator_admin", plain: "operator"}
            assert c.execute("SELECT to_regprocedure('public._platform_operator_may(text)')").fetchone()[0] is None
            # and the migration applies again
            migrate.migrate(c)
            c.commit()
            assert dict(c.execute("SELECT operator_id, role FROM platform_operators").fetchall())[admin] == "support_admin"
