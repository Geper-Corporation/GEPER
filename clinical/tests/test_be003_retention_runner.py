# ruff: noqa: F811  (pytest fixtures imported from another test module are redefined as test arguments)
"""BE-003 / BE-013 (contained): the retention runner applies the EXISTING tombstone purge only to organisations that configured a policy, does a dry run by default,
respects a legal hold, deletes nothing, and prints counts only. No erasure or deletion rule is invented here (open rulings L-1 / L-2)."""

import json
import pathlib
import uuid
from datetime import timedelta

from clinical import retention_run
from clinical.tests.test_phase_7_commit4_retention import (  # noqa: F401  (fixtures)
    NOW,
    _admin_session,
    _full_chain,
    _release,
    _set_vcf_policy,
    conn,
    dao,
    org_a,
    retention,
    session_a,
)

SOURCE = pathlib.Path(retention_run.__file__).read_text(encoding="utf-8")


def _counts(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT (SELECT count(*) FROM reports), (SELECT count(*) FROM reports WHERE tombstoned_at IS NOT NULL), (SELECT count(*) FROM audit_log WHERE action = 'retention_purge')")
        return cur.fetchone()


class _Pinned:
    """The runner calls purge_expired(org, class) with the real clock; pin `now` so the test world is deterministic."""

    def __init__(self, principal):
        self._p = principal

    def list_configured_policies(self):
        return self._p.list_configured_policies()

    def purge_expired(self, org, cls):
        return self._p.purge_expired(org, cls, now=NOW)


def _world(dao, conn, session, days_old=31, policy=30):
    dao._create_system_session(session.org_id)
    if policy is not None:
        _set_vcf_policy(dao, session, policy)
    chain = _full_chain(dao, conn, session)
    _release(conn, session, chain["report_id"], NOW - timedelta(days=days_old))
    return chain


def test_with_no_policy_configured_anywhere_it_does_nothing_even_for_an_old_released_report(dao, conn, session_a, retention):
    _world(dao, conn, session_a, days_old=4000, policy=None)  # older than the product floor; no owner rule
    before = _counts(conn)
    report = retention_run.run(_Pinned(retention), conn, apply=True)
    assert report["organisations_configured"] == 0 and report["results"] == [] and report["note"] == "no retention policy is configured"
    assert _counts(conn) == before and before[1] == 0


def test_a_dry_run_reports_what_apply_would_do_and_writes_nothing(dao, conn, session_a, retention):
    chain = _world(dao, conn, session_a)
    before = _counts(conn)
    dry = retention_run.run(_Pinned(retention), conn, apply=False)
    assert dry["mode"] == "dry_run" and dry["failed"] == 0
    assert {r["artefact_class"]: r.get("tombstoned") for r in dry["results"]}["report"] == 1
    assert _counts(conn) == before  # rolled back: nothing tombstoned, nothing audited
    assert chain["report_id"] is not None


def test_apply_tombstones_audits_and_deletes_nothing(dao, conn, session_a, retention):
    _world(dao, conn, session_a)
    reports_before = _counts(conn)[0]
    applied = retention_run.run(_Pinned(retention), conn, apply=True)
    total, tombstoned, audited = _counts(conn)
    assert applied["mode"] == "apply" and total == reports_before and tombstoned >= 1 and audited >= 1
    assert tombstoned == {r["artefact_class"]: r.get("tombstoned") for r in applied["results"]}["report"]
    # a second run finds nothing more to do
    again = retention_run.run(_Pinned(retention), conn, apply=True)
    assert {r["artefact_class"]: r.get("tombstoned") for r in again["results"]}["report"] == 0


def test_a_legal_hold_suspends_it(dao, conn, session_a, retention):
    chain = _world(dao, conn, session_a)
    from clinical.tests.test_stab_founder_batch2_two_person import _user_with

    lawyer = _user_with(dao, session_a, session_a.org_id, "lawyer@org-a.test", "Legal and Privacy")
    dao.place_legal_hold(lawyer, chain["report_id"], "test hold", "test scope")
    conn.commit()
    report = retention_run.run(_Pinned(retention), conn, apply=True)
    assert {r["artefact_class"]: r.get("tombstoned") for r in report["results"]}["report"] == 0
    assert _counts(conn)[1] == 0


def test_an_organisation_without_a_policy_is_untouched_while_a_configured_one_is_purged(dao, conn, session_a, retention):
    _world(dao, conn, session_a)
    other = dao.create_organisation("Org B")
    other_session = _admin_session(dao, conn, other, "b@example.test")
    dao._create_system_session(other)
    chain_b = _full_chain(dao, conn, other_session, suffix="2")
    _release(conn, other_session, chain_b["report_id"], NOW - timedelta(days=4000))
    report = retention_run.run(_Pinned(retention), conn, apply=True)
    assert {r["organisation"] for r in report["results"]} == {str(session_a.org_id)}
    with conn.cursor() as cur:
        cur.execute("SELECT tombstoned_at FROM reports WHERE id = %s", (chain_b["report_id"],))
        assert cur.fetchone()[0] is None


def test_the_organisation_filter(dao, conn, session_a, retention):
    _world(dao, conn, session_a)
    assert retention_run.run(_Pinned(retention), conn, apply=False, only_org=uuid.uuid4())["note"] == "no configured organisation matches the filter"


class TestCommandAndSource:
    def test_it_refuses_without_a_dsn_and_never_prints_one(self, capsys):
        assert retention_run.main([], env={}) == 2
        assert retention_run.main(["--org", "not-a-uuid"], env={"CLINICAL_RETENTION_DSN": "postgresql://u:topsecret@127.0.0.1:1/d"}) == 2
        assert retention_run.main([], env={"CLINICAL_RETENTION_DSN": "postgresql://u:topsecret@127.0.0.1:1/d"}) == 2
        out = capsys.readouterr()
        assert "topsecret" not in out.out + out.err

    def test_the_source_contains_no_delete_drop_or_truncate_and_the_default_is_a_dry_run(self):
        body = SOURCE.split('"""', 2)[2].upper()
        for banned in ("DELETE FROM", "DROP ", "TRUNCATE", "UPDATE "):
            assert banned not in body, banned
        assert 'action="store_true"' in SOURCE and "--apply" in SOURCE

    def test_output_is_counts_only(self, dao, conn, session_a, retention):
        chain = _world(dao, conn, session_a)
        text = json.dumps(retention_run.run(_Pinned(retention), conn, apply=False))
        assert str(chain["report_id"]) not in text and str(chain["vcf_id"]) not in text
