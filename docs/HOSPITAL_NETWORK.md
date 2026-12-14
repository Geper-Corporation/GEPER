# Hospital network only

This is the server side of the rule that the hospital staff screens only work on the hospital's own network. The staff screens
themselves are not in this repository yet.

The clinical API refuses staff sign-in, and every authenticated staff route (`/auth/me` and `/auth/me/roles` included), to any
caller whose address is outside the hospital's network. The API's refusal is the real control. The patient portal, the platform
plane and the probes (`/healthz`, `/readyz`) are not affected.

**Where the allow-list lives.** Each organisation has its own list of CIDR ranges (table `staff_network_ranges`, migration 0051,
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
2. Apply migration 0051, start the service, and activate and sign in as the first Administrator from that network.
3. Add the hospital's ranges with `POST /admin/network-ranges`.
4. Clear `CLINICAL_STAFF_SETUP_NETWORKS` and restart. The setup networks apply only to an organisation whose own list is still
   empty, so once a range exists they no longer apply to it.

For local development, `CLINICAL_STAFF_SETUP_NETWORKS=127.0.0.1/32` lets a fresh database sign in from the same machine. There is
no switch that turns the gate off.

**Sign-in.** Before any credential is checked, an address that is in no organisation's list (and not in the setup networks) is
refused, so a password is never tried from outside. After the password and authenticator code are accepted, the user's own
organisation's list is checked before the session is created; a refusal there is recorded as a failed sign-in. The same checks
apply to first-time authenticator set-up and invitation activation, and nothing is written when they refuse. `GET
/auth/staff-network` answers `{"allowed": true|false}` without a session, so the sign-in page can explain the refusal before showing a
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
the list by hand. Inside the `server` block that serves the staff screens:

```nginx
# Defence in depth only: the clinical API's own check is the real control.
location /staff/ {
    allow 10.20.0.0/16;     # the hospital's networks, the same ranges as in the list
    allow 192.168.50.0/24;
    deny  all;
    # ... the lines that serve the staff screens
}
```

Do not put a blanket `deny` in front of the API itself: the patient portal and the probes are served by the same API and must
stay reachable.

