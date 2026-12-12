"""Variant identity and VCF intake. Everything here runs locally."""
import gzip
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import SomaError

MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024 * 1024
MAX_VARIANTS = 200_000

_CANONICAL = {str(n) for n in range(1, 23)} | {"X", "Y", "MT"}
_BASES = re.compile(r"^[ACGTN]+$")
_CHR1_LENGTHS = {"248956422": "GRCh38", "249250621": "GRCh37"}


def canonical_chrom(name):
    """'chr1' -> '1', 'chrM' -> 'MT'. None for any other contig."""
    token = str(name or "").strip()
    if token[:3].lower() == "chr":
        token = token[3:]
    token = token.upper()
    if token == "M":
        return "MT"
    return token if token in _CANONICAL else None


def canonical_assembly(name):
    token = str(name or "").strip().lower()
    if token in ("grch38", "hg38"):
        return "GRCh38"
    if token in ("grch37", "hg19"):
        return "GRCh37"
    return None


def variant_key(chrom, pos, ref, alt):
    """(chrom, pos, ref, alt) with shared leading and trailing bases removed.

    This makes differently padded spellings equal. It does NOT left-align
    indels inside repeats, which needs the reference genome.
    """
    ref, alt, pos = ref.upper(), alt.upper(), int(pos)
    while len(ref) > 1 and len(alt) > 1 and ref[-1] == alt[-1]:
        ref, alt = ref[:-1], alt[:-1]
    while len(ref) > 1 and len(alt) > 1 and ref[0] == alt[0]:
        ref, alt, pos = ref[1:], alt[1:], pos + 1
    return (canonical_chrom(chrom) or str(chrom), pos, ref, alt)


@dataclass
class VcfFile:
    name: str
    sha256: str
    assembly: str
    sample: str
    variants: set = field(default_factory=set)
    skipped_symbolic: int = 0
    skipped_no_call: int = 0
    skipped_other_contig: int = 0


def _detect_assembly(header_lines):
    found = set()
    for line in header_lines:
        lower = line.lower()
        if lower.startswith(("##reference=", "##assembly=", "##contig=")):
            for token in re.findall(r"grch3[78]|hg38|hg19", lower):
                found.add(canonical_assembly(token))
        match = re.match(r"##contig=<.*\bid=(?:chr)?1[,>]", lower)
        if match:
            length = re.search(r"\blength=(\d+)", lower)
            if length and length.group(1) in _CHR1_LENGTHS:
                found.add(_CHR1_LENGTHS[length.group(1)])
    if len(found) > 1:
        raise SomaError("The VCF header names both GRCh37 and GRCh38. Fix the file before comparing.")
    return found.pop() if found else None


def _called_alleles(columns):
    """Indexes of ALT alleles the sample carries; None if genotype is absent."""
    if len(columns) < 10:
        return None
    keys = columns[8].split(":")
    if "GT" not in keys:
        return None
    values = columns[9].split(":")
    index = keys.index("GT")
    genotype = values[index] if index < len(values) else "."
    return {int(a) for a in re.split(r"[/|]", genotype) if a.isdigit() and a != "0"}


def read_vcf(path, assembly=None):
    """Parse a .vcf or .vcf.gz file. Raises SomaError for anything doubtful."""
    path = Path(str(path).strip().strip('"').strip("'")).expanduser()
    lower = path.name.lower()
    if not lower.endswith((".vcf", ".vcf.gz")):
        raise SomaError("Only .vcf and .vcf.gz files can be compared.")
    if not path.is_file():
        raise SomaError(f"File not found: {path}")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise SomaError(f"File is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")

    declared = None
    if assembly:
        declared = canonical_assembly(assembly)
        if declared is None:
            raise SomaError("Assembly must be GRCh37 or GRCh38.")

    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)

    header, sample, columns_seen = [], "", False
    result = VcfFile(name=path.name, sha256=digest.hexdigest(), assembly="", sample="")
    opener = gzip.open if lower.endswith(".gz") else open
    read_bytes = 0
    try:
        with opener(path, "rt", encoding="utf-8-sig") as handle:
            number = 0
            while True:
                line = handle.readline(MAX_FILE_BYTES)
                if not line:
                    break
                number += 1
                read_bytes += len(line)
                if read_bytes > MAX_TEXT_BYTES:
                    raise SomaError("File is too large after decompression.")
                line = line.rstrip("\r\n")
                if not line:
                    continue
                if line.startswith("##"):
                    header.append(line)
                    continue
                if line.startswith("#CHROM"):
                    names = line.split("\t")
                    if len(names) > 10:
                        raise SomaError("The VCF has several samples. Provide a single-sample VCF.")
                    sample = names[9] if len(names) == 10 else ""
                    columns_seen = True
                    continue
                if not columns_seen:
                    raise SomaError("Not a valid VCF: the #CHROM header line is missing.")
                _read_record(line, number, result)
                if len(result.variants) > MAX_VARIANTS:
                    raise SomaError(f"The VCF has more than {MAX_VARIANTS:,} variants.")
    except (OSError, EOFError, UnicodeDecodeError) as error:
        raise SomaError(f"Could not read the file ({type(error).__name__}). Is it a valid VCF?") from error

    if not columns_seen:
        raise SomaError("Not a valid VCF: the #CHROM header line is missing.")
    detected = _detect_assembly(header)
    if declared and detected and declared != detected:
        raise SomaError(f"You said {declared}, but the VCF header says {detected}.")
    result.assembly = declared or detected
    if not result.assembly:
        raise SomaError("The VCF header does not state the genome assembly. Upload again and add GRCh37 or GRCh38.")
    result.sample = sample
    return result


def _read_record(line, number, result):
    columns = line.split("\t")
    if len(columns) < 5 or not columns[1].isdigit() or int(columns[1]) < 1:
        raise SomaError(f"Line {number} is not a valid VCF record.")
    chrom, pos, ref, alts = columns[0], int(columns[1]), columns[3].upper(), columns[4]
    if not _BASES.match(ref):
        raise SomaError(f"Line {number} has an invalid REF allele.")
    if alts == ".":
        return
    called = _called_alleles(columns)
    for index, alt in enumerate(alts.split(","), start=1):
        if called is not None and index not in called:
            result.skipped_no_call += 1
        elif not _BASES.match(alt.upper()):
            result.skipped_symbolic += 1
        elif canonical_chrom(chrom) is None:
            result.skipped_other_contig += 1
        else:
            result.variants.add(variant_key(chrom, pos, ref, alt))
