"""
BE-008: login and credential throttling that holds across workers and instances (clinical/shared_throttle.py, migration 0032).

What is proved here, on a scratch PostgreSQL only:

  * the database function admits EXACTLY the limit under concurrent callers, does not count a refused attempt, separates keys and scopes, and gives the
    real seconds until the window ends;
  * the limit holds across separate PROCESSES (real workers), where the in-process counter alone admits limit x workers;
  * only the two named roles can call it and none can read or write the table; nothing readable (no address) is stored;
  * the failure rules: an unreachable, un-migrated or unauthorised store degrades to the in-process limit (or denies, when asked), is logged once, is not
    hammered while down, and recovers by itself;
  * the real tenant login route, in its production (bound) mode, answers 429 with Retry-After when the SHARED limit is spent even though this worker's own
    counter is empty, and a source that is under the limit is never refused.

Window-sensitive tests wait out a window boundary first, so none depends on the wall clock landing mid-window.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
import uuid

import pytest
from psycopg.conninfo import make_conninfo

from clinical import shared_throttle, tenancy
from clinical.tests.test_privilege_boundary import _LOCAL_TEST_PASSWORD
from clinical.tests.verify_data11_support import AUTH, DSN, PLATFORM, WEB, WORKER, build_database, login_as

pytestmark = [pytest.mark.filterwarnings("ignore::DeprecationWarning")]
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WINDOW = 600  # seconds: long enough that a test never straddles one once the boundary guard has run


def _clear_boundary(window: int = WINDOW, margin: int = 20) -> None:
    """Wait out the end of a fixed window so a test's counts all land in ONE window (the function aligns windows to the epoch)."""
    left = window - (time.time() % window)
    if left < margin:
        time.sleep(left + 1)


@pytest.fixture(scope="module")
def db():
    conn = build_database()
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def _empty_table(db):
    db.execute("DELETE FROM public.rate_limit_windows")
    yield


def _hit(conn, scope, key, window, limit):
    return conn.execute("SELECT public.rate_limit_hit(%s, %s, %s, %s)", (scope, shared_throttle.key_hash(scope, key), window, limit)).fetchone()[0]


# ─── the database function ───────────────────────────────────────────────────────────────────────────────────────────────────────


