# ruff: noqa: F811  (fixtures are imported from audit_anchor_support and used as parameters)
"""
The anchoring service and the INDEPENDENT VERIFIER against real PostgreSQL: publish, recover, detect.

The external store here is `InMemoryObjectStore` (a FlakyStore with an outage switch). It models the store's interface and its
versioning, NOT its immutability: an in-memory dict does not stop anyone, which is why every test that proves detection edits it through
`tamper_for_test` -- the method that stands for "an operator with storage-admin rights". Nothing in this file shows that a production
bucket refuses such an edit; that is a property of the provider's Object Lock and is verified only by the provisioning checklist in
docs/AUDIT_LOG_EXTERNAL_ANCHOR_DESIGN.md. What these tests DO prove: given the externally signed record, every kind of historical
tampering below is found by a verifier that trusts nothing in the database.
"""

from __future__ import annotations

import json
import uuid

import psycopg
import pytest

from clinical import artifact_store
from clinical import audit_anchor as core
from clinical import audit_anchor_service as svc
from clinical import audit_anchor_signing as signing
from clinical.tests.audit_anchor_support import (
    DEPLOYMENT, FlakyStore, anchor_world, keys, no_sleep, registry_for, settings_for, world,  # noqa: F401
)


class Rig:
    def __init__(self, world, store, keys, signer=None, registry=None, **settings_over):
        self.world, self.store, self.keys = world, store, keys
        self.signer = signer or keys["key-1"]["signer"]
        self.registry = registry or registry_for(keys)
        self.settings = settings_for(store, **settings_over)
        self.sealer = world.as_role("clinical_audit_anchor")
        self.verifier = world.as_role("clinical_audit_verifier")

    def cycle(self, **kw):
        return svc.run_cycle(self.sealer, self.settings, kw.get("signer", self.signer), sleep=no_sleep)

    def verify(self, registry=None, store=None, max_lag=None):
        return core.verify(self.verifier, store or self.store, registry or self.registry, DEPLOYMENT, max_lag)

    def kinds(self, report):
        return sorted({f.kind for f in report.findings})

    def keyfor(self, seq):
        return core.object_key(DEPLOYMENT, seq)

    def versions(self, seq):
        return [(k, v) for k, v, _ in self.store.list_versions(self.keyfor(seq))]

    def close(self):
        self.sealer.close()
        self.verifier.close()


@pytest.fixture()
def rig(world, keys):
    r = Rig(world, FlakyStore(), keys)
    yield r
    r.close()


def _populated(rig, n=6):
    rig.world.add_rows(n)
    res = rig.cycle()
    assert res["failures"] == [] and res["published"] == 1
    return res


