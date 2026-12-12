# Repeat-expansion engine (`geper/engines/repeat_expansion/`)

Status, 2026-12-08: **implemented and technically tested. NOT analytically validated. NOT clinically validated.** The
catalogue thresholds have **not** been checked against their cited sources (see §3). Nothing in this engine may be used for a
patient result until the validation gate in `docs/GENOMIC_EXPANSION_AUDIT.md` §6 is passed and a laboratory director has
signed off the catalogue.

| Level | Status | Evidence |
|---|---|---|
| Implemented | **Yes** | `geper/engines/repeat_expansion/` (catalogue, parsers, rules, adapter to `geper-genomic-result/1`) |
| Technically tested | **Yes** | 140 engineering tests, hermetic, no skips (§6) |
| Analytically validated | **NO** | No truth set has been run. Candidate truth materials: Coriell repeat-expansion reference DNAs, in particular the CDC **GeT-RM** characterised panels for HTT, FMR1 and C9orf72 (and DMPK/FXN/ATXN3 materials where characterised), sequenced PCR-free and called with the production caller; acceptance criteria to be fixed before the run (size concordance per category, sensitivity/specificity per category, reproducibility). |
| Clinically validated | **NO** | Needs a clinical-concordance study against repeat-primed PCR / Southern blot results, signed by the clinical owner and laboratory director. |

The registry row for `repeat_expansion` in `shared/analysis_registry.py` still says `missing` / `not_validated`; this
workstream does not edit `shared/`. A proposed row is in §8.

## 1. What it does

Input: one sample's repeat genotypes from an external caller (ExpansionHunter VCF, or a generic TSV) plus explicit
configuration. Output: one `geper-genomic-result/1` document built with `shared.analysis_registry.build_result`.

```python
from engines.repeat_expansion import RepeatEngineConfig, analyse_file

cfg = RepeatEngineConfig(
    sample_id="<opaque pipeline id>", run_id="<run id>",
    assembly="GRCh38",                                   # required: GRCh38 or GRCh37; anything else is refused
    reference={"name": "GRCh38_full_analysis_set", "version": "<release>", "fasta_sha256": "<optional>"},
    read_length_bp=150, read_length_source="<where this came from, e.g. sequencing run manifest>",
    min_locus_coverage=20.0, min_locus_coverage_source="<laboratory SOP / validation report reference>",
    input_format="expansionhunter_vcf",                  # or "generic_tsv"
    completion_attested_by="<who attests the caller run completed>",   # None -> section unavailable
    requested_loci=None,                                 # None = every catalogue locus; or e.g. ["HTT"]
)
doc = analyse_file("sample.vcf", cfg)
```

There are **no defaults** for read length, coverage minimum or their sources: a missing value raises `RepeatConfigError`.
The `20.0` above is an illustration, not a validated threshold.

## 2. Inputs

### 2.1 ExpansionHunter VCF (v3-v5 layout)

One sample column, uncompressed or gzip. Read per record:

| Field | Use |
|---|---|
| `CHROM`, `POS`, INFO `END` | carried into the finding as the locus coordinates (`coordinates_source: input_file`) |
| INFO `REF` | reference repeat count (GT allele 0) |
| INFO `RL` | reference length (bp); recorded |
| INFO `RU` | repeat unit; must equal the catalogue motif, a rotation, or a rotation of its reverse complement (ExpansionHunter reports the reference-strand unit, e.g. `GGCCCC` for C9orf72, `CAG` for DMPK) |
| INFO `VARID`, `REPID` | locus match: `VARID` if present, else `REPID`. A catalogued `REPID` with another `VARID` (e.g. `HTT_CCG`) is **not** read as the catalogued locus |
| ALT `<STRn>` | n is the allele's repeat count; must agree with `REPCN` for the GT allele |
| FORMAT `GT` | `0/1`, `1/2`, `1` (one allele), `./.` (no call) |
| FORMAT `SO` | per-allele support: `SPANNING`, `FLANKING`, `INREPEAT` |
| FORMAT `REPCN` | per-allele point estimate, e.g. `17/40` |
| FORMAT `REPCI` | per-allele confidence interval, e.g. `17-17/38-43` |
| FORMAT `LC` | locus coverage; compared with `min_locus_coverage` |
| FORMAT `ADSP`, `ADFL`, `ADIR` | optional per-allele read counts; recorded |

A record that cannot be read becomes `invalid` with a reason code and its raw line kept (e.g.
`FORMAT_REPCN_contradicts_GT_allele`, `FORMAT_REPCI_low_above_high`, `INFO_END_missing`). Any invalid record (in or out of
the catalogue) makes the section `unavailable`. File-level problems (no `##fileformat=VCF` line, no `#CHROM` header, other
than one sample column, not UTF-8, damaged gzip) raise `RepeatInputError`.

