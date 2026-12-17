# Security response headers: set at the hospital's reverse proxy

**Founder decision (AUTH-11).** The clinical service sets **none of the four headers below as a policy** and adds **no application
middleware** for them (a structural guard test forbids middleware on the clinical app). They are configured at the trusted hospital
reverse proxy that terminates TLS in front of the service. This document is the specification the proxy must meet.

**One exception, stated exactly (migration 0024, hospital onboarding; checked over HTTP against the Compose stack on 2026-11-29, check
`Z.5` / `Z.6` of `scripts/compose_validation/validate_onboarding_stack.py`).** The application itself sets `Cache-Control: no-store`, and
no other header, on responses that carry a one-time secret or a session decision. It is set **per route, in the handler or a router
dependency, never by middleware**:

| Service | Responses that carry `Cache-Control: no-store` from the application |
|---|---|
| tenant (`clinical.app:app`) | every response of `POST /auth/activate/inspect`, `/begin`, `/complete` and `POST /auth/password-reset/complete` (success and refusal); the success of `POST /admin/invitations`, `POST /admin/invitations/{id}/resend` and `POST /admin/users/{id}/password-reset-invitation` (the one-time `activation_token`); the `409 organisation_choice_required` of `POST /auth/login`; and, from earlier work, the final-report downloads and the retracted-report audit copy under `/review/reports/{id}/...`; and the malformed-request `422` of every router that uses `clinical.route_classes.NoEchoRoute` (the auth, token, onboarding and `/admin` routers: the body is not echoed and the answer is `no-store`); every answer, refusals included, of the patient portal (`PrivateRoute`, `/portal/*` and `/portal/me/genome/*`) and of the staff routers that return patient data (`StaffPrivateRoute`: `/clinic/*`, `/lab/*`, `/review/*`; QA-F10) |
| platform (`clinical.platform_app:app`) | every response of every `/platform/*` route, errors included (a router dependency plus handlers for the `401`/`404`/`422` that FastAPI builds itself). `/healthz` and `/readyz` carry none |

This is **not** a substitute for the proxy: every other tenant response (the audit trail, administration, order exceptions) carries no
cache header from the application, and none of `X-Content-Type-Options`, `Strict-Transport-Security` or `X-Frame-Options` is set by it anywhere.
The proxy must still add all four to **every** response. Where the proxy adds `Cache-Control: no-store` to a response that already
has it, the client sees the value twice; use `proxy_hide_header Cache-Control;` (nginx) before `add_header` to keep one.

