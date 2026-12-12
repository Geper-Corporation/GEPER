#!/usr/bin/env python3
"""
A REPEATABLE LOAD TEST for the clinical API (BE-017). Standard library only. Synthetic requests only: it carries no patient data and creates nothing.

    python scripts/loadtest/clinical_load.py --base-url http://127.0.0.1:8000 --duration 20 --concurrency 16 \\
        --max-p95-ms 500 --max-5xx 0 [--json out.json]

SCENARIOS (all on by default; choose with --scenarios):
  health        GET /healthz                       no database
  ready         GET /readyz                        one database round trip per request
  failed_login  POST /auth/login, a made-up e-mail and a wrong password. Exercises the authentication path, the password-hash cost and the login throttle.
                200-range is never expected; 401 and 429 are the EXPECTED answers (429 is the throttle doing its job and is counted separately).
  reads         GET each --read-path with the session cookie in --cookie-file (a cookie YOU minted for a test account; the file is read, never printed).
                Off unless --cookie-file is given.

WHAT IT REPORTS: per scenario the requests, the status codes, errors (a status outside the scenario's expected set, or no answer), p50 / p95 / p99 / max in milliseconds
and the request rate. Then the TARGETS you set: --max-p95-ms (each scenario), --max-5xx (default 0), --max-error-rate (default 0.0). Exit 0 all targets met, 1 a target missed,
2 usage or the target could not be reached.

SAFETY: it refuses any base URL that is not loopback (127.x, ::1, localhost) unless you pass --allow-remote, which you pass only for a system that is yours to load. It
is not a stress tool for somebody else's system, and it does not claim hospital-scale capacity: the numbers are for the machine and database you ran it against.
"""

from __future__ import annotations

import argparse
import http.client
import json
import random
import statistics
import sys
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

EXIT_OK, EXIT_TARGET_MISSED, EXIT_USAGE = 0, 1, 2
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
ALL_SCENARIOS = ("health", "ready", "failed_login", "reads")
DEFAULT_READ_PATHS = ("/auth/me",)


class Scenario:
    def __init__(self, name: str, method: str, path: Callable[[], str], body: Optional[Callable[[], bytes]], expected: Tuple[int, ...], cookie: Optional[str] = None):
        self.name, self.method, self.path, self.body, self.expected, self.cookie = name, method, path, body, expected, cookie


def _failed_login_body() -> bytes:
    return json.dumps({"email": f"load-{uuid.uuid4().hex[:12]}@load.invalid", "password": "not-the-password-" + uuid.uuid4().hex[:8]}).encode()


def build_scenarios(names: List[str], read_paths: List[str], cookie: Optional[str]) -> List[Scenario]:
    out: List[Scenario] = []
    for name in names:
        if name == "health":
            out.append(Scenario("health", "GET", lambda: "/healthz", None, (200,)))
        elif name == "ready":
            out.append(Scenario("ready", "GET", lambda: "/readyz", None, (200,)))
        elif name == "failed_login":
            out.append(Scenario("failed_login", "POST", lambda: "/auth/login", _failed_login_body, (401, 429)))
        elif name == "reads":
            if not cookie:
                raise ValueError("the reads scenario needs --cookie-file")
            for p in read_paths:
                out.append(Scenario(f"read {p}", "GET", (lambda p=p: p), None, (200,), cookie))
        else:
            raise ValueError(f"unknown scenario {name!r}")
    return out


def percentile(sorted_ms: List[float], q: float) -> float:
    if not sorted_ms:
        return 0.0
    index = min(len(sorted_ms) - 1, max(0, int(round(q * (len(sorted_ms) - 1)))))
    return sorted_ms[index]


class Recorder:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.latencies: Dict[str, List[float]] = {}
        self.statuses: Dict[str, Dict[str, int]] = {}
        self.errors: Dict[str, int] = {}

    def add(self, name: str, status: Optional[int], ms: float, expected: Tuple[int, ...]) -> None:
        key = "no_answer" if status is None else str(status)
        with self._lock:
            self.latencies.setdefault(name, []).append(ms)
            self.statuses.setdefault(name, {}).setdefault(key, 0)
            self.statuses[name][key] += 1
            if status is None or status not in expected:
                self.errors[name] = self.errors.get(name, 0) + 1


def _worker(host: str, port: int, https: bool, scenarios: List[Scenario], stop_at: float, rec: Recorder, seed: int, limit: Optional[int], counter: List[int], lock: threading.Lock, timeout: float) -> None:
    rng = random.Random(seed)
    conn: Optional[http.client.HTTPConnection] = None
    while time.monotonic() < stop_at:
        if limit is not None:
            with lock:
                if counter[0] >= limit:
                    return
                counter[0] += 1
        sc = rng.choice(scenarios)
        headers = {"User-Agent": "geper-load/1", "Accept": "application/json"}
        body = sc.body() if sc.body else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        if sc.cookie:
            headers["Cookie"] = sc.cookie
        started = time.perf_counter()
        status: Optional[int] = None
        try:
            if conn is None:
                conn = (http.client.HTTPSConnection if https else http.client.HTTPConnection)(host, port, timeout=timeout)
            conn.request(sc.method, sc.path(), body=body, headers=headers)
            response = conn.getresponse()
            response.read()
            status = response.status
        except Exception:
            status = None
            try:
                if conn is not None:
                    conn.close()
            finally:
                conn = None
        rec.add(sc.name, status, (time.perf_counter() - started) * 1000.0, sc.expected)


