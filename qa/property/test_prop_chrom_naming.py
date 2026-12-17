"""Audit 2026-12-17, Step 3: chromosome naming. GEPER has a dozen separate chromosome-name helpers (QA_REPORT.md, Repo
map), each with its own documented target convention. Properties:

  C1  every helper maps every real-world spelling of one contig (1 / chr1 / Chr1 / CHR1, X / chrX, M / MT / chrM / chrMT)
      to exactly the name its own docstring promises for that resource;
  C2  the same holds for case-variant spellings (chrm, chrx, mt) -- some files and tools lower-case contig names;
  C3  the mitochondrial predicates agree with each other and never admit a non-mitochondrial name (MT2, chrMito_alt,
      chrUn_..., NC_012920 look-alikes);
  C4  unknown or unsupported contigs (alt/random/decoy/HLA, scaffolds) never map onto a primary chromosome.
"""

from __future__ import annotations

import importlib

import pytest
from hypothesis import given
from hypothesis import strategies as st

PRIMARY = [str(i) for i in range(1, 23)] + ["X", "Y"]


def _load(path: str, attr: str):
    module = importlib.import_module(path)
    obj = module
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


# (helper, target style). "bare-MT": 1..22, X, Y, MT (Ensembl/NCBI). "chr-M": chr1..chr22, chrX, chrY, chrM (UCSC,
# AlphaMissense). "bare-M"/"chr-M-gnomad": gnomAD's own M token.
HELPERS = [
    ("pipeline.hgvs_utils", "_strip_chr", "bare-MT"),
    ("pipeline.ensembl.provider", "_normalize_chrom", "bare-MT"),
    ("pipeline.sequence_context", "SequenceContextGenerator._normalize_chrom", "bare-MT"),
    ("pipeline.offline_bundle", "bare_chrom", "bare-MT"),
    ("build_offline_bundle", "_bare_chrom", "bare-MT"),
    ("engines.genome_wide.common", "canonical_chrom", "bare-MT"),
    ("engines.methylation.model", "canonical_chrom", "bare-MT"),
    ("pipeline.conservation.utils", "normalize_chrom", "chr-M"),
    ("models.alphamissense", "_normalize_chrom_for_catalogue", "chr-M"),
]


def _expected(style: str, contig: str) -> str:
    mito = contig in ("M", "MT")
    if style == "bare-MT":
        return "MT" if mito else contig
    if style == "chr-M":
        return "chrM" if mito else f"chr{contig}"
    raise AssertionError(style)


def _spellings(contig: str, case_variants: bool) -> list:
    base = ["M", "MT"] if contig == "M" else [contig]
    prefixes = ["", "chr"] + (["Chr", "CHR"] if case_variants else [])
    out = [p + b for p in prefixes for b in base]
    if case_variants:
        out += [p + b.lower() for p in ["", "chr", "Chr", "CHR"] for b in base if b.lower() != b]
        out += ["chrMt", "Mt", "mT"] if contig == "M" else []
    return sorted(set(out))


def _helper_params():
    out = []
    for module, attr, style in HELPERS:
        try:
            fn = _load(module, attr)
        except Exception as exc:  # noqa: BLE001 -- an import failure is reported, never silently dropped
            out.append(
                pytest.param(None, style, id=f"{module}.{attr}", marks=pytest.mark.skip(reason=f"import: {exc}"))
            )
            continue
        out.append(pytest.param(fn, style, id=f"{module}.{attr}"))
    return out


@pytest.mark.parametrize("fn,style", _helper_params())
@pytest.mark.parametrize("contig", PRIMARY + ["M"])
def test_C1_real_world_spellings_map_to_the_resource_convention(fn, style, contig):
    for spelling in _spellings(contig, case_variants=False):
        assert fn(spelling) == _expected(style, contig), f"{spelling!r}"


