# ruff: noqa: F811
"""BE-019: `Idempotency-Key` on the breach-ledger writes a client may retry.

Pinned here:
  * the same key and the same request return the FIRST result and do the work once (one incident, one evidence row, one report);
  * the same key with a different request is refused (422), and a key is scoped to its user, its organisation and its route;
  * concurrent requests under one key do the work exactly once;
  * a refused request releases the key so a corrected retry runs; only successful results are remembered;
  * a malformed key is a 400; no key means no change; the key itself is never stored; an unfinished claim is taken over only when stale;
  * the rows are tenant-isolated and expire after the time to live.
"""

import datetime as dt
import hashlib
import threading

import pytest

from clinical import idempotency
from clinical.tests.test_india_breach_workflow import (  # noqa: F401  (fixtures and helpers)
    SHA,
    STAFF_COOKIE,
    _now,
    _staff_login,
    approver,
    client,
    clinical_dsn,
    conn,
    dao,
    legal,
    reset_the_login_throttle,
    world,
)

HOUR = dt.timedelta(hours=1)
KEY = "retry-key-0001"


def _declare_body(dao, **over):
    body = {"title": "Synthetic", "summary": "s", "incident_type": "Unauthorised access", "aware_at": (_now(dao) - 2 * HOUR).isoformat()}
    body.update(over)
    return body


@pytest.fixture()
def cookie(client, world, legal):
    return _staff_login(client, world["a"]["org_id"], "privacy@a.example")


def _post(client, cookie, path, body, key=KEY):
    headers = {"Idempotency-Key": key} if key is not None else {}
    return client.post(path, cookies={STAFF_COOKIE: cookie}, json=body, headers=headers)


def _count(conn, table, org_id):
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM {table} WHERE org_id = %s", (org_id,))
        return cur.fetchone()[0]


class TestRepeatedRequests:
    def test_the_same_key_and_request_return_the_first_result_and_create_one_incident(self, client, dao, conn, world, cookie):
        body = _declare_body(dao)
        first = _post(client, cookie, "/review/breach-incidents", body)
        second = _post(client, cookie, "/review/breach-incidents", body)
        assert first.status_code == 201 and second.status_code == 201
        assert second.json() == first.json() and second.headers["Idempotent-Replay"] == "true"
        assert "Idempotent-Replay" not in first.headers
        assert _count(conn, "breach_incidents", world["a"]["org_id"]) == 1

    def test_without_a_key_every_request_is_new(self, client, dao, conn, world, cookie):
        body = _declare_body(dao)
        assert _post(client, cookie, "/review/breach-incidents", body, key=None).status_code == 201
        assert _post(client, cookie, "/review/breach-incidents", body, key=None).status_code == 201
        assert _count(conn, "breach_incidents", world["a"]["org_id"]) == 2

    def test_evidence_and_report_preparation_are_covered_too(self, client, dao, conn, world, cookie):
        iid = _post(client, cookie, "/review/breach-incidents", _declare_body(dao)).json()["incident_id"]
        ev = {"description": "log", "sha256": SHA, "location_ref": "vault://x"}
        a = _post(client, cookie, f"/review/breach-incidents/{iid}/evidence", ev, key="evidence-key-1")
        b = _post(client, cookie, f"/review/breach-incidents/{iid}/evidence", ev, key="evidence-key-1")
        assert a.status_code == b.status_code == 201 and a.json() == b.json()
        assert _count(conn, "breach_evidence", world["a"]["org_id"]) == 1
        rep = {"regime": "cert_in", "content": {"incident_type": "t", "description": "d", "contact": "c@a.example"}}
        r1 = _post(client, cookie, f"/review/breach-incidents/{iid}/reports", rep, key="report-key-01")
        r2 = _post(client, cookie, f"/review/breach-incidents/{iid}/reports", rep, key="report-key-01")
        assert r1.status_code == r2.status_code == 201 and r1.json() == r2.json()
        assert _count(conn, "breach_reports", world["a"]["org_id"]) == 1


class TestTheKeyIsScoped:
    def test_the_same_key_with_a_different_request_is_refused_and_does_nothing(self, client, dao, conn, world, cookie):
        assert _post(client, cookie, "/review/breach-incidents", _declare_body(dao)).status_code == 201
        other = _post(client, cookie, "/review/breach-incidents", _declare_body(dao, title="A different incident"))
        assert other.status_code == 422 and other.json() == {"detail": "idempotency_key_reused"}
        assert _count(conn, "breach_incidents", world["a"]["org_id"]) == 1

    def test_the_same_key_on_another_route_is_independent(self, client, dao, conn, world, cookie):
        a = _post(client, cookie, "/review/breach-incidents", _declare_body(dao), key="shared-key-01")
        iid = a.json()["incident_id"]
        ev = _post(client, cookie, f"/review/breach-incidents/{iid}/evidence", {"description": "d", "sha256": SHA, "location_ref": "v"}, key="shared-key-01")
        assert ev.status_code == 201 and "Idempotent-Replay" not in ev.headers

    def test_another_user_with_the_same_key_gets_their_own_result(self, client, dao, conn, world, legal, approver, cookie):
        other = _staff_login(client, world["a"]["org_id"], "approver@a.example")
        first = _post(client, cookie, "/review/breach-incidents", _declare_body(dao))
        second = _post(client, other, "/review/breach-incidents", _declare_body(dao))
        assert second.status_code == 201 and second.json()["incident_id"] != first.json()["incident_id"]

    def test_another_organisation_cannot_see_or_replay_the_key(self, dao, conn, world, legal):
        route, h = "POST /review/breach-incidents", idempotency.key_hash(KEY)
        assert dao.idempotency_begin(legal, route, h, "a" * 64)["outcome"] == "new"
        assert dao.idempotency_begin(world["b"]["staff"], route, h, "a" * 64)["outcome"] == "new"
        assert dao.idempotency_begin(legal, route, h, "a" * 64)["outcome"] == "in_progress"


