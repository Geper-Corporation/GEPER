"""
clinical/tests/test_dbp31_transaction_guard.py
──────────────────────────────────────────────

DBP-31: GUARD TESTS ONLY. Nothing here changes `transactional` or any transaction behaviour.

THE HAZARD. `transactional` COMMITS (rather than rolls back) when the wrapped method raises AuthenticationError,
AuthorizationError or NotFoundError. So a method that WRITES and only then raises one of those three leaves the write
committed. Today exactly three methods do that, each for a stated reason:

  login, patient_login   the failed-attempt counter and the `login_failed` audit row are written BEFORE the
                         AuthenticationError and must survive it, or account lockout never engages. Both are
                         `@auditable(atomic=False)` for exactly this reason (DBP-01).
  record_pipeline_result raises NotFoundError from a helper after its first write; the call is wrapped in a handler that
                         converts it to RuntimeError so the transaction rolls back (the "Lineage vanished" branch).

WHAT THESE TESTS DO. They find, by static analysis of `clinical/data_access.py`, every `@transactional` method that can
raise one of the three after a write, and fail if the set differs from the three above. So:

  * a NEW method that writes and then refuses fails this test until it is deliberately added to the allow-list with a
    reason (and, for a refusal that must roll back, handled like record_pipeline_result);
  * an allow-list entry that no longer matches the code (the method was fixed or removed) also fails, so the list cannot
    rot into a blanket exemption;
  * the detector itself is exercised on synthetic code, including a negative control that must be flagged.

THE LIMITS, stated so nobody over-relies on it: the analysis is by SOURCE ORDER, not control flow; it follows `self.<helper>`
calls transitively but cannot see calls made through other objects or module-level functions; "a write" is an SQL string
(INSERT INTO / UPDATE / DELETE FROM) handed to a call, or a call to a `self.` helper that contains one. It is a tripwire,
not a proof. The behavioural proof for the two login methods is in test_s2_audit_and_validation.py (counter and row persist
across the refusal).

No database needed.
"""

from __future__ import annotations

import ast
import pathlib
import re

CLINICAL = pathlib.Path(__file__).resolve().parent.parent
THE_THREE = {"AuthenticationError", "AuthorizationError", "NotFoundError"}
_WRITE = re.compile(r"\b(INSERT\s+INTO|UPDATE\s|DELETE\s+FROM)\b", re.I)

