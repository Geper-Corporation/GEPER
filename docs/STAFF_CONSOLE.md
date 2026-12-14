# Staff console: serving and scope

The hospital staff console lives in `frontend/staff-console/`. It is plain HTML, CSS and JavaScript modules with no build step and
no dependencies. It talks only to the clinical API on the same host.

## Why it must be same-origin

The staff session is an httponly `__Host-` cookie with `SameSite=Strict`, and the API's origin guard refuses state-changing requests
from any other origin (`forbidden_origin`). So the console must be served by the same proxy, on the same host and scheme, as the API.
Serve it at `/staff/`. That path does not clash with any API route (`/admin/staff` is a different path), with Soma (`/soma`, `/api/`,
`/static/`) or with `/ext/`.

## nginx

Add this inside the existing `server` block from `DEPLOYMENT_SECURITY_HEADERS.md`, above `location /`. An `add_header` inside a
`location` replaces the server-level headers, so they are repeated here.

```nginx
location = /staff { return 301 /staff/; }
location /staff/ {
    alias /srv/geper/frontend/staff-console/;
    index index.html;
    try_files $uri $uri/ =404;
    add_header Cache-Control            "no-store"                                 always;
    add_header X-Content-Type-Options   "nosniff"                                  always;
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains"     always;
    add_header X-Frame-Options          "DENY"                                     always;
    add_header Referrer-Policy          "no-referrer"                              always;
    add_header X-Robots-Tag             "noindex, nofollow"                        always;
    add_header Content-Security-Policy  "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'" always;
}
```

Copy only `index.html`, `favicon.png`, `logo.png`, `logo-mark.png`, `staff.css` and `js/` to the served folder. `tests/` and `package.json` are not needed there.

## What is in this release

Sign-in (password, authenticator code, hospital choice, first-time authenticator set-up, forced password change), the worklist,
patients (search, register with duplicate handling, MRN, corrected details, consent), orders, lab (receive, QC, QC corrections,
analysis requests), reports (interpretation, sign-off, signed files, release, corrected reports, history), corrected-report notices,
exceptions, knowledge search and your account. Soma opens at `/soma` in its own tab; it is not framed.

Also in this release:

* **Administration** (`#/admin`): staff directory, user detail (identity, roles with an authenticator code for Approver and
  Administrator, disable, unlock, set-up code, two-administrator recovery, password reset invitation), invitations (token shown
  once), patient portal logins, tests catalogue, organisation and system status (read only), activity, and the hospital network
  ranges.
* **GEPER support** (`#/support`): contact (support@geper.in), raise a ticket with an optional screenshot or log, the ticket thread,
  reply, close and reopen.
* **Audit and compliance** (`#/audit`): audit log, legal holds, data principal requests, breach incidents and their reports
  (buttons say "Record that ..." because the console records events and files nothing), final report reconciliation.
* **Retractions** (`#/retractions`) and **procedure documents** (`#/documents`: list, approve, retire). Uploading a document from the
  console does not work yet: the API needs an embedding for every chunk, which only GEPER's ingest tool makes today.
* **Hospital monitors only.** Below 1024 pixels wide the console hides itself and asks for a hospital workstation. Before sign-in it
  asks `GET /auth/staff-network` and, outside the hospital's allowed networks, says so instead of showing the form.

The interpretation review, sign-off and approval parts are left as they were for the owner to rework.

The GEPER support console for GEPER's own staff is a separate app in `frontend/support-console/` (see its README).

## Decisions built in

* **Sign-off watermark.** The sign-off screen shows a "pending review before real use" watermark until a named clinical reviewer
  has signed off the flow. Remove `SIGNOFF_WATERMARK` from `js/review.js` when that happens.
* **Patient summary switch.** `PATIENT_SUMMARY_SHOWN_TO_PATIENTS` in `js/review.js` is `false`, so the seal button reads "Seal the
  summary (kept on record)". Set it to `true` when the hospital decides patients see summaries.
* **Synthetic data banner.** Shown only beside analysis requests on the sample screen.
* **Approval binding.** Before Approve is offered, the console recomputes SHA-256 of the canonical document and claims and checks
  them against the server's hashes, then sends both hashes with the approval. A `review_changed` answer reloads the report and is
  never retried automatically.

## Hospital network only

