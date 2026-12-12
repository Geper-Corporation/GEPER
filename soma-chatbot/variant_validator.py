"""Conservative identity checks for records returned by the ClinVar tools.

A missing field is reported as unverified; it is never treated as a match.
"""
import re

_AMINO_ACIDS = {
    "ala": "a", "arg": "r", "asn": "n", "asp": "d", "cys": "c", "gln": "q",
    "glu": "e", "gly": "g", "his": "h", "ile": "i", "leu": "l", "lys": "k",
    "met": "m", "phe": "f", "pro": "p", "ser": "s", "thr": "t", "trp": "w",
    "tyr": "y", "val": "v", "sec": "u", "ter": "*",
}


def _normalise(value):
    if value is None:
        return ""
    return str(value).strip().casefold()


def _whole_term_check(actual, expected, allow_version=False):
    """Match `expected` only as a complete term inside `actual`.

    A plain substring test would accept c.5del for c.5delinsA. Returns None
    when either side is missing.
    """
    actual_text = _normalise(actual)
    expected_text = _normalise(expected)
    if not actual_text or not expected_text:
        return None
    # A transcript given without a version may match any version of itself.
    version = r"(?:\.\d+)?" if allow_version and "." not in expected_text else ""
    pattern = (
        r"(?<![^\s:(\[,;])" + re.escape(expected_text) + version
        + r"(?![^\s:()\],;])"
    )
    return re.search(pattern, actual_text) is not None


def _protein_term(value):
    """Reduce p.(Val600Glu), p.Val600Glu and V600E to one comparable form."""
    text = _normalise(value)
    if ":" in text:
        text = text.rsplit(":", 1)[1]
    if text.startswith("p."):
        text = text[2:]
    text = text.strip("()")
    return re.sub("|".join(_AMINO_ACIDS), lambda m: _AMINO_ACIDS[m.group(0)], text)


def _protein_check(actual, expected):
    expected_term = _protein_term(expected)
    actual_terms = {_protein_term(part) for part in re.split(r"[,;]", str(actual or ""))} - {""}
    if not actual_terms or not expected_term:
        return None
    return expected_term in actual_terms


def validate_variant(record, expected):
    """Compare available ClinVar identity fields with expected values.

    Returns True/False/None per check: None means NOT VERIFIED because one
    or both sides did not provide the required information.
    """
    record = record or {}
    expected = expected or {}
    checks = {}

    actual_accession = _normalise(record.get("accession"))
    expected_accession = _normalise(expected.get("accession"))
    checks["ClinVar accession"] = (
        actual_accession == expected_accession
        if actual_accession and expected_accession else None
    )

    actual_genes = record.get("gene") or []
    if isinstance(actual_genes, str):
        actual_genes = [actual_genes]
    actual_gene_names = {_normalise(g) for g in actual_genes if _normalise(g)}
    expected_gene = _normalise(expected.get("gene"))
    checks["Gene"] = (
        expected_gene in actual_gene_names
        if expected_gene and actual_gene_names else None
    )

    title = record.get("title")
    checks["Transcript"] = _whole_term_check(title, expected.get("transcript"), allow_version=True)
    checks["HGVS DNA change"] = _whole_term_check(title, expected.get("hgvs"))
    checks["Protein change"] = _protein_check(record.get("protein_change"), expected.get("protein_change"))

    verified = [name for name, value in checks.items() if value is True]
    mismatches = [name for name, value in checks.items() if value is False]
    unverified = [name for name, value in checks.items() if value is None]

    if mismatches:
        status = "MISMATCH — DO NOT PROCEED"
    elif unverified:
        status = "PARTIALLY VERIFIED — MORE INFORMATION NEEDED"
    else:
        status = "IDENTITY CHECK PASSED"

    return {
        "status": status,
        "checks": checks,
        "verified_count": len(verified),
        "mismatches": mismatches,
        "unverified": unverified,
    }
