"""Reference data for the CNV/SV engine: gene intervals, ClinGen dosage records, benign CNV regions, exon structures.

Every dataset is an EXPLICIT input (file text the caller read and hands over); nothing is fetched at analysis time. Every
dataset declares the assembly it is on, and a dataset on another build than the call set is refused, never lifted over or
mixed (``AssemblyMismatch``).

Absence is kept distinct from emptiness: a ``ReferenceBundle`` field that is ``None`` means "not supplied" (the criteria
that need it are ``not_evaluated``), while an empty tuple means "supplied, and holds nothing here".

Coordinates are 1-based, closed intervals, on canonical chromosome names (1-22, X, Y, MT) as
``clinical.genome_analysis.normalization.normalize_contig`` produces them.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Generic, Iterable, List, Mapping, Optional, Sequence, Tuple, TypeVar

from clinical.genome_analysis.normalization import normalize_contig

ASSEMBLIES: Tuple[str, ...] = ("GRCh37", "GRCh38")

BIOTYPE_PROTEIN_CODING = "protein_coding"

DOSAGE_KIND_GENE = "gene"
DOSAGE_KIND_REGION = "region"

#: ClinGen dosage score meaning "sufficient evidence" (DOSAGE_SCORE_LABELS in geper/pipeline/clingen/models.py). Only this
#: score makes a gene or region "established" HI / TS in Riggs et al. 2020 sections 2A, 2C-2E, 2H-2K.
CLINGEN_ESTABLISHED_SCORE = 3

BENIGN_LOSS = "loss"
BENIGN_GAIN = "gain"


class ReferenceDataError(ValueError):
    """A reference dataset cannot be used (malformed, or it does not say which assembly it is on)."""


class AssemblyMismatch(ReferenceDataError):
    """Two inputs are on different genome builds. Refused: no liftover and no mixing."""


def check_assembly(declared: str, found: Optional[str], what: str) -> str:
    if declared not in ASSEMBLIES:
        raise AssemblyMismatch(f"{what}: assembly {declared!r} is not one of {', '.join(ASSEMBLIES)}")
    if found is None:
        raise ReferenceDataError(f"{what}: the file does not state its assembly; it is refused rather than assumed")
    if found != declared:
        raise AssemblyMismatch(f"{what}: the file is on {found}, the analysis is on {declared}; builds are never mixed")
    return declared


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── records ──────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class GeneInterval:
    symbol: str
    chrom: str
    start: int
    end: int
    biotype: str
    strand: Optional[str] = None  # "+" / "-" / None (unknown)

    @property
    def protein_coding(self) -> bool:
        return self.biotype == BIOTYPE_PROTEIN_CODING


@dataclass(frozen=True)
class DosageRecord:
    """One ClinGen dosage-sensitivity curation: a gene or a recurrent region, with its HI and TS scores (None = not
    evaluated by ClinGen; never read as 0)."""

    kind: str
    identifier: str
    chrom: str
    start: int
    end: int
    hi_score: Optional[int]
    ts_score: Optional[int]
    label: Optional[str] = None

    @property
    def established_hi(self) -> bool:
        return self.hi_score == CLINGEN_ESTABLISHED_SCORE

    @property
    def established_ts(self) -> bool:
        return self.ts_score == CLINGEN_ESTABLISHED_SCORE


@dataclass(frozen=True)
class BenignRegion:
    identifier: str
    chrom: str
    start: int
    end: int
    cnv_type: str  # "loss" | "gain"
    source: str


@dataclass(frozen=True)
class ExonStructure:
    """Transcript structure of one gene (e.g. its MANE Select transcript). Exons are genomic intervals in ascending
    coordinate order; ``cds_start`` <= ``cds_end`` are the genomic CDS bounds (strand-independent)."""

    symbol: str
    chrom: str
    strand: str
    exons: Tuple[Tuple[int, int], ...]
    cds_start: int
    cds_end: int
    transcript: Optional[str] = None
    #: Whether established pathogenic variants are reported in the LAST exon (Riggs 2D-2 vs 2D-3). None = not supplied.
    last_exon_pathogenic_variants: Optional[bool] = None

    def __post_init__(self) -> None:
        if self.strand not in ("+", "-"):
            raise ReferenceDataError(f"exon structure {self.symbol}: strand must be '+' or '-'")
        if not self.exons:
            raise ReferenceDataError(f"exon structure {self.symbol}: no exons")
        prev_end = 0
        for s, e in self.exons:
            if s < 1 or e < s or s <= prev_end:
                raise ReferenceDataError(f"exon structure {self.symbol}: exons must be ascending and non-overlapping")
            prev_end = e
        if not (self.exons[0][0] <= self.cds_start <= self.cds_end <= self.exons[-1][1]):
            raise ReferenceDataError(f"exon structure {self.symbol}: CDS lies outside the exons")

    @property
    def start(self) -> int:
        return self.exons[0][0]

    @property
    def end(self) -> int:
        return self.exons[-1][1]

    @property
    def last_exon(self) -> Tuple[int, int]:
        """The transcript's last exon (3'-most in transcript orientation)."""
        return self.exons[-1] if self.strand == "+" else self.exons[0]

    @property
    def penultimate_exon(self) -> Optional[Tuple[int, int]]:
        if len(self.exons) < 2:
            return None
        return self.exons[-2] if self.strand == "+" else self.exons[1]


@dataclass(frozen=True)
class FunctionalElement:
    identifier: str
    chrom: str
    start: int
    end: int
    kind: str


@dataclass(frozen=True)
class DatasetProvenance:
    """Mirrors the provenance fields of shared/genomic_result.py (a subset of DataSourceProvenance)."""

    source: str
    version: Optional[str]
    content_hash: str
    notes: str
    licence_note: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "status": "version_known" if self.version else "hash_only",
            "version": self.version,
            "release_date": None,
            "content_hash": self.content_hash,
            "hash_algorithm": "sha256",
            "notes": self.notes + (f" Licence: {self.licence_note}" if self.licence_note else ""),
        }


# ── interval index ───────────────────────────────────────────────────────────────────────────────────────────────────

T = TypeVar("T")


class IntervalIndex(Generic[T]):
    """Per-chromosome sorted index; ``overlapping`` returns every item whose [start, end] intersects the query.

    Query cost is O(log n + k + w), w = items whose start lies within the longest item's length left of the query.
    """

    def __init__(self, items: Iterable[T], key: Callable[[T], Tuple[str, int, int]]) -> None:
        by_chrom: Dict[str, List[Tuple[int, int, int, T]]] = {}
        for n, item in enumerate(items):
            chrom, start, end = key(item)
            by_chrom.setdefault(chrom, []).append((start, end, n, item))
        self._starts: Dict[str, List[int]] = {}
        self._rows: Dict[str, List[Tuple[int, int, int, T]]] = {}
        self._max_len: Dict[str, int] = {}
        for chrom, rows in by_chrom.items():
            rows.sort(key=lambda r: (r[0], r[1], r[2]))
            self._rows[chrom] = rows
            self._starts[chrom] = [r[0] for r in rows]
            self._max_len[chrom] = max(r[1] - r[0] + 1 for r in rows)

    def overlapping(self, chrom: str, start: int, end: int) -> List[T]:
        rows = self._rows.get(chrom)
        if not rows:
            return []
        starts = self._starts[chrom]
        hi = bisect.bisect_right(starts, end)
        lo = bisect.bisect_left(starts, start - self._max_len[chrom])
        return [r[3] for r in rows[lo:hi] if r[1] >= start]


# ── bundle ───────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class ReferenceBundle:
    """Everything the interpretation reads. ``None`` = not supplied; an empty tuple = supplied and empty."""

    assembly: str
    genes: Optional[Sequence[GeneInterval]] = None
    dosage: Optional[Sequence[DosageRecord]] = None
    benign_regions: Optional[Sequence[BenignRegion]] = None
    exon_structures: Optional[Mapping[str, ExonStructure]] = None
    #: number of independent haploinsufficiency predictors that call each gene HI (Riggs loss 2H). None = not supplied.
    hi_predictor_counts: Optional[Mapping[str, int]] = None
    functional_elements: Optional[Sequence[FunctionalElement]] = None
    provenance: Sequence[DatasetProvenance] = ()
    _gene_index: Optional[IntervalIndex[GeneInterval]] = field(default=None, init=False, repr=False)
    _dosage_index: Optional[IntervalIndex[DosageRecord]] = field(default=None, init=False, repr=False)
    _benign_index: Optional[IntervalIndex[BenignRegion]] = field(default=None, init=False, repr=False)
    _element_index: Optional[IntervalIndex[FunctionalElement]] = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.assembly not in ASSEMBLIES:
            raise AssemblyMismatch(f"reference bundle assembly {self.assembly!r} is not one of {', '.join(ASSEMBLIES)}")

        def _key(x: Any) -> Tuple[str, int, int]:
            return (x.chrom, x.start, x.end)

        if self.genes is not None:
            self._gene_index = IntervalIndex(self.genes, _key)
        if self.dosage is not None:
            self._dosage_index = IntervalIndex(self.dosage, _key)
        if self.benign_regions is not None:
            self._benign_index = IntervalIndex(self.benign_regions, _key)
        if self.functional_elements is not None:
            self._element_index = IntervalIndex(self.functional_elements, _key)

    def genes_overlapping(self, chrom: str, start: int, end: int) -> Optional[List[GeneInterval]]:
        return None if self._gene_index is None else self._gene_index.overlapping(chrom, start, end)

    def dosage_overlapping(self, chrom: str, start: int, end: int) -> Optional[List[DosageRecord]]:
        return None if self._dosage_index is None else self._dosage_index.overlapping(chrom, start, end)

    def benign_overlapping(self, chrom: str, start: int, end: int) -> Optional[List[BenignRegion]]:
        return None if self._benign_index is None else self._benign_index.overlapping(chrom, start, end)

    def elements_overlapping(self, chrom: str, start: int, end: int) -> Optional[List[FunctionalElement]]:
        return None if self._element_index is None else self._element_index.overlapping(chrom, start, end)


# ── loaders ──────────────────────────────────────────────────────────────────────────────────────────────────────────

_ASSEMBLY_LINE = re.compile(r"^##assembly=(\S+)\s*$")


def _declared_assembly(lines: Sequence[str]) -> Optional[str]:
    for line in lines:
        m = _ASSEMBLY_LINE.match(line)
        if m:
            return m.group(1)
    return None


def _data_rows(lines: Sequence[str]) -> List[List[str]]:
    return [ln.rstrip("\r\n").split("\t") for ln in lines if ln.strip() and not ln.startswith("#")]


def _chrom(value: str, what: str) -> str:
    chrom = normalize_contig(value)
    if chrom is None:
        raise ReferenceDataError(f"{what}: {value!r} is not a primary chromosome")
    return chrom


def _int(value: str, what: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise ReferenceDataError(f"{what}: {value!r} is not an integer") from None
    if n < 1:
        raise ReferenceDataError(f"{what}: {value!r} is not a positive coordinate")
    return n


def _interval(chrom: str, start: str, end: str, what: str) -> Tuple[str, int, int]:
    c, s, e = _chrom(chrom, what), _int(start, what), _int(end, what)
    if e < s:
        raise ReferenceDataError(f"{what}: end {e} precedes start {s}")
    return c, s, e


def load_gene_intervals_tsv(text: str, assembly: str, *, source: str) -> Tuple[List[GeneInterval], DatasetProvenance]:
    """GEPER gene-interval TSV: a ``##assembly=`` line, then ``symbol chrom start end biotype [strand]`` rows."""
    lines = text.splitlines()
    check_assembly(assembly, _declared_assembly(lines), source)
    genes: List[GeneInterval] = []
    for n, row in enumerate(_data_rows(lines), start=1):
        if len(row) < 5:
            raise ReferenceDataError(f"{source} row {n}: needs symbol, chrom, start, end, biotype")
        c, s, e = _interval(row[1], row[2], row[3], f"{source} row {n}")
        strand = row[5] if len(row) > 5 and row[5] in ("+", "-") else None
        genes.append(GeneInterval(row[0].strip().upper(), c, s, e, row[4].strip(), strand))
    return genes, DatasetProvenance(source, None, sha256_text(text), f"{len(genes)} gene intervals on {assembly}.")


