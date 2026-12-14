"""
B11 -- A CROSS-TENANT CENSUS OF THE DATA-ACCESS LAYER ITSELF, under the REAL request role (`clinical_web`, tenant bound from a real token).

V1's matrix (test_verify_data11_tenant_matrix.py) proves the DATABASE: on every one of the 40 organisation-scoped tables, bound to A, nothing of B is
visible or writable. It runs raw SQL. This census proves the next layer up: every public data-access method whose required arguments are an
organisation's own identifiers is CALLED, as a fully-privileged organisation-A principal (every human role, real login token), with the identifiers of
ORGANISATION B's rows (each table holds a row for each organisation: V1's `world`), and:

  * the call is refused or finds nothing (NotFound / Authorization / a refusal the domain defines): never a result, never a raw database error
    (an `InsufficientPrivilege` / row-policy error from a path that reaches outside its tenant would be a defect, not a refusal);
  * nothing of B reaches the return value (B's uuids and synthesised values);
  * B's rows, all 40 tables, are byte-identical afterwards (a hash per table and organisation, before and after).
The positive twin runs the same methods with A's OWN identifiers: at least some answer with data, so a refusal above is the tenant and not a
method that cannot work under the role.

HOW MANY, SAID PLAINLY: the methods exercised are counted and printed in the assertion message; the methods that need arguments this census cannot
synthesise (free-text payloads, file paths) are listed as not covered, and a floor on the covered count stops the census from silently shrinking.
"""

import inspect
import re

import pytest

from clinical.data_access import (
    AuthorizationError,
    BcryptHasher,
    ClientDataError,
    DataAccess,
    NotFoundError,
    Session,
)
from clinical.session_tokens import encode_token
from clinical.tests.verify_data11_support import (  # noqa: F401  (fixtures and helpers)
    WEB,
    insert_session,
    login_as,
    new_user,
    snapshot,
    world,
)

# ruff: noqa: F811

ROLES = ("Orderer", "Lab technician", "Interpreter", "Approver", "Auditor", "Legal and Privacy")

# parameter name -> (table, key column) whose row of the OTHER organisation supplies the value
ID_SOURCES = {
    "report_id": ("reports", "id"),
    "original_report_id": ("reports", "id"),
    "order_id": ("orders", "order_id"),
    "patient_id": ("patients", "patient_id"),
    "consent_id": ("consents", "consent_id"),
    "sample_id": ("samples", "sample_id"),
    "interpretation_id": ("interpretations", "id"),
    "parent_interpretation_id": ("interpretations", "id"),
    "vcf_id": ("vcfs", "id"),
    "run_id": ("sequencing_runs", "id"),
    "sequencing_run_id": ("sequencing_runs", "id"),
    "exception_id": ("exceptions", "id"),
    "call_set_id": ("call_sets", "id"),
    "claim_id": ("reviewer_claims", "id"),
    "notification_id": ("retraction_notifications", "id"),
    "retraction_id": ("report_retractions", "id"),
    "test_id": ("tests", "test_id"),
    "target_user_id": ("users", "user_id"),
    "user_id": ("users", "user_id"),
    "target_patient_login_id": ("patient_logins", "patient_login_id"),
    "target_session_id": ("sessions", "session_id"),
    # MIGRATION 0024 / hospital onboarding (WP3): the invitation ids. `staff_invitations` is the 41st organisation table and every `world` organisation holds a row in it
    # (verify_data11_support seeds it), so `revoke_invitation` and `resend_invitation` are exercised here with ORGANISATION B's invitation and must refuse it. Added, nothing
    # loosened: the same three assertions (nothing returned, nothing changed, no path errors) now cover the invitation methods too.
    "invitation_id": ("staff_invitations", "invitation_id"),
}
SCALARS = {
    "reason": "b11 census",
    "note": "b11 census",
    "scope": "testing",
    "required_scope": "testing",
    "kind": "full",
    "role": "Orderer",
    "disabled": True,
    "qc_status": "passed",
    "qc_reason": None,
    "sample_type": "blood",
    "artefact_class": "report",
    "retention_days": 3650,
    "outcome": "confirmed",
    "event": "delivered",
    "action": "acknowledged",
    "category": "sample",
    "reason_code": "probe",
    "owner": "lab",
    "assembly": "GRCh38",
    "record_class": "small_variant",
    "basis": "b11 census basis",
    "new_password": "a long b11 census passphrase 1",
}
#: methods that are NOT safe to call blind here (they would legitimately change something of A's, or need a payload this census cannot make)
SKIP = {"create_organisation", "create_user", "provision_organisation", "log_failed_login", "login", "patient_login"}
ALLOWED_REFUSALS = (NotFoundError, AuthorizationError, ClientDataError, ValueError, KeyError, LookupError, TypeError)


