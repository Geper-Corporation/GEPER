# ruff: noqa: F811, F401, F403, E402, E731, E741, PGH004, B018
"""QA-OBS-006: a REPEATABLE login-concurrency benchmark at the production bcrypt cost (12). It measures; it does not change any work factor.

Run (needs the same disposable PostgreSQL as the rest of qa/clinical_api):

    python -m pytest qa/clinical_api/test_qa_obs_006_login_benchmark.py -s -p no:cacheprovider

Knobs (environment): QA_LOGIN_BENCH_BURSTS (default "1,2,4,8,10,16"), QA_LOGIN_BENCH_REPEATS (default 3), QA_LOGIN_BENCH_OUT (a path: the full JSON report
is written there; it is always printed). Each burst is N simultaneous logins on N different client addresses against the REAL app and a REAL database; every
account's stored hash is bcrypt cost 12. Two login shapes are measured, because they cost differently BY DESIGN: an organisation-scoped login (ONE bcrypt
verification) and an organisation-less one (THREE, LOGIN_RESOLUTION_BUDGET, so the number of accounts behind an address cannot be read from latency).

What is asserted is structure, never an absolute latency (that is the runner's CPU): every login in every burst succeeds (no 429/503 from a gate or the
throttle), the cost on the stored hash is 12, and wall time stays within the CPU-bound expectation `ceil(N / cores) x single-login time` with slack -- a lock
or an undersized pool around bcrypt would make it ~ N x single.
"""

import itertools
import json
import math
import os
import statistics
import threading
import time

import pytest

from qa.clinical_api.test_qa_obs_006_login_concurrency import (
    PRODUCTION_COST,
    _production_cost_account,
    _timed_login,
)
from clinical.tests.onb_dao_support import Hospital
from clinical.tests.onb_http_support import app_env, env, login, logged_in, make_client  # noqa: F401

pytestmark = [pytest.mark.password_policy, pytest.mark.mandatory_mfa]

BURSTS = [int(x) for x in os.environ.get("QA_LOGIN_BENCH_BURSTS", "1,2,4,8,10,16").split(",") if x.strip()]
REPEATS = max(1, int(os.environ.get("QA_LOGIN_BENCH_REPEATS", "3")))


def _percentile(values, q):
    ordered = sorted(values)
    if not ordered:
        return None
    index = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
    return ordered[index]


_ADDRESSES = itertools.count(1)


def _fresh_address():
    """A client address never used before in this run: the login throttle is per source (10 attempts / 60 s), so reusing one would measure the throttle."""
    c = next(_ADDRESSES)
    return f"198.18.{(c // 250) % 250}.{c % 250 + 1}"


def _burst(env, make_client, accounts, n, org):
    results, lock = [], threading.Lock()

    def one(k):
        email, secret = accounts[k % len(accounts)]
        client = make_client(_fresh_address())
        started = time.perf_counter()
        response = login(env, client, email, secret, org=org)
        elapsed = time.perf_counter() - started
        with lock:
            results.append((elapsed, response.status_code))

    threads = [threading.Thread(target=one, args=(k,)) for k in range(n)]
    began = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return time.perf_counter() - began, results


def test_login_concurrency_benchmark(env, make_client):
    hospital = Hospital(env)
    cores = os.cpu_count() or 1
    accounts = [_production_cost_account(env, hospital) for _ in range(max(BURSTS))]
    cost_rows = env.rows("SELECT DISTINCT substr(password_hash, 1, 7) FROM users WHERE lower(email) = ANY(%s)", ([a[0].lower() for a in accounts],))
    assert {r[0] for r in cost_rows} == {f"$2b${PRODUCTION_COST}$"}, cost_rows

    report = {"cores": cores, "bcrypt_cost": PRODUCTION_COST, "repeats": REPEATS, "shapes": {}}
    for shape, org in (("org_scoped", hospital.org), ("org_less", None)):
        single = statistics.median(
            _burst(env, make_client, accounts, 1, org)[1][0][0] for _ in range(max(3, REPEATS))
        )
        rows = []
        for n in BURSTS:
            walls, latencies, statuses = [], [], []
            for _ in range(REPEATS):
                wall, results = _burst(env, make_client, accounts, n, org)
                walls.append(wall)
                latencies.extend(r[0] for r in results)
                statuses.extend(r[1] for r in results)
            rows.append(
                {
                    "burst": n,
                    "wall_ms_median": round(statistics.median(walls) * 1000),
                    "p50_ms": round(_percentile(latencies, 0.50) * 1000),
                    "p95_ms": round(_percentile(latencies, 0.95) * 1000),
                    "max_ms": round(max(latencies) * 1000),
                    "cpu_bound_expectation_ms": round(math.ceil(n / cores) * single * 1000),
                    "ok": statuses.count(204),
                    "total": len(statuses),
                }
            )
            assert statuses.count(204) == len(statuses), (shape, n, sorted(set(statuses)))
            assert statistics.median(walls) <= math.ceil(n / cores) * single * 2.5 + 1.0, (shape, n, rows[-1], single, cores)
        report["shapes"][shape] = {"single_login_ms": round(single * 1000), "bursts": rows}

    text = json.dumps(report, indent=1, sort_keys=True)
    print("\nQA-OBS-006 BENCHMARK\n" + text)
    out = os.environ.get("QA_LOGIN_BENCH_OUT")
    if out:
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
