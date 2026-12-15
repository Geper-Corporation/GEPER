#!/usr/bin/env bash
# Smoke test of the one-site proxy (docker-compose.clinical.staff-portal.yml, docs/STAFF_PORTAL_DEPLOYMENT.md), run by CI's
# deployment-files job against the REAL proxy image and templates, the REAL verify step, and a stand-in for the clinical API
# that echoes what it was sent. It needs Docker and curl, and no secret: the certificate is a throw-away self-signed one.
#
#   PYTHON_IMAGE=geper-clinical:ci bash scripts/compose_validation/staff_portal_proxy_smoke.sh
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHON_IMAGE="${PYTHON_IMAGE:-geper-clinical:ci}"
PROXY_IMAGE="$(grep -oE 'nginxinc/nginx-unprivileged:[^}]+' "$REPO/docker-compose.clinical.staff-portal.yml" | head -1)"
WORK="$(mktemp -d)"
NET="staff-portal-smoke-$$"
cleanup() {
  docker rm -f "$NET-api" "$NET-proxy" "$NET-soma" "$NET-proxy-soma" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT
fail() { echo "::error::staff portal proxy smoke: $*"; docker logs "$NET-proxy" 2>&1 | tail -20 || true; exit 1; }

# 1. A built portal release, as the portal repository's release workflow makes it, and a pin that names it.
mkdir -p "$WORK/build/assets"
echo '<!doctype html><title>Staff</title><script src="/staff/assets/app.js"></script>' > "$WORK/build/index.html"
echo 'console.log("staff")' > "$WORK/build/assets/app.js"
DIGEST="$(python3 -I "$REPO/shared/staff_portal_release.py" digest "$WORK/build")"
printf '{"format":"geper-staff-portal/v1","version":"v0.0.1","tree_sha256":"%s"}\n' "$DIGEST" > "$WORK/build/portal-release.json"
tar -czf "$WORK/geper-hospital-portal-v0.0.1.tar.gz" -C "$WORK/build" .
printf 'repository = Geper-Corporation/geper-hospital-portal\nrelease = v0.0.1 sha256:%s\n' "$DIGEST" > "$WORK/PORTAL_RELEASE"
python3 -I "$REPO/shared/staff_portal_release.py" --pin "$WORK/PORTAL_RELEASE" fetch --out "$WORK/site" --from-file "$WORK/geper-hospital-portal-v0.0.1.tar.gz"
chmod 755 "$WORK"

# 2. The verify step exactly as the overlay runs it: unprivileged, read-only, no network. It must pass, then refuse a change.
verify() {
  docker run --rm --network none --read-only --cap-drop ALL -u 10001:10001 --entrypoint python \
    -v "$REPO/shared/staff_portal_release.py:/opt/staff-portal/staff_portal_release.py:ro" \
    -v "$WORK/PORTAL_RELEASE:/opt/staff-portal/PORTAL_RELEASE:ro" -v "$WORK/site:/srv/www/staff:ro" \
    "$PYTHON_IMAGE" -I /opt/staff-portal/staff_portal_release.py --pin /opt/staff-portal/PORTAL_RELEASE verify /srv/www/staff
}
verify || fail "the verify step refused the pinned release"
cp "$WORK/site/assets/app.js" "$WORK/app.js.orig"
echo 'console.log("changed")' > "$WORK/site/assets/app.js"
if verify 2>/dev/null; then fail "the verify step accepted a changed portal"; fi
cp "$WORK/app.js.orig" "$WORK/site/assets/app.js"

# 3. The proxy, hardened as in the overlay, in front of a stand-in API on a fixed-subnet network.
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$WORK/key.pem" -out "$WORK/cert.pem" -days 1 -subj "/CN=geper.test" 2>/dev/null
chmod 644 "$WORK/key.pem" "$WORK/cert.pem"
cat > "$WORK/api.py" <<'PY'
import http.server, json
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"path": self.path, "xff": self.headers.get("X-Forwarded-For"), "proto": self.headers.get("X-Forwarded-Proto")}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(body)
    def log_message(self, *args):
        pass