class TestFailuresAndEdges:
    def test_a_refused_request_releases_the_key_so_a_corrected_retry_runs(self, client, dao, conn, world, cookie):
        bad = _declare_body(dao, incident_category="made-up")
        assert _post(client, cookie, "/review/breach-incidents", bad).status_code == 400
        assert _count(conn, "idempotency_keys", world["a"]["org_id"]) == 0
        good = _declare_body(dao, incident_category="other")
        again = _post(client, cookie, "/review/breach-incidents", good)
        assert again.status_code == 201 and "Idempotent-Replay" not in again.headers

    @pytest.mark.parametrize("bad", ["short", "has space in it", "x" * 129, "semi;colon-key"])
    def test_a_malformed_key_is_a_400_and_does_nothing(self, client, dao, conn, world, cookie, bad):
        r = _post(client, cookie, "/review/breach-incidents", _declare_body(dao), key=bad)
        assert r.status_code == 400 and r.json() == {"detail": "invalid_idempotency_key"}
        assert _count(conn, "breach_incidents", world["a"]["org_id"]) == 0

    def test_only_a_hash_of_the_key_is_stored(self, client, dao, conn, world, cookie):
        _post(client, cookie, "/review/breach-incidents", _declare_body(dao), key="secret-looking-key-1")
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT key_hash, route, state, status_code FROM idempotency_keys WHERE org_id = %s", (world["a"]["org_id"],))
            row = cur.fetchone()
            cur.execute("SELECT count(*) FROM idempotency_keys WHERE key_hash = 'secret-looking-key-1'")
        assert row[0] == hashlib.sha256(b"secret-looking-key-1").hexdigest() and row[2:] == ("done", 201)

    def test_an_unfinished_claim_blocks_until_it_is_stale_and_is_then_taken_over(self, dao, conn, world, legal, monkeypatch):
        route, h = "POST /review/breach-incidents", idempotency.key_hash(KEY)
        assert dao.idempotency_begin(legal, route, h, "b" * 64)["outcome"] == "new"
        assert dao.idempotency_begin(legal, route, h, "b" * 64)["outcome"] == "in_progress"
        later = _now(dao) + dt.timedelta(seconds=301)
        dao._clock = type("Clock", (), {"now": staticmethod(lambda: later)})()
        assert dao.idempotency_begin(legal, route, h, "b" * 64)["outcome"] == "new"

    def test_a_remembered_key_expires_after_the_time_to_live(self, dao, conn, world, legal, monkeypatch):
        route, h = "POST /review/breach-incidents", idempotency.key_hash(KEY)
        dao.idempotency_begin(legal, route, h, "c" * 64)
        dao.idempotency_finish(legal, route, h, 201, {"ok": True})
        assert dao.idempotency_begin(legal, route, h, "c" * 64) == {"outcome": "replay", "status_code": 201, "response": {"ok": True}}
        later = _now(dao) + dt.timedelta(seconds=86401)
        dao._clock = type("Clock", (), {"now": staticmethod(lambda: later)})()
        assert dao.idempotency_begin(legal, route, h, "c" * 64)["outcome"] == "new"

    @pytest.mark.parametrize("value", ["abc", "0", "9999999999"])
    def test_a_silly_period_setting_is_refused(self, dao, world, legal, monkeypatch, value):
        monkeypatch.setenv("CLINICAL_IDEMPOTENCY_TTL_SECONDS", value)
        with pytest.raises(ValueError):
            dao.idempotency_begin(legal, "POST /x", idempotency.key_hash(KEY), "d" * 64)


class TestConcurrency:
    def test_parallel_requests_under_one_key_do_the_work_once(self, client, dao, conn, world, cookie):
        body = _declare_body(dao)
        results: list = []

        def go():
            results.append(_post(client, cookie, "/review/breach-incidents", body))

        threads = [threading.Thread(target=go) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        codes = sorted(r.status_code for r in results)
        assert set(codes) <= {201, 409} and codes.count(201) >= 1
        assert _count(conn, "breach_incidents", world["a"]["org_id"]) == 1
        ids = {r.json()["incident_id"] for r in results if r.status_code == 201}
        assert len(ids) == 1
        assert all(r.headers.get("Retry-After") == "1" for r in results if r.status_code == 409)


class TestTheMechanismIsNotMiddleware:
    def test_the_application_still_has_no_middleware_and_the_routes_declare_the_header(self):
        from clinical.app import app

        assert app.user_middleware == []
        schema = app.openapi()
        for path in ("/review/breach-incidents", "/review/breach-incidents/{incident_id}/evidence", "/review/breach-incidents/{incident_id}/reports"):
            names = [p["name"] for p in schema["paths"][path]["post"]["parameters"]]
            assert "Idempotency-Key" in names, path
