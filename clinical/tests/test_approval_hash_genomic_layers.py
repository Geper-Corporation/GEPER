"""The approval seal covers the analysis-layer documents (migration 0026) that were live when the report was approved.

DB-free: `_report_hash_digest` and `_genomic_layer_entries` are pure. The PostgreSQL behaviour (cutoff and supersede SQL) is
covered by the integration tests that run in CI.
"""

from __future__ import annotations

import copy
import datetime
import json
import uuid

from clinical import genomic_results
from clinical.data_access import DataAccess, _claim_timestamp_utc

RUN_DOCUMENT = {"variants": [{"variant": {"chrom": "17", "pos": 43106534, "ref": "C", "alt": "A"}}], "run_complete": True}
CLAIM = (
    "accept", None, None, "reviewed", uuid.UUID("00000000-0000-4000-8000-0000000000a1"),
    datetime.datetime(2026, 9, 3, 12, 0, 0, tzinfo=datetime.timezone.utc), None, None,
)


def _doc(layer: str, finding: str = "none") -> dict:
    body = {
        "schema_version": "geper-genomic-result/1",
        "analysis_type": layer,
        "sample_id": "S1",
        "run_id": "R1",
        "payload": {"finding": finding},
    }
    body["digest_sha256"] = genomic_results.document_digest(body)
    return body


def _hash(layers=None) -> str:
    entries = DataAccess._genomic_layer_entries(layers) if layers is not None else None
    if entries:
        return DataAccess._report_hash_digest(RUN_DOCUMENT, [CLAIM], _claim_timestamp_utc, genomic_layers=entries)
    return DataAccess._report_hash_digest(RUN_DOCUMENT, [CLAIM], _claim_timestamp_utc)


def test_no_layers_leaves_the_hash_byte_for_byte_unchanged():
    baseline = DataAccess._report_hash_digest(RUN_DOCUMENT, [CLAIM], _claim_timestamp_utc)
    assert _hash([]) == baseline
    assert _hash(None) == baseline


def test_layers_change_the_hash():
    assert _hash([("mitochondrial", _doc("mitochondrial"))]) != _hash([])


def test_altering_a_stored_document_changes_the_hash():
    original = _doc("mitochondrial")
    altered = copy.deepcopy(original)
    altered["payload"]["finding"] = "pathogenic"  # the digest field is left stale on purpose
    assert _hash([("mitochondrial", original)]) != _hash([("mitochondrial", altered)])


def test_the_digest_is_recomputed_from_the_document_not_trusted():
    doc = _doc("mitochondrial")
    forged = copy.deepcopy(doc)
    forged["payload"]["finding"] = "pathogenic"
    forged["digest_sha256"] = doc["digest_sha256"]  # claims the old digest
    assert _hash([("mitochondrial", doc)]) != _hash([("mitochondrial", forged)])


def test_an_extra_or_a_replacement_layer_changes_the_hash():
    one = [("mitochondrial", _doc("mitochondrial"))]
    two = one + [("copy_number_variant", _doc("copy_number_variant"))]
    replaced = [("mitochondrial", _doc("mitochondrial", "other"))]
    assert len({_hash(one), _hash(two), _hash(replaced)}) == 3


def test_row_order_does_not_matter():
    a, b = ("mitochondrial", _doc("mitochondrial")), ("copy_number_variant", _doc("copy_number_variant"))
    assert _hash([a, b]) == _hash([b, a])


def test_a_json_text_document_hashes_like_the_object():
    doc = _doc("rna")
    assert _hash([("rna", doc)]) == _hash([("rna", json.dumps(doc))])


def test_legacy_zone_search_still_reproduces_a_layered_hash():
    import pytest

    pytest.importorskip("zoneinfo")
    entries = DataAccess._genomic_layer_entries([("mitochondrial", _doc("mitochondrial"))])
    rows = [("accept", None, None, "c", uuid.uuid4(), datetime.datetime(2026, 3, 29, 1, 0, tzinfo=datetime.timezone.utc), None, None)]
    import zoneinfo

    zone = zoneinfo.ZoneInfo("Europe/London")
    stored = DataAccess._report_hash_digest(RUN_DOCUMENT, rows, lambda ts: ts.astimezone(zone).isoformat(), genomic_layers=entries)
    found = DataAccess.__new__(DataAccess)._legacy_zone_reproducing(RUN_DOCUMENT, rows, stored, entries)
    assert found is not None
    assert DataAccess.__new__(DataAccess)._legacy_zone_reproducing(RUN_DOCUMENT, rows, stored, None) is None