# ── the happy path ───────────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestPublishing:
    def test_a_cycle_seals_signs_stores_and_records_a_receipt(self, rig):
        res = _populated(rig)
        assert (res["sealed"], res["published"], res["failures"], res["alerts"]) == (1, 1, [], [])
        [(key, version)] = rig.versions(1)
        assert key == f"audit-anchors/{DEPLOYMENT}/000000000001.json"
        receipt = rig.world.rows("SELECT store_id, object_key, version_id, signing_key_id FROM public.audit_anchor_receipts")
        assert receipt == [("s3:unit-test-anchor-bucket", key, version, "key-1")]
        anchor = core.parse_envelope(rig.store.read(key, version))
        assert anchor.body["row_count"] == 6 and anchor.body["algorithm"] == "ed25519" and anchor.body["key_id"] == "key-1"
        assert rig.store.head(key, version).lock_mode == "COMPLIANCE"

    def test_the_anchor_discloses_no_audit_content_and_no_tenant(self, rig):
        org = uuid.uuid4()
        rig.world.add_rows(3, org=org, action="secret-action-name")
        rig.cycle()
        blob = b"".join(rig.store.read(k, v) for k, v, _ in rig.store.list_versions("audit-anchors/"))
        for needle in (str(org).encode(), b"secret-action-name", b"res-0", b"10.0.0.1"):
            assert needle not in blob
        ledger = rig.world.rows("SELECT row(b.*)::text FROM public.audit_anchor_batches b")
        assert str(org) not in str(ledger)

    def test_a_second_cycle_is_idempotent_and_publishes_only_new_batches(self, rig):
        _populated(rig)
        again = rig.cycle()
        assert (again["sealed"], again["published"]) == (0, 0)
        assert len(rig.versions(1)) == 1
        rig.world.add_rows(2)
        third = rig.cycle()
        assert (third["sealed"], third["published"]) == (1, 1)
        assert rig.world.rows("SELECT count(*) FROM public.audit_anchor_receipts")[0][0] == 2

    def test_verification_of_an_untouched_log_passes(self, rig):
        _populated(rig)
        rig.world.add_rows(4)
        rig.cycle()
        report = rig.verify()
        assert report.exit_code == 0, report.as_dict()
        assert (report.anchors_checked, report.rows_checked, report.last_verified_seq) == (2, 10, 2)
        assert rig.kinds(report) == []

    def test_an_empty_database_with_no_anchors_verifies_clean_but_says_there_is_nothing(self, rig):
        report = rig.verify()
        assert "no_anchors" in rig.kinds(report)
        assert report.exit_code == 3


# ── what an attacker with full database rights can do, and what the verifier says about it ──────────────────────────────────────


