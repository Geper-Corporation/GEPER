#!/usr/bin/env bash
# Prepare soma-1 in /srv/soma/ollama for the hospital deployment.
#
# Run this on a GEPER machine that may download (the hospital stack itself has no route out), then
# copy /srv/soma/ollama to the hospital server if it is a different machine:
#
#   deploy/prepare-model.sh            # Gemma 4 26B (the default in soma/model.json)
#   deploy/prepare-model.sh --fallback # Gemma 4 E4B, for a GPU too small for 26B
#   deploy/prepare-model.sh --auto     # picks for this machine (scripts/pick_model.py)
#
# It uses the same pinned Ollama image as docker-compose.hospital.yml, pulls the base model, builds
# the soma-1:latest alias from it, and stops if Ollama does not list tool support for the result.
# Afterwards, start the stack and run scripts/check_model.py against it.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
choice="$here/soma/model.json"
store="${SOMA_OLLAMA_DIR:-/srv/soma/ollama}"

read_choice() {
  python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$choice" "$1"
}

alias_name="$(read_choice alias)"
version="$(read_choice ollama_version)"
base="$(read_choice base_model)"
if [[ "${1:-}" == "--auto" ]]; then
  echo "Model choice for this machine: $(python3 -I "$here/scripts/pick_model.py")"
  if [[ "$(python3 -I "$here/scripts/pick_model.py" --quiet)" == "fallback" ]]; then
    base="$(read_choice fallback_base_model)"
  fi
elif [[ "${1:-}" == "--fallback" ]]; then
  base="$(read_choice fallback_base_model)"
elif [[ -n "${1:-}" ]]; then
  echo "Unknown option: $1 (use --fallback, --auto or nothing)" >&2
  exit 2
fi

image="ollama/ollama:${version}"
name="soma-prepare-$$"
mkdir -p "$store"

echo "Preparing $alias_name from $base with $image in $store"
docker run -d --rm --name "$name" -v "$store:/root/.ollama" "$image" >/dev/null
trap 'docker stop "$name" >/dev/null 2>&1 || true' EXIT

for _ in $(seq 1 30); do
  docker exec "$name" ollama list >/dev/null 2>&1 && break
  sleep 1
done

docker exec "$name" ollama pull "$base"
docker exec "$name" sh -c "printf 'FROM %s\n' '$base' > /tmp/Modelfile && ollama create '$alias_name' -f /tmp/Modelfile"

if docker exec "$name" ollama show "$alias_name" | grep -qiE '^\s*tools\s*$'; then
  echo "$alias_name is ready and Ollama lists tool support for it."
else
  echo "Ollama does not list tool support for $alias_name. Soma needs tool calling; do not deploy this model." >&2
  docker exec "$name" ollama show "$alias_name" >&2 || true
  exit 1
fi
