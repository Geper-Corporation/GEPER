"""Privacy properties: no secrets, raw query URLs or patient identifiers in logs or errors.

Audit STEP 3, "no patient identifiers or raw URLs in reports, logs or errors".

The NCBI clients put the API key, the contact e-mail and the variant search
term into the query string. When a request fails, requests/urllib3 render the
FULL URL (query string included) into the exception text, and the clients log
that text. These tests drive each client's retry loop with a mocked transport
(no network) and a synthetic sentinel key, and look for the sentinel in

  * everything written to the `geper` logger tree (which does not propagate
    to the root logger, so a handler is attached to it directly), and
  * the text of the exception that escapes to the caller.

The raised exceptions were sanitized in earlier rounds (see "Round 26/27"
comments in the source); the log lines were not. Strict xfails record the
observed leak as QA-F05.
"""

from __future__ import annotations

import io
import logging
import urllib.parse

import pytest
import requests
from hypothesis import given, strategies as st

SENTINEL_KEY = "QAFAKEKEY0000SENTINEL"
SENTINEL_EMAIL = "qa-sentinel@example.invalid"
SENTINEL_TERM = "QA_SENTINEL_TERM_17_43045712"


def _prepared_url(url: str, params: dict | None) -> str:
    return requests.Request("GET", url, params=params or {}).prepare().url or url


def _fake_500(url, params=None, timeout=None, **_kw):
    resp = requests.Response()
    resp.status_code = 500
    resp.reason = "Internal Server Error"
    resp.url = _prepared_url(url, params)
    resp._content = b"oops"
    return resp


def _fake_connection_error(url, params=None, timeout=None, **_kw):
    full = _prepared_url(url, params)
    parsed = urllib.parse.urlsplit(full)
    # Mirrors the text urllib3 actually produces for a dropped connection.
    raise requests.ConnectionError(
        f"HTTPSConnectionPool(host='{parsed.hostname}', port=443): Max retries exceeded with url: "
        f"{parsed.path}?{parsed.query} (Caused by NewConnectionError('Failed to establish a new connection'))"
    )


@pytest.fixture
def geper_log():
    from utils.logger import get_logger

    get_logger("qa.privacy")  # make sure the geper root logger is initialised
    root = logging.getLogger("geper")
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    handler.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        yield buf
    finally:
        root.removeHandler(handler)


@pytest.fixture
def ncbi_config():
    """CONFIG is a frozen dataclass; the clients copy key/e-mail into `params`
    exactly as the test does below, so the sentinels go straight into `params`."""
    from config import CONFIG

    return CONFIG


def _client_cases():
    """(label, module path, factory, call) for each NCBI client retry loop."""

    def clinvar():
        from database import clinvar_client as m

        return m, m.ClinVarClient()

    def dbsnp():
        from database import dbsnp_client as m

        return m, m.DbSNPClient()

    def ps1pm5():
        from pipeline.ps1_pm5 import lookup as m

        return m, m.ClinVarCodonLookup(cache=None)

    return [("ClinVarClient", clinvar), ("DbSNPClient", dbsnp), ("ClinVarCodonLookup", ps1pm5)]


def _run(monkeypatch, factory, transport):
    try:
        module, client = factory()
    except Exception as exc:  # pragma: no cover - import/env problem, not a finding
        pytest.skip(f"client could not be constructed here: {type(exc).__name__}: {exc}")
    monkeypatch.setattr(module.requests, "get", transport)
    monkeypatch.setattr(module.time, "sleep", lambda *_a, **_k: None)
    health = getattr(module, "HEALTH", None)
    if health is not None:
        monkeypatch.setattr(health, "is_offline", lambda *_a, **_k: False)
    from config import CONFIG

    params = {
        "db": "clinvar",
        "term": SENTINEL_TERM,
        "retmode": "json",
        "email": SENTINEL_EMAIL,
        "api_key": SENTINEL_KEY,
    }
    url = CONFIG.api.NCBI_EUTILS_BASE.rstrip("/") + "/esearch.fcgi"
    with pytest.raises(Exception) as excinfo:
        client._request_json(url, params)
    return excinfo.value


TRANSPORTS = [("http500", _fake_500), ("connection_error", _fake_connection_error)]


@pytest.mark.parametrize("label,factory", _client_cases(), ids=[c[0] for c in _client_cases()])
@pytest.mark.parametrize("tname,transport", TRANSPORTS, ids=[t[0] for t in TRANSPORTS])
def test_P1_raised_error_carries_no_key_email_or_query(
    monkeypatch, ncbi_config, geper_log, label, factory, tname, transport
):
    exc = _run(monkeypatch, factory, transport)
    text = f"{exc!s} {exc!r}"
    for secret in (SENTINEL_KEY, SENTINEL_EMAIL, SENTINEL_TERM):
        assert secret not in text, f"{label}/{tname}: raised error contains {secret!r}: {text[:300]}"


@pytest.mark.xfail(strict=True, reason="QA-F05: NCBI api_key/email/search term written to logs via the exception text")
@pytest.mark.parametrize("label,factory", _client_cases(), ids=[c[0] for c in _client_cases()])
@pytest.mark.parametrize("tname,transport", TRANSPORTS, ids=[t[0] for t in TRANSPORTS])
def test_P2_logs_carry_no_api_key_email_or_query(monkeypatch, ncbi_config, geper_log, label, factory, tname, transport):
    _run(monkeypatch, factory, transport)
    logged = geper_log.getvalue()
    assert logged, "expected the retry loop to log something"
    leaked = [s for s in (SENTINEL_KEY, SENTINEL_EMAIL, SENTINEL_TERM) if s in logged]
    assert not leaked, f"{label}/{tname}: log contains {leaked}"


# --- clinical access-log redaction (independent property checks) -----------

_SAFE = st.text(alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd")), min_size=1, max_size=12)


@given(key=_SAFE, value=_SAFE)
def test_P3_clinical_redact_query_never_echoes_values(key, value):
    try:
        from clinical import log_redaction
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"clinical.log_redaction not importable: {exc}")
    secret = "SECRETVAL" + value
    out = log_redaction.redact_query(f"{key}={secret}&mrn={secret}")
    assert secret not in str(out)


@given(path_id=_SAFE, value=_SAFE)
def test_P3_clinical_redact_target_never_echoes_query_values(path_id, value):
    try:
        from clinical import log_redaction
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"clinical.log_redaction not importable: {exc}")
    secret = "SECRETVAL" + value
    out = log_redaction.redact_target(f"/patients/{path_id}/report?token={secret}&email={secret}")
    assert secret not in str(out)
