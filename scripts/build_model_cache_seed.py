#!/usr/bin/env python3
"""
scripts/build_model_cache_seed.py
─────────────────────────────────
Build, check and pack the offline model-cache seed that `scripts/build_bridge_ready.sh` bakes into `geper:bridge-ready`.

Until this script, the seed existed on one laptop and DOCKER.md said "No single script populates this cache". This is that
script. It does not change what the seed must look like (DOCKER.md, "The offline model-cache seed", and
docs/BRIDGE_READY_REQUIREMENTS.md); it produces that layout and checks it.

THREE COMMANDS

  fetch   Populate an empty directory by loading each model through GEPER's own loaders, with the network on. The loaders download
          the pinned revisions and verify every file against geper/pipeline/models/checkpoint_manifest.json (PIPE-12), so a fetch
          that finishes has passed the same digest checks a run does. Then the one file HuggingFace does not write for a
          revision-pinned download, ESM2's `refs/main`, is written (40 bytes, no newline), and `check` runs.
          RUN IT INSIDE THE BASE IMAGE (it needs torch and the model packages) on a Linux filesystem, so the HuggingFace symlinks
          are real symlinks:
              docker run --rm -v /srv/geper/model_cache_seed:/seed geper:latest \\
                  python /app/scripts/build_model_cache_seed.py fetch --dest /seed
          This is the step that downloads several GB. Nothing else in this script uses the network.

  check   Check a seed's layout with the standard library only (no torch, no network, no Docker): ESM2's `refs/main` holds the
          pinned revision as exactly 40 bytes; the pinned snapshot holds the five expected files as RELATIVE symlinks that resolve
          to blobs inside the seed; no symlink anywhere is absolute or points outside the seed; the HyenaDNA checkpoint and the
          RNA-FM weights are present and not empty. A layout check is not the acceptance test: only a load under
          `--network none` (scripts/verify_offline_models.py, which build_bridge_ready.sh runs) proves the cache works.

  pack    Write a transport tarball that keeps the symlinks and `refs/main` (the old hand-made tarball lacked `refs/main`).
          Refuses a seed that fails `check`. Unpack it on Linux with `tar -xzf`, not with a Windows tool.

Exit code 0 only when the command succeeded; `check` prints every problem it finds, not only the first.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tarfile
from pathlib import Path
from typing import List, Optional

REPO = Path(__file__).resolve().parents[1]

ESM2_REPO_DIR = "models--facebook--esm2_t33_650M_UR50D"
# The five files `from_pretrained` reads for ESM2 (DOCKER.md lists the same five symlinks).
ESM2_SNAPSHOT_FILES = ("config.json", "model.safetensors", "special_tokens_map.json", "tokenizer_config.json", "vocab.txt")
RNA_FM_WEIGHTS = Path("torch") / "hub" / "checkpoints" / "RNA-FM_pretrained.pth"
HYENADNA_DEFAULT_MODEL = "hyenadna-medium-450k-seqlen"


def esm2_pinned_revision() -> str:
    """The revision geper/models/esm2.py pins, read from the source so this script never needs torch."""
    text = (REPO / "geper" / "models" / "esm2.py").read_text(encoding="utf-8")
    match = re.search(r'^_ESM2_REVISION\s*=\s*"([0-9a-f]{40})"', text, re.MULTILINE)
    if not match:
        raise SystemExit("cannot read _ESM2_REVISION from geper/models/esm2.py")
    return match.group(1)


def hyenadna_model_name() -> str:
    """CONFIG.models.HYENADNA_MODEL_NAME's default, read from geper/config.py."""
    text = (REPO / "geper" / "config.py").read_text(encoding="utf-8")
    match = re.search(r'HYENADNA_MODEL_NAME:\s*str\s*=\s*"([^"]+)"', text)
    return match.group(1) if match else HYENADNA_DEFAULT_MODEL


# ───────────────────────────────────────────────────────────────────────── check