The clinical API refuses staff sign-in, and every authenticated staff route (`/auth/me` and `/auth/me/roles` included), to any
caller whose address is outside the hospital's network. The API's refusal is the real control. The patient portal, the platform
plane and the probes (`/healthz`, `/readyz`) are not affected.

**Where the allow-list lives.** Each organisation has its own list of CIDR ranges (table `staff_network_ranges`, migration 0049,
row-level security like every tenant table). The Administrator keeps it:

| Route | What it does |
|---|---|
| `GET /admin/network-ranges` | the active ranges, `setup_networks_in_use`, and `your_address_allowed` |
| `POST /admin/network-ranges` `{"cidr", "label", "totp_code"}` | adds a range (201) |
| `POST /admin/network-ranges/{range_id}/remove` `{"totp_code"}` | removes a range (kept on record as removed) |

Adding and removing need a fresh authenticator code (step-up, purpose `network_range_change`) and are audited
(`staff_network_range_added`, `staff_network_range_removed`). An invalid range, `*` or any `/0` is refused. Host bits are
cleared, so `10.20.1.7/16` is stored as `10.20.0.0/16`. Any change that would leave the Administrator's own current address
outside the list is refused (`network_range_lockout`), so the first range must contain the address you are working from.

The caller's address is resolved exactly as for the login throttle and the audit log: `X-Forwarded-For` is believed only from a
peer in `CLINICAL_TRUSTED_PROXIES` (`docs/DEPLOYMENT_SECURITY_HEADERS.md`). Behind a reverse proxy, set that, or every caller looks
like the proxy.

**Setup step (fresh install).** An organisation whose list is empty allows nobody, until an Administrator has added a range.
To get the first Administrator in:

1. Set `CLINICAL_STAFF_SETUP_NETWORKS` (in `.env.clinical`, passed through by `docker-compose.clinical.yml`) to the installer's
   network, for example `10.20.30.0/24`. It is validated like `CLINICAL_TRUSTED_PROXIES`: a malformed entry, `*` or any `/0`
   refuses to start the service and fails `/readyz` as `staff_setup_networks_invalid`.
2. Apply migration 0049, start the service, and activate and sign in as the first Administrator from that network.
3. Add the hospital's ranges with `POST /admin/network-ranges`.
4. Clear `CLINICAL_STAFF_SETUP_NETWORKS` and restart. The setup networks apply only to an organisation whose own list is still
   empty, so once a range exists they no longer apply to it.

For local development, `CLINICAL_STAFF_SETUP_NETWORKS=127.0.0.1/32` lets a fresh database sign in from the same machine. There is
no switch that turns the gate off.

**Sign-in.** Before any credential is checked, an address that is in no organisation's list (and not in the setup networks) is
refused, so a password is never tried from outside. After the password and authenticator code are accepted, the user's own
organisation's list is checked before the session is created; a refusal there is recorded as a failed sign-in. The same checks
apply to first-time authenticator set-up and invitation activation, and nothing is written when they refuse. `GET
/auth/staff-network` answers `{"allowed": true|false}` without a session, so the console can explain the refusal before showing a
sign-in form.

**Error codes.** All refusals are `403` with a coded body:

| `code` | Meaning |
|---|---|
| `outside_hospital_network` | "This is only available on the hospital network." |
| `hospital_network_not_configured` | No ranges exist and no setup networks are set: an administrator must finish network setup. |
| `invalid_network_range` (400) | The CIDR is not a valid network, or is `/0`. |
| `invalid_network_label` (400) | The label is empty or longer than 200 characters. |
| `network_range_exists` (409) | That range is already on the list. |
| `network_range_lockout` (409) | The change would lock out the Administrator's current address. |

**Optional: also restrict at nginx (defence in depth).** This does not replace the API's check, and it must be kept in step with
the list by hand. Inside the `server` block, for the API's staff routes and the console:

```nginx
# Defence in depth only: the clinical API's own check is the real control.
location /staff/ {
    allow 10.20.0.0/16;     # the hospital's networks, the same ranges as in the console
    allow 192.168.50.0/24;
    deny  all;
    # ... the alias, try_files and add_header lines from "nginx" above
}
```

Do not put a blanket `deny` in front of the API itself: the patient portal and the probes are served by the same API and must
stay reachable.

## GEPER support

A hospital Administrator can contact GEPER support and raise a ticket when something is wrong. Only an Administrator can do this;
any other role gets 403 and the refusal is audited. The routes are staff routes, so the hospital-network rule above applies to them.