| Header | Value | Why |
|---|---|---|
| `Cache-Control` | `no-store` | Clinical responses (reports, patient data, audit rows) must never be kept by a browser or an intermediary cache. |
| `X-Content-Type-Options` | `nosniff` | The browser must not guess a different content type for a JSON or PDF response. |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` | Only HTTPS, for a year, once the deployment is confirmed HTTPS-only. |
| `X-Frame-Options` | `DENY` | The service must never be embedded in a frame. (Where the proxy supports it, also send `Content-Security-Policy: frame-ancestors 'none'`.) |

Apply them to **every** response, including error responses (`always` in nginx).

## nginx example

```nginx
server {
    listen 443 ssl;
    # ... certificates ...
    add_header Cache-Control            "no-store"                                  always;
    add_header X-Content-Type-Options   "nosniff"                                   always;
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains"      always;
    add_header X-Frame-Options          "DENY"                                      always;

    location / {
        proxy_pass         http://clinical-service:8000;
        proxy_set_header   X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

## Client address and the login throttle (AUTH-02, VF-07)

Behind a proxy every request appears to come from the proxy, so the login throttle is one global bucket unless the service is
told which proxies it may believe. There are **two independent trust lists in this stack, and both must name the proxy and only the proxy**:

| Setting | Read by | What it does |
|---|---|---|
| `CLINICAL_TRUSTED_PROXIES` | the application (`clinical/auth_endpoints.py`) | Comma-separated addresses or CIDR networks (for example `172.30.0.5` or `172.30.0.0/29,192.0.2.10`). Only a request whose socket peer is inside one of them may name its client through `X-Forwarded-For`; **the rightmost hop that is not itself a trusted proxy** is used, so an address a caller writes at the left of the header cannot be chosen. Leave it unset and nothing is trusted (the header is ignored). The address obtained is used for **the login throttle key, `audit_log.ip_address` and `sessions` / `patient_sessions.ip_address`**. |
| `CLINICAL_FORWARDED_ALLOW_IPS` (the container's `FORWARDED_ALLOW_IPS`) | uvicorn | The addresses whose `X-Forwarded-For` / `-Proto` uvicorn rewrites into the request before the application sees it. Default `127.0.0.1`, which believes nobody in a container. Set it to the same explicit proxy address when you set the first, or leave it. |

`docker-compose.clinical.yml` passes both through to `clinical-api` (`CLINICAL_TRUSTED_PROXIES: ${CLINICAL_TRUSTED_PROXIES:-}`); the
commented examples are in `.env.clinical.example`. The processing stack does not use a client address (its API authenticates with an
organisation-bound API key and records none), so the variable does not apply there.

**The configuration is validated (VF-07).** A value that is not an address or CIDR network (`10.0.0.0/33`, `proxy.example`), a wildcard
(`*`), a network with prefix length 0 (`0.0.0.0/0`, `::/0`) or an unspecified address (`0.0.0.0`, `::`) **refuses to start the service**
(the process exits with `TrustedProxiesConfigError: Refusing to start: the reverse-proxy trust configuration is invalid ...`, naming the
setting and the entry) and **fails `/readyz`** with `{"status":"not_ready","reason":"trusted_proxies_invalid", ...}`. The same wildcard
rule is applied to `FORWARDED_ALLOW_IPS`. **There is no override:** "every peer is a proxy" lets any caller write its own address into
the throttle key, the audit trail and the session record, and a deployment that thinks it needs it has a proxy it can name. Before
VF-07 a malformed entry was silently dropped, which left the service running with no trusted proxy and nothing saying so.

How `X-Forwarded-For` is read, so the proxy can be configured to match:

* The proxy must either **append** to `X-Forwarded-For` (`$proxy_add_x_forwarded_for` in nginx, as in the example) so the real client's
  address is the **rightmost** entry, or **overwrite** it with the address it saw (`proxy_set_header X-Forwarded-For $remote_addr;`, the
  stricter choice when the proxy is the only hop); it must never pass a client-supplied header through unchanged, and must send a
  **single** header line (the application reads the first line only and never merges lines).
* With one proxy, `X-Forwarded-For: <what the caller wrote>, <the caller's real address>`: the application takes the real address and
  ignores what the caller wrote. With a chain of trusted proxies (`client, proxy1, proxy2`, both proxies configured) it walks from the
  right, skips every hop that is itself a trusted proxy and stops at the first that is not. An untrusted hop in the middle ends the walk
  there: whatever is to its left is the caller's claim and is never used.
* A header that is missing, empty, or contains anything that is not an IP address (`unknown`, `1.2.3.4:443`, a name, garbage) from a trusted
  peer falls back to the socket peer, never to a guess. IPv6 is supported (peers, hops and networks; addresses are normalised, so
  `2001:DB8:0:0:0:0:0:1` and `2001:db8::1` are one client). IPv6 is keyed per address, not per /64.
* **The service must not be reachable except through the proxy.** Trust is by the peer's address: anything that can open a connection from
  a trusted proxy address (or, with a bridge network, from the proxy's container network) can name any client. Bind the published port to
  loopback or to the proxy's network only (the compose file publishes `127.0.0.1` by default) and firewall the rest.

Evidence (2026-11-29, real nginx 1.27 and the real clinical-api image on a scratch database; not the hospital's proxy): through nginx a forged
`X-Forwarded-For: 6.6.6.6` and `6.6.6.6, 7.7.7.7` were recorded as the real client address (`127.0.0.2`, `127.0.0.4`) in `audit_log` and
`sessions`; a direct request from an untrusted peer with a forged header was recorded as its own address; and, as the caveat above says, a
direct request **from the trusted proxy's own address** with a forged header **was believed** (6.6.6.6). The detail is in
`docs/review/HOSPITAL_PROXY_AND_SSO_DEPLOYMENT_CHECKLIST.md`.

## Verifying

The health routes are `/healthz` (liveness) and `/readyz` (readiness); no other probe path exists. Use a **GET** that prints the response
headers, not `curl -I`: the probe routes answer `GET` only, so a `HEAD` request returns `405` (the four headers are still added, but it is
not a representative response).

```bash
curl -s -D - -o /dev/null https://<service>/healthz | grep -iE "^(cache-control|x-content-type-options|strict-transport-security|x-frame-options):"
curl -s -D - -o /dev/null https://<service>/no/such/route | grep -iE "^(cache-control|x-content-type-options|strict-transport-security|x-frame-options):"   # a 404
curl -s -D - -o /dev/null -X POST -H 'Content-Type: application/json' -d '{}' https://<service>/auth/login | grep -iE "^(cache-control|x-content-type-options|strict-transport-security|x-frame-options):"   # a 422
```

All four lines must appear on a success response, on a 404 and on a 422/401. Check at least these **PHI-bearing and secret-bearing**
routes as well, with a real session: `POST /auth/login`, `POST /auth/enrol-second-factor/begin` (returns the TOTP secret and backup
codes: it must never be cached), `POST /auth/enrol-second-factor/complete`, `GET /auth/me`, `GET /clinic/patients`, `GET /clinic/orders`,
and the `/portal/*` routes with a patient session. `always` is what makes nginx add the headers to error responses it generates itself
(`413`, `400`) as well as the application's.
