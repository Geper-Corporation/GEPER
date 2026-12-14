# Model, data and package licence review: facts and questions for Legal

> **Update 2026-12-14 (SpliceFormer):** GEPER now pins SpliceFormer at commit `24c0d2fef64bbd5cee3bd09222c432c97a0c9827` ("Create LICENSE", 2024-12-18), where the author's MIT licence is present. The ten checkpoints are byte-identical to the earlier pin `2c225dc23794007d7fc0db6b710b5addf2330303` (tag v1.0.0, no licence file). The SpliceFormer question below is answered by that licence unless counsel reads the weights differently.

Prepared by closure worker W4 (an automated engineering agent), 2026-11-29, for the person responsible for legal review of GEPER's third-party
models, data files and packages.

**This document contains NO legal conclusion, NO opinion on whether any licence permits any GEPER use, and NO statement that any obligation is or
is not met.** It lists what each publisher's own texts say, where those texts are, the SHA-256 of each text as retrieved (so that Legal can confirm
it is reading the same text), where texts disagree or are silent, and the exact question Legal must answer for each flagged item. Where this document says
"states", it means "the cited text contains these words"; it never means "is valid", "applies" or "is enforceable". The sign-off block (section 6) is blank.

Texts were read on 2026-11-29 from the hosts named, at the revision GEPER pins where a pinned revision exists (immutable), otherwise at the default branch as of that day
(movable, marked **HEAD**). Hashes are SHA-256 of the exact bytes served. Retrieval scripts and the raw index: scratch area of the closure session, listed in
`PIPE12_MODEL_INTEGRITY_AND_PROVENANCE_REPORT.md` section 11. GEPER's own existing statements are in `THIRD_PARTY_NOTICES.md`, `geper/LICENSE_AUDIT.md` and
`geper/DATA_SOURCE_LICENSE_AUDIT.md`; this document does not replace them and flags where they differ from the publishers' texts.

Context of use (from the repository, not a legal statement): the processing image runs these models for a clinical decision-support pipeline whose reports are
labelled research use; models are downloaded at first use, not redistributed inside the image (Hugging Face and Zenodo downloads), except that the
`Dockerfile.bridge-ready` image variant bakes a model cache (including ESM-2) into an image layer. Legal must decide what counts as use, hosting, redistribution or commercial use.

## 1. Summary table

| # | Artefact | Used by | Code licence stated | Weights / data licence stated | Gated | Flag |
|---|---|---|---|---|---|---|
| 1 | SpliceFormer (10 checkpoints) | `pipeline/models/spliceformer/` | MIT, **but the LICENSE file does not exist at the pinned commit** | Zenodo record: CC-BY-4.0; GEPER notices say MIT | no | **CONFLICT A** |
| 2 | SpliceBERT | `pipeline/models/splicebert/` | BSD-3-Clause | Zenodo record: CC-BY-4.0 | no | attribution; disabled by default |
| 3 | HyenaDNA | `models/hyenadna.py` | Apache-2.0 | Hugging Face card: BSD-3-Clause | no | code and weights licences differ |
| 4 | RNA-FM / mRNA-FM | `models/rna_fm.py` | MIT (repository and PyPI) | Hugging Face card: Apache-2.0 | no | **CONFLICT C** (minor) |
| 5 | Enformer (port) | `pipeline/models/enformer_plugin.py` | MIT (port code `enformer-pytorch`) | Hugging Face card of the port: CC-BY-4.0; DeepMind README: predictions CC-BY-4.0 | no | **PORT D** |
| 6 | Borzoi (port) | `pipeline/models/borzoi_plugin.py` | Apache-2.0 (port and Calico) | Hugging Face card of the port: CC-BY-4.0; Calico repository states no weights licence | no | **PORT D** |
| 7 | MMSplice | `pipeline/models/mmsplice/` | MIT | same package (bundled weights) | n/a | none seen |
| 8 | SPiP | `pipeline/models/spip/` | MIT | **no data licence stated** for the RefSeq/genome-derived `.RData` files | n/a | **GAP E** |
| 9 | ESM-2 | `models/esm2.py` | MIT | Hugging Face card: MIT | no | pinned file is a bot conversion; repository moved to `biohub/` |
| 10 | Evo 2 | `models/evo2.py` | Apache-2.0 | Hugging Face card: Apache-2.0 | no | training-data licence not addressed |
| 11 | AlphaMissense predictions | `models/alphamissense.py` | Apache-2.0 (code, not used) | CC BY 4.0 (predictions) | n/a | attribution, repository's own open question |
| 12 | R packages `foreach`, `iterators`, `doParallel`, `randomForest`, `codetools` | SPiP runtime | n/a | Apache-2.0, Apache-2.0, GPL-2, GPL (>= 2), GPL | n/a | GPL packages installed beside R (itself GPL-2) |
| 13 | 122 Python packages of the hashed lock | the image | see section 4 | | | 3 LGPL-3.0, 2 MPL-2.0, 2 with no licence metadata |

