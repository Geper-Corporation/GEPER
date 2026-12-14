# GEPER Labs staff console

The hospital staff web app: no build step, no dependencies.

**Look.** Colours follow GEPER's website and Soma (`soma-chatbot/soma/web/static/css/tokens.css`): paper background, ink text and one
blue for what you can act on; green, amber and red carry state only. Signed in, the console has a dark sidebar with the sections in
three groups (Clinical work, Knowledge, Hospital); signed out, the sign-in card sits on Soma's graph paper. A GEPER Labs support request
reads as a conversation: GEPER Labs support on the left, the hospital on the right, status changes as lines between messages, and the
reply box at the foot of the thread. No web fonts are loaded (the CSP allows none). Serve this folder at `/staff/` on the same host as the clinical API.
See `docs/STAFF_CONSOLE.md` for the nginx block, what is in scope and the switches.

* `index.html`, `staff.css`, `favicon.png`, `logo.png`, `logo-mark.png`: the page shell and the GEPER Labs logo.
* `js/app.js`: router, data loading and form handling (the only module that touches the DOM).
* `js/api.js`, `js/access.js`, `js/report.js`, `js/util.js`, `js/ui.js`: API client, role gating, report-document reading and HTML helpers.
* `js/signin.js`, `js/clinic.js`, `js/lab.js`, `js/review.js`, `js/misc.js`: screens, as pure functions returning HTML.

Run the tests from the repository root:

```sh
node --test frontend/staff-console/tests/*.test.mjs
```