# NCBI RefSeq accessions of the GRCh38 primary chromosomes, as used in the MANE summary's GRCh38_chr column.
_REFSEQ_CHROM = {f"NC_{n:06d}": str(n) for n in range(1, 23)}
_REFSEQ_CHROM.update({"NC_000023": "X", "NC_000024": "Y", "NC_012920": "MT"})


def load_mane_summary(
    text: str, assembly: str, *, source: str = "NCBI MANE summary"
) -> Tuple[List[GeneInterval], DatasetProvenance]:
    """Gene intervals from NCBI's MANE summary TSV (the file geper/pipeline/mane reads). MANE is GRCh38-only, so any other
    assembly is refused. Only ``MANE Select`` rows are used; MANE Select transcripts are protein-coding."""
    if assembly != "GRCh38":
        raise AssemblyMismatch(f"{source}: MANE coordinates are GRCh38; the analysis is on {assembly}")
    lines = text.splitlines()
    header = next((ln for ln in lines if ln.startswith("#") and "symbol" in ln), None)
    if header is None:
        raise ReferenceDataError(f"{source}: header row not found")
    cols = header.lstrip("#").split("\t")
    need = ("symbol", "MANE_status", "GRCh38_chr", "chr_start", "chr_end", "chr_strand")
    if any(c not in cols for c in need):
        raise ReferenceDataError(f"{source}: missing columns {[c for c in need if c not in cols]}")
    ix = {c: cols.index(c) for c in need}
    genes: List[GeneInterval] = []
    for n, row in enumerate(_data_rows(lines), start=1):
        if row[ix["MANE_status"]] != "MANE Select":
            continue
        chrom = _REFSEQ_CHROM.get(row[ix["GRCh38_chr"]].split(".")[0])
        if chrom is None:
            continue  # alt/patch scaffold: not a primary chromosome
        _, s, e = _interval(chrom, row[ix["chr_start"]], row[ix["chr_end"]], f"{source} row {n}")
        strand = row[ix["chr_strand"]] if row[ix["chr_strand"]] in ("+", "-") else None
        genes.append(GeneInterval(row[ix["symbol"]].strip().upper(), chrom, s, e, BIOTYPE_PROTEIN_CODING, strand))
    return genes, DatasetProvenance(source, None, sha256_text(text), f"{len(genes)} MANE Select genes on GRCh38.")