def check_seed(seed: Path, revision: Optional[str] = None, hyenadna_model: Optional[str] = None) -> List[str]:
    """Every layout problem found in `seed`; an empty list means the layout is right."""
    revision = revision or esm2_pinned_revision()
    hyenadna_model = hyenadna_model or hyenadna_model_name()
    problems: List[str] = []
    if not seed.is_dir():
        return [f"{seed} is not a directory"]
    root = seed.resolve()

    # Every symlink in the tree: relative, and resolving to an existing file inside the seed.
    for path in sorted(seed.rglob("*")):
        if not path.is_symlink():
            continue
        target = os.readlink(path)
        rel = path.relative_to(seed)
        if os.path.isabs(target):
            problems.append(f"{rel}: absolute symlink target {target!r} (it breaks when the seed moves; must be ../../blobs/...)")
            continue
        resolved = (path.parent / target).resolve()
        if root not in resolved.parents:
            problems.append(f"{rel}: symlink points outside the seed ({target!r})")
        elif not resolved.is_file():
            problems.append(f"{rel}: symlink target {target!r} does not exist")

    esm2 = seed / ESM2_REPO_DIR
    refs_main = esm2 / "refs" / "main"
    if not refs_main.is_file():
        problems.append(f"{ESM2_REPO_DIR}/refs/main is missing (ESM2 then misses with every weight present)")
    else:
        raw = refs_main.read_bytes()
        if raw != revision.encode("ascii"):
            problems.append(
                f"{ESM2_REPO_DIR}/refs/main holds {raw!r}; it must be exactly the 40 bytes {revision!r} with no newline"
            )
    snapshot = esm2 / "snapshots" / revision
    if not snapshot.is_dir():
        problems.append(f"{ESM2_REPO_DIR}/snapshots/{revision}/ is missing")
    else:
        for name in ESM2_SNAPSHOT_FILES:
            entry = snapshot / name
            if not entry.is_symlink():
                state = "a regular file (copied, not linked)" if entry.is_file() else "missing"
                problems.append(f"{ESM2_REPO_DIR}/snapshots/{revision}/{name} is {state}; it must be a relative symlink into blobs/")
            elif not entry.exists():
                problems.append(f"{ESM2_REPO_DIR}/snapshots/{revision}/{name} is a broken symlink")

    hyena = seed / "hyenadna" / hyenadna_model
    if not hyena.is_dir() or not any(p.is_file() for p in hyena.rglob("*")):
        problems.append(f"hyenadna/{hyenadna_model}/ is missing or empty")

    rna_fm = seed / RNA_FM_WEIGHTS
    if not rna_fm.is_file() or rna_fm.stat().st_size == 0:
        problems.append(f"{RNA_FM_WEIGHTS.as_posix()} is missing or empty")
    return problems


def _inventory(seed: Path) -> dict:
    files = []
    for path in sorted(seed.rglob("*")):
        rel = path.relative_to(seed).as_posix()
        if path.is_symlink():
            files.append({"path": rel, "symlink": os.readlink(path)})
        elif path.is_file():
            files.append({"path": rel, "bytes": path.stat().st_size})
    return {
        "esm2_revision": esm2_pinned_revision(),
        "hyenadna_model": hyenadna_model_name(),
        "symlinks": sum(1 for f in files if "symlink" in f),
        "files": files,
    }


def cmd_check(args: argparse.Namespace) -> int:
    seed = Path(args.seed)
    problems = check_seed(seed)
    for problem in problems:
        print(f"FAIL  {problem}")
    if args.inventory:
        Path(args.inventory).write_text(json.dumps(_inventory(seed), indent=2) + "\n", encoding="utf-8")
        print(f"inventory written to {args.inventory}")
    if problems:
        print(f"\nRESULT: FAIL -- {len(problems)} problem(s) in {seed}. A load under --network none would not be trusted.")
        return 1
    print(f"RESULT: PASS -- {seed} has the layout bridge-ready needs. The acceptance test is still the offline load.")
    return 0


# ───────────────────────────────────────────────────────────────────────── fetch


def write_refs_main(seed: Path, revision: str) -> Path:
    """Write ESM2's refs/main as the 40 revision bytes with no trailing newline (a text-mode write adds one)."""
    refs = seed / ESM2_REPO_DIR / "refs"
    refs.mkdir(parents=True, exist_ok=True)
    target = refs / "main"
    target.write_bytes(revision.encode("ascii"))
    return target


