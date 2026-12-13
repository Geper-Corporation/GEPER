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

Copy only `index.html`, `favicon.svg`, `staff.css` and `js/` to the served folder. `tests/` and `package.json` are not needed there.

## What is in this release

Sign-in (password, authenticator code, hospital choice, first-time authenticator set-up, forced password change), the worklist,
patients (search, register with duplicate handling, MRN, corrected details, consent), orders, lab (receive, QC, QC corrections,
analysis requests), reports (interpretation, sign-off, signed files, release, corrected reports, history), corrected-report notices,
exceptions, knowledge search and your account. Soma opens at `/soma` in its own tab; it is not framed.

Not in this release, by the owner's choice: the Administrator screens and the audit log. They follow in a later change.

## Decisions built in

* **Sign-off watermark.** The sign-off screen shows a "pending review before real use" watermark until a named clinical reviewer
  has signed off the flow. Remove `SIGNOFF_WATERMARK` from `js/review.js` when that happens.
* **Patient summary switch.** `PATIENT_SUMMARY_SHOWN_TO_PATIENTS` in `js/review.js` is `false`, so the seal button reads "Seal the
  summary (kept on record)". Set it to `true` when the hospital decides patients see summaries.
* **Synthetic data banner.** Shown only beside analysis requests on the sample screen.
* **Approval binding.** Before Approve is offered, the console recomputes SHA-256 of the canonical document and claims and checks
  them against the server's hashes, then sends both hashes with the approval. A `review_changed` answer reloads the report and is
  never retried automatically.

## Tests

`node --test frontend/staff-console/tests/foundation.test.mjs frontend/staff-console/tests/views.test.mjs` (also run in CI, in the
deployment-files job).
