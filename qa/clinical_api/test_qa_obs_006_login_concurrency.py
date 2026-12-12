# ruff: noqa: F811, F401, F403, E402, E731, E741, PGH004, B018
"""QA-OBS-006: login latency under concurrency. INVESTIGATION + REGRESSION, bcrypt settings untouched.

ROOT CAUSE (measured, see docs/qa/BUG_REPORT.md): bcrypt at the production cost 12 is ~275 ms of CPU per verification here, and a login WITHOUT an organisation
id (`login_resolving`) performs EXACTLY THREE verifications on purpose (LOGIN_RESOLUTION_BUDGET = 3, so the number of accounts behind an address cannot be
read from latency), i.e. ~830 ms of CPU per login; with an `org_id` it performs ONE. 10 org-less logins are therefore ~8 CPU-seconds on 4 cores: p50 ~1.6 s is
the CPU bound, not a lock, a thread-pool limit or a connection gate. Nothing was changed in the hashing or the equalisation (security controls); this module
pins the finding so a change is deliberate. Original finding: 10 simultaneous logins on 4 vCPU gave p50 1.2-1.6 s. This module (a) measures a login at the PRODUCTION bcrypt
cost (12; the suite's own fixtures hash at 4), single and concurrent, over the real app and a real PostgreSQL; (b) pins that concurrency is not
being SERIALISED by the code (wall time for N logins stays within the CPU-bound expectation `ceil(N / cores) x single-login time`, with slack);
(c) pins that nobody "fixed" the latency by lowering the work factor: the default cost is 12 and a stored cost-12 hash is verified at cost 12.

It does not assert an absolute latency (that is the runner's CPU, not the code). Capacity guidance is in docs/qa/BUG_REPORT.md and
docs/CLINICAL_DEPLOYMENT.md: size workers to the cores, and keep CLINICAL_MAX_AUTH_CONNECTIONS >= the burst you expect.
"""

import math
import os
import threading
import time

import bcrypt
import pytest

from clinical.data_access import BcryptHasher, DataAccess
from clinical.tests.onb_dao_support import GOOD_PASSWORD, Hospital
from clinical.tests.onb_http_support import app_env, env, login, logged_in, make_client  # noqa: F401

pytestmark = [pytest.mark.password_policy, pytest.mark.mandatory_mfa]

PRODUCTION_COST = 12


def _production_cost_account(env, hospital):
    """A staff account whose stored password hash is bcrypt cost 12, as production's is (the fixtures hash at cost 4)."""
    _, email, secret, _ = hospital.staff("Orderer")
    stored = BcryptHasher(rounds=PRODUCTION_COST).hash(GOOD_PASSWORD)
    env.execute("UPDATE users SET password_hash = %s WHERE lower(email) = lower(%s)", (stored, email))
    return email, secret


def _timed_login(env, client, email, secret):
    started = time.perf_counter()
    response = login(env, client, email, secret)
    return time.perf_counter() - started, response.status_code


def test_the_work_factor_is_still_the_production_one():
    """The 'fix' for slow logins must never be a cheaper hash."""
    assert BcryptHasher()._rounds == PRODUCTION_COST
    stored = BcryptHasher().hash(GOOD_PASSWORD)
    assert stored.startswith(f"$2b${PRODUCTION_COST}$"), stored[:8]
    assert bcrypt.checkpw(GOOD_PASSWORD.encode(), stored.encode())


def _count_verifications(env, make_client, monkeypatch, email, secret, org=None):
    calls = []
    real = bcrypt.checkpw

    def spy(password, hashed):
        calls.append(bytes(hashed[:6]).decode())
        return real(password, hashed)

    monkeypatch.setattr(bcrypt, "checkpw", spy)
    assert login(env, make_client("198.51.100.77"), email, secret, org=org).status_code == 204
    monkeypatch.setattr(bcrypt, "checkpw", real)
    return calls


def test_an_org_less_login_costs_exactly_three_verifications_and_an_org_scoped_one_costs_one(
    env, make_client, monkeypatch
):
    """The cause of the measured latency, and the security reason it is not 'fixed' by doing fewer: the number of accounts behind an address must not be visible."""
    hospital = Hospital(env)
    email, secret = _production_cost_account(env, hospital)
    org_less = _count_verifications(env, make_client, monkeypatch, email, secret)
    scoped = _count_verifications(env, make_client, monkeypatch, email, secret, org=hospital.org)
    assert len(org_less) == 3 and set(org_less) == {f"$2b${PRODUCTION_COST}"}, org_less
    assert len(scoped) == 1 and scoped[0] == f"$2b${PRODUCTION_COST}", scoped


def test_concurrent_logins_are_cpu_bound_not_serialised(env, make_client):
    hospital = Hospital(env)
    cores = os.cpu_count() or 1
    burst = 8

    accounts = [_production_cost_account(env, hospital) for _ in range(burst + 1)]
    single = sorted(_timed_login(env, make_client("198.51.100.200"), *accounts[0])[0] for _ in range(3))[1]

    results, lock = [], threading.Lock()

    def one(k):
        client = make_client(f"198.51.100.{k + 1}")
        outcome = _timed_login(env, client, *accounts[k + 1 if k + 1 < len(accounts) else 0])
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=one, args=(k,)) for k in range(burst)]
    started = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - started

    latencies = sorted(r[0] for r in results)
    print(
        f"QA-OBS-006 cores={cores} single-login={single * 1000:.0f}ms burst={burst} wall={wall * 1000:.0f}ms "
        f"p50={latencies[len(latencies) // 2] * 1000:.0f}ms max={latencies[-1] * 1000:.0f}ms"
    )
    assert [status for _, status in results] == [204] * burst, (
        "every login in the burst must succeed (no 429/503 from the gates or the throttle)"
    )
    # CPU-bound expectation, with generous slack for scheduler and GIL hand-offs; a lock around bcrypt would make this ~burst x single.
    expected = math.ceil(burst / cores) * single
    assert wall <= expected * 2.5 + 1.0, (wall, expected, cores)


def test_the_connection_gate_defaults_cover_a_login_burst():
    from clinical import endpoints

    assert endpoints._DEFAULT_MAX_AUTH_CONNECTIONS >= 16, (
        "a burst of logins must not queue behind the authenticator gate before bcrypt even starts"
    )
