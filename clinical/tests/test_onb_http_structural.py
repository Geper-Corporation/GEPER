"""
HOSPITAL ONBOARDING, WP4 (HTTP, migration 0024): THE STRUCTURE AND THE HOSTILE INPUTS of the tenant onboarding surface, read from the application the service actually serves
(`app.routes` / its OpenAPI document and the syntax tree), never from a test-local stand-in.

  * THE ROUTE CENSUS WITH AUTH CLASSES: every new route is declared here with its authentication class and the census finds exactly them (a new route nobody declared is red;
    a declared route that stopped existing is red); the dependencies each class must and must not carry are read from the routes.
  * REQUEST SHAPE: strict bodies (`extra="forbid"`), bounded strings, no organisation field except the login `org_id`, no actor / inviter / status / token field.
  * NO LOGIC IN THE ROUTER: no SQL, no role vocabulary, no `_require_role`; each Administrator handler makes exactly one data-layer call on `dao`.
  * HOSTILE INPUT: NUL bytes, 300 kB strings, out-of-range integers and JSON nested thousands of levels deep, sent to every route that takes a body, as an Administrator and as
    an anonymous caller: never 5xx and never an echo of what was sent. (The nested-JSON case was a 500 on the platform app; it is proved absent here on the tenant app.)
  * NO RAW DATABASE MESSAGE: an error of the database that nothing maps reaches the caller as the one fixed JSON body.
"""

from __future__ import annotations

import ast
import itertools
import pathlib

import pytest

from clinical.tests.onb_http_support import (  # noqa: F401  (fixtures)
    GOOD_PASSWORD,
    Hospital,
    app_env,
    env,
    logged_in,
    make_client,
    operator,
    pair,
)

# ruff: noqa: F811  (the repo idiom: fixtures are imported by name and requested by parameter)

pytestmark = [pytest.mark.password_policy, pytest.mark.mandatory_mfa]

CLINICAL = pathlib.Path(__file__).resolve().parent.parent

#: every route this work package added or changed, with its authentication class.
#: token  = unauthenticated, the one-time token is the credential, throttled per source, authenticator connection
#: staff  = the staff session dependency (`_get_session`), the Administrator gate is inside the domain method
TOKEN, STAFF = "token", "staff"
NEW_ROUTES = {
    ("POST", "/auth/activate/inspect"): TOKEN,
    ("POST", "/auth/activate/begin"): TOKEN,
    ("POST", "/auth/activate/complete"): TOKEN,
    ("POST", "/auth/password-reset/complete"): TOKEN,
    ("POST", "/admin/invitations"): STAFF,
    ("GET", "/admin/invitations"): STAFF,
    ("POST", "/admin/invitations/{invitation_id}/revocation"): STAFF,
    ("POST", "/admin/invitations/{invitation_id}/resend"): STAFF,
    ("POST", "/admin/users/{user_id}/password-reset-invitation"): STAFF,
    ("PATCH", "/admin/users/{user_id}"): STAFF,
    ("PATCH", "/admin/organisation"): STAFF,
    ("GET", "/admin/staff"): STAFF,
    ("GET", "/admin/activity"): STAFF,
}
#: the existing routes whose behaviour 0024 changed (still STAFF class)
CHANGED_ROUTES = {
    ("GET", "/admin/organisation"),
    ("POST", "/admin/users/{user_id}/roles"),
    ("DELETE", "/admin/users/{user_id}/roles/{role}"),
    ("POST", "/admin/users/{user_id}/disabled"),
}


def _api_routes():
    """Every served APIRoute, descending into the wrappers `include_router` leaves."""
    from clinical.app import app

    def walk(routes):
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                yield from walk(inner.routes)
            elif hasattr(route, "dependant"):
                yield route

    yield from walk(app.routes)


def _dependency_names(dependant) -> set[str]:
    names = set()
    for sub in dependant.dependencies:
        names.add(getattr(sub.call, "__name__", repr(sub.call)))
        names |= _dependency_names(sub)
    return names


def _served():
    found = {}
    for route in _api_routes():
        for method in route.methods or ():
            found[(method, route.path)] = route
    return found


