"""
STRUCTURAL GUARDS of the platform plane (WP2), read from the code that runs: no request model can name an actor, every route is authenticated except the
three that authenticate, every string is bounded, no environment variable switches a control off, the second factor is not switchable, bcrypt has the
cost staff have, the tenancy module treats the platform role as a connection kind that never falls back to the shared DSN, readiness reports by name
without needing a tenant DSN, the maintenance command purges operator bindings, and the contract is documentable (OpenAPI builds and every route is
described).
"""

from __future__ import annotations

import ast
import inspect
import pathlib
import re

import pytest

from clinical import maintenance, platform_access, platform_endpoints, tenancy
from clinical.data_access import BcryptHasher
from clinical.tests.platform_support import PlatformStack
from clinical.tests.test_w132_structural_guards import served_routes

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")
ROOT = pathlib.Path(__file__).resolve().parents[2]
ACTOR_NAMES = re.compile(
    r"^(actor\w*|operator_id|operator|created_by\w*|approved_by\w*|disabled_by\w*|user_id|org_id|requested_by\w*|performed_by\w*|session\w*|principal\w*)$"
)


def request_models():
    out = []
    for name, obj in vars(platform_endpoints).items():
        if inspect.isclass(obj) and issubclass(obj, platform_endpoints._Body) and obj is not platform_endpoints._Body:
            out.append((name, obj))
    return out


class TestRequestBodies:
    def test_every_body_forbids_unknown_fields_and_none_names_an_actor_or_a_target_organisation(self):
        models = request_models()
        assert len(models) >= 15, [n for n, _ in models]
        for name, model in models:
            assert model.model_config.get("extra") == "forbid", name
            for field in model.model_fields:
                assert not ACTOR_NAMES.match(field), (name, field)

    def test_every_string_field_is_bounded_and_the_nul_byte_is_refused(self):
        for name, model in request_models():
            for field, info in model.model_fields.items():
                if info.annotation in (str, "str") or "str" in str(info.annotation):
                    if "Optional[AuthorisedContact]" in str(info.annotation) or "Deployment" in str(info.annotation):
                        continue
                    bounds = [m for m in info.metadata if getattr(m, "max_length", None)]
                    assert bounds, (name, field)

    def test_the_path_parameters_name_targets_never_the_actor(self):
        """`operator_id` appears in a path only as the TARGET of an act (approve THIS operator); the acting operator is never a parameter of any handler."""
        tree = ast.parse((ROOT / "clinical/platform_endpoints.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.FunctionDef)
                and node.decorator_list
                and any("router." in ast.unparse(d) for d in node.decorator_list)
            ):
                params = [a.arg for a in node.args.args]
                assert not [p for p in params if re.match(r"^(actor\w*|acting\w*|by_operator\w*|created_by\w*)$", p)], (
                    node.name,
                    params,
                )
                calls = [
                    c
                    for c in ast.walk(node)
                    if isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Attribute)
                    and ast.unparse(c.func.value) == "access"
                ]
                for call in calls:
                    if call.func.attr in ("login", "activation_begin", "activation_complete"):
                        continue
                    # the first argument of every bound method is the session `op` the database bound, never a request value
                    assert call.args and ast.unparse(call.args[0]) == "op", (node.name, call.func.attr)

    def test_every_handler_authenticates_through_the_one_bound_transaction_except_the_three_that_authenticate(self):
        tree = ast.parse((ROOT / "clinical/platform_endpoints.py").read_text(encoding="utf-8"))
        handlers = {}
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.FunctionDef)
                and node.decorator_list
                and any(ast.unparse(d).startswith("router.") for d in node.decorator_list)
            ):
                handlers[node.name] = ast.unparse(node)
        assert len(handlers) >= 24, sorted(handlers)
        open_routes = {"login", "activate_begin", "activate_complete"}
        for name, source in handlers.items():
            if name in open_routes:
                assert "_rate_limit_login" in source and "_operator(" not in source, name
            else:
                assert "with _operator(token)" in source and "_cookie" in source, name

    def test_the_mutating_handlers_return_after_the_with_block_so_a_response_is_never_built_before_the_commit(self):
        tree = ast.parse((ROOT / "clinical/platform_endpoints.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and any(
                ast.unparse(d).startswith("router.") for d in node.decorator_list
            ):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.With) and "_operator" in ast.unparse(sub.items[0]):
                        assert not [n for n in ast.walk(sub) if isinstance(n, ast.Return)], (
                            f"{node.name} returns INSIDE the transaction block"
                        )


