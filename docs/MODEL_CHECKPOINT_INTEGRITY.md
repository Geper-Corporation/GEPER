# Model checkpoint integrity (register item PIPE-12)

GEPER downloads, caches and re-uses model checkpoints: PyTorch pickles, Keras `.h5` files, an executed Python file
(`mmsplice/layers.py`), R `.RData` reference data. Each of those decides what a prediction means, and several are *code-equivalent*
(unpickling and R `load()` can run code). Before PIPE-12 no loader checked the bytes it was about to use against anything held
by GEPER. This document describes the control that does, how its digests were obtained, what it does **not** prove, and how to
change it.

The authoritative data is [`geper/pipeline/models/checkpoint_manifest.json`](../geper/pipeline/models/checkpoint_manifest.json).
The verifier is [`geper/pipeline/models/checkpoint_integrity.py`](../geper/pipeline/models/checkpoint_integrity.py).

## 1. How it works

* **A version-controlled manifest** lists, per artifact: a stable id, the source URL, the expected SHA-256, the size in bytes, what
  the digest covers, the provenance of the digest, and a `verified_on` date. It changes only through a reviewed commit.
* **An independent verifier.** `verify_file(path, artifact_id)` streams the bytes **on disk** through `hashlib.sha256` and compares
  size and digest with the manifest. It is not part of any download code path; each loader calls it separately.
* **Verified on download and again on every reuse.** A cached checkpoint is re-hashed each time it is about to be used, so a file
  that was good when downloaded and has been altered since is refused. (Cost: roughly 1 to 4 seconds for the largest, 1 GB, files.)
* **Fail closed.** A missing manifest, a malformed manifest, an artifact with no entry, an artifact listed under `not_yet_pinned`, a
  digest that is not exactly 64 lowercase hex characters (or is an all-same-character / empty-file placeholder), a missing file, a
  wrong size and a wrong digest all raise a subclass of `CheckpointIntegrityError` (itself a `ModelLoadError`). There is **no
  bypass switch, environment variable or "development mode"**. A deployment that needs an unpinned checkpoint needs a reviewed
  manifest entry.

| Exception | Raised when |
|---|---|
| `CheckpointManifestError` | manifest missing/unreadable/not JSON/wrong schema; an entry's digest is empty, placeholder, wrong length or not hex; size missing |
| `CheckpointNotPinnedError` | no manifest entry for the artifact or bundle, or it is listed under `not_yet_pinned` |
| `CheckpointFileMissingError` | the file on disk does not exist |
| `CheckpointDigestMismatchError` | wrong size (truncated/extended) or wrong SHA-256 |
| `CheckpointUnlistedFileError` | a directory that must hold exactly the pinned files holds something else |

## 2. Where the gate sits, per loader

Every place found that downloads or reuses model weights (enumerated by searching for `requests.get`, `urlretrieve`,
`hf_hub_download`, `from_pretrained`, `snapshot_download`, `torch.load`, `load_model`, `load_state_dict_from_url` and cache
directories; a test, `test_pipe12_checkpoint_manifest_coverage.py`, keeps that enumeration honest):