_CLINGEN_BUILD = re.compile(r"Genomic Locations are reported on (GRCh3[78])")
_CLINGEN_LOCATION = re.compile(r"^(chr[0-9XYMT]+|[0-9XYMT]+):\s*(\d+)-(\d+)$")


def _score(value: Optional[str]) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None  # "Not yet evaluated" and blanks stay None: never read as 0


def load_clingen_dosage_tsv(
    text: str, assembly: str, *, source: str = "ClinGen dosage sensitivity"
) -> Tuple[List[DosageRecord], DatasetProvenance, List[str]]:
    """ClinGen's dosage curation download (gene list ``ClinGen_gene_curation_list_<build>.tsv`` or region list
    ``ClinGen_region_curation_list_<build>.tsv``). The preamble's "Genomic Locations are reported on <build>" line is
    required and checked against ``assembly``. Gene rows are parsed with the existing
    ``geper/pipeline/clingen/utils.py::parse_dosage_row`` (symbol and scores); the ``Genomic Location`` column, which that
    parser does not read, is parsed here. Rows without a usable location are skipped and reported in the third value."""
    from pipeline.clingen.utils import parse_dosage_row  # existing parser; imported lazily (it pulls requests/config)

    lines = text.splitlines()
    build = next((m.group(1) for ln in lines if ln.startswith("#") for m in [_CLINGEN_BUILD.search(ln)] if m), None)
    check_assembly(assembly, build, source)
    header_line = next(
        (ln for ln in lines if ln.lstrip("#").split("\t")[0].strip() in ("Gene Symbol", "ISCA ID")),
        None,
    )
    if header_line is None:
        raise ReferenceDataError(f"{source}: header row ('Gene Symbol' or 'ISCA ID') not found")
    cols = [c.strip() for c in header_line.lstrip("#").split("\t")]
    kind = DOSAGE_KIND_GENE if cols[0] == "Gene Symbol" else DOSAGE_KIND_REGION
    if "Genomic Location" not in cols:
        raise ReferenceDataError(f"{source}: no 'Genomic Location' column")
    records: List[DosageRecord] = []
    skipped: List[str] = []
    version = next((ln.lstrip("#").strip() for ln in lines[1:3] if re.search(r"\d{4}", ln)), None)
    for raw in lines:
        if not raw.strip() or raw.startswith("#"):
            continue
        cells = raw.rstrip("\r\n").split("\t")
        row = {c: (cells[i] if i < len(cells) else "") for i, c in enumerate(cols)}
        loc = _CLINGEN_LOCATION.match(row.get("Genomic Location", "").replace(" ", ""))
        chrom = normalize_contig(loc.group(1)) if loc else None
        ident = row.get(cols[0], "").strip()
        if loc is None or chrom is None:
            skipped.append(f"{ident or '?'}: no usable Genomic Location")
            continue
        start, end = int(loc.group(2)), int(loc.group(3))
        if kind == DOSAGE_KIND_GENE:
            parsed = parse_dosage_row(row)
            if parsed is None:
                skipped.append(f"{ident or '?'}: no gene symbol")
                continue
            records.append(
                DosageRecord(
                    kind,
                    parsed.gene_symbol,
                    chrom,
                    start,
                    end,
                    parsed.haploinsufficiency_score,
                    parsed.triplosensitivity_score,
                )
            )
        else:
            records.append(
                DosageRecord(
                    kind,
                    ident,
                    chrom,
                    start,
                    end,
                    _score(row.get("Haploinsufficiency Score")),
                    _score(row.get("Triplosensitivity Score")),
                    row.get("ISCA Region Name") or None,
                )
            )
    prov = DatasetProvenance(
        source,
        version,
        sha256_text(text),
        f"{len(records)} ClinGen {kind} dosage curations on {assembly}; {len(skipped)} rows skipped.",
        "ClinGen data terms of use apply (clinicalgenome.org); check before redistribution.",
    )
    return records, prov, skipped


