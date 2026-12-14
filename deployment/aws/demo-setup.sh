#!/usr/bin/env bash
# Sets up the SYNTHETIC investor demo on a GEPER AWS host that is already up (docs/AWS_DEPLOYMENT.md, "Investor demo data").
#
#   deployment/aws/demo-setup.sh OPERATOR_EMAIL
#
# Refuses unless .env.aws says CLINICAL_DEPLOYMENT_ENVIRONMENT=test, CLINICAL_PATIENT_REPORT_ALLOW_SYNTHETIC_DATA=1 and
# GEPER_ANALYSIS_SENDER_DATA_CLASS=synthetic. Then, in order:
#   1. marks the DATABASE as non-production (ALTER DATABASE ... SET clinical.data_environment = 'non_production'), the third of the three
#      independent conditions for synthetic data (clinical/deployment_environment.py); only the database owner can do this;
#   2. creates the first platform operator (python -m clinical.platform_bootstrap) and keeps its one-time activation code in a mode-600
#      file under $DEMO_DIR, never on screen;
#   3. runs scripts/onboarding_demo_seed.py against the API on 127.0.0.1 (two hospitals named "[SYNTHETIC DEMO] ...", each with an
#      Administrator, Orderer, Lab technician, Interpreter, Approver and Auditor; e-mail addresses end in .invalid). Every demo login
#      (email, password, authenticator secret) goes to $DEMO_DIR/demo_credentials.json, mode 600: the demo's only credential store;
#   4. gives each demo hospital an engine key: writes $CLINICAL_SECRETS_DIR/analysis_sender_api_keys (org:key) and replaces the
#      GEPER_API_KEYS line in .env.aws (key:org), then recreates the engine API and the sender so they read them;
#   5. creates each hospital's VCF folder under GEPER_VCF_HOST_DIR and copies the synthetic test VCF geper/test_data/nuclear_test.vcf
#      into it as demo-sample.vcf, the path a lab technician gives when requesting an analysis in the demo.
# It is safe to stop and re-run: step 1 is idempotent, step 2 refuses after two operators (then pass DEMO_OPERATOR_FILE=... for the
# seed's --operator-file), step 3 refuses to overwrite its output, step 4/5 only add.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="${GEPER_ENV_FILE:-$REPO/.env.aws}"
C="$REPO/deployment/aws/geper-compose.sh"
email="${1:?usage: demo-setup.sh OPERATOR_EMAIL}"
get() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -1 | tr -d '[:space:]'; }
die() { echo "demo-setup: $*" >&2; exit 2; }

[ "$(get CLINICAL_DEPLOYMENT_ENVIRONMENT)" = test ] || die "CLINICAL_DEPLOYMENT_ENVIRONMENT must be test in $ENV_FILE (this is a synthetic demo)"
[ "$(get CLINICAL_PATIENT_REPORT_ALLOW_SYNTHETIC_DATA)" = 1 ] || die "CLINICAL_PATIENT_REPORT_ALLOW_SYNTHETIC_DATA must be 1"
[ "$(get GEPER_ANALYSIS_SENDER_DATA_CLASS)" = synthetic ] || die "GEPER_ANALYSIS_SENDER_DATA_CLASS must be synthetic"
secrets="$(get CLINICAL_SECRETS_DIR)"; secrets="${secrets:-/srv/geper/secrets}"
vcf_root="$(get GEPER_VCF_HOST_DIR)"; [ -n "$vcf_root" ] || die "GEPER_VCF_HOST_DIR is not set"
DEMO_DIR="${DEMO_DIR:-/srv/geper/demo}"
umask 077
mkdir -p "$DEMO_DIR"; chmod 700 "$DEMO_DIR"
db="${CLINICAL_DB_NAME:-clinical}"

echo "1/5 marking the database $db as non-production"
"$C" exec -T clinical-db psql -v ON_ERROR_STOP=1 -U postgres -d "$db" -qc \
  "ALTER DATABASE \"$db\" SET clinical.data_environment = 'non_production';"
curl -fsS http://127.0.0.1:8000/readyz >/dev/null || die "the API is not ready on 127.0.0.1:8000 (deployment/aws/geper-compose.sh ps)"

operator_args=()
if [ -n "${DEMO_OPERATOR_FILE:-}" ]; then
  operator_args=(--operator-file "$DEMO_OPERATOR_FILE")
  echo "2/5 using the operator in $DEMO_OPERATOR_FILE"
