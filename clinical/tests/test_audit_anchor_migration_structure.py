"""
Migration 0028, structurally (no database): the files agree with each other, the rollback reverses what the migration builds, and the
documents do not claim more than the tests prove.
"""

from __future__ import annotations

import hashlib
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIG = ROOT / "clinical" / "migrations" / "0028_audit_log_anchoring.sql"
ROLLBACK = ROOT / "clinical" / "migrations_rollback" / "0028_audit_log_anchoring.rollback.sql"
SCHEMA = ROOT / "clinical" / "schema.sql"


def _text(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_the_schema_ledger_stamps_the_migration_file_as_committed():
    sha = hashlib.sha256(_text(MIG).encode()).hexdigest()
    assert f"(28, 'audit_log_anchoring', '{sha}')" in _text(SCHEMA)


def test_schema_sql_inlines_the_migration_verbatim():
    assert _text(MIG).rstrip("\n") in _text(SCHEMA)


def test_the_earlier_deployed_migrations_are_untouched():
    """0026 keeps the checksum the ledger recorded for it before this work (never edit a deployed migration)."""
    sha26 = hashlib.sha256(_text(ROOT / "clinical" / "migrations" / "0026_genomic_result_documents.sql").encode()).hexdigest()
    assert f"(26, 'genomic_result_documents', '{sha26}')" in _text(SCHEMA)


def test_the_rollback_drops_every_object_the_migration_creates():
    mig, rb = _text(MIG), _text(ROLLBACK)
    for kind, pattern in (("TABLE", r"CREATE TABLE (?:public\.)?(\w+)"), ("FUNCTION", r"CREATE FUNCTION public\.(\w+)\(")):
        for name in re.findall(pattern, mig):
            assert re.search(rf"DROP {kind} IF EXISTS public\.{name}\b", rb), f"the rollback does not drop {kind} {name}"
    for trigger in re.findall(r"CREATE TRIGGER (trg_audit_log_\w+)", mig):
        assert f"DROP TRIGGER IF EXISTS {trigger}" in rb
    assert "DROP POLICY IF EXISTS audit_verifier_read" in rb


def test_the_migration_never_grants_the_anchor_role_anything_on_audit_log():
    mig = _text(MIG)
    for line in re.findall(r"^GRANT .*$", mig, flags=re.M):
        if "clinical_audit_anchor" in line:
            assert "audit_log" not in line.replace("audit_log_row_canonical", ""), line
    assert "TO clinical_audit_anchor" in mig


def test_every_definer_function_pins_its_search_path_with_pg_temp_last():
    mig = _text(MIG)
    for block in re.split(r"\nCREATE FUNCTION ", mig)[1:]:
        header = block.split("AS $$", 1)[0]
        if "SECURITY DEFINER" in header:
            assert "SET search_path = pg_catalog, public, pg_temp" in header, header[:80]


def test_the_closure_documents_say_partially_fixed_and_not_fixed():
    for doc in ("docs/AUDIT_LOG_INTEGRITY.md", "docs/review/AUDIT_ANCHOR_DBA_RUNBOOK.md", "docs/qa/BUG_REPORT.md"):
        text = _text(ROOT / doc)
        assert "PARTIALLY FIXED" in text or "NOT REVIEWED" in text, doc
    integrity = _text(ROOT / "docs" / "AUDIT_LOG_INTEGRITY.md")
    assert "Do not mark FIXED until" in integrity
