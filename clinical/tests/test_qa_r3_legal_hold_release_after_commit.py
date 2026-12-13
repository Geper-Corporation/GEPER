"""QA round 3 (D-07): releasing a legal hold never turns the STORE's hold off before the database release has committed.

Before the fix review_legal_hold_release inserted the 'released' event and cleared the store's hold inside the transaction, and the
@auditable wrapper then wrote the audit row and committed. When that audit write (or the commit) failed, the transaction rolled back
-- the database still said the hold was in force -- but the in-memory/object store had already dropped the hold: the bytes were
deletable while the record said they were protected. Now the store hold is cleared only after the commit; a clear that fails after
the commit leaves the store hold ON (the safe direction), which reconcile_final_artifacts reports and sync_legal_hold_to_store fixes.
The store is the in-memory test double. Synthetic data only.
"""

import pytest

from clinical import artifact_store as astore
from clinical.data_access import AuthorizationError, DataAccess
from clinical.tests.test_stab_d07_final_artifact_gate import _refs
from clinical.tests.test_stab_d07_final_artifact_gate import (  # noqa: F401  (fixtures)
    _the_fixture_report_has_the_retention_period_a_dao_created_report_always_has,
)
from clinical.tests.test_stab_founder_batch2_two_person import _user_with
from clinical.tests.test_stab_rpt01_final_report import (  # noqa: F401  (fixtures and helpers)
    FakeRenderer,
    _approved,
    conn,
    dao,
    fake,
    interp_a,
    memory_store,
    org_a,
    session_a,
    world,
)
from clinical.tests import test_stab_rpt01_final_report as _rpt01

# The final-report `world` builds on whichever interpretation fixture that module defines (a reviewed one, once the
# disagreement check lands); bind it too so this file works either way.
interp_r = getattr(_rpt01, "interp_r", None)

# ruff: noqa: F811

pytestmark = pytest.mark.final_artifact_gate


@pytest.fixture()
def held(dao, conn, world, fake):
    """A finalised report with one hold placed and its release requested, ready for the authorised review."""
    admin = world["admin"]
    lawyer_a = _user_with(dao, admin, admin.org_id, "lawyer-a@org-a.test", "Legal and Privacy")
    lawyer_b = _user_with(dao, admin, admin.org_id, "lawyer-b@org-a.test", "Legal and Privacy")
    report = _approved(dao, world)
    dao.finalise_report(world["approver"], report)
    hold = dao.place_legal_hold(lawyer_a, report, "litigation hold", "the report and its artefacts")
    dao.request_legal_hold_release(lawyer_a, hold, "matter closed")
    return {"report": report, "hold": hold, "lawyer_a": lawyer_a, "lawyer_b": lawyer_b}


def _store_holds(fake, conn, report):
    return {kind: fake.store.head(*ref).legal_hold for kind, ref in _refs(conn, report).items()}


def test_a_failed_audit_write_leaves_the_hold_in_force_in_the_database_and_the_store(
    dao, conn, world, fake, held, monkeypatch
):
    original = DataAccess._write_audit_entry

    def failing(self, action, resource_type, resource_id, outcome, *args, **kwargs):
        if action == "legal_hold_release_reviewed" and outcome == "success":
            raise RuntimeError("synthetic audit-store outage")
        return original(self, action, resource_type, resource_id, outcome, *args, **kwargs)

    monkeypatch.setattr(DataAccess, "_write_audit_entry", failing)
    with pytest.raises(RuntimeError, match="synthetic audit-store outage"):
        dao.review_legal_hold_release(held["lawyer_b"], held["hold"], True, "confirmed closed by counsel")
    monkeypatch.setattr(DataAccess, "_write_audit_entry", original)

    (item,) = dao.list_legal_holds(world["auditor"], held["report"])
    assert item["status"] == "release_requested", "the release rolled back, so the hold is still in force"
    assert _store_holds(fake, conn, held["report"]) == {"full": True, "short": True, "results": True}, (
        "the store dropped the hold although the database release never committed"
    )
    assert dao.reconcile_final_artifacts(world["auditor"])["hold_mismatch"] == []


def test_a_committed_release_clears_the_store_hold_after_the_commit(dao, conn, world, fake, held):
    dao.review_legal_hold_release(held["lawyer_b"], held["hold"], True, "confirmed closed by counsel")
    assert dao.list_legal_holds(world["auditor"], held["report"])[0]["status"] == "lifted"
    assert _store_holds(fake, conn, held["report"]) == {"full": False, "short": False, "results": False}
    assert dao.reconcile_final_artifacts(world["auditor"])["hold_mismatch"] == []


def test_a_store_failure_after_the_commit_leaves_the_hold_on_and_the_resync_clears_it(
    dao, conn, world, fake, held, monkeypatch
):
    original = type(fake.store).set_legal_hold

    def unavailable_for_clearing(self, key, version_id, on):
        if not on:
            raise astore.ArtifactStoreError("synthetic store outage")
        return original(self, key, version_id, on)

    monkeypatch.setattr(type(fake.store), "set_legal_hold", unavailable_for_clearing)
    dao.review_legal_hold_release(held["lawyer_b"], held["hold"], True, "confirmed closed by counsel")  # the release stands
    assert dao.list_legal_holds(world["auditor"], held["report"])[0]["status"] == "lifted"
    assert _store_holds(fake, conn, held["report"]) == {"full": True, "short": True, "results": True}, "safe direction"
    mismatch = dao.reconcile_final_artifacts(world["auditor"])["hold_mismatch"]
    assert sorted(f["kind"] for f in mismatch) == ["full-pdf", "results-json", "short-pdf"]
    assert all(f["database_hold"] is False and f["store_hold"] is True for f in mismatch)

    monkeypatch.setattr(type(fake.store), "set_legal_hold", original)
    with pytest.raises(AuthorizationError):
        dao.sync_legal_hold_to_store(world["auditor"], held["report"])
    assert dao.sync_legal_hold_to_store(held["lawyer_a"], held["report"]) is False
    assert _store_holds(fake, conn, held["report"]) == {"full": False, "short": False, "results": False}
    assert dao.reconcile_final_artifacts(world["auditor"])["hold_mismatch"] == []
    assert dao.sync_legal_hold_to_store(held["lawyer_a"], held["report"]) is False  # idempotent


def test_the_resync_never_clears_a_hold_that_is_still_in_force(dao, conn, world, fake, held):
    dao.place_legal_hold(held["lawyer_a"], held["report"], "a second matter", "the report")
    dao.review_legal_hold_release(held["lawyer_b"], held["hold"], True, "first matter closed")
    assert _store_holds(fake, conn, held["report"]) == {"full": True, "short": True, "results": True}
    fake.store.set_legal_hold(*_refs(conn, held["report"])["full"], False)  # out of band
    assert dao.sync_legal_hold_to_store(held["lawyer_a"], held["report"]) is True
    assert _store_holds(fake, conn, held["report"]) == {"full": True, "short": True, "results": True}
