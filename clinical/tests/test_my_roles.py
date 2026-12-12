"""GET /auth/me/roles: the signed-in staff person's OWN roles and the capabilities they grant, so the UI shows only the screens the server
would allow. The capability list mirrors the gates (a parity test below reads each gate) and never replaces them."""

import ast
import inspect

import pytest

from clinical import data_access as da
from clinical.data_access import STAFF_CAPABILITIES, STAFF_CAPABILITY_GATES, DataAccess
from clinical.tests import test_w134_patient_status as _w134

client = _w134.client
clinical_dsn = _w134.clinical_dsn
conn = _w134.conn
dao = _w134.dao
reset_the_login_throttle = _w134.reset_the_login_throttle
world = _w134.world
PASSWORD = _w134.PASSWORD
T0 = _w134.T0


def _user(dao, conn, org_id, email, roles):
    user_id = dao.create_user(org_id, email, PASSWORD)
    with conn.cursor() as cur:
        for role in roles:
            cur.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) VALUES (%s, %s, %s, %s, %s, %s)",
                (user_id, org_id, role, user_id, T0, "test: my-roles" if role == "Approver" else None),
            )
    conn.commit()
    return user_id


class TestTheCapabilitiesMirrorTheGates:
    @pytest.mark.parametrize("capability", sorted(STAFF_CAPABILITIES))
    def test_each_capability_is_exactly_its_gate(self, capability):
        name = STAFF_CAPABILITY_GATES[capability]
        module = ast.parse(inspect.getsource(da))
        cls = next(n for n in module.body if isinstance(n, ast.ClassDef) and n.name == "DataAccess")
        tree = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
        gate = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("_require_role", "_require_any_role")
        )
        expr = ast.unparse(gate.args[1]).replace("self.", "DataAccess.")
        allowed = eval(expr, {**vars(da), "DataAccess": DataAccess})  # noqa: S307 -- our own source, a constant expression
        allowed = {allowed} if isinstance(allowed, str) else set(allowed)
        assert set(STAFF_CAPABILITIES[capability]) == allowed, (capability, expr)

    def test_every_capability_names_a_gate(self):
        assert set(STAFF_CAPABILITIES) == set(STAFF_CAPABILITY_GATES)


class TestOwnAccess:
    def test_each_single_role_gets_its_capabilities(self, dao, conn, world):
        org_id = world["a"]["org_id"]
        for i, role in enumerate(("Orderer", "Lab technician", "Interpreter", "Approver", "Auditor", "Administrator", "Legal and Privacy")):
            _user(dao, conn, org_id, f"r{i}@a.example", [role])
            access = dao.read_own_access(dao.login(f"r{i}@a.example", org_id, PASSWORD))
            assert access["roles"] == [role]
            assert access["capabilities"] == sorted(c for c, allowed in STAFF_CAPABILITIES.items() if role in allowed), role

    def test_several_roles_are_the_union(self, dao, conn, world):
        org_id = world["a"]["org_id"]
        _user(dao, conn, org_id, "multi@a.example", ["Orderer", "Approver"])
        access = dao.read_own_access(dao.login("multi@a.example", org_id, PASSWORD))
        assert access["roles"] == ["Approver", "Orderer"]
        assert {"order.create", "report.approve"} <= set(access["capabilities"])

    def test_a_revoked_role_is_gone_on_the_next_call(self, dao, conn, world):
        org = world["a"]
        user_id = _user(dao, conn, org["org_id"], "revoke@a.example", ["Orderer", "Interpreter"])
        session = dao.login("revoke@a.example", org["org_id"], PASSWORD)
        assert "Orderer" in dao.read_own_access(session)["roles"]
        dao.revoke_role(org["staff"], user_id, "Orderer")
        conn.commit()
        after = dao.read_own_access(session)
        assert after["roles"] == ["Interpreter"] and "order.create" not in after["capabilities"]

    def test_only_the_callers_own_organisation(self, dao, conn, world):
        a, b = world["a"], world["b"]
        access = dao.read_own_access(b["staff"])
        assert str(access["org_id"]) == str(b["org_id"]) and str(access["org_id"]) != str(a["org_id"])


class TestOverHttp:
    def test_the_route_answers_for_the_caller_and_refuses_without_a_session(self, client, dao, conn, world):
        org_id = world["a"]["org_id"]
        _user(dao, conn, org_id, "http@a.example", ["Interpreter"])
        cookie = _w134._staff_login(client, org_id, "http@a.example")
        got = client.get("/auth/me/roles", cookies={"clinical_session": cookie})
        assert got.status_code == 200, got.text
        assert got.json()["roles"] == ["Interpreter"] and "report.read" in got.json()["capabilities"]
        assert client.get("/auth/me/roles").status_code == 401