## 2. Per artefact

For every row: **licence text** (URL; SHA-256 of the bytes retrieved), then the terms the text contains that bear on the topics Legal asked about
(commercial use, redistribution, gating, attribution, research-only wording, derived-data licences), then the question.

### 2.1 SpliceFormer (CONFLICT A)

* Code licence text: `https://raw.githubusercontent.com/benniatli/Spliceformer/main/LICENSE`, MIT, copyright 2024 Benedikt Atli Jonsson, 1,079 bytes, SHA-256 `487b9d345e1a818f1532b7676b2cae46f2ab4a0dc86a53bfa9e0292d63c501e5`.
  **It was added by commit `24c0d2fef64bbd5cee3bd09222c432c97a0c9827` on 2024-12-18.** GEPER downloads the checkpoints from commit
  `2c225dc23794007d7fc0db6b710b5addf2330303` (2024-08-22, the commit the tag `v1.0.0` points to); at that commit `LICENSE` returns HTTP 404 and the tree contains `Code/`, `README.md`, `Results/`, `requirements.txt` only.
* Weights licence text: Zenodo record 14019451 (DOI of the archive of release `v1.0.0`, published 2024-10-31): `metadata.license = cc-by-4.0` (`https://zenodo.org/api/records/14019451`; the CC-BY-4.0 legal code
  `https://creativecommons.org/licenses/by/4.0/legalcode.txt`, 18,657 bytes, SHA-256 `9ba9550ad48438d0836ddab3da480b3b69ffa0aac7b7878b5a0039e7ab429411`).
* GEPER's own `THIRD_PARTY_NOTICES.md` (line 106) states SpliceFormer code MIT and weights **MIT**; the plugin metadata says "MIT" only.
* README (main): the weights "were trained on" ENSEMBL v87 annotations, **17,848 whole-blood RNA-seq samples of the Icelandic cohort sequenced by deCODE Genetics**, and GTEx V8 (15,201 samples). The README states no terms for the use of weights derived from that cohort data.
* Terms present in the texts: CC-BY-4.0 requires attribution (credit, licence link, indication of changes); MIT requires the copyright and permission notice to accompany copies; neither is non-commercial; no gating.
* **Questions for Legal:** (A1) Which licence governs the checkpoints GEPER downloads: the MIT file added after the pinned commit, the CC-BY-4.0 on the Zenodo archive of the same release, both, or neither? (A2) If CC-BY-4.0 applies, what attribution must a report or the product carry, and does the current plugin metadata satisfy it? (A3) Does Legal require anything about weights trained on the deCODE Icelandic cohort RNA-seq (consent, data-use terms), given that the publisher states none?

### 2.2 SpliceBERT

* Code: `https://raw.githubusercontent.com/biomed-AI/SpliceBERT/HEAD/LICENSE` (**HEAD**), BSD-3-Clause, 1,496 bytes, SHA-256 `3cca180f2830fc54b994468cc06abc8a4437b413678b9ab5d607b73d3cd1b872`.
* Weights: Zenodo record 7995778 (created 2023-06-02, creators Chen K. et al.): `metadata.license = cc-by-4.0`. The pinned file is `models.tar.gz` (217,605,407 bytes; Zenodo md5 `a51911d7d59fa6f0b07db4abaa820d84`).
* Terms present: CC-BY-4.0 attribution; BSD-3-Clause notice retention and no-endorsement clause. Not non-commercial. Not gated. The model is disabled by default in GEPER (`ENABLE_SPLICEBERT=false`, a stability gate not a licensing one).
* **Question (B1):** What attribution is required for the CC-BY-4.0 weights when the model is enabled, and is "disabled by default but present in the image" a use?

### 2.3 HyenaDNA

