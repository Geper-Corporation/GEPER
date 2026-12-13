"""
Test fixtures for the owner rule "a report is limited to the genes of the ordered panel" (clinical/panel_scope.py).

A report is now produced only for an order whose test lists its genes, and only the variants in those genes are reported. The
fixtures that build an order straight into `tests` (bypassing `DataAccess.create_test`, which always records genes) therefore
record the fixture panel too, and the synthetic run documents name a panel gene on each variant they mean to be reported.
"""

from __future__ import annotations

import copy
import datetime
import uuid
from typing import Any, Dict, Iterable

#: the one gene of the fixture panel every catalogue fixture records
FIXTURE_PANEL_GENE = "FIXGENE"


def record_panel(conn, org_id, test_id, added_by, genes: Iterable[str] = (FIXTURE_PANEL_GENE,)) -> None:
    """Insert the gene list of a fixture test (what `create_test` writes). Does not commit."""
    now = datetime.datetime(2026, 9, 3, 12, 0, 0, tzinfo=datetime.timezone.utc)
    with conn.cursor() as cur:
        for gene in genes:
            cur.execute(
                "INSERT INTO test_genes (gene_id, test_id, org_id, gene, added_at, added_by) VALUES (%s, %s, %s, %s, %s, %s)",
                (uuid.uuid4(), test_id, org_id, gene, now, added_by),
            )


def org_user(conn, org_id):
    """Any user of the organisation (the `added_by` of a fixture panel row must be one)."""
    with conn.cursor() as cur:
        cur.execute("SELECT user_id FROM users WHERE org_id = %s ORDER BY created_at LIMIT 1", (org_id,))
        row = cur.fetchone()
    return row[0] if row else None


def in_panel(variant_result: Dict[str, Any], gene: str = FIXTURE_PANEL_GENE) -> Dict[str, Any]:
    """A copy of a synthetic variant result that names `gene` as its gene (the field both PDFs print)."""
    out = copy.deepcopy(variant_result)
    ir = dict(out.get("interpretation_result") or {})
    ir.setdefault("gene_symbol", gene)
    out["interpretation_result"] = ir
    return out


def document_in_panel(document: Dict[str, Any], gene: str = FIXTURE_PANEL_GENE) -> Dict[str, Any]:
    """A copy of a synthetic run document whose every variant names `gene` (unless it already names one)."""
    out = copy.deepcopy(document)
    if isinstance(out.get("variants"), list):
        out["variants"] = [in_panel(v, gene) if isinstance(v, dict) else v for v in out["variants"]]
    return out