class TestNothingSwitchesAControlOff:
    def test_the_environment_variables_the_platform_modules_read_are_exactly_these(self):
        names = set()
        for rel in (
            "platform_access.py",
            "platform_endpoints.py",
            "platform_app.py",
            "platform_bootstrap.py",
            "tenancy.py",
        ):
            tree = ast.parse((ROOT / "clinical" / rel).read_text(encoding="utf-8"))
            constants = {
                t.id: n.value.value
                for n in tree.body
                if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
                for t in n.targets
                if isinstance(t, ast.Name)
            }
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and ast.unparse(node.func) in ("os.environ.get", "os.getenv", "_int_env", "_positive_int_env")
                    and node.args
                ):
                    arg = node.args[0]
                    if isinstance(arg, ast.Constant):
                        names.add(arg.value)
                    elif isinstance(arg, ast.Name) and arg.id in constants:
                        names.add(constants[arg.id])
                    else:
                        assert rel == "tenancy.py", (
                            rel,
                            ast.unparse(node),
                        )  # tenancy resolves a role's DSN variable through its own table
        assert names == {
            "CLINICAL_PLATFORM_ALLOWED_ORIGINS",  # can only ADD an allowed origin
            "CLINICAL_PLATFORM_MAX_CONNECTIONS",  # positive integers, refused otherwise
            "CLINICAL_PLATFORM_LOGIN_MAX_ATTEMPTS_PER_WINDOW",
            "CLINICAL_PLATFORM_LOGIN_WINDOW_SECONDS",
            "CLINICAL_PLATFORM_LOGIN_MAX_TRACKED_SOURCES",
            "CLINICAL_ENABLE_DOCS",  # the documentation routes: the tenant app's switch, the same default (off)
            "CLINICAL_READYZ_CACHE_SECONDS",
            "CLINICAL_READYZ_MINIMAL",
            "CLINICAL_TENANT_MODE",  # tenancy only: read to REFUSE nothing for the platform kind (it ignores it)
            # WP10 (RE-AUTHORED, not loosened; every other name above is unchanged): the BREAK-GLASS `reissue-code` subcommand of platform_bootstrap.py reads the
            # ADMINISTRATIVE DSN, the same variable clinical.bootstrap / migrate / maintenance read. It is read ONLY in `reissue_main` and the command refuses the
            # application roles (test_onb_platform_bootstrap_recovery.py::TestStructure and ::TestWhoMayRunIt pin both).
            "CLINICAL_BOOTSTRAP_DSN",
        }, names

    def test_the_second_factor_and_the_password_policy_are_not_switchable_by_this_module(self):
        source = (ROOT / "clinical/platform_access.py").read_text(encoding="utf-8")
        for forbidden in (
            "staff_mfa_mandatory",
            "_STAFF_MFA_MANDATORY",
            "MFA_MANDATORY",
            "PASSWORD_POLICY_ENFORCED =",
            "os.environ",
            "getenv",
        ):
            assert forbidden not in source, forbidden
        # the policy the module applies is the repository's one, imported, not copied
        assert "from clinical import password_policy" in source and "password_policy.check_password" in source
        # a login without a factor has no code path: `login` refuses before minting whenever the operator has no secret, and mints only after a verified factor
        login_src = inspect.getsource(platform_access.PlatformAccess.login)
        assert (
            login_src.index("second_factor_enrolment_required")
            < login_src.index("_verify_login_factor")
            < login_src.index("_mint(")
        )

    def test_bcrypt_has_the_cost_staff_have_and_the_session_bounds_are_the_designed_ones(self):
        class Dummy:
            def rollback(self):
                pass

        access = platform_access.PlatformAccess(Dummy())
        assert isinstance(access._hasher, BcryptHasher) and access._hasher._rounds == 12
        assert platform_access.OPERATOR_SESSION_LIFETIME.total_seconds() == 8 * 3600
        assert platform_access.OPERATOR_SESSION_IDLE_MINUTES == 15
        assert platform_access.INVITATION_DEFAULT_HOURS == 72 and platform_access.INVITATION_MAX_HOURS == 336
        assert platform_access.ACTIVATION_CODE_HOURS <= 72

    def test_tokens_are_at_least_256_bits_and_unique(self):
        seen = set()
        for _ in range(50):
            text, hashed = platform_access.new_invitation_token()
            assert len(text) == 43 and len(hashed) == 32 and text not in seen
            seen.add(text)
        from clinical.session_tokens import parse_token, token_hash

        assert token_hash(parse_token(text)) == hashed


