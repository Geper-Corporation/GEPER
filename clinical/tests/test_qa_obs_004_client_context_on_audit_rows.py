"""
QA-OBS-004 regression: a data-change audit row records WHERE the request came from (client address) and WHICH software made it (User-Agent).

Before: `patient_created` had `ip_address = NULL`; only login rows had the address, and nothing recorded the client software.
Pinned here: the value is the trusted-proxy-aware address (a caller cannot choose it with a header), it is bounded and sanitised text, a
non-address peer is NULL and never a 500, nothing else of the request reaches the row, and the tamper-evidence digest covers the new column
in a way that leaves every old row's digest unchanged (`geper-audit-row/1` stays byte-identical; a row with a user_agent hashes as /2), with
the independent Python verifier and the SQL canonical function agreeing.
"""

from __future__ import annotations

import datetime as dt

import psycopg
import pytest

from clinical import audit_anchor as anchor
from clinical import request_context
from clinical.auth_endpoints import _TRUSTED_PROXIES_ENV
from clinical.tests import test_w162_registration_and_consent as _w162

clinical_dsn = _w162.clinical_dsn
conn = _w162.conn
dao = _w162.dao
world = _w162.world
reset_the_login_throttle = _w162.reset_the_login_throttle
reader = _w162.reader


def _client(peer: str):
    from fastapi.testclient import TestClient

    from clinical.app import app

    return TestClient(app, client=(peer, 50000))


def _register(client, world, name, ua=None):
    cookie = _w162._staff_cookie(client, world["a"]["org_id"], world["a"]["orderer_email"])
    headers = {} if ua is None else {"User-Agent": ua}
    response = client.post(
        "/clinic/patients",
        json={"name": name, "dob": "1985-06-15", "sex": "F"},
        cookies={_w162.STAFF_COOKIE: cookie},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


def _audit_row(clinical_dsn, action, newest=True):
    with psycopg.connect(clinical_dsn, connect_timeout=10) as c, c.cursor() as cur:
        cur.execute(
            "SELECT host(ip_address), user_agent, details::text, resource_type FROM audit_log WHERE action = %s ORDER BY log_id DESC LIMIT 1",
            (action,),
        )
        return cur.fetchone()


class TestSanitiser:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("Mozilla/5.0 (X11; Linux x86_64) Firefox/120.0", "Mozilla/5.0 (X11; Linux x86_64) Firefox/120.0"),
            ("evil\r\nX-Injected: 1\x00\x1b[31m", "evil X-Injected: 1 [31m"),
            ("  spaced \t out  ", "spaced out"),
            ("", None),
            ("\x00\x01\x02", None),
            (None, None),
            (b"bytes", None),
        ],
    )
    def test_user_agent_is_clean_bounded_text(self, raw, expected):
        assert request_context.sanitize_user_agent(raw) == expected

    def test_user_agent_is_cut_to_the_column_bound(self):
        out = request_context.sanitize_user_agent("A" * 5000)
        assert out == "A" * request_context.USER_AGENT_MAX_CHARS

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("203.0.113.9", "203.0.113.9"),
            ("2001:db8::1", "2001:db8::1"),
            ("testclient", None),
            ("", None),
            (None, None),
            ("999.1.1.1", None),
        ],
    )
    def test_only_an_ip_address_is_kept(self, raw, expected):
        assert request_context.valid_ip(raw) == expected