else
  echo "2/5 creating the first platform operator ($email)"
  material="$DEMO_DIR/bootstrap_material.json"
  [ -e "$material" ] && die "$material exists: an operator was already created; pass DEMO_OPERATOR_FILE=... (see the seed's --operator-file)"
  raw="$DEMO_DIR/bootstrap_output.txt"
  "$C" --profile ops run --rm -T clinical-platform-bootstrap --email "$email" --display-name "GEPER demo operator" \
    --operating-context "Synthetic investor demo on AWS ($(date -u +%F)), run by deployment/aws/demo-setup.sh" --yes >"$raw" 2>&1 \
    || { echo "demo-setup: the bootstrap failed; its output (no secret unless it succeeded) is in $raw" >&2; exit 1; }
  python3 -I - "$raw" "$material" "$email" <<'PY'
import json, re, sys
raw, out, email = sys.argv[1:4]
text = open(raw, encoding="utf-8").read()
ids = re.findall(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", text, re.M)
code = re.search(r"ACTIVATION CODE for .*?\n\s+(\S+)\n", text)
if not ids or not code:
    sys.exit("demo-setup: could not read the operator id and activation code from the bootstrap output")
json.dump({"operators": [{"email": email, "operator_id": ids[-1], "activation_code": code.group(1)}]}, open(out, "w"))
PY
  rm -f "$raw"
  operator_args=(--activate-from "$material")
fi

echo "3/5 seeding two synthetic demo hospitals (about five minutes: the API allows ten sign-in calls a minute)"
creds="$DEMO_DIR/demo_credentials.json"
python3 -I "$REPO/scripts/onboarding_demo_seed.py" --i-understand-this-is-synthetic \
  --platform http://127.0.0.1:8001 --tenant http://127.0.0.1:8000 "${operator_args[@]}" --out "$creds"

echo "4/5 giving each demo hospital an engine key"
python3 -I - "$creds" "$secrets/analysis_sender_api_keys" "$ENV_FILE" <<'PY'
import json, os, re, secrets, sys
creds, keys_file, env_file = sys.argv[1:4]
orgs = [h["org_id"] for h in json.load(open(creds))["hospitals"] if h.get("org_id")]
if not orgs:
    sys.exit("demo-setup: no hospital in the seed output")
existing = {}
if os.path.exists(keys_file):
    for pair in open(keys_file).read().strip().split(","):
        if ":" in pair:
            org, key = pair.split(":", 1)
            existing[org.strip()] = key.strip()
for org in orgs:
    existing.setdefault(org, secrets.token_hex(32))
fd = os.open(keys_file + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write(",".join(f"{o}:{k}" for o, k in existing.items()) + "\n")
os.replace(keys_file + ".tmp", keys_file)
line = "GEPER_API_KEYS=" + ",".join(f"{k}:{o}" for o, k in existing.items())
text = open(env_file).read()
text = re.sub(r"(?m)^GEPER_API_KEYS=.*$", line, text) if re.search(r"(?m)^GEPER_API_KEYS=", text) else text + "\n" + line + "\n"
os.replace(env_file, env_file + ".before-demo-setup")
fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write(text)
print(f"   {len(existing)} hospital key(s); .env.aws updated (old copy: .env.aws.before-demo-setup)")
PY
sudo chown 10002:10002 "$secrets/analysis_sender_api_keys" 2>/dev/null || echo "   note: chown 10002:10002 $secrets/analysis_sender_api_keys yourself"

echo "5/5 placing the synthetic test VCF for each hospital"
for org in $(python3 -I -c 'import json,sys; print(" ".join(h["org_id"] for h in json.load(open(sys.argv[1]))["hospitals"]))' "$creds"); do
  sudo install -d -m 755 -o 10002 -g 10002 "$vcf_root/$org"
  sudo install -m 644 -o 10002 -g 10002 "$REPO/geper/test_data/nuclear_test.vcf" "$vcf_root/$org/demo-sample.vcf"
  echo "   /data/vcf/$org/demo-sample.vcf"
done
"$C" up -d --force-recreate processing-api analysis-request-sender
echo "demo-setup: done. Demo logins are in $creds (mode 600): keep it off shared drives and delete it with the demo."