* Code: `https://raw.githubusercontent.com/HazyResearch/hyena-dna/d553021b483b82980aa4b868b37ec2d4332e198a/LICENSE` (pinned commit of the vendored code), Apache-2.0, 11,357 bytes, SHA-256 `c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4`.
* Weights: Hugging Face card `LongSafari/hyenadna-medium-450k-seqlen` at the pinned revision `820fe013ec58c0f87f8caba21af0c48fdc8d0ddd`, front matter `license: bsd-3-clause`; the card (README.md, 6,677 bytes, SHA-256 `273893718e3d9ec1adcd462b52127f5a201217d6c39d1bfd13fd963caa2598f1`) names no other terms.
* Terms present: Apache-2.0 patent grant and NOTICE retention (code); BSD-3-Clause notice and no-endorsement (weights). Not gated.
* **Question (C1):** Is it acceptable that code (Apache-2.0) and weights (BSD-3-Clause) of the same model carry different licences, and what notice must accompany each?

### 2.4 RNA-FM and mRNA-FM (CONFLICT C)

* Code: `https://raw.githubusercontent.com/ml4bio/RNA-FM/HEAD/LICENSE` (**HEAD**), MIT, 1,069 bytes, SHA-256 `b0809e99b532fdf51660f5a3d2a9010ed09d15aef0d131ad80fe80c2291a4fba`; the PyPI package `rna-fm==0.2.2` states MIT in its metadata. The repository README states "This source code is licensed under the MIT license" and, in its comparison table, lists the RNA-FM row with licence **MIT** and weights hosted at `huggingface.co/ml4bio/RNA-FM`.
* Weights GEPER downloads: `huggingface.co/cuhkaih/rnafm` at `91d4a46d28d8054a7b429955e8fc0c253ba0afd6` (a different Hugging Face account from the `ml4bio/RNA-FM` the README names; the Hugging Face API answered "Invalid username or password" for `ml4bio/RNA-FM` and `ml4bio/rnafm` on 2026-11-29, i.e. the repository the README links to is not publicly reachable), card front matter `license: apache-2.0` (README 2,177 bytes, SHA-256 `00bb8d8cc6439f4c19cffeef86135917e74dad6ee4dac27a6781bf5c1b32e5d9`). The authors' original CUHK download URL answered HTTP 403 on 2026-11-28 and 2026-11-29.
* Pre-training data per the README: RNAcentral (non-coding RNA). No data licence is stated.
* **Questions (C2):** Is a weights file published by the account `cuhkaih`, under Apache-2.0, a file the MIT-licensed code's authors have authorised under that licence (the README points at a different account)? Is the Apache-2.0 vs MIT difference acceptable? Does the RNAcentral training data impose anything on derived weights?

### 2.5 Enformer (PORT D)

* The model is DeepMind's. GEPER uses a **port by a third party**: weights `EleutherAI/enformer-official-rough` at `affe5713ae9017460706a44108289b13c5fee16c` (card front matter `license: cc-by-4.0`; README 1,125 bytes, SHA-256 `398d37dee237c2a7931e974d8aeadf074309370daa480527ae784d1972a63282`) loaded through `enformer-pytorch==0.8.12` (`https://raw.githubusercontent.com/lucidrains/enformer-pytorch/HEAD/LICENSE`, **HEAD**, MIT, 1,066 bytes, SHA-256 `fe74654058fe2ba069808dbf36defd6e207baf8859f36366a6a3ceae5aa6ecc5`).
* DeepMind's repository `google-deepmind/deepmind-research` is Apache-2.0 (LICENSE 11,358 bytes, SHA-256 `cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30`). Its `enformer/README.md` (**HEAD**, 5,968 bytes, SHA-256 `08e67f46f3b69d5d4b602a6859f46911a9e7ddea6dc7829b3c3fdda00dd586fd`), lines 74-75, states: "All model predictions are licensed under CC-BY 4.0". It states no licence for the weight file itself in the lines retrieved.
* The Hugging Face weights are a conversion; byte-equivalence with DeepMind's original is untestable (different formats) and functional equivalence was not tested.
* **Questions (D1):** Does the CC-BY-4.0 label that a third party applied to a converted copy of DeepMind's weights carry the rights GEPER needs, given that DeepMind's published text covers "model predictions"? (D2) What attribution is required, to whom (DeepMind, the porter, EleutherAI)?