class TestTamperingIsDetected:
    def _assert_only(self, rig, kind, seq=1, code=2, extra=()):
        report = rig.verify()
        assert report.exit_code == code, report.as_dict()
        assert kind in rig.kinds(report), report.as_dict()
        assert any(f.kind == kind and f.seq == seq for f in report.findings)
        assert set(rig.kinds(report)) <= {kind, *extra}, report.as_dict()
        return report

    def test_a_modified_row(self, rig):
        _populated(rig)
        rig.world.bypass("UPDATE public.audit_log SET outcome = 'success-edited' WHERE log_id = 3")
        self._assert_only(rig, "rows_modified")

    def test_a_modified_detail_json_that_looks_identical_to_the_eye(self, rig):
        _populated(rig)
        rig.world.bypass("""UPDATE public.audit_log SET details = details || '{"x": 1}'::jsonb WHERE log_id = 2""")
        self._assert_only(rig, "rows_modified")

    def test_a_modified_timestamp_by_a_microsecond(self, rig):
        _populated(rig)
        rig.world.bypass("""UPDATE public.audit_log SET "timestamp" = "timestamp" + interval '1 microsecond' WHERE log_id = 4""")
        self._assert_only(rig, "rows_modified")

    def test_a_deleted_row(self, rig):
        _populated(rig)
        rig.world.bypass("DELETE FROM public.audit_log WHERE log_id = 2")
        self._assert_only(rig, "rows_deleted")

    def test_the_last_row_of_a_batch_deleted_so_the_range_looks_shorter_but_valid(self, rig):
        _populated(rig)
        rig.world.bypass("DELETE FROM public.audit_log WHERE log_id = 6")
        self._assert_only(rig, "rows_deleted", extra=("table_behind_anchor",))  # the table's top id is now below the anchored one too

    def test_a_row_inserted_into_a_sealed_gap(self, rig):
        rig.world.add_rows(2)
        with rig.world.psycopg.connect(rig.world.dsn) as c:
            c.execute("INSERT INTO public.audit_log (\"timestamp\", action) VALUES (now(), 'x')")
            c.rollback()  # id 3 is consumed and never committed: a legitimate gap
        rig.world.add_rows(2)
        rig.cycle()
        rig.world.bypass("""INSERT INTO public.audit_log (log_id, "timestamp", action, actor_role) VALUES (3, now(), 'back-dated-fabrication', 'Admin')""")
        self._assert_only(rig, "rows_inserted")

    def test_two_rows_reordered_by_swapping_their_content(self, rig):
        rig.world.add_rows(2)
        rig.world.owner.execute("INSERT INTO public.audit_log (\"timestamp\", action) VALUES (now(), 'second-kind')")
        rig.cycle()
        rig.world.bypass(
            "UPDATE public.audit_log a SET action = b.action FROM (SELECT log_id, action FROM public.audit_log) b WHERE (a.log_id, b.log_id) IN ((1, 3), (3, 1))"
        )
        assert rig.world.rows("SELECT action FROM public.audit_log ORDER BY log_id")[0] == ("second-kind",)
        self._assert_only(rig, "rows_modified")

    def test_every_row_replaced_by_the_same_number_of_different_rows(self, rig):
        _populated(rig)
        rig.world.bypass("UPDATE public.audit_log SET details = '{}'::jsonb, actor_role = 'Nobody'")
        self._assert_only(rig, "rows_modified")

    def test_the_whole_table_wiped_and_the_sequence_reset(self, rig):
        _populated(rig)
        rig.world.bypass("TRUNCATE public.audit_log RESTART IDENTITY")
        report = rig.verify()
        assert report.exit_code == 2 and {"rows_deleted", "table_behind_anchor"} <= set(rig.kinds(report))

    def test_a_consistent_rewrite_of_rows_AND_the_database_ledger_is_still_caught_by_the_external_copy(self, rig):
        """The scenario QA-FINDING-003 is about. The attacker is the DBA: they edit a row, recompute and rewrite the ledger so the database
        agrees with itself. Only the externally signed anchor, which they cannot edit, disagrees."""
        _populated(rig)
        rig.world.bypass("UPDATE public.audit_log SET action = 'covered-up' WHERE log_id = 1")
        new = rig.world.rows("""SELECT encode(sha256(convert_to(string_agg(a.log_id::text || ':' || encode(sha256(convert_to(public.audit_log_row_canonical(a), 'UTF8')), 'hex'), E'\\n' ORDER BY a.log_id) || E'\\n', 'UTF8')), 'hex') FROM public.audit_log a""")[0][0]
        rig.world.bypass("UPDATE public.audit_anchor_batches SET range_digest = %s", (new,))
        assert rig.world.rows("SELECT * FROM public.audit_anchor_recent_check(1) WHERE NOT digest_matches") == []  # the DB-side check is now fooled
        report = rig.verify()
        assert report.exit_code == 2
        assert {"rows_modified", "ledger_mismatch"} <= set(rig.kinds(report))

    def test_a_ledger_batch_removed_from_the_database(self, rig):
        _populated(rig)
        rig.world.bypass("DELETE FROM public.audit_anchor_receipts")
        rig.world.bypass("DELETE FROM public.audit_anchor_batches")
        report = rig.verify()
        assert "ledger_missing" in rig.kinds(report) and report.exit_code == 3  # evidence is missing from the DB; the signed copy is intact
        assert rig.store.list_versions("audit-anchors/")

    def test_rows_appended_after_the_last_anchor_are_reported_as_the_unanchored_tail_not_as_tampering(self, rig):
        _populated(rig)
        rig.world.add_rows(3)
        report = rig.verify()
        assert report.exit_code == 0 and rig.kinds(report) == ["unanchored_tail"]

    def test_LIMITATION_an_edit_inside_the_unanchored_tail_is_not_detectable_and_once_sealed_the_edited_value_is_what_is_signed(self, rig):
        """Documented limit (docs/review/AUDIT_ANCHOR_TAIL_MONITORING.md): the control proves history did not change AFTER anchoring. A change made to a
        row before it is anchored is invisible to the verifier (it is only reported as part of the tail), and anchoring then signs the changed row."""
        _populated(rig)
        [tail_id, *_] = rig.world.add_rows(3)
        rig.world.bypass("UPDATE public.audit_log SET outcome = 'edited-before-anchor' WHERE log_id = %s", (tail_id,))
        report = rig.verify()
        assert report.exit_code == 0 and rig.kinds(report) == ["unanchored_tail"], "the tail edit is NOT reported as tampering"
        rig.cycle()
        report = rig.verify()
        assert report.exit_code == 0 and "unanchored_tail" not in rig.kinds(report), "after sealing, the edited value is the anchored value"
        rig.world.bypass("UPDATE public.audit_log SET outcome = 'edited-after-anchor' WHERE log_id = %s", (tail_id,))
        assert "rows_modified" in rig.kinds(rig.verify()), "but any change AFTER anchoring is detected"