**Contact.** The address comes from `CLINICAL_SUPPORT_EMAIL`, default `support@geper.in`. There is no telephone number. If the value
is not one plain email address, the API refuses to start and /readyz answers 503 `support_email_invalid`.

**Patient data.** Every ticket screen must show: "Do not include patient names, MRNs, dates of birth or report contents." The API
returns this text as `patient_data_warning`. It does not check the text for patient data, because the repository's MRN format is
too permissive to tell an MRN from ordinary words.

| Method and path | Body | Answer |
|---|---|---|
| `GET /admin/support/contact` | | `200 {email, categories, priorities, max_attachment_bytes, attachment_types, patient_data_warning}` |
| `GET /admin/support/tickets?status=&limit=&offset=` | | `200 {tickets: [summary]}`, newest change first, own organisation only (`limit` 1 to 200, default 50) |
| `POST /admin/support/tickets` | `{subject, category, priority, description, attachment?}` | `201` the ticket |
| `GET /admin/support/tickets/{ticket_id}` | | `200` the ticket and its whole thread |
| `GET /admin/support/tickets/{ticket_id}/attachment` | | `200` the file, as a download (`404` if there is none) |
| `POST /admin/support/tickets/{ticket_id}/replies` | `{body}` | `200` the ticket |
| `POST /admin/support/tickets/{ticket_id}/close` | | `200` the ticket |
| `POST /admin/support/tickets/{ticket_id}/reopen` | | `200` the ticket |

* `subject`: 1 to 200 characters. `description` and a reply `body`: 1 to 10,000 characters.
* `category`: `sign_in_or_access`, `reports`, `lab_or_samples`, `analysis`, `integration`, `performance` or `other`.
* `priority`: `low`, `normal`, `high` or `urgent`.
* `attachment` (optional, one per ticket): `{file_name, content_type, content_base64}`. `content_type` must be `image/png`,
  `image/jpeg` or `text/plain`, at most 2 MB, and the bytes must match the type: a PNG or JPEG signature, or UTF-8 text with no NUL
  byte.
* Statuses: `open`, `in_progress`, `waiting_on_hospital`, `resolved`, `closed`. The hospital can reply while a ticket is open, in
  progress or waiting on the hospital. A reply while it is waiting on the hospital moves it back to GEPER (`in_progress` if someone
  is assigned, otherwise `open`). The hospital can close any ticket that is not closed. It can reopen a resolved or closed ticket
  within 14 days of that status change, and the ticket goes back to `open`.
* The ticket answer has `ticket_id`, `reference` (`GS-` and eight characters, for quoting), the fields above, `status`,
  `created_by`, `created_by_name`, the times, `assigned_to`, `attachment` (name, type, size, time), `messages` (replies and status
  changes, oldest first), `can_reply`, `can_close`, `can_reopen`, `reopen_until` and `patient_data_warning`.
* A GEPER author is shown as "GEPER support (name)", with the operator's display name. The operator's id never reaches the hospital.
* Refusals: `400 {detail, code}` for invalid input (`invalid_support_subject`, `invalid_support_category`,
  `invalid_support_priority`, `invalid_support_description`, `invalid_support_reply`, `invalid_support_status`,
  `invalid_attachment`, `attachment_too_large`, `attachment_type_refused`); `409 {detail, code}` for the wrong state
  (`support_ticket_not_open`, `support_ticket_already_closed`, `support_ticket_not_reopenable`, `support_reopen_window_passed`);
  `404 {"detail": "Not found."}` for a ticket of another organisation or one that does not exist; `403` for a role other than
  Administrator; `422` for an unknown field.
* Audit: `support_contact_read`, `support_tickets_list`, `support_ticket_created` (category, priority, whether there is a file),
  `support_ticket_read`, `support_attachment_read` (type and size), `support_ticket_replied`, `support_ticket_closed`,
  `support_ticket_reopened`. No subject, description, reply or file name is written to the audit log.

GEPER's operators work the tickets in the platform console; see `docs/onboarding/PLATFORM_OPERATOR_GUIDE.md`, section 13.

## Tests

`node --test frontend/staff-console/tests/*.test.mjs` and `node --test frontend/support-console/tests/support.test.mjs` (both run
in CI, in the deployment-files job).