| Loader | Gate | Before what |
|---|---|---|
| SpliceBERT (`pipeline/models/splicebert/loader.py`) | archive digest (`splicebert.archive.models.tar.gz`) checked **before** `tarfile` opens it; every extracted file checked against a per-checkpoint bundle (no unlisted extra files) before it may replace the cache; `is_checkpoint_cached` re-verifies the bundle on reuse; `build_model_and_tokenizer` verifies again | `tarfile` extraction, `from_pretrained` |
| SpliceFormer (`pipeline/models/spliceformer/loader.py`) | download verified as a `.part` before taking its cache name; `load_checkpoint_into` verifies on every load | `torch.load` |
| HyenaDNA (`models/hyenadna.py`) | the two loaded files of the git-lfs clone (`config.json`, `weights.ckpt`) verified after a clone and on every reuse of an existing directory | `torch.load` |
| RNA-FM / mRNA-FM (`models/rna_fm.py`) | verified on all three routes: torch-hub cache hit, HF-mirror copy, and the upstream endpoint (fetched to torch hub's own cache path, verified, then loaded by torch hub) | `torch.load` / `torch.hub.load_state_dict_from_url` |
| Enformer, Borzoi (`pipeline/models/*_plugin.py`) | `verify_hf_files` makes the files `from_pretrained` reads present in the HF cache at the pinned revision and verifies them, every load | `from_pretrained` |
| MMSplice (`pipeline/models/mmsplice/loader.py`) | `layers.py` (which is **executed**) and the five `.h5` files verified on every load | `exec` of `layers.py`, Keras `load_model` |
| SPiP (`pipeline/models/spip/loader.py`) | every downloaded `.RData` reference file: all must be pinned before any is fetched; download verified before taking its name; existing files verified on reuse | R `load()` |
| ESM-2 (`models/esm2.py`), closure W4 2026-11-29 | all five files `from_pretrained` reads (config, three tokenizer files, 2.6 GB safetensors) fetched at the pinned commit `08e4846e` and verified on every load with `verify_hf_files(..., strict_snapshot=True)`, which also refuses any unlisted file in the snapshot (a planted `added_tokens.json`); the repository's `facebook/` -> `biohub/` redirect is recorded in the manifest | `from_pretrained` (tokenizer and model) |
| Evo 2 (`models/evo2.py`), closure W4 | the `evo2_7b_base.pt` pickle (13 GB) is fetched by GEPER at the pinned commit `074097e9`, verified on every load, and only then handed to the package through `Evo2(variant, local_path=...)`; any other variant is refused before any network access | `Evo2(...)` / `torch.load` inside the package |
| AlphaMissense catalogues (`models/alphamissense.py`), closure W4 | SHA-256 and size pinned (manifest `alphamissense.*`, `_CATALOGUE_PINS`); fresh download verified as a `.part`; **every process's first reuse re-hashes the bytes** (a provenance sidecar is no longer evidence) | `tabix` reads |

The pre-existing, opt-in `GEPER_VERIFY_MODEL_HASHES` / `CONFIG.VERIFY_MODEL_ARTIFACT_HASHES` post-hoc check
(`pipeline/orchestrator.py`, `pipeline/provenance.py`) is unchanged. It compares a cache with its own recorded hash after the
fact; the PIPE-12 gate is mandatory and runs before the bytes are parsed.

## 3. What is pinned, and how each digest was obtained

Summary of the weight-level artifacts (the manifest also pins every small config/tokenizer file, all three SpliceBERT checkpoints
file by file, all ten SpliceFormer replicates, and SPiP/MMSplice reference files). The manifest is authoritative; if this table and
the manifest differ, the manifest wins.

| Artifact id | Size (bytes) | SHA-256 | Downloads compared | Independent cross-check |
|---|---:|---|---:|---|
| `splicebert.archive.models.tar.gz` | 217605407 | `2d07fb041c3784a538559c368805ae84ca3daeb888772aa3bbe82f48dd576662` | 2 | Zenodo-published **MD5** `a51911d7d59fa6f0b07db4abaa820d84` (matched) |
| `splicebert.SpliceBERT.1024nt.pytorch_model.bin` (default) | 78883755 | `2ad91428c318e6c49233154073ca7a35f5f7899c9f4be3444775bae3dba0149d` | derived from the pinned archive | none |
| `splicebert.SpliceBERT.510nt.pytorch_model.bin` | 77828395 | `b3a48c768a029dc6291cde8085c0bc02d40a6d03007b0535e6788573e2ea7808` | derived | none |
| `splicebert.SpliceBERT-human.510nt.pytorch_model.bin` | 77828395 | `7d9e7b6d53f2e42efbd19de2ad01c195244c138bff1e4468334294e3a62cae90` | derived | none |
| `spliceformer.transformer_encoder_40k_171022_0` (default) | 4677821 | `ca3f4f4388838255a110b06491152db5bad2f7d6e14a601e99db41ee654455b1` | 2 | none (GitHub publishes no SHA-256 for raw files) |
| `spliceformer.transformer_encoder_40k_171022_1` .. `_9` | 4677821 each | see manifest | 2 each | none |
| `hyenadna.hyenadna-medium-450k-seqlen.weights.ckpt` | 165322737 | `3e315ab560f99e26db939267ed40224f3be771791833475c0794928a4cdbca1b` | 2 | HuggingFace LFS oid (SHA-256), matched |
| `hf:EleutherAI/enformer-official-rough:pytorch_model.bin` | 1005149571 | `99b09d602e195d89c7d4debe144bb2f43907ba0d74006e97098e99d9171c439c` | 1 | HuggingFace LFS oid (SHA-256), matched |
| `hf:johahi/borzoi-replicate-0:model.safetensors` | 743692788 | `d839593c3350bc3aea93b7a6d1fc3ce2b1629e0f4322ecb3c6b6743d14932f75` | 1 | HuggingFace LFS oid (SHA-256), matched |
| `rna-fm.rna_fm_t12` | 1194424423 | `5b5d7d87b37c291ef42c140ef9edf7aea29f255fa2a4fd435f776c52e93d5e99` | 1 | HuggingFace LFS oid (SHA-256), matched |
| `rna-fm.mrna_fm_t12` | 957183401 | `413324520d35f00bf5419a85033b18e11eb57bc1356a752660f8d75d3ef7624f` | 1 | HuggingFace LFS oid (SHA-256), matched |
| `mmsplice.{Acceptor,Donor,Exon,Intron3,Intron5}.h5`, `mmsplice.layers.py` (from the `mmsplice==2.4.0` wheel) | see manifest | see manifest | 2 wheel downloads | PyPI-published SHA-256 of the **wheel** (matched); per-file digests are computed from inside it |
| `spip.model.RData`, `spip.RefFiles.RData`, `spip.dataRefSeq{hg19,hg38}.RData` | see manifest | see manifest | 2 | none |
| `spip.transcriptome_hg19.RData` | 385813776 | `13c5261e8368c9248875ef93444e9bc553f43eb71ca4a0ef2070460af5a760ec` | 1 | SourceForge-published SHA-256, matched |
| `spip.transcriptome_hg38.RData` | 395232385 | `99030c6553756f25cc62316845d7b39a866d9e152eaf608738ffe3fe99b0f1ab` | 1 | SourceForge-published SHA-256, matched |

**How they were produced** (2026-11-28, by the PIPE-12 implementation session, an automated agent run; no second person has
reproduced them yet). For each artifact: download with `curl`, hash with Python `hashlib` over the bytes on disk, delete the
download. Files up to about 210 MB were downloaded twice and the digests compared; the six larger files (385 MB to 1.2 GB) were downloaded
once and compared with the digest the hosting platform publishes. Exact commands:

```bash
# one download -> one digest (repeat into a second, separate directory and compare)
curl -sS -L --fail -o ./blob "<source_url from the manifest>"
python3 -I -c "import hashlib,sys; h=hashlib.sha256(); f=open('blob','rb'); [h.update(c) for c in iter(lambda: f.read(1<<20), b'')]; print(h.hexdigest(), f.tell())"

# SpliceBERT: the per-file digests are of the tar members of the pinned archive
python3 -I -c "
import tarfile,hashlib
t=tarfile.open('models.tar.gz','r:gz')
for m in t.getmembers():
    if m.isfile(): print(hashlib.sha256(t.extractfile(m).read()).hexdigest(), m.size, m.name)"

# MMSplice: the files inside the wheel, which was fetched with
pip download mmsplice==2.4.0 --no-deps --no-cache-dir -d ./wheel     # twice, into two directories

# platform cross-checks
curl -sS https://zenodo.org/api/records/7995778                                       # file 'models.tar.gz' -> checksum md5:...
curl -sS "https://huggingface.co/api/models/<repo>/tree/<revision>?recursive=1"       # lfs.oid is the SHA-256 of the LFS object
curl -sS https://pypi.org/pypi/mmsplice/2.4.0/json                                    # urls[].digests.sha256 (wheel)
curl -sS -L https://sourceforge.net/projects/splicing-prediction-pipeline/files/transcriptome/   # per-file sha256 in the page data
```

The SPiP transcriptome files were fetched as 24 parallel HTTP range requests (the host served about 50 KB/s per connection) and
concatenated in order before hashing; the result equals SourceForge's published SHA-256.

## 4. What the manifest does and does not prove

**It proves:** the bytes a loader is about to use are byte-for-byte the bytes GEPER hashed on the recorded date. A truncated,
corrupted, substituted or altered file (in the download or in the cache afterwards) is refused before it is parsed.

**It does not prove:**

* **That the bytes are what the model authors released.** The digests are *trust on first use*: GEPER computed them from a download.
  `author_published_sha256` is `false` in every entry, because none of these authors publish a SHA-256 for these files. Where an
  `upstream_crosscheck` is recorded it is a checksum published by a *hosting platform* (Zenodo, HuggingFace, PyPI, SourceForge) for the
  stored file, which shows that the download was not corrupted in transit and matches what the host stores, not that the host's copy
  is the authors' original. Nothing here has been validated externally.
* **That the weights are good**, scientifically or clinically. Integrity is not validation.
* Protection against someone who can **edit the manifest or this code** (a reviewed commit and deployment controls cover that), or who
  can **write to the cache between the check and the load** (a check-then-use window; protect the cache directories with file
  permissions).
* Anything about artifacts **not listed** here (section 6).

Some pins are of movable upstream refs: SPiP's `model.RData`, `RefFiles.RData` and `dataRefSeq*.RData` are fetched from the GitHub
`master` branch, and the RNA-FM mirror from the HuggingFace `main` branch. If upstream changes those files the digest stops matching
and the loader refuses them until a reviewed re-pin. That is the intended behaviour, not a defect.

## 5. What happens on a mismatch

The loader raises the specific `CheckpointIntegrityError` and the model is not loaded: the plugin or model is reported as failed or
unavailable by the existing model-load failure handling (these are `ModelLoadError`s), and the run proceeds without that model exactly
as it does for any other failed model load. The error text names the artifact id, the pinned and observed digests (or sizes), and that
the file was refused. The same is logged at ERROR.

* A file the call **just downloaded** is deleted (it is a temporary file of ours): the SpliceBERT archive, the SpliceFormer `.part`,
  the SPiP `.part`, a HyenaDNA clone made by this call, an HF file fetched by this call, an RNA-FM mirror copy or torch-hub fetch.
* A file that was **already in a cache** is never deleted or renamed. It is refused and left for the operator, who decides whether to
  keep it for forensics, delete it to force a clean re-download, or investigate. (RNA-FM's pre-existing "quarantine" of a file that
  fails to *unpickle* is not reachable for a file that fails *verification*.)
* An existing checkpoint is never replaced by a download that has not verified.

**Isolated (fail closed): none, since closure W4 (2026-11-29).** ESM-2 and Evo 2 used to be listed under `not_yet_pinned` and refused. Both are
now pinned because the evidence is complete (immutable HuggingFace commit, host LFS oid, a full-byte SHA-256; see
`docs/review/PIPE12_MODEL_INTEGRITY_AND_PROVENANCE_REPORT.md` section 3.1 for exactly what was and was not re-hashed). The isolation mechanism
(`not_yet_pinned` in the manifest, refused by `require_pinned` / `verify_file`) is unchanged and is the place for any future artefact whose
revision or digest cannot be verified. Evo 2: the 13 GB weights were NOT downloaded by the pinning session; the digest rests on the host's
three consistent statements plus an earlier full-file hash by verification worker V4, and a GPU load is not verified.

Any other checkpoint name, SpliceBERT checkpoint, SPiP genome, HyenaDNA model, RNA-FM variant or HF repository that is not in the
manifest is refused for the same reason.

## 6. Known gaps and exclusions (stated, not hidden)

* **Borzoi `pytorch_model.bin`** (743 MB, present beside `model.safetensors` in the repository) is neither fetched nor pinned. The
  loader fetches and verifies `model.safetensors`, the format `transformers` prefers when both exist.
* **HyenaDNA architecture source** (`standalone_hyenadna`, a git clone of HazyResearch/hyena-dna) is *code*, not weights, and is covered
  by the Docker image pin (`test_ops_n03_dockerfile_pins_hyenadna.py`), not by this manifest.
* **AlphaMissense** (`models/alphamissense.py`) downloads predictions catalogues (642,961,469 B and 622,293,310 B, not "about 9 GB"), not model
  weights. Since closure W4 it pins GCS object generation, MD5 AND SHA-256 + size (code `_CATALOGUE_PINS` and manifest `alphamissense.*`, kept
  equal by a test) and re-hashes the bytes on a process's first reuse. A deployer-provisioned `GEPER_ALPHAMISSENSE_*_LOCAL` file or URL
  override stays outside the pin by design. The derived `.tbi` index is not hashed: it can at most make rows unfindable, it cannot add one.
* **`geper/kaggle_bp7_verification/bp7_kaggle_verification.py`** is a standalone Kaggle notebook script that downloads SpliceFormer and
  SpliceBERT without importing GEPER modules; it is not wired to this manifest and must not be used for clinical runs.
* **`geper/scripts/compare_rna_fm_embeddings.py`** is a developer comparison script (`multimolecule/rnafm`); not wired.
* The upstream RNA-FM endpoint (`proj.cse.cuhk.edu.hk`) returned HTTP 403 on 2026-11-28, so the HuggingFace-mirror bytes were not
  compared with it. The RNA-FM digest is required of that route too, so different bytes from it would be refused.
* `config.py` still defaults `GEPER_SPLICEFORMER_SOURCE_REF` to the movable tag `v1.0.0` while the loader constant pins the commit.
  The digest makes this safe (different bytes at the tag are refused), but the two defaults should be aligned in a separate change.
* `GEPER_MMSPLICE_MODEL_DIR` (an operator-supplied directory) is verified against the same pinned MMSplice files; a directory holding
  other MMSplice versions' weights is refused until those are pinned.

## 7. Update procedure (adding or rotating a digest)

Do all of this in a pull request; a reviewer must see the manifest diff.

1. **Fetch from the authoritative source.** Use the exact URL and pinned revision/commit/record the loader uses (never a branch
   name when a commit exists). For HuggingFace, fix the revision SHA; for GitHub, a commit SHA; for Zenodo, the record id.
2. **Download twice, from two separate downloads** (separate directories, ideally separate times; for very large files, once plus
   the platform checksum). Compute SHA-256 independently each time with `hashlib` (commands in section 3). The digests must be
   identical. If they differ, stop: something is serving unstable bytes.
3. **Cross-check against any checksum the host or authors publish** (Zenodo `md5`, HuggingFace `lfs.oid`, PyPI wheel digest,
   SourceForge sha256). Record it under `provenance.upstream_crosscheck` with the algorithm and whether it matched. If an
   *author* publishes a SHA-256, verify it and only then set `author_published_sha256: true`, naming where. Never claim author
   publication without evidence.
4. **Edit the manifest** (`geper/pipeline/models/checkpoint_manifest.json`): `source_url`, `sha256` (64 lowercase hex), `size_bytes`,
   `covers`, a full `provenance` block (`digest_origin`, `computed_on`, `computed_by`, `method`, `downloads_compared`,
   `upstream_crosscheck`) and `verified_on`. For a multi-file checkpoint add a `bundle` listing every file. To pin something listed
   under `not_yet_pinned`, move it into `artifacts` and delete the `not_yet_pinned` entry (a test fails if an id is in both).
   When *rotating* a digest, say in the commit message why the bytes changed upstream.
5. **Wire a new loader** (if the artifact is new): call `verify_file` / `verify_bundle` / `verify_hf_files` on the bytes on disk
   immediately before the parser, on every use (not only after download); call `require_pinned` before any download starts; delete a
   file you just downloaded if it fails; do not delete an existing cache. Add the id to `test_pipe12_checkpoint_manifest_coverage.py`.
6. **Run the tests:** `cd geper && python -m pytest -p no:cacheprovider -q tests/test_pipe12_*`. They validate every manifest entry
   (digest shape, size, provenance fields, that every recorded cross-check matched), that every loader's artifact is pinned or
   explicitly refused, and that no module that fetches weights lacks the gate.
7. **Get the manifest change reviewed in a commit** before it is deployed. The manifest is code: do not hot-edit it on a server.

## 8. Tests and negative controls

`geper/tests/test_pipe12_checkpoint_integrity.py` (verifier and manifest), `..._splicebert.py` (download, extraction, cache reuse),
`..._wiring.py` (each loader), `test_pipe12_checkpoint_manifest_coverage.py` (every artifact pinned or refused; source scan), and the
existing `test_pipe12_splicebert_download_and_extract_end_to_end.py` (hostile-but-correctly-hashed archives still cannot write outside
the checkpoint directory).

Negative controls: a flipped byte, a truncated file, an extended file, an empty file, a missing file, a missing manifest entry, a
malformed or missing manifest, an empty / placeholder / wrong-length / non-hex / uppercase digest, a missing or nonsense size, an
extra planted file, a cache altered after a good download (rejected on reuse and left in place), a bad fresh download (deleted), the
archive digest checked before `tarfile.open` is reached, and `torch.load` / `from_pretrained` / `exec` of `layers.py` never reached
for refused bytes. Each test was shown able to fail by temporarily breaking the check it guards (27 mutations, all caught, each
file restored byte-for-byte and confirmed with `cmp`).

## Pinned references (PIPE-12 follow-up, 2026-11-28)

Four references used to follow something that can move. Each now names an immutable identifier, the loader refuses any other value (it does not
fall back), and the manifest records the identifier, the source, the retrieval date, the verification method and an evidence class for the
artifacts it governs (`provenance.pinned_reference`).

| Reference | Immutable identifier now used | Where it is enforced | Evidence class |
|---|---|---|---|
| SpliceFormer production reference | git commit `24c0d2fef64bbd5cee3bd09222c432c97a0c9827` ("Create LICENSE", MIT, since 2026-12-14; the checkpoints are byte-identical to the earlier pin `2c225dc23794007d7fc0db6b710b5addf2330303`, which the tag `v1.0.0` named and which had no licence file; `main` changed the checkpoints and is not used) | default of `GEPER_SPLICEFORMER_SOURCE_REF` in `geper/config.py`; the loader refuses any other 40-hex commit or any tag | `independently_cross_checked` (the same 10 files are in the Zenodo archive of that tag, 148 MB, md5 matches Zenodo's) |
| RNA-FM (and mRNA-FM) | HuggingFace revision `91d4a46d28d8054a7b429955e8fc0c253ba0afd6` (`cuhkaih/rnafm`; the API's current `sha`, and the LFS oids at that revision equal the manifest digests) | `revision=` on every `hf_hub_download`; any other revision raises `CheckpointReferenceNotApprovedError` | `same_origin_checksum` |
| SPiP reference files hosted on GitHub | git commit `cae95fe0ee7a2602630b7a4eacbf7cfa0e1763f0` (was `master`) | fetch URLs name the commit; the loader refuses any other | `same_origin_checksum` |
| SPiP transcriptome files on SourceForge | **not pinnable**: SourceForge serves an unversioned download URL | SHA-256 only (the manifest says so explicitly: identifier `null`) | `same_origin_checksum` |
| MMSplice | wheel `mmsplice==2.4.0`, SHA-256 `d70a3a281b9433b89e6a8612cc2ca2611f54c35b90f46e16772b2868ec94b60a` (PyPI's JSON API and our own hash of the downloaded wheel agree; the sdist `e467f5a9...c0ed` is deliberately not accepted) | Dockerfile and runtime fallback both use `pip install --no-deps --require-hashes --only-binary=:all:` with that hash; the loader refuses an installed version other than `2.4.0` | `independently_cross_checked` (the PyPI wheel, the PyPI sdist and the GitHub blobs of `gagneurlab/mmsplice@31513da` are byte-identical for the six files we use) |

**Evidence classes, and what is NOT claimed.** `publisher_authenticated` (a cryptographic signature or attestation by the publisher that we
verified) is **not** assigned to any artifact: no publisher of these four signs its releases or publishes a checksum. `independently_cross_checked`
means the same bytes arrive through another channel and match; the same authors or maintainers stand behind both channels, so it does not rule out a
compromise that predates the second copy. `same_origin_checksum` means the host that serves the file also publishes the checksum: it detects
corruption and our own mistakes, not a hostile host. A GitHub commit carrying GitHub's `web-flow` signature shows only that GitHub performed the merge.
Pinning an identifier makes a change by the publisher visible (the loader fails closed, as an availability problem); it does not make the pinned bytes
authentic. The SHA-256 values remain GEPER's trust-on-first-use hashes, cross-checked as stated.

**Updating a pin.** Resolve the new identifier live, re-derive every affected digest from a fresh download, record the new evidence in the manifest, change
the constant in the loader and the Dockerfile in the same reviewed change, and run `tests/test_pipe12_pinned_references_*.py` (they fail if the
loader, the Dockerfile and the manifest disagree).

