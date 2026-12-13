"""QA round 3 (D-07 / D6): the retention purge of reports re-decides eligibility UNDER THE REPORT'S ROW LOCK.

Before the fix the purge ran one unlocked eligibility SELECT and later an `UPDATE reports SET tombstoned_at ... WHERE org_id AND id`.
A legal hold (or an amendment) that committed between the two was invisible to the UPDATE (READ COMMITTED re-checks only its own
WHERE), so the report under a hold in force was tombstoned, with its final artefacts and release events cascading after it.

The interleaving is forced deterministically: the purge's own candidate query is intercepted on the retention connection, and the
competing act runs on a SECOND, real connection at exactly that point -- committed before the purge goes on (the plain race), or
holding the report's row lock while the purge runs in a thread and waits on it (the in-flight race). Synthetic data only.
"""

# ruff: noqa: F811,F401
import threading
import time
import uuid
from datetime import datetime, timezone

import pytest

from clinical.data_access import LegalHoldError
from clinical.retention import RetentionPrincipal
from clinical.tests.test_callset_dao import (
    T0,
    _connect,
    _mkuser,
    app_conn,
    dao,
    require_dsn,
    ret_conn,
    row,
    su,
    system_principal,
    world,
)

LATER = datetime(2060, 1, 1, tzinfo=timezone.utc)


def _expired_report(su, world, state=None):
    """A report released in 2030 with a five-year window: eligible for the purge at LATER, with no hold and no amendment."""
    interp, report = uuid.uuid4(), uuid.uuid4()
    with su.cursor() as cur:
        cur.execute(
            "INSERT INTO interpretations (org_id,id,vcf_id,run_document,submission_key,created_at,created_by,retention_days) "
            "VALUES (%s,%s,%s,'{}'::jsonb,%s,%s,%s,1825)",
            (world.org, interp, world.run.vcf, uuid.uuid4().hex, T0, world.lab1.user_id),
        )
        cur.execute(
            "INSERT INTO reports (org_id,id,interpretation_id,created_at,created_by,retention_days) VALUES (%s,%s,%s,%s,%s,1825)",
            (world.org, report, interp, T0, world.lab1.user_id),
        )
        cur.execute(
            "INSERT INTO release_events (org_id,report_id,consumer,released_at,released_by,content_hash) "
            "VALUES (%s,%s,'clinician',%s,%s,%s)",
            (world.org, report, datetime(2030, 1, 1, tzinfo=timezone.utc), world.lab1.user_id, "1" * 64),
        )
        if state is not None:
            cur.execute("SET LOCAL session_replication_role = replica")  # owner-level fixture: skip the state-machine guard
            cur.execute(
                "UPDATE reports SET state = %s, approver_id = %s, approved_at = %s, content_hash = %s WHERE id = %s",
                (state, world.appr2.user_id, T0, "2" * 64, report),
            )
    su.commit()
    return report, interp


def _insert_hold(cur, world, report):
    cur.execute("SET LOCAL session_replication_role = replica")  # owner-level fixture: skip the role guard on holds
    cur.execute(
        "INSERT INTO report_legal_hold_events (org_id,hold_id,report_id,event,actor_id,recorded_at,reason,scope) "
        "VALUES (%s,%s,%s,'placed',%s,now(),'litigation','all evidence')",
        (world.org, uuid.uuid4(), report, world.lab1.user_id),
    )


def _intercept_candidate_query(rp, action):
    """Run `action` once, right after the purge's candidate query has returned and before it acts on any candidate."""
    original = rp._query
    fired = []

    def spy(sql, params=()):
        result = original(sql, params)
        if not fired and "FROM reports r" in sql and result:
            fired.append(True)
            action()
        return result

    rp._query = spy
    return fired


def _tombstoned(su, report):
    return row(su, "SELECT tombstoned_at IS NOT NULL FROM reports WHERE id = %s", (report,)) == [(True,)]


def test_a_hold_committed_between_the_eligibility_read_and_the_tombstone_stops_the_purge(su, dao, world, ret_conn):
    report, _ = _expired_report(su, world)
    system_principal(dao, world.org)
    rp = RetentionPrincipal(ret_conn, tenant_mode="legacy")

    def place_hold_and_commit():
        with su.cursor() as cur:
            _insert_hold(cur, world, report)
        su.commit()

    fired = _intercept_candidate_query(rp, place_hold_and_commit)
    result = rp.purge_expired(world.org, "report", now=LATER)
    ret_conn.commit()
    assert fired, "the interleaving was not forced"
    assert report not in result.tombstoned_ids
    assert not _tombstoned(su, report), "a report under a hold in force was tombstoned"
    assert row(su, "SELECT count(*) FROM release_events WHERE report_id = %s AND tombstoned_at IS NOT NULL", (report,)) == [(0,)]