class TestExternalRecordTampering:
    def test_an_edited_anchor_object(self, rig):
        _populated(rig)
        [(key, ver)] = rig.versions(1)
        doc = json.loads(rig.store.read(key, ver))
        doc["anchor"]["row_count"] = 5
        rig.store.tamper_for_test(key, ver, json.dumps(doc).encode())
        report = rig.verify()
        assert report.exit_code == 2 and "signature_invalid" in rig.kinds(report)

    def test_an_anchor_object_removed(self, rig):
        _populated(rig)
        rig.world.add_rows(2)
        rig.cycle()
        k, v = rig.versions(1)[0]
        rig.store.tamper_for_test(k, v, None)
        report = rig.verify()
        assert report.exit_code == 3 and any(f.kind == "missing_anchor" and f.seq == 1 for f in report.findings)

    def test_an_anchor_forged_by_a_rogue_key(self, rig):
        _populated(rig)
        [(key, ver)] = rig.versions(1)
        body = dict(json.loads(rig.store.read(key, ver))["anchor"], range_digest="f" * 64)
        body["batch_digest"] = core.batch_digest(body["seq"], body["after_log_id"], body["first_log_id"], body["last_log_id"], body["row_count"], body["range_digest"], body["prev_batch_digest"], body["sealed_at_us"])
        for key_id, signer in (("rogue", rig.keys["rogue"]["signer"]), ("key-1", rig.keys["rogue"]["signer"])):
            body["key_id"] = key_id
            rig.store.tamper_for_test(key, ver, core.build_envelope(body, signer.sign(core.signing_message(body))))
            report = rig.verify()
            assert report.exit_code == 2
            assert ({"key_not_trusted"} if key_id == "rogue" else {"signature_invalid"}) <= set(rig.kinds(report))

    def test_two_validly_signed_but_different_anchors_for_one_seq_are_a_conflict(self, rig):
        _populated(rig)
        [(key, ver)] = rig.versions(1)
        body = dict(json.loads(rig.store.read(key, ver))["anchor"], row_count=99)
        body["batch_digest"] = core.batch_digest(body["seq"], body["after_log_id"], body["first_log_id"], body["last_log_id"], 99, body["range_digest"], body["prev_batch_digest"], body["sealed_at_us"])
        data = core.build_envelope(body, rig.signer.sign(core.signing_message(body)))
        import datetime as dt
        rig.store.put_immutable(key, data, artifact_store.sha256_hex(data), dt.datetime(2040, 1, 1, tzinfo=dt.timezone.utc))
        report = rig.verify()
        assert report.exit_code == 2 and "anchor_conflict" in rig.kinds(report)

    def test_anchors_swapped_between_two_sequence_numbers(self, rig):
        _populated(rig)
        rig.world.add_rows(2)
        rig.cycle()
        (k1, v1), (k2, v2) = rig.versions(1)[0], rig.versions(2)[0]
        d1, d2 = rig.store.read(k1, v1), rig.store.read(k2, v2)
        rig.store.tamper_for_test(k1, v1, d2)
        rig.store.tamper_for_test(k2, v2, d1)
        report = rig.verify()
        assert report.exit_code == 2 and "malformed_anchor" in rig.kinds(report)

    def test_a_broken_chain_link(self, rig):
        _populated(rig)
        rig.world.add_rows(2)
        rig.cycle()
        k, v = rig.versions(2)[0]
        body = dict(json.loads(rig.store.read(k, v))["anchor"], prev_batch_digest="a" * 64)
        body["batch_digest"] = core.batch_digest(body["seq"], body["after_log_id"], body["first_log_id"], body["last_log_id"], body["row_count"], body["range_digest"], body["prev_batch_digest"], body["sealed_at_us"])
        rig.store.tamper_for_test(k, v, core.build_envelope(body, rig.signer.sign(core.signing_message(body))))  # validly signed, wrong link
        report = rig.verify()
        assert report.exit_code == 2 and "chain_break" in rig.kinds(report)

    def test_a_time_that_runs_backwards(self, rig):
        _populated(rig)
        rig.world.add_rows(2)
        rig.cycle()
        k, v = rig.versions(2)[0]
        body = dict(json.loads(rig.store.read(k, v))["anchor"])
        body["sealed_at_us"] = 1_000_000
        body["batch_digest"] = core.batch_digest(body["seq"], body["after_log_id"], body["first_log_id"], body["last_log_id"], body["row_count"], body["range_digest"], body["prev_batch_digest"], body["sealed_at_us"])
        rig.store.tamper_for_test(k, v, core.build_envelope(body, rig.signer.sign(core.signing_message(body))))
        report = rig.verify()
        assert "time_regression" in rig.kinds(report) and report.exit_code == 2

    def test_a_store_that_cannot_be_read_is_reported_never_taken_for_empty(self, rig):
        _populated(rig)
        rig.store.down = True
        report = rig.verify()
        assert "store_unreadable" in rig.kinds(report) and "no_anchors" not in rig.kinds(report) and report.exit_code == 3


