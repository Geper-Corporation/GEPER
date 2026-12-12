# ruff: noqa: F811  (fixtures are imported from audit_anchor_support and used as parameters)
"""
Regression tests for three gaps found in the post-merge audit of `clinical/audit_anchor_service.py` (all now fixed):

GAP-1  `reattest` signed ledger rows without the `recomputed_digest()` check `publish_batch` makes.
GAP-2  `run-loop` had no per-cycle error handling: one dropped database connection ended the daemon.
GAP-3  an object already in the store was ADOPTED (a receipt recorded for it) without its signature being checked.
"""

from __future__ import annotations

import datetime as dt
import signal

import psycopg
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from clinical import artifact_store
from clinical import audit_anchor as core
from clinical import audit_anchor_service as svc
from clinical import audit_anchor_signing as signing
from clinical.tests.audit_anchor_support import (  # noqa: F401
    DEPLOYMENT, FlakyStore, anchor_world, keys, no_sleep, registry_for, settings_for, world,
)
from clinical.tests.test_audit_anchor_publish_verify import Rig, rig  # noqa: F401


def _future():
    return dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)


# ── GAP-1 ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestReattestVerifiesTheLedgerBeforeSigning:
    def test_a_ledger_row_that_does_not_hash_to_its_own_digest_is_never_re_signed(self, rig, keys):
        rig.world.add_rows(4)
        assert rig.cycle()["published"] == 1
        rig.world.bypass("UPDATE public.audit_anchor_batches SET range_digest = repeat('a', 64) WHERE seq = 1")  # a superuser edits the ledger
        with pytest.raises(RuntimeError, match="batch 1.*does not hash"):
            svc.reattest(rig.sealer, rig.settings, keys["key-2"]["signer"], from_seq=1)
        assert len(rig.versions(1)) == 1, "a doctored ledger row must not receive a fresh signature"
        events = rig.world.rows("SELECT kind FROM public.audit_anchor_events WHERE seq = 1 AND kind = 'publish_failed'")
        assert events, "the refusal is recorded in the event log"

    def test_one_doctored_batch_stops_the_whole_re_attestation_before_anything_is_written(self, rig, keys):
        for _ in range(3):
            rig.world.add_rows(2)
            assert rig.cycle()["published"] == 1
        rig.world.bypass("UPDATE public.audit_anchor_batches SET range_digest = repeat('b', 64) WHERE seq = 3")
        with pytest.raises(RuntimeError, match="batch 3"):
            svc.reattest(rig.sealer, rig.settings, keys["key-2"]["signer"], from_seq=1)
        assert [len(rig.versions(s)) for s in (1, 2, 3)] == [1, 1, 1], "batches 1 and 2 were healthy but nothing may be half re-attested"

    def test_an_intact_ledger_still_re_attests(self, rig, keys):
        for _ in range(2):
            rig.world.add_rows(2)
            rig.cycle()
        assert svc.reattest(rig.sealer, rig.settings, keys["key-2"]["signer"], from_seq=2) == 1
        assert len(rig.versions(2)) == 2

    @pytest.mark.parametrize("from_seq", [0, -1])
    def test_a_non_positive_from_seq_is_refused(self, rig, keys, from_seq):
        with pytest.raises(ValueError, match="1 or greater"):
            svc.reattest(rig.sealer, rig.settings, keys["key-2"]["signer"], from_seq=from_seq)


# ── GAP-2 ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


OK_RESULT = {"sealed": 0, "seal_busy": False, "published": 0, "adopted": 0, "failures": [], "alerts": [], "status": {}}


class _Conn:
    closed = 0

    def close(self):
        type(self).closed += 1


@pytest.fixture()
def loop_env(monkeypatch):
    _Conn.closed = 0
    log = {"connects": 0, "cycles": 0, "sleeps": []}
    monkeypatch.setattr(svc, "settings_from_environment", lambda env=None: object())
    monkeypatch.setattr(svc, "signer_from_environment", lambda env=None: object())
    return log


