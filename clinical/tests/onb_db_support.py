"""
Shared support for the migration-0024 tests `test_onb_db_*.py` (HOSPITAL ONBOARDING, work package WP1). NOT a test module.

Scratch PostgreSQL only (the same `CLINICAL_TEST_DB_DISPOSABLE=1` gate as every database test here; `verify_data11_support.build_database`
refuses to run without it). It adds to the DATA-11 support module the pieces the operator plane needs:

  * `PLATFORM`                 the sixth role, `clinical_platform`;
  * `new_operator`             SETUP ONLY: a platform operator row written by the superuser (active, with a factor) so a test does not have to
                               walk the bootstrap / activation path every time (that path has its own tests);
  * `new_platform_session`     SETUP ONLY: a live `platform_sessions` row for an operator, returns the raw token (only its hash is stored);
  * `platform_conn`            a REAL LOGIN as `clinical_platform` in a transaction that is bound to an operator through the database's own
                               binder `platform_bind_session` (the way the platform service does it);
  * `run`                      one statement inside a savepoint: ("ok", rows) or ("err", sqlstate, message) and the transaction (and its
                               binding) survives a refused statement, so a test can assert several refusals in ONE bound transaction;
  * `tokens`                   the raw token / SHA-256 pair every invitation needs.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import secrets
import uuid
from typing import Any, Iterator, Optional

from clinical.tests.verify_data11_support import PLATFORM, login_as, psycopg  # noqa: F401  (PLATFORM is re-exported to the test modules)

FAR_FUTURE = "2099-01-01T00:00:00+00"


def sha(raw: bytes) -> bytes:
    return hashlib.sha256(raw).digest()


def tokens() -> tuple[bytes, bytes]:
    """(raw token, its SHA-256): the raw value is what a person is handed once, only the hash is ever sent to the database."""
    raw = secrets.token_bytes(32)
    return raw, sha(raw)


def hours(n: float) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=n)


def new_operator(
    conn,
    email: Optional[str] = None,
    role: str = "support_admin",
    status: str = "active",
    *,
    bootstrap: bool = False,
    created_by: Optional[uuid.UUID] = None,
    approved_by: Optional[uuid.UUID] = None,
) -> uuid.UUID:
    """SETUP ONLY (superuser): an operator row. `active` gets a (fake) password hash and an enrolled factor, as a real activation would leave it."""
    operator = uuid.uuid4()
    if not bootstrap and created_by is None:
        created_by = operator  # SETUP ONLY: an operator row needs a creator unless it is bootstrap-origin; the row is its own creator
    email = email or f"op-{operator.hex[:10]}@platform.test"
    active = status == "active"
    conn.execute(
        "INSERT INTO platform_operators (operator_id, email, display_name, role, status, password_hash, password_changed_at, totp_secret, "
        "  totp_enrolled_at, bootstrap_origin, created_by, approved_by, approved_at, disabled_at, disabled_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            operator,
            email,
            "Operator " + operator.hex[:6],
            role,
            status,
            "$2b$04$" + "x" * 53 if active or status == "disabled" else None,
            dt.datetime.now(dt.timezone.utc) if active or status == "disabled" else None,
            "encrypted-secret" if active else None,
            dt.datetime.now(dt.timezone.utc) if active else None,
            bootstrap,
            None if bootstrap else created_by,
            approved_by,
            dt.datetime.now(dt.timezone.utc) if approved_by else None,
            dt.datetime.now(dt.timezone.utc) if status == "disabled" else None,
            operator if status == "disabled" else None,
        ),
    )
    return operator


def new_platform_session(conn, operator: uuid.UUID, lifetime: str = "1 hour", idle: int = 15) -> bytes:
    """SETUP ONLY: a live platform session; returns the RAW token (the database holds only its hash)."""
    raw = secrets.token_bytes(32)
    conn.execute(
        "INSERT INTO platform_sessions (operator_id, token_hash, created_at, expires_at, last_activity_at, idle_timeout_minutes) "
        "VALUES (%s, %s, now(), now() + %s::interval, now(), %s)",
        (operator, sha(raw), lifetime, idle),
    )
    return raw


@contextlib.contextmanager
def platform_conn(token: Optional[bytes] = None) -> Iterator[Any]:
    """A real `clinical_platform` login in one transaction; with `token` the transaction is bound through `platform_bind_session` first. Rolled
    back and closed on exit unless the test committed."""
    connection = login_as(PLATFORM)
    try:
        if token is not None:
            connection.execute("SELECT * FROM public.platform_bind_session(%s)", (sha(token),)).fetchall()
        yield connection
    finally:
        with contextlib.suppress(Exception):
            connection.rollback()
        connection.close()


def run(connection, sql: str, params: Any = None):
    """One statement in a SAVEPOINT. ("ok", rows-or-None) or ("err", sqlstate, message); a refusal leaves the outer transaction (and so the binding)
    usable."""
    ps = psycopg()
    try:
        with connection.transaction():
            cursor = connection.execute(sql, params)
            rows = cursor.fetchall() if cursor.description else None
            return ("ok", rows)
    except ps.Error as exc:
        return ("err", exc.sqlstate, str(exc).splitlines()[0])


def audit_rows(conn, action: Optional[str] = None, org: Optional[uuid.UUID] = None, since: Optional[int] = None):
    """SETUP/READ (superuser): audit rows, newest last."""
    sql = "SELECT log_id, org_id, user_id, actor_role, action, resource_type, resource_id, outcome, details FROM audit_log WHERE true"
    params: list[Any] = []
    if action:
        sql += " AND action = %s"
        params.append(action)
    if org:
        sql += " AND org_id = %s"
        params.append(org)
    if since:
        sql += " AND log_id > %s"
        params.append(since)
    return conn.execute(sql + " ORDER BY log_id", params).fetchall()


def last_log_id(conn) -> int:
    return conn.execute("SELECT coalesce(max(log_id), 0) FROM audit_log").fetchone()[0]


def digest(conn, tables) -> dict[str, str]:
    """(SETUP/READ, superuser) content hash and row count of every table, for before/after comparison; works for tables with no `org_id` too."""
    out = {}
    for table in tables:
        out[table] = repr(
            conn.execute(
                f"SELECT count(*), md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM {table} x"
            ).fetchone()  # noqa: S608
        )
    return out


class Ops:
    """Two operator_admins, a plain operator and a live raw session token for each (SETUP ONLY)."""

    a1: uuid.UUID
    a2: uuid.UUID
    op: uuid.UUID
    t1: bytes
    t2: bytes
    tp: bytes


def make_ops(conn) -> Ops:
    ops = Ops()
    ops.a1 = new_operator(conn, role="support_admin", bootstrap=True)
    ops.a2 = new_operator(conn, role="support_admin", bootstrap=True)
    ops.op = new_operator(conn, role="support_agent", created_by=ops.a1, approved_by=ops.a2)
    ops.t1, ops.t2, ops.tp = (new_platform_session(conn, o) for o in (ops.a1, ops.a2, ops.op))
    return ops


@contextlib.contextmanager
def web_conn(token: bytes) -> Iterator[Any]:
    """A real `clinical_web` login in one transaction, bound through `bind_tenant_by_hash` to the live staff session whose raw token is `token`."""
    from clinical.tests.verify_data11_support import WEB, token_hash

    connection = login_as(WEB)
    try:
        connection.execute("SELECT * FROM public.bind_tenant_by_hash(%s)", (token_hash(token),)).fetchall()
        yield connection
    finally:
        with contextlib.suppress(Exception):
            connection.rollback()
        connection.close()


def fresh_org(conn, name: Optional[str] = None, *, admin: bool = True):
    """SETUP ONLY: a legacy organisation, optionally with an Administrator user and a live session. Returns (org_id, admin_user_id, raw_token)."""
    from clinical.data_access import BcryptHasher, DataAccess
    from clinical.tests.verify_data11_support import PASSWORD, insert_session

    dao = DataAccess(conn, password_hasher=BcryptHasher(rounds=4))
    org = dao.create_organisation(name or f"Org {uuid.uuid4().hex[:8]}")
    if not admin:
        return org, None, None
    user = dao.create_user(org, f"admin-{uuid.uuid4().hex[:8]}@org.test", PASSWORD)
    conn.execute(
        "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) VALUES (%s, %s, 'Administrator', %s, now())",
        (user, org, user),
    )
    return org, user, insert_session(conn, user, org)
