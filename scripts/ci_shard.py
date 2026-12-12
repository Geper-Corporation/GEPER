#!/usr/bin/env python3
"""
Deterministic sharding of a pytest directory for CI, with a COMPLETENESS CHECK so a shard plan can never silently drop a test.

WHY: the clinical suite (about 7,100 tests, one PostgreSQL) takes 38 minutes in CI on a good run and hit the job's 60-minute ceiling on
another. Raising the ceiling only moves the cliff; skipping tests is not an option. Splitting the FILES across N parallel jobs, each with
its OWN postgres service (a service is per job, so the shards cannot collide on `DROP SCHEMA`), cuts the wall time to roughly 1/N and
keeps every test.

HOW: whole files are assigned, never single tests (a file's fixtures and ordering stay intact). Files are packed greedily, heaviest first
onto the lightest shard, by measured seconds from scripts/ci_shard_weights.json where a file is listed and by line count (scaled to
seconds) otherwise, so a NEW test file lands somewhere sensible without anyone editing a list. Ties break on the path, so the plan is a
pure function of (file set, weights, shard count): the same everywhere, on every run.

    python scripts/ci_shard.py files  --dir clinical/tests --shards 4 --index 1     # the files for shard 1 (1-based), one per line
    python scripts/ci_shard.py plan   --dir clinical/tests --shards 4               # the whole plan with estimated seconds
    python scripts/ci_shard.py check  --dir clinical/tests --shards 4 --pytest-dir clinical
        # collects the full suite and every shard with `pytest --collect-only` and fails unless the shards are an exact partition of
        # the full collection (no test missing, none twice). CI runs this in its own job, so a plan that drops a test fails the build.
    python scripts/ci_shard.py weights --junit a.xml b.xml ... > scripts/ci_shard_weights.json   # refresh weights from timed runs

Nothing here selects by name, marker or -k: every collected test of every file is in exactly one shard.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Sequence

REPO = Path(__file__).resolve().parents[1]
WEIGHTS_FILE = Path(__file__).resolve().parent / "ci_shard_weights.json"
LINES_PER_SECOND = 25.0  # fallback only: a file with no measured weight is costed by its length


def test_files(directory: Path) -> List[str]:
    """Every file pytest would collect from `directory` by its default patterns, as repo-relative posix paths."""
    found = {p for pattern in ("test_*.py", "*_test.py") for p in directory.rglob(pattern) if "__pycache__" not in p.parts}
    return sorted(p.relative_to(REPO).as_posix() for p in found)


def load_weights(path: Path = WEIGHTS_FILE) -> Dict[str, float]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {k: float(v) for k, v in data.get("seconds", {}).items()}


def cost(relpath: str, weights: Dict[str, float]) -> float:
    if relpath in weights:
        return weights[relpath]
    try:
        lines = sum(1 for _ in (REPO / relpath).open("rb"))
    except OSError:
        lines = 0
    return max(1.0, lines / LINES_PER_SECOND)


def assign(files: Sequence[str], shards: int, weights: Dict[str, float]) -> List[List[str]]:
    """Greedy longest-processing-time packing. Deterministic."""
    if shards < 1:
        raise ValueError("shards must be at least 1")
    bins: List[List[str]] = [[] for _ in range(shards)]
    load = [0.0] * shards
    for f in sorted(files, key=lambda f: (-cost(f, weights), f)):
        i = min(range(shards), key=lambda k: (load[k], k))
        bins[i].append(f)
        load[i] += cost(f, weights)
    return [sorted(b) for b in bins]


_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _normalise(node_id: str) -> str:
    """A few tests parametrize on `str(uuid.uuid4())`, so their node ids differ on every collection; compare them with the uuid blanked
    (as a multiset, so a test that really is missing or duplicated is still caught)."""
    return _UUID.sub("<uuid>", node_id)


def _collect(pytest_dir: Path, targets: Sequence[str]) -> List[str]:
    cmd = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *targets]
    done = subprocess.run(cmd, cwd=pytest_dir, capture_output=True, text=True)
    ids = [_normalise(line.strip()) for line in done.stdout.splitlines() if "::" in line]
    if done.returncode not in (0, 5) and not ids:
        raise SystemExit(f"collection failed in {pytest_dir} ({done.returncode}):\n{done.stdout[-1500:]}\n{done.stderr[-1500:]}")
    return ids


def main(argv: Sequence[str] = None) -> int:  # type: ignore[assignment]
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("files", "plan", "check"):
        p = sub.add_parser(name)
        p.add_argument("--dir", required=True, help="directory holding the test files, relative to the repository root")
        p.add_argument("--shards", type=int, required=True)
        if name == "files":
            p.add_argument("--index", type=int, required=True, help="1-based shard number")
        if name == "check":
            p.add_argument("--pytest-dir", required=True, help="the directory pytest runs from (its rootdir)")
    w = sub.add_parser("weights")
    w.add_argument("--junit", nargs="+", required=True)
    args = parser.parse_args(argv)

    if args.command == "weights":
        seconds: Dict[str, float] = {}
        for junit in args.junit:
            for case in ET.parse(junit).getroot().iter("testcase"):
                classname = case.get("classname", "")
                parts = classname.split(".")
                # the module is the longest dotted prefix that exists as a file; test classes follow it
                for i in range(len(parts), 0, -1):
                    candidate = "/".join(parts[:i]) + ".py"
                    if (REPO / candidate).exists():
                        seconds[candidate] = seconds.get(candidate, 0.0) + float(case.get("time", 0.0))
                        break
        print(json.dumps({"schema": 1, "note": "measured seconds per test file; regenerate with `ci_shard.py weights --junit ...`", "seconds": {k: round(v, 2) for k, v in sorted(seconds.items())}}, indent=1))
        return 0

    directory = REPO / args.dir
    files = test_files(directory)
    if not files:
        raise SystemExit(f"no test files under {args.dir}")
    weights = load_weights()
    bins = assign(files, args.shards, weights)

    if args.command == "files":
        if not 1 <= args.index <= args.shards:
            raise SystemExit("--index must be between 1 and --shards")
        print("\n".join(bins[args.index - 1]))
        return 0
    if args.command == "plan":
        for i, b in enumerate(bins, 1):
            print(f"shard {i}: {len(b)} files, ~{sum(cost(f, weights) for f in b):.0f} s")
        return 0

    pytest_dir = REPO / args.pytest_dir
    full = _collect(pytest_dir, [str((REPO / f).relative_to(pytest_dir)) for f in files])
    union: List[str] = []
    for i, b in enumerate(bins, 1):
        ids = _collect(pytest_dir, [str((REPO / f).relative_to(pytest_dir)) for f in b]) if b else []
        print(f"shard {i}: {len(b)} files, {len(ids)} tests")
        union.extend(ids)
    counted_full, counted_union = collections.Counter(full), collections.Counter(union)
    missing, extra = counted_full - counted_union, counted_union - counted_full
    print(f"full collection: {len(full)} tests; union of shards: {len(union)}")
    if missing or extra:
        print(f"SHARD PLAN IS NOT A PARTITION: missing={sum(missing.values())} extra={sum(extra.values())}", file=sys.stderr)
        for node in sorted(missing)[:20]:
            print("  missing:", node, file=sys.stderr)
        for node in sorted(extra)[:20]:
            print("  extra:", node, file=sys.stderr)
        return 1
    print("OK: every collected test is in exactly one shard")
    return 0


if __name__ == "__main__":
    sys.exit(main())
