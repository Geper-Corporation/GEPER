# 39. Memory used by a CNV/SV call-set submission (BE-012, the memory part)

**Status: engineering measurement and a pinned ceiling. Not a capacity claim for any hospital.**

## What was found
The audit said uploads are "read into memory whole". Reading the code: the call-set submission (`submit_call_set`, a data-layer call; no HTTP route submits one today) holds the
source bytes, the decoded text, the parsed records, the derived document and its JSON. The cost is not the file but the **derived document**, which is roughly 5-11 times the source.
Peak memory is therefore set by the **record cap** (`CLINICAL_CALLSET_MAX_RECORDS`, default 40,000), checked before any decoding or parsing, and not by the byte cap
(`CLINICAL_CALLSET_MAX_BYTES`, default 5 MiB, at most 64 MiB).

## What changed
The decoded text and the parsed records are released as soon as the document exists (the one value still needed, the caller named in the header, is kept). Measured with `tracemalloc` on the
scratch database, 40,000 synthetic records, Python allocations excluding the source bytes: **133 MiB before, 92 MiB after (about 31% less)**.

## The stated ceiling
With the defaults, a submission stays under **120 MiB** of Python allocations beyond the source (`clinical/tests/test_be012_callset_memory.py` fails if it does not; the unreleased
version, at 133 MiB, fails it). Raising `CLINICAL_CALLSET_MAX_RECORDS` raises the ceiling in proportion (about 2.4 KiB per record). A refusal on the record cap or the byte cap happens before parsing and costs almost nothing.

## Not done (open)
- **True streaming.** The source is stored as one value (a database column) and the document is built whole; streaming would mean changing the stored format and the parser. Not attempted: it touches clinical parsing, and the record cap already bounds the cost.
- **The single-host job store** in the audit's BE-012 (`geper/api/submission_store.py`, SQLite) is a separate change that needs an infrastructure decision (where the job store lives, backup, worker count). Not touched.
- Peak memory of a whole request (the web framework, the database driver) is not measured here.