class TestVerifyAgainstPreviouslyStoredAnchors:
    def test_a_verifier_with_only_a_saved_copy_of_the_anchors_and_the_pinned_registry_finds_later_tampering(self, rig, keys):
        _populated(rig)
        saved = {(k, v): rig.store.read(k, v) for k, v, _ in rig.store.list_versions("audit-anchors/")}  # e.g. exported to cold storage at the time
        registry_text = signing.registry_json([signing.registry_entry("key-1", signing.ALG_ED25519, keys["key-1"]["pub"], 1)])
        rig.world.bypass("DELETE FROM public.audit_log WHERE log_id = 4")  # later
        restored = FlakyStore()
        for (k, v), data in saved.items():
            restored.put_immutable(k, data, artifact_store.sha256_hex(data), __import__("datetime").datetime(2040, 1, 1, tzinfo=__import__("datetime").timezone.utc))
        report = rig.verify(registry=signing.TrustRegistry.from_json(registry_text), store=restored)
        assert report.exit_code == 2 and "rows_deleted" in rig.kinds(report)


class TestLagAndMissingAnchors:
    def test_old_unanchored_rows_raise_anchor_lag(self, rig):
        rig.world.add_rows(3)
        report = rig.verify(max_lag=0)
        assert "anchor_lag" in rig.kinds(report) and report.exit_code == 3

    def test_health_alerts_are_pure_and_threshold_driven(self, rig):
        import datetime as dt

        now = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
        status = dict(last_seq=3, last_sealed_log_id=30, last_sealed_at=now, max_log_id=45, unanchored_rows=15, oldest_unanchored_at=now - dt.timedelta(seconds=2000), unpublished_batches=2, oldest_unpublished_at=now - dt.timedelta(seconds=4000), db_now=now)
        kinds = {a.kind for a in svc.evaluate_health(status, rig.settings)}
        assert kinds == {"anchor_lag", "publish_backlog"}
        assert svc.evaluate_health(dict(status, oldest_unanchored_at=now - dt.timedelta(seconds=5), oldest_unpublished_at=None), rig.settings) == []
        behind = svc.evaluate_health(dict(status, max_log_id=10, oldest_unanchored_at=None, oldest_unpublished_at=None), rig.settings)
        assert [a.kind for a in behind] == ["table_behind_anchor"]

    def test_the_sealer_reports_busy_and_the_lag_instead_of_skipping_rows(self, rig):
        rig.world.add_rows(2)
        holder = rig.world.psycopg.connect(rig.world.dsn)
        holder.execute("INSERT INTO public.audit_log (\"timestamp\", action) VALUES (now() - interval '1 hour', 'in-flight')")
        try:
            res = rig.cycle()
            assert res["seal_busy"] is True and res["sealed"] == 0
            assert svc.cycle_exit_code(res) in (svc.EXIT_OPERATIONAL, svc.EXIT_MISSING)
            assert rig.world.rows("SELECT count(*) FROM public.audit_anchor_events WHERE kind = 'seal_busy'")[0][0] == 1
            holder.commit()
            res = rig.cycle()
            assert res["sealed"] == 1 and res["published"] == 1
            assert rig.world.rows("SELECT row_count FROM public.audit_anchor_batches")[0][0] == 3
        finally:
            holder.close()


