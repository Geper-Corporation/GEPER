# ruff: noqa: F811  (fixtures are imported from audit_anchor_support and used as parameters)
"""
Migration 0028 against REAL PostgreSQL: the append-only triggers, the least-privilege roles, the sealing function's ordering guarantee and
the canonical forms the independent verifier shares with the database. Adversarial: every test that claims a protection also shows what
the same actor CAN still do, so nothing here is read as "a superuser is stopped" -- the superuser is detected, in
test_audit_anchor_publish_verify.py, not prevented.
"""

from __future__ import annotations

import datetime as dt
import threading
import uuid

import psycopg
import pytest

from clinical import audit_anchor as core
from clinical.tests.audit_anchor_support import anchor_world, settings_for, world  # noqa: F401


def _seal(conn, n: int = 50000):
    return conn.execute("SELECT * FROM public.audit_anchor_seal(%s)", (n,)).fetchone()


# ── 1. audit_log is append-only for EVERY role, the owner included ───────────────────────────────────────────────────────────────


class TestAuditLogIsAppendOnly:
    @pytest.mark.parametrize("statement", [
        "UPDATE public.audit_log SET action = 'tampered'",
        "DELETE FROM public.audit_log",
        "TRUNCATE public.audit_log",
        "TRUNCATE public.audit_log RESTART IDENTITY CASCADE",
    ])
    def test_the_owner_and_superuser_are_refused_by_the_trigger(self, world, statement):
        world.add_rows(3)
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match="append-only"):
            world.owner.execute(statement)
        assert world.rows("SELECT count(*), min(action) FROM public.audit_log")[0] == (3, "test_action")

    @pytest.mark.parametrize("role", ["clinical_app", "clinical_web", "clinical_worker", "clinical_retention", "clinical_platform", "clinical_audit_anchor", "clinical_audit_verifier"])
    @pytest.mark.parametrize("statement", ["UPDATE public.audit_log SET action = 'x'", "DELETE FROM public.audit_log", "TRUNCATE public.audit_log"])
    def test_every_application_role_is_refused_before_the_trigger_is_even_reached(self, world, role, statement):
        world.add_rows(1)
        with world.as_role(role) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)
        assert world.rows("SELECT count(*) FROM public.audit_log")[0][0] == 1

    def test_a_correcting_row_is_still_an_ordinary_insert(self, world):
        world.add_rows(2)
        assert world.rows("SELECT count(*) FROM public.audit_log")[0][0] == 2

    def test_it_is_NOT_a_barrier_against_a_superuser_and_this_test_says_so(self, world):
        """The honest limit: session_replication_role=replica, or DISABLE TRIGGER, defeats every trigger. That is why the anchors exist."""
        world.add_rows(2)
        world.bypass("UPDATE public.audit_log SET action = 'rewritten'")
        assert world.rows("SELECT DISTINCT action FROM public.audit_log") == [("rewritten",)]
        world.owner.execute("ALTER TABLE public.audit_log DISABLE TRIGGER trg_audit_log_no_delete")
        try:
            world.owner.execute("DELETE FROM public.audit_log")
            assert world.rows("SELECT count(*) FROM public.audit_log")[0][0] == 0
        finally:
            world.owner.execute("ALTER TABLE public.audit_log ENABLE TRIGGER trg_audit_log_no_delete")

    def test_the_ledger_tables_are_append_only_too(self, world):
        world.add_rows(2)
        with world.as_role("clinical_audit_anchor") as a:
            assert _seal(a)[0] == "sealed"
            a.execute("SELECT public.audit_anchor_record_receipt(1, 's3:b', 'k', 'v1', repeat('a', 64), 'key-1')")
            a.execute("SELECT public.audit_anchor_record_event(1, 'publish_failed', '{}'::jsonb)")
        for statement in (
            "UPDATE public.audit_anchor_batches SET row_count = 1", "DELETE FROM public.audit_anchor_batches", "TRUNCATE public.audit_anchor_batches CASCADE",
            "UPDATE public.audit_anchor_events SET kind = 'anchor_lag'", "DELETE FROM public.audit_anchor_receipts", "TRUNCATE public.audit_anchor_receipts",
        ):
            with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match="append-only"):
                world.owner.execute(statement)