class TestRunLoopSurvivesATransientFailure:
    def _drive(self, loop_env, script, **kw):
        """`script` is a list of outcomes per cycle: an exception instance to raise, or a result dict."""
        def connect():
            loop_env["connects"] += 1
            return _Conn()

        def cycle(conn, settings, signer, sleep=None):
            outcome = script[loop_env["cycles"]]
            loop_env["cycles"] += 1
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return connect, cycle

    def test_a_database_error_in_one_cycle_is_survived_and_the_next_cycle_reconnects(self, loop_env, monkeypatch):
        script = [psycopg.OperationalError("server closed the connection unexpectedly"), dict(OK_RESULT), dict(OK_RESULT)]
        connect, cycle = self._drive(loop_env, script)
        monkeypatch.setattr(svc, "run_cycle", cycle)
        code = svc.run_loop(object(), object(), 5, connect=connect, sleep=loop_env["sleeps"].append, stop=lambda: loop_env["cycles"] >= 3)
        assert loop_env["cycles"] == 3
        assert loop_env["connects"] == 2, "the dead connection was discarded and a new one opened"
        assert _Conn.closed == 2, "the failed connection and the final one were both closed"
        assert code == svc.EXIT_OPERATIONAL, "the worst code seen is still reported at the end"
        assert loop_env["sleeps"] == [5, 5], "the loop waits the interval after the failure and after the next cycle"

    def test_a_failure_to_connect_is_survived_too(self, loop_env, monkeypatch):
        attempts = {"n": 0}

        def connect():
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise psycopg.OperationalError("could not connect")
            return _Conn()

        monkeypatch.setattr(svc, "run_cycle", lambda *a, **k: dict(OK_RESULT))
        ticks = {"n": 0}

        def stop():
            ticks["n"] += 1
            return ticks["n"] > 3

        svc.run_loop(object(), object(), 1, connect=connect, sleep=lambda s: None, stop=stop)
        assert attempts["n"] == 2

    def test_a_run_of_consecutive_failures_ends_the_process_non_zero(self, loop_env, monkeypatch):
        connect, cycle = self._drive(loop_env, [psycopg.OperationalError("down")] * 10)
        monkeypatch.setattr(svc, "run_cycle", cycle)
        code = svc.run_loop(object(), object(), 1, max_consecutive_failures=3, connect=connect, sleep=lambda s: None)
        assert code == svc.EXIT_OPERATIONAL and loop_env["cycles"] == 3

    def test_a_success_resets_the_consecutive_failure_count(self, loop_env, monkeypatch):
        down = psycopg.OperationalError("down")
        connect, cycle = self._drive(loop_env, [down, down, dict(OK_RESULT), down, down, dict(OK_RESULT)])
        monkeypatch.setattr(svc, "run_cycle", cycle)
        svc.run_loop(object(), object(), 1, max_consecutive_failures=3, connect=connect, sleep=lambda s: None, stop=lambda: loop_env["cycles"] >= 6)
        assert loop_env["cycles"] == 6, "two failures, a success, two more failures never reach the limit of three in a row"

    def test_zero_means_never_give_up(self, loop_env, monkeypatch):
        connect, cycle = self._drive(loop_env, [psycopg.OperationalError("down")] * 25)
        monkeypatch.setattr(svc, "run_cycle", cycle)
        svc.run_loop(object(), object(), 1, max_consecutive_failures=0, connect=connect, sleep=lambda s: None, stop=lambda: loop_env["cycles"] >= 25)
        assert loop_env["cycles"] == 25

    def test_a_stop_request_ends_the_loop_after_the_current_cycle_with_the_worst_code(self, loop_env, monkeypatch):
        tampered = dict(OK_RESULT, alerts=[{"kind": "late_rows_detected", "detail": "x"}])
        connect, cycle = self._drive(loop_env, [tampered, dict(OK_RESULT)])
        monkeypatch.setattr(svc, "run_cycle", cycle)
        flag = {"stop": False}

        def sleep(_s):
            flag["stop"] = True

        code = svc.run_loop(object(), object(), 1, connect=connect, sleep=sleep, stop=lambda: flag["stop"])
        assert loop_env["cycles"] == 1 and code == svc.EXIT_TAMPER, "the tamper verdict of the one cycle is not lost on shutdown"
        assert _Conn.closed == 1

    def test_a_bug_is_not_swallowed(self, loop_env, monkeypatch):
        connect, cycle = self._drive(loop_env, [KeyError("a programming error")])
        monkeypatch.setattr(svc, "run_cycle", cycle)
        with pytest.raises(KeyError):
            svc.run_loop(object(), object(), 1, connect=connect, sleep=lambda s: None)
        assert _Conn.closed == 1, "the connection is still closed"

    def test_the_command_line_wires_sigterm_to_a_clean_stop(self, loop_env, monkeypatch):
        seen = {}

        def fake_loop(settings, signer, interval, max_failures, stop=None, **kw):
            seen.update(interval=interval, max_failures=max_failures)
            signal.raise_signal(signal.SIGTERM)  # what a supervisor sends
            seen["stopped"] = stop()
            return svc.EXIT_OK

        monkeypatch.setattr(svc, "run_loop", fake_loop)
        previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            assert svc.main(["run-loop", "--interval", "7", "--max-consecutive-failures", "4"]) == svc.EXIT_OK
        finally:
            for s, h in previous.items():
                signal.signal(s, h)
        assert seen == {"interval": 7, "max_failures": 4, "stopped": True}


# ── GAP-3 ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _sealed_batch(rig):
    rig.world.add_rows(4)
    assert svc.seal_all(rig.sealer, rig.settings, no_sleep)["sealed"] == 1
    [batch] = svc.pending_batches(rig.sealer, rig.settings.store.store_id)
    return batch


def _put(rig, batch, signature=None, signer=None):
    signer = signer or rig.signer
    body = core.anchor_body(batch, DEPLOYMENT, signer.key_id, signer.algorithm, dt.datetime.now(dt.timezone.utc))
    envelope = core.build_envelope(body, signature if signature is not None else signer.sign(core.signing_message(body)))
    artifact_store.verified_put(rig.store, core.object_key(DEPLOYMENT, batch.seq), envelope, _future())


