"""
Offline (bundle-backed) stand-ins for the ClinGen ERepo and MaveDB providers.

When GEPER_OFFLINE_MODE is on, `FunctionalEvidenceLookup` reads each gene's
index from the offline bundle instead of calling the live APIs. The bundle
stores, per gene, exactly the index the online provider built when the
bundle was made (see `build_offline_bundle.py functional-evidence`), so the
MaveDB licence filter and every matching rule are inherited unchanged.

A gene that the bundle does not cover raises `OfflineDataError` rather than
returning an empty index: "this gene was never captured" must not read as
"no functional evidence exists for this variant".
"""

from __future__ import annotations

import dataclasses
from typing import Any, Dict, List

from pipeline import offline_bundle
from pipeline.functional_evidence.models import FunctionalEvidenceRecord

_RECORD_FIELDS = {f.name for f in dataclasses.fields(FunctionalEvidenceRecord)}


def record_to_payload(record: FunctionalEvidenceRecord) -> Dict[str, Any]:
    return dataclasses.asdict(record)


def record_from_payload(payload: Dict[str, Any]) -> FunctionalEvidenceRecord:
    return FunctionalEvidenceRecord(**{k: v for k, v in payload.items() if k in _RECORD_FIELDS})


def erepo_index_to_payload(index: Dict[str, List[FunctionalEvidenceRecord]]) -> Dict[str, Any]:
    return {hgvs: [record_to_payload(r) for r in records] for hgvs, records in index.items()}


def mavedb_index_to_payload(index: Dict[str, FunctionalEvidenceRecord]) -> Dict[str, Any]:
    return {key: record_to_payload(r) for key, r in index.items()}


def _gene_payload(source: str, gene_symbol: str) -> Dict[str, Any]:
    store, entry = offline_bundle.functional_evidence_store(source)
    payload = store.gene_index(gene_symbol)
    if payload is None:
        raise offline_bundle.OfflineDataError(
            f"{entry.display_name} offline copy does not cover gene {gene_symbol.strip().upper()} "
            f"(release {entry.release}); add it to the bundle's gene list and rebuild"
        )
    return payload


class OfflineErepoProvider:
    def is_available(self) -> bool:
        return True

    def fetch_gene_index(self, gene_symbol: str) -> Dict[str, List[FunctionalEvidenceRecord]]:
        payload = _gene_payload(offline_bundle.CLINGEN_EREPO, gene_symbol)
        return {hgvs: [record_from_payload(r) for r in records] for hgvs, records in payload.items()}


class OfflineMaveDBProvider:
    def is_available(self) -> bool:
        return True

    def fetch_gene_index(self, gene_symbol: str) -> Dict[str, FunctionalEvidenceRecord]:
        payload = _gene_payload(offline_bundle.MAVEDB, gene_symbol)
        return {key: record_from_payload(r) for key, r in payload.items()}