http.server.HTTPServer(("0.0.0.0", 8000), H).serve_forever()
PY
docker network create --subnet 172.30.81.0/24 "$NET" >/dev/null
docker run -d --name "$NET-api" --network "$NET" --network-alias clinical-api --entrypoint python \
  -v "$WORK/api.py:/opt/api.py:ro" "$PYTHON_IMAGE" /opt/api.py >/dev/null
docker run -d --name "$NET-proxy" --network "$NET" --ip 172.30.81.10 --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --tmpfs /etc/nginx/conf.d:uid=101,gid=101,mode=0755 --tmpfs /var/cache/nginx:uid=101,gid=101,mode=0755 --tmpfs /tmp:uid=101,gid=101,mode=0755 \
  -e NGINX_ENVSUBST_FILTER='^GEPER_' -e NGINX_ENVSUBST_OUTPUT_DIR=/etc/nginx/conf.d -e GEPER_PUBLIC_HOST=geper.test \
  -e "GEPER_STAFF_PORTAL_CSP=default-src 'self'; script-src 'self'" \
  -v "$REPO/deployment/staff-portal/templates:/etc/nginx/templates:ro" -v "$WORK/site:/srv/www/staff:ro" \
  -v "$WORK/cert.pem:/run/secrets/staff_tls_cert:ro" -v "$WORK/key.pem:/run/secrets/staff_tls_key:ro" \
  -p 127.0.0.1:18443:8443 -p 127.0.0.1:18080:8080 "$PROXY_IMAGE" >/dev/null

get() { curl -sk --noproxy '*' --max-time 5 --resolve "${HOSTNAME_UNDER_TEST:-geper.test}:18443:127.0.0.1" "$@"; }
for _ in $(seq 1 30); do get -o /dev/null "https://geper.test:18443/staff/" && break; sleep 1; done

code() { get -o /dev/null -w '%{http_code}' "$@" || true; }
[ "$(code https://geper.test:18443/staff/)" = 200 ] || fail "/staff/ is not served"
get https://geper.test:18443/staff/ | grep -q '<title>Staff</title>' || fail "/staff/ is not the portal's index.html"
[ "$(code https://geper.test:18443/staff/reports/42)" = 200 ] || fail "a deep link under /staff/ does not fall back to index.html"
[ "$(code https://geper.test:18443/staff/assets/app.js)" = 200 ] || fail "a portal asset is not served"
[ "$(code https://geper.test:18443/staff/portal-release.json)" = 404 ] || fail "portal-release.json is served"
[ "$(get -o /dev/null -w '%header{location}' https://geper.test:18443/staff)" = /staff/ ] || fail "/staff does not redirect to /staff/ (relative)"
get -D - -o /dev/null https://geper.test:18443/staff/ | grep -qi '^content-security-policy: default-src' || fail "the portal has no CSP"
get -D - -o /dev/null https://geper.test:18443/auth/me | grep -qi '^strict-transport-security:' || fail "the API has no HSTS"
API="$(get -H 'X-Forwarded-For: 203.0.113.9' https://geper.test:18443/auth/me)"
python3 - "$API" <<'PY' || fail "the API was not proxied with an overwritten X-Forwarded-For"
import json, sys
seen = json.loads(sys.argv[1])
assert seen["path"] == "/auth/me", seen
assert seen["xff"] and "203.0.113.9" not in seen["xff"], seen  # the forged hop is dropped, never appended
assert seen["proto"] == "https", seen
PY
HTTP="$(curl -s --noproxy '*' --max-time 5 --resolve geper.test:18080:127.0.0.1 -o /dev/null -w '%{http_code} %header{location}' http://geper.test:18080/staff/ || true)"
[ "$HTTP" = "301 https://geper.test/staff/" ] || fail "plain http is not redirected to https ($HTTP)"
OTHER="$(curl -sk --noproxy '*' --max-time 5 --resolve other.test:18443:127.0.0.1 -o /dev/null -w '%{http_code}' https://other.test:18443/staff/ || true)"
[ "$OTHER" = 000 ] || fail "a request for another host name was answered ($OTHER)"

