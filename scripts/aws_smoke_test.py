#!/usr/bin/env python3
"""
scripts/aws_smoke_test.py
─────────────────────────
The post-deploy smoke test of GEPER on one AWS host (docs/AWS_DEPLOYMENT.md, "Smoke test"). Run it ON THE HOST, from the checkout, after
`deployment/aws/geper-compose.sh up -d`:

    python3 -I scripts/aws_smoke_test.py --public-host demo.geper.in [--credentials /srv/geper/demo/demo_credentials.json]
        [--mail-to dev@geper.in] [--s3-write] [--analysis] [--json]

THE CHECKS, in order (each PASS / WARN / FAIL / SKIP):
  site        scripts/staging_smoke_checks.py's read-only HTTP checks against https://PUBLIC_HOST (https, /healthz, /readyz, the four proxy
              headers, an unauthenticated /auth/me is 401, /docs and /openapi.json not mounted, no version-revealing Server header)
  staff       https://PUBLIC_HOST/staff/ serves the pinned staff portal (200 and HTML)
  ready       the services' own readiness on this host: the clinical API (127.0.0.1:8000/readyz: database and schema), the platform and
              support service (127.0.0.1:8001/readyz) and the engine API (127.0.0.1:8100/readyz)
  containers  every long-running service is running, and healthy where it has a health check (`docker compose ps`)
  signin      with --credentials: signs in as the first demo hospital's Administrator (password + authenticator code) on 127.0.0.1:8000,
              reads /auth/me, signs out. SKIP without the file
  mail        python -m clinical.smtp_check inside the API container: connect, verified STARTTLS, log in, NOOP; NO message unless --mail-to,
              which sends exactly one plain test message to that address. Mail switched off is a WARN, not a FAIL
  support     python -m clinical.support_exchange check inside the platform service: GEPER support's signing key for hospitals' ticket
              files is set up (never printed) and the support inbox volume is writable. A key switched off is a WARN, not a FAIL
  s3          with --s3-write: scripts/run_artifact_store_contract.py `contract` against the report bucket with the host's own role, in the
              bucket's lock mode, retention 1 day. It WRITES about 25 small throw-away objects under <prefix>/final/contract-<uuid>/ that
              nobody can delete until they expire, so it is opt-in and meant for the DEMO bucket. Without --s3-write: SKIP
  analysis    with --analysis: runs the engine once on the synthetic test VCF geper/test_data/nuclear_test.vcf inside a one-off
              processing-worker container (no database write, output in that container's /tmp), and checks it exits 0. The first run
              downloads models and can take a long time (--analysis-timeout, default 3600 s). Without --analysis: SKIP

It never prints a password, a DSN, a session cookie or an authenticator secret. It changes nothing except: the sign-in and sign-out it
makes (audited, as any sign-in), the one test email with --mail-to, the throw-away objects with --s3-write.
Exit codes: 0 nothing FAILED (WARN and SKIP allowed); 1 a check FAILED; 2 usage error.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parents[1]
COMPOSE = [str(REPO / "deployment" / "aws" / "geper-compose.sh")]
PASS, WARN, FAIL, SKIP = "PASS", "WARN", "FAIL", "SKIP"
Result = Tuple[str, str, str]
Fetch = Callable[[str], Tuple[int, Dict[str, str], bytes]]
Runner = Callable[[Sequence[str], int], Tuple[int, str]]

LONG_RUNNING = (
    "clinical-db",
    "clinical-api",
    "clinical-platform",
    "staff-portal-proxy",
    "processing-api",
    "processing-worker",
    "processing-retry-worker",
    "analysis-request-sender",
)
TEST_VCF = "/app/geper/test_data/nuclear_test.vcf"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def http_fetch(url: str, timeout: float = 15.0) -> Tuple[int, Dict[str, str], bytes]:
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": "geper-aws-smoke/1", "Accept": "application/json, text/html"})
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context()) as response:
            return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read(65536)
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read(65536)
    except (urllib.error.URLError, OSError) as exc:
        return 0, {}, type(exc).__name__.encode()


def run_command(argv: Sequence[str], timeout: int) -> Tuple[int, str]:
    try:
        done = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, cwd=str(REPO))
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout} s"
    except OSError as exc:
        return 127, type(exc).__name__
    return done.returncode, (done.stdout or "") + (done.stderr or "")


# ── the checks ───────────────────────────────────────────────────────────────────────────────────────────────────────────────


def check_site(host: str, fetch: Fetch) -> List[Result]:
    staging = _load("geper_staging_smoke_checks", REPO / "scripts" / "staging_smoke_checks.py")
    return [(f"site.{name}", status, detail) for name, status, detail in staging.http_checks(f"https://{host}", fetch)]


def check_staff(host: str, fetch: Fetch) -> List[Result]:
    status, headers, body = fetch(f"https://{host}/staff/")
    ok = status == 200 and b"<" in body[:512] and "html" in headers.get("content-type", "")
    return [("staff.portal", PASS if ok else FAIL, f"GET /staff/ -> {status}" + ("" if ok else " (is the pinned portal release in GEPER_STAFF_PORTAL_DIR?)"))]


def check_ready(fetch: Fetch) -> List[Result]:
    out: List[Result] = []
    for name, url in (
        ("ready.clinical_api", "http://127.0.0.1:8000/readyz"),
        ("ready.platform", "http://127.0.0.1:8001/readyz"),
        ("ready.engine_api", "http://127.0.0.1:8100/readyz"),
    ):
        status, _, body = fetch(url)
        reason = ""
        if status != 200:
            try:
                data = json.loads(body or b"{}")
                reason = " " + str(data.get("reason") or data.get("detail") or data.get("status") or "")[:120]
            except ValueError:
                reason = ""
        out.append((name, PASS if status == 200 else FAIL, f"GET {url} -> {status}{reason}"))
    return out


def check_containers(run: Runner) -> List[Result]:
    code, text = run(COMPOSE + ["ps", "--all", "--format", "json"], 60)
    if code != 0:
        return [("containers", FAIL, f"docker compose ps failed (exit {code})")]
    rows: List[dict] = []
    text = text.strip()
    if text.startswith("["):
        rows = json.loads(text)
    else:
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("{"):
                rows.append(json.loads(line))
    by_service = {r.get("Service"): r for r in rows}
    out: List[Result] = []
    for service in LONG_RUNNING:
        row = by_service.get(service)
        if row is None:
            out.append((f"containers.{service}", FAIL, "not created"))
            continue
        state, health = (row.get("State") or "").lower(), (row.get("Health") or "").lower()
        if state != "running":
            out.append((f"containers.{service}", FAIL, f"state {state or 'unknown'}"))
        elif health in ("", "healthy"):
            out.append((f"containers.{service}", PASS, "running" + (", healthy" if health else "")))
        elif health == "starting":
            out.append((f"containers.{service}", WARN, "running, health check still starting"))
        else:
            out.append((f"containers.{service}", FAIL, f"running but {health}"))
    return out


def check_signin(credentials: Optional[str], tenant: str = "http://127.0.0.1:8000") -> List[Result]:
    if not credentials:
        return [("signin", SKIP, "no --credentials file (deployment/aws/demo-setup.sh writes one)")]
    try:
        data = json.load(open(credentials, encoding="utf-8"))
        hospital = data["hospitals"][0]
        admin = next(a for a in hospital["accounts"] if a["role"] == "Administrator")
    except (OSError, ValueError, KeyError, IndexError, StopIteration):
        return [("signin", FAIL, "the credentials file is unreadable or has no hospital Administrator")]
    seed = _load("geper_onboarding_demo_seed", REPO / "scripts" / "onboarding_demo_seed.py")
    client, auth = seed.Http(tenant), seed.Authenticator()
    status, _ = client.call(
        "POST",
        "/auth/login",
        {"email": admin["email"], "org_id": hospital["org_id"], "password": admin["password"], "totp_code": lambda: auth.code(admin["totp_secret"])},
        throttled=True,
    )
    if status != 204:
        hint = " (403: is 127.0.0.1/32 or 172.30.80.1/32 in CLINICAL_STAFF_SETUP_NETWORKS?)" if status == 403 else ""
        return [("signin.login", FAIL, f"POST /auth/login -> {status}{hint}")]
    me_status, me = client.call("GET", "/auth/me")
    out_status, _ = client.call("POST", "/auth/logout", {})
    ok = me_status == 200 and isinstance(me, dict)
    return [
        ("signin.login", PASS, "the demo Administrator signed in with password and authenticator code"),
        ("signin.me", PASS if ok else FAIL, f"GET /auth/me -> {me_status}"),
        ("signin.logout", PASS if out_status == 204 else WARN, f"POST /auth/logout -> {out_status}"),
    ]


def check_mail(run: Runner, mail_to: Optional[str]) -> List[Result]:
    argv = COMPOSE + ["run", "--rm", "--no-deps", "-T", "--entrypoint", "docker-entrypoint.sh", "clinical-api", "python", "-m", "clinical.smtp_check"]
    if mail_to:
        argv += ["--send-to", mail_to]
    code, text = run(argv, 180)
    lines = [ln for ln in text.splitlines() if ln[:5] in ("PASS ", "FAIL ", "OFF  ", "INFO ")]
    detail = "; ".join(ln.strip() for ln in lines[-3:]) or f"exit {code}"
    if code == 0:
        return [("mail", PASS, detail)]
    if code == 2:
        return [("mail", WARN, "mail is off: sign-in codes and support emails are not sent (" + detail + ")")]
    return [("mail", FAIL, detail)]


def check_support(run: Runner) -> List[Result]:
    argv = COMPOSE + ["exec", "-T", "clinical-platform", "python", "-m", "clinical.support_exchange", "check"]
    code, text = run(argv, 60)
    lines = [ln for ln in text.splitlines() if ln[:5] in ("PASS ", "FAIL ", "OFF  ")]
    detail = "; ".join(ln.strip() for ln in lines[-2:]) or f"exit {code}"
    if code == 0:
        return [("support", PASS, detail)]
    if code == 2:
        return [("support", WARN, "the support signing key is off: offline hospitals' ticket files cannot be imported (" + detail + ")")]
    return [("support", FAIL, detail)]


def check_s3(run: Runner, env: Dict[str, str], enabled: bool) -> List[Result]:
    if not enabled:
        return [("s3", SKIP, "pass --s3-write to write throw-away locked objects to the DEMO report bucket")]
    bucket, region = env.get("CLINICAL_ARTIFACT_S3_BUCKET", ""), env.get("CLINICAL_ARTIFACT_S3_REGION", "ap-south-1")
    mode, prefix = env.get("CLINICAL_ARTIFACT_LOCK_MODE", ""), env.get("CLINICAL_ARTIFACT_S3_PREFIX", "")
    if not bucket or "<" in bucket or mode not in ("GOVERNANCE", "COMPLIANCE"):
        return [("s3", FAIL, "CLINICAL_ARTIFACT_S3_BUCKET and CLINICAL_ARTIFACT_LOCK_MODE must be set in .env.aws")]
    if mode == "COMPLIANCE":
        return [("s3", FAIL, "refused: the report bucket is in COMPLIANCE mode; run the contract by hand against a disposable bucket")]
    # The clinical image carries boto3; the checkout is mounted read-only; credentials come from the instance role via the metadata
    # service, which a container reaches only when the instance's metadata hop limit is 2 (docs/AWS_DEPLOYMENT.md, step 4).
    argv = COMPOSE + [
        "run", "--rm", "--no-deps", "-T", "--entrypoint", "python",
        "-v", f"{REPO}:/repo:ro", "-w", "/repo",
        "clinical-api", "-I", "/repo/scripts/run_artifact_store_contract.py", "contract",
        "--bucket", bucket, "--region", region, "--lock-mode", mode, "--confirm-disposable-bucket", bucket, "--retention-days", "1",
    ]
    if prefix:
        argv += ["--prefix", prefix]
    code, text = run(argv, 600)
    tail = "; ".join(ln.strip() for ln in text.strip().splitlines()[-2:])
    if code == 0:
        return [("s3", PASS, f"write, read-back, retention and legal-hold contract passed on {bucket} ({mode})")]
    if code == 4:
        return [("s3", WARN, "passed with UNKNOWN items: " + tail[:200])]
    return [("s3", FAIL, f"exit {code}: " + tail[:200] + (" (no credentials? set the instance metadata hop limit to 2)" if "Credential" in text else ""))]


def check_analysis(run: Runner, enabled: bool, timeout: int) -> List[Result]:
    if not enabled:
        return [("analysis", SKIP, "pass --analysis to run the engine once on the synthetic test VCF")]
    argv = COMPOSE + [
        "run", "--rm", "--no-deps", "-T", "processing-worker",
        "python", "main.py", "--vcf", TEST_VCF, "--output-dir", "/tmp/geper-smoke", "--ai-only",
    ]
    code, text = run(argv, timeout)
    if code == 0:
        return [("analysis", PASS, f"the engine finished on {TEST_VCF.rsplit('/', 1)[-1]} (synthetic)")]
    tail = "; ".join(ln.strip() for ln in text.strip().splitlines()[-3:])
    return [("analysis", FAIL, f"exit {code}: {tail[:240]}")]


def read_env_file(path: Path) -> Dict[str, str]:
    env: Dict[str, str] = {}
    if not path.is_file():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    return env


def run_all(args: argparse.Namespace, fetch: Fetch = http_fetch, run: Runner = run_command) -> List[Result]:
    env = read_env_file(Path(args.env_file))
    results: List[Result] = []
    results += check_site(args.public_host, fetch)
    results += check_staff(args.public_host, fetch)
    results += check_ready(fetch)
    results += check_containers(run)
    results += check_signin(args.credentials)
    results += check_mail(run, args.mail_to)
    results += check_support(run)
    results += check_s3(run, env, args.s3_write)
    results += check_analysis(run, args.analysis, args.analysis_timeout)
    return results


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="aws_smoke_test.py", description="Post-deploy smoke test of GEPER on one AWS host.")
    p.add_argument("--public-host", required=True, help="GEPER_PUBLIC_HOST, e.g. demo.geper.in (no scheme)")
    p.add_argument("--env-file", default=str(REPO / ".env.aws"))
    p.add_argument("--credentials", default=None, help="the demo credentials file written by deployment/aws/demo-setup.sh")
    p.add_argument("--mail-to", default=None, help="send ONE test email to this address (default: connect and log in only)")
    p.add_argument("--s3-write", action="store_true", help="write throw-away locked objects to the (demo) report bucket")
    p.add_argument("--analysis", action="store_true", help="run the engine once on the synthetic test VCF")
    p.add_argument("--analysis-timeout", type=int, default=3600)
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    host = args.public_host.strip().lower()
    if not host or "/" in host or ":" in host or " " in host:
        print("aws_smoke_test: --public-host is a bare host name, like demo.geper.in", file=sys.stderr)
        return 2
    args.public_host = host
    results = run_all(args)
    if args.json:
        print(json.dumps([{"check": n, "status": s, "detail": d} for n, s, d in results], indent=2))
    else:
        for name, status, detail in results:
            print(f"{status:<5} {name:<36} {detail}")
    failed = [r for r in results if r[1] == FAIL]
    if not args.json:
        print(f"\n{len(results)} checks: {len(failed)} failed, {sum(r[1] == WARN for r in results)} warnings, {sum(r[1] == SKIP for r in results)} skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
