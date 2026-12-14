"""
clinical/tests/conftest.py
───────────────────────────
The fail-not-skip guard.

THE DEFECT THIS EXISTS FOR: twenty-two tests that skip and twenty-two that
pass produce the same exit code, and CI reports both as a green job. A suite
that silently declines to run is worse than no suite, because the gap stops
being visible -- the dashboard says covered.

So: when CLINICAL_REQUIRE_DB is set (CI sets it), every skip in this package
becomes a failure, and a missing DSN fails at collection before any test
runs. Locally the variable is unset and skipping still works, because a
developer without Postgres should be able to run TestStructuralIsolation
without the suite exploding -- there, a skip really is an honest gap and it
is reported as one.

Deliberately broader than "skips caused by the database": under
CLINICAL_REQUIRE_DB ANY skip fails the run. A skip introduced later for some
other reason would be an equally silent hole in the coverage this job exists
to guarantee, and having to add the exception explicitly is the point.

─── and the reachability gate, added 2026-09-10 ───

All of the above turns on the DSN being SET. Nothing here ever checked that
the database was REACHABLE, and that one word is a second defect with the
opposite shape:

    DSN unset,  database down -> 533 of 580 tests SKIP, exit 0.
                                 A green run of 8% of the suite.
    DSN set,    database down -> 533 ERRORS, one per test, each
                                 "psycopg.errors.ConnectionTimeout:
                                 connection timeout expired".

The first case is what the fail-not-skip guard above already handles. The
second is what _clinical_database_is_reachable handles, and it needs the
gate rather than the guard, because an ERROR is not a skip and no amount of
skip-to-failure conversion touches it.

MEASURED, at 1e70f352 (do not soften these numbers; they are why the fixture
is worth its lines): the error names no host, no port, no database and no
container, so ~500 copies of it arrive immediately after somebody's own edit
and the obvious inference -- "I broke something" -- is the wrong one. Each
copy costs the fixtures' connect_timeout of 10s, or 20s when the DSN uses the
hostname `localhost` rather than 127.0.0.1, because psycopg tries both
address families and each burns the full timeout. `localhost` is what this
repository's own documentation and CI both use, so the DOCUMENTED
configuration is the slow one: roughly three hours of identical, useless
errors.

─── and the disposable-database guard, added 2026-09-12 ───

Every database fixture here runs DROP SCHEMA public CASCADE against the
DSN. A set DSN therefore also needs CLINICAL_TEST_DB_DISPOSABLE=1, checked
before the reachability probe opens anything -- see
clinical/tests/db_guard.py for why it is an opt-in and not a blocklist.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import clinical.data_access as _data_access_at_collection

# TST-N14: a per-test ceiling (default 300 s; see shared/pytest_per_test_timeout.py). The repo root goes on sys.path first so
# this worktree's own shared/ is the one imported.
_repo_root = Path(__file__).resolve().parent.parent.parent
if str(_repo_root) not in sys.path:
    sys.path.insert(0, str(_repo_root))
from shared import pytest_per_test_timeout as _per_test_timeout  # noqa: E402
from shared.pytest_per_test_timeout import pytest_runtest_protocol  # noqa: E402, F401

REQUIRE_DB_ENV = "CLINICAL_REQUIRE_DB"
DSN_ENV = "CLINICAL_TEST_DSN"

# Short ON PURPOSE, and deliberately unlike the fixtures' 10s. This probe asks
# only "is anything listening and willing to talk Postgres", which a healthy
# server answers in milliseconds. The fixtures' 10s is a different question --
# "can a real query get through a possibly-loaded database" -- and it is
# LOAD-BEARING: see the comment at test_identity.py:100, where it was added to
# stop a run blocking past two minutes. DO NOT reach for those 20 values to
# make a down database fail faster. That is what this fixture is for.
PROBE_TIMEOUT_SECONDS = 3

# The hint is printed only for this exact address. Naming a container that a
# machine never had would be a NEW wrong inference, which is the whole defect
# this fixture exists to remove.
SHARED_CONTAINER = "kelly-clinical-test"
SHARED_CONTAINER_PORT = 5433
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _require_db() -> bool:
    return os.getenv(REQUIRE_DB_ENV, "").strip() not in ("", "0", "false", "False")


def pytest_configure(config: pytest.Config) -> None:
    _per_test_timeout.register_marker(config)  # TST-N14
    config.addinivalue_line(
        "markers",
        "final_artifact_gate: run with the D-07 fail-closed release gate ON (see _final_artifact_gate_is_off_unless_asked)",
    )
    config.addinivalue_line(
        "markers",
        "bound_tenancy: run on the production default (bound tenancy) instead of the explicit legacy mode (see _legacy_tenant_mode_unless_bound)",
    )
    config.addinivalue_line(
        "markers",
        "mandatory_mfa: run with the AUTH-15 mandatory second factor ON, the production state (see _staff_mfa_is_off_unless_asked)",
    )
    config.addinivalue_line(
        "markers",
        "password_policy: run with the AUTH-14 password policy and forced-reset gate ON, the production state (see _password_policy_is_off_unless_asked)",
    )
    config.addinivalue_line(
        "markers",
        "staff_network_gate: run with the hospital-network gate ON, the production state (see _staff_network_gate_is_off_unless_asked)",
    )
    config.addinivalue_line(
        "markers",
        "staff_computer_gate: run with the hospital-computer gate ON, the production state (see _staff_computer_gate_is_off_unless_asked)",
    )
    config.addinivalue_line(
        "markers",
        "key_custody_production: run with the D-09 two-custodian key custody enforced, the production state (see _key_custody_legacy_single_key_unless_asked)",
    )
    _pytest_configure_database_requirement(config)


def _pytest_configure_database_requirement(config: pytest.Config) -> None:
    """
    Fail at collection, not at test time, when the job demands a database and
    has not been given one. UsageError exits pytest with code 4 before a
    single test runs, so a misconfigured CI job cannot report a green
    "0 failed" for a suite it never executed.
    """
    if not _require_db():
        return
    if not os.getenv(DSN_ENV):
        raise pytest.UsageError(
            f"{REQUIRE_DB_ENV} is set but {DSN_ENV} is not. This job exists to run the "
            "identity suite against a real PostgreSQL; refusing to run a suite that "
            "would skip and report success."
        )


@pytest.hookimpl(hookwrapper=True, trylast=True)
def pytest_runtest_makereport(item, call):
    """
    Convert every skip into a failure while CLINICAL_REQUIRE_DB is set.

    A hookwrapper on the report rather than a collection-time check on
    purpose: it catches skips from every source -- the requires_db marker,
    `pytest.importorskip` for psycopg, a `pytest.skip()` inside a fixture,
    an xfail that turned into a skip. A collection-time check only sees the
    markers, and the ones that bite are the runtime ones.
    """
    outcome = yield
    if not _require_db():
        return
    report = outcome.get_result()
    if report.skipped and "LOCAL-ONLY:" in str(getattr(report, "longrepr", "")):
        return  # the ONE sanctioned skip: a property that needs server binaries / a server log this machine lacks (clinical/tests/pg_server_log.py)
    if report.skipped:
        report.outcome = "failed"
        reason = getattr(report, "longrepr", None)
        report.longrepr = (
            f"SKIPPED WITH {REQUIRE_DB_ENV} SET -- treated as a failure.\n"
            f"This job must actually execute every test; a skip here is a silent "
            f"coverage hole, not an honest gap.\nOriginal skip reason: {reason}"
        )


def _address_only(dsn: str) -> tuple[str, str, str]:
    """
    host, port, dbname -- AND NOTHING ELSE, EVER.

    The DSN carries a password. A pytest banner goes straight into CI logs and
    into pasted bug reports, so the raw string must never reach one. This
    returns three fields by name rather than redacting the original, because
    redaction is a blacklist and a blacklist is one new DSN parameter away from
    leaking.
    """
    try:
        from psycopg.conninfo import conninfo_to_dict

        parsed = conninfo_to_dict(dsn)
        host = str(parsed.get("host") or "(default)")
        port = str(parsed.get("port") or 5432)
        dbname = str(parsed.get("dbname") or "(default)")
        return host, port, dbname
    except Exception:
        # An unparseable DSN is still a real failure worth reporting; we just
        # cannot name the address. Say that, rather than printing the string.
        return "(unparseable DSN)", "(unknown)", "(unknown)"


def _unreachable_message(host: str, port: str, dbname: str, exc: BaseException) -> str:
    """
    Build the banner. A PURE FUNCTION on purpose, and this is not tidiness:
    the container hint fires only for a local 5433, which is precisely the
    address of a container this code is forbidden to connect to. Extracting
    the message is the only way to DEMONSTRATE that branch rather than assert
    it -- and an unexercised branch in an error path is where wrong advice
    lives, because nothing ever reads it until the day it is wrong.
    """
    lines = [
        "",
        f"{DSN_ENV} is set, but nothing is answering at host={host} port={port} dbname={dbname}.",
        f"  ({type(exc).__name__}: {exc})",
        "",
        "This is almost certainly the database being DOWN, not a fault in your changes.",
        "Refusing to run: without this check every database test in this package errors",
        "separately, each waiting out its own 10s connection timeout (20s when the DSN",
        "uses the hostname 'localhost'), and none of those errors names an address.",
        "",
    ]
    if host in LOCAL_HOSTS and port == str(SHARED_CONTAINER_PORT):
        lines += [
            "That address is where this floor's shared container listens. To check and start it:",
            f"    docker ps -a --filter name={SHARED_CONTAINER}",
            f"    docker start {SHARED_CONTAINER}",
            "A container's RUNNING STATE does not survive a reboot, and nothing in the",
            "repository records it. Starting it is safe; do not stop, remove or clean it.",
            "BUT THIS SUITE DROPS THE SCHEMA OF WHATEVER IT RUNS AGAINST: if that container",
            "is shared, running here erases it. Use a disposable container of your own",
            "(see clinical/tests/db_guard.py).",
            "",
        ]
    else:
        lines += [
            f"Start whatever provides that address, or unset {DSN_ENV} to run the",
            "offline tests only (they will then report as skips, which is honest).",
            "",
        ]
    return "\n".join(lines)


@pytest.fixture(scope="session", autouse=True)
def _clinical_database_is_reachable() -> None:
    """
    Fail once, in three seconds, instead of ~500 times over three hours.

    WHAT THIS IS: the local equivalent of the health gate CI already has. The
    clinical-tests job in .github/workflows/pytest.yml declares its Postgres as
    a service with `--health-cmd pg_isready`, so it cannot run a single test
    against a database that is not ready. The dependency is fully declared in
    exactly one place -- and that place is the one a human never runs. This
    gives the local suite the same property.

    WHY IT EXITS RATHER THAN SKIPS: setting CLINICAL_TEST_DSN is an explicit
    request for database coverage. Skipping in response would recreate the very
    defect the fail-not-skip guard above exists to prevent, and under
    CLINICAL_REQUIRE_DB it would be converted back into a failure anyway.

    WHAT IT COSTS, STATED SO NOBODY IS SURPRISED: pytest.exit stops the whole
    session, including the ~47 tests in this package that need no database at
    all. That is deliberate. The alternative is a partial run that reports
    success, which is this package's founding complaint. To run the offline
    tests deliberately, UNSET the DSN -- then the skips are honest and are
    reported as skips.

    WHAT IT DOES NOT DO: it does not start anything. A suite that can start
    shared infrastructure is a suite that can later be given permission to
    restart it, and this container is shared with other people's work. It would
    also hide the dependency again, which is the opposite of the point.
    """
    dsn = os.getenv(DSN_ENV)
    if not dsn:
        return  # the skip path above is correct and already honest

    # FIRST, before any connection: every database fixture in this package
    # drops the schema of the database the DSN names. A DSN alone is not
    # consent to that -- see clinical/tests/db_guard.py.
    from clinical.tests.db_guard import claim_database, exit_unless_disposable

    exit_unless_disposable(dsn)
    # ... and one run per database: a second run would DROP SCHEMA under this one (db_guard.claim_database).
    claim_database(dsn)

    try:
        import psycopg
    except ImportError:
        # Not our failure to report. The individual fixtures already handle a
        # missing driver, and swallowing it here would hide it.
        return

    try:
        with psycopg.connect(dsn, connect_timeout=PROBE_TIMEOUT_SECONDS):
            return
    except Exception as exc:
        host, port, dbname = _address_only(dsn)
        pytest.exit(_unreachable_message(host, port, dbname, exc), returncode=4)


@pytest.fixture(autouse=True)
def _legacy_tenant_mode_unless_bound(request, _staff_mfa_is_off_unless_asked, monkeypatch):
    """
    DATA-11 cutover. The production default is BOUND: requests connect as `clinical_web` with a 256-bit session token, logins as
    `clinical_auth`, workers as `clinical_worker` (clinical/tenancy.py). The ~4,000 pre-cutover tests build sessions as UUIDs and run
    as the database owner, so they are pinned to the explicit legacy mode HERE, per test. A test carrying `@pytest.mark.bound_tenancy`
    runs on the production default; test_stab_data11_application_cutover.py is the end-to-end proof of that mode, with real logins
    for all five roles. A structural test fails if this fixture ever stops being the only place the suite selects legacy mode.

    VF-25: `_staff_mfa_is_off_unless_asked` is requested BEFORE `monkeypatch` on purpose. This is the first autouse fixture that asks for
    `monkeypatch`, so the order here fixes the order of both set-up and tear-down for every test: the MFA pin is set up first and
    therefore torn down LAST, after the test's own `monkeypatch.undo()`. In the other order a test that does
    `monkeypatch.setattr(data_access_module, <the pin>, True)` on top of the suite's OFF pin had its patch undone AFTER the pin and
    wrote the OFF value back, leaving the policy OFF for whatever ran next (see docs/review/VF25_MFA_PIN_INVESTIGATION.md).
    """
    from clinical.tests import bound_roles

    if request.node.get_closest_marker("bound_tenancy") is not None:
        monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
        if bound_roles.mfa_assist_for(request.node.nodeid, request.node.get_closest_marker("mandatory_mfa") is not None) and not os.getenv("CLINICAL_TOTP_SECRET_KEYS"):
            monkeypatch.setenv("CLINICAL_TOTP_SECRET_KEYS", bound_roles.MFA_KEY)  # W9: the app decrypts the factors the harness enrols
        return

    if bound_roles.enabled() and bound_roles.exemption(request.node.nodeid) is None and os.getenv(DSN_ENV):
        # B11, opt-in only (CLINICAL_TEST_BOUND_ROLES=1): the production default (bound mode, a real DSN per restricted role) instead of
        # the explicit legacy pin, so HTTP-level tests reach the database as clinical_web / clinical_auth / clinical_worker.
        bound_roles.bound_environment(
            monkeypatch,
            os.environ[DSN_ENV],
            mfa_assist=bound_roles.mfa_assist_for(request.node.nodeid, request.node.get_closest_marker("mandatory_mfa") is not None),
        )
        return
    monkeypatch.setenv("CLINICAL_TENANT_MODE", "legacy")


@pytest.fixture(autouse=True)
def _readiness_cache_is_off_and_connection_gates_are_fresh(monkeypatch):
    """
    AUTH-12. The readiness probe remembers its answer for a few seconds in production (`clinical.app._READINESS_CACHE`); the suite's
    probe tests change the database between calls and must see the change at once, so the cache is pinned OFF here, per test. The
    cache itself is proved, with an explicit TTL, in test_stab_auth12_connection_bound_and_readyz.py. The per-role request
    connection gates are rebuilt per test so a test that sets a limit cannot leak it into the next.
    """
    import sys

    monkeypatch.setenv("CLINICAL_READYZ_CACHE_SECONDS", "0")  # TTL 0: the cache never stores, so there is nothing to clear
    endpoints = sys.modules.get("clinical.endpoints")  # not imported here: a test that never loads it needs no gates reset
    if endpoints is not None:
        endpoints._reset_connection_gates()
    yield
    endpoints = sys.modules.get("clinical.endpoints")
    if endpoints is not None:
        endpoints._reset_connection_gates()


@pytest.fixture(autouse=True)
def _login_throttles_start_empty_and_in_process(monkeypatch):
    """
    BE-008. Two pins, both per test.

    1. EMPTY COUNTERS. The login throttles are process-global (a 10-per-minute window per source address), so a test that logged in
       repeatedly left its attempts for whichever test ran next from the same address. `test_onb_platform_separation ...
       operator_password_is_no_tenant_password` answered 429 instead of 401 in a large combined run and passed alone: that was this
       leak, not a defect in the test. Every throttle is cleared before and after every test, so no test depends on what ran before it.
    2. IN-PROCESS BACKEND. The suite runs the throttle's in-process layer only (`CLINICAL_THROTTLE_BACKEND=memory`), so ~4,000 tests do not
       share one database table of counters. The shared backend is proved by test_be008_shared_throttle.py, which selects it explicitly.
    """
    import sys

    monkeypatch.setenv("CLINICAL_THROTTLE_BACKEND", "memory")
    shared = sys.modules.get("clinical.shared_throttle")
    if shared is not None:
        shared.reset_all()
    yield
    shared = sys.modules.get("clinical.shared_throttle")
    if shared is not None:
        shared.reset_all()


#: the production value, read ONCE at collection (before any fixture has pinned anything): what the restore branches put back, so the
#: harness never writes a literal policy value of its own
_PRODUCTION_STAFF_MFA_MANDATORY = _data_access_at_collection._STAFF_MFA_MANDATORY


@pytest.fixture(autouse=True)
def _staff_mfa_is_off_unless_asked(request):
    """
    AUTH-15 (founder decision, MANDATORY). Production code refuses every staff account that has no enrolled second factor: no session
    at login, no surviving session, no gated action (`clinical.data_access._STAFF_MFA_MANDATORY`, True, readable by no environment
    variable). About four thousand older tests create users with a password only and are about something else. For them, and only for
    them, the policy is switched OFF here, per test.

    WHAT KEEPS THIS HONEST: a test carrying `@pytest.mark.mandatory_mfa` runs with the policy ON; `test_closure_auth15_mandatory_mfa.py`
    proves the production default is True, that no environment variable reads it, that this fixture is the only place the suite turns it
    off, and then exercises every refusal, the enrolment, authentication, recovery and bypass attempts for every staff role.
    """
    import clinical.data_access as data_access_module

    production_value = _PRODUCTION_STAFF_MFA_MANDATORY
    if request.node.get_closest_marker("mandatory_mfa") is not None:
        # the production default, restored explicitly: a pinned test whose own `monkeypatch` is torn down AFTER this fixture's pin
        # (the autouse tenant-mode fixture requests `monkeypatch` first) re-applies the pinned OFF value on its way out and would
        # otherwise leave it behind for the next test that expects the production state
        data_access_module._STAFF_MFA_MANDATORY = production_value
        try:
            yield
        finally:
            data_access_module._STAFF_MFA_MANDATORY = production_value  # VF-25: whatever the test did, the next one starts from production
        return
    from clinical.tests import bound_roles

    if bound_roles.mfa_assist_for(request.node.nodeid, False):
        data_access_module._STAFF_MFA_MANDATORY = production_value  # same reason as above
        try:
            yield  # W9, opt-in only (CLINICAL_TEST_BOUND_ROLES_MFA=1): the policy stays at its production default and the harness enrols the users
        finally:
            data_access_module._STAFF_MFA_MANDATORY = production_value  # VF-25: as above
        return

    # ITS OWN MonkeyPatch, not the test's: about ten older tests call `monkeypatch.undo()` to drop their own patches mid-test, which
    # would silently also drop this pin and switch the policy ON underneath a test that is about something else.
    pin = pytest.MonkeyPatch()
    pin.setattr(data_access_module, "_STAFF_MFA_MANDATORY", False)
    try:
        yield
    finally:
        pin.undo()
        data_access_module._STAFF_MFA_MANDATORY = production_value  # VF-25: production after the test, not "what it was before this pin"


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """
    VF-25 PERMANENT GUARD. After every test's teardown (every function-scoped fixture finalised, `monkeypatch` included) the MFA pin
    must hold its PRODUCTION value. If it does not, the pin is put back (so one leak is reported once, against the test that caused it,
    and cannot corrupt the next test) and that test ERRORS at teardown, naming the value. `_staff_mfa_is_off_unless_asked` already
    restores in every branch; this hook is what notices if anything ever defeats it (a fixture reordering, a new branch, a test that
    writes the module global from another fixture). Proved to fire in test_vf25_mfa_pin_guard.py.
    """
    import sys

    in_flight = None
    try:
        return (yield)
    except BaseException as exc:  # noqa: BLE001 - a teardown error of the test itself is reported as it is; the pin is still checked below
        in_flight = exc
        raise
    finally:
        import clinical.data_access as data_access_module

        found = data_access_module._STAFF_MFA_MANDATORY
        if found is not _PRODUCTION_STAFF_MFA_MANDATORY:
            data_access_module._STAFF_MFA_MANDATORY = _PRODUCTION_STAFF_MFA_MANDATORY
            if in_flight is None and sys.exc_info()[0] is None:
                pytest.fail(
                    f"VF-25: {item.nodeid} left the staff MFA pin at {found!r} after teardown; the production value is "
                    f"{_PRODUCTION_STAFF_MFA_MANDATORY!r}. The pin has been restored; the test (or a fixture) that wrote it must restore it.",
                    pytrace=False,
                )


@pytest.fixture(scope="session", autouse=True)
def _password_policy_pin_for_module_scoped_fixtures():
    """
    AUTH-14 (see `_password_policy_is_off_unless_asked`): the SESSION-wide half of the pin. A few older modules build their world in a
    MODULE-scoped fixture (users with throw-away passwords), which is set up before any function-scoped fixture runs, so the pin must
    already be in place for them. ITS OWN MonkeyPatch, undone at the end of the session.
    """
    import clinical.password_policy as password_policy_module

    pin = pytest.MonkeyPatch()
    pin.setattr(password_policy_module, "PASSWORD_POLICY_ENFORCED", False)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(autouse=True)
def _password_policy_is_off_unless_asked(request, _password_policy_pin_for_module_scoped_fixtures):
    """
    AUTH-14 (founder decision, Option A: 12-character minimum, local common-password blocklist, identity checks, and ENFORCED PASSWORD
    RESET BEFORE NORMAL ACCESS). Production code applies all of it (`clinical.password_policy.PASSWORD_POLICY_ENFORCED`, True, readable
    by no environment variable). Thousands of older tests create users with throw-away passwords ("pw", "x") and use sessions of
    accounts flagged `password_reset_required` for other routes; they are about something else. For them, and only for them, the
    policy is switched OFF here, per test. The long-passphrase STORAGE (more than 72 bytes) and the 1024-byte ceiling are not part of
    the switch and are always on.

    WHAT KEEPS THIS HONEST: a test carrying `@pytest.mark.password_policy` runs with the policy ON (or switches it on itself with the
    `_policy_on` pattern of test_closure_auth15_mandatory_mfa.py, after the shared fixtures that create throw-away users have been
    built); `test_closure_auth14_password_policy.py` proves the production default is True, that no environment variable reads it,
    and that the two conftests are the only places that turn it off.
    """
    import clinical.password_policy as password_policy_module

    # ITS OWN MonkeyPatch, not the test's: tests that call `monkeypatch.undo()` mid-test must not drop this pin (see the MFA pin above).
    pin = pytest.MonkeyPatch()
    pin.setattr(password_policy_module, "PASSWORD_POLICY_ENFORCED", request.node.get_closest_marker("password_policy") is not None)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(scope="session", autouse=True)
def _staff_network_gate_pin_for_module_scoped_fixtures():
    """Migration 0051 (see `_staff_network_gate_is_off_unless_asked`): the SESSION-wide half of the pin, for module-scoped fixtures that sign
    staff in over HTTP before any function-scoped fixture runs. ITS OWN MonkeyPatch, undone at the end of the session."""
    import clinical.staff_network as staff_network_module

    pin = pytest.MonkeyPatch()
    pin.setattr(staff_network_module, "STAFF_NETWORK_GATE_ENFORCED", False)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(scope="session", autouse=True)
def _staff_computer_gate_pin_for_module_scoped_fixtures():
    """Migration 0054 (see `_staff_computer_gate_is_off_unless_asked`): the SESSION-wide half of the pin, for module-scoped fixtures that sign
    staff in over HTTP before any function-scoped fixture runs. ITS OWN MonkeyPatch, undone at the end of the session."""
    import clinical.staff_computers as staff_computers_module

    pin = pytest.MonkeyPatch()
    pin.setattr(staff_computers_module, "STAFF_COMPUTER_GATE_ENFORCED", False)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(autouse=True)
def _staff_computer_gate_is_off_unless_asked(request, _staff_computer_gate_pin_for_module_scoped_fixtures):
    """
    HOSPITAL COMPUTERS ONLY (migration 0054). Production code refuses every staff sign-in and request from a browser that holds no key of
    one of the organisation's registered computers (`clinical.staff_computers.STAFF_COMPUTER_GATE_ENFORCED`, True, readable by no
    environment variable). Thousands of older tests sign in from no registered computer and are about something else; for them the gate is
    switched OFF here, per test. A test carrying `@pytest.mark.staff_computer_gate` runs with it ON; `test_staff_computer_gate.py` proves
    the production default is True, that no environment variable reads it, and that only the conftests and the demo server turn it off.
    """
    import clinical.staff_computers as staff_computers_module

    pin = pytest.MonkeyPatch()
    pin.setattr(
        staff_computers_module, "STAFF_COMPUTER_GATE_ENFORCED", request.node.get_closest_marker("staff_computer_gate") is not None
    )
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(autouse=True)
def _staff_network_gate_is_off_unless_asked(request, _staff_network_gate_pin_for_module_scoped_fixtures):
    """
    HOSPITAL NETWORK ONLY (migration 0051). Production code refuses every staff request, sign-in and session from outside the
    organisation's own network list (`clinical.staff_network.STAFF_NETWORK_GATE_ENFORCED`, True, readable by no environment variable).
    The suite's TestClient connects from the peer name "testclient", which is not an IP address and so is inside no network; thousands
    of older tests are about something else. For them, and only for them, the gate is switched OFF here, per test.

    WHAT KEEPS THIS HONEST: a test carrying `@pytest.mark.staff_network_gate` runs with the gate ON and connects from a REAL address
    (`onb_http_support.make_client(ip)`); `test_staff_network_gate.py` proves the production default is True, that no environment
    variable reads it, and that the two conftests are the only places that turn it off.
    """
    import clinical.staff_network as staff_network_module

    # ITS OWN MonkeyPatch, not the test's: tests that call `monkeypatch.undo()` mid-test must not drop this pin (see the MFA pin above).
    pin = pytest.MonkeyPatch()
    pin.setattr(
        staff_network_module, "STAFF_NETWORK_GATE_ENFORCED", request.node.get_closest_marker("staff_network_gate") is not None
    )
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(scope="session", autouse=True)
def _key_custody_legacy_pin_for_module_scoped_fixtures():
    """D-09 (see `_key_custody_legacy_single_key_unless_asked`): the SESSION-wide half of the pin, for module-scoped fixtures. ITS OWN
    MonkeyPatch, undone at the end of the session."""
    import clinical.key_custody as key_custody_module

    pin = pytest.MonkeyPatch()
    pin.setattr(key_custody_module, "LEGACY_SINGLE_KEY_ACCEPTED", True)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(autouse=True)
def _key_custody_legacy_single_key_unless_asked(request, _key_custody_legacy_pin_for_module_scoped_fixtures):
    """
    D-09 (founder decision: two DISTINCT custodians for key access, neither acting alone). Production code accepts the TOTP
    secret-encryption key ONLY as two shares in two separately mounted files (`clinical.key_custody`); the old single-key variable
    `CLINICAL_TOTP_SECRET_KEYS` is accepted only while `clinical.key_custody.LEGACY_SINGLE_KEY_ACCEPTED` is True (False in production,
    readable by no environment variable). About a hundred older tests configure that variable directly because they are about
    something else. For them, and only for them, the explicit LEGACY pin is on here, per test.

    WHAT KEEPS THIS HONEST: a test carrying `@pytest.mark.key_custody_production` runs with the legacy form REFUSED;
    `test_closure_d09_key_custody.py` proves the production default is False, that no environment variable reads it, that this fixture
    and its twin in geper/api/tests/conftest.py are the only places that set it, and that the service refuses one share, mismatched
    or tampered shares and the old single key.
    """
    import clinical.key_custody as key_custody_module

    pin = pytest.MonkeyPatch()  # its own: a test's `monkeypatch.undo()` must not drop it
    pin.setattr(key_custody_module, "LEGACY_SINGLE_KEY_ACCEPTED", request.node.get_closest_marker("key_custody_production") is None)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(autouse=True)
def _final_artifact_gate_is_off_unless_asked(request, monkeypatch):
    """
    D-07 (founder decision, FAIL CLOSED): production code refuses to release any report that has no stored, verified final signed
    artefact (`DataAccess._ENFORCE_FINAL_ARTIFACT_GATE`, True). About two hundred older tests release reports in order to test OTHER
    properties of release (consent, retraction, supersession, who may release, the portal's view) and never produce a final artefact.
    For them, and only for them, the gate is switched OFF here, per test.

    WHAT KEEPS THIS HONEST: a test carrying `@pytest.mark.final_artifact_gate` runs with the gate ON and a real in-memory store;
    `test_stab_d07_final_artifact_gate.py` proves the production default is True and that every refusal, every consumer and every
    corruption case holds; and a structural test fails if this fixture ever stops being the only thing that turns the gate off.
    """
    if request.node.get_closest_marker("final_artifact_gate") is not None:
        return
    from clinical.data_access import DataAccess

    monkeypatch.setattr(DataAccess, "_ENFORCE_FINAL_ARTIFACT_GATE", False)



@pytest.fixture
def emulated_s3_endpoint_pin():
    """
    VF-11 (W6): the ONE place the test-only S3 endpoint override is switched on. `clinical.artifact_store.TEST_ENDPOINT_OVERRIDE_ENABLED`
    is False in production and no environment variable can change it; a test that needs to point the store at a LOOPBACK emulator
    (moto) asks for this fixture by name. Opt-in, never autouse. Its own MonkeyPatch, like the other pins in this file.
    `test_w6_s3_endpoint_selection.py` proves the production default and that the pin lives only in conftest files and the runner.
    """
    import clinical.artifact_store as artifact_store_module

    pin = pytest.MonkeyPatch()
    pin.setattr(artifact_store_module, "TEST_ENDPOINT_OVERRIDE_ENABLED", True)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(scope="session", autouse=True)
def _bound_roles_session():
    """B11 (opt-in, CLINICAL_TEST_BOUND_ROLES=1): install the role-routing harness once. A default run does nothing here."""
    from clinical.tests import bound_roles

    if not bound_roles.enabled() or not os.getenv(DSN_ENV):
        yield
        return
    bound_roles.ensure_login_roles(os.environ[DSN_ENV], ("clinical_web", "clinical_worker", "clinical_auth", "clinical_app", "clinical_retention"))
    bound_roles.install()
    try:
        yield
    finally:
        bound_roles.activate(False)
        bound_roles.dump_sql()
        bound_roles.dump_http()
        bound_roles.dump_unbound()
        bound_roles.uninstall()


@pytest.fixture(autouse=True)
def _bound_roles_for_test(request, _bound_roles_session, _legacy_tenant_mode_unless_bound):
    """B11: switch the harness on for this test unless the classification exempts it; record what ran under a restricted role."""
    from clinical.tests import bound_roles

    if not bound_roles.enabled() or not os.getenv(DSN_ENV):
        yield
        return
    reason = bound_roles.exemption(request.node.nodeid)
    bound_roles.reset_test_counters()
    bound_roles.activate(reason is None, bound_roles.mfa_assist_for(request.node.nodeid, request.node.get_closest_marker("mandatory_mfa") is not None))
    if reason is not None:
        # an exempt test runs exactly as in the default run, including any process it spawns: the option must not leak into it
        request.getfixturevalue("monkeypatch").delenv(bound_roles.ENV, raising=False)
    try:
        yield
    finally:
        bound_roles.activate(False)
        path = os.environ.get(bound_roles.STATS_ENV)
        if path:
            bound_roles.write_stats(
                path,
                {"nodeid": request.node.nodeid, "exempt": reason, "calls": bound_roles.test_counters()},
            )