### 2.6 Borzoi (PORT D)

* The model is Calico's (`github.com/calico/borzoi`, Apache-2.0: LICENSE 9,138 bytes, SHA-256 `3760a0dba24568a5b4a4e41e8aabe5e5e23d81422f26e7623c8ba5cf13ef6c05`; its README, 10,792 bytes, SHA-256 `1ce0dd16428e0949a834a797eaae8a5ac73072600afc1f6d3f6fd69d5dd1fff2`, contains no licence statement for the weights).
* GEPER uses a port: weights `johahi/borzoi-replicate-0` at `521db103372769581b8d1d616e6a3b496da490c5` (card `license: cc-by-4.0`; the card is 53 bytes of front matter only, SHA-256 `99e0a0bf14218b4ef8a300a6531088979521ede53a93a3792acaab059dba9ba6`) loaded through `borzoi-pytorch==0.5.1` (Apache-2.0, LICENSE 11,357 bytes, SHA-256 `c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4`). The port's README (`https://raw.githubusercontent.com/johahi/borzoi-pytorch/HEAD/README.md`, **HEAD**, 3,366 bytes, SHA-256 `66488f3dd55d539b9474c3eb70621180b196ba4f4d3cbe0a2ab208cabdbe7c37`), lines 12 and 33: "Ported weights (with permission) are uploaded to Huggingface". No document of that permission was found or could be verified.
* **Questions (D3):** On what basis may a third party relabel Calico's weights CC-BY-4.0 when Calico's repository states no weights licence? (D4) Is "with permission" without an accessible record sufficient for GEPER's use? (D5) The same attribution question as D2.

### 2.7 MMSplice

* `https://raw.githubusercontent.com/gagneurlab/mmsplice/31513da/LICENSE` (pinned-commit corroboration of the wheel), MIT, 1,068 bytes, SHA-256 `5dca65a0e2b937db533ba272a8ff807185debf930bb8874fbc0113c8bfb506ee`. PyPI classifier: MIT. The weights are the `.h5` files inside the same wheel (no separate licence). Not gated.
* No flag. **Question (G1):** none specific; confirm the MIT notice requirement for the redistributed package contents.

### 2.8 SPiP (GAP E)

