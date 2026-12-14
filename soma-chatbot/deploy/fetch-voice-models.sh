#!/usr/bin/env bash
# Download Soma's speech-to-text and voice models to the folders docker-compose.hospital.yml mounts (README.md, "Running it").
#
#   deploy/fetch-voice-models.sh                 # into /srv/soma/models/{whisper,chatterbox}
#   SOMA_MODELS_DIR=/data/soma/models deploy/fetch-voice-models.sh
#
# Run it on a GEPER machine that may download (the voice services themselves run with HF_HUB_OFFLINE=1 and never download), then
# copy the folders to a hospital server if it is another machine. Standard tools only: curl and python3, nothing is installed.
#
#   whisper/     Systran/faster-whisper-large-v3 (MIT): config.json, model.bin (about 3.1 GB), preprocessor_config.json,
#                tokenizer.json, vocabulary.json
#   chatterbox/  ResembleAI/chatterbox (MIT), the four Chatterbox Multilingual files: ve.pt, t3_mtl23ls_v2.safetensors (about 2.1 GB),
#                s3gen.pt (about 1.1 GB), grapheme_mtl_merged_expanded_v1.json, plus two small optional
#                files the library also looks for: conds.pt (default voice conditioning) and Cangjie5_TC.json (Chinese text)
#
# PINNING. Each repository is resolved ONCE to its commit id (SOMA_WHISPER_REVISION / SOMA_CHATTERBOX_REVISION to give one), every file
# is downloaded from that commit, and MANIFEST.txt in each folder records the repository, the commit and every file's SHA-256, so the
# same bytes can be checked again on another server (`sha256sum -c` on the manifest's lines). A folder that already has a MANIFEST.txt
# is left alone; delete the folder to fetch again. Files are written to a temporary folder and moved into place only when all are in.
set -euo pipefail
ROOT="${SOMA_MODELS_DIR:-/srv/soma/models}"
HF="${SOMA_HF_ENDPOINT:-https://huggingface.co}"
case "$HF" in https://*) ;; *) echo "fetch-voice-models: SOMA_HF_ENDPOINT must be https" >&2; exit 2;; esac

resolve() {  # repo revision -> commit id
  curl -fsSL --retry 3 "$HF/api/models/$1/revision/$2" | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["sha"])'
}

fetch() {  # folder repo revision file...
  local dest="$ROOT/$1" repo="$2" rev="$3"; shift 3
  if [ -f "$dest/MANIFEST.txt" ]; then echo "keep $dest (has MANIFEST.txt)"; return; fi
  local commit; commit="$(resolve "$repo" "$rev")"
  [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || { echo "fetch-voice-models: could not resolve $repo@$rev" >&2; exit 1; }
  local tmp="$dest.partial"
  rm -rf "$tmp"; mkdir -p "$tmp"
  echo "fetch $repo@$commit -> $dest"
  for f in "$@"; do
    curl -fL --retry 3 --progress-bar -o "$tmp/$f" "$HF/$repo/resolve/$commit/$f"
  done
  {
    echo "# $repo @ $commit (fetched $(date -u +%FT%TZ) by deploy/fetch-voice-models.sh)"
    (cd "$tmp" && sha256sum "$@")
  } > "$tmp/MANIFEST.txt"
  rm -rf "$dest"; mv "$tmp" "$dest"
  chmod -R a+rX "$dest"
}

mkdir -p "$ROOT"
fetch whisper Systran/faster-whisper-large-v3 "${SOMA_WHISPER_REVISION:-main}" \
  config.json model.bin preprocessor_config.json tokenizer.json vocabulary.json
fetch chatterbox ResembleAI/chatterbox "${SOMA_CHATTERBOX_REVISION:-main}" \
  ve.pt t3_mtl23ls_v2.safetensors s3gen.pt grapheme_mtl_merged_expanded_v1.json conds.pt Cangjie5_TC.json
echo "done: $ROOT/whisper and $ROOT/chatterbox (see each MANIFEST.txt for the pinned commit)"
