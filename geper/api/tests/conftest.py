"""
api/tests/conftest.py
─────────────────────
A real clinical PostgreSQL for the API/worker tests that link a pipeline
run to clinical records.

Same contract as clinical/tests, through the same guard
(clinical/tests/db_guard.py):

  - CLINICAL_TEST_DSN unset: tests that need the database SKIP (honest
    locally) -- unless CLINICAL_REQUIRE_DB is set, in which case they FAIL.
    CI sets it in the geper job, so a missing or misnamed service cannot
    turn this coverage into a green row of skips.
  - CLINICAL_TEST_DSN set without CLINICAL_TEST_DB_DISPOSABLE=1: the whole
    session stops before any connection, because `clinical_conn` drops the
    schema of the database the DSN names before every test.

Only tests that request `clinical_conn` (directly or through a fixture
built on it) touch the database; the rest of this package is unaffected.
"""

from __future__ import annotations

import os

import pytest

from clinical.tests import db_guard


@pytest.fixture(autouse=True)
def _legacy_tenant_mode(request, monkeypatch):
    """DATA-11 cutover: the in-process worker/API tests build the clinical service with the owner connection and UUID sessions, so
    they run in the explicit legacy tenant mode (the production default is bound; see clinical/tenancy.py)."""
    from clinical.tests import bound_roles

    if bound_roles.enabled() and bound_roles.exemption(request.node.nodeid) is None and os.getenv(db_guard.DSN_ENV):
        # W9 / B11, opt-in only (CLINICAL_TEST_BOUND_ROLES=1): the production default (bound mode, a real DSN per restricted role) instead of
        # the explicit legacy pin; the DataAccess objects the tests build over the owner connection run under the restricted roles
        # (see the two fixtures at the end of this file and clinical/tests/bound_roles.py).
        bound_roles.bound_environment(monkeypatch, os.environ[db_guard.DSN_ENV])
        return
    monkeypatch.setenv("CLINICAL_TENANT_MODE", "legacy")


@pytest.fixture(autouse=True)
def _staff_mfa_is_off_for_the_in_process_service():
    """AUTH-15 (mandatory second factor, founder decision): production code refuses every staff account with no enrolled factor. The
    in-process worker/API tests log staff in with a password only and are about the sign-off tool, not authentication, so the policy
    is pinned OFF here, per test, exactly as in clinical/tests/conftest.py (which proves it is ON by default and exercises it). Its own
    MonkeyPatch, so a test's `monkeypatch.undo()` cannot drop it."""
    try:
        import clinical.data_access as data_access_module
    except ImportError:  # the clinical package's own dependencies are absent: nothing here can use the service
        yield
        return
    pin = pytest.MonkeyPatch()
    pin.setattr(data_access_module, "_STAFF_MFA_MANDATORY", False)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(scope="session", autouse=True)
def _password_policy_is_off_for_module_scoped_fixtures():
    """AUTH-14: the SESSION-wide half of the pin below (module-scoped fixtures are built before function-scoped ones). Its own
    MonkeyPatch, undone at the end of the session."""
    try:
        import clinical.password_policy as password_policy_module
    except ImportError:
        yield
        return
    pin = pytest.MonkeyPatch()
    pin.setattr(password_policy_module, "PASSWORD_POLICY_ENFORCED", False)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(autouse=True)
def _password_policy_is_off_for_the_in_process_service():
    """AUTH-14 (password policy and forced reset before normal access, founder decision): production code applies it
    (`clinical.password_policy.PASSWORD_POLICY_ENFORCED`, True). These in-process tests create staff with short throw-away passwords
    and are about the sign-off tool, so the policy is pinned OFF here, per test, exactly as in clinical/tests/conftest.py (which proves
    it is ON by default and exercises it). Its own MonkeyPatch, so a test's `monkeypatch.undo()` cannot drop it."""
    try:
        import clinical.password_policy as password_policy_module
    except ImportError:  # the clinical package's own dependencies are absent: nothing here can use the service
        yield
        return
    pin = pytest.MonkeyPatch()
    pin.setattr(password_policy_module, "PASSWORD_POLICY_ENFORCED", False)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(scope="session", autouse=True)
