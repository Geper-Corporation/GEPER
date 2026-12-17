"""
Reading Ensembl VEP's CSQ INFO field: one place for the severity order and for which CSQ entry is reported.

Both the VEP stage (`pipeline/vep/stage.py`) and the annotation stage (`pipeline/annotation/stage.py`) read CSQ. They used to keep
their own copies of the severity table and each reported the single most severe entry across all transcripts and all ALT alleles.
That had three consequences, all found by the 2026-12-17 QA audit (QA_REPORT.md):

  * QA-F11: the reported HGVS and consequence came from whichever transcript scored worst, not the MANE Select transcript a clinician
    expects. On 344 GIAB HG002 variants with a MANE Select annotation, 43 were reported on another transcript (2 of them as
    `missense_variant` where MANE Select says `intron_variant`).
  * QA-F19: on a multi-allelic record the most severe entry of ANY allele was reported under each ALT.
  * QA-F21: terms that current VEP emits (`splice_polypyrimidine_tract_variant`, `splice_donor_5th_base_variant`,
    `splice_donor_region_variant`, `coding_transcript_variant`, `sequence_variant`) were missing, so they ranked below
    `intergenic_variant`.

Now: entries are first narrowed to the record's own ALT (VEP's `Allele` field), then the REPORTED entry is the MANE Select one, else
the canonical one, else the most severe; the most severe entry is still available separately, so a severe consequence on another
transcript stays visible.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

# Ensembl VEP's consequence severity order (release 115, "Calculated variant consequences"), most severe first.
SEVERITY_ORDER: Tuple[str, ...] = (
    "transcript_ablation",
    "splice_acceptor_variant",
    "splice_donor_variant",
    "stop_gained",
    "frameshift_variant",
    "stop_lost",
    "start_lost",
    "transcript_amplification",
    "feature_elongation",
    "feature_truncation",
    "inframe_insertion",
    "inframe_deletion",
    "missense_variant",
    "protein_altering_variant",
    "splice_donor_5th_base_variant",
    "splice_region_variant",
    "splice_donor_region_variant",
    "splice_polypyrimidine_tract_variant",
    "incomplete_terminal_codon_variant",
    "start_retained_variant",
    "stop_retained_variant",
    "synonymous_variant",
    "coding_sequence_variant",
    "mature_miRNA_variant",
    "5_prime_UTR_variant",
    "3_prime_UTR_variant",
    "non_coding_transcript_exon_variant",
    "intron_variant",
    "NMD_transcript_variant",
    "non_coding_transcript_variant",
    "coding_transcript_variant",
    "upstream_gene_variant",
    "downstream_gene_variant",
    "TFBS_ablation",
    "TFBS_amplification",
    "TF_binding_site_variant",
    "regulatory_region_ablation",
    "regulatory_region_amplification",
    "regulatory_region_variant",
    "intergenic_variant",
    "sequence_variant",
)
SEVERITY_RANK: Dict[str, int] = {term: i for i, term in enumerate(SEVERITY_ORDER)}
UNKNOWN_RANK = len(SEVERITY_ORDER)

# Why the reported entry was chosen.
BASIS_MANE_SELECT = "mane_select"
BASIS_CANONICAL = "canonical"
BASIS_MOST_SEVERE = "most_severe"


def parse_entries(info: str, fields: Sequence[str]) -> List[Dict[str, str]]:
    """Every CSQ entry of a record's INFO column, as {field: value}. Empty when there is no CSQ or no field list."""
    if not fields:
        return []
    raw = ""
    for part in info.split(";"):
        if part.startswith("CSQ="):
            raw = part[4:]
            break
    if not raw:
        return []
    entries = []
    for entry_str in raw.split(","):
        values = entry_str.split("|")
        entries.append({fields[i]: values[i] for i in range(min(len(fields), len(values)))})
    return entries


def rank(entry: Dict[str, str]) -> int:
    """The entry's most severe consequence term's rank (lower is more severe); unknown terms rank last."""
    terms = [t for t in entry.get("Consequence", "").split("&") if t]
    return min((SEVERITY_RANK.get(t, UNKNOWN_RANK) for t in terms), default=UNKNOWN_RANK)


def vep_allele(ref: str, alts: Sequence[str], alt: str) -> str:
    """
    The `Allele` value VEP writes for `alt` of a VCF record with these REF/ALTs: when every allele of the record shares its first base
    (the VCF anchor of an indel) and the alleles differ in length, VEP drops that base, and an emptied allele becomes "-".
    """
    alleles = [ref, *alts]
    if any(len(a) != len(ref) for a in alts) and all(a and a[0] == ref[0] for a in alleles):
        alt = alt[1:]
    return alt or "-"


def entries_for_allele(
    entries: List[Dict[str, str]], ref: str, alts: Sequence[str], alt: str
) -> List[Dict[str, str]]:
    """
    The entries that describe `alt` (QA-F19). Entries without an `Allele` field cannot be told apart and are kept for a
    single-ALT record (they can only be about that allele); on a multi-ALT record nothing is returned rather than another allele's.
    """
    if not entries:
        return []
    if not any("Allele" in e for e in entries):
        return list(entries) if len(alts) == 1 else []
    expected = vep_allele(ref, alts, alt)
    return [e for e in entries if e.get("Allele") == expected]


def most_severe(entries: List[Dict[str, str]]) -> Optional[Dict[str, str]]:
    """The first entry with the most severe consequence (VEP's own order, ties keep VEP's entry order)."""
    best: Optional[Dict[str, str]] = None
    for entry in entries:
        if best is None or rank(entry) < rank(best):
            best = entry
    return best


def reported(entries: List[Dict[str, str]]) -> Tuple[Optional[Dict[str, str]], str]:
    """
    The entry to report and why (QA-F11): the MANE Select transcript, else the canonical one, else the most severe. Among several
    MANE Select (or canonical) entries, for overlapping genes, the most severe of them.
    """
    mane = [e for e in entries if e.get("MANE_SELECT")]
    if mane:
        return most_severe(mane), BASIS_MANE_SELECT
    canonical = [e for e in entries if e.get("CANONICAL") == "YES"]
    if canonical:
        return most_severe(canonical), BASIS_CANONICAL
    return most_severe(entries), BASIS_MOST_SEVERE