# Each entry is a method that writes before it can refuse, and WHY that is acceptable today.
ALLOWED_WRITE_THEN_REFUSE = {
    "login": "failed-attempt counter and login_failed row must persist across AuthenticationError; atomic=False",
    "patient_login": "same, for the patient credential; atomic=False",
    "patient_login_resolving": "e-mail-only patient sign-in: the same deliberate commit as login_resolving, for the patient credential -- the failed-attempt counters of the candidates whose real hash was compared, and the denied audit row, must persist across the AuthenticationError or lockout never engages (proved in test_portal_email_login.py)",
    "record_pipeline_result": "helper NotFoundError after the first write is converted to RuntimeError (rollback)",
    "change_own_password": "AUTH-14: a wrong current password counts toward the lockout and its denied audit row must persist across the AuthenticationError, exactly as for login; nothing else is written before the refusal",
    "change_own_patient_password": "AUTH-14: same, for the patient credential",
    "complete_second_factor_enrolment": "AUTH-15: a wrong ticket, authenticator code or new password counts toward the lockout and its login_failed row must persist across the AuthenticationError (as login); the failed-attempt counter is the only write before a refusal -- the factor, the code consumption and the session come after every check",
    # MIGRATION 0024 / hospital onboarding (WP3 data layer; added by WPfix after the source-order tripwire named them). Each entry is a DELIBERATE commit,
    # with its reason; none is a blanket exemption (an entry that stops matching the code fails the second assertion below).
    "login_resolving": "onboarding (organisation-aware login, design 2c): with an `org_id` it IS `login` (same contract); without one it is `login` over the accounts the address resolves to, "
    "so a wrong password / wrong code counts toward the lockout of exactly the candidates whose real hash was compared (`_register_failed_attempt`) and the `login_failed` row (`log_failed_login`) "
    "must persist across the AuthenticationError that follows, or account lockout never engages (proved behaviourally in test_onb_dao_login.py and test_onb_http_login.py: counter and row persist, "
    "no cross-organisation counter contamination); the later `_open_session_after_verification` is reached only after every check passed, exactly as in `login`",
    "complete_invitation_activation": "onboarding: every token / ticket / first-code refusal is the generic InvalidInvitationError (NOT one of the three, so `transactional` rolls back) after "
    "`_refuse_invitation` has COMMITTED its own `invitation_refused` row by design; the tripwire fires only on source order: after the `auth_invitation_activate` write, "
    "`_open_session_after_verification` can raise the generic AuthenticationError if `mint_session` returns no row, which cannot happen for the account the database function just "
    "created and activated in this same transaction (and, if it ever did, the committed state is the complete, validated, single-use and audited activation: the person logs in with the "
    "password they just chose; nothing half-done is left)",
    # WP9 (founder decision 2026-11-29): the fresh second-factor step-up now also gates every Administrator grant and the resend of a password-reset invitation, and EVERY
    # step-up refusal is audited. Each entry below is the SAME deliberate commit, with its reason; the allow-list stays exact (the second assertion fails if one stops matching).
    "assign_role": "WP9: the plain method refuses the Administrator role (a grant needs the confirmed path) through `_step_up_refused`, which writes `admin_step_up_refused` and COMMITS it before the "
    "StepUpVerificationError is raised, exactly as `_require_step_up` commits `mfa_step_up_failed`: the row of a refused attempt must survive the refusal; the source-order hit is the later "
    "refusals of the method (self-grant, vocabulary), which are unreachable after that one always raises",
    "assign_role_confirmed": "WP9: `_require_step_up_ticket` writes `admin_step_up_refused` and COMMITS it before it raises (a refused ticket); the delegate `assign_role` then writes the act. "
    "`admin_step_up_verified` is written after the delegate returned, in the act's transaction, so a refused or failed act leaves no verified row",
    "revoke_role_confirmed": "WP9: as `assign_role_confirmed`, for the revocation of Administrator (the refusal row is committed; the verified row follows the act)",
    "invite_staff": "WP9: as `assign_role_confirmed`, for an invitation that proposes Administrator or Approver: a refused ticket commits its `admin_step_up_refused` row before the refusal; "
    "`admin_step_up_verified` is written right after the definer function in the same transaction (a later `NotFoundError` cannot happen for the row that was just created, and would "
    "commit the invitation and its verified row together)",
    "invite_password_reset": "WP9: as `invite_staff`, for the password-reset invitation (refusal row committed; verified row written with the act)",
    "resend_invitation": "WP9: as `invite_staff`, for the resend of a password-reset invitation or of one that proposes Administrator (refusal row committed; verified row written with the rotation)",
    "set_retention_policy_confirmed": "ONB-53 (option C): as `assign_role_confirmed`: `_require_step_up_ticket` writes `admin_step_up_refused` and COMMITS it before it raises; the delegate "
    "`set_retention_policy` then writes the act (its own `_require_role` repeats the gate this method already passed, so it cannot refuse here), and `admin_step_up_verified` follows in the act's "
    "transaction, so a refused or failed act leaves no verified row",
}


def _decorator_names(function: ast.FunctionDef) -> list[str]:
    names = []
    for decorator in function.decorator_list:
        node = decorator.func if isinstance(decorator, ast.Call) else decorator
        names.append(getattr(node, "id", getattr(node, "attr", "?")))
    return names


def _call_strings(node: ast.AST):
    """(line, text) of every string constant that is an ARGUMENT of a call: SQL handed to an execute-like call. Docstrings
    and comments are excluded on purpose (a docstring containing the word UPDATE is not a write)."""
    for call in ast.walk(node):
        if isinstance(call, ast.Call):
            for argument in list(call.args) + [keyword.value for keyword in call.keywords]:
                for constant in ast.walk(argument):
                    if isinstance(constant, ast.Constant) and isinstance(constant.value, str):
                        yield call.lineno, constant.value


