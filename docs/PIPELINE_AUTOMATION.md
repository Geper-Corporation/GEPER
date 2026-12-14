# From sequencer files to a draft report

How a sample's FASTQ files become a draft report without anyone typing a file path. Migration 0053 (`pipeline_runs`).

## The flow

1. **The sequencer writes the files** to the lab's folder: `<GEPER_FASTQ_ROOT>/<org_id>/incoming/`, named
   `<sample_uuid>_<tag>_R1_001.fastq.gz` and `..._R2_001.fastq.gz` (the sample's ID from the console; the sample page has a Copy button).
2. **The FASTQ scanner** (`clinical/ingestion.py`, run by the pipeline-run starter when `GEPER_FASTQ_ROOT` is set) records each
   complete pair as a `fastq_sets` row. It only reads files, and admits a pair only when a later sweep sees the same sizes, so a file
   still being copied is never taken.
3. **A Lab technician or Interpreter presses Start analysis** on the sample page (Sequencing data). The server checks: QC passed, order
   active, consent active (Policy C), the sample has usable FASTQ files, and no run or analysis request is already active.
   `POST /lab/samples/{sample_id}/pipeline-runs`.
4. **The pipeline-run starter** (`python -m geper.api.pipeline_run_starter`) starts kim_pipeline on the files, records its stage and
   percentage on every poll (shown on the sample page and the Patient journey), and when the pipeline finishes copies the VCF to
   `<GEPER_VCF_ROOT>/<org_id>/pipeline/<run_id>/filtered_variants.vcf` and records the analysis request in the name of the person who
   pressed Start.
5. **The analysis-request sender** (`geper/api/analysis_request_sender.py`, unchanged) sends it to the Bij AI service, which makes the
   draft report the Interpreter reviews.

## Consent withdrawal

Checked when Start is pressed, before the pipeline is started, on every poll while it runs, and again before the analysis request is
recorded. A withdrawal while the pipeline runs stops it (`DELETE` on the pipeline run, which removes the pipeline's working files),
cancels the run with `consent_withdrawn`, and opens a clinical exception for the Orderer. Nothing is sent on. A withdrawal after a
draft exists follows the existing policy (`record_blocked_draft`: the report cannot be approved or released).

## Retention

Nothing here deletes the sequencer's FASTQ files or the copied VCF. How long they are kept follows the lab's retention rules
(NABL 112A); deleting them is a separate, deliberate step.

## Deployment

The starter and the pipeline must see the **same files**:

- the pipeline's upload directory (`GEPER_UPLOAD_DIR` on kim_pipeline) is `GEPER_FASTQ_ROOT`, or contains it;
- the reference FASTA lies inside one of the pipeline's approved directories (its upload or output directory);
- the pipeline's output directory (`GEPER_OUTPUT_DIR`) is readable by the starter, which copies the VCF from it;
- `GEPER_VCF_ROOT` is the Bij AI service's own approved VCF directory.

| Variable | Meaning |
|---|---|
| `KIM_PIPELINE_API_URL` | The pipeline service. https, or http only with `PIPELINE_STARTER_ALLOW_HTTP=1` (a local stack). |
| `KIM_PIPELINE_API_KEY` (or `_FILE`) | One of the pipeline's `GEPER_API_KEYS`. |
| `GEPER_PIPELINE_STARTER_DATA_CLASS` | `synthetic` or `patient`. With `patient` the pipeline URL must be a loopback or private address, or a host in `KIM_PIPELINE_GEPER_HOSTS` (decision D7). |
| `GEPER_PIPELINE_REFERENCE_GRCH38` | Absolute path of the GRCh38 reference FASTA, as the pipeline sees it. `GEPER_PIPELINE_REFERENCE_GRCH37` likewise (optional). |
| `GEPER_VCF_ROOT` | The approved VCF directory. |
| `GEPER_FASTQ_ROOT` | Optional: where the sequencers write. Set it to have the starter run the FASTQ scanner. |
| `CLINICAL_WORKER_DSN` (or `_FILE`) | The clinical database, as the other workers. |
| `PIPELINE_STARTER_POLL_INTERVAL` | Seconds between passes (default 60). |
| `PIPELINE_STARTER_MAX_STALL_HOURS` | Hours a run may go without moving before it is stopped as hung (default 48, between 1 and 336). |

The starter refuses to start when any of these is missing or malformed, and names the variable, never its value.

## Failures

A run the pipeline refuses (bad files, missing reference), a failed pipeline run, a finish without a VCF, or a run the pipeline no
longer knows ends as `failed` with a clinical exception (`pipeline_run_failed`, owned by the lab). An unreachable pipeline is retried
(30 s, 2 min, 10 min, 30 min, then hourly; 8 tries). The sample page says why a run stopped; Start analysis can then be pressed again.

## Hung runs

A run "moves" when the pipeline reports a new stage or percentage. One that has not moved for
`PIPELINE_STARTER_MAX_STALL_HOURS` (default 48), whether the pipeline still says "running" or has stopped answering, is stopped on
the pipeline and ends as `failed` (`pipeline_no_progress`) with a clinical exception of the same name, owned by the lab. A run that
moves on the pass that would have stopped it carries on, and its clock starts again. Progress is reported per stage, so the limit has
to cover the longest single stage: a whole genome's alignment can take most of a day, hence 48 hours rather than less.

## The pipeline's QC and the lab's QC

Start analysis needs the lab's QC to have passed the sample. The pipeline then runs its own QC on the FASTQ files (read quality, N
content, GC, adapters, duplicates, read count and length, against the thresholds in its configuration) and reports the verdict in its
run status (`qc_passed`, `qc_failures`). When the pipeline's QC fails the files, whether it then stopped the run or finished it, the
run ends as `failed` (`pipeline_qc_failed`) and nothing is sent on for interpretation: the lab gets a clinical exception
(`pipeline_qc_failed`) that names the failed checks, compares them with its own QC, and either resequences or starts the analysis
again. A pipeline that does not report a verdict (an older version, or a QC stage that errored) is treated as before: the run goes on.
