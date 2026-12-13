# GEPER support console

A small web app for GEPER's own support staff (platform operators) to work the support tickets that hospital administrators raise. No build step and no dependencies.

## Who uses it

GEPER platform operators only, not hospital staff. Operators sign in with their platform account (email, password and authenticator code). They see each ticket's subject, description, optional attachment and thread, and they can assign, reply and change status. GEPER staff never see patient records here: tickets are written by hospital administrators, who are told not to include patient data, and the reply form reminds operators never to ask for it.

## How it is served

Serve this folder at `/support/` on the platform host, the same origin as the platform API at `/platform/` (the `clinical-platform` service, profile `platform` in `docker-compose.clinical.yml`). Same origin matters twice: the `__Host-platform_session` cookie is sent only to that host, and the platform refuses state-changing requests whose `Origin` does not match.

An nginx block on the platform host looks like this:

```nginx
location /support/ {
    alias /srv/geper/frontend/support-console/;
    index index.html;
    add_header Content-Security-Policy "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'" always;
    add_header Referrer-Policy "no-referrer" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Robots-Tag "noindex, nofollow" always;
    add_header Cache-Control "no-store" always;
}
```

The CSP header repeats the meta tag in `index.html` and adds `frame-ancestors 'none'`, which a meta tag cannot set.

The console is not tied to the hospital network. It runs on the platform host, which hospitals do not reach, and it uses only the `/platform/` API, never a hospital's own API.

## Files

* `index.html`, `support.css`, `favicon.svg`: the page shell.
* `js/app.js`: router, data loading and form handling (the only module that touches the DOM).
* `js/api.js`: same-origin client for `/platform/`, and the plain sentences for each error code.
* `js/views.js`: the sign-in, ticket queue and ticket screens as pure functions, plus queue sorting and filtering.
* `js/util.js`, `js/ui.js`: escaping, labels and HTML helpers.

Screens are hash routes: `#/signin`, `#/` (the queue, with `status`, `org_id`, `assigned` and `offset` in the query) and `#/tickets/{ticket_id}`.

## Tests

From the repository root:

```sh
node --test frontend/support-console/tests/support.test.mjs
```