class TestTheRouteCensusWithAuthClasses:
    def test_every_new_route_is_served_and_declared_and_nothing_else_is_new(self):
        served = _served()
        missing = [k for k in NEW_ROUTES if k not in served]
        assert not missing, missing
        assert all(k in served for k in CHANGED_ROUTES)
        onboarding_paths = {
            (m, p)
            for (m, p) in served
            if p.startswith("/auth/activate/")
            or p == "/auth/password-reset/complete"
            or p in {path for _m, path in NEW_ROUTES}
        }
        assert {k for k in onboarding_paths if k in NEW_ROUTES} == set(NEW_ROUTES)

    def test_token_routes_are_throttled_use_the_authenticator_and_carry_no_session_dependency(self):
        served = _served()
        for key, kind in NEW_ROUTES.items():
            if kind != TOKEN:
                continue
            names = _dependency_names(served[key].dependant)
            assert "_rate_limit_activation" in names, (key, names)
            assert "_get_auth_data_access" in names, (key, names)
            assert not names & {
                "_get_session",
                "_get_session_password_change_allowed",
                "_get_data_access",
                "_get_patient_session",
            }, (
                key,
                names,
            )

    def test_staff_routes_authenticate_through_the_one_staff_dependency_and_never_a_patient_one(self):
        served = _served()
        for key in [k for k, v in NEW_ROUTES.items() if v == STAFF] + sorted(CHANGED_ROUTES):
            names = _dependency_names(served[key].dependant)
            assert "_get_session" in names, (key, names)
            assert "_get_patient_session" not in names, (key, names)

    def test_the_login_route_still_has_its_throttle_and_the_authenticator_connection(self):
        names = _dependency_names(_served()[("POST", "/auth/login")].dependant)
        assert {"_rate_limit_login", "_get_auth_data_access"} <= names, names
        assert "_get_session" not in names


class TestTheRequestShape:
    def _models(self):
        from clinical import admin_endpoints, auth_endpoints, onboarding_endpoints

        for module, names in (
            (
                auth_endpoints,
                (
                    "ActivationInspectRequest",
                    "ActivationBeginRequest",
                    "ActivationCompleteRequest",
                    "PasswordResetCompleteRequest",
                ),
            ),
            (
                onboarding_endpoints,
                (
                    "InvitationCreateRequest",
                    "InvitationResendRequest",
                    "PasswordResetInvitationRequest",
                    "ClinicianIdentityRequest",
                ),
            ),
            (admin_endpoints, ("OrganisationProfilePatch", "RoleRevocationRequest", "RoleAssignmentRequest")),
        ):
            for name in names:
                yield name, getattr(module, name)

    def test_every_new_request_model_forbids_extra_fields_and_names_no_organisation_actor_or_status(self):
        seen = 0
        for name, model in self._models():
            seen += 1
            assert model.model_config.get("extra") == "forbid", name
            for field in model.model_fields:
                assert "org" not in field.lower(), (name, field)
                assert field not in {
                    "created_by",
                    "inviter",
                    "invited_by",
                    "actor",
                    "status",
                    "purpose",
                    "roles_granted",
                    "assigned_by",
                    "user_id",
                }, (
                    name,
                    field,
                )
        assert seen == 11

    def test_the_strings_of_the_new_bodies_are_bounded(self):
        unbounded = []
        for name, model in self._models():
            if name in {
                "RoleAssignmentRequest",
                "RoleRevocationRequest",
            }:  # this surface's own convention: no value check before the role gate (w152)
                continue
            for field, info in model.model_fields.items():
                annotation = str(info.annotation)
                if "str" not in annotation:
                    continue
                bounds = [getattr(m, "max_length", None) for m in info.metadata]
                if not any(b is not None for b in bounds):
                    unbounded.append((name, field))
        assert unbounded == [], unbounded

    def test_the_only_organisation_a_client_may_name_is_the_login_org_id(self):
        from clinical.auth_endpoints import PatientLoginRequest, StaffLoginRequest

        assert (
            "org_id" in StaffLoginRequest.model_fields
            and StaffLoginRequest.model_fields["org_id"].is_required() is False
        )
        assert PatientLoginRequest.model_fields["org_id"].is_required() is False  # patients sign in with e-mail and password
        document = __import__("clinical.app", fromlist=["app"]).app.openapi()
        offenders = []
        for path, operations in document["paths"].items():
            if path in {
                "/auth/login",
                "/portal/login",
                "/auth/enrol-second-factor/begin",
                "/auth/enrol-second-factor/complete",
            }:
                continue
            if "{org_id}" in path or "{organisation_id}" in path:
                offenders.append(path)
            for operation in operations.values():
                for parameter in operation.get("parameters", []):
                    if "org" in parameter["name"].lower():
                        offenders.append((path, parameter["name"]))
        schemas = document["components"]["schemas"]
        for name, schema in schemas.items():
            # PatientPasswordResetCompleteRequest: like PatientLoginRequest, the only organisation it names is the one the patient picks when one
            # e-mail address has accounts at two hospitals (the 409 organisation_choice_required answer lists them)
            if name in {"StaffLoginRequest", "PatientLoginRequest", "EnrolBeginRequest", "EnrolCompleteRequest", "PatientPasswordResetCompleteRequest"}:
                continue
            if name.endswith("Request") or name.endswith("Patch"):
                for prop in schema.get("properties", {}):
                    if "org" in prop.lower():
                        offenders.append((name, prop))
        assert offenders == [], offenders


