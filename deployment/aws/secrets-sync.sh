#!/usr/bin/env bash
# Keep GEPER's secret FILES in AWS Secrets Manager, and put them back on a host (docs/AWS_DEPLOYMENT.md, "Secrets").
#
#   deployment/aws/secrets-sync.sh push   # once, after creating the files: each file -> secret geper/<env>/<file name>
#                                         #   needs YOUR admin credentials (AWS_PROFILE), never the instance role
#   deployment/aws/secrets-sync.sh pull   # on a new or rebuilt host: each secret -> file (mode 600); the instance role may do this
#   deployment/aws/secrets-sync.sh list   # the names only, never a value
#
# Settings: CLINICAL_SECRETS_DIR (default /srv/geper/secrets), GEPER_SECRETS_PREFIX (default geper/demo), AWS_REGION (default ap-south-1),
# GEPER_SECRETS_KMS_KEY (optional KMS key id for new secrets). It never prints a value, never writes a file inside a git checkout and,
# on pull, never overwrites a file that already exists (delete it first to replace it). The two MFA key shares are ONE PER CUSTODIAN:
# by default they are NOT pushed (GEPER_PUSH_KEY_SHARES=1 to push them, each to its own secret, if the custodians agree; see
# docs/CLINICAL_DEPLOYMENT.md, "Multi-factor authentication key: two custodians").
set -euo pipefail
cmd="${1:-}"
DIR="${CLINICAL_SECRETS_DIR:-/srv/geper/secrets}"
PREFIX="${GEPER_SECRETS_PREFIX:-geper/demo}"
REGION="${AWS_REGION:-ap-south-1}"
aws_() { aws --region "$REGION" "$@"; }
die() { echo "secrets-sync: $*" >&2; exit 2; }
command -v aws >/dev/null || die "the AWS CLI v2 is not installed"
case "$PREFIX" in */*) ;; *) die "GEPER_SECRETS_PREFIX must look like geper/demo";; esac
if git -C "$DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then die "$DIR is inside a git checkout; keep secrets outside it"; fi

is_share() { case "$1" in clinical_totp_key_share_a|clinical_totp_key_share_b) return 0;; *) return 1;; esac; }

case "$cmd" in
  push)
    [ -d "$DIR" ] || die "$DIR does not exist"
    for f in "$DIR"/*; do
      [ -f "$f" ] || continue
      name="$(basename "$f")"
      if is_share "$name" && [ "${GEPER_PUSH_KEY_SHARES:-0}" != "1" ]; then echo "skip   $name (custodian's share; GEPER_PUSH_KEY_SHARES=1 to push)"; continue; fi
      id="$PREFIX/$name"
      if aws_ secretsmanager describe-secret --secret-id "$id" >/dev/null 2>&1; then
        aws_ secretsmanager put-secret-value --secret-id "$id" --secret-string "file://$f" >/dev/null
        echo "update $id"
      else
        kms=(); [ -n "${GEPER_SECRETS_KMS_KEY:-}" ] && kms=(--kms-key-id "$GEPER_SECRETS_KMS_KEY")
        aws_ secretsmanager create-secret --name "$id" "${kms[@]}" --secret-string "file://$f" \
          --tags Key=app,Value=geper >/dev/null
        echo "create $id"
      fi
    done ;;
  pull)
    umask 077
    mkdir -p "$DIR"; chmod 700 "$DIR"
    names="$(aws_ secretsmanager list-secrets --filters Key=name,Values="$PREFIX/" --query 'SecretList[].Name' --output text)"
    [ -n "$names" ] || die "no secret under $PREFIX/ (run push first, from an admin session)"
    for id in $names; do
      name="${id#"$PREFIX"/}"
      case "$name" in */*|.*|"") echo "skip   $id (not a plain file name)"; continue;; esac
      out="$DIR/$name"
      if [ -e "$out" ]; then echo "keep   $name (exists)"; continue; fi
      aws_ secretsmanager get-secret-value --secret-id "$id" --query SecretString --output text > "$out.tmp"
      chmod 600 "$out.tmp"; mv "$out.tmp" "$out"
      echo "wrote  $name"
    done
    # The engine's workers run as uid 10002 and read these two by ownership (docs/PROCESSING_DEPLOYMENT.md).
    for name in clinical_worker_dsn analysis_sender_api_keys; do
      [ -f "$DIR/$name" ] && { sudo chown 10002:10002 "$DIR/$name" 2>/dev/null || echo "note   chown 10002:10002 $DIR/$name yourself"; }
    done ;;
  list)
    aws_ secretsmanager list-secrets --filters Key=name,Values="$PREFIX/" --query 'SecretList[].Name' --output text | tr '\t' '\n' ;;
  *) echo "usage: secrets-sync.sh push|pull|list" >&2; exit 2 ;;
esac