class TestTheRowsOverHttp:
    def test_a_data_change_row_records_the_peer_address_and_the_client(self, world, clinical_dsn):
        _register(_client("198.51.100.7"), world, "Obs Four A", ua="GEPER-Test-Browser/1.0")
        ip, ua, details, _ = _audit_row(clinical_dsn, "patient_created")
        assert ip == "198.51.100.7"
        assert ua == "GEPER-Test-Browser/1.0"
        assert "198.51.100.7" not in details and "GEPER-Test-Browser" not in details, (
            "the client context must not leak into `details`"
        )

    def test_a_forwarded_header_from_an_untrusted_peer_is_ignored(self, world, clinical_dsn, monkeypatch):
        monkeypatch.delenv(_TRUSTED_PROXIES_ENV, raising=False)
        c = _client("198.51.100.7")
        cookie = _w162._staff_cookie(c, world["a"]["org_id"], world["a"]["orderer_email"])
        response = c.post(
            "/clinic/patients",
            json={"name": "Obs Four B", "dob": "1985-06-15", "sex": "F"},
            cookies={_w162.STAFF_COOKIE: cookie},
            headers={"X-Forwarded-For": "1.2.3.4"},
        )
        assert response.status_code == 201
        assert _audit_row(clinical_dsn, "patient_created")[0] == "198.51.100.7", (
            "a caller must not be able to choose the address it is attributed to"
        )

    def test_a_forwarded_header_from_a_configured_trusted_proxy_is_used(self, world, clinical_dsn, monkeypatch):
        monkeypatch.setenv(_TRUSTED_PROXIES_ENV, "10.0.0.0/8")
        c = _client("10.1.2.3")
        cookie = _w162._staff_cookie(c, world["a"]["org_id"], world["a"]["orderer_email"])
        response = c.post(
            "/clinic/patients",
            json={"name": "Obs Four C", "dob": "1985-06-15", "sex": "F"},
            cookies={_w162.STAFF_COOKIE: cookie},
            headers={"X-Forwarded-For": "203.0.113.50, 10.9.9.9"},
        )
        assert response.status_code == 201
        assert _audit_row(clinical_dsn, "patient_created")[0] == "203.0.113.50"

    def test_a_peer_that_is_not_an_address_is_null_and_never_an_error(self, world, clinical_dsn):
        from fastapi.testclient import TestClient

        from clinical.app import app

        c = TestClient(app)  # peer host "testclient"
        _register(c, world, "Obs Four D", ua="x")
        ip, ua, _, _ = _audit_row(clinical_dsn, "patient_created")
        assert ip is None and ua == "x"

    def test_a_hostile_user_agent_is_stored_bounded_and_clean(self, world, clinical_dsn):
        _register(_client("198.51.100.8"), world, "Obs Four E", ua="curl/8 \x01\x02 " + "Z" * 4000)
        _, ua, _, _ = _audit_row(clinical_dsn, "patient_created")
        assert len(ua) == request_context.USER_AGENT_MAX_CHARS
        assert ua.startswith("curl/8 ") and "\x01" not in ua

    def test_a_request_without_a_user_agent_stores_null(self, world, clinical_dsn):
        c = _client("198.51.100.9")
        cookie = _w162._staff_cookie(c, world["a"]["org_id"], world["a"]["orderer_email"])
        response = c.post(
            "/clinic/patients",
            json={"name": "Obs Four F", "dob": "1985-06-15", "sex": "F"},
            cookies={_w162.STAFF_COOKIE: cookie},
            headers={"User-Agent": ""},
        )
        assert response.status_code == 201
        ip, ua, _, _ = _audit_row(clinical_dsn, "patient_created")
        assert ip == "198.51.100.9" and ua is None

    def test_the_context_does_not_leak_between_requests(self, world, clinical_dsn):
        _register(_client("198.51.100.20"), world, "Obs Four G1", ua="first/1")
        _register(_client("198.51.100.21"), world, "Obs Four G2", ua="second/2")
        ip, ua, _, _ = _audit_row(clinical_dsn, "patient_created")
        assert (ip, ua) == ("198.51.100.21", "second/2")
        assert request_context.current_ip() is None and request_context.current_user_agent() is None


