#!/usr/bin/env python3
"""Versioned integrity manifest of the GEPER ENGINEERING HANDOFF PACKAGE (read-only, standard library only).

The package is the set of documents, runbooks, packages, scripts and security-relevant sources an external reviewer
(independent security assessor, hospital DBA, Legal/Privacy, Clinical) is handed. This tool lists every file with its
SHA-256 in a deterministic ``sha256sum`` format file, grouped by the part of the package it belongs to, and verifies a
tree against such a file.

WHAT THIS IS NOT: a signed release or publisher authentication. Whoever can edit the tree can regenerate the manifest. It
tells a reviewer that the tree they hold is byte-for-byte the tree the manifest was produced from. Do not freeze a package
while its contents are still changing: generate only after the last edit, verify immediately, hand over both.

Usage:
    python scripts/build_handoff_manifest.py generate --version NAME [--root DIR] --out FILE
    python scripts/build_handoff_manifest.py verify   [--root DIR] --manifest FILE
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

#: part of the package -> glob patterns relative to the root
PARTS: dict[str, tuple[str, ...]] = {
    "A frozen migrations, rollbacks and schema": (
        "clinical/migrations/*.sql",
        "clinical/migrations_rollback/*.sql",
        "clinical/schema.sql",
        "clinical/migrate.py",
        "clinical/migration_preflight.py",
        "scripts/build_staged_migration_package.py",
    ),
    "B security architecture, threat model, tenant-isolation evidence, assessor package": (
        "docs/review/DATA11_*.md",
        "docs/review/SECURITY_REVIEW_2026-11-28.md",
        "docs/review/B11_BOUND_ROLE_SUITE_COVERAGE.md",
        "clinical/tests/test_verify_data11_*.py",
        "clinical/tests/verify_data11_support.py",
        "clinical/tests/test_b11_*.py",
        "clinical/tests/bound_*.py",
    ),
    "C verification reports and trackers": (
        "docs/review/FINAL_*.md",
        "docs/review/CLOSURE_*.md",
        "docs/review/APPROVAL_TRACKER.md",
        "docs/review/EXTERNAL_ONLY_REQUIREMENTS.md",
        "docs/review/FINAL_INTERNAL_CLOSURE_REPORT.md",
        "docs/review/FOUNDER_DECISION_BRIEFS_FINAL.md",
        "docs/review/INFRASTRUCTURE_VERIFICATION_REPORT.md",
        "docs/review/STORAGE_BACKUP_COMPATIBILITY_VERIFICATION.md",
        "docs/review/VF16_NONROOT_PROCESSING_VERIFICATION.md",
        "docs/review/PGBOUNCER_VERIFICATION.md",
        "GEPER_BACKEND_MASTER_REGISTER.md",
        "GEPER_DECISION_RECONCILIATION.md",
        "GEPER_BACKEND_STABILIZATION_REPORT.md",
    ),
    "D model and resource provenance": (
        "docs/review/PIPE12_*.md",
        "docs/review/MODEL_LICENCE_REVIEW_FOR_LEGAL.md",
        "geper/pipeline/checkpoint_manifest.json",
        "geper/pipeline/checkpoint_integrity.py",
        "geper/requirements-model-stack.in",
        "geper/requirements-model-stack.lock",
        "kim_pipeline/pipeline/ai/model_manifest.json",
        "scripts/pipe12_rederive_manifest.py",
        "scripts/pipe12_lock_survey.py",
    ),
    "E container hardening, CI readiness, deployment files": (
        "docs/review/CI_READINESS_PACKAGE.md",
        "docs/review/DEPLOYMENT_PACKAGE_SHA256.txt",
        "docker-compose*.yml",
        "Dockerfile*",
        "clinical/Dockerfile*",
        ".github/workflows/*.yml",
        ".gitleaksignore",
        "scripts/deployment_package_manifest.py",
    ),
    "F storage, Object Lock, disaster recovery": (
        "docs/review/S3_OBJECT_LOCK_VERIFICATION_PLAN.md",
        "docs/review/DISASTER_RECOVERY_RUNBOOK.md",
        "docs/review/s3/*",
        "scripts/dr_verify_artifacts.py",
        "scripts/dr_drill.py",
        "scripts/run_artifact_store_contract.py",
    ),
    "G hospital DBA, proxy/SSO, infrastructure and staging": (
        "docs/review/HOSPITAL_*.md",
        "docs/review/B4_STAGED_MIGRATION_PACKAGE.md",
        "docs/review/MIGRATION_0014_0017_DBA_RUNBOOK.md",
        "docs/review/pgbouncer/*",
        "scripts/managed_pg_preflight.py",
        "scripts/staging_smoke_checks.py",
    ),
    "H clinical validation, Legal/Privacy and Clinical decision registers": (
        "docs/review/CLINICAL_VALIDATION_PROTOCOL.md",
        "docs/review/CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md",
        "docs/review/B1_RPT10_DECISION_PACKAGE.md",
        "docs/review/B5_LEGAL_PRIVACY_DECISION_REGISTER.md",
        "docs/review/B6_CLINICAL_DECISION_REGISTER.md",
        "docs/review/b6_pipe08_comparison/*",
    ),
    # added at the final freeze (the onboarding workstream, the B1 replacement harness and the CI exclusion were built after Parts A-H were defined)
    "I hospital onboarding backend: platform plane, tenant surface, tests, documents, validation scripts": (
        "clinical/platform_*.py",
        "clinical/onboarding_endpoints.py",
        "clinical/route_classes.py",
        "clinical/auth_endpoints.py",
        "clinical/admin_endpoints.py",
        "clinical/credential_endpoints.py",
        "clinical/app.py",
        "clinical/data_access.py",
        "clinical/bootstrap.py",
        "clinical/tenancy.py",
        "clinical/maintenance.py",
        "clinical/provision.py",
        "clinical/password_policy.py",
        "clinical/docker-entrypoint.sh",
        "clinical/tests/test_onb_*.py",
        "clinical/tests/test_onb[0-9]*.py",
        "geper/tests/test_onb87_*.py",
        "geper/models/hyenadna.py",
        "clinical/tests/onb_*.py",
        "clinical/tests/platform_support.py",
        "docs/onboarding/*.md",
        "docs/review/ONBOARDING_DESIGN.md",
        "docs/CLINICAL_DEPLOYMENT.md",
        "docs/DEPLOYMENT_SECURITY_HEADERS.md",
        "scripts/compose_validation/*",
        "scripts/onboarding_demo_seed.py",
        "scripts/clinical-secrets.sh",
        ".env.clinical.example",
        "mypy.ini",
        "mypy-wide.ini",
    ),
    "J B1 replacement harness, CI id exclusion and the eight protected C3 files (byte-identical to the baseline)": (
        "geper/tests/c3_platform_identity_driver.py",
        "geper/tests/test_c3_ci_exclusion_guard.py",
        "geper/tests/test_b1_rpt10_*.py",
        "geper/api/tests/test_c3_grch37_full_engine_platform_identity.py",
        "docs/review/C3_*.md",
        "geper/tests/test_c3_grch37_full_engine.py",
        "geper/tests/c3_grch37_replay.py",
        "geper/tests/c3_grch37_full_engine_driver.py",
        "geper/PS1_PM5_ASSEMBLY_IDENTITY.md",
        "geper/tests/fixtures/c3_grch37_brca1_capture/*",
    ),
}
EXCLUDE_PARTS = {"__pycache__", ".git", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
HEADER = (
    "# GEPER engineering handoff package integrity manifest (sha256sum format).\n"
    "# NOT a signed release and NOT publisher authentication: it only proves the tree equals the tree it was generated from.\n"
    "# Verify with: python scripts/build_handoff_manifest.py verify --manifest <this file>\n"
)


def _files(root: Path) -> list[tuple[str, str]]:
    seen: dict[str, str] = {}
    for part, patterns in PARTS.items():
        for pattern in patterns:
            for path in sorted(root.glob(pattern)):
                if not path.is_file() or EXCLUDE_PARTS & set(path.parts):
                    continue
                rel = path.relative_to(root).as_posix()
                seen.setdefault(rel, part)
    return sorted(seen.items())


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def generate(root: Path, version: str) -> str:
    lines = []
    current = None
    for rel, part in sorted(_files(root), key=lambda item: (item[1], item[0])):
        if part != current:
            lines.append(f"# PART {part}")
            current = part
        lines.append(f"{_sha(root / rel)}  {rel}")
    body = "\n".join(lines) + "\n"
    body_digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return f"{HEADER}# VERSION {version}\n# FILES {sum(1 for ln in lines if not ln.startswith('#'))}\n{body}# MANIFEST-BODY-SHA256 {body_digest}\n"


def verify(root: Path, manifest: Path) -> int:
    text = manifest.read_text(encoding="utf-8")
    listed: dict[str, str] = {}
    body_lines = []
    for line in text.splitlines():
        if line.startswith("# MANIFEST-BODY-SHA256 "):
            claimed = line.split()[-1]
            continue
        if line.startswith("# VERSION") or line.startswith("# FILES") or line.startswith("# GEPER") or line.startswith("# NOT") or line.startswith("# Verify"):
            continue
        body_lines.append(line)
        if line and not line.startswith("#"):
            digest, _, rel = line.partition("  ")
            listed[rel] = digest
    body = "\n".join(body_lines) + "\n"
    if hashlib.sha256(body.encode("utf-8")).hexdigest() != claimed:
        print("MANIFEST BODY HASH MISMATCH (the manifest itself was altered)")
        return 2
    problems = []
    for rel, digest in sorted(listed.items()):
        path = root / rel
        if not path.is_file():
            problems.append(f"MISSING  {rel}")
        elif _sha(path) != digest:
            problems.append(f"CHANGED  {rel}")
    for rel, _ in _files(root):
        if rel not in listed:
            problems.append(f"UNLISTED {rel}")
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print(f"VERIFY OK: {len(listed)} files match; manifest-body-sha256 {claimed}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--version", required=True)
    g.add_argument("--root", default=".")
    g.add_argument("--out", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--root", default=".")
    v.add_argument("--manifest", required=True)
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if args.command == "generate":
        Path(args.out).write_text(generate(root, args.version), encoding="utf-8")
        return 0
    return verify(root, Path(args.manifest))


if __name__ == "__main__":
    sys.exit(main())
