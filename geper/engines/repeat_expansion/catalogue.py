"""Versioned, coordinate-free repeat-locus catalogue (``geper-repeat-catalogue/1``).

The catalogue holds, per locus: gene, motif, inheritance, condition, and contiguous threshold categories in repeat units
with INCLUSIVE bounds, each with its citation. It deliberately holds no genomic coordinates: loci are matched by the
caller's locus identifier, and coordinates are carried only from the input file.

Loading validates the file and refuses anything malformed (``CatalogueError``); nothing is repaired or defaulted.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

CATALOGUE_SCHEMA = "geper-repeat-catalogue/1"
DEFAULT_CATALOGUE_PATH = Path(__file__).resolve().parent / "loci_catalogue.json"

AUTOSOMAL_DOMINANT = "autosomal_dominant"
AUTOSOMAL_RECESSIVE = "autosomal_recessive"
X_LINKED = "x_linked"
INHERITANCE_MODES: Tuple[str, ...] = (AUTOSOMAL_DOMINANT, AUTOSOMAL_RECESSIVE, X_LINKED)

REVIEW_UNVERIFIED = "unverified_pending_laboratory_director_review"
REVIEW_TRANSCRIBED = "transcribed_pending_laboratory_director_review"
REVIEW_STATUSES: Tuple[str, ...] = (REVIEW_UNVERIFIED, REVIEW_TRANSCRIBED)

# Category name -> shared-format interpretation category. The ruleset, not the catalogue file, owns this mapping.
CATEGORY_MAP: Dict[str, str] = {
    "normal": "benign",
    "intermediate": "uncertain",
    "premutation": "uncertain",
    "reduced_penetrance": "uncertain",
    "uncertain": "uncertain",
    "full_penetrance": "positive",
    "full_mutation": "positive",
    "pathogenic": "positive",
}

_BASES = frozenset("ACGT")
_COMPLEMENT = str.maketrans("ACGT", "TGCA")


class CatalogueError(ValueError):
    """The catalogue file is missing, malformed or internally inconsistent."""


@dataclass(frozen=True)
class Category:
    name: str
    min_units: int
    max_units: Optional[int]  # None = unbounded
    condition_note: str
    citation: Mapping[str, str]

    @property
    def interpretation_category(self) -> str:
        return CATEGORY_MAP[self.name]

    def contains(self, units: int) -> bool:
        return units >= self.min_units and (self.max_units is None or units <= self.max_units)

    def overlaps(self, low: int, high: Optional[int]) -> bool:
        """Whether [low, high] (high None = unbounded) intersects this category."""
        if self.max_units is not None and low > self.max_units:
            return False
        return high is None or high >= self.min_units


@dataclass(frozen=True)
class Locus:
    locus_id: str
    gene: str
    motif: str
    caller_locus_ids: Tuple[str, ...]
    inheritance: str
    condition: str
    categories: Tuple[Category, ...]
    review_status: str
    verified_against: Optional[str]
    verification_attempt: str

    def category_for(self, units: int) -> Category:
        for c in self.categories:
            if c.contains(units):
                return c
        raise CatalogueError(f"{self.locus_id}: no category for {units} units")  # unreachable for a validated catalogue

    def categories_overlapping(self, low: int, high: Optional[int]) -> Tuple[Category, ...]:
        return tuple(c for c in self.categories if c.overlaps(low, high))

    def motif_matches(self, repeat_unit: str) -> bool:
        """True when ``repeat_unit`` is the motif, a rotation of it, or a rotation of its reverse complement (callers report
        the unit on the reference plus strand and from any phase, e.g. ExpansionHunter's C9orf72 unit GGCCCC)."""
        return repeat_unit.upper() in motif_equivalents(self.motif)


@dataclass(frozen=True)
class Catalogue:
    catalogue_id: str
    version: str
    loci: Tuple[Locus, ...]
    sha256: str
    path: str

    def locus(self, locus_id: str) -> Locus:
        for loc in self.loci:
            if loc.locus_id == locus_id:
                return loc
        raise KeyError(locus_id)

    def by_caller_id(self) -> Dict[str, Locus]:
        return {cid: loc for loc in self.loci for cid in loc.caller_locus_ids}


def motif_equivalents(motif: str) -> frozenset[str]:
    m = motif.upper()
    rc = m.translate(_COMPLEMENT)[::-1]
    return frozenset(s[i:] + s[:i] for s in (m, rc) for i in range(len(s)))


def _req_str(obj: Mapping[str, Any], key: str, where: str) -> str:
    v = obj.get(key)
    if not isinstance(v, str) or not v.strip():
        raise CatalogueError(f"{where}: {key} missing or empty")
    return v


def _int_or_none(v: Any, where: str) -> Optional[int]:
    if v is None:
        return None
    if not isinstance(v, int) or isinstance(v, bool) or v < 0:
        raise CatalogueError(f"{where}: bound must be a non-negative integer or null")
    return v


def _parse_locus(raw: Any, index: int) -> Locus:
    if not isinstance(raw, Mapping):
        raise CatalogueError(f"loci[{index}]: not an object")
    where = f"loci[{index}]"
    locus_id = _req_str(raw, "locus_id", where)
    where = f"locus {locus_id}"
    motif = _req_str(raw, "motif", where).upper()
    if not set(motif) <= _BASES:
        raise CatalogueError(f"{where}: motif must be A/C/G/T")
    inheritance = _req_str(raw, "inheritance", where)
    if inheritance not in INHERITANCE_MODES:
        raise CatalogueError(f"{where}: inheritance {inheritance!r} not one of {INHERITANCE_MODES}")
    ids = raw.get("caller_locus_ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i.strip() for i in ids):
        raise CatalogueError(f"{where}: caller_locus_ids must be a non-empty list of strings")
    review = _req_str(raw, "review_status", where)
    if review not in REVIEW_STATUSES:
        raise CatalogueError(f"{where}: review_status {review!r} not one of {REVIEW_STATUSES}")
    verified = raw.get("verified_against")
    if review == REVIEW_TRANSCRIBED and not (isinstance(verified, str) and verified.startswith("https://")):
        raise CatalogueError(f"{where}: a transcribed entry must name verified_against (an https URL)")
    if review == REVIEW_UNVERIFIED and verified is not None:
        raise CatalogueError(f"{where}: an unverified entry may not carry verified_against")

    cats_raw = raw.get("categories")
    if not isinstance(cats_raw, list) or len(cats_raw) < 2:
        raise CatalogueError(f"{where}: at least two categories required")
    cats: List[Category] = []
    expected_min = 0
    for j, c in enumerate(cats_raw):
        cw = f"{where} categories[{j}]"
        if not isinstance(c, Mapping):
            raise CatalogueError(f"{cw}: not an object")
        name = _req_str(c, "name", cw)
        if name not in CATEGORY_MAP:
            raise CatalogueError(f"{cw}: category name {name!r} has no interpretation mapping")
        lo = _int_or_none(c.get("min_units"), cw)
        hi = _int_or_none(c.get("max_units"), cw)
        if lo is None or lo != expected_min:
            raise CatalogueError(f"{cw}: categories must be contiguous from 0 (expected min_units {expected_min})")
        last = j == len(cats_raw) - 1
        if last and hi is not None:
            raise CatalogueError(f"{cw}: the last category must be unbounded (max_units null)")
        if not last and (hi is None or hi < lo):
            raise CatalogueError(f"{cw}: max_units must be >= min_units and bounded except for the last category")
        cit = c.get("citation")
        if not isinstance(cit, Mapping) or not str(cit.get("url", "")).startswith("https://"):
            raise CatalogueError(f"{cw}: citation with an https url required for every threshold")
        cats.append(
            Category(
                name=name,
                min_units=lo,
                max_units=hi,
                condition_note=_req_str(c, "condition_note", cw),
                citation={str(k): str(v) for k, v in cit.items()},
            )
        )
        expected_min = (hi + 1) if hi is not None else expected_min
    if cats[0].interpretation_category != "benign":
        raise CatalogueError(f"{where}: the first category must map to benign")
    if cats[-1].interpretation_category != "positive":
        raise CatalogueError(f"{where}: the last (unbounded) category must map to positive")
    return Locus(
        locus_id=locus_id,
        gene=_req_str(raw, "gene", where),
        motif=motif,
        caller_locus_ids=tuple(ids),
        inheritance=inheritance,
        condition=_req_str(raw, "condition", where),
        categories=tuple(cats),
        review_status=review,
        verified_against=verified if isinstance(verified, str) else None,
        verification_attempt=str(raw.get("verification_attempt") or ""),
    )


def parse_catalogue(data: bytes, path: str = "<memory>") -> Catalogue:
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogueError(f"catalogue is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(doc, Mapping) or doc.get("schema") != CATALOGUE_SCHEMA:
        raise CatalogueError(f"catalogue schema must be {CATALOGUE_SCHEMA!r}")
    raw_loci = doc.get("loci")
    if not isinstance(raw_loci, list) or not raw_loci:
        raise CatalogueError("catalogue has no loci")
    loci = tuple(_parse_locus(r, i) for i, r in enumerate(raw_loci))
    seen: Dict[str, str] = {}
    for loc in loci:
        for key in (loc.locus_id, *loc.caller_locus_ids):
            owner = seen.get(key)
            if owner is not None and owner != loc.locus_id:
                raise CatalogueError(f"identifier {key!r} used by both {owner} and {loc.locus_id}")
            seen[key] = loc.locus_id
    if len({loc.locus_id for loc in loci}) != len(loci):
        raise CatalogueError("duplicate locus_id")
    return Catalogue(
        catalogue_id=_req_str(doc, "catalogue_id", "catalogue"),
        version=_req_str(doc, "version", "catalogue"),
        loci=loci,
        sha256=hashlib.sha256(data).hexdigest(),
        path=path,
    )


def load_catalogue(path: Optional[Path] = None) -> Catalogue:
    p = Path(path) if path is not None else DEFAULT_CATALOGUE_PATH
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise CatalogueError(f"cannot read catalogue {p}: {exc}") from exc
    return parse_catalogue(data, str(p))