### 2.2 Generic TSV (other callers)

For GangSTR, TRGT or any caller after a documented conversion. Tab-separated, `#` comment lines allowed, one header row.

| Column | Required | Content |
|---|---|---|
| `locus_id` | yes | matched against the catalogue's caller identifiers (`HTT`, `FMR1`, `DMPK`, `FXN`, `ATXN3`, `C9ORF72`/`C9orf72`) |
| `allele1`, `allele2` | yes | repeat units; `allele2` may be `.` (one reported allele) |
| `ci1`, `ci2` | yes | `low-high`; `.` only with a `.` allele |
| `coverage` | no, but without it the locus is unanalysed | locus coverage |
| `support1`, `support2` | no | `SPANNING` / `FLANKING` / `INREPEAT`; absent means only the read-length rule applies |
| `repeat_unit`, `chrom`, `start`, `end` | no | motif cross-check; coordinates carried from the input |

Conversion notes: GangSTR `REPCN`/`REPCI` map directly to `allele*`/`ci*` (GangSTR `DP` → `coverage`). TRGT reports
allele lengths and motif counts from long reads; use the motif count as the allele and its spanning interval as the CI, and
set `read_length_bp` to the configured long-read length so the read-length rule reflects the platform. No converter is
shipped; each converter would need its own tests.

### 2.3 Running ExpansionHunter to produce the input

