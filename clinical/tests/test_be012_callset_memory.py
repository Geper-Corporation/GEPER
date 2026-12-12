# ruff: noqa: F811
"""BE-012: the memory a call-set submission needs is BOUNDED and the bound is pinned.

Measured at the data layer with `tracemalloc` (Python allocations only, the source bytes themselves excluded): the peak is set by the RECORD
cap, not by the file size, because the derived document is far larger than the source. About 2.4 KiB per record at peak after this change
(about 3.4 KiB before it released the decoded text and parsed records early). With the default cap of 40,000 records that is about 92 MiB (133 MiB before).

Pinned here:
  * a default-cap file (40,000 records) is accepted and its peak stays inside the stated ceiling (120 MiB);
  * a file over the record cap is refused BEFORE decoding or parsing, with a peak far below the accepted file's (the refusal does not
    pay for the parse);
  * a file over the byte cap is refused before anything is read into text.
The ceiling is stated in docs/india_readiness/39_CALLSET_MEMORY.md; raising the record cap raises it in proportion.
"""

import tracemalloc

import pytest

from clinical.data_access import CallSetInputError
from clinical.tests.test_callset_dao import (  # noqa: F401  (fixtures and helpers)
    app_conn,
    dao,
    ret_conn,
    submit,
    su,
    vcf_text,
    world,
)

CEILING_MIB = 120  # measured 92 MiB; the unreleased version measured 133 MiB and fails this
RECORDS = 40_000


def _peak_of(fn):
    tracemalloc.start()
    try:
        try:
            fn()
        except CallSetInputError:
            pass
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak / 2**20


class TestTheMemoryCeiling:
    def test_a_default_cap_file_is_accepted_within_the_stated_ceiling(self, su, dao, world):
        data = vcf_text(world.run.sample, world.run.assembly, "sv", n=RECORDS)
        assert len(data) <= dao._callset_limits()[0]
        out = {}
        peak = _peak_of(lambda: out.setdefault("id", submit(dao, world, world.run, data=data)))
        assert "id" in out, "the default-cap file was refused"
        print(f"BE-012 measured peak: {peak:.0f} MiB for {RECORDS} records")
        assert peak < CEILING_MIB, f"peak {peak:.0f} MiB exceeds the stated {CEILING_MIB} MiB ceiling"

    def test_a_file_over_the_record_cap_is_refused_before_parsing_and_cheaply(self, su, dao, world, monkeypatch):
        monkeypatch.setenv("CLINICAL_CALLSET_MAX_RECORDS", str(RECORDS // 4))
        data = vcf_text(world.run.sample, world.run.assembly, "sv", n=RECORDS)
        with pytest.raises(CallSetInputError, match="records"):
            submit(dao, world, world.run, data=data)
        refused_peak = _peak_of(lambda: submit(dao, world, world.run, data=data))
        assert refused_peak < 20, f"a refusal should not pay for the parse: peak {refused_peak:.0f} MiB"

    def test_a_file_over_the_byte_cap_is_refused_before_anything_is_decoded(self, su, dao, world, monkeypatch):
        monkeypatch.setenv("CLINICAL_CALLSET_MAX_BYTES", "1000")
        data = vcf_text(world.run.sample, world.run.assembly, "sv", n=500)
        assert len(data) > 1000
        with pytest.raises(CallSetInputError, match="bytes"):
            submit(dao, world, world.run, data=data)
        assert _peak_of(lambda: submit(dao, world, world.run, data=data)) < 5
