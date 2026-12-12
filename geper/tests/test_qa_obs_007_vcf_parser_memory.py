"""QA-OBS-007: ``VCFParser.parse()`` kept every record in RAM at ~1.3 KB each (5 M records ~ 6 GB of Python objects).

What is pinned here:
  * ``iter_variants()`` is a real stream: its peak does not grow with the number of records;
  * ``parse()`` / the orchestrator's retained list costs less per record than the measured baseline (1287 B/record on the
    reference VCF below; ~800 B after the fix), so a regression back to per-instance ``__dict__``s or un-shared strings fails;
  * the change is invisible to callers: same values, ``to_dict()`` unchanged, ``dataclasses.replace`` (used by the orchestrator) still works.
"""

from __future__ import annotations

import dataclasses
import tracemalloc

import pytest

from pipeline.vcf_parser import Variant, VCFParser

HEADER = "##fileformat=VCFv4.2\n##reference=GRCh38\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"


def _write(path, n: int):
    bases = "ACGT"
    with open(path, "w") as f:
        f.write(HEADER)
        for i in range(n):
            f.write(
                f"chr{1 + i % 22}\t{1000 + i * 7}\t.\t{bases[i % 4]}\t{bases[(i + 1) % 4]}\t50\tPASS\tDP=30;AF=0.5;AC=1\tGT:AD:DP\t0/1:15,15:30\n"
            )
    return str(path)


def _peak_of_stream(path) -> int:
    tracemalloc.start()
    try:
        count = sum(1 for _ in VCFParser(path).iter_variants())
        return tracemalloc.get_traced_memory()[1] if count else 0
    finally:
        tracemalloc.stop()


def test_iter_variants_is_a_stream_its_peak_does_not_grow_with_the_file(tmp_path):
    small = _write(tmp_path / "small.vcf", 10_000)
    large = _write(tmp_path / "large.vcf", 40_000)
    p_small, p_large = _peak_of_stream(small), _peak_of_stream(large)
    assert p_large < 8 * 1024 * 1024, p_large
    # 4x the records must not mean ~4x the peak (a list-building implementation would).
    assert p_large < 2.5 * max(p_small, 256 * 1024), (p_small, p_large)


def test_parse_costs_less_per_record_than_the_measured_baseline(tmp_path):
    n = 20_000
    path = _write(tmp_path / "v.vcf", n)
    tracemalloc.start()
    try:
        variants = VCFParser(path).parse()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(variants) == n
    per_record = peak / n
    assert per_record < 950, f"{per_record:.0f} bytes/record (baseline before the fix: ~1287; after: ~800)"


def test_a_variant_has_no_instance_dict_and_repeated_strings_are_shared(tmp_path):
    variants = VCFParser(_write(tmp_path / "v.vcf", 200)).parse()
    v = variants[0]
    assert not hasattr(v, "__dict__"), "Variant lost __slots__ (every instance would carry a dict again)"
    same_chrom = [x for x in variants if x.chrom == v.chrom]
    assert len(same_chrom) > 2 and all(x.chrom is v.chrom for x in same_chrom)
    assert all(next(iter(x.info)) is next(iter(variants[0].info)) for x in variants), "INFO keys are not shared"


def test_the_change_is_invisible_to_callers(tmp_path):
    path = _write(tmp_path / "v.vcf", 50)
    streamed = list(VCFParser(path).iter_variants())
    parsed = VCFParser(path).parse()
    assert [x.to_dict() for x in streamed] == [x.to_dict() for x in parsed]
    first = parsed[0].to_dict()
    assert first["chrom"] == "chr1" and first["pos"] == 1000 and first["ref"] == "A" and first["alt"] == "C"
    assert first["qual"] == "50" and first["filter"] == "PASS" and first["info"] == {"DP": "30", "AF": "0.5", "AC": "1"}
    # the orchestrator re-normalises with dataclasses.replace; it must keep working on a slotted dataclass
    moved = dataclasses.replace(parsed[0], pos=2000, ref="AT", alt="A")
    assert (moved.pos, moved.ref, moved.alt, moved.chrom) == (2000, "AT", "A", "chr1")
    with pytest.raises(AttributeError):
        parsed[0].unexpected_attribute = 1  # slots: no silent attribute growth
    assert isinstance(parsed[0], Variant)
