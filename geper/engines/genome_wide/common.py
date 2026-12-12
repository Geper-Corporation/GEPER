"""Shared pieces of the genome-wide observation analyses: assemblies, chromosome naming, the observation-finding shape.

Chromosome lengths are the primary-assembly lengths also held by clinical/genome_analysis/reference.py (GRCh37 = GRCh37.p13,
GRCh38 = GRCh38.p14 primary chromosomes); geper/tests/test_engine_genome_wide_common.py pins the two tables together. They are
copied, not imported, because clinical/ is not shipped in every image that ships geper/.
"""

from __future__ import annotations

import gzip
import hashlib
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

ENGINE_NAME = "geper.engines.genome_wide"
ENGINE_VERSION = "1.0.0"
REGISTRY_STATUS = "no_registry_layer"
REGISTRY_NOTE = (
    "No registry layer exists for this analysis: shared/analysis_registry.py has no row for it and adding one is an owner "
    "decision. The result is an engineering observation, not a validated test result."
)

AUTOSOMES: Tuple[str, ...] = tuple(str(i) for i in range(1, 23))
SEX_CHROMOSOMES: Tuple[str, ...] = ("X", "Y")
MITOCHONDRIAL: Tuple[str, ...] = ("MT",)

AUTOSOME_LENGTHS: Dict[str, Dict[str, int]] = {
    "GRCh37": {
        "1": 249250621, "2": 243199373, "3": 198022430, "4": 191154276, "5": 180915260, "6": 171115067,
        "7": 159138663, "8": 146364022, "9": 141213431, "10": 135534747, "11": 135006516, "12": 133851895,
        "13": 115169878, "14": 107349540, "15": 102531392, "16": 90354753, "17": 81195210, "18": 78077248,
        "19": 59128983, "20": 63025520, "21": 48129895, "22": 51304566,
    },
    "GRCh38": {
        "1": 248956422, "2": 242193529, "3": 198295559, "4": 190214555, "5": 181538259, "6": 170805979,
        "7": 159345973, "8": 145138636, "9": 138394717, "10": 133797422, "11": 135086622, "12": 133275309,
        "13": 114364328, "14": 107043718, "15": 101991189, "16": 90338345, "17": 83257441, "18": 80373285,
        "19": 58617616, "20": 64444167, "21": 46709983, "22": 50818468,
    },
}  # fmt: skip
SEX_CHROMOSOME_LENGTHS: Dict[str, Dict[str, int]] = {
    "GRCh37": {"X": 155270560, "Y": 59373566},
    "GRCh38": {"X": 156040895, "Y": 57227415},
}
ASSEMBLIES: Tuple[str, ...] = tuple(AUTOSOME_LENGTHS)

# Assay types a caller may declare. Genome-wide dosage and ROH need genome-wide, evenly distributed data.
ASSAY_WGS = "wgs"
ASSAY_ARRAY = "array"
ASSAY_EXOME = "exome"
ASSAY_PANEL = "panel"
ASSAY_TYPES: Tuple[str, ...] = (ASSAY_WGS, ASSAY_ARRAY, ASSAY_EXOME, ASSAY_PANEL)


class GenomeWideRefusal(ValueError):
    """The analysis cannot run on this input (wrong assay, assembly or naming contradiction, malformed input). ``reasons``
    are machine codes; nothing is repaired or defaulted."""

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("refused: " + ", ".join(self.reasons))


def canonical_chrom(name: str) -> str:
    """``chr1`` / ``1`` -> ``1``; ``chrX`` -> ``X``; ``chrM`` / ``MT`` / ``M`` -> ``MT``. Other names are returned unchanged."""
    bare = name[3:] if name.lower().startswith("chr") else name
    if bare.upper() in ("M", "MT"):
        return "MT"
    if bare.upper() in ("X", "Y"):
        return bare.upper()
    return bare


def naming_style(names: Sequence[str]) -> str:
    """``"chr"`` when every primary chromosome name carries the prefix, ``"bare"`` when none does. Raises on a mixture: a file
    that mixes conventions is refused rather than guessed at."""
    primary = [n for n in names if canonical_chrom(n) in AUTOSOMES + SEX_CHROMOSOMES + MITOCHONDRIAL]
    styles = {("chr" if n.lower().startswith("chr") else "bare") for n in primary}
    if len(styles) > 1:
        raise GenomeWideRefusal(["chromosome_naming_mixed:chr_and_bare"])
    return styles.pop() if styles else "bare"


