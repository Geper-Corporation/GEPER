# GEPER staff console

The hospital staff web app: no build step, no dependencies. Serve this folder at `/staff/` on the same host as the clinical API.
See `docs/STAFF_CONSOLE.md` for the nginx block, what is in scope and the switches.

* `index.html`, `staff.css`, `favicon.svg`: the page shell.
* `js/app.js`: router, data loading and form handling (the only module that touches the DOM).
* `js/api.js`, `js/access.js`, `js/report.js`, `js/util.js`, `js/ui.js`: API client, role gating, report-document reading and HTML helpers.
* `js/signin.js`, `js/clinic.js`, `js/lab.js`, `js/review.js`, `js/misc.js`: screens, as pure functions returning HTML.

Run the tests from the repository root:

```sh
node --test frontend/staff-console/tests/foundation.test.mjs frontend/staff-console/tests/views.test.mjs
```