class TestOutsideARequest:
    def test_a_direct_data_layer_call_records_null(self, dao, world, clinical_dsn):
        dao.create_patient(world["a"]["orderer"], "Obs Four Direct", "1985-06-15", "F")
        ip, ua, _, _ = _audit_row(clinical_dsn, "patient_created")
        assert ip is None and ua is None

    def test_an_explicit_address_still_wins(self, dao, world, clinical_dsn, conn):
        token = request_context.set_client("198.51.100.99", "ctx/1")
        try:
            dao._audit("qa_obs_004_probe", world["a"]["org_id"], None, {}, "203.0.113.5")
            dao._audit("qa_obs_004_probe_ctx", world["a"]["org_id"], None, {})
        finally:
            request_context.reset_client(token)
        conn.commit()
        assert _audit_row(clinical_dsn, "qa_obs_004_probe")[0] == "203.0.113.5"
        assert _audit_row(clinical_dsn, "qa_obs_004_probe_ctx")[:2] == ("198.51.100.99", "ctx/1")


class TestTheDigestCoversTheNewColumn:
    TS = dt.datetime(2026, 12, 9, 12, 0, 0, 123456, tzinfo=dt.timezone.utc)

    def test_a_row_without_a_user_agent_still_hashes_as_version_1_byte_for_byte(self):
        v1 = anchor.canonical_row("7", None, None, self.TS, "r", "a", "t", "i", "o", "{}", "10.0.0.1")
        assert v1.split("\n")[0] == "geper-audit-row/1"
        assert v1 == anchor.canonical_row("7", None, None, self.TS, "r", "a", "t", "i", "o", "{}", "10.0.0.1", None)
        assert len(v1.split("\n")) == 12  # tag + the eleven fields, as before 0034

    def test_a_row_with_a_user_agent_hashes_as_version_2_and_differs(self):
        a = anchor.canonical_row("7", None, None, self.TS, "r", "a", "t", "i", "o", "{}", "10.0.0.1", "ua/1")
        b = anchor.canonical_row("7", None, None, self.TS, "r", "a", "t", "i", "o", "{}", "10.0.0.1", "ua/2")
        assert a.startswith("geper-audit-row/2\n") and a != b and a.endswith("\n4:ua/1")
        assert anchor.row_digest(
            ("7", None, None, self.TS, "r", "a", "t", "i", "o", "{}", "10.0.0.1", "ua/1")
        ) != anchor.row_digest(("7", None, None, self.TS, "r", "a", "t", "i", "o", "{}", "10.0.0.1"))

    def test_the_python_verifier_and_the_sql_canonical_function_agree_for_both_row_shapes(self, conn):
        with conn.cursor() as cur:
            for ua in (None, "digest-probe/1", "ünï/çødé"):
                cur.execute(
                    'INSERT INTO audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address, user_agent) '
                    "VALUES (NULL, NULL, %s, 'Orderer', 'qa_obs_004_digest', 'patient', 'x', 'success', '{}'::jsonb, '10.1.1.1', %s) RETURNING log_id",
                    (self.TS, ua),
                )
                log_id = cur.fetchone()[0]
                cur.execute(anchor.SELECT_ROWS_SQL, (log_id - 1, log_id))
                row = cur.fetchone()
                cur.execute(
                    "SELECT encode(sha256(convert_to(public.audit_log_row_canonical(a), 'UTF8')), 'hex') FROM public.audit_log a WHERE log_id = %s",
                    (log_id,),
                )
                assert anchor.row_digest(row) == cur.fetchone()[0], ua
        conn.commit()

    def test_the_column_is_bounded_and_append_only(self, conn):
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute(
                    "INSERT INTO audit_log (\"timestamp\", action, user_agent) VALUES (now(), 'qa_obs_004_too_long', %s)",
                    ("U" * 257,),
                )
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO audit_log (\"timestamp\", action, user_agent) VALUES (now(), 'qa_obs_004_frozen', 'a/1') RETURNING log_id"
            )
            log_id = cur.fetchone()[0]
        conn.commit()
        with conn.cursor() as cur:
            with pytest.raises(psycopg.Error):
                cur.execute("UPDATE audit_log SET user_agent = 'b/2' WHERE log_id = %s", (log_id,))
        conn.rollback()