def _staff_network_gate_is_off_for_the_in_process_service():
    """Migration 0051 (hospital network only): production code refuses every staff request from outside the organisation's own network
    list (`clinical.staff_network.STAFF_NETWORK_GATE_ENFORCED`, True). These in-process tests reach the clinical app through a TestClient
    whose peer is the name "testclient" (no address) and are about the sign-off tool, so the gate is pinned OFF here, exactly as in
    clinical/tests/conftest.py (which proves it is ON by default and exercises it). Its own MonkeyPatch, undone at the end of the session."""
    try:
        import clinical.staff_network as staff_network_module
    except ImportError:
        yield
        return
    pin = pytest.MonkeyPatch()
    pin.setattr(staff_network_module, "STAFF_NETWORK_GATE_ENFORCED", False)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(scope="session", autouse=True)
def _staff_computer_gate_is_off_for_the_in_process_service():
    """Migration 0058 (hospital computers only): as the network gate above, the registered-computer gate
    (`clinical.staff_computers.STAFF_COMPUTER_GATE_ENFORCED`, True) is pinned OFF for these in-process sign-off tests. Its own MonkeyPatch."""
    try:
        import clinical.staff_computers as staff_computers_module
    except ImportError:
        yield
        return
    pin = pytest.MonkeyPatch()
    pin.setattr(staff_computers_module, "STAFF_COMPUTER_GATE_ENFORCED", False)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(autouse=True)
