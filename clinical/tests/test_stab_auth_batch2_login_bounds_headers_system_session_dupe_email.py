"""
Stabilisation sprint, authentication batch 2: AUTH-06 and AUTH-10.
(AUTH-11 and AUTH-13 were built and then REVERTED: each contradicts a recorded structural ruling -- "the clinical app adds no
middleware" (w132 guard) and "session validation reads only `sessions`, which the human refused" (w133/w133d guards). They are
register decisions, not defects to be fixed around.)

AUTH-06  a 5 MB `email` on the unauthenticated login was written whole into the append-only audit log.
AUTH-10  a second patient credential with an existing e-mail was a 500 whose log line carried the address.
"""

import datetime as dt
import uuid

from clinical.tests.test_w162_registration_and_consent import (  # noqa: F401  (fixtures)
    PASSWORD,
    STAFF_COOKIE,
    _staff_cookie,
    client,
    clinical_dsn,
    conn,
    dao,
    reader,
    reset_the_login_throttle,
    world,
)


def _count(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        value = cur.fetchone()[0]
    conn.commit()
    return value


# ── AUTH-06 ──────────────────────────────────────────────────────────────────


def test_an_oversize_login_email_is_refused_and_writes_nothing_to_the_audit_log(client, world, conn):
    a = world["a"]
    before = _count(conn, "SELECT count(*) FROM audit_log")
    for path in ("/auth/login", "/portal/login"):
        # An email far over the field bound but under the request ceiling is refused by the FIELD validator (422)...
        response = client.post(path, json={"email": "x" * 1_000_000, "org_id": str(a["org_id"]), "password": "p"})
        assert response.status_code == 422, (path, response.status_code)
        # ...and one over the request ceiling (BE-006, default 4 MiB) is refused earlier still, as 413, before any parsing. Either way: refused, nothing audited.
        response = client.post(path, json={"email": "x" * 5_000_000, "org_id": str(a["org_id"]), "password": "p"})
        assert response.status_code == 413, (path, response.status_code)
    assert _count(conn, "SELECT count(*) FROM audit_log") == before
    assert _count(conn, "SELECT coalesce(max(length(details::text)), 0) FROM audit_log") < 10_000


def test_an_ordinary_failed_login_is_still_audited(client, world, conn):
    a = world["a"]
    before = _count(conn, "SELECT count(*) FROM audit_log WHERE action = 'login_failed'")
    response = client.post(
        "/auth/login", json={"email": "nobody@a.example", "org_id": str(a["org_id"]), "password": "wrong"}
    )
    assert response.status_code == 401
    assert _count(conn, "SELECT count(*) FROM audit_log WHERE action = 'login_failed'") == before + 1


# ── AUTH-10 ──────────────────────────────────────────────────────────────────


def test_a_duplicate_patient_login_email_is_a_409_that_does_not_repeat_the_address(client, world, dao, conn, caplog):
    a = world["a"]
    second_patient = dao.create_patient(a["orderer"], "Second Patient", dt.date(1991, 2, 3), "F")
    conn.commit()
    cookie = _staff_cookie(client, a["org_id"], a["admin_email"])
    shared = f"shared-{uuid.uuid4().hex[:8]}@example.org"
    first = client.post(
        f"/admin/patients/{a['patient']}/logins",
        json={"email": shared, "password": PASSWORD},
        cookies={STAFF_COOKIE: cookie},
    )
    assert first.status_code in (200, 201), first.text
    second = client.post(
        f"/admin/patients/{second_patient}/logins",
        json={"email": shared, "password": PASSWORD},
        cookies={STAFF_COOKIE: cookie},
    )
    assert second.status_code == 409, second.text
    assert shared not in second.text
    assert shared not in caplog.text
    assert (
        _count(conn, "SELECT count(*) FROM patient_logins WHERE org_id = %s AND email = %s", (a["org_id"], shared)) == 1
    )


# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811
