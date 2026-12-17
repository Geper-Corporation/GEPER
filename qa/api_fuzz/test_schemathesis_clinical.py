# ruff: noqa: F811, F401
"""Audit STEP 4a: Schemathesis over the clinical API's own OpenAPI document, authenticated, against a DISPOSABLE database.

Every operation is fuzzed in Schemathesis' POSITIVE and NEGATIVE modes through the REAL app (in-process ASGI, the suite's own
TestClient settings), with a staff session holding every grantable role, or a patient session for /portal/me/*. Half of the
generated cases have their path parameters replaced by REAL ids planted in the same hospital, so the handlers get past the
"not found" branch.

Checks: not_a_server_error, response_schema_conformance, status_code_conformance, content_type_conformance,
negative_data_rejection. Failures are collected per operation and written to $QA_OUT/schemathesis_failures.json.

The OpenAPI document declares no security scheme (auth is a session cookie), so Schemathesis' auth-aware checks
(ignored_auth) do not apply; cross-tenant authorization is test_authz_matrix.py. The schema has no `links`, so there is no
stateful (link-driven) phase to run. Operations that would end the probing session are excluded and listed in the output.
"""

from __future__ import annotations

import json
import os
import re

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from clinical.tests.onb_http_support import GOOD_PASSWORD, app_env, env, logged_in, make_client  # noqa: F401
from clinical.tests.onb_dao_support import Hospital
from test_authz_matrix import STAFF_ROLES, _plant_chain, _portal_client

schemathesis = pytest.importorskip("schemathesis")
from schemathesis import GenerationMode  # noqa: E402
from schemathesis.checks import (  # noqa: E402
    content_type_conformance,
    negative_data_rejection,
    not_a_server_error,
    response_schema_conformance,
    status_code_conformance,
)

CHECKS = [
    not_a_server_error,
    response_schema_conformance,
    status_code_conformance,
    content_type_conformance,
    negative_data_rejection,
]
EXAMPLES = int(os.environ.get("QA_FUZZ_EXAMPLES", "25"))
SESSION_ENDING = re.compile(
    r"logout|password|/sessions|revoke|deactivat|disable|second-factor|step-up|mfa|/me/account|erasure|/oauth/"
)
OUT = os.environ.get("QA_OUT", "")
FAILURES: dict[str, list[dict]] = {}


def _load_schema():
    from clinical.app import app

    # /openapi.json is not served by the app (docs are disabled), so the document is taken from the app object itself.
    return schemathesis.openapi.from_dict(app.openapi())


SCHEMA = _load_schema()
OPS = {}
for result in SCHEMA.get_all_operations():
    op = result.ok()
    if op is None:
        continue
    OPS[f"{op.method.upper()} {op.path}"] = op
LABELS = sorted(lbl for lbl in OPS if not lbl.split(" ", 1)[1].startswith(("/docs", "/redoc", "/openapi")))
EXCLUDED = [lbl for lbl in LABELS if SESSION_ENDING.search(lbl)]


@pytest.fixture(scope="module")
def fuzz_world(env):
    """Planted data only (module scope). Sessions are made per test, after the suite's autouse fixtures have pinned the
    tenant mode and security switches, through the suite's own make_client/logged_in helpers."""
    h = Hospital(env, "QA Fuzz Hospital")
    user, email, secret, session = h.staff(*STAFF_ROLES[1:])
    ids, patients = _plant_chain(env, h, session, session, h.session)
    state = {
        "org": h.org,
        "email": email,
        "secret": secret,
        "patient_email": patients["alice"]["email"],
        "ids": ids,
        "session_killers": [],
    }
    yield state
    if OUT:
        os.makedirs(OUT, exist_ok=True)
        with open(os.path.join(OUT, "schemathesis_failures.json"), "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "examples_per_operation": EXAMPLES,
                    "operations": len(LABELS),
                    "excluded": EXCLUDED,
                    "session_killers": state["session_killers"],
                    "failures": FAILURES,
                },
                fh,
                indent=1,
                default=str,
            )


SESSION_COOKIES = ("clinical_session", "clinical_patient_session")


def _httpx_kwargs(kw):
    """Schemathesis' transport kwargs, as httpx arguments. Some operations declare the session cookie as a parameter, so a
    GENERATED value for it would displace the real session held by the client; generated session cookies are dropped."""
    out = {k: kw[k] for k in ("method", "url", "headers", "params", "json", "files") if kw.get(k) is not None}
    cookies = {k: v for k, v in (kw.get("cookies") or {}).items() if k not in SESSION_COOKIES}
    if cookies:
        out["cookies"] = cookies
    data = kw.get("data")
    if isinstance(data, (bytes, str)):
        out["content"] = data
    elif data is not None:
        out["data"] = data
    return out


@pytest.mark.parametrize("label", [lbl for lbl in LABELS if lbl not in EXCLUDED])
def test_F1_schemathesis_operation(env, make_client, fuzz_world, label):
    op = OPS[label]
    patient_surface = op.path.startswith("/portal")
    me = "/portal/me" if patient_surface else "/auth/me"
    if patient_surface:
        client = _portal_client(env, make_client, fuzz_world["org"], fuzz_world["patient_email"])
    else:
        client = logged_in(
            env, make_client, fuzz_world["email"], fuzz_world["secret"], fuzz_world["org"], ip="203.0.113.60"
        )
    ids = fuzz_world["ids"]
    found: list[dict] = []

    @settings(
        max_examples=EXAMPLES, deadline=None, derandomize=True, database=None, suppress_health_check=list(HealthCheck)
    )
    @given(data=st.data())
    def run(data):
        mode = data.draw(st.sampled_from([GenerationMode.POSITIVE, GenerationMode.NEGATIVE]), label="mode")
        case = data.draw(op.as_strategy(generation_mode=mode), label="case")
        if case.path_parameters and data.draw(st.booleans(), label="real_ids"):
            for name in list(case.path_parameters):
                if name in ids:
                    case.path_parameters[name] = ids[name]
        kw = _httpx_kwargs(case.as_transport_kwargs(base_url="https://testserver"))
        response = client.request(**kw)
        try:
            case.validate_response(response, checks=CHECKS)
        except Exception as exc:  # noqa: BLE001 -- every check failure is recorded, the run continues
            text = str(exc)
            found.append(
                {
                    "mode": mode.value,
                    "status": response.status_code,
                    "request": f"{kw['method']} {kw['url']}",
                    "body_sent": str(kw.get("json", kw.get("content", "")))[:300],
                    "failure": text[:1200],
                    "response": response.text[:300],
                }
            )

    run()
    if client.get(me).status_code != 200:
        fuzz_world["session_killers"].append(label)
    if found:
        # one entry per distinct (check, status) so the file stays readable
        seen, uniq = set(), []
        for f in found:
            sig = (f["failure"].splitlines()[0] if f["failure"] else "", f["status"])
            if sig not in seen:
                seen.add(sig)
                uniq.append(f)
        FAILURES[label] = uniq
    server_errors = [f for f in found if f["status"] >= 500]
    assert not server_errors, f"{label}: {len(server_errors)} 5xx, first: {server_errors[0]}"
    assert not found, f"{label}: {len(found)} check failures, first: {found[0]['failure'][:600]}"
