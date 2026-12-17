# ruff: noqa: F811, F401
"""Audit STEP 7: a SHORT locust load test of the clinical API (headless locust in a child process, see locustfile.py).

One local uvicorn server (127.0.0.1) runs the REAL clinical app against the DISPOSABLE test database, inside the clinical test
harness. Synthetic hospital + patients are planted (qa/api_fuzz/test_authz_matrix.py::_plant_chain); sessions come from the real
logins and are sent as a Cookie header (the cookies are `Secure`, the load is plain HTTP on loopback). GET routes only: no
state is changed under load. Environment: QA_LOAD_USERS (default 20), QA_LOAD_SECONDS (default 60). Results:
$QA_OUT/load/locust_stats.json and a pass/fail on error rate and p95 latency.

What this does NOT measure: production sizing. One process, one Postgres in a 768 MB container, a 6 GB Docker VM. The
numbers are a smoke test for errors, timeouts and pathological latency under modest concurrency, not capacity.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

from clinical.tests.onb_http_support import COOKIE, app_env, env, logged_in, make_client  # noqa: F401
from clinical.tests.onb_dao_support import Hospital

# NOT importorskip: importing locust monkey-patches the interpreter with gevent (threading.Thread becomes a greenlet), and the
# server thread below then blocks the whole process. Only the child process imports locust.
if importlib.util.find_spec("locust") is None:
    pytest.skip("locust is not installed", allow_module_level=True)
OUT = os.path.join(os.environ.get("QA_OUT", "/tmp/qa-out"), "load")
USERS = int(os.environ.get("QA_LOAD_USERS", "20"))
SECONDS = int(os.environ.get("QA_LOAD_SECONDS", "60"))
MAX_ERROR_RATE = 0.01
MAX_P95_MS = 2000


@pytest.fixture
def server(env, make_client, app_env):
    """Started AFTER the database fixtures: the harness resets the disposable database at set-up, which waits for a server's
    connections if the server is already up."""
    import uvicorn

    from clinical.app import app

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.1)
    assert srv.started
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(timeout=10)


def test_L1_short_mixed_read_load(env, make_client, app_env, server):
    import requests
    from test_authz_matrix import PATIENT_COOKIE, STAFF_ROLES, _plant_chain, _portal_client

    print("stage: planting", flush=True)
    h = Hospital(env, "QA Load Hospital")
    _, staff_email, staff_secret, staff = h.staff(*STAFF_ROLES[1:])
    ids, patients = _plant_chain(env, h, staff, staff, h.session)
    staff_cookie = logged_in(env, make_client, staff_email, staff_secret, ip="203.0.113.70").cookies.get(COOKIE)
    patient_cookie = _portal_client(env, make_client, h.org, patients["alice"]["email"]).cookies.get(PATIENT_COOKIE)

    print("stage: sessions ready; positive controls", flush=True)
    # positive controls: the sessions are accepted by the live server, so a fast 401 cannot pass as "fast"
    staff_h = {"Cookie": f"{COOKIE}={staff_cookie}"}
    patient_h = {"Cookie": f"{PATIENT_COOKIE}={patient_cookie}"}
    assert requests.get(f"{server}/auth/me", headers=staff_h, timeout=20).status_code == 200
    assert requests.get(f"{server}/portal/me", headers=patient_h, timeout=10).status_code == 200

    print("stage: controls passed; starting locust", flush=True)
    os.makedirs(OUT, exist_ok=True)
    child_env = dict(
        os.environ,
        QA_LOAD_STAFF_COOKIE=staff_cookie,
        QA_LOAD_PATIENT_COOKIE=patient_cookie,
        QA_LOAD_IDS=json.dumps(ids),
    )
    # a SEPARATE process: locust monkey-patches the interpreter with gevent, which deadlocks the server thread if run in-process
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "locust",
            "-f",
            os.path.join(os.path.dirname(__file__), "locustfile.py"),
            "--headless",
            "-u",
            str(USERS),
            "-r",
            str(max(1, USERS // 5)),
            "-t",
            f"{SECONDS}s",
            "--host",
            server,
            "--only-summary",
            "--csv",
            os.path.join(OUT, "locust"),
            "--json-file",
            os.path.join(OUT, "locust_raw"),
        ],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=SECONDS + 120,
    )
    with open(os.path.join(OUT, "locust_console.txt"), "w", encoding="utf-8") as fh:
        fh.write(proc.stdout + "\n--- stderr ---\n" + proc.stderr)
    with open(os.path.join(OUT, "locust_raw.json"), encoding="utf-8") as fh:
        raw = json.load(fh)
    rows, total_req, total_fail = {}, 0, 0
    for e in raw:
        rt = sorted(int(k) for k, n in e["response_times"].items() for _ in range(int(n)))
        p = lambda q: rt[min(len(rt) - 1, int(q * len(rt)))] if rt else None  # noqa: E731
        rows[e["name"]] = {
            "requests": e["num_requests"],
            "failures": e["num_failures"],
            "median_ms": p(0.5),
            "p95_ms": p(0.95),
            "p99_ms": p(0.99),
            "max_ms": round(e["max_response_time"], 1),
        }
        total_req += e["num_requests"]
        total_fail += e["num_failures"]
    all_rt = sorted(int(k) for e in raw for k, n in e["response_times"].items() for _ in range(int(n)))
    pct = lambda q: all_rt[min(len(all_rt) - 1, int(q * len(all_rt)))] if all_rt else None  # noqa: E731
    summary = {
        "users": USERS,
        "seconds": SECONDS,
        "requests": total_req,
        "failures": total_fail,
        "error_rate": round(total_fail / total_req, 4) if total_req else None,
        "rps": round(total_req / SECONDS, 1),
        "median_ms": pct(0.5),
        "p95_ms": pct(0.95),
        "p99_ms": pct(0.99),
        "by_route": rows,
    }
    with open(os.path.join(OUT, "locust_stats.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1)
    print(json.dumps(summary, indent=1))
    assert total_req > 0, proc.stderr[-2000:]
    assert summary["error_rate"] <= MAX_ERROR_RATE, proc.stdout[-3000:]
    assert summary["p95_ms"] <= MAX_P95_MS, summary["p95_ms"]