class TestTheFunction:
    def test_it_admits_exactly_the_limit_under_concurrent_callers(self, db):
        _clear_boundary()
        admitted, refused, errors = [], [], []
        barrier = threading.Barrier(40)

        def worker():
            try:
                with login_as(AUTH, autocommit=True) as conn:
                    barrier.wait(timeout=30)
                    (admitted if _hit(conn, "login", "198.51.100.9", WINDOW, 10) == 0 else refused).append(1)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, errors
        assert (len(admitted), len(refused)) == (10, 30)
        assert db.execute("SELECT sum(attempts) FROM public.rate_limit_windows").fetchone()[0] == 10

    def test_negative_control_the_in_process_counter_alone_admits_the_limit_per_worker(self):
        from clinical.auth_endpoints import _InProcessLoginThrottle

        workers = [_InProcessLoginThrottle(10, WINDOW, 64) for _ in range(4)]
        admitted = sum(1 for w in workers for _ in range(10) if w.check("198.51.100.9") is None)
        assert admitted == 40  # the defect this change removes: four workers, four times the limit

    def test_a_refused_attempt_is_not_counted_so_hammering_does_not_extend_the_lockout(self, db):
        _clear_boundary()
        results = [_hit(db, "login", "198.51.100.10", WINDOW, 3) for _ in range(30)]
        assert results[:3] == [0, 0, 0] and all(r > 0 for r in results[3:])
        assert db.execute("SELECT attempts FROM public.rate_limit_windows").fetchone()[0] == 3

    def test_the_refusal_carries_the_real_seconds_until_the_window_ends(self, db):
        _clear_boundary()
        _hit(db, "login", "198.51.100.11", WINDOW, 1)
        wait = _hit(db, "login", "198.51.100.11", WINDOW, 1)
        assert 1 <= wait <= WINDOW
        assert abs(wait - (WINDOW - (time.time() % WINDOW))) <= 3

    def test_keys_and_scopes_are_independent(self, db):
        _clear_boundary()
        assert _hit(db, "login", "a", WINDOW, 1) == 0 and _hit(db, "login", "a", WINDOW, 1) > 0
        assert _hit(db, "login", "b", WINDOW, 1) == 0  # another source
        assert _hit(db, "activation", "a", WINDOW, 1) == 0  # another scope, same source

    def test_a_source_recovers_when_the_window_passes(self, db):
        deadline = 2
        _clear_boundary(deadline, margin=1)
        assert _hit(db, "login", "198.51.100.12", deadline, 1) == 0
        assert _hit(db, "login", "198.51.100.12", deadline, 1) > 0
        time.sleep(deadline + 1)
        assert _hit(db, "login", "198.51.100.12", deadline, 1) == 0

    @pytest.mark.parametrize("window,limit", [(0, 5), (-1, 5), (86401, 5), (60, 0), (60, -3), (60, 1000001)])
    def test_out_of_range_arguments_are_refused_by_the_database(self, db, window, limit):
        import psycopg

        with pytest.raises(psycopg.errors.InvalidParameterValue):
            _hit(db, "login", "x", window, limit)

    def test_expired_rows_are_removed_by_the_function_itself_and_current_ones_are_kept(self, db):
        old = "0" * 64
        db.execute(
            "INSERT INTO public.rate_limit_windows VALUES ('login', %s, now() - interval '1 day', 1)", (old,)
        )
        db.execute("SELECT setseed(0.25)")  # a fixed random() sequence: the ~2% housekeeping draw is then deterministic
        _clear_boundary()
        for i in range(600):
            _hit(db, "login", f"housekeeping-{i}", WINDOW, 5)
            if db.execute("SELECT count(*) FROM public.rate_limit_windows WHERE key_hash = %s", (old,)).fetchone()[0] == 0:
                break
        assert db.execute("SELECT count(*) FROM public.rate_limit_windows WHERE key_hash = %s", (old,)).fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM public.rate_limit_windows WHERE window_start > now() - interval '1 hour'").fetchone()[0] >= 1

    def test_nothing_readable_is_stored(self, db):
        _clear_boundary()
        _hit(db, "login", "203.0.113.77", WINDOW, 5)
        rows = db.execute("SELECT scope, key_hash FROM public.rate_limit_windows").fetchall()
        assert rows == [("login", shared_throttle.key_hash("login", "203.0.113.77"))]
        assert "203.0.113.77" not in repr(rows) and len(rows[0][1]) == 64


