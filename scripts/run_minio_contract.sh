#!/usr/bin/env bash
# The on-site report store contract against a REAL MinIO server, started here as a throw-away local process.
#
# What it does, in order:
#   1. gets the MinIO server and client binaries: the pinned release from MinIO's download site with its published SHA-256, or,
#      if that site does not serve it, built from MinIO's source at the same release tag (MinIO no longer publishes public images);
#   2. makes a throw-away self-signed certificate for localhost (the store refuses plain http, as it must in a hospital);
#   3. starts MinIO with that certificate (root credentials are random and never printed);
#   4. creates a bucket WITH Object Lock (`mc mb --with-lock`) and a GEPER user that carries ONLY
#      deployment/minio/geper-user-policy.json (plus the two read-only bucket calls the contract's preflight makes,
#      deployment/minio/contract-preflight-policy.json);
#   5. runs `scripts/run_artifact_store_contract.py contract --s3-compatible-endpoint https://localhost:PORT` as that user, delete probes
#      included, and writes the evidence JSON;
#   6. stops MinIO and removes its data whatever happened.
#
# Needs: curl, openssl, git and Go (only for the source fallback), and a Python with boto3 + pytest that can import `clinical`
# (pip install -e . ; pip install -r clinical/requirements-dev.lock).
#
#   MINIO_BIN=/path/to/minio  MC_BIN=/path/to/mc   (optional; skip step 1)
#   MINIO_TAG=RELEASE...                          (optional; the release below)
#   MINIO_PORT=9000  PYTHON=python  EVIDENCE_FILE=minio-contract-evidence.json   (optional)
#
# This is the CI stand-in for a hospital's store. A PASS here says GEPER's store code and policy work against this MinIO release; the
# hospital still runs the same contract once against its own MinIO (docs/ONSITE_OFFLINE_INSTALL.md, step 6).
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$PWD"

MINIO_TAG="${MINIO_TAG:-RELEASE.2025-04-22T22-12-26Z}"
PORT="${MINIO_PORT:-9000}"
PY="${PYTHON:-python}"
EVIDENCE="${EVIDENCE_FILE:-minio-contract-evidence.json}"
BUCKET="geper-contract-$(date +%s)"
PREFIX="geper"

WORK="$(mktemp -d)"
SERVER_PID=""
cleanup() {
  if [ -n "$SERVER_PID" ]; then kill "$SERVER_PID" 2>/dev/null || true; wait "$SERVER_PID" 2>/dev/null || true; fi
  rm -rf -- "$WORK"
}
trap cleanup EXIT
mkdir -p "$WORK/bin" "$WORK/certs/CAs" "$WORK/data" "$WORK/mc/certs/CAs" "$WORK/policies"

# --- 1. binaries ------------------------------------------------------------------------------------------------------------
download_checked() {  # url dest: fetch url and url.sha256sum, refuse a mismatch
  curl -fsSL --retry 2 -o "$2" "$1" || return 1
  want="$(curl -fsSL --retry 2 "$1.sha256sum" | awk '{print $1}')" || return 1
  got="$(sha256sum "$2" | awk '{print $1}')"
  [ -n "$want" ] && [ "$want" = "$got" ] || { echo "checksum mismatch for $1"; return 1; }
  chmod +x "$2"
}
build_from_source() {  # repo tag dest
  command -v go >/dev/null || { echo "no Go toolchain for the source build"; return 1; }
  src="$WORK/src-$(basename "$1")"
  git clone -q --depth 1 --branch "$2" "https://github.com/minio/$1.git" "$src" || return 1
  (cd "$src" && GOTOOLCHAIN=auto CGO_ENABLED=0 go build -trimpath -o "$3" .) || return 1
}
newest_tag() {  # repo
  git ls-remote --tags --refs "https://github.com/minio/$1.git" 'RELEASE.*' | awk -F/ '{print $3}' | grep -E '^RELEASE\.[0-9TZ-]+$' | sort | tail -1
}
if [ -z "${MINIO_BIN:-}" ]; then
  MINIO_BIN="$WORK/bin/minio"
  if download_checked "https://dl.min.io/server/minio/release/linux-amd64/archive/minio.$MINIO_TAG" "$MINIO_BIN"; then
    echo "MinIO server: $MINIO_TAG (dl.min.io, sha256 checked)"
  else
    echo "dl.min.io did not serve minio.$MINIO_TAG; building it from source"
    build_from_source minio "$MINIO_TAG" "$MINIO_BIN"
    echo "MinIO server: $MINIO_TAG (built from github.com/minio/minio at that tag)"
  fi
