# Offline mode: running GEPER without internet access

Offline mode lets a hospital run GEPER on a closed network. Six lookups that normally call online services read a
dated local **data bundle** instead. It is **off by default**: with `GEPER_OFFLINE_MODE` unset, every lookup behaves
exactly as before and nothing in this document applies.

| Bundle source          | Replaces (online)                         | Local copy                                              | Age limit |
|------------------------|-------------------------------------------|---------------------------------------------------------|-----------|
| `reference`            | Ensembl `/sequence/region`                | FASTA + `.fai`, one per build                           | none (assemblies are fixed) |
| `clinvar`              | NCBI E-utilities, ClinVar                 | SQLite built from NCBI `variant_summary.txt.gz`         | yes |
| `dbsnp`                | NCBI E-utilities, dbSNP                   | NCBI's GRCh38 dbSNP VCF + `.tbi`, read with `tabix`     | yes |
| `thousand_genomes_sas` | Ensembl `/variation` (1000 Genomes SAS)   | SQLite of allele counts from the phase 3 VCFs           | none (phase 3 is final) |
| `clingen_erepo`        | ClinGen Evidence Repository API           | SQLite of per-gene indexes captured with GEPER's own code | yes |
| `mavedb`               | MaveDB API                                | SQLite of per-gene indexes captured with GEPER's own code | yes |

## Settings