def _required(fn):
    fn = inspect.unwrap(
        fn
    )  # the bound-role harness (CLINICAL_TEST_BOUND_ROLES=1) wraps every method with functools.wraps
    while True:
        free = dict(zip(fn.__code__.co_freevars, (c.cell_contents for c in (fn.__closure__ or ()))))
        if "func" in free and callable(free["func"]):
            fn = free["func"]
        else:
            break
    params = list(inspect.signature(fn).parameters.values())
    if len(params) < 2 or params[1].name != "session":
        return None
    return [
        p.name
        for p in params[2:]
        if p.default is inspect._empty and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    ]


def _methods():
    out = []
    for name, fn in sorted(vars(DataAccess).items()):
        if name.startswith("_") or not inspect.isfunction(fn) or name in SKIP:
            continue
        required = _required(fn)
        if required is None:
            continue
        out.append((name, required))
    return out


def _foreign_value(world, param, org):
    if param in SCALARS:
        return SCALARS[param]
    source = ID_SOURCES.get(param)
    if source is None:
        raise KeyError(param)
    table, column = source
    row = world.conn.execute(f"SELECT {column} FROM {table} WHERE org_id = %s LIMIT 1", (org,)).fetchone()  # noqa: S608
    if row is None:
        raise KeyError(param)
    return row[0]


def _org_snapshot(world, org_id) -> dict[str, tuple]:
    """A content hash and row count of every row of every organisation-scoped table that belongs to `org_id`."""
    out = {}
    for table in world.tables:
        out[table] = world.conn.execute(
            f"SELECT coalesce(md5(string_agg(x::text, '|' ORDER BY x::text)), ''), count(*) FROM {table} x WHERE org_id = %s",  # noqa: S608
            (org_id,),
        ).fetchone()
    return out


def _markers(world, org_id) -> set[str]:
    out = {str(org_id)}
    for table in world.tables:
        for (doc,) in world.conn.execute(f"SELECT row_to_json(t)::text FROM {table} t WHERE org_id = %s", (org_id,)):  # noqa: S608
            out.update(re.findall(r'"([0-9a-f]{8}-[0-9a-f-]{27}|v-[0-9a-f]{12})"', doc))
    out.discard("")
    return out


AUTH_RUN = frozenset(
    {
        "change_own_password",
        "reset_user_password",
        "issue_mfa_enrolment_code",
        "request_mfa_recovery",
        "approve_mfa_recovery",
        "begin_second_factor_enrolment",
        "complete_second_factor_enrolment",
        "change_own_patient_password",
        "patient_reset_accounts",
        "reset_own_patient_password_by_code",
    }
)  # fmt: skip  -- production runs these on the authenticator connection (clinical/credential_endpoints.py), whose reach is NOT tenant-bound


@pytest.fixture(scope="module")
def principal(world):
    """A real, live organisation-A token for a user holding every human role, and a REAL `clinical_web` DataAccess."""
    org_id = world.a
    user = new_user(world.conn, org_id, "census-power@org.test", role="Administrator")
    for role in ROLES:
        world.conn.execute(
            "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) VALUES (%s, %s, %s, %s, now(), %s)",
            (user, org_id, role, user, "b11 census" if role == "Approver" else None),
        )
    raw = insert_session(world.conn, user, org_id)
    sid = world.conn.execute(
        "SELECT session_id FROM sessions WHERE user_id = %s ORDER BY created_at DESC LIMIT 1", (user,)
    ).fetchone()[0]
    connection, auth_connection = login_as(WEB), login_as("clinical_auth")
    web = DataAccess(connection, password_hasher=BcryptHasher(rounds=4), tenant_mode="web")
    web.auth = DataAccess(auth_connection, password_hasher=BcryptHasher(rounds=4), tenant_mode="auth")  # type: ignore[attr-defined]
    yield web, Session(session_id=sid, user_id=user, org_id=org_id, token=encode_token(raw))
    connection.close()
    auth_connection.close()


