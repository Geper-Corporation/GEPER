# kim_pipeline stage "genomic_extensions"

A checkpointed kim stage that derives, from the aligned BAM and the filtered VCF, three inputs the GEPER genomic engines
need and that kim did not produce before: a chrM pileup, `samtools idxstats` and `bcftools stats`. It does no analysis.
It writes files and a sealed manifest that describes them.

| | |
|---|---|
| Code | `kim_pipeline/pipeline/genomic_extensions/stage.py`; hook `PipelineRunner._run_genomic_extensions` in `kim_pipeline/pipeline/orchestration/runner.py` |
| Position | Stage 3c: after variant calling and genome-build detection, **before** the `vcf_only` early return, so it runs in `full` and `vcf_only` mode (the bridge always uses `vcf_only`) |
| Config | `genomic_extensions` in `kim_pipeline/config/default.yaml` (enabled there). A config with no `genomic_extensions` section has the stage disabled |
| Fail-safe | A failure never fails the run, never changes the BAM, the VCF or any other pipeline output, and is recorded as `status: failed` with the reason |
| Tests | `kim_pipeline/tests/test_genomic_extensions.py` (all external tools mocked) |

## Outputs

Everything is written under `<output_dir>/<sample_id>/genomic_extensions/`:

| File | Role | Command (exact argv recorded in the manifest) | Consumer |
|---|---|---|---|
| `chrM.mpileup` | `chrm_mpileup` | `samtools mpileup -r <contig> -a -B -Q <mpileup_min_base_quality> -q <mpileup_min_mapping_quality> -d 0 -f <reference.fa> <aligned.markdup.bam>` | `geper/engines/mitochondrial` (`input_format="mpileup"`) |
| `idxstats.tsv` | `idxstats` | `samtools idxstats <aligned.markdup.bam>` | `geper/engines/genome_wide/aneuploidy.py` (`screen(idxstats_text, ...)`) |
| `bcftools_stats.txt` | `bcftools_stats` | `bcftools stats <filtered VCF>` | the sample-QC engine (planned) |
| `extensions_manifest.json` | | | provenance for all of the above |

`samtools`/`bcftools` are the binaries on `PATH` (the image ships samtools 1.16.1 and bcftools 1.16). The argv in the
manifest holds the absolute paths that were run.

**chrM pileup.** The command is the one `docs/engines/MITOCHONDRIAL_ENGINE.md` recommends: a single sample, 6 columns,
`-a` (zero-depth positions written), `-B` (no BAQ), `-d 0` (no depth cap), and no `-s`/`-O`/`--output-extra`. The contig
name comes from the BAM header (`samtools view -H`): the first of `chrM`, `MT`, `NC_012920.1` that an `@SQ` line declares,
in that order of preference. These are the names the engine accepts. The file is always named `chrM.mpileup`. The contig
actually used, and its declared length, are in the manifest's `mitochondrial_contig`. The stage does not check the
length. The engine itself refuses anything that is not the 16,569 bp rCRS, for example the 16,571 bp hg19 chrM. If no
mitochondrial contig is declared, the artefact is `not_produced` with reason `no mitochondrial contig in the BAM header
(...)`. That is not a failure.

`-Q`/`-q` are laboratory choices because the engine does not re-filter. The defaults (20/20) match the FreeBayes
`variant_calling.min_base_quality`/`min_mapping_quality`.

**Streaming.** Every tool writes its stdout directly to `<file>.partial`, so nothing is buffered in memory (a `-d 0` chrM
pileup at high depth can be hundreds of MB). The file is renamed to its final name only after the tool exits 0. If the
tool fails, the partial file is deleted. An artefact that is not `produced` never sits on disk under its final name.

