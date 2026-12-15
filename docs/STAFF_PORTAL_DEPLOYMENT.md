# The staff portal and the API as one site

The hospital staff portal's code lives in its own repository, `Geper-Corporation/geper-hospital-portal`. GEPER keeps the backend.
They are still shipped as **one site**: GEPER names one portal release, and its proxy serves that release's static files at
`/staff/` on the same host name as the clinical API.

| | Status |
|---|---|
| The pin (`deployment/staff-portal/PORTAL_RELEASE`) and the tool that checks a release against it (`shared/staff_portal_release.py`) | ready; tested in CI |
| The proxy (`docker-compose.clinical.staff-portal.yml`, `deployment/staff-portal/templates/`) | ready; CI runs the real nginx image against a stand-in API |
| The portal inside signed offline update packages (`shared/update_package.py`) | ready; every full package carries it, tested in CI |
| GEPER's published API description (`docs/api/clinical-openapi.json`) | ready; CI fails when it is out of date |
| A portal release to pin | ready: v0.1.1 is pinned |
| The portal repository's release and contract-check workflows | in that repository (`.github/workflows/release.yml`, `ci.yml`) |

## Why one host

The staff session cookie (`clinical_session`) is host-only (no Domain attribute), `Secure` and `SameSite=Strict`. A browser
sends it only to the exact host that set it. The API also refuses any state-changing request whose `Origin` is not its own (ONB-64, `forbidden_origin`). A
portal on another host or port therefore cannot sign anyone in. Serving the portal at `https://<host>/staff/` and the API at
every other path of the same host makes both rules hold without any cross-origin setting.

## The pin

```
repository = Geper-Corporation/geper-hospital-portal
release = v0.3.0 sha256:<64 hex characters>
```

Moving GEPER to a new portal version is a change to the `release` line, reviewed and merged like any other change. The
portal's release notes print the exact line to paste.

The checksum is of the built **files**, not of the archive, so the same check holds wherever the portal is: in the downloaded
archive, inside a signed update package and in the folder nginx serves. For every file except `portal-release.json`, sorted
by its relative path, take `<sha256 of the file>  <relative path>\n`; the digest is the SHA-256 of all those lines.
`python3 -I shared/staff_portal_release.py digest DIR` prints it.

A release is refused whole if the pin is `unpinned` or malformed, the version or checksum differs, `portal-release.json` or
`index.html` is missing, the archive holds a link, a device file, an absolute path or `..`, or it is larger than 64 MB or
5,000 files.

## GEPER's servers (India cloud)

```bash
# 1. Download the pinned release from the portal's GitHub release, check it, and put it in place in one rename.
python3 -I shared/staff_portal_release.py fetch --out ./staff-portal-release --replace
#    (no internet on the deploy host: copy the release archive over and add --from-file geper-hospital-portal-v0.3.0.tar.gz;
#     a mirror: GEPER_STAFF_PORTAL_SOURCE_URL=https://mirror.example.in/portal, https only)
#    The portal repository is private: set GEPER_STAFF_PORTAL_TOKEN to a read-only token for it ("Contents: read" on that one
#    repository). The fetch then asks GitHub's API for the release file and never sends the token anywhere else.

# 2. The TLS certificate and key for the public host name (full chain; the key readable by uid 101, the proxy's user).
cp fullchain.pem secrets/staff_tls_cert.pem; cp privkey.pem secrets/staff_tls_key.pem

# 3. Start the stack with the overlay.
GEPER_PUBLIC_HOST=geper.example.in docker compose -f docker-compose.clinical.yml -f docker-compose.clinical.staff-portal.yml \
    --env-file .env.clinical up -d
```

`staff-portal-verify` runs first, unprivileged and with no network, and the proxy starts only if the folder it would serve is
exactly the pinned release. Redeploying after the pin changes is steps 1 and 3 again.

## A hospital on its own servers (offline)

The signed update package already holds the pinned portal at `payload/staff-portal/` (see `docs/OFFLINE_UPDATES.md`). The
activation command points the overlay at it, so the portal changes only together with the backend:

