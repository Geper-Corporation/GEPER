"""
INDIA-READINESS item 2 (docs/india_readiness/02_ACMG_CRITERIA_AUDIT.md): GEPER evaluates 17 of the 28 ACMG/AMP criteria in a
documented partial form, nine only from reviewed laboratory case evidence, and never evaluates two. No product surface may claim more. This guard scans every source and template
that renders text a clinician, patient, hospital or buyer reads, and fails on a completeness or compliance claim.

It also pins the audit's count of never-triggering criteria to the engine, so the document cannot drift from the code: the nine
hard-wired NOT_INTEGRATED codes plus PP1 and BS4, which run but have no `triggered` outcome.
"""

import ast
import pathlib
import re

from pipeline import acmg_rules

REPO = pathlib.Path(__file__).resolve().parents[2]
SURFACES = [
    REPO / "geper" / "report",
    REPO / "geper" / "review",
    REPO / "clinical",
    REPO / "frontend",
    REPO / "site",
]
FORBIDDEN = re.compile(
    r"acmg[ -/]*(amp)?[ -]*(compliant|certified|accredited)"
    r"|complete acmg"
    r"|full(y)? (implements?|compliant with|acmg)"
    r"|all 28 (acmg(/amp)? )?criteria (are )?(evaluated|implemented|applied)",
    re.IGNORECASE,
)


def _files():
    for root in SURFACES:
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if path.suffix in {".py", ".html", ".js", ".json", ".txt"} and "tests" not in path.parts and "node_modules" not in path.parts:
                yield path


def test_no_product_surface_claims_complete_or_certified_acmg_support():
    hits = []
    for path in _files():
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if FORBIDDEN.search(line):
                hits.append(f"{path.relative_to(REPO)}:{n}: {line.strip()[:120]}")
    assert not hits, "ACMG overclaim on a product surface:\n" + "\n".join(hits)


def _methods_without_a_triggered_return(*names):
    source = pathlib.Path(acmg_rules.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            literals = {c.value for c in ast.walk(node) if isinstance(c, ast.Constant) and isinstance(c.value, str)}
            found[node.name] = "triggered" not in literals
    return found


def test_the_audit_counts_eleven_unavailable_criteria_matching_the_engine():
    assert set(acmg_rules._NEVER_INTEGRATED_ACMG_CODES) == {"PS2", "PM3", "PM6", "PP2", "PP5", "BS2", "BP2", "BP5", "PS4"}
    # PP1 and BS4 run code but cannot return `triggered` (no segregation data). If that changes, the audit document must too.
    assert _methods_without_a_triggered_return("_pp1", "_bs4") == {"_pp1": True, "_bs4": True}
    doc = (REPO / "docs" / "india_readiness" / "02_ACMG_CRITERIA_AUDIT.md").read_text(encoding="utf-8")
    assert "| **Unavailable** (can never trigger) | **2** |" in doc
    assert "| **Implemented** (follows the criterion and its SVI specification closely) | **0** |" in doc
