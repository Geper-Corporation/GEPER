"""
scripts/export_openapi.py -- GEPER's published API description (docs/STAFF_PORTAL_DEPLOYMENT.md, "The API contract").

The clinical service never serves its OpenAPI document (`/openapi.json` is off unless CLINICAL_ENABLE_DOCS is set, w132), so
the hospital staff portal's repository cannot ask a running service what the API is. This script writes the same document,
built by FastAPI from the code, to docs/api/clinical-openapi.json. The portal's CI reads that file and fails when the portal
calls a route or method that GEPER does not have.

    python scripts/export_openapi.py            # rewrite docs/api/clinical-openapi.json
    python scripts/export_openapi.py --check    # exit 1 if the file is not what the code builds (CI)

The output is stable: keys sorted, two-space indent, one trailing newline. Run it after any change to a route, a request or
response model, or a docstring of a route, and commit the result with the change.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(REPO_ROOT, "docs", "api", "clinical-openapi.json")


def build() -> str:
    sys.path.insert(0, REPO_ROOT)
    from clinical.app import app  # noqa: PLC0415 -- importing the app is the point of this script

    return json.dumps(app.openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write or check GEPER's published API description.")
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--check", action="store_true", help="fail if the file differs from what the code builds")
    args = parser.parse_args(argv)
    text = build()
    if args.check:
        try:
            with open(args.out, encoding="utf-8") as handle:
                current = handle.read()
        except FileNotFoundError:
            current = ""
        if current != text:
            diff = difflib.unified_diff(current.splitlines(), text.splitlines(), "committed", "built from the code", lineterm="", n=1)
            for number, line in enumerate(diff):
                if number >= 60:
                    print("... (more differences)")
                    break
                print(line)
            print(
                f"\n{os.path.relpath(args.out, REPO_ROOT)} is out of date: run `python scripts/export_openapi.py` and commit it.",
                file=sys.stderr,
            )
            return 1
        print(f"{os.path.relpath(args.out, REPO_ROOT)} matches the code")
        return 0
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as handle:
        handle.write(text)
    print(f"wrote {os.path.relpath(args.out, REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