def check_assembly(assembly: str) -> None:
    if assembly not in ASSEMBLIES:
        raise GenomeWideRefusal([f"assembly_unsupported:{assembly}"])


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def observation_finding(
    *,
    finding_id: str,
    locus: Mapping[str, Any],
    classification: str,
    category: str,
    scheme: str,
    raw_record: Mapping[str, Any],
    confirm_with: str,
) -> Dict[str, Any]:
    """A finding in the shape ``geper-genomic-result/1`` uses, for an OBSERVATION: always ``call_status`` uncertain (never a
    detected call), category ``unclassified`` or ``uncertain`` (never positive, never benign), and the confirmatory test named."""
    if category not in ("unclassified", "uncertain"):
        raise ValueError("an observation is never positive or benign")
    return {
        "finding_id": finding_id,
        "locus": dict(locus),
        "call_status": "uncertain",
        "interpretation": {
            "scheme": scheme,
            "classification": classification,
            "category": category,
            "ruleset": f"{ENGINE_NAME} {ENGINE_VERSION}",
            "confirm_with": confirm_with,
            "kind": "observation",
        },
        "evidence": [],
        "raw_record": dict(raw_record),
    }


# ── minimal genotype VCF reader (single sample) ──────────────────────────────────────────────────────────────────────────────


def _open_text(path: str) -> Any:
    if path.endswith((".gz", ".bgz")):
        return gzip.open(path, "rt", encoding="utf-8")
    return open(path, "r", encoding="utf-8")


def read_vcf_header(path: str) -> Tuple[List[str], List[str]]:
    """(meta lines, sample names). Raises GenomeWideRefusal when there is no ``#CHROM`` line before the first record."""
    meta: List[str] = []
    with _open_text(path) as fh:
        for line in fh:
            if line.startswith("##"):
                meta.append(line.rstrip("\n"))
            elif line.startswith("#CHROM"):
                cols = line.rstrip("\n").split("\t")
                return meta, cols[9:]
            elif line.strip():
                break
    raise GenomeWideRefusal(["vcf_header_missing"])


def contig_lengths_from_header(meta: Sequence[str]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for line in meta:
        if not line.startswith("##contig=<"):
            continue
        body = line[len("##contig=<") :].rstrip(">")
        fields = dict(part.split("=", 1) for part in body.split(",") if "=" in part)
        if "ID" in fields and fields.get("length", "").isdigit():
            out[fields["ID"]] = int(fields["length"])
    return out


def check_header_assembly(meta: Sequence[str], assembly: str) -> List[str]:
    """Reasons the VCF header contradicts the declared assembly (``##contig`` lengths of primary chromosomes)."""
    expected = {**AUTOSOME_LENGTHS[assembly], **SEX_CHROMOSOME_LENGTHS[assembly]}
    problems = []
    for name, length in contig_lengths_from_header(meta).items():
        c = canonical_chrom(name)
        if c in expected and expected[c] != length:
            problems.append(f"contig_length_contradicts_{assembly}:{name}={length}")
    return problems


def iter_genotypes(path: str, sample: Optional[str] = None) -> Iterator[Tuple[str, int, str, str, str, str]]:
    """(chrom, pos, ref, alt, filter, gt) for one sample. ``gt`` is the raw GT string ('' when FORMAT has no GT)."""
    _, samples = read_vcf_header(path)
    if not samples:
        raise GenomeWideRefusal(["vcf_has_no_sample_columns"])
    if sample is None:
        if len(samples) != 1:
            raise GenomeWideRefusal(["multi_sample_vcf_requires_sample"])
        idx = 9
    else:
        if sample not in samples:
            raise GenomeWideRefusal(["sample_not_in_vcf"])
        idx = 9 + samples.index(sample)
    with _open_text(path) as fh:
        for line_no, line in enumerate(fh, start=1):
            if line.startswith("#") or not line.strip():
                continue
            cols = line.rstrip("\n").split("\t")
            if len(cols) <= idx:
                raise GenomeWideRefusal([f"vcf_record_malformed:line{line_no}"])
            try:
                pos = int(cols[1])
            except ValueError as exc:
                raise GenomeWideRefusal([f"vcf_position_invalid:line{line_no}"]) from exc
            keys = cols[8].split(":")
            values = cols[idx].split(":")
            gt = values[keys.index("GT")] if "GT" in keys and keys.index("GT") < len(values) else ""
            yield cols[0], pos, cols[3], cols[4], cols[6], gt


def genotype_class(gt: str) -> str:
    """``hom`` / ``het`` / ``missing`` for a biallelic GT string (phased or unphased). Haploid calls are ``missing``: this
    module never interprets ploidy."""
    alleles = gt.replace("|", "/").split("/")
    if len(alleles) != 2 or "." in alleles or "" in alleles:
        return "missing"
    return "hom" if alleles[0] == alleles[1] else "het"