# ── 2. the sealing role has no access to audit content, patient data, or the audit trigger machinery ──────────────────────────────


class TestAnchorRoleIsLeastPrivilege:
    def test_it_cannot_read_audit_rows_or_any_tenant_table(self, world):
        world.add_rows(2)
        with world.as_role("clinical_audit_anchor") as a:
            for table in ("audit_log", "patients", "users", "reports", "genomic_result_documents", "sessions", "organisations", "samples"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    a.execute(f"SELECT 1 FROM public.{table}")

    def test_it_cannot_write_audit_rows_or_the_ledger_directly(self, world):
        with world.as_role("clinical_audit_anchor") as a:
            for sql in (
                "INSERT INTO public.audit_log (\"timestamp\", action) VALUES (now(), 'forged')",
                "INSERT INTO public.audit_anchor_batches (seq, after_log_id, first_log_id, last_log_id, row_count, range_digest, prev_batch_digest, batch_digest, sealed_at) "
                "VALUES (1, 0, 1, 1, 1, repeat('a',64), repeat('0',64), repeat('b',64), now())",
                "INSERT INTO public.audit_anchor_receipts (seq, store_id, object_key, version_id, object_sha256, signing_key_id, published_at) VALUES (1,'s','k','v',repeat('a',64),'k',now())",
                "UPDATE public.audit_anchor_batches SET row_count = 9",
                "DELETE FROM public.audit_anchor_events",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    a.execute(sql)

    def test_it_cannot_disable_or_replace_the_triggers_or_change_the_session_role(self, world):
        with world.as_role("clinical_audit_anchor") as a:
            for sql in (
                "ALTER TABLE public.audit_log DISABLE TRIGGER trg_audit_log_no_update",
                "ALTER TABLE public.audit_log DISABLE TRIGGER ALL",
                "DROP TRIGGER trg_audit_log_no_delete ON public.audit_log",
                "CREATE OR REPLACE FUNCTION public.audit_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$",
                "CREATE OR REPLACE FUNCTION public.audit_log_row_canonical(a public.audit_log) RETURNS text LANGUAGE sql AS $$ SELECT 'x' $$",
                "SET session_replication_role = replica",
                "ALTER TABLE public.audit_log DISABLE ROW LEVEL SECURITY",
            ):
                with pytest.raises((psycopg.errors.InsufficientPrivilege, psycopg.errors.UndefinedFunction, psycopg.errors.WrongObjectType)):
                    a.execute(sql)
        assert world.rows("SELECT count(*) FROM pg_trigger WHERE tgrelid = 'public.audit_log'::regclass AND NOT tgisinternal AND tgenabled = 'O'")[0][0] == 3

    def test_the_catalogue_says_the_same(self, world):
        for fn in ("audit_anchor_seal(integer)", "audit_anchor_pending(text)", "audit_anchor_status()", "audit_anchor_recent_check(integer)"):
            for role in ("clinical_web", "clinical_worker", "clinical_app", "clinical_retention", "clinical_platform", "clinical_auth"):
                assert world.rows("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, f"public.{fn}")) == [(False,)], (role, fn)
        assert world.rows("SELECT has_function_privilege('clinical_audit_anchor', 'public.audit_anchor_seal(integer)', 'EXECUTE')") == [(True,)]
        assert world.rows("SELECT NOT has_schema_privilege('clinical_audit_anchor', 'clinical_private', 'USAGE')") == [(True,)]

    def test_the_other_roles_cannot_read_the_ledger_or_call_the_functions(self, world):
        for role in ("clinical_web", "clinical_app", "clinical_retention", "clinical_worker", "clinical_platform"):
            with world.as_role(role) as c:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute("SELECT 1 FROM public.audit_anchor_batches")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute("SELECT * FROM public.audit_anchor_seal(10)")

    def test_the_seal_functions_search_path_cannot_be_hijacked(self, world):
        """A role that can create objects cannot shadow a function the definer calls: the path is pinned with pg_temp last."""
        row = world.rows("SELECT proconfig::text FROM pg_proc WHERE proname = 'audit_anchor_seal'")[0][0]
        assert "search_path=pg_catalog, public, pg_temp" in row


class TestVerifierRoleIsReadOnly:
    def test_it_reads_every_organisation_and_writes_nothing(self, world):
        a, b = uuid.uuid4(), uuid.uuid4()
        world.add_rows(2, org=a)
        world.add_rows(3, org=b)
        with world.as_role("clinical_audit_verifier") as v:
            assert v.execute("SELECT count(*) FROM public.audit_log").fetchone()[0] == 5
            for sql in ("INSERT INTO public.audit_log (\"timestamp\", action) VALUES (now(), 'x')", "UPDATE public.audit_log SET action='x'", "DELETE FROM public.audit_log", "TRUNCATE public.audit_log"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    v.execute(sql)
            for table in ("patients", "users", "reports", "genomic_result_documents"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    v.execute(f"SELECT 1 FROM public.{table}")


class TestTenantIsolationIsPreserved:
    def test_the_policy_set_is_unchanged_but_for_the_one_added_for_the_verifier(self, world):
        """0028 ADDED one policy (SELECT, to the verifier role only) and altered none."""
        pols = {(n, r, c) for n, r, c in world.rows("SELECT policyname, roles::text, cmd FROM pg_policies WHERE tablename = 'audit_log'")}
        assert pols == {
            ("audit_verifier_read", "{clinical_audit_verifier}", "SELECT"),
            ("auth_all", "{clinical_auth}", "ALL"),
            ("platform_read", "{clinical_platform}", "SELECT"),
            ("provision_insert", "{clinical_app}", "INSERT"),
            ("tenant_bound", "{clinical_web,clinical_worker}", "ALL"),
            ("tenant_bound_retention", "{clinical_retention}", "ALL"),
        }

    def test_tenant_request_roles_unbound_still_see_no_audit_row_and_the_anchor_role_sees_none_either(self, world):
        world.add_rows(2, org=uuid.uuid4())
        world.add_rows(3, org=uuid.uuid4())
        for role in ("clinical_web", "clinical_worker", "clinical_retention", "clinical_platform"):
            with world.as_role(role) as c:
                try:
                    assert c.execute("SELECT count(*) FROM public.audit_log").fetchone()[0] == 0, role
                except psycopg.errors.InsufficientPrivilege:
                    pass  # no SELECT at all is also isolation

    def test_the_ledger_carries_no_tenant_column_at_all(self, world):
        cols = {r[0] for r in world.rows("SELECT column_name FROM information_schema.columns WHERE table_name IN ('audit_anchor_batches','audit_anchor_receipts','audit_anchor_events')")}
        assert not ({"org_id", "user_id", "details", "resource_id", "patient_id"} & cols - {"detail"})
        assert "detail" in cols  # events carry bounded diagnostic text only, written by the service


# ── 3. the sealing function ──────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestSealing:
    def test_nothing_to_seal_on_an_empty_table(self, world):
        with world.as_role("clinical_audit_anchor") as a:
            assert _seal(a)[0] == "nothing"

    def test_it_seals_a_contiguous_chain_and_the_chain_links(self, world):
        with world.as_role("clinical_audit_anchor") as a:
            world.add_rows(5)
            b1 = _seal(a)
            world.add_rows(3)
            b2 = _seal(a)
            assert (b1[0], b1[1], b1[2], b1[3], b1[4], b1[5]) == ("sealed", 1, 0, 1, 5, 5)
            assert (b2[1], b2[2], b2[3], b2[4], b2[5]) == (2, 5, 6, 8, 3)
            assert b2[7] == b1[8]  # prev_batch_digest is the previous batch_digest
            assert b1[7] == "0" * 64
            assert _seal(a)[0] == "nothing"

    def test_a_large_table_is_cut_into_bounded_batches(self, world):
        world.add_rows(10)
        with world.as_role("clinical_audit_anchor") as a:
            got = [_seal(a, 4) for _ in range(4)]
        assert [g[0] for g in got] == ["sealed", "sealed", "sealed", "nothing"]
        assert [g[5] for g in got[:3]] == [4, 4, 2]

    def test_gaps_in_log_id_from_rolled_back_inserts_are_legitimate_and_are_covered(self, world):
        world.add_rows(2)
        with world.psycopg.connect(world.dsn) as c:
            c.execute("INSERT INTO public.audit_log (\"timestamp\", action) VALUES (now(), 'will-roll-back')")
            c.rollback()
        world.add_rows(2)
        with world.as_role("clinical_audit_anchor") as a:
            b = _seal(a)
        assert b[0] == "sealed" and b[5] == 4 and b[4] == 5  # four rows, last id 5: id 3 was never committed

    def test_it_refuses_to_seal_while_an_insert_is_in_flight_then_seals_the_late_committer(self, world):
        """THE ordering guarantee. Session A takes id N and does not commit; session B takes N+1 and commits. Sealing up to N+1 now would
        leave N outside every batch forever. The function must say 'busy', and after A commits seal BOTH."""
        world.add_rows(1)
        a_conn = world.psycopg.connect(world.dsn)
        try:
            a_conn.execute("INSERT INTO public.audit_log (\"timestamp\", action) VALUES (now(), 'slow-writer')")  # id 2, uncommitted
            world.add_rows(1)  # id 3, committed
            with world.as_role("clinical_audit_anchor") as sealer:
                assert _seal(sealer)[0] == "busy"
                assert world.rows("SELECT count(*) FROM public.audit_anchor_batches")[0][0] == 0
                a_conn.commit()
                b = _seal(sealer)
            assert (b[0], b[3], b[4], b[5]) == ("sealed", 1, 3, 3)
        finally:
            a_conn.close()

    def test_a_rolled_back_in_flight_insert_does_not_block_for_ever(self, world):
        world.add_rows(1)
        a_conn = world.psycopg.connect(world.dsn)
        a_conn.execute("INSERT INTO public.audit_log (\"timestamp\", action) VALUES (now(), 'abandoned')")
        with world.as_role("clinical_audit_anchor") as sealer:
            assert _seal(sealer)[0] == "busy"
            a_conn.rollback()
            a_conn.close()
            assert _seal(sealer)[0] == "sealed"

    def test_a_second_sealer_is_turned_away_not_duplicated(self, world):
        world.add_rows(3)
        holder = world.as_role("clinical_audit_anchor", autocommit=False)
        try:
            row = holder.execute("SELECT * FROM public.audit_anchor_seal(100)").fetchone()  # holds the advisory lock until commit
            assert row[0] == "sealed"
            with world.as_role("clinical_audit_anchor") as other:
                assert _seal(other)[0] == "locked"
            holder.commit()
        finally:
            holder.close()
        assert world.rows("SELECT count(*) FROM public.audit_anchor_batches")[0][0] == 1

    def test_it_refuses_a_non_read_committed_transaction(self, world):
        world.add_rows(1)
        with world.as_role("clinical_audit_anchor", autocommit=False) as a:
            a.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            with pytest.raises(psycopg.errors.Error, match="READ COMMITTED"):
                a.execute("SELECT * FROM public.audit_anchor_seal(10)")

    def test_it_refuses_a_sequence_with_a_cache(self, world):
        world.add_rows(1)
        world.owner.execute("ALTER SEQUENCE public.audit_log_log_id_seq CACHE 20")
        try:
            with world.as_role("clinical_audit_anchor") as a:
                with pytest.raises(psycopg.errors.Error, match="CACHE"):
                    _seal(a)
        finally:
            world.owner.execute("ALTER SEQUENCE public.audit_log_log_id_seq CACHE 1")

    def test_parameters_are_validated(self, world):
        with world.as_role("clinical_audit_anchor") as a:
            for bad in (0, -1, 10_000_000):
                with pytest.raises(psycopg.errors.Error):
                    _seal(a, bad)

    def test_concurrent_inserters_and_a_sealer_never_lose_a_row(self, world):
        """Hammer: writers commit continuously while the sealer runs; every committed row ends up in exactly one batch."""
        errors: list = []

        def writer(n: int) -> None:
            try:
                with world.psycopg.connect(world.dsn, autocommit=True) as c:
                    for _ in range(n):
                        c.execute('INSERT INTO public.audit_log ("timestamp", action) VALUES (now(), %s)', (f"w{threading.get_ident()}",))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(60,)) for _ in range(4)]
        for t in threads:
            t.start()
        with world.as_role("clinical_audit_anchor") as a:
            while any(t.is_alive() for t in threads):
                _seal(a, 40)
            for t in threads:
                t.join()
            while _seal(a, 40)[0] in ("sealed", "busy"):
                pass
        assert not errors
        total = world.rows("SELECT count(*) FROM public.audit_log")[0][0]
        covered = world.rows("SELECT coalesce(sum(row_count), 0) FROM public.audit_anchor_batches")[0][0]
        assert total == 240 and covered == 240
        # and every batch's range is exactly its predecessor's end: no row can fall between two batches
        assert world.rows("SELECT count(*) FROM public.audit_anchor_batches b JOIN public.audit_anchor_batches p ON p.seq = b.seq - 1 WHERE b.after_log_id <> p.last_log_id")[0][0] == 0
        assert world.rows("SELECT count(*) FROM public.audit_anchor_events")[0][0] == 0
        assert world.rows("SELECT * FROM public.audit_anchor_recent_check(1000) WHERE expected_rows <> actual_rows OR NOT digest_matches") == []


class TestChainTrigger:
    def test_the_ledger_refuses_a_batch_that_does_not_continue_the_last(self, world):
        world.add_rows(2)
        with world.as_role("clinical_audit_anchor") as a:
            _seal(a)
        with pytest.raises(psycopg.errors.CheckViolation):
            world.owner.execute(
                "INSERT INTO public.audit_anchor_batches VALUES (3, 2, 3, 3, 1, repeat('a',64), repeat('b',64), repeat('c',64), now())"  # skips seq 2
            )
        with pytest.raises(psycopg.errors.CheckViolation):
            world.owner.execute(
                "INSERT INTO public.audit_anchor_batches VALUES (2, 0, 3, 3, 1, repeat('a',64), repeat('b',64), repeat('c',64), now())"  # wrong range start
            )


# ── 4. Python and SQL agree on the canonical forms (the verifier hashes in Python and must match the sealer) ───────────────────────


class TestCanonicalFormsAgree:
    def test_the_sealer_and_the_python_verifier_produce_the_same_range_digest_for_awkward_data(self, world):
        c = world.owner
        nasty = ["plain", "ünïcödé ✓ 日本語", "line\nbreak", "tab\there", "1:fake-prefix", "-", "", "\x1funit-sep", "quote\"'\\", "emoji 🧬"]
        for i, text in enumerate(nasty):
            c.execute(
                'INSERT INTO public.audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)',
                (uuid.uuid4() if i % 2 else None, None if i % 3 == 0 else uuid.uuid4(), dt.datetime(2026, 1, 2, 3, 4, 5, 123456 + i, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))),
                 text or None, text, text or None, text, None if i == 4 else text, '{"k": "%s", "n": [1, 2.50, null], "z": {"b": 1, "a": 2}}' % text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t").replace("\x1f", "\\u001f"),
                 None if i % 4 == 0 else "2001:db8::%d" % i),
            )
        with world.as_role("clinical_audit_anchor") as a:
            sealed = _seal(a)
        count, first, last, digest = core.iter_range_digest(world.as_role("clinical_audit_verifier", autocommit=False), 0, sealed[4])
        assert (count, first, last) == (10, 1, 10)
        assert digest == sealed[6]

    def test_the_batch_digest_matches_between_sql_and_python(self, world):
        world.add_rows(3)
        with world.as_role("clinical_audit_anchor") as a:
            s = _seal(a)
        b = core.Batch.from_row(s[1:])  # seq.. sealed_at
        assert b.recomputed_digest() == b.batch_digest