class TestTenancy:
    def test_the_platform_connection_kind_never_follows_legacy_mode(self, monkeypatch):
        # legacy mode is simulated through the one function that reads it (the suite selects it from the environment only in the two conftests:
        # test_stab_data11_application_cutover.py pins that), so this proves the platform branch never consults it
        monkeypatch.setattr(tenancy, "legacy_requested", lambda: True)
        monkeypatch.setenv("CLINICAL_DSN", "postgresql://owner@x/y")
        monkeypatch.setenv("CLINICAL_PLATFORM_DSN", "postgresql://platform@x/y")
        assert (
            tenancy.dsn_env_name("platform") == "CLINICAL_PLATFORM_DSN"
            and tenancy.dsn_for("platform") == "postgresql://platform@x/y"
        )
        monkeypatch.delenv("CLINICAL_PLATFORM_DSN")
        assert tenancy.dsn_for("platform") is None  # never the shared owner DSN
        with pytest.raises(ValueError):
            tenancy.data_access_mode("platform")  # not a DataAccess mode
        assert "platform" not in tenancy.MODES and "platform" not in tenancy.BOUND_MODES

    def test_the_tenant_modes_are_unchanged(self, monkeypatch):
        monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
        assert [tenancy.dsn_env_name(r) for r in ("web", "worker", "auth")] == [
            "CLINICAL_WEB_DSN",
            "CLINICAL_WORKER_DSN",
            "CLINICAL_AUTH_DSN",
        ]
        assert [tenancy.data_access_mode(r) for r in ("web", "worker", "auth")] == ["web", "worker", "auth"]
        monkeypatch.setattr(
            tenancy, "legacy_requested", lambda: True
        )  # see above: legacy through the function, not the environment
        assert [tenancy.dsn_env_name(r) for r in ("web", "worker", "auth")] == ["CLINICAL_DSN"] * 3
        assert [tenancy.data_access_mode(r) for r in ("web", "worker", "auth")] == ["legacy"] * 3
        with pytest.raises(ValueError):
            tenancy.dsn_env_name("bogus")