**Subprocesses** go through `shared.process_control.spawn_tracked`, so `DELETE /api/v1/pipeline/{run_id}` can kill them.
When SIGTERM/SIGINT terminates a tool (a cancellation), the stage raises `GenomicExtensionsCancelled` and the run stops,
as it would in any other stage. Every other non-zero exit, a timeout (`timeout_seconds` per tool, after which the process
tree is killed), a missing binary or an unreadable BAM header becomes `failed` for the affected artefact only. On Windows
a terminated process has no negative exit status, so a cancellation there is recorded as `failed`. The run's own
cancellation path is unchanged.

## Manifest: `extensions_manifest.json`, schema `kim-genomic-extensions/1`

```jsonc
{
  "schema": "kim-genomic-extensions/1",
  "stage": "genomic_extensions",
  "run_id": "<checkpoint run_id; the same id the caller manifest carries>",
  "sample_id": "S01",
  "created_at": "<UTC ISO-8601>",
  "bam": {"name": "aligned.markdup.bam", "sha256": "<hex>", "size": 123},
  "vcf": {"name": "filtered_variants.vcf", "sha256": "<hex>", "size": 456},
  "reference": {"fasta_name": "GRCh38.fa", "fasta_sha256": "<hex>"},
  "detected_build": {"build": "GRCh38", "confidence": "...", "source": "..."},   // checkpoint["detected_genome_build"], may be null
  "mitochondrial_contig": {"name": "chrM", "length": 16569},                      // null when the header has none
  "settings": {"mpileup": true, "idxstats": true, "bcftools_stats": true,
               "mpileup_min_base_quality": 20, "mpileup_min_mapping_quality": 20, "timeout_seconds": 3600},
  "artifacts": [
    {
      "role": "chrm_mpileup",              // chrm_mpileup | idxstats | bcftools_stats (always all three, in this order)
      "path": "chrM.mpileup",              // relative to the manifest's directory
      "status": "produced",                // produced | not_produced | failed
      "reason": null,                      // why not_produced / failed
      "sha256": "<hex>", "size_bytes": 789,  // null unless produced
      "command": ["/usr/bin/samtools", "mpileup", "-r", "chrM", "-a", "-B", "-Q", "20", "-q", "20", "-d", "0",
                  "-f", "/.../GRCh38.fa", "/.../aligned.markdup.bam"],  // null if never run
      "tool": {"name": "samtools", "version": "1.16.1+htslib-1.16"},     // from `<tool> --version`; "NOT READ: ..." if unreadable
      "started_at": "<UTC ISO-8601>", "finished_at": "<UTC ISO-8601>",
      "exit_code": 0
    }
  ],
  "integrity": {"digest_sha256": "<hex>"}
}
```

The BAM, VCF and reference digests come from the checkpoint the run is bound to (`artifact_digests.alignment`,
`artifact_digests.variant_calling`, `input_manifest.reference_sha256`), so they are the same values resume verification
uses. If one is unavailable, it is computed from the file.

**Seal.** `integrity.digest_sha256` is the SHA-256 of the canonical JSON of every key except `integrity`. The canonical
form is `json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)`, the canonicaliser of
`shared/caller_manifest.py`, imported rather than copied. With no HMAC key configured, the value equals
`shared.caller_manifest.seal(body)["integrity"]["digest_sha256"]`, and a test checks this. No HMAC signature is added.
To verify, use `pipeline.genomic_extensions.manifest_digest(manifest) == manifest["integrity"]["digest_sha256"]`. Then
check each produced artefact's `sha256`/`size_bytes` against the file at `path`.

## Checkpoint and resume

* `checkpoint.json` gets `genomic_extensions: {status, manifest_path, manifest_sha256, manifest_digest, artifacts:
  {role: status}}`. `"genomic_extensions"` is added to `completed_stages` only when the status is `completed` (no
  artefact `failed`; `not_produced` is fine). A failed attempt is retried by the next resume.
* On resume a completed stage is **reused only if** all of the following still hold. The manifest file must be
  byte-identical to the checkpointed one, and its seal must verify. `run_id` and the BAM, VCF and reference digests must
  equal the current ones. The settings must be unchanged. The `samtools`/`bcftools --version` output must be unchanged.
  Every produced artefact must have its recorded size and SHA-256. Otherwise the stage is **recomputed**, never refused,
  and the reason is logged.