# ── outages and recovery ─────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestOutageAndRecovery:
    def test_a_store_outage_delays_anchoring_but_loses_nothing_and_recovers_in_order(self, rig):
        rig.world.add_rows(4)
        rig.store.down = True
        first = rig.cycle()
        assert first["sealed"] == 1 and first["published"] == 0 and [f["seq"] for f in first["failures"]] == [1]
        assert svc.cycle_exit_code(first) == svc.EXIT_OPERATIONAL
        rig.world.add_rows(3)
        second = rig.cycle()
        assert second["sealed"] == 1 and second["failures"][0]["seq"] == 1  # still blocked on batch 1: order is kept
        events = [r[0] for r in rig.world.rows("SELECT kind FROM public.audit_anchor_events ORDER BY event_id")]
        assert "store_unreachable" in events and events.count("store_unreachable") == 2
        assert rig.world.rows("SELECT count(*) FROM public.audit_anchor_receipts")[0][0] == 0
        assert rig.world.rows("SELECT unpublished_batches FROM public.audit_anchor_status()")[0][0] == 2
        rig.store.down = False
        third = rig.cycle()
        assert (third["sealed"], third["published"], third["failures"]) == (0, 2, [])
        assert rig.verify().exit_code == 0
        assert rig.world.rows("SELECT count(*) FROM public.audit_log")[0][0] == 7  # not one audit row was affected by any of it

    def test_a_transient_failure_is_retried_within_the_cycle(self, rig):
        rig.world.add_rows(2)
        rig.store.fail_next = artifact_store.ArtifactStoreUnavailable("blip")
        res = rig.cycle()
        assert res["published"] == 1 and res["failures"] == []
        assert len(rig.versions(1)) == 1

    def test_a_signer_outage_leaves_the_batch_pending_and_recovers(self, rig):
        class Down:
            algorithm = signing.ALG_ED25519

            @property
            def key_id(self):
                return f"key-{1}"

            def sign(self, message):
                raise signing.SignerUnavailable("KMS unreachable")

        rig.world.add_rows(2)
        res = rig.cycle(signer=Down())
        assert res["published"] == 0 and res["failures"][0]["error"] == "SignerUnavailable"
        assert rig.versions(1) == []
        assert rig.world.rows("SELECT kind FROM public.audit_anchor_events") == [("publish_failed",)]
        assert rig.cycle()["published"] == 1

    def test_a_crash_between_the_store_write_and_the_receipt_is_adopted_not_duplicated(self, rig):
        rig.world.add_rows(3)
        batch = svc.seal_all(rig.sealer, rig.settings) and svc.pending_batches(rig.sealer, rig.store.store_id)[0]
        # the "crashed" attempt: object written and verified, receipt never recorded
        import datetime as dt

        body = core.anchor_body(batch, DEPLOYMENT, "key-1", signing.ALG_ED25519, dt.datetime.now(dt.timezone.utc))
        artifact_store.verified_put(rig.store, rig.keyfor(1), core.build_envelope(body, rig.signer.sign(core.signing_message(body))), dt.datetime(2040, 1, 1, tzinfo=dt.timezone.utc))
        assert rig.world.rows("SELECT count(*) FROM public.audit_anchor_receipts")[0][0] == 0
        res = rig.cycle()
        assert (res["published"], res["adopted"], res["failures"]) == (0, 1, [])
        assert len(rig.versions(1)) == 1, "no second object version was written"
        assert rig.world.rows("SELECT count(*) FROM public.audit_anchor_receipts")[0][0] == 1
        assert rig.verify().exit_code == 0

    def test_an_existing_different_object_is_a_conflict_and_is_never_overwritten(self, rig):
        rig.world.add_rows(3)
        import datetime as dt

        rig.store.put_immutable(rig.keyfor(1), b"not an anchor", artifact_store.sha256_hex(b"not an anchor"), dt.datetime(2040, 1, 1, tzinfo=dt.timezone.utc))
        res = rig.cycle()
        assert res["published"] == 0 and res["failures"] and "do not match this batch" in res["failures"][0]["detail"]
        assert len(rig.versions(1)) == 1
        assert ("publish_conflict",) in rig.world.rows("SELECT kind FROM public.audit_anchor_events")
        assert rig.world.rows("SELECT count(*) FROM public.audit_anchor_receipts")[0][0] == 0

    def test_duplicate_receipts_are_prevented_by_the_database(self, rig):
        _populated(rig)
        [(key, ver)] = rig.versions(1)
        with rig.sealer.cursor() as cur:
            cur.execute("SELECT public.audit_anchor_record_receipt(1, 's3:unit-test-anchor-bucket', %s, %s, %s, 'key-1')", (key, ver, core.parse_envelope(rig.store.read(key, ver)).raw_sha256))
            assert cur.fetchone()[0] is False  # the same receipt again: a no-op
            with pytest.raises(psycopg.errors.UniqueViolation):
                cur.execute("SELECT public.audit_anchor_record_receipt(1, 's3:unit-test-anchor-bucket', %s, 'other-version', %s, 'key-1')", (key, "a" * 64))
        with pytest.raises(psycopg.errors.UniqueViolation):
            rig.world.owner.execute("INSERT INTO public.audit_anchor_receipts (seq, store_id, object_key, version_id, object_sha256, signing_key_id, published_at) VALUES (1, 's3:unit-test-anchor-bucket', 'k', 'v', repeat('a', 64), 'key-1', now())")

    def test_a_row_that_commits_late_into_a_sealed_range_is_alarmed_and_not_swallowed(self, rig):
        _populated(rig)
        rig.world.bypass("DELETE FROM public.audit_log WHERE log_id = 6")
        rig.world.bypass("""INSERT INTO public.audit_log (log_id, "timestamp", action) VALUES (6, now(), 'changed-after-seal')""")
        res = rig.cycle()
        assert any(a["kind"] == "late_rows_detected" for a in res["alerts"])
        assert svc.cycle_exit_code(res) == svc.EXIT_TAMPER
        assert ("late_rows_detected",) in rig.world.rows("SELECT kind FROM public.audit_anchor_events")

    def test_truncation_is_alarmed_by_the_sealer_itself(self, rig):
        _populated(rig)
        rig.world.bypass("TRUNCATE public.audit_log")
        res = rig.cycle()
        assert any(a["kind"] == "table_behind_anchor" for a in res["alerts"]) and svc.cycle_exit_code(res) == svc.EXIT_TAMPER