class TestWhoMayCallIt:
    @pytest.mark.parametrize("role", [AUTH, PLATFORM])
    def test_the_two_named_roles_can_call_it_and_cannot_touch_the_table(self, db, role):
        import psycopg

        with login_as(role, autocommit=True) as conn:
            assert conn.execute("SELECT public.rate_limit_hit('login', %s, 60, 5)", ("f" * 64,)).fetchone()[0] == 0
            for statement in (
                "SELECT * FROM public.rate_limit_windows",
                "INSERT INTO public.rate_limit_windows VALUES ('login', repeat('a', 64), now(), 1)",
                "UPDATE public.rate_limit_windows SET attempts = 1",
                "DELETE FROM public.rate_limit_windows",
                "TRUNCATE public.rate_limit_windows",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(statement)

    @pytest.mark.parametrize("role", [WEB, WORKER])
    def test_the_request_and_worker_roles_cannot_call_it(self, db, role):
        import psycopg

        with login_as(role, autocommit=True) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT public.rate_limit_hit('login', %s, 60, 5)", ("f" * 64,))

    def test_the_function_is_a_definer_with_a_pinned_search_path(self, db):
        row = db.execute(
            "SELECT prosecdef, proconfig::text FROM pg_proc WHERE proname = 'rate_limit_hit' AND pronamespace = 'public'::regnamespace"
        ).fetchone()
        assert row[0] is True and "search_path=pg_catalog, public, pg_temp" in row[1]


# ─── the layering, with an injected store ──────────────────────────────────────────────────────────────────────────────────────


class FakeStore:
    """A shared store that several throttles (several 'workers') can point at. `fail` makes it raise."""

    def __init__(self):
        self.calls = 0
        self.counts: dict = {}
        self.fail = False
        self._lock = threading.Lock()

    def hit(self, scope, hashed, window, limit):
        with self._lock:
            self.calls += 1
            if self.fail:
                raise ConnectionError("store down: host=db.internal password=hunter2")  # the message must never reach a log
            n = self.counts.get((scope, hashed), 0)
            if n >= limit:
                return 7
            self.counts[(scope, hashed)] = n + 1
            return 0


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _worker(store, clock=None, *, limit=5, role="auth"):
    from clinical.auth_endpoints import _InProcessLoginThrottle

    return shared_throttle.SharedThrottle(
        "login", _InProcessLoginThrottle(limit, 60, 64), max_attempts=limit, window_seconds=60, role=role, store=store, clock=clock or Clock()
    )


@pytest.fixture()
def database_backend(monkeypatch):
    monkeypatch.setenv("CLINICAL_THROTTLE_BACKEND", "database")
    monkeypatch.delenv("CLINICAL_THROTTLE_ON_STORE_FAILURE", raising=False)
    monkeypatch.delenv("CLINICAL_THROTTLE_RETRY_SECONDS", raising=False)


class TestAcrossWorkers:
    def test_several_workers_sharing_a_store_admit_the_limit_in_total_not_per_worker(self, database_backend):
        store = FakeStore()
        workers = [_worker(store) for _ in range(4)]
        admitted = sum(1 for w in workers for _ in range(5) if w.check("198.51.100.9") is None)
        assert admitted == 5  # not 20

    def test_concurrent_requests_on_several_workers_admit_exactly_the_limit(self, database_backend):
        store = FakeStore()
        workers = [_worker(store, limit=8) for _ in range(4)]
        admitted, barrier = [], threading.Barrier(32)

        def go(w):
            barrier.wait(timeout=30)
            if w.check("198.51.100.9") is None:
                admitted.append(1)

        threads = [threading.Thread(target=go, args=(workers[i % 4],)) for i in range(32)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(admitted) == 8

    def test_a_legitimate_user_under_the_limit_is_never_refused_and_others_are_unaffected(self, database_backend):
        store = FakeStore()
        a, b = _worker(store), _worker(store)
        assert [a.check("203.0.113.1") for _ in range(3)] == [None, None, None]  # a mistyped password or three
        assert [b.check("203.0.113.1") for _ in range(2)] == [None, None]  # then the same person on another worker: still within the limit
        assert b.check("203.0.113.1") is not None  # the sixth, anywhere, is the refusal
        assert a.check("203.0.113.2") is None  # a different source is untouched by it

    def test_the_local_layer_refuses_a_flood_without_touching_the_store(self, database_backend):
        store = FakeStore()
        w = _worker(store, limit=5)
        for _ in range(5):
            w.check("198.51.100.9")
        before = store.calls
        assert all(w.check("198.51.100.9") is not None for _ in range(200))
        assert store.calls == before  # an unauthenticated flood does not become database load

    def test_the_refusal_seconds_come_from_the_store(self, database_backend):
        store = FakeStore()
        w1, w2 = _worker(store, limit=1), _worker(store, limit=1)
        assert w1.check("x") is None
        assert w2.check("x") == 7


class TestFailureAndRecovery:
    def test_a_down_store_degrades_to_the_in_process_limit_and_logs_once_without_secrets(self, database_backend, caplog):
        store, clock = FakeStore(), Clock()
        store.fail = True
        w = _worker(store, clock, limit=3)
        with caplog.at_level(logging.WARNING, logger="clinical.shared_throttle"):
            results = [w.check("198.51.100.9") for _ in range(6)]
        assert results[:3] == [None] * 3 and all(r is not None for r in results[3:])  # still limited, per worker
        assert w.degraded
        messages = [r.getMessage() for r in caplog.records]
        assert len([m for m in messages if "unavailable" in m]) == 1
        assert "hunter2" not in " ".join(messages) and "db.internal" not in " ".join(messages)

    def test_a_down_store_is_not_retried_on_every_request(self, database_backend):
        store, clock = FakeStore(), Clock()
        store.fail = True
        w = _worker(store, clock, limit=1000)
        for _ in range(50):
            w.check("198.51.100.9")
        assert store.calls == 1  # one attempt, then the cool-down
        clock.t += 6  # past the 5-second default
        w.check("198.51.100.9")
        assert store.calls == 2

    def test_it_recovers_by_itself_and_says_so_once(self, database_backend, caplog):
        store, clock = FakeStore(), Clock()
        store.fail = True
        w = _worker(store, clock, limit=1000)
        w.check("a")
        store.fail = False
        clock.t += 6
        with caplog.at_level(logging.WARNING, logger="clinical.shared_throttle"):
            assert w.check("a") is None
            w.check("a")
        assert not w.degraded
        assert [r.getMessage() for r in caplog.records].count("shared login throttle recovered for scope login") == 1
        assert store.counts  # and it is counting in the shared store again

    def test_deny_mode_refuses_while_the_store_is_down_and_admits_again_when_it_is_back(self, database_backend, monkeypatch):
        monkeypatch.setenv("CLINICAL_THROTTLE_ON_STORE_FAILURE", "deny")
        monkeypatch.setenv("CLINICAL_THROTTLE_RETRY_SECONDS", "4")
        store, clock = FakeStore(), Clock()
        store.fail = True
        w = _worker(store, clock)
        assert w.check("a") == 4 and w.check("b") == 4  # refused, told when to come back
        store.fail = False
        clock.t += 5
        assert w.check("a") is None

    def test_an_unreachable_database_degrades_and_never_raises(self, database_backend, monkeypatch):
        monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
        monkeypatch.setenv("CLINICAL_AUTH_DSN", "postgresql://nobody:x@127.0.0.1:1/none?connect_timeout=1")
        w = _worker(shared_throttle.DatabaseCounter("auth"), limit=2)
        results = [w.check("a") for _ in range(3)]
        assert results[:2] == [None, None] and results[2] is not None and w.degraded  # still limited per worker

    def test_a_missing_dsn_degrades_and_never_raises(self, database_backend, monkeypatch):
        monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
        monkeypatch.delenv("CLINICAL_AUTH_DSN", raising=False)
        w = _worker(shared_throttle.DatabaseCounter("auth"), limit=2)
        assert w.check("a") is None and w.degraded

    def test_an_unmigrated_database_degrades_and_never_raises(self, database_backend, monkeypatch, db):
        monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
        monkeypatch.setenv("CLINICAL_AUTH_DSN", make_conninfo(DSN, user=AUTH, password=_LOCAL_TEST_PASSWORD))
        db.execute("ALTER FUNCTION public.rate_limit_hit(text, text, integer, integer) RENAME TO rate_limit_hit_away")
        try:
            w = _worker(shared_throttle.DatabaseCounter("auth"), limit=2)
            assert w.check("a") is None and w.degraded
            assert w.check("a") is None and w.check("a") is not None  # the in-process limit still holds
        finally:
            db.execute("ALTER FUNCTION public.rate_limit_hit_away(text, text, integer, integer) RENAME TO rate_limit_hit")

    def test_a_connection_that_dies_is_replaced(self, database_backend, monkeypatch, db):
        _clear_boundary()
        monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
        monkeypatch.setenv("CLINICAL_AUTH_DSN", make_conninfo(DSN, user=AUTH, password=_LOCAL_TEST_PASSWORD))
        store = shared_throttle.DatabaseCounter("auth")
        key = shared_throttle.key_hash("login", "k")
        assert store.hit("login", key, WINDOW, 5) == 0
        # the server restarts or a proxy cuts the connection: the client does not know until it uses it
        db.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s AND pid <> pg_backend_pid()", (AUTH,))
        with pytest.raises(Exception):  # noqa: B017 -- the first call after the cut reports it (the caller applies the failure rule)
            store.hit("login", key, WINDOW, 5)
        assert store.hit("login", key, WINDOW, 5) == 0  # the next one reconnects by itself
        store._conn.close()
        assert store.hit("login", key, WINDOW, 5) == 0  # and a connection the client knows is closed is replaced before use
        store.close()


class TestConfiguration:
    @pytest.mark.parametrize("name,value", [
        ("CLINICAL_THROTTLE_BACKEND", "redis"),
        ("CLINICAL_THROTTLE_ON_STORE_FAILURE", "ignore"),
        ("CLINICAL_THROTTLE_RETRY_SECONDS", "soon"),
        ("CLINICAL_THROTTLE_RETRY_SECONDS", "-1"),
    ])
    def test_an_unreadable_setting_refuses_to_start_naming_the_variable(self, monkeypatch, name, value):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError, match=name):
            shared_throttle.validate_configuration()

    def test_auto_is_the_database_in_the_bound_production_mode_and_in_process_in_legacy_mode(self, monkeypatch):
        monkeypatch.delenv("CLINICAL_THROTTLE_BACKEND", raising=False)
        store = FakeStore()
        monkeypatch.setenv(tenancy.TENANT_MODE_ENV, "legacy")  # by name: the suite pins that only the two conftests spell the legacy pin out
        w = _worker(store)
        w.check("a")
        assert store.calls == 0
        monkeypatch.delenv("CLINICAL_TENANT_MODE")
        w.check("a")
        assert store.calls == 1

    def test_the_platform_service_uses_the_database_even_under_the_legacy_tenant_pin(self, monkeypatch):
        monkeypatch.delenv("CLINICAL_THROTTLE_BACKEND", raising=False)
        monkeypatch.setenv(tenancy.TENANT_MODE_ENV, "legacy")  # by name: the suite pins that only the two conftests spell the legacy pin out
        store = FakeStore()
        _worker(store, role="platform").check("a")
        assert store.calls == 1

    def test_memory_never_touches_the_store(self, monkeypatch):
        monkeypatch.setenv("CLINICAL_THROTTLE_BACKEND", "memory")
        monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
        store = FakeStore()
        _worker(store).check("a")
        assert store.calls == 0

    def test_every_login_and_credential_throttle_in_the_service_is_the_shared_kind(self):
        from clinical import auth_endpoints, credential_endpoints, platform_endpoints

        for throttle in (
            auth_endpoints._LOGIN_THROTTLE,
            auth_endpoints._ACTIVATION_THROTTLE,
            platform_endpoints._LOGIN_THROTTLE,
            credential_endpoints._PASSWORD_THROTTLE,
        ):
            assert isinstance(throttle, shared_throttle.SharedThrottle)
        assert {t.scope for t in (auth_endpoints._LOGIN_THROTTLE, auth_endpoints._ACTIVATION_THROTTLE, platform_endpoints._LOGIN_THROTTLE, credential_endpoints._PASSWORD_THROTTLE)} == {"login", "activation", "platform_login", "password"}


# ─── real separate processes ─────────────────────────────────────────────────────────────────────────────────────────────────


_WORKER_SCRIPT = """
import os, sys, time
from clinical.auth_endpoints import _InProcessLoginThrottle
from clinical import shared_throttle
limit, window, start_at = int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3])
t = shared_throttle.SharedThrottle("login", _InProcessLoginThrottle(limit, window, 64), max_attempts=limit, window_seconds=window, role="auth")
while time.time() < start_at:
    pass
print(sum(1 for _ in range(limit) if t.check("198.51.100.9") is None))
"""


class TestSeparateWorkerProcesses:
    def _run(self, workers, backend, limit=10):
        _clear_boundary()
        env = {
            **os.environ,
            "CLINICAL_THROTTLE_BACKEND": backend,
            "CLINICAL_AUTH_DSN": make_conninfo(DSN, user=AUTH, password=_LOCAL_TEST_PASSWORD),
            "PYTHONPATH": ROOT,
        }
        env.pop("CLINICAL_TENANT_MODE", None)
        start_at = time.time() + 4
        procs = [
            subprocess.Popen([sys.executable, "-c", _WORKER_SCRIPT, str(limit), str(WINDOW), str(start_at)], env=env, cwd=ROOT,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(workers)
        ]
        outs = [p.communicate(timeout=120) for p in procs]
        assert all(p.returncode == 0 for p in procs), [o[1][-400:] for o in outs]
        return sum(int(o[0].strip()) for o in outs)

    def test_four_real_worker_processes_admit_the_limit_in_total(self, db):
        assert self._run(4, "database") == 10

    def test_negative_control_the_same_four_processes_on_the_in_process_backend_admit_four_times_the_limit(self, db):
        assert self._run(4, "memory") == 40


# ─── the real route, in its production mode ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.bound_tenancy
class TestTheRealLoginRoute:
    @pytest.fixture()
    def client(self, db, monkeypatch, database_backend):
        from fastapi.testclient import TestClient

        from clinical import auth_endpoints
        from clinical.app import app

        _clear_boundary(60, margin=8)
        monkeypatch.setenv("CLINICAL_WEB_DSN", make_conninfo(DSN, user=WEB, password=_LOCAL_TEST_PASSWORD))
        monkeypatch.setenv("CLINICAL_AUTH_DSN", make_conninfo(DSN, user=AUTH, password=_LOCAL_TEST_PASSWORD))
        monkeypatch.setenv("CLINICAL_TOTP_SECRET_KEYS", __import__("cryptography.fernet", fromlist=["Fernet"]).Fernet.generate_key().decode())
        monkeypatch.delenv("CLINICAL_TRUSTED_PROXIES", raising=False)
        monkeypatch.setattr(auth_endpoints._LOGIN_THROTTLE, "_store", shared_throttle.DatabaseCounter("auth"))
        yield TestClient(app, base_url="https://testserver", client=("198.51.100.200", 4567), raise_server_exceptions=False)
        auth_endpoints._LOGIN_THROTTLE._store.close()

    def _login(self, client):
        return client.post("/auth/login", json={"email": "nobody@example.org", "org_id": str(uuid.uuid4()), "password": "wrong-password-1", "totp_code": "000000"})

    def test_a_second_worker_with_an_empty_counter_still_gets_the_shared_refusal(self, client):
        from clinical import auth_endpoints

        throttle = auth_endpoints._LOGIN_THROTTLE
        limit = throttle._max_attempts
        first = [self._login(client).status_code for _ in range(limit)]
        assert set(first) == {401}  # under the limit: the ordinary refusal, never a throttle
        throttle._local.reset()  # this is what ANOTHER worker's counter looks like: it has seen nothing
        r = self._login(client)
        assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
        assert r.json()["detail"] == "Too many login attempts. Try again shortly."

    def test_another_source_is_not_affected_by_the_refusal(self, client):
        from clinical import auth_endpoints

        throttle = auth_endpoints._LOGIN_THROTTLE
        for _ in range(throttle._max_attempts):
            self._login(client)
        throttle._local.reset()
        assert self._login(client).status_code == 429
        other = type(client)(client.app, base_url="https://testserver", client=("198.51.100.201", 4567), raise_server_exceptions=False)
        assert self._login(other).status_code == 401
