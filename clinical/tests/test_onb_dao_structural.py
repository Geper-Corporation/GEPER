"""
HOSPITAL ONBOARDING, WP3 (data layer, migration 0024): STRUCTURAL PINS, read from the syntax tree and the catalogue, not from behaviour.

Each is the kind of rule a later edit could break without any behavioural test noticing:

  * `create_organisation` has NO production caller (an AST scan of every non-test Python file) and is fenced outside the legacy mode;
  * the onboarding writes never touch `staff_invitations` / `organisations` with SQL of their own: the 0024 definer functions are the only writers (so nobody
    writes a second audit row, or an unbound one);
  * every onboarding method that WRITES is a `denials-only` wrapper with a stated reason (the function wrote the success row); the only audit writes in the
    onboarding block are the two named below;
  * the harness classification agrees with the code: a method that calls `_require_authenticator` is routed to the authenticator, one that calls a `tenant_*`
    function is not;
  * the error vocabulary maps every SQLSTATE of the 0024 contract to the documented class and reason, and never repeats database text;
  * the D5 and D6 hooks are in place (`revoke_role` / `set_user_disabled` call the guard), no environment variable is read by the onboarding block.
"""

import ast
import pathlib
import re

import pytest

from clinical.data_access import (
    ADMIN_ACTIVITY_ACTIONS,
    ADMIN_ACTIVITY_DETAIL_KEYS,
    LOGIN_RESOLUTION_BUDGET,
    STEP_UP_PURPOSES,
    TABLES_EXEMPT_FROM_ORG_SCOPING,
    AuthorizationError,
    ConfigurationError,
    DataAccess,
    InvalidInvitationError,
    NotFoundError,
    OnboardingConflictError,
    OnboardingInputError,
    ORG_SCOPED_TABLES,
)
from clinical.tests import bound_roles_classification as classification

ROOT = pathlib.Path(__file__).resolve().parents[2]
DATA_ACCESS = ROOT / "clinical" / "data_access.py"
SOURCE = DATA_ACCESS.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)
DAO = next(n for n in ast.walk(TREE) if isinstance(n, ast.ClassDef) and n.name == "DataAccess")
METHODS = {n.name: n for n in DAO.body if isinstance(n, ast.FunctionDef)}

#: the public methods of the onboarding block (WP3), by which connection runs them in production
ONBOARDING_AUTH = {
    "login_resolving",
    "inspect_invitation",
    "begin_invitation_activation",
    "complete_invitation_activation",
    "complete_password_reset",
    "issue_admin_step_up",
}
ONBOARDING_WEB_WRITES = {
    "invite_staff",
    "revoke_invitation",
    "resend_invitation",
    "invite_password_reset",
    "update_organisation_profile",
    "assign_role_confirmed",
    "revoke_role_confirmed",
}
ONBOARDING_WEB_READS = {
    "list_invitations",
    "read_organisation_profile",
    "read_administration_activity",
    "list_staff_directory",
}
ONBOARDING = ONBOARDING_AUTH | ONBOARDING_WEB_WRITES | ONBOARDING_WEB_READS


def _decorator_kwargs(node: ast.FunctionDef) -> dict:
    for decorator in node.decorator_list:
        if (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Name)
            and decorator.func.id == "auditable"
        ):
            return {k.arg: k.value for k in decorator.keywords}
    return {}


def _strings(node: ast.AST) -> list[str]:
    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _non_test_python_files():
    skip = {".git", "node_modules", "venv", ".venv", "__pycache__"}
    for path in ROOT.rglob("*.py"):
        parts = set(path.relative_to(ROOT).parts)
        if parts & skip or "tests" in parts or path.name.startswith("test_") or "scratch" in parts:
            continue
        yield path


