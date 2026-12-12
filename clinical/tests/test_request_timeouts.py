# ruff: noqa: F811
"""QA audit BE-007: a web or auth transaction has a statement, lock and idle-in-transaction limit, set transaction-locally.

Against a real scratch PostgreSQL. The limits are engineering defaults (30 s / 5 s / 60 s), configurable; the `legacy`, `worker` and `provision` modes are not limited
(they run long on purpose)."""

import time

import psycopg
import pytest

from clinical.data_access import (
    ConfigurationError,
    DataAccess,
    request_timeouts_from_environment,
    transactional,
)
from clinical.tests.onb_dao_support import Env, env  # noqa: F401  (fixture)


class _Probe(DataAccess):
    """A DataAccess with two transactional methods that report and use the limits. `auth` mode binds no tenant, so no session is needed."""

    @transactional
    def show(self, setting: str) -> str:
        return self._query_one(f"SHOW {setting}")[0]  # noqa: S608  (a literal from this test)

    @transactional
    def sleep(self, seconds: float) -> None:
        self._query_one("SELECT pg_sleep(%s)", (seconds,))


def _dao(env: Env, mode: str, monkeypatch, **environment) -> _Probe:
    for name, value in environment.items():
        monkeypatch.setenv(name, str(value))
    return _Probe(env.conn, tenant_mode=mode)


class TestConfiguration:
    def test_defaults_when_unset_or_blank(self):
        assert request_timeouts_from_environment({}) == {
            "statement_timeout": 30000,
            "lock_timeout": 5000,
            "idle_in_transaction_session_timeout": 60000,
        }
        assert request_timeouts_from_environment({"CLINICAL_LOCK_TIMEOUT_MS": " "})["lock_timeout"] == 5000

    def test_a_valid_override_is_taken(self):
        assert request_timeouts_from_environment({"CLINICAL_STATEMENT_TIMEOUT_MS": "1234"})["statement_timeout"] == 1234

    @pytest.mark.parametrize(
        "name", ["CLINICAL_STATEMENT_TIMEOUT_MS", "CLINICAL_LOCK_TIMEOUT_MS", "CLINICAL_IDLE_IN_TRANSACTION_TIMEOUT_MS"]
    )
    @pytest.mark.parametrize("bad", ["abc", "5O", "0", "-1", "1.5", "3600001"])
    def test_a_malformed_or_out_of_range_value_refuses_to_start_naming_the_variable(self, name, bad):
        with pytest.raises(ConfigurationError, match=name):
            request_timeouts_from_environment({name: bad})


class TestTheLimitsAreSetPerTransaction:
    def test_an_auth_mode_transaction_runs_with_the_configured_limits(self, env, monkeypatch):
        dao = _dao(
            env, "auth", monkeypatch,
            CLINICAL_STATEMENT_TIMEOUT_MS=1500, CLINICAL_LOCK_TIMEOUT_MS=700, CLINICAL_IDLE_IN_TRANSACTION_TIMEOUT_MS=9000,
        )  # fmt: skip
        assert dao.show("statement_timeout") == "1500ms"
        assert dao.show("lock_timeout") == "700ms"
        assert dao.show("idle_in_transaction_session_timeout") == "9s"

    def test_they_are_transaction_local_and_do_not_leak_into_the_next_use_of_the_connection(self, env, monkeypatch):
        dao = _dao(env, "auth", monkeypatch, CLINICAL_STATEMENT_TIMEOUT_MS=1500)
        assert dao.show("statement_timeout") == "1500ms"
        assert env.scalar("SHOW statement_timeout") == "0"  # the connection itself is unchanged once the transaction ended

    def test_the_default_applies_when_nothing_is_configured(self, env, monkeypatch):
        for name in ("CLINICAL_STATEMENT_TIMEOUT_MS", "CLINICAL_LOCK_TIMEOUT_MS", "CLINICAL_IDLE_IN_TRANSACTION_TIMEOUT_MS"):
            monkeypatch.delenv(name, raising=False)
        assert _dao(env, "auth", monkeypatch).show("statement_timeout") == "30s"

    @pytest.mark.parametrize("mode", ["legacy", "worker", "provision"])
    def test_the_long_running_modes_are_not_limited(self, env, monkeypatch, mode):
        dao = _dao(env, mode, monkeypatch, CLINICAL_STATEMENT_TIMEOUT_MS=1500)
        assert dao.show("statement_timeout") == "0"

    def test_a_slow_statement_is_cancelled_at_the_limit_and_the_connection_stays_usable(self, env, monkeypatch):
        dao = _dao(env, "auth", monkeypatch, CLINICAL_STATEMENT_TIMEOUT_MS=300)
        started = time.monotonic()
        with pytest.raises(psycopg.errors.QueryCanceled):
            dao.sleep(5)
        assert time.monotonic() - started < 3  # cancelled near 0.3 s, not after the 5 s the statement wanted
        assert dao.show("statement_timeout") == "300ms"  # rolled back cleanly; the next transaction works

    def test_a_statement_inside_the_limit_is_untouched(self, env, monkeypatch):
        dao = _dao(env, "auth", monkeypatch, CLINICAL_STATEMENT_TIMEOUT_MS=3000)
        dao.sleep(0.1)
