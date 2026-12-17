# ruff: noqa: F811, F401
"""Audit STEP 5: browser E2E of the PATIENT portal (Playwright, Chromium) with axe-core on every page.

The portal is a separate repository (patient-geper); its BUILT bundle is mounted read-only at $QA_PORTAL_DIST. The UI must be
served from the same origin as the API (Secure + SameSite=Strict cookie), so one local ASGI server serves the bundle under /app
and the REAL clinical API under /, on 127.0.0.1, against the DISPOSABLE test database, inside the clinical test harness (its
autouse fixtures pin the same switches as the suite; the server thread reads them per request). Every person is synthetic.

The HOSPITAL (staff) portal is NOT exercised: it ships from a private release (deployment/staff-portal/PORTAL_RELEASE) that needs
GEPER_STAFF_PORTAL_TOKEN, which this audit does not have. Patient report view/download needs a RELEASED, sealed report, which
needs the final-artefact store; it is exercised only as far as the empty list and the not-found state.

Artifacts (a screenshot and a Playwright trace for EVERY test, pass or fail, and the axe results) go to $QA_OUT/e2e/.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid

import pytest

from clinical.tests.onb_http_support import GOOD_PASSWORD, app_env, env  # noqa: F401
from clinical.tests.onb_dao_support import Hospital

pw = pytest.importorskip("playwright.sync_api")
DIST = os.environ.get("QA_PORTAL_DIST", "")
OUT = os.path.join(os.environ.get("QA_OUT", "/tmp/qa-out"), "e2e")
REFUSED_PREFIX = "We couldn't sign you in."
PAGES = ["dashboard", "tests", "reports", "timeline", "trends", "profile", "privacy", "settings", "support"]
AXE_RESULTS: dict[str, list] = {}

pytestmark = pytest.mark.skipif(
    not DIST or not os.path.isfile(os.path.join(DIST, "index.html")),
    reason="QA_PORTAL_DIST (the patient portal's built bundle) not provided",
)


def _free_port() -> int:
    if os.environ.get("QA_E2E_PORT"):
        return int(os.environ["QA_E2E_PORT"])
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _site():
    from starlette.applications import Starlette
    from starlette.responses import FileResponse
    from starlette.routing import Mount, Route

    from clinical.app import app as api

    def spa(request):
        rel = request.path_params.get("path", "")
        candidate = os.path.normpath(os.path.join(DIST, rel))
        if rel and candidate.startswith(os.path.normpath(DIST)) and os.path.isfile(candidate):
            return FileResponse(candidate)
        return FileResponse(os.path.join(DIST, "index.html"))  # client-side routes fall back to the shell

    return Starlette(routes=[Route("/app", spa), Route("/app/{path:path}", spa), Mount("/", app=api)])


@pytest.fixture(scope="module")
def server():
    import uvicorn

    port = _free_port()
    config = uvicorn.Config(_site(), host="127.0.0.1", port=port, log_level="warning", proxy_headers=False)
    srv = uvicorn.Server(config)
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.1)
    assert srv.started, "local server did not start"
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(timeout=10)


@pytest.fixture(scope="module")
def people(env):
    """One hospital; two synthetic patients with portal logins (alice, bob); one draft report for alice."""
    from test_authz_matrix import STAFF_ROLES, _plant_chain  # qa/api_fuzz is on sys.path via the run command

    h = Hospital(env, "QA E2E Hospital")
    _, _, _, staff = h.staff(*STAFF_ROLES[1:])
    ids, patients = _plant_chain(env, h, staff, staff, h.session)
    return {"org": str(h.org), "ids": ids, "patients": patients}


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "axe_results.json"), "w", encoding="utf-8") as fh:
        json.dump(AXE_RESULTS, fh, indent=1)


@pytest.fixture
def page(request, browser, server, app_env):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    os.makedirs(OUT, exist_ok=True)
    ctx = browser.new_context(base_url=server)
    ctx.tracing.start(screenshots=True, snapshots=True)
    pg = ctx.new_page()
    pg.console_errors = []
    pg.on("console", lambda m: pg.console_errors.append(m.text) if m.type == "error" else None)
    yield pg
    name = request.node.name.replace("/", "_")[:80]
    try:
        pg.screenshot(path=os.path.join(OUT, f"{name}.png"), full_page=True)
    except Exception:
        pass
    ctx.tracing.stop(path=os.path.join(OUT, f"{name}.trace.zip"))
    ctx.close()


def _axe(pg, label):
    from axe_playwright_python.sync_playwright import Axe

    results = Axe().run(pg)
    violations = results.response.get("violations", [])
    AXE_RESULTS[label] = [
        {"id": v["id"], "impact": v.get("impact"), "help": v.get("help"), "nodes": len(v.get("nodes", []))}
        for v in violations
    ]
    return [v for v in violations if v.get("impact") in ("serious", "critical")]


def _settle(pg):
    """`networkidle` never arrives on the dashboard (it keeps a request open), so: DOM loaded, then a short settle."""
    pg.wait_for_load_state("load")
    pg.wait_for_timeout(1500)


def _login(pg, email, password=GOOD_PASSWORD):
    pg.goto("/app/portal/login")
    pg.fill("#email", email)
    pg.fill("#password", password)
    pg.click("button[type=submit]")


def _login_ok(pg, email):
    """Sign in and PROVE it: the URL has left the login page and /portal/me answers 200 (a glob like **/app/portal/**
    also matches the login page itself, which made an earlier draft of these tests pass without a session)."""
    _login(pg, email)
    pg.wait_for_url(lambda url: "/portal/login" not in url, timeout=15000)
    status = pg.evaluate("async () => (await fetch('/portal/me', {credentials: 'same-origin'})).status")
    assert status == 200, f"no live patient session after sign-in: /portal/me -> {status}"


def test_E1_login_page_renders_and_is_accessible(page):
    page.goto("/app/portal/login")
    page.wait_for_selector("#email")
    bad = _axe(page, "login")
    assert not bad, [(v["id"], v["help"]) for v in bad]


def test_E2_wrong_password_and_unknown_email_get_the_same_generic_refusal(page, people):
    _login(page, people["patients"]["alice"]["email"], "Wrong-Password-123!")
    a = page.wait_for_selector("[role=alert], .error, .form-error", timeout=10000).inner_text()
    _login(page, f"nobody.{uuid.uuid4().hex[:6]}@portal.example", "Wrong-Password-123!")
    b = page.wait_for_selector("[role=alert], .error, .form-error", timeout=10000).inner_text()
    assert REFUSED_PREFIX in a and a == b, (a, b)
    assert "/portal/login" in page.url


def test_E3_login_every_page_renders_accessibly_and_logout_ends_the_session(page, people):
    _login_ok(page, people["patients"]["alice"]["email"])
    _settle(page)
    problems = {}
    for name in PAGES:
        page.goto(f"/app/portal/{name}")
        _settle(page)
        assert "/portal/login" not in page.url, f"{name}: bounced to login"
        bad = _axe(page, name)
        if bad:
            problems[name] = [(v["id"], v["help"], len(v["nodes"])) for v in bad]
    # the URL bar never carries a patient identifier or the session
    assert people["ids"]["patient_id"] not in page.url
    me = page.evaluate("async () => (await fetch('/portal/me', {credentials: 'same-origin'})).status")
    assert me == 200
    logout = page.get_by_role("button", name="Sign out").or_(page.get_by_role("link", name="Sign out"))
    if logout.count():
        logout.first.click()
    else:  # fall back to the API route the UI calls
        page.evaluate("async () => fetch('/portal/logout', {method: 'POST', credentials: 'same-origin'})")
    page.wait_for_timeout(500)
    after = page.evaluate("async () => (await fetch('/portal/me', {credentials: 'same-origin'})).status")
    assert after == 401, f"session still valid after sign-out: {after}"
    page.goto("/app/portal/dashboard")
    page.wait_for_url("**/portal/login**", timeout=10000)
    assert not problems, problems


def test_E4_protected_pages_redirect_to_login_without_a_session(page):
    for name in ("dashboard", "reports", "tests", "profile"):
        page.goto(f"/app/portal/{name}")
        page.wait_for_url("**/portal/login**", timeout=10000)


def test_E5_a_patient_cannot_open_another_patients_report_or_the_staff_api(page, people):
    _login_ok(page, people["patients"]["bob"]["email"])
    rid = people["ids"]["report_id"]
    statuses = page.evaluate(
        """async (rid) => {
            const out = {};
            for (const p of [`/portal/me/reports/${rid}`, `/portal/me/reports/${rid}/document`, `/portal/me/reports/${rid}/summary`,
                             '/auth/me', '/clinic/patients']) {
                out[p] = (await fetch(p, {credentials: 'same-origin'})).status;
            }
            return out;
        }""",
        rid,
    )
    assert all(s in (401, 403, 404) for s in statuses.values()), statuses
    # the session is still Bob's own after those refusals (a refusal that also logs the patient out would hide a leak test)
    assert page.evaluate("async () => (await fetch('/portal/me', {credentials: 'same-origin'})).status") == 200
    page.goto(f"/app/portal/reports/{rid}")
    _settle(page)
    text = page.inner_text("body")
    assert people["patients"]["alice"]["email"] not in text and "Alice" not in text


def test_E6_api_failure_shows_an_error_state_not_a_blank_page(page, people):
    _login_ok(page, people["patients"]["alice"]["email"])
    page.route(
        "**/portal/me/reports*",
        lambda route: route.fulfill(status=503, body='{"detail":"unavailable"}', content_type="application/json"),
    )
    page.goto("/app/portal/reports")
    _settle(page)
    assert "/portal/login" not in page.url, "bounced to login instead of showing the error state"
    body = page.inner_text("body").strip()
    assert body, "blank page when the reports API fails"
    assert "Traceback" not in body and "undefined" not in body.lower()
    page.screenshot(path=os.path.join(OUT, "E6_reports_api_503.png"), full_page=True)


@pytest.mark.skipif(
    not os.environ.get("QA_ZAP_HOLD_SECONDS"), reason="only when an OWASP ZAP baseline scan is attached"
)
def test_E9_hold_the_server_up_for_a_zap_baseline_scan(server, app_env):
    """Keeps the same local site (bundle + real API + disposable DB) up while ZAP, sharing this container's network
    namespace, runs its passive baseline scan against it. Writes $QA_OUT/e2e/zap_ready when the server is listening and
    returns early once $QA_OUT/e2e/zap_done appears."""
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "zap_ready"), "w") as fh:
        fh.write(server)
    deadline = time.time() + int(os.environ["QA_ZAP_HOLD_SECONDS"])
    while time.time() < deadline and not os.path.exists(os.path.join(OUT, "zap_done")):
        time.sleep(2)