# Observed failures (QA-F09). Each pair is marked strict-xfail at run time, so a fix turns it into an XPASS failure
# and the entry must be removed. Keyed by the pytest id of the helper.
KNOWN_C2_FAILURES = {
    ("pipeline.hgvs_utils._strip_chr", "X"),
    ("pipeline.hgvs_utils._strip_chr", "Y"),
    ("pipeline.hgvs_utils._strip_chr", "M"),
    ("ensembl.provider._normalize_chrom", "X"),
    ("ensembl.provider._normalize_chrom", "Y"),
    ("ensembl.provider._normalize_chrom", "M"),
    ("pipeline.sequence_context.SequenceContextGenerator._normalize_chrom", "X"),
    ("pipeline.sequence_context.SequenceContextGenerator._normalize_chrom", "Y"),
    ("pipeline.offline_bundle.bare_chrom", "X"),
    ("pipeline.offline_bundle.bare_chrom", "Y"),
    ("conservation.utils.normalize_chrom", "X"),
    ("conservation.utils.normalize_chrom", "Y"),
    # needs torch, so only observed in the Linux container run
    ("models.alphamissense._normalize_chrom_for_catalogue", "X"),
    ("models.alphamissense._normalize_chrom_for_catalogue", "Y"),
    ("models.alphamissense._normalize_chrom_for_catalogue", "M"),
}


@pytest.mark.parametrize("fn,style", _helper_params())
@pytest.mark.parametrize("contig", ["X", "Y", "M"])
def test_C2_case_variant_spellings_map_to_the_resource_convention(request, fn, style, contig):
    for known_helper, known_contig in KNOWN_C2_FAILURES:
        if known_contig == contig and known_helper in request.node.callspec.id:
            request.node.add_marker(pytest.mark.xfail(strict=True, reason="QA-F09: lower-case contig not normalised"))
    bad = {s: fn(s) for s in _spellings(contig, case_variants=True) if fn(s) != _expected(style, contig)}
    assert not bad, bad


@pytest.mark.parametrize("prefixed", [True, False])
@pytest.mark.parametrize("contig", PRIMARY + ["M"])
def test_C1_gnomad_normalize_chrom(contig, prefixed):
    from pipeline.gnomad.utils import normalize_chrom

    want_bare = "M" if contig == "M" else contig
    want = ("chr" + want_bare) if prefixed else want_bare
    for spelling in _spellings(contig, case_variants=False):
        assert normalize_chrom(spelling, with_chr_prefix=prefixed) == want, spelling


MITO_YES = ["M", "MT", "chrM", "chrMT", "chrm", "CHRM", "mt", "NC_012920.1", "NC_012920"]
MITO_NO = [
    "1",
    "chr1",
    "X",
    "MT2",
    "chrMito_alt",
    "chrUn_KI270302v1",
    "chrM_random",
    "M1",
    "NC_000023.11",
    "",
    "chr",
    "MTX",
]


@pytest.mark.parametrize("name", MITO_YES + MITO_NO)
def test_C3_mitochondrial_predicates_agree(name):
    from pipeline.assembly_validator import _is_mitochondrial
    from pipeline.hgvs_utils import is_mitochondrial_chrom

    expected = name in MITO_YES
    assert is_mitochondrial_chrom(name) is expected
    if not name.startswith("NC_"):
        assert _is_mitochondrial(name) is expected


_ODD_CONTIGS = st.one_of(
    st.sampled_from(
        [
            "chr1_KI270706v1_random",
            "chrUn_GL000220v1",
            "HLA-A*01:01:01:01",
            "chrEBV",
            "GL000192.1",
            "hs37d5",
            "chr6_GL000250v2_alt",
            "1_random",
            "NT_113878.1",
        ]
    ),
    st.from_regex(r"\A(chr)?[0-9XYM]{1,2}_[A-Za-z0-9]{3,12}\Z", fullmatch=True),
)


@pytest.mark.parametrize("fn,style", _helper_params())
@given(name=_ODD_CONTIGS)
def test_C4_unknown_contigs_never_collapse_onto_a_primary_chromosome(fn, style, name):
    primaries = {_expected(style, c) for c in PRIMARY + ["M"]}
    assert fn(name) not in primaries, f"{name!r} -> {fn(name)!r}"
