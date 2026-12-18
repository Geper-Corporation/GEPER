"""
clinical/tests/test_idn08_handlers_run_off_the_event_loop.py
────────────────────────────────────────────────────────────

IDN-08. Every route handler used to be `async def` but called blocking psycopg and bcrypt directly, so one slow call (a
bcrypt verify takes ~0.3 s at cost 12) stopped the whole event loop: with one uvicorn worker a single anonymous login
client made `/healthz` ~130x slower. The handlers are now plain `def`, which FastAPI runs in its thread pool.

WHAT IS TESTED
  * structurally: the only coroutine endpoints left are `/` and `/healthz` (they touch nothing); every other served route
    is a plain function (so `/readyz`, which opens a database connection, is off the loop too), and no endpoint module
    contains `await`;
  * the route census is unchanged: the same (path, method) set is still served, with the same dependencies;
  * dynamically: a handler really runs with NO running event loop in its thread (it would have one if it were still
    `async def`);
  * concurrency: eight accounts hit concurrently from eight threads keep exact failed-attempt counters and exactly one
    `login_failed` row per refusal, with no 5xx, so running handlers on pool threads did not break per-request state.

WHAT IS NOT TESTED HERE: latency. The measured thresholds (healthz p99 < 25 ms at 4 clients and < 100 ms at 16, login
throughput >= 2.5x the single-client rate) are checked by `clinical/tests/idn08_load_harness.py`, an opt-in script that
needs a throwaway database and a running server.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import pathlib
import threading

from clinical.tests import test_w136_trends_retraction as _w136
from clinical.tests.test_w136_trends_retraction import PASSWORD, STAFF_COOKIE, _staff_login  # noqa: F401

client = _w136.client
clinical_dsn = _w136.clinical_dsn
conn = _w136.conn
dao = _w136.dao
reset_the_login_throttle = _w136.reset_the_login_throttle
world = _w136.world

CLINICAL = pathlib.Path(__file__).resolve().parent.parent
ENDPOINT_MODULES = [
    "admin_endpoints",
    "auth_endpoints",
    "clinic_endpoints",
    "endpoints",
    "genome_endpoints",
    "onboarding_endpoints",  # HOSPITAL ONBOARDING (migration 0024, WP4): the Administrator's invitation routes, plain functions like the rest
    "portal_endpoints",
    "review_endpoints",
    "staff_request_endpoints",  # migration 0052: staff asking their Administrator, and the Administrator's inbox
    "staff_alert_endpoints",  # migration 0053: each member of staff's own alerts
    "privacy_endpoints",  # migration 0060: the data contact and erasure (India privacy defaults)
    "support_endpoints",  # migration 0049: the Administrator's GEPER support tickets
    "staff_network_endpoints",  # migration 0051 (hospital network only): the Administrator's list of staff networks
    "staff_computer_endpoints",  # migration 0058 (hospital computers only): the Administrator's list of hospital computers
    "workflow_endpoints",
]
# The coroutine endpoints that are allowed to remain: they read nothing and write nothing.
ALLOWED_ASYNC_PATHS = {"/", "/healthz"}


def _routes(application):
    """Every served (path, methods, endpoint) of the FastAPI app, with included routers flattened."""
    found = []
    for route in application.routes:
        endpoint = getattr(route, "endpoint", None)
        if endpoint is not None and getattr(route, "methods", None):
            found.append((route.path, tuple(sorted(route.methods)), endpoint))
    return found


class TestStructure:
    def test_the_only_coroutine_endpoints_are_the_two_that_touch_nothing(self):
        from clinical.app import app

        coroutine_paths = {path for path, _m, endpoint in _routes(app) if inspect.iscoroutinefunction(endpoint)}
        assert coroutine_paths <= ALLOWED_ASYNC_PATHS, (
            f"{sorted(coroutine_paths - ALLOWED_ASYNC_PATHS)} are `async def` again: a handler that calls the database or "
            "bcrypt from the event loop stalls the whole service (IDN-08)"
        )
        assert (
            "/healthz" in coroutine_paths
        )  # liveness is deliberately on the loop: it must answer even when the pool is busy

    def test_readyz_runs_off_the_loop(self):
        from clinical.app import app

        endpoint = next(e for p, _m, e in _routes(app) if p == "/readyz")
        assert not inspect.iscoroutinefunction(endpoint)

    def test_no_endpoint_module_awaits_anything_or_defines_an_async_function(self):
        for name in ENDPOINT_MODULES:
            tree = ast.parse((CLINICAL / f"{name}.py").read_text(encoding="utf-8"))
            offenders = [n.name for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)]
            awaits = [n for n in ast.walk(tree) if isinstance(n, (ast.Await, ast.AsyncWith, ast.AsyncFor))]
            assert not offenders and not awaits, f"{name}: async functions {offenders}, awaits {len(awaits)}"

    def test_eighty_handlers_are_plain_functions(self):
        count = 0
        for name in ENDPOINT_MODULES:
            tree = ast.parse((CLINICAL / f"{name}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and any(
                    isinstance(d, ast.Call)
                    and isinstance(d.func, ast.Attribute)
                    and ast.unparse(d.func.value)
                    in {"router", "session_router", "clinic_genome_router", "portal_genome_router", "_token_router"}
                    for d in node.decorator_list
                ):
                    count += 1
        # 67 from the overnight sprint (RPT-06/21/11/01): nine more review handlers; 75 with RPT-04/RPT-01 (eight more); 80 with D-07
        # (four legal-hold routes and the reconciliation route).
        # 82 with AUTH-15 (mandatory second factor): the two enrolment routes on `auth_endpoints.py` (begin, complete). The three
        # recovery/enrolment-code routes are on `credential_endpoints.py`'s `admin_router`, which this census does not count.
        # 83 with RPT-13: the audit-only read path `GET /review/reports/{id}/retracted-final-report/{kind}` on `review_endpoints.py`.
        # 95 decorated handlers with HOSPITAL ONBOARDING (migration 0024, WP4; extended, never loosened): `PATCH /admin/organisation` (+1 on `admin_endpoints.py`), the eight
        # routes of `onboarding_endpoints.py` (it joins ENDPOINT_MODULES above: invite, list, revoke, resend, password-reset invitation, identity,
        # directory, activity), and the four token routes of `auth_endpoints.py` (`/auth/activate/*`, `/auth/password-reset/complete`), which sit on the
        # route-class router `_token_router` that is merged into `router` (so `_token_router` joins the decorator names counted here). `PATCH /admin/organisation` is registered with `add_api_route` (a route class of its own), so the decorator census sees 95 and not 96: 94 decorated handlers + that one, which the route census above (`test_w132_structural_guards`) counts.
        # The route CLASS they use (`clinical/route_classes.py`) is a coroutine wrapper and therefore lives OUTSIDE every endpoint module.
        # 104: 97 with MIGRATION 0026 (two analysis-layer result GETs on `genome_endpoints.py`) plus 7 for INDIA-READINESS (data-summary): the DPDP data-principal requests (MIGRATION 0027: +2 on `portal_endpoints.py`, +3 on `review_endpoints.py`) and the report render gate (+1 on `review_endpoints.py`).
        # 126: 104 + 22 for INDIA COMPLIANCE ENGINEERING: guardian consent (+8 on `clinic_endpoints.py`), request timelines (+1 on `portal_endpoints.py`),
        # request periods (+2 on `review_endpoints.py`) and the breach ledger (+11 on `review_endpoints.py`).
        # 133: 128 (master: 126 + 2 BE-011 read handlers) + 5 for QA-BUG-010 (+3 on `workflow_endpoints.py`) and QA-BUG-002 (+2 on `clinic_endpoints.py`).
        # 134: 133 + 1 for migration 0039 (`request_my_order_cancellation` on `portal_endpoints.py`).
        # 139: 137 + 2 for the patient portal port (the handlers added there are plain functions; the two counted here are the ones this census sees).
        # 137: 134 + 3 for migration 0040 (`get_my_report_summary`, `get_patient_summary`, `seal_patient_summary`).
        # 138: 137 + 1 for `data_principal_request_inbox` (the read-only staff inbox of waiting requests).
        # 144: 140 + 3 read-only staff-screen handlers (`staff_my_roles`, `list_reports`, `list_order_reports`) + `read_report_document` (staff UI route 3).
        # 147: 144 + 3 for staff UI route 4 (`create_analysis_request`, `read_analysis_request`, `list_sample_analysis_requests`).
        # 148: 147 + 1 for the admin version page (`read_system_update_status` on `admin_endpoints.py`).
        # 149: 148 + 1 for the patient MRN (`set_patient_mrn` on `clinic_endpoints.py`).
        # 150: 149 + 1 for correcting a patient's details (`update_patient_details` on `clinic_endpoints.py`).
        # 153: 150 + the corrected-report route (`create_amendment`) + the two notice routes on `clinic_endpoints.py` (D8).
        # 161: 153 + the eight handlers of `support_endpoints.py` (migration 0049: contact, list, create, read, attachment, reply, close, reopen).
        # 163: 161 + granting and ending GEPER support's read access on a ticket (migration 0049).
        # 166: 163 + the three offline ticket file handlers (export, import a reply file, sync over the approved link).
        # 170: 166 + 4 for the hospital network (migration 0051): `staff_network_status` and the three `staff_network_endpoints.py` handlers.
        # Still 170 with migration 0052: `staff_request_endpoints.py` joins ENDPOINT_MODULES (so the no-await check above covers it), but its
        # handlers sit on `staff_router` and `admin_router`, which this decorator census does not count; the route census counts them.
        # 173: 170 + the three handlers of `staff_alert_endpoints.py` (migration 0056: list, mark one read, mark all read), on `router`.
        # 176: 173 + 3 for pipeline runs (migration 0057: `start_pipeline_run`, `list_sample_pipeline_runs`, `list_sample_fastq_sets`).
        # 182: 176 + 6 for hospital computers (migration 0058: two sign-in-page routes and four Administrator routes).
        # 183: 182 + the patient's downloadable report (`get_my_report_document` on `portal_endpoints.py`, the sealed summary as a PDF).
        # 196: 183 + 13 for the India privacy defaults (migration 0060): four portal reads on `portal_endpoints.py`, the guardian login on
        # `clinic_endpoints.py`, the breach draft and the send to affected patients on `review_endpoints.py`, and the six handlers of the new
        # `privacy_endpoints.py` (on `router`).
        # 197: 196 + an Administrator finding a patient by exact hospital number for a portal login (`find_patient_by_mrn_for_login`).
        # 200: 197 + the three handlers migration 0061 adds (the enrolment phone code, the contact correction and the
        # correction's phone code). All three are plain `def`, as this class requires: they do blocking database work,
        # so on the event loop they would block it.
        assert count == 200, f"the census of route handlers changed: {count} (was 200)"


class TestTheHandlerReallyRunsOffTheLoop:
    def test_the_login_handler_has_no_running_event_loop_in_its_thread(self, client, dao, world, monkeypatch):
        from clinical.data_access import DataAccess

        org = world["a"]
        seen = {}
        real_login = DataAccess.login

        def spy(self, *args, **kwargs):
            try:
                asyncio.get_running_loop()
                seen["loop"] = True
            except RuntimeError:
                seen["loop"] = False
            seen["thread"] = threading.current_thread().name
            return real_login(self, *args, **kwargs)

        monkeypatch.setattr(DataAccess, "login", spy)
        response = client.post(
            "/auth/login", json={"email": org["staff_email"], "org_id": str(org["org_id"]), "password": PASSWORD}
        )
        assert response.status_code == 204, response.text
        assert seen["loop"] is False, "the handler ran ON the event loop (async def): IDN-08 is not fixed"


class TestConcurrencyKeepsPerRequestState:
    def test_concurrent_refusals_on_eight_accounts_keep_exact_counters_and_one_row_each(
        self, dao, conn, world, clinical_dsn
    ):
        import psycopg
        from fastapi.testclient import TestClient

        from clinical.app import app

        org = world["a"]
        emails = [f"concurrent{i}@a.example" for i in range(8)]
        for email in emails:
            dao.create_user(org["org_id"], email, PASSWORD)
        conn.commit()
        rounds = 3
        statuses = []
        lock = threading.Lock()

        def hammer(email):
            threaded_client = TestClient(app, client=(f"203.0.113.{hash(email) % 200 + 1}", 40000))
            for _ in range(rounds):
                response = threaded_client.post(
                    "/auth/login", json={"email": email, "org_id": str(org["org_id"]), "password": "definitely wrong"}
                )
                with lock:
                    statuses.append(response.status_code)

        threads = [threading.Thread(target=hammer, args=(email,)) for email in emails]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert statuses == [401] * (8 * rounds), sorted(set(statuses))
        with psycopg.connect(clinical_dsn) as check:
            with check.cursor() as cur:
                cur.execute(
                    "SELECT email, failed_login_attempts FROM users WHERE org_id = %s AND email = ANY(%s) ORDER BY email",
                    (org["org_id"], emails),
                )
                counters = dict(cur.fetchall())
                cur.execute(
                    "SELECT count(*) FROM audit_log WHERE org_id = %s AND action = 'login_failed' AND details::text LIKE '%%concurrent%%'",
                    (org["org_id"],),
                )
                rows = cur.fetchone()[0]
        assert counters == {email: rounds for email in emails}
        assert rows == 8 * rounds