class TestCreateOrganisationIsAFixtureHelperOnly:
    def test_no_production_module_calls_it(self):
        """AN AST SCAN of every non-test Python file of the repository: zero CALLS of `create_organisation`, as an attribute call or by name. (Its definition and the
        comments that mention it are not calls.)"""
        callers = []
        for path in _non_test_python_files():
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    func = node.func
                    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                    if name == "create_organisation":
                        callers.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        assert callers == []

    def test_the_scanner_can_see_a_call_when_there_is_one(self):
        probe = ast.parse("def f(dao):\n    return dao.create_organisation('x')\n")
        assert [
            n
            for n in ast.walk(probe)
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "create_organisation"
        ]

    @pytest.mark.parametrize("mode", ["web", "worker", "auth", "provision"])
    def test_it_refuses_outside_the_legacy_mode_and_writes_nothing(self, mode):
        class Stub:
            writes = 0

            def cursor(self):
                Stub.writes += 1
                raise AssertionError("the fenced method must not reach the database")

            def rollback(self):
                pass

            def commit(self):
                pass

        with pytest.raises(ConfigurationError, match="platform operator plane"):
            DataAccess(Stub(), tenant_mode=mode).create_organisation("Nope")
        assert Stub.writes == 0


class TestTheDefinerFunctionsAreTheOnlyWriters:
    def test_no_statement_in_this_file_inserts_updates_or_deletes_an_invitation(self):
        offenders = [
            s[:90]
            for s in _strings(TREE)
            if re.search(r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(public\.)?staff_invitations\b", s, re.I)
        ]
        assert offenders == []

    def test_the_only_organisation_write_left_in_this_file_is_the_request_roles_disable_flag(self):
        writes = {
            " ".join(s.split())[:55]
            for s in _strings(TREE)
            if re.match(r"\s*(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(public\.)?organisations\b", s, re.I)
        }
        assert writes == {
            "INSERT INTO organisations (org_id, name, created_at) VA",
            "UPDATE organisations SET disabled = true WHERE org_id =",
        }

    def test_every_onboarding_statement_that_reads_invitations_binds_the_organisation(self):
        block = [m for name, m in METHODS.items() if name in ONBOARDING or name in {"_invitation_expires_at"}]
        class_strings = [s for n in DAO.body if isinstance(n, ast.Assign) for s in _strings(n)]
        statements = [s for m in block for s in _strings(m)] + class_strings
        reading = [
            s
            for s in statements
            if re.search(r"\b(FROM|JOIN)\s+staff_invitations\b", s) and re.match(r"\s*(SELECT|WITH)\b", s)
        ]
        assert reading, "the scan found no invitation read: it would pass vacuously"
        assert [s[:80] for s in reading if "org_id = %s" not in s] == []

    def test_no_statement_names_the_token_column_except_to_hash_compare_in_a_function(self):
        assert [s[:90] for s in _strings(TREE) if re.search(r"\btoken_hash\b", s) and "staff_invitations" in s] == []


class TestAuditDeclarations:
    @pytest.mark.parametrize("name", sorted(ONBOARDING_WEB_WRITES | (ONBOARDING_AUTH - {"login_resolving"})))
    def test_every_onboarding_write_is_audit_free_in_this_layer_with_a_stated_reason(self, name):
        kwargs = _decorator_kwargs(METHODS[name])
        assert isinstance(kwargs.get("auditable"), ast.Constant) and kwargs["auditable"].value is False, name
        assert "reason" in kwargs and isinstance(kwargs["reason"], ast.Constant) and len(kwargs["reason"].value) > 40, (
            name
        )
        if name in ONBOARDING_WEB_WRITES:  # a refusal of the layer's own gate is still one `denied` row
            assert (
                isinstance(kwargs.get("audit_denials_only"), ast.Constant)
                and kwargs["audit_denials_only"].value is True
            ), name

    def test_the_audit_writers_in_the_block_are_exactly_these(self):
        """The 0024 functions write the success rows. This layer writes an audit row in exactly two places: the success row of a login that named no
        organisation (same shape as `login`'s), and the refusal row of an unauthenticated invitation call."""
        writers = set()
        for name, node in METHODS.items():
            if name not in ONBOARDING and name not in {
                "_refuse_invitation",
                "_lookup_invitation",
                "_guard_last_administrator",
                "_require_step_up_ticket",
                "_call_definer",
                # WP9 (founder decision 2026-11-29): the step-up audit rows are written by exactly one helper; scanning it TIGHTENS this pin
                "_record_step_up_event",
                "_record_step_up_verified",
                "_record_step_up_refusal",
                "_step_up_refused",
            }:
                continue
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr in {"_audit", "_write_audit_entry"}
                ):
                    writers.add(name)
        # WP9: and `_record_step_up_event` (`admin_step_up_verified` / `admin_step_up_refused`): the ONE writer of the step-up rows. Every other method of the
        # step-up (the recorders, the refusal builder, the ticket check, the act methods) reaches the log only through it.
        assert writers == {"login_resolving", "_refuse_invitation", "_record_step_up_event"}

    def test_the_refusal_row_carries_a_stage_and_a_reason_and_nothing_else(self):
        node = METHODS["_refuse_invitation"]
        dict_keys = {
            k.value for d in ast.walk(node) if isinstance(d, ast.Dict) for k in d.keys if isinstance(k, ast.Constant)
        }
        assert dict_keys == {"stage", "reason"}

    def test_the_activity_allow_lists_name_no_secret_and_every_action_exists(self):
        for key in ADMIN_ACTIVITY_DETAIL_KEYS:
            assert not re.search(r"passw|secret|token|hash|backup|totp|enrol|credential|email|name", key), key
        known = SOURCE + (ROOT / "clinical" / "migrations" / "0024_platform_operators_and_onboarding.sql").read_text(
            encoding="utf-8"
        )
        for action in ADMIN_ACTIVITY_ACTIONS:
            assert re.search(rf"['\"]{action}['\"]", known), (
                f"{action} is not an action anything writes (a typo would silently hide events)"
            )
        assert not {"login_failed", "login_succeeded", "session_minted", "patient_created", "report_approved"} & set(
            ADMIN_ACTIVITY_ACTIONS
        )

    def test_a_denials_only_wrapper_cannot_be_given_a_success_declaration(self):
        # the rule the w120 / w121 scans rely on to skip these methods: auditable=False. If one of them were switched to a plain @auditable it would have to
        # declare where its identifier comes from and would write a SECOND success row; this pin names the set so such a change is a conscious one.
        plain = {name for name in ONBOARDING if (_decorator_kwargs(METHODS[name]).get("auditable") is None)}
        # CHANGED (INDIA COMPLIANCE ENGINEERING, audit coverage): `read_administration_activity` is no longer a denials-only wrapper. It returns staff identities
        # and actions, which a breach-impact analysis must be able to see, so it now writes one success row like the other three; it writes no row of its own,
        # so there is no second success row. The pin is kept (a conscious change), with the expected set now naming all four reads.
        assert plain == ONBOARDING_WEB_READS


