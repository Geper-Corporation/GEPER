"""Audit 2026-12-17, Step 3: variant normalization (geper/pipeline/variant_normalization.py).

Properties checked against first-principles ground truth (qa/property/_genomics.py), never against GEPER itself:
  N1  sequence preservation: the normalized record produces exactly the same haplotype as the input record;
  N2  canonical form: every equivalent placement of a clean indel, padded or not, normalizes to the single leftmost,
      parsimonious, left-anchored record (what bcftools norm / vt normalize emit);
  N3  idempotence: normalizing a normalized record changes nothing;
  N4  a REF that does not match the reference is reported and left exactly as given;
  N5  coordinates: every reference window requested is 1-based, inside the contig, start <= end (no off-by-one reads
      at position 0 or past the end);
  N6  case: lower-case input normalizes to the same record as upper-case input;
  N7  determinism: the same input gives the same output, field for field.
All data is synthetic.
"""

from __future__ import annotations

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from _genomics import BASES, Indel, apply_vcf, padded, references, vcf_placements
from pipeline.variant_normalization import (
    REFERENCE_CHECK_MATCHED,
    REFERENCE_CHECK_MISMATCH,
    normalize_variant,
    trim_variant,
)


def _window_source(ref_seq: str, calls: list | None = None):
    def fetch_sequence(chrom: str, start: int, end: int) -> str:
        if calls is not None:
            calls.append((start, end))
        return ref_seq[start - 1 : end]

    return fetch_sequence


@st.composite
def indel_cases(draw):
    ref_seq = draw(references())
    kind = draw(st.sampled_from(["del", "ins"]))
    size = draw(st.integers(1, 6))
    if kind == "del":
        assume(len(ref_seq) > size + 2)
        after = draw(st.integers(1, len(ref_seq) - size))
        event = Indel("del", after, length=size)
    else:
        after = draw(st.integers(1, len(ref_seq)))
        # Half the time insert a copy of the bases just before the insertion point (a duplication); otherwise random.
        if after >= size and draw(st.booleans()):
            inserted = ref_seq[after - size : after]
        else:
            inserted = "".join(draw(st.lists(st.sampled_from(BASES), min_size=size, max_size=size)))
        event = Indel("ins", after, inserted=inserted)
    haplotype = event.haplotype(ref_seq)
    assume(haplotype != ref_seq)
    placements = vcf_placements(ref_seq, haplotype, kind, size)
    assume(placements)
    # The truly leftmost representation must keep a left anchor; events whose repeat reaches position 1 are tested
    # separately (VCF would need a right anchor there).
    assume(placements[0][0] > 1)
    chosen = draw(st.sampled_from(placements))
    left, right = draw(st.integers(0, 3)), draw(st.integers(0, 3))
    record = padded(ref_seq, *chosen, left, right) or chosen
    return ref_seq, haplotype, placements[0], record


@given(indel_cases())
def test_N1_N2_indel_normalizes_to_leftmost_parsimonious_equivalent(case):
    ref_seq, haplotype, leftmost, (pos, ref, alt) = case
    result = normalize_variant("1", pos, ref, alt, fetch_sequence=_window_source(ref_seq))
    assert result.reference_check == REFERENCE_CHECK_MATCHED
    assert apply_vcf(ref_seq, result.pos, result.ref, result.alt) == haplotype, "N1: not the same variant any more"
    assert (result.pos, result.ref, result.alt) == leftmost, "N2: not the canonical left-aligned form"


@given(indel_cases())
def test_N2_single_base_source_agrees_with_window_source(case):
    ref_seq, _haplotype, _leftmost, (pos, ref, alt) = case
    by_window = normalize_variant("1", pos, ref, alt, fetch_sequence=_window_source(ref_seq))
    by_base = normalize_variant("1", pos, ref, alt, fetch_base=lambda c, p: ref_seq[p - 1])
    assert (by_window.pos, by_window.ref, by_window.alt) == (by_base.pos, by_base.ref, by_base.alt)


@given(indel_cases())
def test_N3_idempotent(case):
    ref_seq, _h, _l, (pos, ref, alt) = case
    src = _window_source(ref_seq)
    once = normalize_variant("1", pos, ref, alt, fetch_sequence=src)
    twice = normalize_variant("1", once.pos, once.ref, once.alt, fetch_sequence=src)
    assert (twice.pos, twice.ref, twice.alt) == (once.pos, once.ref, once.alt)
    assert not twice.changed


