"""
The CI secret scan keeps its default rules; `.gitleaks.toml` adds ONE narrow allow-list for the migration stamp rows of clinical/schema.sql, whose
64-hex value is the sha256 CHECKSUM of a migration file in the repository, not a credential (see the comments in `.gitleaks.toml`).

Pinned here so the allow-list cannot quietly widen: default rules stay on, it is limited to one file and one rule, and it matches the stamp ROW SHAPE only.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CONFIG = tomllib.loads((REPO / ".gitleaks.toml").read_text(encoding="utf-8"))
ALLOW = CONFIG["allowlists"][0]
HASH = "a" * 64


def test_default_rules_stay_on_and_there_is_exactly_one_allowlist():
    assert CONFIG["extend"] == {"useDefault": True}
    assert len(CONFIG["allowlists"]) == 1
    assert "rules" not in CONFIG  # no rule is replaced or disabled


def test_the_allowlist_is_limited_to_one_file_one_rule_and_the_line_shape():
    assert ALLOW["condition"] == "AND"
    assert ALLOW["targetRules"] == ["generic-api-key"]
    assert ALLOW["paths"] == [r"^clinical/schema\.sql$"]
    assert ALLOW["regexTarget"] == "line"
    assert len(ALLOW["regexes"]) == 1


def test_it_matches_stamp_rows_and_nothing_else():
    rx = re.compile(ALLOW["regexes"][0])
    assert rx.search(f"    (34, 'idempotency_keys', '{HASH}'),")
    assert rx.search(f"    (37, 'organisation_timezone', '{HASH}');")
    assert rx.search(f"    (2, 'baseline',          '{HASH}'),")  # alignment spaces
    for line in (
        f"api_key = '{HASH}'",  # a key assignment
        f"    (34, 'idempotency_keys', '{HASH}'), -- note",  # trailing text
        f"    (34, 'idempotency_keys', '{'a' * 63}')",  # not a sha256
        f"    (34, 'Idempotency Keys', '{HASH}'),",  # not a migration name
        "-----BEGIN " + "PRIVATE KEY-----",  # split: the repo guard refuses a PEM header literal in any tracked file
        "AKIA" + "ABCDEFGHIJKLMNOP",  # split so no AWS-shaped literal sits in the tree
    ):
        assert not rx.search(line), line


def test_every_real_stamp_row_in_the_schema_is_covered():
    rx = re.compile(ALLOW["regexes"][0])
    text = (REPO / "clinical" / "schema.sql").read_text(encoding="utf-8")
    rows = [row for row in text.splitlines() if re.match(r"^\s+\(\d+,\s+'[a-z_0-9]+',\s+'", row)]
    assert len(rows) >= 37
    assert all(rx.search(row) for row in rows)