def _manifest_signing_key_dir():
    """RPT-22 (digitally signed local run manifests, founder decision): the policy is always on in production code (no switch). The
    sign-off tests need a key to exist, so each test gets its OWN temporary key directory (a fresh Ed25519 key outside every run
    directory), set through its OWN MonkeyPatch. Same fixture as geper/tests/conftest.py; the policy itself is not weakened."""
    import shutil
    import tempfile

    try:
        from review import manifest_signing
    except ImportError:  # the geper package's own dependencies are absent: nothing here can sign
        yield None
        return
    key_dir = tempfile.mkdtemp(prefix="geper-signing-keys-")
    manifest_signing.generate_key(key_dir)
    pin = pytest.MonkeyPatch()
    pin.setenv(manifest_signing.KEY_DIR_ENV, key_dir)
    try:
        yield key_dir
    finally:
        pin.undo()
        shutil.rmtree(key_dir, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _key_custody_legacy_pin_for_the_in_process_service():
    """D-09 (two distinct custodians for key access): production code accepts the TOTP secret-encryption key only as two shares in two
    separately mounted files; the old single-key variable is accepted only while `clinical.key_custody.LEGACY_SINGLE_KEY_ACCEPTED` is
    True (False in production). These in-process tests configure the old variable directly and are about the sign-off tool, so the
    explicit LEGACY pin is on here, exactly as in clinical/tests/conftest.py (which proves production refuses it). Its own MonkeyPatch,
    undone at the end of the session."""
    try:
        import clinical.key_custody as key_custody_module
    except ImportError:
        yield
        return
    pin = pytest.MonkeyPatch()
    pin.setattr(key_custody_module, "LEGACY_SINGLE_KEY_ACCEPTED", True)
    try:
        yield
    finally:
        pin.undo()


@pytest.fixture(autouse=True)
def _immutable_artifact_store(monkeypatch):
    """D-07: the clinical service writes the final signed artefacts to an immutable object store and refuses to finalise or release
    without one (fail closed). The tests that drive the in-process service end to end get a TEST DOUBLE for it (an in-memory,
    versioned, lock-honouring store; NOT a real provider) so what they check, the sign-off tool's behaviour, is unchanged. The store
    is yielded so a test can read the stored bytes back."""
    try:
        from clinical.artifact_store import InMemoryObjectStore
        from clinical.data_access import DataAccess
    except ImportError:  # the clinical package's own dependencies are absent: nothing here can use the service
        yield None
        return
    store = InMemoryObjectStore()
    monkeypatch.setattr(DataAccess, "_artifact_settings", lambda self: (store, 7))
    yield store


@pytest.fixture(autouse=True)
def vcf_root(tmp_path, monkeypatch):
    """
    The one approved VCF root (`GEPER_VCF_ROOT`, see api/vcf_paths.py), fresh per test. A submitted VCF is only accepted
    from inside its organisation's directory below it, so tests put theirs there with `place_vcf`.
    """
    root = tmp_path / "vcf-root"
    root.mkdir()
    monkeypatch.setenv("GEPER_VCF_ROOT", str(root))
    return root


#: owner rule (clinical/panel_scope.py): a report is limited to the genes of the ordered panel. The tests these fixtures order
#: list the genes their synthetic engines name on every variant -- e2e_engine.py ("SIMULATED-ENGINE") and standin_engine.py
#: ("STANDIN") -- so the variants those engines write are in the ordered panel and reported, as for a real panel order.
SYNTHETIC_ENGINE_PANEL = ("SIMULATED-ENGINE", "STANDIN")


def place_vcf(root, org_id, text, name="input.vcf", sample=None):
    """Write a VCF into `org_id`'s directory under the approved root and return its path as a string.

    `sample` (D-02): the platform sample UUID the VCF's one sample column must equal; it replaces the fixtures' placeholder
    column name `sample1`."""
    if sample is not None:
        text = text.replace("sample1", str(sample))
    directory = root / str(org_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return str(path)


@pytest.fixture(scope="session")
def clinical_dsn() -> str:
    dsn = os.getenv(db_guard.DSN_ENV)
    if not dsn:
        if db_guard.require_db():
            pytest.fail(
                f"{db_guard.REQUIRE_DB_ENV} is set but {db_guard.DSN_ENV} is not: this job "
                "must run the clinical-link tests against a real PostgreSQL, not skip them."
            )
        pytest.skip(f"{db_guard.DSN_ENV} not set")
    db_guard.exit_unless_disposable(dsn)
    db_guard.claim_database(dsn)  # one run per database: a concurrent run would DROP SCHEMA under this one
    return dsn


@pytest.fixture
def clinical_conn(clinical_dsn):
    # Imported here, not skipped on absence: psycopg[binary] is a declared
    # geper requirement, so its absence is a broken environment, not a gap.
    import psycopg

    connection = psycopg.connect(clinical_dsn, autocommit=False, connect_timeout=10)
    try:
        db_guard.reset_schema(connection)
        yield connection
    finally:
        connection.close()


@pytest.fixture(scope="session", autouse=True)
def _bound_roles_session():
    """W9 / B11 (opt-in, CLINICAL_TEST_BOUND_ROLES=1): install the role-routing harness of clinical/tests/bound_roles.py once, so every
    `DataAccess` these tests build over the owner connection (the in-process workers, the sign-off link, the retry scheduler, the
    recovery code) runs its calls under the real restricted roles (a system principal as `clinical_worker`, a staff session as
    `clinical_web`, a login as `clinical_auth`). A default run does nothing here."""
    from clinical.tests import bound_roles

    if not bound_roles.enabled() or not os.getenv(db_guard.DSN_ENV):
        yield
        return
    bound_roles.ensure_login_roles(
        os.environ[db_guard.DSN_ENV], ("clinical_web", "clinical_worker", "clinical_auth", "clinical_app", "clinical_retention")
    )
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
def _bound_roles_for_test(request, _bound_roles_session, _legacy_tenant_mode):
    """W9 / B11: switch the harness on for this test unless the classification exempts it; record what ran under a restricted role."""
    from clinical.tests import bound_roles

    if not bound_roles.enabled() or not os.getenv(db_guard.DSN_ENV):
        yield
        return
    reason = bound_roles.exemption(request.node.nodeid)
    bound_roles.reset_test_counters()
    bound_roles.activate(reason is None)
    if reason is not None:
        request.getfixturevalue("monkeypatch").delenv(bound_roles.ENV, raising=False)
    try:
        yield
    finally:
        bound_roles.activate(False)
        path = os.environ.get(bound_roles.STATS_ENV)
        if path:
            bound_roles.write_stats(path, {"nodeid": request.node.nodeid, "exempt": reason, "calls": bound_roles.test_counters()})