class TestReadiness:
    @pytest.fixture(scope="class")
    def stack(self):
        s = PlatformStack()
        yield s
        s.close()

    def test_healthz_needs_nothing_and_readyz_reports_by_name(self, stack, monkeypatch):
        client = stack.new_client()
        monkeypatch.setenv("CLINICAL_READYZ_CACHE_SECONDS", "0")
        for var in ("CLINICAL_WEB_DSN", "CLINICAL_AUTH_DSN", "CLINICAL_DSN"):
            monkeypatch.delenv(var, raising=False)  # no tenant DSN is needed by this process
        assert client.get("/healthz").json() == {"status": "alive"}
        ok = client.get("/readyz")
        assert ok.status_code == 200 and ok.json() == {"status": "ready", "database": "ok", "schema": "ok"}, ok.text
        # the DSN is not configured: 503 naming the variable, and /healthz still answers
        dsn = __import__("os").environ["CLINICAL_PLATFORM_DSN"]
        monkeypatch.delenv("CLINICAL_PLATFORM_DSN")
        r = client.get("/readyz")
        assert (
            r.status_code == 503
            and r.json()["reason"] == "dsn_not_configured"
            and "CLINICAL_PLATFORM_DSN" in r.json()["detail"]
        )
        assert client.get("/healthz").status_code == 200
        # unreachable: the exception TYPE only, never the DSN (which carries a password)
        monkeypatch.setenv(
            "CLINICAL_PLATFORM_DSN", "postgresql://clinical_platform:s3cretpw@127.0.0.1:1/nope?connect_timeout=1"
        )
        r = client.get("/readyz")
        assert (
            r.status_code == 503
            and r.json()["reason"] == "database_unreachable"
            and "s3cretpw" not in r.text
            and "127.0.0.1" not in r.text
        )
        monkeypatch.setenv("CLINICAL_PLATFORM_DSN", dsn)
        assert client.get("/readyz").status_code == 200

    def test_a_database_that_is_not_what_the_code_expects_is_not_ready_and_the_body_has_no_value(
        self, stack, monkeypatch
    ):
        client = stack.new_client()
        monkeypatch.setenv("CLINICAL_READYZ_CACHE_SECONDS", "0")
        version, checksum = stack.su.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY version DESC LIMIT 1"
        ).fetchone()
        stack.su.execute("UPDATE schema_migrations SET checksum = 'tampered' WHERE version = %s", (version,))
        try:
            r = client.get("/readyz")
            assert r.status_code == 503 and r.json()["reason"] and "tampered" not in r.text, r.text
        finally:
            stack.su.execute("UPDATE schema_migrations SET checksum = %s WHERE version = %s", (checksum, version))
        assert client.get("/readyz").status_code == 200

    @pytest.mark.key_custody_production
    def test_a_key_custody_that_is_not_the_production_one_is_not_ready(self, stack, monkeypatch):
        client = stack.new_client()
        monkeypatch.setenv("CLINICAL_READYZ_CACHE_SECONDS", "0")
        # production custody (the legacy single-key pin OFF): the single-key variable the test stack uses is refused by name
        r = client.get("/readyz")
        assert (
            r.status_code == 503
            and r.json()["reason"] == "totp_key_custody_misconfigured"
            and "CLINICAL_TOTP_SECRET_KEYS" in r.json()["detail"]
        )
        monkeypatch.delenv("CLINICAL_TOTP_SECRET_KEYS")
        monkeypatch.setenv("CLINICAL_TOTP_KEY_SHARE_A_FILE", "/nonexistent/share-a")
        r = client.get("/readyz")
        assert (
            r.status_code == 503
            and r.json()["reason"] == "totp_key_custody_misconfigured"
            and "nonexistent" not in r.text
        )


class TestMaintenancePurgesOperatorBindings:
    def test_purge_bindings_also_purges_the_operator_binding_table(self, tmp_path, capsys, monkeypatch):
        s = PlatformStack()
        try:
            su = s.su
            su.execute(
                "INSERT INTO clinical_private.operator_binding (backend_pid, xact_id, operator_id, session_id, bound_at) "
                "VALUES (2147483646, '9', gen_random_uuid(), gen_random_uuid(), now() - interval '3 days')"
            )
            assert su.execute("SELECT count(*) FROM clinical_private.operator_binding").fetchone()[0] == 1
            monkeypatch.setenv(
                "CLINICAL_BOOTSTRAP_DSN", __import__("clinical.tests.verify_data11_support", fromlist=["DSN"]).DSN
            )
            assert maintenance.main(["purge-bindings"]) == 0
            out = capsys.readouterr().out
            assert "1 operator binding row(s) purged" in out and out.startswith("purged ")
            assert su.execute("SELECT count(*) FROM clinical_private.operator_binding").fetchone()[0] == 0
        finally:
            s.close()

    def test_a_database_without_the_operator_plane_still_gets_its_tenant_purge(self):
        class Cursor:
            def __init__(self):
                self.sql = []

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql):
                self.sql.append(sql)

            def fetchone(self):
                return (False,)

        class Connection:
            def __init__(self):
                self.cur = Cursor()
                self.rolled_back = False

            def cursor(self):
                return self.cur

            def rollback(self):
                self.rolled_back = True

            def commit(self):
                raise AssertionError("nothing to commit")

        c = Connection()
        assert maintenance.purge_operator_bindings(c) is None
        assert len(c.cur.sql) == 1 and "purge_operator_binding" in c.cur.sql[0] and c.rolled_back