# ── key rotation and revocation ───────────────────────────────────────────────────────────────────────────────────────────────────


class TestKeyRotationAndRevocation:
    def _two_epochs(self, rig, keys):
        rig.world.add_rows(3)
        rig.cycle()  # seq 1 under key-1
        rig.world.add_rows(3)
        rig.cycle()  # seq 2 under key-1
        rig.world.add_rows(3)
        rig.cycle(signer=keys["key-2"]["signer"])  # seq 3 under key-2

    def test_old_anchors_keep_verifying_after_rotation(self, rig, keys):
        self._two_epochs(rig, keys)
        reg = registry_for(keys, **{"only": ("key-1", "key-2"), "key-1": {"valid_until_seq": 2}, "key-2": {"not_before_seq": 3}})
        report = rig.verify(registry=reg)
        assert report.exit_code == 0, report.as_dict()
        assert {core.parse_envelope(rig.store.read(*rig.versions(s)[0])).body["key_id"] for s in (1, 2, 3)} == {"key-1", "key-2"}

    def test_an_unregistered_new_key_is_not_trusted(self, rig, keys):
        self._two_epochs(rig, keys)
        report = rig.verify(registry=registry_for(keys))  # key-2 never added
        assert report.exit_code == 2 and any(f.kind == "key_not_trusted" and f.seq == 3 for f in report.findings)

    def test_a_retired_key_cannot_sign_later_batches(self, rig, keys):
        rig.world.add_rows(2)
        rig.cycle()
        rig.world.add_rows(2)
        rig.cycle()  # seq 2 under key-1
        reg = registry_for(keys, **{"only": ("key-1",), "key-1": {"valid_until_seq": 1}})
        report = rig.verify(registry=reg)
        assert any(f.kind == "key_not_trusted" and f.seq == 2 and "retired" in f.detail for f in report.findings) and report.exit_code == 2

    def test_a_key_cannot_vouch_for_batches_before_it_was_trusted(self, rig, keys):
        _populated(rig)
        reg = registry_for(keys, **{"only": ("key-1",), "key-1": {"not_before_seq": 5}})
        assert any("not yet trusted" in f.detail for f in rig.verify(registry=reg).findings)

    def test_revocation_invalidates_anchors_from_the_cut_and_reattestation_restores_them(self, rig, keys):
        self._two_epochs(rig, keys)
        revoked = registry_for(keys, **{"only": ("key-1", "key-2"), "key-1": {"revoked_from_seq": 2}, "key-2": {"not_before_seq": 2}})
        before = rig.verify(registry=revoked)
        assert before.exit_code == 2 and any(f.kind == "key_not_trusted" and f.seq == 2 for f in before.findings)
        written = svc.reattest(rig.sealer, rig.settings, keys["key-2"]["signer"], from_seq=2)
        assert written == 2
        after = rig.verify(registry=revoked)
        assert after.exit_code == 0, after.as_dict()
        assert "superseded_anchor" in rig.kinds(after) and after.last_verified_seq == 3
        assert len(rig.versions(2)) == 2, "the original object was never overwritten or removed"

    def test_the_registry_refuses_private_keys_duplicate_ids_and_mismatched_types(self, keys):
        priv = open(keys["key-1"]["priv"]).read()
        with pytest.raises(signing.SigningError):
            signing.TrustRegistry.from_json(json.dumps({"schema": signing.TRUST_SCHEMA, "keys": [], "oops": priv}))
        entry = signing.registry_entry("k", signing.ALG_ED25519, keys["key-1"]["pub"], 1)
        with pytest.raises(signing.SigningError):
            signing.TrustRegistry.from_json(signing.registry_json([entry, entry]))
        with pytest.raises(signing.SigningError):
            signing.TrustRegistry.from_json(signing.registry_json([dict(entry, algorithm=signing.ALG_ECDSA_P256)]))


# ── the CLI's verdict, end to end ────────────────────────────────────────────────────────────────────────────────────────────────


def test_exit_codes_map_to_the_severity_of_the_worst_finding(rig):
    _populated(rig)
    assert rig.verify().exit_code == 0
    rig.world.bypass("UPDATE public.audit_log SET action='x' WHERE log_id=1")
    assert rig.verify().exit_code == 2
    as_dict = rig.verify().as_dict()
    assert as_dict["verdict"] == "TAMPERING_DETECTED" and as_dict["findings"][0]["severity"] == "tamper"
