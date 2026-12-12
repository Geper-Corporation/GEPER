"""QA round 1 (D-07): a legal hold on a report of the run suspends the call-set purge; once the hold is released it proceeds."""
# ruff: noqa: F811,F401
import uuid
from datetime import datetime, timezone

from clinical.retention import RetentionPrincipal
from clinical.tests.test_callset_dao import T0, app_conn, dao, ret_conn, row, su, system_principal, validated, world

LATER = datetime(2060, 1, 1, tzinfo=timezone.utc)


def _held_report(su, world):
    interp, report, hold = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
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
        cur.execute("SET LOCAL session_replication_role = replica")  # owner-level fixture: skip the role guard on holds
        cur.execute(
            "INSERT INTO report_legal_hold_events (org_id,hold_id,report_id,event,actor_id,recorded_at,reason,scope) "
            "VALUES (%s,%s,%s,'placed',%s,now(),'litigation','all evidence')",
            (world.org, hold, report, world.lab1.user_id),
        )
    su.commit()
    return report, hold


def test_call_set_evidence_is_kept_while_a_report_of_its_run_is_on_legal_hold(su, dao, world, ret_conn):
    cs = validated(su, dao, world)
    _held_report(su, world)
    system_principal(dao, world.org)
    rp = RetentionPrincipal(ret_conn, tenant_mode="legacy")
    assert rp.purge_expired(world.org, "report", now=LATER).tombstoned_ids == []
    assert cs not in rp.purge_expired(world.org, "call_set", now=LATER).tombstoned_ids
    ret_conn.commit()
    assert row(su, "SELECT source_vcf IS NULL, parsed_document IS NULL FROM call_sets WHERE id = %s", (cs,)) == [(False, False)]


def test_the_call_set_purge_proceeds_once_the_hold_is_released(su, dao, world, ret_conn):
    cs = validated(su, dao, world)
    report, hold = _held_report(su, world)
    with su.cursor() as cur:
        cur.execute("SET LOCAL session_replication_role = replica")
        cur.execute(
            "INSERT INTO report_legal_hold_events (org_id,hold_id,report_id,event,actor_id,recorded_at,reason,scope) "
            "VALUES (%s,%s,%s,'released',%s,now(),'case closed','all evidence')",
            (world.org, hold, report, world.lab1.user_id),
        )
    su.commit()
    system_principal(dao, world.org)
    rp = RetentionPrincipal(ret_conn, tenant_mode="legacy")
    assert cs in rp.purge_expired(world.org, "call_set", now=LATER).tombstoned_ids
    ret_conn.commit()