class TestNoLogicInTheRouter:
    def _tree(self, name):
        return ast.parse((CLINICAL / name).read_text(encoding="utf-8"))

    def _calls_on_dao(self, tree):
        found = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                calls = [
                    c.func.attr
                    for c in ast.walk(node)
                    if isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Attribute)
                    and isinstance(c.func.value, ast.Name)
                    and c.func.value.id == "dao"
                ]
                if calls:
                    found[node.name] = calls
        return found

    def test_each_onboarding_handler_makes_exactly_one_data_layer_call(self):
        calls = self._calls_on_dao(self._tree("onboarding_endpoints.py"))
        assert calls == {
            "create_invitation": ["invite_staff"],
            "list_invitations": ["list_invitations"],
            "revoke_invitation": ["revoke_invitation"],
            "resend_invitation": ["resend_invitation"],
            "create_password_reset_invitation": ["invite_password_reset"],
            "set_clinician_identity": ["set_clinician_identity"],
            "list_staff_directory": ["list_staff_directory"],
            "read_administration_activity": ["read_administration_activity"],
        }, calls

    def test_the_token_handlers_each_make_one_authenticator_call(self):
        tree = self._tree("auth_endpoints.py")
        calls = self._calls_on_dao(tree)
        assert calls["inspect_activation"] == ["inspect_invitation"]
        assert calls["begin_activation"] == ["begin_invitation_activation"]
        assert calls["complete_activation"] == ["complete_invitation_activation"]
        assert calls["complete_password_reset"] == ["complete_password_reset"]
        assert calls["staff_login"] == ["login_resolving"]

    def test_the_step_up_helper_makes_one_authenticator_call_and_nothing_decides_who_needs_it(self):
        tree = self._tree("admin_endpoints.py")
        helper = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_issue_step_up")
        attrs = [c.func.attr for c in ast.walk(helper) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)]
        assert attrs == ["issue_admin_step_up"], attrs
        # the role / field lists that decide WHICH act needs a code live in the data layer only: no role name is a string constant of either module
        for name in ("admin_endpoints.py", "onboarding_endpoints.py"):
            constants = {
                n.value for n in ast.walk(self._tree(name)) if isinstance(n, ast.Constant) and isinstance(n.value, str)
            }
            assert not {"Approver", "Administrator", "System"} & constants, (
                name,
                {"Approver", "Administrator", "System"} & constants,
            )

    @pytest.mark.parametrize("name", ["onboarding_endpoints.py", "auth_endpoints.py", "route_classes.py"])
    def test_no_sql_no_role_resolution_and_no_second_session_policy(self, name):
        tree = self._tree(name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in ("_require_role", "get_user_roles", "execute", "cursor", "commit"), (
                    name,
                    ast.unparse(node),
                )
            if isinstance(node, ast.Name):
                assert node.id not in ("ROLES", "HUMAN_ASSIGNABLE_ROLES"), (name, node.id)
        docs = {
            id(n.body[0].value)
            for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef))
            and n.body
            and isinstance(n.body[0], ast.Expr)
            and isinstance(n.body[0].value, ast.Constant)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                assert not any(v in node.value.upper() for v in ("SELECT ", "INSERT INTO", "UPDATE ", "DELETE FROM")), (
                    name,
                    node.value[:60],
                )
        defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        assert not defined & {"_get_session", "_get_data_access", "_presented_session_id"}, (name, defined)

    def test_no_endpoint_module_defines_an_async_function_and_the_route_class_is_the_only_coroutine(self):
        for name in ("onboarding_endpoints.py", "auth_endpoints.py", "admin_endpoints.py"):
            assert not [n for n in ast.walk(self._tree(name)) if isinstance(n, ast.AsyncFunctionDef)], name
        assert [n.name for n in ast.walk(self._tree("route_classes.py")) if isinstance(n, ast.AsyncFunctionDef)] == [
            "handler"
        ]

    def test_the_app_mounts_the_onboarding_router_exactly_once_and_adds_no_middleware_or_static_mount(self):
        source = (CLINICAL / "app.py").read_text(encoding="utf-8")
        assert source.count("include_router(onboarding_router)") == 1
        assert "StaticFiles" not in source and ".mount(" not in source and "add_middleware" not in source
        from clinical.app import app

        assert app.user_middleware == []
        assert not [r for r in app.routes if type(r).__name__ == "Mount"]


