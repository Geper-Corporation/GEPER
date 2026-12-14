#!/usr/bin/env python3
"""Integrity manifest of the GEPER deployment-package inputs (read-only, standard library only).

WHAT THIS IS: a deterministic list of ``<sha256>  <path>`` lines over the files that define what is built and deployed
(migrations, rollbacks, schema.sql, Dockerfiles, Compose files, requirement/constraint/lock files, CI workflow files,
container entrypoints and deployment scripts, tool configuration and the security-relevant clinical sources), plus a
``verify`` mode that reports any file that changed, went missing, or appeared (a new file matching the same patterns).

WHAT THIS IS NOT: a signed release, a build attestation (SLSA/sigstore) or proof of who produced the files. Anyone who can
edit the tree can regenerate the manifest; it only tells you that the tree you hold is byte-for-byte the tree the manifest
was generated from. A signature (and a place to keep the manifest that an attacker with tree access cannot also rewrite) is
a separate, unmet requirement.

Usage:
    python scripts/deployment_package_manifest.py generate [--root DIR] [--out FILE]
    python scripts/deployment_package_manifest.py verify   [--root DIR] --manifest FILE

``generate`` prints the manifest to stdout (or writes it to ``--out``); it never modifies the tree. ``verify`` exits 0 when
the tree matches the manifest exactly, 1 on any difference, 2 on a usage or manifest-format error.
The manifest body is a pure function of the file bytes and relative paths: no timestamps, no host names, no ordering
dependence (paths are sorted as POSIX strings), so two checkouts with the same bytes produce the same manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

HEADER = (
    "# GEPER deployment-package integrity manifest (sha256sum format).\n"
    "# An integrity manifest of a working tree. It is NOT a signed release and NOT publisher authentication.\n"
    "# Verify with: python scripts/deployment_package_manifest.py verify --manifest <this file>\n"
)

# (glob relative to the root, recursive allowed). Directories named below are excluded from every ** match.
INCLUDE_GLOBS: tuple[str, ...] = (
    # database: migrations, their rollbacks and the full schema
    "clinical/migrations/*.sql",
    "clinical/migrations_rollback/*.sql",
    "clinical/schema.sql",
    # images and build context
    "Dockerfile",
    "Dockerfile.*",
    ".dockerignore",
    "clinical/Dockerfile",
    "clinical/Dockerfile.*",
    # byte-identical copy of the upstream HazyResearch/hyena-dna Dockerfile at the pinned commit (see Dockerfile builder stage); the clone
    # geper/hyena-dna/ is a nested Git repository and is git-ignored, so the file could not be tracked in place
    "deployment/hyena-dna/Dockerfile",
    # orchestration
    "docker-compose*.yml",
    ".env*.example",
    # dependency pins
    "geper/requirements.txt",
    "geper/requirements.constraints.txt",
    "geper/requirements-model-stack.in",
    "geper/requirements-model-stack.lock",
    "kim_pipeline/requirements.txt",
    "clinical/requirements*.txt",
    "clinical/requirements*.lock",
    "pyproject.toml",
    # CI and static-analysis configuration
    ".github/workflows/*.yml",
    ".github/workflows/*.yaml",
    ".pre-commit-config.yaml",
    "ruff.toml",
    "mypy.ini",
    "mypy-wide.ini",
    # entrypoints and deployment scripts
    "clinical/docker-entrypoint.sh",
    "clinical/log_config.json",
    "scripts/clinical-secrets.sh",
    "scripts/compose_validation/*.sh",
    "scripts/deployment_package_manifest.py",
    "bin/*.sh",
    # deployment documents an operator follows
    "docs/CLINICAL_DEPLOYMENT.md",
    "docs/PROCESSING_DEPLOYMENT.md",
    "docs/DEPLOYMENT_SECURITY_HEADERS.md",
    # the hospital staff portal served at /staff/: the pin, the proxy's templates and the tool that checks a release against the pin
    "deployment/staff-portal/PORTAL_RELEASE",
    "deployment/staff-portal/templates/*.template",
    "shared/staff_portal_release.py",
    "docs/STAFF_PORTAL_DEPLOYMENT.md",
    # security-relevant sources: the clinical service, the processing API/worker, review/sign-off and report binding
    "clinical/*.py",
    "clinical/models/**/*.py",
    "clinical/genome_analysis/**/*.py",
    "geper/api/*.py",
    "geper/review/*.py",
    "geper/report/*.py",
    "geper/component_identity.py",
    "geper/config.py",
    # PIPE-12: the pinned-reference manifest of every model/data artefact GEPER verifies, and the code that verifies against it
    "geper/pipeline/models/checkpoint_manifest.json",
    "geper/pipeline/models/checkpoint_integrity.py",
    # VF-20: the KIM copy of the same verifier and its manifest (the AI engine's DNABERT-2 / ESM-2 file pins)
    "kim_pipeline/pipeline/ai/model_manifest.json",
    "kim_pipeline/pipeline/ai/model_integrity.py",
)

EXCLUDED_DIR_NAMES = frozenset({"__pycache__", "tests", ".git", "node_modules", ".venv", "venv"})


def _is_excluded(path: Path, root: Path) -> bool:
    return any(part in EXCLUDED_DIR_NAMES for part in path.relative_to(root).parts[:-1])


def collect(root: Path) -> list[str]:
    """Sorted POSIX relative paths of every regular file matching INCLUDE_GLOBS (symlinks and directories skipped)."""
    found: set[str] = set()
    for pattern in INCLUDE_GLOBS:
        for path in root.glob(pattern):
            if path.is_symlink() or not path.is_file() or _is_excluded(path, root):
                continue
            found.add(path.relative_to(root).as_posix())
    return sorted(found)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(root: Path) -> str:
    lines = [f"{sha256_of(root / rel)}  {rel}\n" for rel in collect(root)]
    return HEADER + "".join(lines)


def manifest_digest(text: str) -> str:
    """SHA-256 over the manifest body (the file lines only), a single value to quote or to sign elsewhere."""
    body = "".join(line for line in text.splitlines(keepends=True) if not line.startswith("#"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def parse_manifest(text: str) -> dict[str, str]:
    entries: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line or line.startswith("#"):
            continue
        digest, sep, rel = line.partition("  ")
        if not sep or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest) or not rel:
            raise ValueError(f"manifest line {number} is not '<64 hex>  <path>'")
        if rel in entries:
            raise ValueError(f"manifest line {number}: duplicate path {rel}")
        entries[rel] = digest
    if not entries:
        raise ValueError("the manifest lists no files")
    return entries


def verify(root: Path, manifest_text: str) -> tuple[list[str], list[str], list[str]]:
    """Return (changed, missing, unlisted) path lists; all three empty means the tree matches the manifest exactly."""
    expected = parse_manifest(manifest_text)
    changed: list[str] = []
    missing: list[str] = []
    for rel, digest in sorted(expected.items()):
        target = root / rel
        if target.is_symlink() or not target.is_file():
            missing.append(rel)
        elif sha256_of(target) != digest:
            changed.append(rel)
    unlisted = [rel for rel in collect(root) if rel not in expected]
    return changed, missing, unlisted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate", help="write the manifest of ROOT (read-only on the tree)")
    ver = sub.add_parser("verify", help="compare ROOT with a manifest")
    for p in (gen, ver):
        p.add_argument("--root", default=str(Path(__file__).resolve().parents[1]), help="repository root (default: this checkout)")
    gen.add_argument("--out", help="write the manifest here instead of stdout")
    ver.add_argument("--manifest", required=True, help="manifest file produced by 'generate'")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"error: {root} is not a directory", file=sys.stderr)
        return 2

    if args.command == "generate":
        text = build_manifest(root)
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8", newline="\n")
        else:
            sys.stdout.write(text)
        count = text.count("\n") - HEADER.count("\n")
        print(f"files: {count}  manifest-body-sha256: {manifest_digest(text)}", file=sys.stderr)
        return 0

    try:
        text = Path(args.manifest).read_text(encoding="utf-8")
        changed, missing, unlisted = verify(root, text)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for label, items in (("CHANGED", changed), ("MISSING", missing), ("UNLISTED (new file in the package scope)", unlisted)):
        for rel in items:
            print(f"{label}: {rel}")
    if changed or missing or unlisted:
        print(f"VERIFY FAILED: {len(changed)} changed, {len(missing)} missing, {len(unlisted)} unlisted")
        return 1
    print(f"VERIFY OK: {len(parse_manifest(text))} files match; manifest-body-sha256 {manifest_digest(text)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
