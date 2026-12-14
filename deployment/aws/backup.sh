#!/usr/bin/env bash
# Nightly copy of the clinical database to the backup bucket (docs/AWS_DEPLOYMENT.md, "Backups").
#
#   deployment/aws/backup.sh                    # one backup now
#   crontab: 30 2 * * * /home/ubuntu/GEPER/deployment/aws/backup.sh >> /srv/geper/backup.log 2>&1
#
# pg_dump (custom format) runs INSIDE the bundled database container and streams straight to S3 over TLS (aws s3 cp -), so no
# unencrypted dump is left on the host's disk; the bucket's default encryption encrypts it at rest. The host role may only PUT under
# db/ (deployment/aws/render_policies.py): it can neither read nor delete a backup, so a compromised host cannot destroy them.
# Restoring needs an admin's credentials (docs/AWS_DEPLOYMENT.md). For production, use python -m clinical.backup_tool (encrypted with a
# key the host does not hold) and a restore drill; this script is the demo's minimum.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
bucket="${GEPER_BACKUP_BUCKET:?set GEPER_BACKUP_BUCKET (the backup bucket name)}"
db="${CLINICAL_DB_NAME:-clinical}"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
key="db/${db}-${stamp}.dump"
"$REPO/deployment/aws/geper-compose.sh" exec -T clinical-db pg_dump -U postgres -d "$db" -Fc \
  | aws --region "${AWS_REGION:-ap-south-1}" s3 cp - "s3://$bucket/$key" --expected-size 10737418240 --only-show-errors
echo "backup: s3://$bucket/$key ($(date -u +%FT%TZ))"