def test_a_hold_in_flight_makes_the_purge_wait_and_then_skip_the_report(su, dao, world, ret_conn):
    report, _ = _expired_report(su, world)
    system_principal(dao, world.org)
    rp = RetentionPrincipal(ret_conn, tenant_mode="legacy")
    holder = _connect(require_dsn())
    try:

        def take_the_report_lock_and_place_a_hold_uncommitted():
            # what place_legal_hold does: the report's row lock, then the 'placed' event -- not yet committed
            with holder.cursor() as cur:
                cur.execute("SELECT 1 FROM reports WHERE org_id = %s AND id = %s FOR NO KEY UPDATE", (world.org, report))
                _insert_hold(cur, world, report)

        fired = _intercept_candidate_query(rp, take_the_report_lock_and_place_a_hold_uncommitted)
        outcome = {}

        def purge():
            try:
                outcome["result"] = rp.purge_expired(world.org, "report", now=LATER)
                ret_conn.commit()
            except BaseException as exc:  # noqa: BLE001 -- surfaced by the assertion below
                outcome["error"] = exc
                ret_conn.rollback()

        worker = threading.Thread(target=purge)
        worker.start()
        deadline = time.monotonic() + 20
        waiting = False
        while time.monotonic() < deadline and worker.is_alive():
            waiting = row(
                su,
                "SELECT count(*) > 0 FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' "
                "AND pid <> pg_backend_pid()",
            ) == [(True,)]
            if waiting:
                break
            time.sleep(0.05)
        assert fired, "the interleaving was not forced"
        assert waiting, "the purge did not wait on the report's row lock"
        holder.commit()  # the hold is now in force
        worker.join(timeout=30)
        assert not worker.is_alive()
    finally:
        holder.close()
    assert "error" not in outcome, outcome.get("error")
    assert report not in outcome["result"].tombstoned_ids
    assert not _tombstoned(su, report), "the purge tombstoned a report whose hold committed while it waited"


def test_an_amendment_committed_between_the_eligibility_read_and_the_tombstone_stops_the_purge(su, dao, world, ret_conn):
    report, interp = _expired_report(su, world)
    system_principal(dao, world.org)
    rp = RetentionPrincipal(ret_conn, tenant_mode="legacy")

    def amend_and_commit():
        amendment_report = uuid.uuid4()
        with su.cursor() as cur:
            cur.execute(
                "INSERT INTO reports (org_id,id,interpretation_id,created_at,created_by,retention_days) "
                "VALUES (%s,%s,%s,%s,%s,1825)",
                (world.org, amendment_report, interp, T0, world.appr1.user_id),
            )
            cur.execute("SET LOCAL session_replication_role = replica")
            cur.execute(
                "INSERT INTO amendments (org_id,id,original_report_id,amendment_report_id,reason,created_at,created_by) "
                "VALUES (%s,%s,%s,%s,'synthetic correction',%s,%s)",
                (world.org, uuid.uuid4(), report, amendment_report, T0, world.appr1.user_id),
            )
        su.commit()

    fired = _intercept_candidate_query(rp, amend_and_commit)
    result = rp.purge_expired(world.org, "report", now=LATER)
    ret_conn.commit()
    assert fired, "the interleaving was not forced"
    assert report not in result.tombstoned_ids
    assert not _tombstoned(su, report), "the original of a live amendment was tombstoned (D6)"


def test_an_expired_report_with_nothing_in_the_way_is_still_purged(su, dao, world, ret_conn):
    report, _ = _expired_report(su, world)
    system_principal(dao, world.org)
    rp = RetentionPrincipal(ret_conn, tenant_mode="legacy")
    assert rp.purge_expired(world.org, "report", now=LATER).tombstoned_ids == [report]
    ret_conn.commit()
    assert _tombstoned(su, report)


def _tombstone(su, world, report):
    with su.cursor() as cur:
        cur.execute("SET LOCAL session_replication_role = replica")
        cur.execute("UPDATE reports SET tombstoned_at = %s, tombstoned_by = %s WHERE id = %s", (LATER, world.lab1.user_id, report))
    su.commit()


def test_a_legal_hold_cannot_be_placed_on_a_report_retention_has_purged(su, dao, world):
    report, _ = _expired_report(su, world)
    _tombstone(su, world, report)
    lawyer = _mkuser(su, dao, world.org, "lawyer@a.test", "Legal and Privacy")
    with pytest.raises(LegalHoldError, match="purged"):
        dao.place_legal_hold(lawyer, report, "litigation", "all evidence")
    assert row(su, "SELECT count(*) FROM report_legal_hold_events WHERE report_id = %s", (report,)) == [(0,)]


def test_a_report_retention_has_purged_cannot_be_amended(su, dao, world):
    report, _ = _expired_report(su, world, state="approved")
    _tombstone(su, world, report)
    with pytest.raises(ValueError, match="purged"):
        dao.create_amendment(world.appr1, report, "synthetic correction")
    assert row(su, "SELECT count(*) FROM amendments WHERE original_report_id = %s", (report,)) == [(0,)]