class TestTheHarnessClassificationAgreesWithTheCode:
    def test_a_method_that_needs_the_authenticator_is_routed_to_it(self):
        needs = set()
        for name, node in METHODS.items():
            if name.startswith("_"):
                continue
            called = {
                c.func.attr for c in ast.walk(node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
            }
            if "_require_authenticator" in called:
                needs.add(name)
        assert needs <= classification.AUTH_METHODS, needs - classification.AUTH_METHODS
        assert ONBOARDING_AUTH <= needs | {"login_resolving"}
        assert ONBOARDING_AUTH <= classification.AUTH_METHODS

    def test_the_request_connection_methods_are_not_routed_to_the_authenticator(self):
        assert not (ONBOARDING_WEB_WRITES | ONBOARDING_WEB_READS) & classification.AUTH_METHODS
        calls_tenant_functions = {
            name
            for name, node in METHODS.items()
            if not name.startswith("_") and any(re.search(r"public\.tenant_", s) for s in _strings(node))
        }
        assert (
            ONBOARDING_WEB_WRITES - {"assign_role_confirmed", "revoke_role_confirmed"} <= calls_tenant_functions
        )  # the scan sees the new callers
        # a method that calls a `tenant_*` definer function runs on the REQUEST connection (the authenticator has no EXECUTE on them); the one exception is the
        # existing `enrol_totp`, which routes by mode inside the method
        assert calls_tenant_functions.isdisjoint(classification.AUTH_METHODS - {"enrol_totp"})

    def test_every_onboarding_method_exists_on_the_class(self):
        assert all(callable(getattr(DataAccess, n, None)) for n in ONBOARDING)


class TestTheErrorVocabulary:
    class Fake(Exception):
        def __init__(self, sqlstate, message, constraint=None):
            super().__init__(message)
            self.sqlstate = sqlstate

            class Diag:
                constraint_name = constraint

            self.diag = Diag()

    @pytest.mark.parametrize(
        "sqlstate, message, constraint, cls, reason",
        [
            ("42501", "this transaction is not bound to a staff session", None, AuthorizationError, None),
            (
                "42501",
                "the bound principal is not an Administrator of this organisation",
                None,
                AuthorizationError,
                None,
            ),
            (
                "28000",
                "auth_invitation_activate: invalid or expired invitation",
                None,
                InvalidInvitationError,
                "invalid_or_expired_invitation",
            ),
            ("P0002", "no such invitation", None, NotFoundError, None),
            ("22023", "invalid_email", None, OnboardingInputError, "invalid_email"),
            ("22023", "invalid_role: a role is not assignable to a person", None, OnboardingInputError, "invalid_role"),
            ("22023", "approver_basis_required", None, OnboardingInputError, "approver_basis_required"),
            ("22023", "field_not_editable: name", None, OnboardingInputError, "field_not_editable"),
            (
                "22023",
                "invalid_expiry: the invitation must expire within 14 days",
                None,
                OnboardingInputError,
                "invalid_expiry",
            ),
            ("22023", "something nobody documented", None, OnboardingInputError, "invalid_input"),
            (
                "23514",
                "new row violates check constraint",
                "organisations_country_format",
                OnboardingInputError,
                "invalid_input",
            ),
            ("22001", "value too long for type character(2)", None, OnboardingInputError, "field_patch_invalid"),
            ("22P02", "invalid input syntax for type uuid", None, OnboardingInputError, "field_patch_invalid"),
            ("23505", "invitation_already_pending", None, OnboardingConflictError, "invitation_already_pending"),
            ("23505", "user_email_in_use", None, OnboardingConflictError, "user_email_in_use"),
            (
                "23505",
                "duplicate key value",
                "staff_invitations_one_pending_per_email",
                OnboardingConflictError,
                "invitation_already_pending",
            ),
            (
                "23505",
                "duplicate key value",
                "users_org_lower_email_unique",
                OnboardingConflictError,
                "user_email_in_use",
            ),
            ("23505", "duplicate key value", "something_else", OnboardingConflictError, "conflict"),
            ("55000", "organisation_not_active", None, OnboardingConflictError, "organisation_not_active"),
            ("55000", "invitation_not_open", None, OnboardingConflictError, "invitation_not_open"),
            ("55000", "user_not_resettable", None, OnboardingConflictError, "user_not_resettable"),
            ("55000", "an undocumented wrong state", None, OnboardingConflictError, "conflict"),
            ("40001", "stale_organisation", None, OnboardingConflictError, "stale_organisation"),
            ("54000", "mint_session: too many live sessions", None, OnboardingConflictError, "rate_limited"),
        ],
    )
    def test_each_sqlstate_of_the_contract_maps_to_its_class_and_reason(
        self, sqlstate, message, constraint, cls, reason
    ):
        refusal = DataAccess._onboarding_refusal(self.Fake(sqlstate, message, constraint))
        assert type(refusal) is cls or isinstance(refusal, cls)
        if reason is not None:
            assert refusal.reason == reason and refusal.sqlstate == sqlstate
        assert (
            message.split(":")[0] not in str(refusal) or reason is not None
        )  # database text is never echoed (a stable token may be)
        assert (
            "check constraint" not in str(refusal)
            and "duplicate key" not in str(refusal)
            and "bound to a staff" not in str(refusal)
        )

    @pytest.mark.parametrize(
        "error",
        [
            ValueError("x"),
            KeyError("k"),
            Exception("plain"),
            Fake("23503", "foreign key violation"),
            Fake("XX000", "internal"),
            Fake("", "no state"),
        ],
    )
    def test_what_the_vocabulary_does_not_know_is_re_raised_unchanged(self, error):
        assert DataAccess._onboarding_refusal(error) is None


class TestTheHooksAreInPlace:
    def test_the_last_administrator_guard_is_called_by_both_removal_paths(self):
        for name in ("revoke_role", "set_user_disabled"):
            called = {
                c.func.attr
                for c in ast.walk(METHODS[name])
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
            }
            assert "_guard_last_administrator" in called, name

    def test_the_budget_and_the_step_up_vocabulary(self):
        assert LOGIN_RESOLUTION_BUDGET == 3
        # WP9 (founder decision 2026-11-29) APPENDED two purposes: every Administrator grant and the resend of a password-reset invitation; the first four are unchanged
        assert STEP_UP_PURPOSES == (
            "approver_grant",
            "administrator_revoke",
            "password_reset_invite",
            "contact_change",
            "administrator_grant",
            "privileged_invitation_resend",
            "retention_policy_change",  # ONB-53 (option C), appended
            "network_range_change",  # migration 0051 (hospital network only), appended
            "computer_change",  # migration 0054 (hospital computers only), appended
        )
        body = ast.unparse(METHODS["login_resolving"])
        assert (
            body.count("LOGIN_RESOLUTION_BUDGET") >= 3
        )  # the candidate cap, the dummy loop and the slot loop all use the one constant

    def test_the_onboarding_block_reads_no_environment_variable(self):
        for name in ONBOARDING | {
            "_call_definer",
            "_refuse_invitation",
            "_lookup_invitation",
            "_require_step_up_ticket",
            "_guard_last_administrator",
        }:
            text = ast.unparse(METHODS[name])
            assert "environ" not in text and "getenv" not in text, name

    def test_no_onboarding_method_takes_an_organisation_id_from_its_caller_except_the_legacy_login(self):
        for name in ONBOARDING:
            params = {a.arg for a in METHODS[name].args.args}
            if name == "login_resolving":
                assert (
                    "org_id" in params
                )  # the optional legacy argument, trusted only after the password proof (and by `login` itself)
            else:
                assert not params & {"org_id", "organisation_id", "org"}, name

    def test_the_tables_are_declared(self):
        assert "staff_invitations" in ORG_SCOPED_TABLES
        assert {"platform_operators", "platform_operator_backup_codes", "platform_sessions"} <= set(
            TABLES_EXEMPT_FROM_ORG_SCOPING
        )
        assert all(len(reason) > 80 for reason in TABLES_EXEMPT_FROM_ORG_SCOPING.values())


class TestWp9TheStepUpIsPairedWithItsAudit:
    """WP9 (founder decision 2026-11-29): every act that SPENDS a step-up ticket records, after it succeeded, that the step-up was verified for it (which is also what
    makes the ticket single use), and no public method can grant the Administrator role without going through the ticket."""

    SPENDERS = {
        "invite_staff",
        "resend_invitation",
        "invite_password_reset",
        "assign_role_confirmed",
        "revoke_role_confirmed",
        "update_organisation_profile",
        "set_retention_policy_confirmed",  # ONB-53 (option C)
        "add_staff_network_range",  # migration 0051 (hospital network only)
        "remove_staff_network_range",  # migration 0051 (hospital network only)
        "add_staff_computer",  # migration 0054 (hospital computers only)
        "register_this_staff_computer",  # migration 0054
        "remove_staff_computer",  # migration 0054
    }

    @staticmethod
    def _called(node):
        return {c.func.attr for c in ast.walk(node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)}

    def test_exactly_the_spending_acts_spend_and_each_records(self):
        spenders = {name for name, node in METHODS.items() if "_require_step_up_ticket" in self._called(node)}
        assert spenders == self.SPENDERS
        for name in spenders:
            assert "_record_step_up_verified" in self._called(METHODS[name]), name

    def test_the_http_layer_decides_nothing_it_only_asks_the_data_layer_for_a_label(self):
        for module in ("admin_endpoints.py", "onboarding_endpoints.py"):
            text = (ROOT / "clinical" / module).read_text(encoding="utf-8")
            assert "STEP_UP_PURPOSES" not in text, module
            assert 'role == "Administrator"' not in text and '"Administrator" in' not in text, module

    def test_the_plain_assign_role_refuses_administrator_before_anything_else_but_the_role_gate(self):
        body = ast.unparse(METHODS["assign_role"])
        assert body.index("_require_role") < body.index("_administrator_grant_confirmed") < body.index("_bound_text")
        assert "confirmation_required" in body
        # and the only writer of the private mark is `assign_role_confirmed` (and `assign_role`, which clears it)
        writers = {name for name, node in METHODS.items() if "self._administrator_grant_confirmed =" in ast.unparse(node)}
        assert writers <= {"assign_role", "assign_role_confirmed"}, writers