def _receipts(rig):
    return rig.world.rows("SELECT count(*) FROM public.audit_anchor_receipts")[0][0]


class TestAdoptionChecksTheExistingObjectsSignature:
    def test_an_existing_object_with_a_forged_signature_is_not_adopted(self, rig):
        batch = _sealed_batch(rig)
        _put(rig, batch, signature=b"\x00" * 64)
        res = svc.publish_pending(rig.sealer, rig.settings, rig.signer, no_sleep)
        assert res["adopted"] == 0 and res["published"] == 0
        assert [f["error"] for f in res["failures"]] == ["AnchorConflict"]
        assert _receipts(rig) == 0, "no receipt may vouch for an unchecked object"
        assert rig.world.rows("SELECT count(*) FROM public.audit_anchor_events WHERE kind = 'publish_conflict'")[0][0] == 1

    def test_an_existing_object_with_the_right_signature_is_still_adopted(self, rig):
        batch = _sealed_batch(rig)
        _put(rig, batch)
        res = svc.publish_pending(rig.sealer, rig.settings, rig.signer, no_sleep)
        assert (res["adopted"], res["published"], res["failures"]) == (1, 0, [])
        assert _receipts(rig) == 1

    def test_a_signature_by_another_key_is_not_adopted_without_a_registry(self, rig, keys):
        batch = _sealed_batch(rig)
        _put(rig, batch, signer=keys["rogue"]["signer"])
        res = svc.publish_pending(rig.sealer, rig.settings, rig.signer, no_sleep)
        assert res["adopted"] == 0 and _receipts(rig) == 0

    def test_a_signature_by_another_trusted_key_is_adopted_when_a_registry_is_given(self, rig, keys):
        batch = _sealed_batch(rig)
        _put(rig, batch, signer=keys["key-2"]["signer"])
        registry = registry_for(keys, **{"only": ("key-1", "key-2"), "key-2": {"not_before_seq": 1}})
        res = svc.publish_pending(rig.sealer, rig.settings, rig.signer, no_sleep, registry=registry)
        assert res["adopted"] == 1 and _receipts(rig) == 1

    def test_a_registry_that_does_not_trust_the_key_refuses_adoption(self, rig, keys):
        batch = _sealed_batch(rig)
        _put(rig, batch, signer=keys["rogue"]["signer"])
        res = svc.publish_pending(rig.sealer, rig.settings, rig.signer, no_sleep, registry=registry_for(keys))
        assert res["adopted"] == 0 and _receipts(rig) == 0

    def test_a_signer_that_cannot_check_its_own_signatures_fails_closed(self, rig):
        batch = _sealed_batch(rig)
        _put(rig, batch)

        class NoVerify:
            key_id, algorithm = rig.signer.key_id, rig.signer.algorithm

            def sign(self, message):
                return rig.signer.sign(message)

        res = svc.publish_pending(rig.sealer, rig.settings, NoVerify(), no_sleep)
        assert res["adopted"] == 0 and _receipts(rig) == 0


class TestTheSignersCanCheckTheirOwnSignatures:
    def test_ed25519(self, keys):
        signer = keys["key-1"]["signer"]
        good = signer.sign(b"message")
        assert signer.verify_own(b"message", good)
        assert not signer.verify_own(b"another message", good)
        assert not signer.verify_own(b"message", b"\x00" * 64)
        assert not signer.verify_own(b"message", keys["key-2"]["signer"].sign(b"message"))
        assert not signer.verify_own(b"message", b"")

    def test_kms_uses_the_public_half_and_never_calls_verify(self):
        private = ec.generate_private_key(ec.SECP256R1())
        der = private.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)

        class Client:
            calls = []

            def get_public_key(self, KeyId):
                self.calls.append("get_public_key")
                return {"PublicKey": der}

            def sign(self, **kw):
                self.calls.append("sign")
                return {"Signature": private.sign(kw["Message"], ec.ECDSA(hashes.SHA256()))}

            def verify(self, **kw):  # pragma: no cover - must never be reached
                raise AssertionError("kms:Verify must not be called")

        client = Client()
        signer = signing.KmsSigner("kms-1", "arn:aws:kms:ap-south-1:111122223333:key/abc", client=client)
        sig = signer.sign(b"payload")
        assert signer.verify_own(b"payload", sig)
        assert not signer.verify_own(b"other payload", sig)
        assert not signer.verify_own(b"payload", b"garbage")
        assert "verify" not in client.calls

    def test_kms_that_cannot_return_its_public_key_is_not_a_confirmation(self):
        class Broken:
            def get_public_key(self, KeyId):
                raise RuntimeError("AccessDenied")

        signer = signing.KmsSigner("kms-1", "arn:aws:kms:ap-south-1:111122223333:key/abc", client=Broken())
        assert signer.verify_own(b"m", b"s") is False