def _direct_writes(function: ast.AST) -> list[int]:
    return sorted({line for line, text in _call_strings(function) if _WRITE.search(text)})


def _direct_refusals(function: ast.AST) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(function):
        if isinstance(node, ast.Raise) and node.exc is not None:
            target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            name = getattr(target, "id", getattr(target, "attr", None))
            if name in THE_THREE:
                found.append((node.lineno, name))
    return found


def _self_calls(function: ast.AST) -> list[tuple[int, str]]:
    calls = []
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "self"
        ):
            calls.append((node.lineno, node.func.attr))
    return calls


def write_then_refuse(source: str, class_name: str = "DataAccess") -> dict[str, list[tuple[int, str]]]:
    """
    `{method: [(line, what), ...]}` for every `@transactional` method of `class_name` that can raise one of the three
    expected exceptions (directly or through a `self.` helper) at a source line AFTER its first write (direct, or through
    a `self.` helper that writes).
    """
    tree = ast.parse(source)
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
    methods = {node.name: node for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}

    raises_cache: dict[str, bool] = {}
    writes_cache: dict[str, bool] = {}

    def can_refuse(name: str, seen: tuple = ()) -> bool:
        if name in raises_cache:
            return raises_cache[name]
        if name in seen or name not in methods:
            return False
        function = methods[name]
        result = bool(_direct_refusals(function)) or any(
            can_refuse(c, seen + (name,)) for _, c in _self_calls(function)
        )
        raises_cache[name] = result
        return result

    def can_write(name: str, seen: tuple = ()) -> bool:
        if name in writes_cache:
            return writes_cache[name]
        if name in seen or name not in methods:
            return False
        function = methods[name]
        result = bool(_direct_writes(function)) or any(can_write(c, seen + (name,)) for _, c in _self_calls(function))
        writes_cache[name] = result
        return result

    offenders: dict[str, list[tuple[int, str]]] = {}
    for name, function in methods.items():
        if "transactional" not in _decorator_names(function):
            continue
        calls = _self_calls(function)
        write_lines = _direct_writes(function) + [line for line, callee in calls if can_write(callee)]
        if not write_lines:
            continue
        first_write = min(write_lines)
        refusals = [(line, kind) for line, kind in _direct_refusals(function) if line > first_write]
        refusals += [
            (line, f"via {callee}")
            for line, callee in calls
            if line > first_write and callee != name and can_refuse(callee)
        ]
        if refusals:
            offenders[name] = sorted(refusals)
    return offenders


# ─────────────────────────────── the detector, on synthetic code (including the negative control) ───────────────────────
_SYNTHETIC = '''
class AuthorizationError(Exception): ...
class NotFoundError(Exception): ...

def transactional(f): return f

class DataAccess:
    def _gate(self, session):
        raise AuthorizationError()

    def _helper_that_writes(self):
        self._execute("UPDATE users SET x = 1")

    @transactional
    def gate_first_then_write(self, session):
        self._gate(session)
        self._execute("INSERT INTO t VALUES (1)")

    @transactional
    def writes_then_refuses_directly(self, session, found):
        self._execute("INSERT INTO t VALUES (1)")
        if not found:
            raise NotFoundError("gone")

    @transactional
    def writes_then_refuses_through_a_helper(self, session):
        self._execute("DELETE FROM t")
        self._gate(session)

    @transactional
    def helper_writes_then_refuses(self, session):
        self._helper_that_writes()
        raise AuthorizationError("late")

    @transactional
    def only_refuses(self, session):
        raise NotFoundError("x")

    @transactional
    def only_writes(self, session):
        self._execute("INSERT INTO t VALUES (1)")

    @transactional
    def docstring_mentions_update_only(self, session):
        """UPDATE the row, then raise NotFoundError -- prose, not code."""
        raise NotFoundError("x")

    def not_transactional_writes_then_refuses(self, session):
        self._execute("INSERT INTO t VALUES (1)")
        raise NotFoundError("x")
'''


