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


# Registered hospital computers only

The network check above lets in anything on the hospital Wi-Fi, including a
phone or a personal laptop. A second check (migration 0058) closes that gap:
the staff console works only on computers an Administrator has registered.
Staff still enter a fresh authenticator-app code at every sign-in. This check
is added on top of that.

How it works

- A registered computer holds a long random key in a cookie (`geper_computer`,
  HttpOnly, Secure, SameSite=Strict, kept for 400 days). The server stores only
  a SHA-256 hash of the key, in `staff_computers`.
- Every sign-in (password login, first authenticator set-up, activation and
  password reset) and every signed-in request checks the key. A copied session
  cookie used on another device is refused, because that device has no key.
- Refusals are `403` with the code `computer_not_registered`. Each one is
  written to the audit trail (`staff_computer_refused`, or the login failure
  reason for sign-in).

Setting up a hospital

1. Until the first computer is registered, only an Administrator can sign in
   (`computers_not_set_up` for everyone else). The Administrator signs in on a
   hospital computer, opens Administration, then Hospital computers, and uses
   "Register this computer" with a fresh authenticator code.
2. For each other computer the Administrator uses "Add another computer". This
   shows a one-time registration code (for example `ABCD-EFGH-JK23`) that
   works for 15 minutes and is shown only once.
3. On that computer, the sign-in page shows "Hospital computers only". Someone
   types the code under "Register this computer". The code works once; after
   that the computer is registered.

Withdrawing a computer

"Withdraw" on the list, with a fresh authenticator code, stops the computer at
its next request. The record is kept for the audit trail. An Administrator
cannot withdraw the computer they are using, so they cannot lock themselves out.
If the cookie is cleared (new browser, browser data wiped), the computer must be
registered again.

If every registered computer is lost

When no registered computer still has its cookie (all browsers wiped or
replaced), nobody can reach sign-in, an Administrator included, and "Withdraw"
needs a signed-in Administrator. The way back in is a command the database
administrator runs on the server. No application role can run it.

1. The hospital's Administrator asks GEPER (or the hospital's own server team)
   for a computer reset. Check who is asking: call them back on a number you
   already hold, never one given in the request.
2. First a dry run. It says how many computers and waiting codes it would
   withdraw, and writes nothing:

   ```
   CLINICAL_BOOTSTRAP_DSN=... python -m clinical.maintenance reset-computers \
       --org <organisation id> --administrator <administrator's email>
   ```

3. Run it again with `--yes`. Every registered computer and waiting code of
   that one organisation is withdrawn in that Administrator's name (the rows
   are kept), and one audit row `staff_computers_reset` records it.
4. The organisation is back in set-up: only an Administrator can sign in. The
   Administrator signs in on a hospital computer (network rule, password and
   authenticator code still apply), registers it, and adds the others as in
   "Setting up a hospital" above.

The command refuses (exit 2) a mistyped organisation, an email that is not an
active Administrator of that organisation, and a database role that row-level
security would restrict.

Routes

| Route | Who | What |
|---|---|---|
| `GET /auth/computer` | anyone on the hospital network | `{required, registered}` for the sign-in page |
| `POST /auth/computer/register` | anyone on the hospital network, throttled | redeems a registration code and sets the key cookie |
| `GET /admin/computers` | Administrator | the list, whether set-up is done, and which row is this computer |
| `POST /admin/computers` | Administrator, fresh code | adds a computer and returns its one-time code |
| `POST /admin/computers/this` | Administrator, fresh code | registers the computer in use |
| `POST /admin/computers/{id}/remove` | Administrator, fresh code | withdraws a computer |
| `python -m clinical.maintenance reset-computers` | database administrator, on the server | recovery: withdraws all of one organisation's computers (see above) |

For local demos the check is off unless `DEMO_REGISTERED_COMPUTERS=1`.
Tests pin it off unless they carry the `staff_computer_gate` marker.

# Checklist: putting the hospital-only rules on AWS (or any cloud)

Both rules (hospital network, registered computers) were built and tested
locally. They have not been tried on a cloud deployment yet. Work through this
list when deploying, and tick each item on the real system.

1. [ ] **Run the migrations up to 0058** on the production database
       (`staff_computers` is the table the computer check reads). Stamp and
       order are in `clinical/schema.sql`.
2. [ ] **Set `CLINICAL_TRUSTED_PROXIES`** to the load balancer's addresses (see
       `docs/DEPLOYMENT_SECURITY_HEADERS.md`). The visitor's address is read from
       `X-Forwarded-For` only from these peers. Unset, every visitor looks like
       the load balancer, so the network check blocks everyone or admits everyone.
       Make sure the load balancer *replaces* (not appends to) a client-supplied
       `X-Forwarded-For`.
3. [ ] **Enter the hospital's public egress address** (the address the cloud
       sees, usually the hospital's NAT or firewall address, not `10.x.x.x`) in
       Administration, Hospital network. Get it from hospital IT. Check from a
       hospital computer that sign-in works, and from a phone on mobile data that
       it says "Not permitted".
4. [ ] **Serve everything over HTTPS only.** The computer key cookie
       (`geper_computer`) and the session cookie are Secure and SameSite=Strict;
       a browser will not keep them over plain HTTP.
5. [ ] **Serve the staff console and the API from the same web address**
       (for example CloudFront or the load balancer routing `/staff/` to the
       console files and the API paths to the service). Strict same-site cookies
       are not sent between different domains, so a console on another domain
       can't sign in.
6. [ ] **Do not set the demo switches.** `DEMO_REGISTERED_COMPUTERS` and the
       other demo-only settings belong to the demo server only. In a deployment
       the registered-computer check is always on.
7. [ ] **Register the first computer straight after go-live.** Until one is
       registered, an Administrator can sign in from any device on the hospital
       network (set-up mode). Sign in on a hospital computer, open
       Administration, Hospital computers, and use "Register this computer".
8. [ ] **Try the refusals on the real system:** a phone on hospital Wi-Fi, a
       personal laptop, and a copied session cookie on another device should each
       get "Not permitted" (the audit trail records each one). Withdraw a test
       computer and confirm it is refused at its next request.
9. [ ] **Back up and restore test.** `staff_computers` holds only key hashes;
       after a database restore the registered computers keep working. If the
       table is lost, an Administrator signs in again (set-up mode) and
       re-registers each computer.