class TestTheContractIsDocumentable:
    def test_openapi_builds_and_every_route_is_described(self):
        from clinical.platform_app import app

        spec = app.openapi()
        paths = spec["paths"]
        operations = [(verb, path) for path, verbs in paths.items() if path.startswith("/platform/") for verb in verbs]
        assert len(operations) == 57, len(operations)  # + five support-desk routes (0059: notes read and add, metrics, targets, help notes); + three Soma-for-support routes; + three safe-fix routes (0053); + five offline ticket file and help-note routes; 26 + the five hospital directory listing routes (0044) + the ten GEPER support routes (0049)
        for path, verbs in paths.items():
            for verb, op in verbs.items():
                assert op.get("summary"), (verb, path)
                assert op.get("responses"), (verb, path)
        # no route accepts a field that names an actor, per the generated schema too
        schemas = spec["components"]["schemas"]
        for name, schema in schemas.items():
            if name.endswith("Request") or name in ("StepUp", "AuthorisedContact", "Deployment"):
                assert schema.get("additionalProperties") is False, name
                assert not [f for f in schema.get("properties", {}) if ACTOR_NAMES.match(f)], name
        assert {s for s in served_routes(app) if s[0].startswith("/platform")}


@pytest.mark.key_custody_production
class TestTheProductionKeyCustodyIsUsedByDefault:
    def test_with_two_custodian_shares_and_no_injected_cipher_an_operator_can_start_activation(
        self, tmp_path, monkeypatch
    ):
        """No cipher is injected: `PlatformAccess` builds the one every staff secret uses (`default_secret_cipher`: the TWO-SHARE custody of D-09)."""
        from clinical import key_custody
        from clinical.data_access import BcryptHasher

        keys = key_custody.generate_key_list()
        share_a, share_b = key_custody.split(keys)
        a, b = tmp_path / "share_a", tmp_path / "share_b"
        a.write_text(share_a, encoding="utf-8")
        b.write_text(share_b, encoding="utf-8")
        monkeypatch.setenv("CLINICAL_TOTP_KEY_SHARE_A_FILE", str(a))
        monkeypatch.setenv("CLINICAL_TOTP_KEY_SHARE_B_FILE", str(b))
        monkeypatch.delenv("CLINICAL_TOTP_SECRET_KEYS", raising=False)
        assert key_custody.configuration_problem() is None
        s = PlatformStack(key_in_environment=False)
        try:
            operator_id, code = s.bootstrap(f"share-{__import__('uuid').uuid4().hex[:6]}@platform.test")
            email = s.su.execute(
                "SELECT email FROM platform_operators WHERE operator_id = %s", (operator_id,)
            ).fetchone()[0]
            with s.access() as access:
                access._cipher_value = None  # no injected cipher: the default path
                access._hasher = BcryptHasher(rounds=4)
                begun = access.activation_begin(email, code, "Pw-" + "x9Zq" * 6)
            assert len(begun.backup_codes) == 8
            # the ticket is sealed with the key the two shares combine to (and with nothing else)
            from clinical.data_access import FernetSecretCipher

            assert FernetSecretCipher(keys.split(",")).decrypt(begun.ticket)
        finally:
            s.close()