fi
if [ -z "${MC_BIN:-}" ]; then
  MC_BIN="$WORK/bin/mc"
  if download_checked "https://dl.min.io/client/mc/release/linux-amd64/mc" "$MC_BIN"; then
    echo "MinIO client: latest from dl.min.io (sha256 checked)"
  else
    MC_TAG="$(newest_tag mc)"
    echo "dl.min.io did not serve mc; building $MC_TAG from source"
    build_from_source mc "$MC_TAG" "$MC_BIN"
  fi
fi
"$MINIO_BIN" --version | head -1
echo "server binary sha256: $(sha256sum "$MINIO_BIN" | awk '{print $1}')"

# --- 2. certificate ---------------------------------------------------------------------------------------------------------
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
  -keyout "$WORK/certs/private.key" -out "$WORK/certs/public.crt" 2>/dev/null
cp "$WORK/certs/public.crt" "$WORK/mc/certs/CAs/public.crt"

ROOT_USER="root$(openssl rand -hex 6)"
ROOT_PASS="$(openssl rand -hex 24)"
APP_USER="geper$(openssl rand -hex 6)"
APP_PASS="$(openssl rand -hex 24)"
echo "::add-mask::$ROOT_PASS"
echo "::add-mask::$APP_PASS"

for f in geper-user-policy.json contract-preflight-policy.json; do
  sed -e "s/REPLACE_BUCKET/$BUCKET/g" -e "s/REPLACE_PREFIX/$PREFIX/g" "$REPO/deployment/minio/$f" > "$WORK/policies/$f"
done

# --- 3. server --------------------------------------------------------------------------------------------------------------
MINIO_ROOT_USER="$ROOT_USER" MINIO_ROOT_PASSWORD="$ROOT_PASS" \
  "$MINIO_BIN" server "$WORK/data" --address "127.0.0.1:$PORT" --console-address "127.0.0.1:0" --certs-dir "$WORK/certs" \
  > "$WORK/server.log" 2>&1 &
SERVER_PID=$!

mc() { MC_CONFIG_DIR="$WORK/mc" "$MC_BIN" "$@"; }
for _ in $(seq 1 60); do
  if mc alias set local "https://localhost:$PORT" "$ROOT_USER" "$ROOT_PASS" >/dev/null 2>&1 && mc admin info local >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
mc --version | head -1
mc admin info local >/dev/null || { tail -50 "$WORK/server.log"; echo "MinIO did not come up"; exit 1; }

# --- 4. bucket, user, policy ------------------------------------------------------------------------------------------------
mc mb --with-lock "local/$BUCKET"
mc admin user add local "$APP_USER" "$APP_PASS" >/dev/null
mc admin policy create local geper-user "$WORK/policies/geper-user-policy.json"
mc admin policy create local geper-contract-preflight "$WORK/policies/contract-preflight-policy.json"
mc admin policy attach local geper-user --user "$APP_USER"
mc admin policy attach local geper-contract-preflight --user "$APP_USER"

# --- 5. the contract --------------------------------------------------------------------------------------------------------
set +e
AWS_ACCESS_KEY_ID="$APP_USER" AWS_SECRET_ACCESS_KEY="$APP_PASS" \
  env -u AWS_ENDPOINT_URL -u AWS_ENDPOINT_URL_S3 -u AWS_PROFILE \
  "$PY" "$REPO/scripts/run_artifact_store_contract.py" contract \
    --s3-compatible-endpoint "https://localhost:$PORT" --ca-bundle "$WORK/certs/public.crt" \
    --bucket "$BUCKET" --confirm-disposable-bucket "$BUCKET" --region us-east-1 \
    --lock-mode GOVERNANCE --retention-days 1 --prefix "$PREFIX" \
    --include-denied-delete-probes --evidence-file "$EVIDENCE"
rc=$?
set -e
if [ "$rc" -ne 0 ]; then
  echo "---- MinIO server log (last 40 lines) ----"
  tail -40 "$WORK/server.log"
fi
exit "$rc"
