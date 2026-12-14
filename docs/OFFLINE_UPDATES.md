# Signed offline updates

A hospital whose GEPER host cannot reach the internet still needs new ClinVar and dbSNP data every month (GEPER refuses
analyses whose data is more than 45 days old), new models from time to time, and security fixes for the containers.
`shared/update_package.py` delivers all of that as one signed package that the hospital's IT installs by hand.

| | Status |
|---|---|
| Build, sign, pack a package (Geper side) | ready; tested in CI with rehearsal keys |
| Verify, stage, install, roll back, status (hospital side) | ready; tested in CI with a stand-in for Docker |
| Download from one approved address (semi-offline sites) | ready; tested with a stand-in download |
| The production signing key | **not made**: it has to be created in a hardware key or a cloud key service (below) |
| The admin version page (`GET /admin/system/update-status`) | ready: Administrator only, read-only, audited; a staff screen that shows it is not in this repository (below) |
| The hospital staff portal inside every full package, checked against GEPER's pin | ready; tested in CI ([STAFF_PORTAL_DEPLOYMENT.md](STAFF_PORTAL_DEPLOYMENT.md)) |
| Run on a real hospital host with real images | not yet: the activation and health-check commands below are examples |

## What a package holds

A folder (or one `.tar` of it) with three entries:

* `geper-update.json`: the manifest. It lists every file with its SHA-256 and size, the version, a release number that
  only ever goes up, the kind (`full` or `security`), whether it is urgent, release notes, and for a full package the date
  of the oldest dated data source in the bundle.
* `geper-update.sig`: an Ed25519 signature over the manifest, naming the key that made it.
* `payload/`: `bundle/` (from `geper/build_offline_bundle.py`), `models/` (the model cache seed), `images/*.tar` (from
  `docker save`), `staff-portal/` (the hospital staff portal release GEPER pins in `deployment/staff-portal/PORTAL_RELEASE`)
  and, if needed, `compose/`.

A **full** package (monthly) carries the bundle, the models, the images and the staff portal. The manifest names the portal's
version and file checksum (`staff_portal`), so the signature covers which portal goes with which backend, and the build refuses
a portal that is not exactly the pinned release. A **security** package carries only images
(and Compose files, and a staff portal if the fix is in the portal), names the full release it applies to, and reuses that
release's data, models and (unless it carries its own) staff portal, so a fix does not
wait for the next month.

The hospital host refuses the whole package if the signature does not verify, the key is unknown or revoked, any file is
missing, changed, extra or a link, or a tar entry would land outside the package.

## The signing key (read this first)

Anyone holding the signing key can make an update that every hospital will install. So:

* **Create it inside a hardware key or a cloud key service that can make Ed25519 signatures**, so the private key never
  exists as a file. `sign --signer-cmd "..."` passes the bytes to sign on stdin to a command you provide and expects the
  64-byte raw signature on stdout; that command is the bridge to the device or service.
* **Never put it in this repository or on a laptop.** `--key-file` and `keygen` exist only for tests and rehearsals; they
  refuse a key inside a git work tree or a key file others can read. Nothing in this repository makes or stores a
  production key.
* **Keep a second key offline** (for example a hardware key in a safe) and list both public keys at each hospital, so losing
  one key does not strand every site.
* **Give a new public key to a hospital out of band**: their IT adds it to `trusted_update_keys.json` and checks its
  fingerprint with you by phone. A package never changes which keys a hospital trusts.
* **If a key is lost or stolen**, tell every site to set it to `"status": "revoked"` with `"compromised": true`. A compromised
  key's packages are all refused, because a thief can back-date the time inside a package. A plain revocation with
  `revoked_at` refuses only packages made after that time.

## At Geper: making a release

```bash
# payload/bundle  -> geper/build_offline_bundle.py (see geper/OFFLINE_MODE.md)
# payload/models  -> the model cache seed (scripts/build_model_cache_seed.py, added with PR 116)
# payload/images  -> docker save geper:bridge-ready -o payload/images/geper-bridge-ready.tar
# payload/staff-portal -> python3 -I shared/staff_portal_release.py fetch --out payload/staff-portal   (the pinned release)
# build checks payload/staff-portal against deployment/staff-portal/PORTAL_RELEASE (--staff-portal-pin to name another pin)
python3 -I shared/update_package.py build --payload payload --out geper-2027.01 \
    --version 2027.01 --release-number 7 --kind full --notes "January data"
python3 -I shared/update_package.py sign geper-2027.01 --key-id geper-release-1 --signer-cmd "/path/to/your-signer"
python3 -I shared/update_package.py pack geper-2027.01 --out geper-2027.01.tar
```

A security fix between months:

