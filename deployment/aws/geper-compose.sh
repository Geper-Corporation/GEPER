#!/usr/bin/env bash
# The ONE Compose command line for GEPER on an AWS host (docs/AWS_DEPLOYMENT.md). Run from anywhere; arguments go to `docker compose`.
#
#   deployment/aws/geper-compose.sh up -d            # start or update everything
#   deployment/aws/geper-compose.sh ps               # what is running
#   deployment/aws/geper-compose.sh logs -f clinical-api
#   deployment/aws/geper-compose.sh --profile ops run --rm clinical-provision --help
#
# It reads the settings from .env.aws at the repository root (GEPER_ENV_FILE to use another file) and adds the Soma overlay when that
# file says GEPER_WITH_SOMA=1. Profiles with-db (the bundled database) and platform (the operators' and support service) are always on.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="${GEPER_ENV_FILE:-$REPO/.env.aws}"
[ -f "$ENV_FILE" ] || { echo "geper-compose: $ENV_FILE is missing (cp .env.aws.example .env.aws and fill it in)" >&2; exit 2; }
with_soma="$(sed -n 's/^GEPER_WITH_SOMA=//p' "$ENV_FILE" | tail -1 | tr -d '[:space:]')"
files=(-f "$REPO/docker-compose.clinical.yml" -f "$REPO/docker-compose.processing.yml"
       -f "$REPO/docker-compose.clinical.staff-portal.yml" -f "$REPO/docker-compose.aws.yml")
if [ "$with_soma" = "1" ]; then
  files+=(-f "$REPO/docker-compose.aws.soma.yml")
  # That overlay joins a network Soma's own compose project owns. Compose only reports a missing one at `up`, as
  # "network <name> declared as external, but could not be found", which reads like a fault in this repository.
  edge="$(sed -n 's/^SOMA_EDGE_NETWORK=//p' "$ENV_FILE" | tail -1 | tr -d '[:space:]')"
  edge="${edge:-geper-edge}"
  if ! docker network inspect "$edge" >/dev/null 2>&1; then
    echo "geper-compose: GEPER_WITH_SOMA=1, but the '$edge' network does not exist. Create it and start Soma first (the" >&2
    echo "  'Soma' section of docs/AWS_DEPLOYMENT.md), or set GEPER_WITH_SOMA=0 in $ENV_FILE to run without Soma." >&2
    exit 2
  fi
fi
cd "$REPO"
exec docker compose --project-name "${GEPER_PROJECT_NAME:-geper}" --env-file "$ENV_FILE" "${files[@]}" \
  --profile with-db --profile platform "$@"