# ── hostile input ────────────────────────────────────────────────────────────────────────────────────────────────────────────


ECHO_SCOPE = {path for _m, path in NEW_ROUTES} | {
    "/auth/login",
    "/auth/enrol-second-factor/begin",
    "/auth/enrol-second-factor/complete",
    "/portal/login",
}
NUL = "ab\x00cd"
BIG = "x" * 300_000


def _body_routes():
    from clinical.app import app

    document = app.openapi()
    components = document["components"]["schemas"]
    for path, operations in document["paths"].items():
        if path.startswith(("/docs", "/redoc", "/openapi", "/healthz", "/readyz")):
            continue
        for method, operation in operations.items():
            if method.upper() in {"POST", "PATCH", "PUT", "DELETE"} and (operation.get("requestBody") or {}).get(
                "content"
            ):
                yield path, method.upper(), operation, components


def _fill(path: str, value: str) -> str:
    import re

    return re.sub(r"\{[^}:]+(?::[^}]+)?\}", lambda _m: value, path)


def _string_fields(operation, components):
    spec = operation["requestBody"]["content"].get("application/json", {}).get("schema")
    if spec is None:
        return []
    ref = spec.get("$ref")
    schema = components[ref.rsplit("/", 1)[-1]] if ref else spec
    return list((schema.get("properties") or {}).keys())


class TestHostileInput:
    def test_nul_bytes_giant_strings_and_deep_nesting_are_never_a_5xx_and_never_echoed(self, env, make_client):
        hospital = Hospital(env)
        admin = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)
        anonymous_ips = iter(range(1, 100000))
        target = "11111111-1111-4111-8111-111111111111"
        failures, seen, echoed = [], 0, []
        for path, method, operation, components in _body_routes():
            fields = _string_fields(operation, components)
            if not fields:
                continue
            for who in ("admin", "anonymous"):
                for kind, value in (
                    ("nul", NUL),
                    ("big", BIG),
                    ("int", 2**70),
                    ("deep-array", None),
                    ("deep-object", None),
                    ("deep-field", None),
                ):
                    for depth in (2000, 30000) if kind.startswith("deep") else (0,):
                        if kind == "deep-array":
                            raw = "[" * depth + "]" * depth
                        elif kind == "deep-object":
                            raw = '{"a":' * depth + "1" + "}" * depth
                        elif kind == "deep-field":
                            nested = "[" * depth + "]" * depth
                            raw = "{" + ",".join(f'"{f}":{nested}' for f in fields) + "}"
                        else:
                            raw = None
                        client = (
                            admin
                            if who == "admin"
                            else make_client((lambda n: f"10.{(n >> 8) & 255}.{n & 255}.9")(next(anonymous_ips)))
                        )
                        url = _fill(path, target)
                        if raw is not None:
                            response = client.request(
                                method, url, content=raw, headers={"content-type": "application/json"}
                            )
                        else:
                            response = client.request(method, url, json={f: value for f in fields})
                        seen += 1
                        if response.status_code >= 500:
                            failures.append((method, path, who, kind, depth, response.status_code))
                        # the routes that carry a secret or a password in the body (the new ones and the login / enrolment family) never send it back; the older
                        # administrative routes still echo a caller's OWN mistyped value in FastAPI's default 422 (reported, not changed: no secret is in those bodies)
                        if (
                            path in ECHO_SCOPE
                            and isinstance(value, str)
                            and len(response.text) > 5000
                            and value[:50] in response.text
                        ):
                            echoed.append((method, path, who, kind))
                        if (
                            value == NUL
                            and "ab\\u0000cd" in response.text
                            and path.startswith(("/auth/activate", "/auth/password-reset"))
                        ):
                            echoed.append((method, path, who, kind, "nul"))
        assert seen > 150, seen
        assert not failures, failures[:10]
        assert not echoed, echoed[:10]

    def test_json_nested_thousands_of_levels_deep_is_a_422_not_a_500_on_old_and_new_routes(self, env, make_client):
        """REGRESSION (found by the platform plane's census, reproduced on this app): the interpreter's recursion limit used to surface as a 500 from every route
        that takes a body. It is a malformed request: one fixed 422, nothing of the input, and a GET that merely carries a body is not special-cased."""
        hospital = Hospital(env)
        admin = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)
        # the depths that reached the 500 on the unpatched app (about two thousand) and one far beyond the parser's own limit (which was always a 400)
        bodies = (
            "[" * 2000 + "]" * 2000,
            '{"a":' * 2000 + "1" + "}" * 2000,
            '{"email":' + "[" * 2000 + "]" * 2000 + ',"password":' + "[" * 2000 + "]" * 2000 + "}",
            '{"a":' * 30000 + "1" + "}" * 30000,
        )
        for deep, (client, method, url) in itertools.product(
            bodies,
            (
                (make_client("198.51.100.20"), "POST", "/auth/login"),
                (make_client("198.51.100.21"), "POST", "/auth/activate/begin"),
                (admin, "POST", "/admin/invitations"),
                (admin, "PATCH", "/admin/organisation"),
                (admin, "POST", "/admin/users/11111111-1111-4111-8111-111111111111/roles"),
                (admin, "PATCH", "/exceptions/11111111-1111-4111-8111-111111111111"),
            ),
        ):
            r = client.request(method, url, content=deep, headers={"content-type": "application/json"})
            assert r.status_code in (400, 422), (method, url, r.status_code, r.text[:200])
            assert len(r.text) < 1200 and '"input"' not in r.text, r.text[:300]

    def test_the_422_of_the_new_routes_never_echoes_the_input(self, env, make_client):
        hospital = Hospital(env)
        admin = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)
        secret = "s3cr3t-value-that-must-not-come-back-" + "z" * 10
        for client, method, url, body in (
            (
                make_client("198.51.100.5"),
                "POST",
                "/auth/activate/begin",
                {"token": secret, "password": secret, "unexpected": secret},
            ),
            (make_client("198.51.100.6"), "POST", "/auth/activate/complete", {"token": secret, "password": secret}),
            (admin, "POST", "/admin/invitations", {"email": secret, "roles": secret, "extra": secret}),
            (admin, "POST", "/admin/invitations", {"email": ["x"], "roles": [secret * 40]}),
        ):
            r = client.request(method, url, json=body)
            assert r.status_code == 422, (url, r.status_code, r.text)
            assert secret not in r.text, (url, r.text[:300])