def _call(web, session, name, kwargs):
    dao = web.auth if name in AUTH_RUN else web
    try:
        return "ok", getattr(dao, name)(session, **kwargs)
    except ALLOWED_REFUSALS as exc:
        return "refused", exc
    except Exception as exc:  # noqa: BLE001
        return "ERROR", exc
    finally:
        dao._DataAccess__connection.rollback()


class TestEveryIdTakingMethodRefusesTheOtherTenantsRow:
    def test_the_census_is_not_vacuous(self, world):
        covered = [
            n
            for n, req in _methods()
            if all(p in ID_SOURCES or p in SCALARS for p in req) and any(p in ID_SOURCES for p in req)
        ]
        assert len(covered) >= 70, len(covered)

    def test_with_the_other_organisations_identifiers_nothing_is_returned_nothing_is_changed_and_no_path_errors(
        self, world, principal
    ):
        web, session = principal
        marker_b = _markers(world, world.b)
        before = _org_snapshot(world, world.b)
        results = {"refused": [], "ok_empty": [], "ok_data": [], "ERROR": [], "not_covered": []}
        for name, required in _methods():
            if not (
                required
                and all(p in ID_SOURCES or p in SCALARS for p in required)
                and any(p in ID_SOURCES for p in required)
            ):
                results["not_covered"].append(name)
                continue
            try:
                kwargs = {p: _foreign_value(world, p, world.b) for p in required}
            except KeyError:
                results["not_covered"].append(name)
                continue
            status, value = _call(web, session, name, kwargs)
            if status == "ERROR":
                results["ERROR"].append((name, f"{type(value).__name__}: {str(value)[:140]}"))
            elif status == "refused":
                results["refused"].append(name)
            else:
                text = repr(value)
                leaked = [m for m in marker_b if m in text]
                if leaked:
                    results["ok_data"].append((name, leaked[:2]))
                else:
                    results["ok_empty"].append(name)
        after = _org_snapshot(world, world.b)
        covered = len(results["refused"]) + len(results["ok_empty"]) + len(results["ok_data"]) + len(results["ERROR"])
        summary = f"{covered} methods exercised ({len(results['refused'])} refused, {len(results['ok_empty'])} answered nothing); not covered: {len(results['not_covered'])}"
        assert not results["ok_data"], ("DATA OF ANOTHER ORGANISATION RETURNED", results["ok_data"])
        assert not results["ERROR"], (
            "a data-access path raised an error that is not a refusal under the request role",
            results["ERROR"],
            summary,
        )
        assert before == after, [
            t for t in before if before[t] != after[t]
        ]  # organisation B's rows, every table, unchanged (A's own audit trail records the refusals: that is A's)
        assert covered >= 70, summary

    def test_positive_twin_with_the_callers_own_identifiers_the_same_read_methods_return_data(self, world, principal):
        """So the refusals above are the tenant and not a method that cannot work under the role: with A's own row the plain readers answer."""
        web, session = principal
        answered = []
        for name in (
            "get_order",
            "get_patient",
            "get_consent",
            "get_sample",
            "get_report",
            "get_interpretation",
            "get_vcf",
            "get_sequencing_run",
            "get_user",
        ):
            required = dict(_methods()).get(name)
            if required is None or not all(p in ID_SOURCES for p in required):
                continue
            kwargs = {p: _foreign_value(world, p, world.a) for p in required}
            status, value = _call(web, session, name, kwargs)
            if status == "ok" and value:
                answered.append(name)
        assert len(answered) >= 4, answered

    def test_negative_control_the_census_would_see_a_leak_if_a_method_returned_the_other_tenants_row(
        self, world, principal
    ):
        """The leak detector itself: the same marker scan, applied to a value that DOES contain B's data, flags it."""
        marker_b = _markers(world, world.b)
        planted = repr({"patient": next(iter(m for m in marker_b if m != str(world.b)))})
        assert [m for m in marker_b if m in planted]