| Variable                       | Default   | Meaning |
|--------------------------------|-----------|---------|
| `GEPER_OFFLINE_MODE`           | off       | `on` switches the six lookups above to the bundle. |
| `GEPER_OFFLINE_BUNDLE_DIR`     | (none)    | The bundle directory (the one holding `manifest.json`). |
| `GEPER_OFFLINE_MAX_AGE_DAYS`   | `45`      | A ClinVar, dbSNP, ERepo or MaveDB copy older than this many days (from its release date) is too old. |
| `GEPER_OFFLINE_STALE_POLICY`   | `refuse`  | `refuse`: a too-old copy is not used and the lookup reports an error. `warn`: it is used, and the report lists it as a stale fallback. |
| `GEPER_OFFLINE_TABIX`          | `tabix`   | The `tabix` binary used to read the dbSNP VCF (already in GEPER's image). |

45 days covers ClinVar's monthly bulk release with two weeks' slack for delivery to the site.

## What the report says

* **Provenance.** At the start of each run, every bundle source is recorded with its release, release date, SHA-256 of
  its file and the file path. ClinVar, dbSNP and the two functional-evidence sources keep their usual names; the
  reference sequence and 1000 Genomes SAS appear as "Reference sequence (offline bundle)" and "1000 Genomes SAS
  (offline bundle)". Online reports do not list these two.
* **Missing or too-old copies are never silent.** A source the manifest does not list, a missing or moved file, a file
  path outside the bundle, a release date in the future, or a copy past the age limit under `refuse` raises an
  `OfflineDataError`. Callers handle it exactly like an unreachable service: the stage records the error, and the
  report shows it. The run's provenance records that source as UNKNOWN with the reason.
* Under `warn`, a too-old copy is used and appears in the report's stale-fallback list with its release date.
* A gene that the ERepo or MaveDB bundle does not cover is reported as an error ("does not cover gene X"), not as
  "no functional evidence".

## Differences from online mode

* **dbSNP is GRCh38 only.** A GRCh37 run gets an error from the dbSNP lookup rather than a guess. (Online GRCh37 rsID
  attribution is itself off by default, PIPE-08.) The richer Variation Services detail (`dbsnp_build`, frequencies) is
  not in the bulk VCF, so the dbSNP result's `detail` is empty offline; the rsID match itself is unchanged.
* **ClinVar** records come from `variant_summary`, so the submitter list (a separate online call) is empty offline.
  Classification, review status, date last evaluated, conditions, record type and allele matching are the same.
* **Functional evidence** covers only the genes listed when the bundle was built (typically the hospital's panel genes).
  The in-run cache is not used offline.
* **Not covered by this mode:** other stages that call Ensembl or other services (PVS1 transcripts, ClinGen gene
  validity and dosage, UniProt, InterPro, AlphaFold, gnomAD, conservation, MANE) keep their own existing
  `GEPER_*_OFFLINE` and local-file settings; see `PACKAGING_OFFLINE_DATABASE_CACHES.md`. With offline mode on, the
  startup service check stops probing ClinVar, dbSNP, ERepo and MaveDB but still probes Ensembl. AI model weights are
  separate and not part of the bundle.

## Building and updating a bundle

Run these on a machine with internet access, then copy the whole directory to the site. Each command adds one source
and rewrites `manifest.json`; re-run one to update just that source.

```bash
B=/data/geper-offline-bundle-2026-12

# 1. Reference sequence (once per build). Uncompressed FASTA with even line lengths.
#    https://ftp.ensembl.org/pub/release-113/fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.primary_assembly.fa.gz
python build_offline_bundle.py reference --bundle $B --build GRCh38 --fasta Homo_sapiens.GRCh38.dna.primary_assembly.fa \
    --release "GRCh38 primary assembly (Ensembl 113)" --release-date 2024-10-01

# 2. ClinVar (monthly). https://ftp.ncbi.nlm.nih.gov/pub/clinvar/tab_delimited/variant_summary.txt.gz (about 420 MB)
#    --release-date is the file's date on the NCBI FTP listing.
python build_offline_bundle.py clinvar --bundle $B --variant-summary variant_summary.txt.gz --release-date 2026-12-01

# 3. dbSNP (each new build). https://ftp.ncbi.nlm.nih.gov/snp/latest_release/VCF/GCF_000001405.40.gz and .tbi (about 28 GB)
python build_offline_bundle.py dbsnp --bundle $B --vcf GCF_000001405.40.gz --tbi GCF_000001405.40.gz.tbi \
    --release "dbSNP build 157" --release-date 2025-01-15

# 4. 1000 Genomes SAS (once). Phase 3 per-chromosome VCFs and the sample panel from
#    https://ftp.1000genomes.ebi.ac.uk/vol1/ftp/release/20130502/ (GRCh37). Repeat --vcf for each chromosome.
#    For GRCh38 coordinates, run again with --build GRCh38 and the GRCh38 liftover VCFs from
#    https://ftp.1000genomes.ebi.ac.uk/vol1/ftp/data_collections/1000_genomes_project/release/20190312_biallelic_SNV_and_INDEL/
python build_offline_bundle.py sas --bundle $B --build GRCh37 --panel integrated_call_samples_v3.20130502.ALL.panel \
    --vcf ALL.chr1.phase3_shapeit2_mvncall_integrated_v5b.20130502.genotypes.vcf.gz --vcf ...

# 5. Functional evidence (monthly, with ClinVar). genes.txt lists one gene symbol per line.
python build_offline_bundle.py functional-evidence --bundle $B --source clingen_erepo --genes genes.txt
python build_offline_bundle.py functional-evidence --bundle $B --source mavedb --genes genes.txt

# 6. Check every file against the manifest, here and again at the site after copying.
python build_offline_bundle.py verify --bundle $B
```

At the site, point `GEPER_OFFLINE_BUNDLE_DIR` at the new directory and restart GEPER. Keep the previous bundle until the
new one has been verified, so reports can be traced back to the exact copy they used.

Disk space: dbSNP is about 28 GB; each reference FASTA about 3 GB; ClinVar about 1 GB as SQLite; the 1000 Genomes SAS
table a few GB; functional evidence is small. The phase 3 input VCFs (about 15 GB) are needed only while building.

## Licences: can the bundle be given to hospitals?

From `PACKAGING_REDISTRIBUTION_LICENSE_AUDIT.md`, with the points that change when the data is copied in bulk:

| Source | Redistribution | Notes |
|--------|----------------|-------|
| Reference (GRC via Ensembl/NCBI) | Allowed | No restrictions. |
| ClinVar | Allowed | NCBI, public domain. Cite ClinVar. |
| dbSNP | Allowed | NCBI, public domain. Cite dbSNP. |
| ClinGen ERepo | Allowed | CC0. |
| **MaveDB** | **Depends on each score set** | Only CC0, CC BY and CC BY-SA score sets are captured (the online code's existing filter excludes CC BY-NC-SA and "Other"). CC BY and CC BY-SA need attribution: the manifest lists every captured score set URN under `score_sets`. CC BY-SA also requires that the bundle's MaveDB data stay under CC BY-SA when passed on. |
| 1000 Genomes SAS | Allowed, no restriction found | The bundle keeps aggregate allele counts per SAS sub-population only, no individual genotypes. IGSR's pages, re-read on 2026-12-12, place no limit on redistribution beyond EMBL-EBI's terms and citation (cite the 1000 Genomes Project 2015 paper and IGSR). No written confirmation from IGSR has been requested yet. Details: `docs/1000GENOMES_SAS_LICENCE_VERIFICATION.md`, section (f). |