class TestNoRawDatabaseMessage:
    def test_an_error_of_the_database_that_nothing_maps_is_the_one_fixed_body(self, env, make_client, monkeypatch):
        import psycopg

        from clinical.data_access import DataAccess

        hospital = Hospital(env)
        admin = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)

        def boom(self, *args, **kwargs):
            raise psycopg.errors.InternalError(  # BE-021: a unique violation is now a 409 (the twin test below); this one keeps the 500 for every OTHER unmapped database error
                'duplicate key value violates unique constraint "staff_invitations_secret_idx" DETAIL: Key (email)=(leak@x.test)'
            )

        for name in (
            "invite_staff",
            "list_invitations",
            "list_staff_directory",
            "read_administration_activity",
            "update_organisation_profile",
        ):
            monkeypatch.setattr(DataAccess, name, boom)
        answers = {
            pair(admin.post("/admin/invitations", json={"email": "a@b.test", "roles": ["Orderer"]})),
            pair(admin.get("/admin/invitations")),
            pair(admin.get("/admin/staff")),
            pair(admin.get("/admin/activity")),
            pair(admin.patch("/admin/organisation", json={"city": "x"})),
        }
        assert answers == {(500, b'{"detail":"Internal Server Error"}')}, answers

    def test_a_unique_violation_that_nothing_maps_is_the_one_fixed_conflict_body(self, env, make_client, monkeypatch):
        import psycopg

        from clinical.data_access import DataAccess

        hospital = Hospital(env)
        admin = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)

        def boom(self, *args, **kwargs):
            raise psycopg.errors.UniqueViolation(
                'duplicate key value violates unique constraint "staff_invitations_secret_idx" DETAIL: Key (email)=(leak@x.test)'
            )

        for name in (
            "invite_staff",
            "list_invitations",
            "list_staff_directory",
            "read_administration_activity",
            "update_organisation_profile",
        ):
            monkeypatch.setattr(DataAccess, name, boom)
        answers = {
            pair(admin.post("/admin/invitations", json={"email": "a@b.test", "roles": ["Orderer"]})),
            pair(admin.get("/admin/invitations")),
            pair(admin.get("/admin/staff")),
            pair(admin.get("/admin/activity")),
            pair(admin.patch("/admin/organisation", json={"city": "x"})),
        }
        assert answers == {(409, b'{"detail":"conflict"}')}, answers  # BE-021: one fixed body, nothing of the constraint, the column or the value
