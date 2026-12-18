"""
The AWS deployment files (docs/AWS_DEPLOYMENT.md): the one-host overlay, the Soma overlay and its proxy routes, the env template, the
policy renderer, the smoke test and the helper scripts. No database, no Docker, no AWS: files are parsed, scripts run with stand-ins.
CI's deployment-files job additionally renders the overlays with `docker compose config` and runs the real proxy with the Soma routes.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
AWS = REPO / "deployment" / "aws"


def _load(name):
    return yaml.safe_load((REPO / name).read_text(encoding="utf-8"))


def _module(name, path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── docker-compose.aws.yml ───────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_engine_workers_and_the_sender_reach_the_clinical_database_network():
    services = _load("docker-compose.aws.yml")["services"]
    for name in ("processing-worker", "processing-retry-worker", "analysis-request-sender"):
        assert "db" in services[name]["networks"], name
        assert "default" in services[name]["networks"], name


def test_the_sender_is_hardened_like_the_processing_workers_and_has_limits():
    sender = _load("docker-compose.aws.yml")["services"]["analysis-request-sender"]
    assert sender["command"] == ["python", "-m", "api.analysis_request_sender"]
    assert sender["read_only"] is True
    assert sender["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in sender["security_opt"]
    assert sender["user"].startswith("${GEPER_UID:-10002}")
    for key in ("mem_limit", "memswap_limit", "cpus", "pids_limit"):
        assert sender.get(key), key
    assert sender["mem_limit"] == sender["memswap_limit"]
    assert "ports" not in sender and "privileged" not in sender
    env = sender["environment"]
    assert env["CLINICAL_WORKER_DSN_FILE"] == "/run/secrets/clinical_worker_dsn"
    assert env["ANALYSIS_SENDER_API_KEYS_FILE"] == "/run/secrets/analysis_sender_api_keys"
    assert ":?" in env["GEPER_ANALYSIS_SENDER_DATA_CLASS"], "the data class must be stated, never defaulted"
    assert not any(re.search(r"DSN|PASSWORD|SECRET", k) and not k.endswith("_FILE") for k in env), (
        "credentials are files only"
    )


def test_the_overlay_publishes_no_port_and_passes_mail_as_a_file_secret():
    compose = _load("docker-compose.aws.yml")
    assert not any("ports" in spec for spec in compose["services"].values())
    for name in ("clinical-api", "clinical-platform"):
        spec = compose["services"][name]
        assert "clinical_smtp_password" in spec["secrets"]
        assert spec["environment"]["CLINICAL_SMTP_PASSWORD_FILE"] == "/run/secrets/clinical_smtp_password"
        assert "CLINICAL_SMTP_PASSWORD" not in spec["environment"]
        assert ":?" in spec["environment"]["CLINICAL_DEPLOYMENT_ENVIRONMENT"]
    assert set(compose["secrets"]) == {
        "clinical_smtp_password",
        "analysis_sender_api_keys",
        "clinical_support_exchange_master_key",
    }


def test_the_platform_service_gets_the_support_signing_key_as_a_file_and_a_writable_inbox_volume():
    compose = _load("docker-compose.aws.yml")
    platform = compose["services"]["clinical-platform"]
    env = platform["environment"]
    assert env["CLINICAL_SUPPORT_EXCHANGE_MASTER_KEY_FILE"] == "/run/secrets/clinical_support_exchange_master_key"
    assert "CLINICAL_SUPPORT_EXCHANGE_MASTER_KEY" not in env, "the master key is a file secret only"
    assert "clinical_support_exchange_master_key" in platform["secrets"]
    assert env["CLINICAL_SUPPORT_LINK_INBOX"] == "/var/lib/clinical/support-link"
    assert "clinical-support-link:/var/lib/clinical/support-link" in platform["volumes"]
    assert "clinical-support-link" in compose["volumes"]
    # The hospitals' side key never sits on GEPER's servers, and the API (hospital acts) needs no master key.
    api = compose["services"]["clinical-api"]
    assert not any("SUPPORT_EXCHANGE" in k for k in api["environment"])
    assert "clinical_support_exchange_master_key" not in api["secrets"]


def test_the_image_creates_the_support_inbox_owned_by_the_service_user():
    dockerfile = (REPO / "clinical" / "Dockerfile.slim").read_text(encoding="utf-8")
    assert "install -d -m 0750 -o 10001 -g 10001 /var/lib/clinical /var/lib/clinical/support-link" in dockerfile


def test_the_hospital_site_overlay_needs_a_stated_mode_and_carries_only_the_hospital_key():
    compose = _load("docker-compose.clinical.support-onsite.yml")
    assert set(compose["services"]) == {"clinical-api"}
    api = compose["services"]["clinical-api"]
    env = api["environment"]
    assert ":?" in env["CLINICAL_SUPPORT_TICKETS"], (
        "a hospital site must state offline, link or off; it never falls back to on"
    )
    assert env["CLINICAL_SUPPORT_EXCHANGE_KEY_FILE"] == "/run/secrets/clinical_support_exchange_key"
    assert api["secrets"] == ["clinical_support_exchange_key"]
    assert set(compose["secrets"]) == {"clinical_support_exchange_key"}
    assert not any("SMTP" in k or "MASTER" in k for k in env), "a hospital site holds no mail login and no master key"
    assert "ports" not in api and "volumes" not in api


def test_the_sender_health_check_reads_the_file_the_sender_writes():
    sender_source = (REPO / "geper" / "api" / "analysis_request_sender.py").read_text(encoding="utf-8")
    assert 'heartbeat_path("analysis_request_sender")' in sender_source
    health = " ".join(_load("docker-compose.aws.yml")["services"]["analysis-request-sender"]["healthcheck"]["test"])
    assert "/tmp/geper-analysis_request_sender.heartbeat" in health


# ── Soma ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_base_proxy_includes_optional_extra_routes_before_the_api_catch_all():
    text = (REPO / "deployment" / "staff-portal" / "templates" / "staff-portal.conf.template").read_text(
        encoding="utf-8"
    )
    include = text.index("include /etc/nginx/extra/*.inc;")
    assert include < text.rindex("location / {"), "inside the https server, before the catch-all to the API"


def test_the_soma_overlay_mounts_the_routes_and_aliases_the_public_host_on_the_edge_network():
    compose = _load("docker-compose.aws.soma.yml")
    proxy = compose["services"]["staff-portal-proxy"]
    assert "./deployment/aws/nginx-soma:/etc/nginx/extra:ro" in proxy["volumes"]
    assert proxy["networks"]["edge"]["aliases"] == ["${GEPER_PUBLIC_HOST:?set GEPER_PUBLIC_HOST}"]
    assert compose["networks"]["edge"]["external"] is True


def test_the_soma_routes_are_exactly_somas_paths_and_overwrite_the_forwarded_address():
    routes = (AWS / "nginx-soma" / "soma-locations.inc").read_text(encoding="utf-8")
    shared = (AWS / "nginx-soma" / "soma-proxy.inc.part").read_text(encoding="utf-8")
    assert "location = /soma {" in routes and "location ~ ^/(api|static|ext)/ {" in routes
    assert "resolver 127.0.0.11" in routes and "set $soma_upstream http://soma-web:8765;" in routes
    assert routes.count("include /etc/nginx/conf.d/security-headers.inc;") == 2
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in shared
    assert "$proxy_add_x_forwarded_for" not in shared
    # Soma's paths are not the clinical API's.
    api_paths = json.loads((REPO / "docs" / "api" / "clinical-openapi.json").read_text(encoding="utf-8"))["paths"]
    assert not [p for p in api_paths if re.match(r"^/(soma|api|static|ext)(/|$)", p)]
    # The shared part is not picked up by the *.inc glob on its own.
    assert not (AWS / "nginx-soma" / "soma-proxy.inc.part").name.endswith(".inc")


# ── .env.aws.example ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def _env_example():
    pairs = {}
    for line in (REPO / ".env.aws.example").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            pairs[key] = value
    return pairs


def test_the_env_template_holds_no_secret_value():
    env = _env_example()
    for key, value in env.items():
        if re.search(r"PASSWORD|DSN|SECRET_KEY|TOKEN", key):
            pytest.fail(f"{key} must be a file secret, not in the env template")
    assert env["GEPER_NCBI_API_KEY"] == ""
    assert env["GEPER_API_KEYS"].startswith("unused-until-demo-setup:")


def test_the_env_template_sets_every_required_variable_of_the_aws_files():
    env = _env_example()
    required = set()
    for name in ("docker-compose.aws.yml", "docker-compose.processing.yml", "docker-compose.clinical.staff-portal.yml"):
        required |= set(re.findall(r"\$\{([A-Z0-9_]+):\?", (REPO / name).read_text(encoding="utf-8")))
    missing = sorted(required - set(env) - {"VAR"})  # VAR: a comment in docker-compose.processing.yml
    assert not missing, missing


def test_the_env_template_is_the_synthetic_demo_and_stays_out_of_production():
    env = _env_example()
    assert env["CLINICAL_DEPLOYMENT_ENVIRONMENT"] == "test"
    assert env["CLINICAL_PATIENT_REPORT_ALLOW_SYNTHETIC_DATA"] == "1"
    assert env["GEPER_ANALYSIS_SENDER_DATA_CLASS"] == "synthetic"
    assert env["CLINICAL_ARTIFACT_LOCK_MODE"] == "GOVERNANCE"
    assert env["CLINICAL_ARTIFACT_S3_REGION"] == "ap-south-1" and env["AWS_DEFAULT_REGION"] == "ap-south-1"
    from clinical import deployment_environment as de

    assert de.configuration_problem.__module__  # the module exists; its own tests cover the refusal in production


def test_git_ignores_the_real_env_file_but_not_the_template():
    ignored = subprocess.run(["git", "check-ignore", "-q", ".env.aws"], cwd=REPO)
    kept = subprocess.run(["git", "check-ignore", "-q", ".env.aws.example"], cwd=REPO)
    assert ignored.returncode == 0 and kept.returncode == 1


# ── render_policies.py ───────────────────────────────────────────────────────────────────────────────────────────────────────

RENDER = [
    sys.executable,
    "-I",
    str(AWS / "render_policies.py"),
    "--account-id",
    "123456789012",
    "--bucket",
    "geper-demo-reports-ap-south-1-123456789012",
    "--lock-mode",
    "GOVERNANCE",
    "--kms-key-arn",
    "arn:aws:kms:ap-south-1:123456789012:key/abcd-1234",
    "--admin-principal-arn",
    "arn:aws:iam::123456789012:role/Admin",
    "--backup-bucket",
    "geper-demo-backups-ap-south-1-123456789012",
]


def test_the_rendered_policies_have_no_placeholder_and_the_host_can_never_delete(tmp_path):
    out = tmp_path / "p"
    done = subprocess.run(RENDER + ["--out", str(out)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    names = sorted(p.name for p in out.iterdir())
    assert names == [
        "auditor_doctor_policy.json",
        "bucket_policy.json",
        "host_role_policy.json",
        "host_role_trust.json",
        "kms_key_policy.json",
    ]
    for path in out.iterdir():
        text = path.read_text()
        assert "REPLACE_" not in text
        json.loads(text)
    host = json.loads((out / "host_role_policy.json").read_text())
    allowed = [
        a
        for s in host["Statement"]
        if s["Effect"] == "Allow"
        for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    ]
    assert not [a for a in allowed if "Delete" in a or "Bypass" in a or a.endswith("*")]
    denied = {a for s in host["Statement"] if s["Effect"] == "Deny" for a in s["Action"]}
    assert {"s3:DeleteObjectVersion", "s3:BypassGovernanceRetention"} <= denied
    secrets_read = next(s for s in host["Statement"] if s.get("Sid") == "ReadOnlyTheGeperSecrets")
    assert secrets_read["Resource"].endswith(":secret:geper/demo/*")
    assert "/geper/final/*" in json.dumps(host)
    trust = json.loads((out / "host_role_trust.json").read_text())
    assert trust["Statement"][0]["Principal"] == {"Service": "ec2.amazonaws.com"}


def test_the_renderer_refuses_bad_input_and_never_overwrites(tmp_path):
    bad = list(RENDER)
    bad[bad.index("GOVERNANCE")] = "NONE"
    assert subprocess.run(bad + ["--out", str(tmp_path / "a")], capture_output=True).returncode == 1
    wrong_key = [a.replace("ap-south-1:123456789012:key", "us-east-1:123456789012:key") for a in RENDER]
    assert subprocess.run(wrong_key + ["--out", str(tmp_path / "b")], capture_output=True).returncode == 1
    (tmp_path / "c").mkdir()
    assert subprocess.run(RENDER + ["--out", str(tmp_path / "c")], capture_output=True).returncode == 1
    assert not any((tmp_path / "c").iterdir())


def test_an_empty_prefix_removes_the_prefix_segment(tmp_path):
    out = tmp_path / "p"
    assert subprocess.run(RENDER + ["--prefix", "", "--out", str(out)], capture_output=True).returncode == 0
    text = (out / "host_role_policy.json").read_text()
    assert "123456789012/final/*" in text and "//" not in text.replace("https://", "")


# ── aws_smoke_test.py ────────────────────────────────────────────────────────────────────────────────────────────────────────

smoke = _module("geper_aws_smoke_test", REPO / "scripts" / "aws_smoke_test.py")

GOOD_HEADERS = {
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "strict-transport-security": "max-age=31536000",
    "x-frame-options": "DENY",
    "content-type": "text/html",
}


def good_fetch(url):
    if url.endswith("/healthz"):
        return 200, GOOD_HEADERS, b'{"status":"alive"}'
    if url.endswith("/readyz"):
        return 200, GOOD_HEADERS, b'{"status":"ready","database":"ok","schema":"ok"}'
    if url.endswith("/auth/me"):
        return 401, GOOD_HEADERS, b'{"detail":"Not authenticated"}'
    if url.endswith("/staff/"):
        return 200, GOOD_HEADERS, b"<!doctype html><title>Staff</title>"
    return 404, GOOD_HEADERS, b""


def make_runner(codes=None):
    codes = codes or {}
    calls = []

    def run(argv, timeout):
        calls.append(list(argv))
        joined = " ".join(argv)
        if " ps " in joined:
            rows = [
                {"Service": s, "State": "running", "Health": "healthy" if "worker" in s else ""}
                for s in smoke.LONG_RUNNING
            ]
            return 0, "\n".join(json.dumps(r) for r in rows)
        for marker, result in codes.items():
            if marker in joined:
                return result
        return 0, "PASS  login\nINFO  dry run: no message was sent"

    run.calls = calls
    return run


def _args(tmp_path, **over):
    env = tmp_path / ".env.aws"
    env.write_text(
        "CLINICAL_ARTIFACT_S3_BUCKET=geper-demo-reports\nCLINICAL_ARTIFACT_LOCK_MODE=GOVERNANCE\nCLINICAL_ARTIFACT_S3_PREFIX=geper\n"
    )
    import argparse

    values = dict(
        public_host="demo.example.invalid",
        env_file=str(env),
        credentials=None,
        mail_to=None,
        s3_write=False,
        analysis=False,
        analysis_timeout=60,
        json=False,
    )
    values.update(over)
    return argparse.Namespace(**values)


def test_a_healthy_host_passes_and_the_opt_in_checks_skip(tmp_path):
    run = make_runner()
    results = smoke.run_all(_args(tmp_path), fetch=good_fetch, run=run)
    statuses = {name: status for name, status, _ in results}
    assert not [r for r in results if r[1] == smoke.FAIL], results
    assert statuses["signin"] == statuses["s3"] == statuses["analysis"] == smoke.SKIP
    assert statuses["mail"] == smoke.PASS and statuses["staff.portal"] == smoke.PASS
    mail = next(c for c in run.calls if "clinical.smtp_check" in c)
    assert "--send-to" not in mail, "the default mail check sends nothing"


def test_failures_are_reported_by_name(tmp_path):
    def fetch(url):
        if "127.0.0.1:8100" in url:
            return 503, {}, b'{"status":"not ready","reason":"disk_low:store"}'
        return good_fetch(url)

    run = make_runner({"clinical.smtp_check": (2, "OFF   mail is not configured")})
    results = {n: (s, d) for n, s, d in smoke.run_all(_args(tmp_path), fetch=fetch, run=run)}
    assert results["ready.engine_api"][0] == smoke.FAIL and "disk_low" in results["ready.engine_api"][1]
    assert results["mail"][0] == smoke.WARN


def test_the_support_check_runs_in_the_running_platform_service_and_an_off_key_is_a_warning(tmp_path):
    run = make_runner()
    results = {n: s for n, s, _ in smoke.run_all(_args(tmp_path), fetch=good_fetch, run=run)}
    assert results["support"] == smoke.PASS
    check = next(c for c in run.calls if "clinical.support_exchange" in c)
    assert check[check.index("exec") + 2] == "clinical-platform" and check[-1] == "check"
    off = {
        n: s
        for n, s, _ in smoke.run_all(
            _args(tmp_path),
            fetch=good_fetch,
            run=make_runner({"clinical.support_exchange": (2, "OFF  the support signing key is not set up")}),
        )
    }
    assert off["support"] == smoke.WARN
    broken = smoke.check_support(
        make_runner({"clinical.support_exchange": (1, "FAIL the support inbox /x cannot be written")})
    )
    assert broken[0][1] == smoke.FAIL and "cannot be written" in broken[0][2]


def test_s3_write_is_opt_in_runs_the_contract_in_the_clinical_image_and_refuses_compliance(tmp_path):
    run = make_runner()
    results = {n: s for n, s, _ in smoke.run_all(_args(tmp_path, s3_write=True), fetch=good_fetch, run=run)}
    assert results["s3"] == smoke.PASS
    contract = next(c for c in run.calls if "run_artifact_store_contract.py" in " ".join(c))
    assert (
        "contract" in contract
        and "--retention-days" in contract
        and contract[contract.index("--retention-days") + 1] == "1"
    )
    assert contract[contract.index("--confirm-disposable-bucket") + 1] == "geper-demo-reports"
    env = tmp_path / ".env.aws"
    env.write_text("CLINICAL_ARTIFACT_S3_BUCKET=b\nCLINICAL_ARTIFACT_LOCK_MODE=COMPLIANCE\n")
    out = smoke.check_s3(make_runner(), smoke.read_env_file(env), True)
    assert out[0][1] == smoke.FAIL and "COMPLIANCE" in out[0][2]


def test_the_analysis_runs_the_engine_on_the_synthetic_vcf(tmp_path):
    run = make_runner()
    results = {n: s for n, s, _ in smoke.run_all(_args(tmp_path, analysis=True), fetch=good_fetch, run=run)}
    assert results["analysis"] == smoke.PASS
    engine = next(c for c in run.calls if "main.py" in c)
    assert smoke.TEST_VCF in engine and "processing-worker" in engine
    assert (REPO / "geper" / "test_data" / "nuclear_test.vcf").is_file()


def test_an_unhealthy_or_missing_container_fails(tmp_path):
    def run(argv, timeout):
        rows = [{"Service": "clinical-api", "State": "running", "Health": "unhealthy"}]
        return 0, json.dumps(rows)

    out = {n: s for n, s, _ in smoke.check_containers(run)}
    assert out["containers.clinical-api"] == smoke.FAIL
    assert out["containers.analysis-request-sender"] == smoke.FAIL


def test_the_smoke_test_refuses_a_url_for_the_host():
    assert smoke.main(["--public-host", "https://demo.example.invalid"]) == 2


# ── the shell helpers ────────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "script", sorted(p.name for p in AWS.glob("*.sh")) + ["../../soma-chatbot/deploy/fetch-voice-models.sh"]
)
def test_every_helper_is_strict_bash_and_parses(script):
    path = (AWS / script).resolve()
    text = path.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash") and "set -euo pipefail" in text
    assert subprocess.run(["bash", "-n", str(path)]).returncode == 0
    assert os.access(path, os.X_OK), f"{path.name} is not executable"


def test_the_compose_wrapper_refuses_without_its_env_file(tmp_path):
    done = subprocess.run(
        ["bash", str(AWS / "geper-compose.sh"), "ps"],
        env=dict(os.environ, GEPER_ENV_FILE=str(tmp_path / "none")),
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2 and "missing" in done.stderr


@pytest.mark.parametrize(
    "line",
    [
        "CLINICAL_DEPLOYMENT_ENVIRONMENT=production",
        "CLINICAL_PATIENT_REPORT_ALLOW_SYNTHETIC_DATA=",
        "GEPER_ANALYSIS_SENDER_DATA_CLASS=patient",
    ],
)
def test_the_demo_setup_refuses_anything_but_the_synthetic_demo(tmp_path, line):
    env = (REPO / ".env.aws.example").read_text(encoding="utf-8")
    key = line.split("=", 1)[0]
    env = re.sub(rf"(?m)^{key}=.*$", line, env)
    path = tmp_path / ".env.aws"
    path.write_text(env)
    done = subprocess.run(
        ["bash", str(AWS / "demo-setup.sh"), "ops@example.invalid"],
        env=dict(os.environ, GEPER_ENV_FILE=str(path)),
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2 and key in done.stderr


def test_the_voice_models_are_pinned_to_a_resolved_commit_and_recorded():
    text = (REPO / "soma-chatbot" / "deploy" / "fetch-voice-models.sh").read_text(encoding="utf-8")
    assert "Systran/faster-whisper-large-v3" in text and "ResembleAI/chatterbox" in text
    assert "/resolve/$commit/" in text and "MANIFEST.txt" in text and "sha256sum" in text
    for name in ("ve.pt", "t3_mtl23ls_v2.safetensors", "s3gen.pt", "grapheme_mtl_merged_expanded_v1.json"):
        assert name in text


def test_the_host_can_clean_up_a_failed_backup_upload(tmp_path):
    """backup.sh streams the dump, so the CLI uploads it in parts; a failed stream must not leave billable orphans."""
    out = tmp_path / "abort"
    assert subprocess.run(RENDER + ["--out", str(out)], capture_output=True).returncode == 0
    policy = json.loads((out / "host_role_policy.json").read_text())
    allowed = {
        (a, st["Resource"])
        for st in policy["Statement"]
        if st["Effect"] == "Allow"
        for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"])
    }
    aborts = {resource for action, resource in allowed if action == "s3:AbortMultipartUpload"}
    assert len(aborts) == 1 and aborts.pop().endswith("-backups-ap-south-1-123456789012/db/*"), aborts
    # Tidying up an unfinished upload is not reading or removing a stored backup: those stay denied.
    denied = {
        a
        for st in policy["Statement"]
        if st["Effect"] == "Deny" and "backups" in str(st["Resource"])
        for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"])
    }
    assert {"s3:GetObject", "s3:DeleteObject", "s3:DeleteObjectVersion"} <= denied


def test_the_backups_bucket_sweeps_up_unfinished_uploads():
    """The backstop for a part the host never got to abort (a dead instance), so they cannot accumulate silently."""
    guide = (REPO / "docs" / "AWS_DEPLOYMENT.md").read_text(encoding="utf-8")
    rules = [
        json.loads(m)["Rules"] for m in re.findall(r"put-bucket-lifecycle-configuration[^']*'([^']+)'", guide, re.S)
    ]
    assert rules, "the guide no longer sets a lifecycle configuration on the backups bucket"
    aborts = [
        r["AbortIncompleteMultipartUpload"] for rule in rules for r in rule if "AbortIncompleteMultipartUpload" in r
    ]
    assert aborts and all(isinstance(a["DaysAfterInitiation"], int) and a["DaysAfterInitiation"] > 0 for a in aborts), (
        aborts
    )


def test_the_compose_wrapper_refuses_soma_without_its_network(tmp_path):
    """Compose would say "declared as external, but could not be found", which reads like a fault in this repository."""
    env = tmp_path / "with-soma.env"
    text = (REPO / ".env.aws.example").read_text(encoding="utf-8")
    text = re.sub(r"^GEPER_WITH_SOMA=.*$", "GEPER_WITH_SOMA=1", text, flags=re.M)
    text = re.sub(r"^SOMA_EDGE_NETWORK=.*$", "SOMA_EDGE_NETWORK=geper-edge-absent-for-this-test", text, flags=re.M)
    env.write_text(text, encoding="utf-8")
    done = subprocess.run(
        ["bash", str(AWS / "geper-compose.sh"), "ps"],
        env=dict(os.environ, GEPER_ENV_FILE=str(env)),
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2, done.stdout + done.stderr
    assert "geper-edge-absent-for-this-test" in done.stderr and "does not exist" in done.stderr
    assert "GEPER_WITH_SOMA=0" in done.stderr, "the message must say how to run without Soma"
