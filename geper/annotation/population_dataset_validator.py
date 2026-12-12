"""
Validate a population allele-frequency sites VCF before GEPER may use it, and write its provenance manifest.

Built for the GenomeIndia (GI-DB) delivery (annotation/genome_india.py, docs/india_readiness/01_GENOME_INDIA_GI_DB.md), and
usable for any licensed local frequency file in the same shape. It answers, before a single variant is looked up:

* Is it GRCh38? Every ``##contig`` with a length must match the GRCh38 primary-assembly length for that name, and at least
  chromosome 1 must be declared. A GRCh37 file (chr1 = 249,250,621) is refused: a coordinate collision between builds gives
  silently wrong frequencies.
* Is it a SITES file? A file with sample columns carries individual genotypes. GEPER must never hold a population cohort's
  individual-level data under a summary-statistics licence, so a file with a FORMAT column or samples is refused.
* Are the numbers sane? AF, AC and AN declared in the header (AF/AC with Number=A); every AF within [0, 1]; AF consistent
  with AC/AN where all three are present; REF/ALT plain bases; positions sorted within each contig; no duplicate
  chrom/pos/ref/alt.
* Is it indexed? A ``.tbi`` or ``.csi`` beside a bgzip-compressed file (the lookup uses tabix).

The output is a JSON manifest: file SHA-256, size, release and licence reference supplied by the operator, record and contig
counts, the checks run and their results, and the validator version. ``genome_india.py`` already refuses a file whose SHA-256
does not match configuration; the manifest is the reviewed record of *why* that hash was trusted. A failed check is listed
with its first examples and the manifest's ``valid`` is false. Nothing here is a licence check: the licence fields are
recorded as given, and Legal must back them.

Command line::

    python -m annotation.population_dataset_validator FILE.vcf.gz --release GI-2025-01 \\
        --licence-reference DBT/xxx --source "GenomeIndia (GI-DB)" --out manifest.json
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterator, List, Optional, Sequence, TextIO, Tuple

VALIDATOR_VERSION = "1.0.0"
MANIFEST_SCHEMA = "geper.population_dataset_manifest/1"

#: GRCh38 primary-assembly sequence lengths (GCA_000001405.15). The same values ship in every GRCh38 FASTA index.
GRCH38_LENGTHS: Dict[str, int] = {
    "1": 248956422, "2": 242193529, "3": 198295559, "4": 190214555, "5": 181538259, "6": 170805979,
    "7": 159345973, "8": 145138636, "9": 138394717, "10": 133797422, "11": 135086622, "12": 133275309,
    "13": 114364328, "14": 107043718, "15": 101991189, "16": 90338345, "17": 83257441, "18": 80373285,
    "19": 58617616, "20": 64444167, "21": 46709983, "22": 50818468, "X": 156040895, "Y": 57227415, "M": 16569,
}  # fmt: skip
GRCH37_CHR1_LENGTH = 249250621

_CONTIG_RE = re.compile(r"^##contig=<(.*)>$")
_INFO_RE = re.compile(r"^##INFO=<ID=([^,>]+),Number=([^,>]+),Type=([^,>]+)")
_BASES_RE = re.compile(r"^[ACGTN]+$")
_MAX_EXAMPLES = 5


def _norm_contig(name: str) -> str:
    n = name[3:] if name.lower().startswith("chr") else name
    return "M" if n.upper() in ("M", "MT") else n.upper() if n.upper() in ("X", "Y") else n


@dataclass
class Check:
    name: str
    passed: bool = True
    detail: str = ""
    examples: List[str] = field(default_factory=list)

    def fail(self, example: str) -> None:
        self.passed = False
        if len(self.examples) < _MAX_EXAMPLES:
            self.examples.append(example)


def _open_text(path: str) -> TextIO:
    with open(path, "rb") as probe:
        magic = probe.read(2)
    if magic == b"\x1f\x8b":
        return gzip.open(path, "rt", encoding="utf-8", newline="")
    return open(path, "r", encoding="utf-8", newline="")


def _is_gzip(path: str) -> bool:
    with open(path, "rb") as probe:
        return probe.read(2) == b"\x1f\x8b"


def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _info_map(info: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item in info.split(";"):
        if "=" in item:
            k, v = item.split("=", 1)
            out[k] = v
    return out


def _floats(value: Optional[str]) -> Optional[List[float]]:
    if value is None:
        return None
    try:
        return [float(x) for x in value.split(",")]
    except ValueError:
        return None


def validate(path: str, lines: Optional[Iterator[str]] = None) -> Tuple[Dict[str, object], List[Check]]:
    """Run every check. Returns (summary, checks). `lines` lets tests feed text without a file."""
    checks = {
        n: Check(n)
        for n in (
            "fileformat",
            "grch38_contigs",
            "sites_only",
            "info_fields_declared",
            "record_syntax",
            "af_range",
            "af_matches_ac_an",
            "sorted",
            "no_duplicates",
            "compressed_and_indexed",
        )
    }
    declared_contigs: Dict[str, Optional[int]] = {}
    info_fields: Dict[str, Tuple[str, str]] = {}
    saw_fileformat = False
    header_columns: Optional[List[str]] = None
    records = 0
    contigs_seen: List[str] = []
    last: Dict[str, int] = {}
    seen_keys: set = set()

    stream = lines if lines is not None else _open_text(path)
    try:
        for raw in stream:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            if line.startswith("##"):
                if line.startswith("##fileformat=VCF"):
                    saw_fileformat = True
                m = _CONTIG_RE.match(line)
                if m:
                    attrs = dict(p.split("=", 1) for p in m.group(1).split(",") if "=" in p)
                    length = attrs.get("length")
                    declared_contigs[attrs.get("ID", "")] = int(length) if length and length.isdigit() else None
                m = _INFO_RE.match(line)
                if m:
                    info_fields[m.group(1)] = (m.group(2), m.group(3))
                continue
            if line.startswith("#CHROM"):
                header_columns = line[1:].split("\t")
                continue
            fields = line.split("\t")
            records += 1
            if len(fields) < 8:
                checks["record_syntax"].fail(f"line {records}: {len(fields)} columns")
                continue
            if len(fields) > 8:
                checks["sites_only"].fail(f"record {records} ({fields[0]}:{fields[1]}) has FORMAT/sample columns")
            chrom, pos_s, _id, ref, alt = fields[0], fields[1], fields[2], fields[3].upper(), fields[4].upper()
            if not pos_s.isdigit():
                checks["record_syntax"].fail(f"{chrom}:{pos_s} position is not an integer")
                continue
            pos = int(pos_s)
            alts = alt.split(",")
            if not _BASES_RE.match(ref) or not all(_BASES_RE.match(a) for a in alts):
                checks["record_syntax"].fail(f"{chrom}:{pos} REF/ALT {ref}/{alt} is not plain bases")
            if chrom not in last:
                contigs_seen.append(chrom)
            elif pos < last[chrom]:
                checks["sorted"].fail(f"{chrom}:{pos} after {chrom}:{last[chrom]}")
            last[chrom] = pos
            for a in alts:
                key = (chrom, pos, ref, a)
                if key in seen_keys:
                    checks["no_duplicates"].fail(f"{chrom}:{pos} {ref}>{a}")
                seen_keys.add(key)
            info = _info_map(fields[7])
            afs = _floats(info.get("AF"))
            acs = _floats(info.get("AC"))
            an = _floats(info.get("AN"))
            if afs is None:
                checks["af_range"].fail(f"{chrom}:{pos} has no parsable AF")
                continue
            if len(afs) != len(alts):
                checks["record_syntax"].fail(f"{chrom}:{pos} has {len(alts)} ALT but {len(afs)} AF values")
            for value in afs:
                if not 0.0 <= value <= 1.0:
                    checks["af_range"].fail(f"{chrom}:{pos} AF={value}")
            if acs is not None and an and an[0] > 0 and len(acs) == len(afs):
                for ac_v, af_v in zip(acs, afs):
                    if abs(ac_v / an[0] - af_v) > max(1e-4, 0.5 / an[0]):
                        checks["af_matches_ac_an"].fail(f"{chrom}:{pos} AF={af_v} but AC/AN={ac_v:g}/{an[0]:g}")
    finally:
        if lines is None:
            stream.close()

    if not saw_fileformat:
        checks["fileformat"].fail("no ##fileformat=VCF header line")
    if header_columns is None:
        checks["fileformat"].fail("no #CHROM header line")
    elif len(header_columns) > 8:
        checks["sites_only"].fail(f"header declares {len(header_columns) - 8} FORMAT/sample column(s)")

    g = checks["grch38_contigs"]
    chr1 = next((length for name, length in declared_contigs.items() if _norm_contig(name) == "1"), None)
    if chr1 is None:
        g.fail("no ##contig line with a length for chromosome 1; the build cannot be confirmed")
    elif chr1 == GRCH37_CHR1_LENGTH:
        g.fail("chromosome 1 length 249250621 is GRCh37; GEPER's population lookups are GRCh38 only")
    for name, length in declared_contigs.items():
        expected = GRCH38_LENGTHS.get(_norm_contig(name))
        if expected is not None and length is not None and length != expected:
            g.fail(f"{name} length {length} != GRCh38 {expected}")
    undeclared = [c for c in contigs_seen if c not in declared_contigs]
    if undeclared:
        g.fail(f"records on contigs with no ##contig line: {', '.join(undeclared[:_MAX_EXAMPLES])}")

    for name, number in (("AF", "A"), ("AC", "A"), ("AN", "1")):
        declared = info_fields.get(name)
        if declared is None:
            checks["info_fields_declared"].fail(f"INFO {name} not declared")
        elif declared[0] != number:
            checks["info_fields_declared"].fail(f"INFO {name} declared Number={declared[0]}, expected {number}")

    c = checks["compressed_and_indexed"]
    if lines is not None:
        c.detail = "not checked (validated from a text stream)"
    else:
        if not _is_gzip(path):
            c.fail("file is not bgzip/gzip compressed")
        if not (os.path.exists(path + ".tbi") or os.path.exists(path + ".csi")):
            c.fail("no .tbi or .csi index beside the file")

    summary = {
        "records": records,
        "contigs_with_records": contigs_seen,
        "declared_contigs": len(declared_contigs),
        "valid": all(ch.passed for ch in checks.values()),
    }
    return summary, list(checks.values())


def build_manifest(
    path: str, *, release: str, licence_reference: str, source: str, licence_granted_by: Optional[str] = None
) -> Dict[str, object]:
    summary, checks = validate(path)
    return {
        "schema": MANIFEST_SCHEMA,
        "validator_version": VALIDATOR_VERSION,
        "validated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "release": release,
        "assembly": "GRCh38",
        "licence_reference": licence_reference,
        "licence_granted_by": licence_granted_by,
        "licence_note": "Recorded as supplied by the operator. Not verified by software; Legal must hold the licence.",
        "file": {"name": os.path.basename(path), "size_bytes": os.path.getsize(path), "sha256": sha256_of(path)},
        "summary": summary,
        "checks": [
            {"name": ch.name, "passed": ch.passed, "detail": ch.detail, "examples": ch.examples} for ch in checks
        ],
        "valid": summary["valid"],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("vcf")
    parser.add_argument("--release", required=True)
    parser.add_argument("--licence-reference", required=True)
    parser.add_argument("--licence-granted-by")
    parser.add_argument("--source", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    manifest = build_manifest(
        args.vcf,
        release=args.release,
        licence_reference=args.licence_reference,
        source=args.source,
        licence_granted_by=args.licence_granted_by,
    )
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)
    failed = [c["name"] for c in manifest["checks"] if not c["passed"]]  # type: ignore[index]
    print(f"{'VALID' if manifest['valid'] else 'INVALID'}: {manifest['file']['sha256']}" + (f" (failed: {', '.join(failed)})" if failed else ""))  # type: ignore[index]
    return 0 if manifest["valid"] else 2


if __name__ == "__main__":
    sys.exit(main())