# 4. The same proxy with Soma's routes mounted (docker-compose.aws.soma.yml): /soma, /api/, /static/ and /ext/ go to soma-web:8765, every
#    other path still to the API, and the proxy starts even when no Soma container exists (the upstream is resolved per request).
sed 's/8000/8765/' "$WORK/api.py" > "$WORK/soma.py"
docker run -d --name "$NET-proxy-soma" --network "$NET" --ip 172.30.81.11 --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --tmpfs /etc/nginx/conf.d:uid=101,gid=101,mode=0755 --tmpfs /var/cache/nginx:uid=101,gid=101,mode=0755 --tmpfs /tmp:uid=101,gid=101,mode=0755 \
  -e NGINX_ENVSUBST_FILTER='^GEPER_' -e NGINX_ENVSUBST_OUTPUT_DIR=/etc/nginx/conf.d -e GEPER_PUBLIC_HOST=geper.test \
  -e "GEPER_STAFF_PORTAL_CSP=default-src 'self'; script-src 'self'" \
  -v "$REPO/deployment/staff-portal/templates:/etc/nginx/templates:ro" -v "$WORK/site:/srv/www/staff:ro" \
  -v "$REPO/deployment/aws/nginx-soma:/etc/nginx/extra:ro" \
  -v "$WORK/cert.pem:/run/secrets/staff_tls_cert:ro" -v "$WORK/key.pem:/run/secrets/staff_tls_key:ro" \
  -p 127.0.0.1:19443:8443 "$PROXY_IMAGE" >/dev/null
sget() { curl -sk --noproxy '*' --max-time 5 --resolve "geper.test:19443:127.0.0.1" "$@"; }
for _ in $(seq 1 30); do sget -o /dev/null "https://geper.test:19443/staff/" && break; sleep 1; done
scode() { sget -o /dev/null -w '%{http_code}' "$@" || true; }
[ "$(scode https://geper.test:19443/staff/)" = 200 ] || fail "with the Soma routes, /staff/ is not served"
[ "$(scode https://geper.test:19443/soma)" = 502 ] || fail "with no Soma container, /soma does not answer 502"
docker run -d --name "$NET-soma" --network "$NET" --network-alias soma-web --entrypoint python \
  -v "$WORK/soma.py:/opt/soma.py:ro" "$PYTHON_IMAGE" /opt/soma.py >/dev/null
for _ in $(seq 1 30); do [ "$(scode https://geper.test:19443/soma)" = 200 ] && break; sleep 1; done
for path in /soma /api/chat /static/app.js /ext/lims/x.js; do
  SEEN="$(sget -H 'X-Forwarded-For: 203.0.113.9' "https://geper.test:19443$path")"
  python3 - "$SEEN" "$path" <<'PY' || fail "Soma's path $path was not proxied to soma-web with an overwritten X-Forwarded-For"
import json, sys
seen, path = json.loads(sys.argv[1]), sys.argv[2]
assert seen["path"] == path, seen
assert seen["xff"] and "203.0.113.9" not in seen["xff"], seen
assert seen["proto"] == "https", seen
PY
done
sget -D - -o /dev/null https://geper.test:19443/soma | grep -qi '^strict-transport-security:' || fail "Soma's responses have no HSTS"
# The API's own paths still reach the API, not Soma: the stand-in API and stand-in Soma answer the same shape, so tell them apart by
# stopping Soma: /auth/me must still answer 200 from the API.
docker rm -f "$NET-soma" >/dev/null
[ "$(scode https://geper.test:19443/auth/me)" = 200 ] || fail "with the Soma routes, /auth/me does not reach the API"
echo "staff portal proxy smoke: all checks passed (with and without Soma's routes)"