Typical invocation (from memory of the ExpansionHunter documentation, not re-checked here; confirm the flags against
the installed version's `--help`): `ExpansionHunter --reads sample.cram --reference GRCh38.fa
--variant-catalog variant_catalog/grch38/variant_catalog.json --output-prefix sample` (add `--sex` as the laboratory's own
recorded sample sex for X-chromosome copy number; this engine never infers or reads sex). The engine reads
`sample.vcf`. Use PCR-free WGS; record the read length and the caller's binary/reference checksums in the pipeline's caller
manifest.

**Licence (checked 2026-12-08).** The `LICENSE.txt` on the `master` branch of https://github.com/Illumina/ExpansionHunter is
the **PolyForm Strict License 1.0.0** (first line `# PolyForm Strict License 1.0.0`). That licence permits use only for
noncommercial purposes and does not permit distributing the software or making changes or new works based on it. A
clinical laboratory charging for testing should treat ExpansionHunter as **not usable without a separate licence from
Illumina**; this must go through `geper/LICENSE_AUDIT.md` before adoption. I did not verify which licence earlier
ExpansionHunter releases carried, so no statement is made about them. GEPER ships no ExpansionHunter code or binary; the
engine only reads a VCF. The GangSTR, TRGT and STRling licences were **not** checked.

## 3. Catalogue (`loci_catalogue.json`, version 0.1.0, `geper-repeat-catalogue/1`)

Bounds are in repeat units and **inclusive**; the last category is unbounded. No coordinates are stored.

| Locus | Motif | Inheritance | Categories (repeat units) | Citation |
|---|---|---|---|---|
| HTT | CAG | autosomal dominant | normal ≤26; intermediate 27–35; reduced_penetrance 36–39; full_penetrance ≥40 | GeneReviews, Huntington Disease, https://www.ncbi.nlm.nih.gov/books/NBK1305/ |
| FMR1 | CGG | X-linked | normal ≤44; intermediate 45–54; premutation 55–200; full_mutation ≥201 (>200) | GeneReviews, FMR1 Disorders, https://www.ncbi.nlm.nih.gov/books/NBK1384/ |
| DMPK | CTG | autosomal dominant | normal ≤34; premutation 35–49; pathogenic ≥50 | GeneReviews, Myotonic Dystrophy Type 1, https://www.ncbi.nlm.nih.gov/books/NBK1165/ |
| FXN | GAA | autosomal recessive | normal ≤33; premutation 34–65; full_penetrance ≥66 | GeneReviews, Friedreich Ataxia, https://www.ncbi.nlm.nih.gov/books/NBK1281/ |
| ATXN3 | CAG | autosomal dominant | normal ≤44; intermediate 45–59; full_penetrance ≥60 | GeneReviews, Spinocerebellar Ataxia Type 3, https://www.ncbi.nlm.nih.gov/books/NBK1196/ |
| C9orf72 | GGGGCC | autosomal dominant | normal ≤24; intermediate 25–30; pathogenic ≥31 (laboratory cut-offs vary) | GeneReviews, C9orf72 FTD and/or ALS, https://www.ncbi.nlm.nih.gov/books/NBK268647/ |

**Verification status: every entry is `unverified_pending_laboratory_director_review`.** On 2026-12-08 every automated
fetch of the six NCBI Bookshelf chapters (HTML and PDF) returned a browser-verification (reCAPTCHA) page, so no threshold
was read from the chapter text and no entry is marked `transcribed`. The values are as recalled in the engineering brief.
What was checked: each chapter URL/NBK identifier was confirmed through a web-search index. Search-engine summaries (not
direct reads, and not counted as verification) were consistent with the HTT ranges and with DMPK normal 5–34 / mutable
normal 35–49, and mentioned that most FMR1 alleles above 200 repeats are abnormally methylated. Known simplifications to
review: GeneReviews describes a FXN borderline range and DMPK phenotype sub-ranges that are not modelled; C9orf72 cut-offs
differ between laboratories.

To change an entry to `transcribed_pending_laboratory_director_review` the catalogue loader requires `verified_against`
(an https URL); a laboratory director's sign-off is still required after that (`sign_off.status` is `pending`).

Category → shared interpretation category: `normal` → benign; `intermediate`, `premutation`, `reduced_penetrance`,
`uncertain` → uncertain; `full_penetrance`, `full_mutation`, `pathogenic` → positive.

## 4. Rules (`geper-repeat-ruleset/1`)

1. **Read-length guard.** An allele is a *lower-bound estimate* when its support is `INREPEAT` or `FLANKING`, or when its
   CI upper bound × motif length ≥ the configured read length. Such an allele carries `exact_size_repeat_units: null`,
   `lower_bound_repeat_units`, and the note *"expansion suspected; size estimate unreliable beyond read length; confirm by
   an orthogonal method (repeat-primed PCR / Southern blot / long-read)"*. It is categorised on its lower bound: positive
   only if the lower bound is already in a positive category (then `call_status: detected`, still with the note);
   otherwise `uncertain` / `expansion_suspected` with `call_status: uncertain`. (`FLANKING` is treated like `INREPEAT`:
   a conservative extension of the brief.)
2. **CI decides the category.** A reliably sized allele is categorised on its CI. If the CI spans a category boundary, the
   allele is `uncertain` with the most severe uncertain category spanned (e.g. HTT CI 38–42 → `reduced_penetrance`, never
   positive; CI 25–27 → `intermediate`, never benign), and a note names the spanned categories.
3. **Dominant loci** (HTT, DMPK, ATXN3, C9orf72) and **X-linked FMR1**: positive if any allele is positive, else uncertain
   if any is uncertain, else benign. FMR1 alleles are reported exactly as the caller gave them; **sex is never inferred**
   and a single allele is not read as hemizygous.
4. **FXN (recessive)**: positive only when both alleles are positive; one positive allele = carrier → `uncertain`
   (`monoallelic_expansion_carrier`); any allele count other than two → `uncertain`.
5. **Missing facts.** A requested locus that is absent, not called (`./.`), below the coverage minimum, without coverage,
   invalid, duplicated or with a different repeat unit is listed in `unanalysed_scope` with its reason and has no finding.
   The QC metric `requested_loci_unanalysed` (threshold 0, an engine invariant named as its `threshold_source`) then
   fails, so the section is `unavailable`, never `negative`. Findings already made (including positives) stay in the
   document for the reviewer. To report a subset (e.g. an HTT-only order) set `requested_loci`.
6. Records for loci not in the catalogue are listed in `unanalysed_scope` as `not_interpreted` and do not block the
   section; they are never interpreted.

QC metrics: `locus_coverage:<locus>` per requested locus (threshold and source from configuration) and
`requested_loci_unanalysed`. Inputs: sha256 and size of the file bytes as stored. Provenance: catalogue version and sha256;
the configuration used (read length, coverage minimum and their sources, declared assembly and what the VCF header said).
A VCF header naming only the other build is refused.

## 5. Files

| Path | Role |
|---|---|
| `geper/engines/repeat_expansion/__init__.py` | public API |
| `geper/engines/repeat_expansion/loci_catalogue.json` | versioned catalogue |
| `geper/engines/repeat_expansion/catalogue.py` | catalogue loading and validation |
| `geper/engines/repeat_expansion/parsers.py` | ExpansionHunter VCF and generic TSV parsers |
| `geper/engines/repeat_expansion/interpret.py` | allele and locus rules |
| `geper/engines/repeat_expansion/engine.py` | configuration, QC, adapter to `geper-genomic-result/1` |
| `geper/tests/test_engine_repeat_expansion_{catalogue,rules,parser,golden,evaluation}.py` | tests |
| `geper/tests/fixtures/engine_repeat_expansion/` | SYNTHETIC VCFs, their builder, expected JSON, labelled synthetic set |

## 6. Test results (2026-12-08, Python 3.13, this worktree)

| Command | Result |
|---|---|
| `cd geper && python -m pytest -q tests/test_engine_repeat_expansion_*.py` | **140 passed**, 0 skipped (catalogue 31, rules 23, parser 33, golden/integration/QC/reference 51, evaluation 2) |
| `python -m pytest -q shared/tests` | 201 passed |
| `ruff check` / `ruff format --check` on the engine, tests and fixture builder | clean |
| `mypy --strict --explicit-package-bases --follow-imports=silent geper/engines/repeat_expansion/` | no issues (5 files) |

What the tests cover: n-1/n/n+1 at all 14 catalogue cut-offs; CI spanning a boundary; the read-length guard (INREPEAT,
FLANKING, CI × motif ≥ read length, read length from configuration) never yielding an exact size; FXN biallelic/carrier
logic; FMR1 per-allele reporting without sex inference; every parser field and 18 malformed-record cases; generic TSV;
seven golden SYNTHETIC VCFs (normal → negative, intermediate → uncertain, premutation → uncertain, FMR1 full mutation →
positive with lower bound 220 and confirmation, HTT 40/42 → positive, missing ATXN3 → unavailable, FXN coverage 8 <
20 → unavailable) with expected JSON; every document passes `shared.genomic_result.validate_document`; QC failure,
completion, duplicate, no-call, motif-mismatch and off-catalogue cases; assembly declaration (GRCh37 and GRCh38 accepted;
empty, `hg38`, `T2T-CHM13`, `GRCh36`, none refused; header naming the other build refused).

**Labelled synthetic set** (32 invented cases; the truth labels use the same unverified thresholds, so this checks rule
behaviour, not accuracy): false positives **0**; non-benign truth reported benign **0**; true positives 9/11 — the two
others are reported `uncertain` by design (HTT CI 38–44 spanning the full-penetrance boundary; an FMR1 full mutation
whose short-read lower bound, 120, is still in the premutation range); one benign truth (DMPK 34, CI 33–35) is reported
`uncertain` by design.

**Performance**: a 50,000-record synthetic VCF (10.5 MB; 6 catalogue loci + 49,994 off-catalogue records) → validated
document in **1.4 s** on the development container (the test fails above 60 s).

## 7. Limitations

- Not validated (see the status table). Thresholds unverified.
- Short-read sizing is reliable only below the read length; large expansions (FMR1 full mutation, C9orf72, DMPK, FXN) get
  a lower bound only. Repeat-primed PCR / Southern blot / long-read confirmation is required.
- Mosaicism and somatic instability (e.g. DMPK, HTT in tissue) are not assessed.
- FMR1 AGG interruptions and methylation status are not assessed; neither are interruptions at other loci.
- PCR-free WGS is required; PCR-amplified libraries and capture panels are not supported inputs.
- No genotyping is done here: the engine depends entirely on the external caller (and its licence, §2.3).
- Sex is never inferred; X-linked results are per allele and need the laboratory's own sample record to interpret.
- The FXN borderline range and DMPK phenotype sub-ranges are not modelled.
- Starting set only (6 loci). ATXN1/2/7, CACNA1A, AR, PPP2R2B, TBP, CNBP, RFC1 etc. are not in the catalogue.

## 8. Proposed registry row (for the owner of `shared/analysis_registry.py`)

```
implementation_state = PARTIALLY_IMPLEMENTED   # interpretation + ingestion; no in-house genotyping
validation_state     = TECHNICALLY_TESTED
supported_assemblies = ("GRCh37", "GRCh38")    # coordinate-free catalogue; operator declaration required and recorded
input_requirements   = ExpansionHunter VCF v3-v5 (one sample, required) | generic TSV (alternative) |
                       operator configuration: read length, minimum locus coverage, each with its source (required)
components           = geper/engines/repeat_expansion/{catalogue,parsers,interpret,engine}.py, loci_catalogue.json
tests                = geper/tests/test_engine_repeat_expansion_{catalogue,rules,parser,golden,evaluation}.py
implemented_features = 6-locus versioned catalogue; EH VCF + generic TSV parsing; CI-based categories; read-length
                       lower-bound guard; FXN biallelic logic; per-locus coverage QC; fail-closed unanalysed scope
missing_features     = in-house STR genotyping; verified thresholds with director sign-off; additional loci;
                       interruption/methylation/mosaicism assessment; caller converters; report inclusion
evidence_sources     = GeneReviews chapters NBK1305, NBK1384, NBK1165, NBK1281, NBK1196, NBK268647 (unverified)
limitations          = the "Not validated" limitation + the short-read sizing, thresholds-unverified and
                       ExpansionHunter-licence limitations above
```