```bash
GEPER_UPDATE_ACTIVATE='env GEPER_STAFF_PORTAL_DIR=$GEPER_RELEASE_DIR/payload/staff-portal GEPER_PUBLIC_HOST=geper.hospital.local docker compose -f docker-compose.clinical.yml -f docker-compose.clinical.staff-portal.yml --env-file .env.clinical up -d'
```

A security package that does not carry a portal keeps the full release's portal; one that does (a fix in the portal) replaces
it. `update_package.py status` and the admin version page show `staff_portal_version`.

## What the proxy does

* Terminates TLS (TLS 1.2 and 1.3) and redirects plain http to https. Requests for any other host name get no answer.
* Serves `/staff/` from the pinned release, read-only. A deep link such as `/staff/reports/42` gets the portal's
  `index.html`, so the portal must route on `/staff/...` paths and load its assets from `/staff/` (a Vite build needs
  `base: "/staff/"`). `portal-release.json` and dotfiles are not served. Every portal response says `Cache-Control: no-cache`,
  so a new pinned release reaches every screen at once.
* Sets HSTS, `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and a Permissions-Policy on every response,
  and a Content-Security-Policy on the portal (`GEPER_STAFF_PORTAL_CSP`; by default scripts only from the portal's own files,
  inline styles allowed, everything else `'self'`). Tighten it once the redesigned portal is known not to need inline styles.
* Passes every other path to the clinical API unchanged, **overwriting** `X-Forwarded-For` and `X-Forwarded-Proto`. The proxy
  has a fixed address on the app network (`172.30.80.10` in `172.30.80.0/24`, set by `GEPER_STAFF_PORTAL_PROXY_ADDRESS` and
  `GEPER_APP_SUBNET`), and the overlay sets `FORWARDED_ALLOW_IPS` and `CLINICAL_TRUSTED_PROXIES` to that address only.
* Limits request bodies to 8 MB (the API's own limit is 4 MiB).
* Runs as an unprivileged user with a read-only filesystem, no capabilities and bounded resources.

The staff network gate (`docs/HOSPITAL_NETWORK.md`) stays the API's own check. Its optional nginx `allow`/`deny` lines go in
the `location /staff/` block of `deployment/staff-portal/templates/staff-portal.conf.template`.

Soma (`/soma`) and the GEPER support console are separate services. The proxy serves Soma's paths only when an overlay mounts
its routes into `/etc/nginx/extra/` (`docker-compose.aws.soma.yml`, docs/AWS_DEPLOYMENT.md); otherwise it serves neither. The support
console is never behind this proxy.

## The API contract

The clinical service never serves its OpenAPI document (`/openapi.json` is off, w132), so GEPER publishes it as a file:
`docs/api/clinical-openapi.json`, written by `python scripts/export_openapi.py`. CI's `api-description` job fails when the
file is not exactly what the code builds, so **a change to a route or a model is committed together with the regenerated
file**. (Two pull requests that both change routes: whichever merges second regenerates the file after rebasing.)

The portal repository's own CI reads that file from GEPER and fails when the portal calls a path or method GEPER does not
have, so a route renamed or removed in GEPER shows up as a red check in the portal, not as a broken screen at a hospital.

The repository is public, so the file adds no disclosure beyond the code itself; the running service still does not serve it.

## The portal repository's side

Two workflow files and two small scripts, in the portal repository (`.github/workflows/`, `scripts/build_release.py`, `scripts/check-api-contract.mjs`):

* **Release** (on a tag `vX.Y.Z`): installs, runs the portal's tests, builds the static files, writes `portal-release.json`
  with the version and the file checksum, packs `geper-hospital-portal-vX.Y.Z.tar.gz`, publishes it as a GitHub release, and
  prints the `release = ...` line for GEPER's pin.
* **API contract** (every push and pull request): reads `docs/api/clinical-openapi.json` from GEPER and checks every API path
  the portal's source calls.