def _point_caches_at(seed: Path) -> None:
    """Every cache variable at the seed BEFORE geper's config is imported (it reads them at import)."""
    for name in ("GEPER_CACHE_DIR", "HF_HUB_CACHE", "HF_HOME"):
        os.environ[name] = str(seed)
    os.environ["TORCH_HOME"] = str(seed / "torch")
    for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
        os.environ.pop(name, None)


def cmd_fetch(args: argparse.Namespace) -> int:
    seed = Path(args.dest).resolve()
    seed.mkdir(parents=True, exist_ok=True)
    if any(seed.iterdir()) and not args.allow_existing:
        print(f"REFUSED: {seed} is not empty. Pass --allow-existing to complete a partly fetched seed.")
        return 2
    _point_caches_at(seed)
    for path in (str(REPO), str(REPO / "geper")):
        if path not in sys.path:
            sys.path.insert(0, path)

    # The same three loaders the acceptance test uses. MMSplice is not here: its weights ship inside the pip package in the image.
    import importlib.util

    spec = importlib.util.spec_from_file_location("verify_offline_models", REPO / "scripts" / "verify_offline_models.py")
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    loaders = {"ESM2": verifier._load_esm2, "HyenaDNA": verifier._load_hyenadna, "RNA-FM": verifier._load_rnafm}

    failed = []
    for name, factory in loaders.items():
        print(f"--- fetching {name} into {seed}", flush=True)
        try:
            model = factory()
            model.load()
            ok, evidence = verifier.verdict(model)
            print(f"{name}: {'loaded' if ok else 'NOT PROVEN'} ({evidence})")
            if not ok:
                failed.append(name)
        except Exception as exc:  # noqa: BLE001 -- every failure is reported, then the run fails
            print(f"{name}: FAILED: {type(exc).__name__}: {exc}")
            failed.append(name)
    if failed:
        print(f"\nRESULT: FAIL -- {', '.join(failed)} did not download and load. The seed is incomplete.")
        return 1

    write_refs_main(seed, esm2_pinned_revision())
    print("refs/main written")
    return cmd_check(argparse.Namespace(seed=str(seed), inventory=args.inventory))


# ───────────────────────────────────────────────────────────────────────── pack


def cmd_pack(args: argparse.Namespace) -> int:
    seed = Path(args.seed)
    problems = check_seed(seed)
    if problems:
        for problem in problems:
            print(f"FAIL  {problem}")
        print("REFUSED: the seed fails its layout check; a tarball of it would carry the same fault.")
        return 1
    out = Path(args.out)
    with tarfile.open(out, "w:gz") as tar:
        # tarfile stores symlinks as symlinks (it never follows them when adding a directory tree).
        tar.add(seed, arcname=".", recursive=True)
    with tarfile.open(out, "r:gz") as tar:
        members = tar.getmembers()
    links = sum(1 for m in members if m.issym())
    refs = any(m.name.endswith(f"{ESM2_REPO_DIR}/refs/main") for m in members)
    if not refs or links != sum(1 for p in seed.rglob("*") if p.is_symlink()):
        print(f"FAIL: the tarball lost refs/main or symlinks (refs/main present: {refs}, symlinks: {links})")
        return 1
    print(f"packed {seed} -> {out} ({out.stat().st_size} bytes, {links} symlinks, refs/main included)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    f = sub.add_parser("fetch", help="download and verify every model into an empty seed directory (needs the network)")
    f.add_argument("--dest", required=True)
    f.add_argument("--allow-existing", action="store_true")
    f.add_argument("--inventory", help="also write a JSON list of the seed's files and symlinks")
    f.set_defaults(func=cmd_fetch)
    c = sub.add_parser("check", help="check a seed's layout (stdlib only, no network)")
    c.add_argument("--seed", required=True)
    c.add_argument("--inventory", help="also write a JSON list of the seed's files and symlinks")
    c.set_defaults(func=cmd_check)
    p = sub.add_parser("pack", help="write a transport tarball that keeps the symlinks and refs/main")
    p.add_argument("--seed", required=True)
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_pack)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
