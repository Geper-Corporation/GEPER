# ruff: noqa: F811  (pytest fixtures are imported by name and re-used as parameters)
"""
clinical/tests/test_rem_api_error_handling.py
─────────────────────────────────────────────
ONE SHAPE FOR AN UNEXPECTED FAILURE, AND NOTHING LEAKS. Before: a raced retraction that hit a unique violation no route
mapped answered `500 text/plain "Internal Server Error"` while every refusal the service chooses is JSON
`{"detail": ...}`. Now every unhandled error is `500 application/json {"detail": "Internal Server Error"}`, the exception
still propagates to the server log, and `@auditable` still records its `error` row with no exception text.
"""

from __future__ import annotations

import threading

import pytest

from clinical.data_access import DataAccess
from clinical.tests.test_w156_retraction_reachability import (  # noqa: F401  (fixtures and helpers)
    DSN,
    _retract_over_http,
    _staff_cookie,
    clinical_dsn,
    conn,
    dao,
    reader,
    reset_the_login_throttle,
    vcf,
    world,
)

LEAKS = (
    "report_retractions",
    "unique",
    "constraint",
    "violat",
    "psycopg",
    "Traceback",
    "INSERT",
    "password",
    "10.0.0.9",
)


def _quiet_client():
    from fastapi.testclient import TestClient

    from clinical.app import app

    return TestClient(app, raise_server_exceptions=False)


def _assert_the_one_shape(response):
    assert response.status_code == 500, response.text
    assert response.headers["content-type"].startswith("application/json"), response.headers
    assert response.json() == {"detail": "Internal Server Error"}, response.text
    lowered = response.text.lower()
    assert not [word for word in LEAKS if word.lower() in lowered], response.text


def _assert_the_conflict_shape(response):
    """BE-021: a unique index no route maps is a CONFLICT (409, one fixed body), not a server fault, and still leaks nothing."""
    assert response.status_code == 409, response.text
    assert response.headers["content-type"].startswith("application/json"), response.headers
    assert response.json() == {"detail": "conflict"}, response.text
    lowered = response.text.lower()
    assert not [word for word in (*LEAKS, "rem_unmapped") if word.lower() in lowered], response.text


def test_an_unexpected_database_failure_is_the_json_500_and_leaks_nothing(clinical_dsn, world, monkeypatch):
    import psycopg

    a = world["a"]
    client = _quiet_client()
    cookie = _staff_cookie(client, a["org_id"], a["approver_email"])

    def explode(self, *args, **kwargs):
        raise psycopg.OperationalError(
            'connection to server at "db.internal" (10.0.0.9) failed: password authentication failed'
        )

    monkeypatch.setattr(DataAccess, "retract_report", explode)
    _assert_the_one_shape(_retract_over_http(client, cookie, a["released_report"]))


def test_a_raced_retraction_that_hits_an_UNMAPPED_unique_index_is_the_json_409_with_one_row_and_an_error_audit_row(
    clinical_dsn, world, monkeypatch, conn
):
    import psycopg
    import uuid

    a = world["a"]
    report = a["released_report"]
    with psycopg.connect(DSN, autocommit=True) as c:
        # a uniqueness constraint whose name the DAO does NOT map (the mapped names belong to the held migration)
        c.execute(
            "DROP INDEX IF EXISTS report_retractions_one_per_report"
        )  # absent today; present once the held migration lands
        c.execute("CREATE UNIQUE INDEX rem_unmapped_one_retraction ON report_retractions (org_id, report_id)")
    client = _quiet_client()
    cookie = _staff_cookie(client, a["org_id"], a["approver_email"])
    original = DataAccess._execute
    fired = {"n": 0}

    def racing(self, sql, params=()):
        if sql.startswith("INSERT INTO report_retractions") and not fired["n"]:
            fired["n"] += 1
            with psycopg.connect(DSN, autocommit=False) as other:  # the concurrent winner, committed first
                winner = list(params)
                winner[1] = uuid.uuid4()
                other.execute(sql, tuple(winner))
                other.commit()
        return original(self, sql, params)

    monkeypatch.setattr(DataAccess, "_execute", racing)
    response = _retract_over_http(client, cookie, report)
    monkeypatch.setattr(DataAccess, "_execute", original)
    # BE-021: this used to be the 500. The same race, the same single row and the same error audit row; only the answer changed, to the conflict it is.
    _assert_the_conflict_shape(response)
    assert fired["n"] == 1
    with psycopg.connect(DSN) as c:
        assert c.execute("SELECT count(*) FROM report_retractions WHERE report_id = %s", (report,)).fetchone()[0] == 1
        action, outcome, details = c.execute(
            "SELECT action, outcome, details::text FROM audit_log WHERE action = 'report_retracted' ORDER BY \"timestamp\" DESC LIMIT 1"
        ).fetchone()
    assert outcome == "error", (action, outcome)
    assert not [w for w in ("unique", "violat", "constraint", "rem_unmapped") if w in details.lower()], details


def test_the_exception_still_propagates_so_the_server_log_keeps_the_traceback(clinical_dsn, world, monkeypatch):
    from fastapi.testclient import TestClient

    from clinical.app import app

    a = world["a"]
    client = TestClient(app)  # raise_server_exceptions=True: what a real server does is re-raise to its logger
    cookie = _staff_cookie(client, a["org_id"], a["approver_email"])
    monkeypatch.setattr(
        DataAccess, "retract_report", lambda self, *args, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    with pytest.raises(RuntimeError, match="boom"):
        _retract_over_http(client, cookie, a["released_report"])


def test_the_normal_paths_keep_their_own_shapes(clinical_dsn, world):
    a = world["a"]
    client = _quiet_client()
    cookie = _staff_cookie(client, a["org_id"], a["approver_email"])
    created = _retract_over_http(client, cookie, a["released_report"])
    assert created.status_code == 201 and "retraction_id" in created.json()
    conflict = _retract_over_http(client, cookie, a["released_report"])
    assert conflict.status_code == 400 and "already retracted" in conflict.json()["detail"]
    assert client.get("/no/such/route").status_code == 404
    bad = client.post(
        f"/admin/reports/{a['released_report']}/retraction", json={"nope": 1}, cookies={"clinical_session": cookie}
    )
    assert bad.status_code == 422 and isinstance(bad.json()["detail"], list)
    assert client.get("/healthz").json() == {"status": "alive"}


def test_concurrent_requests_never_produce_a_non_json_body(clinical_dsn, world):
    a = world["a"]
    cookie = _staff_cookie(_quiet_client(), a["org_id"], a["approver_email"])
    results: list = []
    barrier = threading.Barrier(6)

    def go():
        client = _quiet_client()
        barrier.wait(30)
        results.append(_retract_over_http(client, cookie, a["approved_report"]))

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert len(results) == 6
    for r in results:
        assert r.headers["content-type"].startswith("application/json"), (r.status_code, r.text)
        assert r.status_code in (201, 400), (r.status_code, r.text)