@given(references(), st.data())
def test_N1_substitutions_and_mnvs_trim_to_the_changed_bases(ref_seq, data):
    pos = data.draw(st.integers(1, len(ref_seq) - 4))
    length = data.draw(st.integers(1, 4))
    ref = ref_seq[pos - 1 : pos - 1 + length]
    alt = "".join(data.draw(st.sampled_from([b for b in BASES if b != r])) for r in ref)
    left, right = data.draw(st.integers(0, 3)), data.draw(st.integers(0, 3))
    rec = padded(ref_seq, pos, ref, alt, left, right) or (pos, ref, alt)
    result = normalize_variant("1", *rec, fetch_sequence=_window_source(ref_seq))
    assert result.reference_check == REFERENCE_CHECK_MATCHED
    assert apply_vcf(ref_seq, result.pos, result.ref, result.alt) == apply_vcf(ref_seq, *rec)
    assert (result.pos, result.ref, result.alt) == (pos, ref, alt)


@given(indel_cases(), st.data())
def test_N4_ref_mismatch_is_reported_and_left_untouched(case, data):
    ref_seq, _h, _l, (pos, ref, alt) = case
    i = data.draw(st.integers(0, len(ref) - 1))
    wrong = ref[:i] + data.draw(st.sampled_from([b for b in BASES if b != ref[i]])) + ref[i + 1 :]
    result = normalize_variant("1", pos, wrong, alt, fetch_sequence=_window_source(ref_seq))
    assert result.reference_check == REFERENCE_CHECK_MISMATCH
    assert (result.pos, result.ref, result.alt) == (pos, wrong, alt)
    assert not result.changed


@given(indel_cases())
def test_N5_reference_windows_are_one_based_and_inside_the_contig(case):
    ref_seq, _h, _l, (pos, ref, alt) = case
    calls: list = []
    normalize_variant("1", pos, ref, alt, fetch_sequence=_window_source(ref_seq, calls))
    assert calls, "a reference source was given but never read"
    for start, end in calls:
        assert 1 <= start <= end <= len(ref_seq), f"window {start}-{end} is outside 1-{len(ref_seq)}"


def test_N5_ref_check_is_one_based_not_zero_based():
    # Position 3 of "ACGTACGT" is G. A zero-based reader would see T there and call it a mismatch.
    ref_seq = "ACGTACGT"
    assert normalize_variant("1", 3, "G", "A", fetch_sequence=_window_source(ref_seq)).reference_check == "matched"
    assert normalize_variant("1", 3, "T", "A", fetch_sequence=_window_source(ref_seq)).reference_check == "mismatch"


@given(indel_cases())
def test_N6_lower_case_input_normalizes_like_upper_case(case):
    ref_seq, _h, _l, (pos, ref, alt) = case
    src = _window_source(ref_seq)
    upper = normalize_variant("1", pos, ref, alt, fetch_sequence=src)
    lower = normalize_variant("1", pos, ref.lower(), alt.lower(), fetch_sequence=src)
    assert (lower.pos, lower.ref, lower.alt) == (upper.pos, upper.ref, upper.alt)


@given(indel_cases())
def test_N7_deterministic(case):
    ref_seq, _h, _l, (pos, ref, alt) = case
    src = _window_source(ref_seq)
    assert (
        normalize_variant("1", pos, ref, alt, fetch_sequence=src).to_dict()
        == normalize_variant("1", pos, ref, alt, fetch_sequence=src).to_dict()
    )


@pytest.mark.parametrize("alt", ["<DEL>", "*", "G]17:43045500]", "", "A,T"])
def test_symbolic_and_malformed_alleles_pass_through_unchanged(alt):
    result = normalize_variant("1", 10, "A", alt, fetch_sequence=lambda c, s, e: "A" * (e - s + 1))
    assert (result.pos, result.ref, result.alt) == (10, "A", alt.upper())
    assert not result.changed


def test_reference_outage_degrades_to_trim_only_and_never_raises():
    def broken(chrom, start, end):
        raise ConnectionError("reference service down")

    result = normalize_variant("1", 10, "CAA", "CA", fetch_sequence=broken)
    assert (result.pos, result.ref, result.alt) == (10, "CA", "C")
    assert result.reference_check == "not_checked"
    assert result.reference_check_detail and "unavailable" in result.reference_check_detail


@given(
    st.text(alphabet=BASES, min_size=1, max_size=8),
    st.text(alphabet=BASES, min_size=1, max_size=8),
    st.integers(1, 10**8),
)
def test_trim_keeps_at_least_one_base_and_never_moves_left(ref, alt, pos):
    assume(ref != alt)
    new_pos, new_ref, new_alt, _ = trim_variant(pos, ref, alt)
    assert new_ref and new_alt
    assert new_pos >= pos
    assert new_pos + len(new_ref) <= pos + len(ref)
