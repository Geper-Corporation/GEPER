"""
Make FreeBayes' VCF conform to the VCF 4.2 spec's reserved-key types (QA_REPORT.md QA-F14).

FreeBayes declares `##FORMAT=<ID=GQ,...,Type=Float,...>`, but the spec reserves GQ as an Integer (a phred-scaled genotype quality), and
EBI's vcf-validator rejects the file with "FORMAT GQ metadata Type is not Integer". Strict consumers (a LIMS import, a submission) reject
it the same way. The header is rewritten to `Type=Integer` and every GQ value is rounded half-up to an integer; "." stays ".". No other
field is touched.
"""

from __future__ import annotations

import math
import os
import re
import tempfile
from pathlib import Path

_GQ_HEADER = re.compile(r"^(##FORMAT=<ID=GQ,)(.*?)\bType=Float\b(.*)$")


def _round_gq(value: str) -> str:
    try:
        number = float(value)
    except ValueError:
        return value  # "." or anything unparsable is left exactly as written
    if not math.isfinite(number):
        return value
    return str(int(math.floor(number + 0.5)))


def conform_line(line: str) -> str:
    """One VCF line (without its newline) with GQ conformed: the GQ FORMAT header retyped, a record's GQ values rounded."""
    if line.startswith("##"):
        m = _GQ_HEADER.match(line)
        return f"{m.group(1)}{m.group(2)}Type=Integer{m.group(3)}" if m else line
    if line.startswith("#") or not line:
        return line
    cols = line.split("\t")
    if len(cols) < 10:
        return line
    keys = cols[8].split(":")
    if "GQ" not in keys:
        return line
    i = keys.index("GQ")
    for s in range(9, len(cols)):
        values = cols[s].split(":")
        if i < len(values):
            values[i] = _round_gq(values[i])
            cols[s] = ":".join(values)
    return "\t".join(cols)


def conform_gq_to_integer(vcf_path: str) -> bool:
    """Rewrite an uncompressed VCF in place (atomically) when it declares GQ as Float. Returns whether the file was changed."""
    path = Path(vcf_path)
    with path.open("r", encoding="utf-8", newline="") as src:
        if not any(_GQ_HEADER.match(line.rstrip("\r\n")) for line in src if line.startswith("##")):
            return False
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with (
            os.fdopen(fd, "w", encoding="utf-8", newline="") as dst,
            path.open("r", encoding="utf-8", newline="") as src,
        ):
            for line in src:
                body = line.rstrip("\r\n")
                dst.write(conform_line(body) + line[len(body) :])
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True
