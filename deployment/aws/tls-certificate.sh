#!/usr/bin/env bash
# A Let's Encrypt certificate for GEPER_PUBLIC_HOST, placed where the one-site proxy reads it (docs/AWS_DEPLOYMENT.md, step 7).
#
#   deployment/aws/tls-certificate.sh issue you@geper.in   # first time; port 80 must be free (the proxy not started yet)
#   deployment/aws/tls-certificate.sh renew                # from cron: stops the proxy for a few seconds, renews if due, restarts it
#
# Uses the official certbot image in standalone mode (HTTP-01 on port 80), keeps certbot's state in /srv/geper/letsencrypt, and copies
# the full chain and key to $CLINICAL_SECRETS_DIR/staff_tls_cert.pem and staff_tls_key.pem: the key is owned by uid 101 (the proxy's
# user, nginx-unprivileged) and mode 600. DNS for the host name must already point at this instance's Elastic IP, and the security
# group must allow 80 from anywhere for the challenge. The email is Let's Encrypt's expiry-notice contact.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="${GEPER_ENV_FILE:-$REPO/.env.aws}"
host="$(sed -n 's/^GEPER_PUBLIC_HOST=//p' "$ENV_FILE" | tail -1 | tr -d '[:space:]')"
secrets="$(sed -n 's/^CLINICAL_SECRETS_DIR=//p' "$ENV_FILE" | tail -1 | tr -d '[:space:]')"
secrets="${secrets:-/srv/geper/secrets}"
state="${GEPER_LETSENCRYPT_DIR:-/srv/geper/letsencrypt}"
image="${CERTBOT_IMAGE:-certbot/certbot:v4.1.1}"
case "$host" in ""|*"<"*|*" "*) echo "tls-certificate: set GEPER_PUBLIC_HOST in $ENV_FILE" >&2; exit 2;; esac
certbot() { sudo docker run --rm -p 80:80 -v "$state:/etc/letsencrypt" "$image" "$@"; }
install_files() {
  live="$state/live/$host"
  sudo install -m 644 -o "$(id -u)" -g "$(id -g)" "$live/fullchain.pem" "$secrets/staff_tls_cert.pem"
  sudo install -m 600 -o 101 -g 101 "$live/privkey.pem" "$secrets/staff_tls_key.pem"
  echo "tls-certificate: installed the certificate for $host in $secrets"
}
case "${1:-}" in
  issue)
    email="${2:?usage: tls-certificate.sh issue CONTACT_EMAIL}"
    sudo mkdir -p "$state"
    certbot certonly --standalone --non-interactive --agree-tos -m "$email" -d "$host"
    install_files ;;
  renew)
    "$REPO/deployment/aws/geper-compose.sh" stop staff-portal-proxy
    trap '"$REPO/deployment/aws/geper-compose.sh" start staff-portal-proxy' EXIT
    certbot renew --standalone --non-interactive
    install_files ;;
  *) echo "usage: tls-certificate.sh issue CONTACT_EMAIL | renew" >&2; exit 2 ;;
esac