* The config fingerprint (`input_manifest.config_sha256`, the SHA-256 of the whole config) already binds every
  resume. Changing any `genomic_extensions` key therefore makes the checkpoint non-resumable as a whole, the same as any
  other config change. Adding the section to `default.yaml` changed that fingerprint, so checkpoints written before this
  stage existed cannot be resumed with the new default config. Restart without `--resume`.
* The stage name is in `runner._STAGES_IN_ORDER` (after `variant_calling`) and in the API's `_STAGE_PROGRESS` (75 %).
  `PipelineResult.genomic_extensions` carries the summary (`{"status": "disabled"}` when off; `{"status": "failed",
  "reason": ...}` if the stage itself raised). It never changes `success`.

## Configuration

```yaml
genomic_extensions:
  enabled: true                    # absent section = disabled
  mpileup: true                    # each artefact can be switched off: it is then not_produced, "disabled by configuration"
  idxstats: true
  bcftools_stats: true
  mpileup_min_base_quality: 20     # samtools mpileup -Q   (validated: int 0-93)
  mpileup_min_mapping_quality: 20  # samtools mpileup -q   (validated: int 0-255)
  timeout_seconds: 3600            # per tool invocation   (validated: > 0)
```

`pipeline/config_validator.py` validates the section, and `GET /api/v1/config` exposes it through the allowlist.

## How the GEPER engines consume these outputs

Nothing in `geper/` or `bridge/` reads these files automatically yet. A consumer should:

1. Load `extensions_manifest.json` and verify the seal and the artefact digests. It should also check that `run_id`
   matches the run's caller manifest (`variant_calling/caller_manifest.json`).
2. Use only artefacts with `status == "produced"`. Treat `not_produced` and `failed` as "input unavailable" with the
   recorded reason, and do not substitute anything.
3. **Mitochondrial engine:** `geper.engines.mitochondrial.engine.run(<dir>/chrM.mpileup, input_format="mpileup", ...,
   reference=reference_from_fasta(<reference.fa>), producer={"command": artefact["command"], "tool": artefact["tool"],
   "manifest_digest": ...})`. The engine checks the contig name and the rCRS length. Any other mitochondrial reference is
   refused there, not here.
4. **Aneuploidy screen:** `geper.engines.genome_wide.aneuploidy.screen(Path(<dir>/idxstats.tsv).read_text(),
   assembly=<detected_build or the declared assembly>, assay_type=..., config=...)`. WGS only. idxstats counts include
   duplicate and low-MAPQ reads (see the engine's limitations).
5. **Sample QC:** parse `bcftools_stats.txt` (the standard `bcftools stats` text: `SN`, `TSTV`, `QUAL`, `DP`... sections).
   The `# The command line was:` line inside it repeats the VCF path.

## Limitations

* No analysis is done here. Pileup quality filters are configured, not validated for any assay.
* The mitochondrial contig is chosen by name only. A non-rCRS chrM under one of the three names is passed through, and
  the mitochondrial engine refuses it.
* `samtools mpileup -f` needs the reference `.fai`, which the variant-calling stage already creates. idxstats and mpileup
  need the BAM index that the alignment stage writes.
* A cancellation on Windows is recorded as `failed` (see above).

## Checkpoint compatibility

Adding the `genomic_extensions` config section changed every config fingerprint. A checkpoint made before the section existed is
resumable when, and only when, that section is the only configuration difference (the manifest records
`config_sha256_without_genomic_extensions` for this comparison); the resume logs a warning. Every other input, the pipeline version,
the tool versions and the reused-artefact digests are still verified, and changing the extensions values themselves still refuses a
checkpoint that had them. The chrM `mpileup_min_base_quality` / `mpileup_min_mapping_quality` floors default to 20/20 and are
configuration, pending laboratory confirmation.