def run_load(base_url: str, scenarios: List[Scenario], duration: float, concurrency: int, requests: Optional[int] = None, timeout: float = 15.0, seed: int = 1) -> Dict[str, Any]:
    parsed = urllib.parse.urlsplit(base_url)
    host, https = parsed.hostname or "", parsed.scheme == "https"
    port = parsed.port or (443 if https else 80)
    rec, lock, counter = Recorder(), threading.Lock(), [0]
    started = time.monotonic()
    stop_at = started + duration
    threads = [
        threading.Thread(target=_worker, args=(host, port, https, scenarios, stop_at, rec, seed + i, requests, counter, lock, timeout), daemon=True)
        for i in range(concurrency)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = max(time.monotonic() - started, 1e-9)
    report: Dict[str, Any] = {"base_url": base_url, "duration_s": round(elapsed, 2), "concurrency": concurrency, "scenarios": {}}
    for name, values in rec.latencies.items():
        s = sorted(values)
        report["scenarios"][name] = {
            "requests": len(s),
            "rate_per_s": round(len(s) / elapsed, 1),
            "statuses": dict(sorted(rec.statuses[name].items())),
            "errors": rec.errors.get(name, 0),
            "p50_ms": round(percentile(s, 0.50), 1),
            "p95_ms": round(percentile(s, 0.95), 1),
            "p99_ms": round(percentile(s, 0.99), 1),
            "max_ms": round(s[-1], 1),
            "mean_ms": round(statistics.fmean(s), 1),
        }
    return report


def evaluate(report: Dict[str, Any], max_p95_ms: Optional[float], max_5xx: int, max_error_rate: float) -> List[str]:
    """The list of targets that were missed (empty = all met)."""
    missed: List[str] = []
    if not report["scenarios"]:
        return ["no request was made"]
    for name, s in report["scenarios"].items():
        five = sum(n for code, n in s["statuses"].items() if code.isdigit() and code.startswith("5")) + s["statuses"].get("no_answer", 0)
        if five > max_5xx:
            missed.append(f"{name}: {five} server errors or unanswered requests (target at most {max_5xx})")
        if s["requests"] and s["errors"] / s["requests"] > max_error_rate:
            missed.append(f"{name}: error rate {s['errors'] / s['requests']:.3f} (target at most {max_error_rate})")
        if max_p95_ms is not None and s["p95_ms"] > max_p95_ms:
            missed.append(f"{name}: p95 {s['p95_ms']} ms (target at most {max_p95_ms})")
    return missed


def format_report(report: Dict[str, Any], missed: List[str]) -> str:
    lines = [f"target {report['base_url']}  duration {report['duration_s']} s  concurrency {report['concurrency']}"]
    for name, s in report["scenarios"].items():
        lines.append(
            f"  {name:<22} n={s['requests']:<6} {s['rate_per_s']:>7}/s  p50 {s['p50_ms']:>7} p95 {s['p95_ms']:>7} p99 {s['p99_ms']:>7} max {s['max_ms']:>7} ms  "
            f"statuses {s['statuses']}  errors {s['errors']}"
        )
    lines.append("RESULT: all targets met" if not missed else "RESULT: TARGETS MISSED")
    lines += [f"  - {m}" for m in missed]
    return "\n".join(lines)


def _refuse_remote(base_url: str, allow_remote: bool) -> Optional[str]:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "the base URL must be http(s)://host[:port]"
    if parsed.hostname not in LOOPBACK and not parsed.hostname.startswith("127.") and not allow_remote:
        return f"{parsed.hostname} is not loopback: pass --allow-remote only for a system that is yours to load"
    return None


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Repeatable load test for the clinical API (synthetic requests only).")
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--duration", type=float, default=20.0, help="seconds (default 20)")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--requests", type=int, default=None, help="stop after this many requests in total (and at --duration)")
    ap.add_argument("--scenarios", default="health,ready,failed_login")
    ap.add_argument("--read-path", action="append", default=None)
    ap.add_argument("--cookie-file", default=None, help="file holding one session cookie header value, e.g. clinical_session=...; never printed")
    ap.add_argument("--timeout", type=float, default=15.0)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--max-p95-ms", type=float, default=None)
    ap.add_argument("--max-5xx", type=int, default=0)
    ap.add_argument("--max-error-rate", type=float, default=0.0)
    ap.add_argument("--allow-remote", action="store_true")
    ap.add_argument("--json", default=None, help="also write the report to this file")
    args = ap.parse_args(argv)
    if not (1 <= args.concurrency <= 256) or args.duration <= 0:
        print("concurrency is 1-256 and duration is positive", file=sys.stderr)
        return EXIT_USAGE
    refusal = _refuse_remote(args.base_url, args.allow_remote)
    if refusal:
        print(refusal, file=sys.stderr)
        return EXIT_USAGE
    cookie = None
    if args.cookie_file:
        try:
            cookie = open(args.cookie_file, encoding="utf-8").read().strip()
        except OSError as exc:
            print(f"cannot read --cookie-file: {exc.__class__.__name__}", file=sys.stderr)
            return EXIT_USAGE
    try:
        scenarios = build_scenarios([s.strip() for s in args.scenarios.split(",") if s.strip()] + (["reads"] if cookie and "reads" not in args.scenarios else []), args.read_path or list(DEFAULT_READ_PATHS), cookie)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    report = run_load(args.base_url, scenarios, args.duration, args.concurrency, args.requests, args.timeout, args.seed)
    if all(s["statuses"].get("no_answer", 0) == s["requests"] for s in report["scenarios"].values()) and report["scenarios"]:
        print("the target did not answer at all", file=sys.stderr)
        return EXIT_USAGE
    missed = evaluate(report, args.max_p95_ms, args.max_5xx, args.max_error_rate)
    print(format_report(report, missed))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({**report, "targets_missed": missed}, fh, indent=2)
    return EXIT_OK if not missed else EXIT_TARGET_MISSED


if __name__ == "__main__":
    sys.exit(main())