```bash
python3 -I shared/update_package.py build --payload security-payload --out geper-2027.01-sec1 \
    --version 2027.01-sec1 --release-number 8 --kind security --base-version 2027.01 --urgent --notes "OpenSSL fix"
```

Before shipping a package with a new model, validate the model on known samples, because a new model can change what a
report says.

## At the hospital: one-time setup

The host needs Python 3.10 or newer and the OS package `python3-cryptography`. Copy `shared/update_package.py` there; it
imports nothing else from this repository.

```bash
sudo mkdir -p /opt/geper-updates
sudo cp trusted_update_keys.json /opt/geper-updates/   # public keys only, given by Geper
sudo chmod 644 /opt/geper-updates/trusted_update_keys.json
export GEPER_UPDATE_ROOT=/opt/geper-updates
```

Three commands, set once in the environment of whoever runs updates (examples, to be adapted to the site):

* `GEPER_UPDATE_IDLE_CHECK`: exits 0 only when no analysis is running, for example a check that the processing worker has
  no job in progress. Install and rollback refuse to run while it fails. Without it they refuse unless IT passes
  `--skip-idle-check` after checking by hand.
* `GEPER_UPDATE_ACTIVATE`: starts the release in `$GEPER_RELEASE_DIR`. For the staff portal, start the clinical stack with
  `GEPER_STAFF_PORTAL_DIR=$GEPER_RELEASE_DIR/payload/staff-portal` and the one-site overlay (`docs/STAFF_PORTAL_DEPLOYMENT.md`).
  For the processing stack, for example
  `env GEPER_OFFLINE_BUNDLE_HOST_DIR=$GEPER_RELEASE_DIR/payload/bundle docker compose -f docker-compose.processing.yml -f docker-compose.processing.offline.yml up -d`
  (the offline overlay comes with PR 116).
* `GEPER_UPDATE_HEALTH_CHECK`: exits 0 when GEPER answers normally after the switch.

## At the hospital: each update

```bash
python3 -I update_package.py stage /media/drive/geper-2027.01.tar   # verifies; installs nothing
python3 -I update_package.py status                                  # what is installed, what is waiting, data age
python3 -I update_package.py install 2027.01 --confirm               # at a quiet time
python3 -I update_package.py rollback --confirm                      # if needed: back to the release before
```

`install` checks the package again, refuses anything not newer than the highest release ever installed on this host (so an
old signed package cannot be replayed after a rollback), waits for the idle check, loads the images, switches `current` to
the new release in one step, then activates and health-checks it. If either fails it switches back and starts the old
release again. The release before is kept on disk for `rollback`, which goes back one step.

A site that allows one outgoing address can set `GEPER_UPDATE_SOURCE_URL` (https only; `GEPER_UPDATE_SOURCE_CA_BUNDLE`
for a hospital CA) and run `fetch geper-2027.01.tar`. It downloads from that address only, refuses redirects, verifies and
stages the package, and still installs nothing.

## Status

`status` prints the installed version, when it was installed, the data's release date and age against the 45-day limit
(`GEPER_OFFLINE_MAX_AGE_DAYS`), whether it is getting old (within 14 days of the limit) or too old, any package waiting to
install, whether one of them is urgent, and whether a rollback is available. `status --json` gives the same as JSON, and
each run writes it to `$GEPER_UPDATE_ROOT/status.json` for a monitoring tool and the admin version page to read.

### The admin version page

`GET /admin/system/update-status` in the clinical service shows an Administrator the last `status.json`: the installed
version and when, whether a rollback is available, the data's age and state, what is waiting to install, whether any of
it is urgent, and `checked_at` (when `status` last ran, so an old check is visible). It is read-only: installing and rolling
back stay the update tool's, run by IT on the host. Every read is audited (`system_update_status_read`), and staff who are
not Administrators are refused. `GET /auth/me/roles` lists the capability `system.update_status.read` for those who may see it.

To turn it on, mount the update folder into the clinical container **read-only** and set `GEPER_UPDATE_STATUS_FILE` to the
path of `status.json` inside it (for example `/srv/geper-updates/status.json`). Without the variable the page answers
`state: not_configured` (a cloud deployment); with it and no file yet, `not_checked_yet`; a damaged or oversized file is
`unreadable` and shows none of its content. Run `status` from the same timer as the routine below so the page stays fresh.

The route is the backend of the page. No staff web frontend is in this repository; the screen that calls it belongs to
the staff UI.

## What this does not do

* It does not update the host's operating system, Docker or Python. That stays the hospital IT team's job.
* It does not install anything by itself, and it does not notify anyone. A monitoring tool can read `status.json`.
* Whoever can write `trusted_update_keys.json` on the host decides what is trusted, so keep it writable by root only.