def load_benign_regions_tsv(text: str, assembly: str, *, source: str) -> Tuple[List[BenignRegion], DatasetProvenance]:
    """GEPER benign-CNV TSV: a ``##assembly=`` line, then ``id chrom start end loss|gain source`` rows. The deployer is
    responsible for what counts as "established benign" (Riggs et al. 2020 cite >1% population frequency)."""
    lines = text.splitlines()
    check_assembly(assembly, _declared_assembly(lines), source)
    out: List[BenignRegion] = []
    for n, row in enumerate(_data_rows(lines), start=1):
        if len(row) < 6 or row[4] not in (BENIGN_LOSS, BENIGN_GAIN):
            raise ReferenceDataError(f"{source} row {n}: needs id, chrom, start, end, loss|gain, source")
        c, s, e = _interval(row[1], row[2], row[3], f"{source} row {n}")
        out.append(BenignRegion(row[0], c, s, e, row[4], row[5]))
    return out, DatasetProvenance(source, None, sha256_text(text), f"{len(out)} established benign CNV regions.")


def load_exon_structures_json(
    text: str, assembly: str, *, source: str
) -> Tuple[Dict[str, ExonStructure], DatasetProvenance]:
    """``{"assembly": "...", "genes": {SYMBOL: {chrom, strand, exons: [[s, e], ...], cds_start, cds_end, transcript?,
    last_exon_pathogenic_variants?}}}``."""
    doc = json.loads(text)
    if not isinstance(doc, dict) or not isinstance(doc.get("genes"), dict):
        raise ReferenceDataError(f"{source}: expected an object with 'assembly' and 'genes'")
    check_assembly(assembly, doc.get("assembly"), source)
    out: Dict[str, ExonStructure] = {}
    for symbol, g in doc["genes"].items():
        try:
            lepv = g.get("last_exon_pathogenic_variants")
            out[symbol.upper()] = ExonStructure(
                symbol=symbol.upper(),
                chrom=_chrom(str(g["chrom"]), f"{source} {symbol}"),
                strand=g["strand"],
                exons=tuple((int(s), int(e)) for s, e in g["exons"]),
                cds_start=int(g["cds_start"]),
                cds_end=int(g["cds_end"]),
                transcript=g.get("transcript"),
                last_exon_pathogenic_variants=lepv if isinstance(lepv, bool) else None,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ReferenceDataError(f"{source} {symbol}: {exc}") from None
    return out, DatasetProvenance(source, None, sha256_text(text), f"{len(out)} exon structures on {assembly}.")
