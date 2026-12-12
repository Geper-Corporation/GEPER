# Installing GEPER at a hospital with no internet access

This is the order of steps for a site whose GEPER host cannot reach the internet, keeps its signed reports in its own MinIO,
and runs the models and reference lookups from local copies. Everything that needs the internet happens once, on a
connected build machine; the results are carried to the site.

Status, as of the commit that added this page:

| Step | Ready in the repository | Still to do |
|---|---|---|
| 1. Build the base image | yes (`Dockerfile`) | nothing |
| 2. Fetch the model weights into a seed | yes (`scripts/build_model_cache_seed.py`, tested on fake seeds) | **the download itself** (several GB) |
| 3. Bake the seed into the offline image | yes (`Dockerfile.bridge-ready`, `scripts/build_bridge_ready.sh`) | run it once the seed exists |
| 4. Build the reference data bundle | yes (`geper/build_offline_bundle.py`, tested on small sample files with the real `bgzip`/`tabix`) | **the downloads** (about 50 GB in, 35 GB out) |
| 5. Start the stack offline | yes (`docker-compose.processing.offline.yml`) | nothing |
| 6. Report store on the hospital's MinIO | yes (`docker-compose.clinical.onsite-store.yml`, `deployment/minio/`); the store contract passes in CI against a real MinIO server | run the contract once against the hospital's own MinIO |

## 1. Build the base image (connected machine)

```bash
docker build -t geper:latest .
```

## 2. Fetch the model weights into a seed (connected machine, needs internet)

The four models (ESM2, MMSplice, HyenaDNA, RNA-FM) are downloaded once into a directory called the *seed*. MMSplice's
weights come inside its pip package, so the seed holds the other three. The script runs inside the image so the library
versions match exactly what will run at the site.

```bash
mkdir -p /srv/geper/model_cache_seed
docker run --rm -v /srv/geper/model_cache_seed:/seed geper:latest \
    python /app/scripts/build_model_cache_seed.py fetch --dest /seed
```

`fetch` refuses a non-empty directory, loads each model the way GEPER does (so every checksum in
`geper/pipeline/models/checkpoint_manifest.json` is checked), writes the ESM2 `refs/main` file in the exact form the
offline loader needs, and ends by running `check`. To check a seed again at any time, or to pack it for carrying:

```bash
python scripts/build_model_cache_seed.py check --seed /srv/geper/model_cache_seed --inventory
python scripts/build_model_cache_seed.py pack  --seed /srv/geper/model_cache_seed --out model_cache_seed.tar.gz
```

The seed covers what the offline acceptance test loads. AlphaMissense scores and the Ensembl transcript file are not
in it; at the site they come from their local-file settings (step 5).

`pack` keeps the HuggingFace symlinks as symlinks. Copying a seed with a tool that turns them into files breaks the
offline ESM2 load, which is why the tarball is the safe way to move it.

## 3. Bake the seed into the offline image

```bash
bash scripts/build_bridge_ready.sh --seed /srv/geper/model_cache_seed
```

The script ends with the acceptance test: all four models must load in a container with no network at all
(`scripts/verify_offline_models.py` under `--network none`). Then save the image for the trip: `docker save geper:bridge-ready | gzip > geper-bridge-ready.tar.gz`, and `docker load` it at the site.

## 4. Build the reference data bundle (connected machine, needs internet)

Follow `geper/OFFLINE_MODE.md`, "Building and updating a bundle": reference FASTA, ClinVar, dbSNP, 1000 Genomes SAS and
functional evidence, then `verify`. Copy the whole bundle directory to the site and run `verify` again there.

The 1000 Genomes SAS part keeps only allele counts per South Asian sub-population, never individual genotypes. The
terms it is shared under are in `docs/1000GENOMES_SAS_LICENCE_VERIFICATION.md`.

## 5. Start the processing stack offline (site)

```bash
# .env.processing, in addition to the usual settings:
GEPER_OFFLINE_IMAGE=geper:bridge-ready
GEPER_OFFLINE_BUNDLE_HOST_DIR=/srv/geper/offline_bundle/geper-offline-bundle-2026-12

docker compose -f docker-compose.processing.yml -f docker-compose.processing.offline.yml --env-file .env.processing up -d
```

The overlay runs the worker on the offline image, points every model cache at the seed inside the image, sets
`HF_HUB_OFFLINE` and `TRANSFORMERS_OFFLINE`, turns on `GEPER_OFFLINE_MODE` and mounts the bundle read-only. A missing
bundle stops Compose before anything starts.

Other stages have their own local-file switches, which the overlay does not set because each needs its own file:
Ensembl and PVS1 transcripts (`GEPER_ENSEMBL_OFFLINE`, `GEPER_ENSEMBL_LOCAL_FILE`, `GEPER_PVS1_OFFLINE`), MANE, UniProt,
InterPro, AlphaFold, HPO, Orphanet, ClinGen, gnomAD (local VCFs), conservation (local bigWigs) and AlphaMissense (local
files). See `geper/PACKAGING_OFFLINE_DATABASE_CACHES.md` for what each file is and how often it changes. Add the ones the
site needs to the overlay's `environment:` and mount each file read-only.

Not yet tested end to end: the worker running on a read-only root filesystem with the HuggingFace cache inside the image
(the libraries are told not to write in offline mode; the first site start should be watched for a write error).

## 6. Report store on the hospital's MinIO (site)

1. Create the bucket with object locking: `mc mb --with-lock ALIAS/BUCKET`.
2. Create a GEPER user and give it exactly `deployment/minio/geper-user-policy.json` (replace `REPLACE_BUCKET` and
   `REPLACE_PREFIX`). It can write, read pinned versions, extend retention and set legal holds; it cannot delete, bypass
   governance or change the bucket, and a write without an object-lock mode is refused.
3. Run the contract once, as a throw-away user with that policy plus `deployment/minio/contract-preflight-policy.json`,
   against a throw-away bucket on the same MinIO:

   ```bash
   AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... python scripts/run_artifact_store_contract.py contract \
       --s3-compatible-endpoint https://minio.hospital.internal:9000 --ca-bundle /etc/ssl/hospital-ca.pem \
       --bucket geper-contract-test --confirm-disposable-bucket geper-contract-test \
       --lock-mode GOVERNANCE --prefix geper --include-denied-delete-probes --evidence-file contract-evidence.json
   ```

4. Start the clinical stack with the on-site store overlay, as `docker-compose.clinical.onsite-store.yml` describes.

`scripts/run_minio_contract.sh` does steps 1 to 3 against a throw-away local MinIO server. CI runs it on every change
(job "on-site report store contract (real MinIO)"), so the store code and the policy are tested against a real MinIO
server, not an emulator. It is not a substitute for step 3 at the site: the hospital's MinIO version and settings may
differ.

CI tests MinIO `RELEASE.2025-04-22T22-12-26Z`, built from MinIO's source at that tag, because MinIO no longer serves
ready-made binaries or public images. The first runs found two ways MinIO differs from Amazon S3, and both are now handled
and tested. First, MinIO answers a version id it cannot parse with `InvalidArgument`, which the store now reads as "no such
version". Second, MinIO lets a user who holds only `s3:GetObjectVersion` read an object without naming a version, so the
policy in `deployment/minio/` now denies any read whose `s3:versionid` is empty.