* Code: `https://raw.githubusercontent.com/LBGC-CFB/SPiP/cae95fe0ee7a2602630b7a4eacbf7cfa0e1763f0/LICENSE` (pinned commit), MIT, 1,069 bytes, SHA-256 `3212348cd64a6a35c53a3c1b6ca2bafffb607d664269fc441906b34eacc5e157`. README lines 168-171: "This project is licensed under the MIT License"; SHA-256 of that README `df614768ff6ea5cb291ea1f867295addd92def8b9c002962beb6228fb56051f4`. The SourceForge project page also states MIT.
* The files GEPER downloads (`model.RData`, `RefFiles.RData`, `dataRefSeqhg19/hg38.RData` from GitHub; `transcriptome_hg19/hg38.RData`, about 390 MB each, from SourceForge) are derived from RefSeq and the human genome builds. **No text states a licence for those data files**; `THIRD_PARTY_NOTICES.md` describes the reference data as "N/A (public-domain-equivalent reference data)", an assertion no publisher text was found to support. The SourceForge files carry no version identifier.
* Runtime: SPiP needs R (GPL-2) and the CRAN packages in 2.12; the image sets `GEPER_ENABLE_SPIP=false`.
* **Questions (E1):** Under what terms may the RefSeq/genome-derived SPiP data files be used and redistributed (the NCBI RefSeq and UCSC/BSgenome terms, or the SPiP authors' terms, or both)? (E2) Is the unversioned, authors-controlled SourceForge download acceptable as the origin of a clinical dependency?

### 2.9 ESM-2

* Code: `facebookresearch/esm` `https://raw.githubusercontent.com/facebookresearch/esm/HEAD/LICENSE` (**HEAD**), MIT, 1,088 bytes, SHA-256 `da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93`.
* Weights: Hugging Face `facebook/esm2_t33_650M_UR50D` (HTTP 307 to `biohub/esm2_t33_650M_UR50D` on 2026-11-29; same commit `08e4846e537177426273712802403f7ba8261b6c`), card front matter `license: mit`, README 1,705 bytes, SHA-256 `462a2f24724e19c6be0efab926315c294a863c9a9770e2c8b3d859b2d81a07de`.
* The pinned `model.safetensors` was added on 2023-03-21 by the Hugging Face `SFconvertbot` conversion service (commit message: "Adding `safetensors` variant of this model (#2)", co-authored by `SFconvertbot`, committed under the account `Rocketknight1`), not uploaded by Meta; the original file is `pytorch_model.bin`. Equivalence of the conversion was not tested.
* The repository's new owner (`biohub`) is a different organisation name from the one in GEPER's records; the licence front matter is unchanged.
* **Questions (F1):** Does the MIT label on the card cover the converted safetensors file and does the change of owning organisation affect GEPER's records or notices? (F2) `Dockerfile.bridge-ready` places the ESM-2 weights (4.6 GB seed) into an image layer: is that redistribution and what notice must accompany the image?

### 2.10 Evo 2

* Code: `https://raw.githubusercontent.com/ArcInstitute/evo2/HEAD/LICENSE` (**HEAD**), Apache-2.0 (full text with appended material), 25,780 bytes, SHA-256 `5bb5812fc2bfb2d777fe5621767172f8ef30be62ad719c87e0f10832336a99e0`.
* Weights: `arcinstitute/evo2_7b_base` at `074097e9dc788e8bfe045d6495b9f6153a7c6bfc`, front matter `license: apache-2.0`, README 1,217 bytes, SHA-256 `b39cc7f28cca98b868aa2e9a8bcb93b11c13937e45f330f616070d8a2545e180`.
* The card does not discuss the licences of the training data (the OpenGenome2 corpus). Evo 2 is GPU-only and is not part of the CPU image.
* **Question (H1):** Does anything attach to model weights trained on a corpus whose component licences are not stated?

### 2.11 AlphaMissense predictions

* Code: `https://raw.githubusercontent.com/google-deepmind/alphamissense/HEAD/LICENSE` (**HEAD**), Apache-2.0, 11,358 bytes, SHA-256 `cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30` (the repository code is not used by GEPER).
* Predictions: the repository README (7,254 bytes, SHA-256 `55af68037f873fdfe3944a099ed5b008319aa6d476be29c68d2e3c68cb41e7d5`), lines 149-150: "AlphaMissense predictions are licensed under the Creative Commons Attribution 4.0 International License (CC BY 4.0)". The bucket's own `README.pdf` (`https://storage.googleapis.com/dm_alphamissense/README.pdf`, 93,890 bytes, SHA-256 `1019e3f8fd28c794971b99be5d7e1c8bc2f14a3f1d5a3d4c73ff39e83289bfbe`) links `creativecommons.org/licenses/by/4.0/legalcode`. GEPER pins the catalogue's GCS generation (immutable), not the README.
* GEPER's config comments record an open question (not settled here): whether the attribution condition is triggered by extracting a single row. **Question (I1):** is an attribution line required in each report that prints an AlphaMissense score, and in the product documentation?

### 2.12 R packages installed for SPiP (new in W4)

Source of the texts: the `DESCRIPTION` `License:` field of each package as listed in CRAN's index (`https://cran.r-project.org/src/contrib/PACKAGES`, retrieved 2026-11-29; SHA-256 of the pinned tarballs in the manifest):
`iterators 1.0.14` Apache License (== 2.0); `foreach 1.5.2` Apache License (== 2.0); `doParallel 1.0.17` GPL-2; `randomForest 4.7-1.2` GPL (>= 2); `codetools 0.2-20` GPL. R itself (`r-base-core`) is GPL-2.
`THIRD_PARTY_NOTICES.md` records that SPiP's CRAN packages "were not individually checked"; this is the first record of their licences. **Question (J1):** the same subprocess/aggregation analysis GEPER applies to `bwa` and R: does it cover GPL-licensed R packages installed on the same host and invoked through `Rscript`?

## 3. Where texts disagree or are silent (the conflicts, restated)

| ID | Conflict or gap | Evidence | Texts that disagree |
|---|---|---|---|
| A | SpliceFormer: MIT code licence file post-dates the pinned commit; Zenodo archive says CC-BY-4.0; GEPER notices say MIT for weights | commit history of `benniatli/Spliceformer`; Zenodo API | MIT (main) / none (pinned commit) / CC-BY-4.0 (Zenodo) / MIT (GEPER notice) |
| C | RNA-FM code MIT, weights Apache-2.0 from another account | repository README vs Hugging Face account `cuhkaih` | MIT / Apache-2.0 |
| D | Enformer and Borzoi weights are third-party conversions relabelled CC-BY-4.0; Calico states no weights licence; "with permission" unrecorded | cards, READMEs | Apache-2.0 repositories / CC-BY-4.0 cards |
| E | SPiP data files: licence absent; GEPER notice asserts "public-domain-equivalent" | no text | none |
| F | ESM-2: pinned weights are a bot conversion; repository renamed to `biohub` | commit `08e4846e`, redirect | n/a |
| G | SpliceBERT, Enformer, Borzoi, AlphaMissense: CC-BY-4.0 attribution is required by the licence text; the product's attribution statement was not found in the report templates by this review | not searched in the report renderer | |

## 4. Python packages in `geper/requirements-model-stack.lock` (122)

Licence metadata read from PyPI JSON for each locked version on 2026-11-29 (`license_expression`, `license`, `License ::` classifiers). The model-stack packages: `torch`, `torchvision`, `torchaudio`
(PyTorch CPU index, BSD-style per the project; the PyPI JSON has no entry for the `+cpu` versions), `transformers` Apache-2.0, `tensorflow` Apache-2.0, `rna-fm` MIT, `evo2` text of Apache-2.0, `enformer-pytorch` MIT, `borzoi-pytorch` metadata value is the literal word "LICENSE" (the file is Apache-2.0),
`mmsplice` MIT. The rest are mostly MIT, BSD or Apache-2.0 (110 of 122 by a keyword count of the metadata; the other 12 are the three `+cpu` torch packages, the items below and a few non-SPDX strings). Items to review:

| Package | Licence metadata | Note |
|---|---|---|
| `psycopg`, `psycopg-binary` 3.3.5 | LGPL-3.0-only | the binary wheel bundles libpq (PostgreSQL licence) |
| `frozendict` 2.5.1 | LGPL-3.0-only | transitive (pulled by `evo2`/`vtx` dependencies) |
| `certifi` 2026.10.18 | MPL-2.0 | |
| `tqdm` 4.70.1 | MPL-2.0 AND MIT | |
| `namex` 0.1.0 | no licence field in PyPI metadata (a `LICENSE` file ships in the wheel) | Keras dependency |
| `vtx` 1.1.0 | no licence field in PyPI metadata (wheel ships `licenses/LICENSE`, Apache-2.0 text, SHA-256 `2bc57864d43f8c42416b6d93dce06215d9dae05dd13ced3c4d68a1611ec62bcd`) | Evo 2 dependency |
| `biopython` 1.88 | `LicenseRef-Biopython-License-Agreement` | dual-licence text |

**Question (K1):** which of these package licences, if any, need a notice in the image or the product documentation? Full per-package list: scratch file `lic/pkg_licences.json` (122 rows; the report section 11 names where it is kept).

## 5. Things this review did not do

* It did not read any contract, terms of service of Hugging Face, Zenodo, Google Cloud Storage or SourceForge, or any export-control or data-protection rule.
* It did not verify that any repository owner is who they claim to be; it did not check the identity behind `cuhkaih`, `johahi` or `biohub`.
* It did not check the licences of the Python packages' own dependencies beyond the lock, the apt packages in the image (see `THIRD_PARTY_NOTICES.md`), freebayes, BLAST+ or the base images.
* It did not review GEPER's own report templates for attribution lines.
* The cited default-branch texts (**HEAD**) can change after 2026-11-29; the hashes above identify what was read.

## 6. Sign-off (blank)

| Item | Decision / answer | Name | Role | Date | Signature |
|---|---|---|---|---|---|
| A1-A3 SpliceFormer licence conflict | | | | | |
| B1 SpliceBERT attribution | | | | | |
| C1 HyenaDNA licences | | | | | |
| C2 RNA-FM weights account and licences | | | | | |
| D1-D5 Enformer and Borzoi ports | | | | | |
| E1-E2 SPiP data licence and origin | | | | | |
| F1-F2 ESM-2 conversion, rename, image layer | | | | | |
| H1 Evo 2 training data | | | | | |
| I1 AlphaMissense attribution | | | | | |
| J1 GPL R packages | | | | | |
| K1 Python package notices | | | | | |
| Overall: documents that Legal considers authoritative for each artefact | | | | | |
