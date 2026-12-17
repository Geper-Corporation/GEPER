"""
QA-F15: one example test per behaviour that mutation testing (mutmut 3.10, QA_REPORT.md) showed no existing test pinned in
pipeline/variant_normalization.py. Each test names the mutant it kills.
"""

from __future__ import annotations

import pytest

from pipeline.variant_normalization import _WINDOW_CHUNK_BP, _ReferenceReader, normalize_variant, trim_variant

# positions 1..12: G, ten A, T
REPEAT = "G" + "A" * 10 + "T"


def _fetch(seq):
    return lambda chrom, start, end: seq[start - 1 : end]


def test_suffix_trim_runs_down_to_one_base():
    """`len(alt) > 1` -> `> 2` in the suffix loop left `AC>GC` untrimmed."""
    assert trim_variant(10, "AC", "GC") == (10, "A", "G", True)


def test_prefix_trim_runs_down_to_one_base():
    assert trim_variant(10, "CA", "CG") == (11, "A", "G", True)


@pytest.mark.parametrize("returned", [None, "AC"])
def test_a_short_or_missing_window_is_refused(returned):
    """`sequence is None or len(...) != ...` -> `and` accepted a window of the wrong length."""
    reader = _ReferenceReader(None, lambda chrom, start, end: returned)
    with pytest.raises(ValueError):
        reader.window("1", 1, 5)


def test_backward_walk_requests_one_chunk_ending_at_the_position():
    """Off-by-one mutants of `max(1, pos - _WINDOW_CHUNK_BP + 1)` request a different window."""
    calls = []

    def fetch(chrom, start, end):
        calls.append((start, end))
        return "A" * (end - start + 1)

    reader = _ReferenceReader(None, fetch)
    reader.base("1", 1000)
    reader.base("2", 5)
    assert calls == [(1000 - _WINDOW_CHUNK_BP + 1, 1000), (1, 5)]


def test_left_alignment_shifts_exactly_max_shift_bp_and_says_so():
    """`shifts < max_shift_bp` -> `<=` shifted once more; `>= max_shift_bp` -> `>` dropped the reason at the limit."""
    n = normalize_variant("1", 10, "AA", "A", max_shift_bp=3, fetch_sequence=_fetch(REPEAT))
    assert (n.pos, n.ref, n.alt) == (7, "AA", "A")
    assert n.left_align_skipped_reason and "3 bp shift limit" in n.left_align_skipped_reason


def test_left_alignment_that_finishes_within_the_limit_gives_no_reason():
    n = normalize_variant("1", 10, "AA", "A", max_shift_bp=9, fetch_sequence=_fetch(REPEAT))
    assert (n.pos, n.ref, n.alt) == (1, "GA", "G")
    assert n.left_align_skipped_reason is None