class TestTheDetector:
    def test_it_flags_every_write_then_refuse_shape(self):
        flagged = write_then_refuse(_SYNTHETIC)
        assert set(flagged) == {
            "writes_then_refuses_directly",
            "writes_then_refuses_through_a_helper",
            "helper_writes_then_refuses",
        }

    def test_it_does_not_flag_a_gate_first_method_or_prose_or_an_undecorated_method(self):
        flagged = write_then_refuse(_SYNTHETIC)
        for innocent in (
            "gate_first_then_write",
            "only_refuses",
            "only_writes",
            "docstring_mentions_update_only",
            "not_transactional_writes_then_refuses",
        ):
            assert innocent not in flagged, innocent

    def test_negative_control_a_new_offender_added_to_the_real_source_is_caught(self):
        real = (CLINICAL / "data_access.py").read_text(encoding="utf-8")
        injected = real.replace(
            "class DataAccess:",
            "class DataAccess:\n"
            "    @transactional\n"
            "    def _injected_offender(self, session):\n"
            "        self._execute('INSERT INTO t VALUES (1)')\n"
            "        raise NotFoundError('late')\n",
            1,
        )
        assert injected != real
        assert "_injected_offender" in write_then_refuse(injected)
        assert "_injected_offender" not in write_then_refuse(real)


# ─────────────────────────────── the real source ───────────────────────────────────────────────────────────────────────
class TestTheRealDataAccess:
    def _source(self) -> str:
        return (CLINICAL / "data_access.py").read_text(encoding="utf-8")

    def test_exactly_the_documented_methods_write_before_they_can_refuse(self):
        found = set(write_then_refuse(self._source()))
        allowed = set(ALLOWED_WRITE_THEN_REFUSE)
        assert found - allowed == set(), (
            f"{sorted(found - allowed)} write before they can raise AuthenticationError/AuthorizationError/NotFoundError, "
            "and `transactional` COMMITS on those exceptions: the write would survive the refusal. Either move the "
            "refusal above the first write, make the refusal roll back (see record_pipeline_result), or, if the commit is "
            "deliberate, add the method to ALLOWED_WRITE_THEN_REFUSE with the reason."
        )
        assert allowed - found == set(), (
            f"{sorted(allowed - found)} are on the allow-list but no longer write before refusing: remove them, so the "
            "list stays an exact description and not a blanket exemption."
        )

    def test_login_and_patient_login_are_the_methods_that_opt_out_of_atomic(self):
        tree = ast.parse(self._source())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DataAccess")
        for name in ("login", "patient_login"):
            function = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
            atomic_false = any(
                isinstance(d, ast.Call)
                and getattr(d.func, "id", "") == "auditable"
                and any(
                    k.arg == "atomic" and isinstance(k.value, ast.Constant) and k.value.value is False
                    for k in d.keywords
                )
                for d in function.decorator_list
            )
            assert atomic_false, (
                f"{name} must stay @auditable(atomic=False): its failed-attempt evidence must survive the refusal"
            )

    def test_record_pipeline_result_still_converts_the_helper_refusal_into_a_rollback(self):
        tree = ast.parse(self._source())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DataAccess")
        function = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "record_pipeline_result")
        handlers = [
            h
            for node in ast.walk(function)
            if isinstance(node, ast.Try)
            for h in node.handlers
            if getattr(h.type, "id", "") == "NotFoundError"
        ]
        assert handlers, "the NotFoundError handler that turns a mid-record refusal into a rollback is gone"
        assert any(
            isinstance(n, ast.Raise) and isinstance(n.exc, ast.Call) and getattr(n.exc.func, "id", "") == "RuntimeError"
            for handler in handlers
            for n in ast.walk(handler)
        ), "the handler must re-raise as RuntimeError (not an expected exception), so `transactional` rolls back"

    def test_the_transactional_commit_clause_is_not_what_this_file_changes(self):
        """Characterisation, not endorsement: DBP-31 option A leaves the decorator alone. If someone changes it (option B),
        this fails and the change must be made deliberately, together with the allow-list above."""
        source = self._source()
        body = source[source.index("def transactional(func):") : source.index("class DataAccess:")]
        assert "except (AuthenticationError, AuthorizationError, NotFoundError):" in body
        assert "self._DataAccess__connection.commit()" in body
