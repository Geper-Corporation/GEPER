# Staff administration API (tenant service)

The HTTP API of the **tenant service** (`clinical.app:app`, Compose service `clinical-api`, `127.0.0.1:${CLINICAL_API_PORT:-8000}` behind a TLS proxy) that a hospital's administrators, and the people they invite, use to onboard staff. It is **API only**: there is no screen, by founder instruction (`docs/review/ONBOARDING_DESIGN.md`, section 6). The platform operators' API is in `ORGANISATION_MANAGEMENT_API.md`; who may do what is in `ROLE_AND_PERMISSION_MATRIX.md`; the login rules are in `AUTHENTICATION_AND_ORGANISATION_RESOLUTION_FLOW.md`.

**Status of this document.** Derived from the code (`clinical/auth_endpoints.py`, `onboarding_endpoints.py`, `admin_endpoints.py`, `credential_endpoints.py`, `endpoints.py`) and from the authoritative contract in `docs/review/ONBOARDING_DESIGN.md` ("WP4 tenant HTTP contract"). The behaviour described was exercised over HTTP against the real Compose stack on 2026-11-29 (`docs/onboarding/TENANT_ISOLATION_EVIDENCE.md`, "The Docker run" lists what ran and what did not; the check ids quoted in this document, such as `D.33`, are checks of `scripts/compose_validation/validate_onboarding_stack.py`). **Nothing here has been independently assessed, reviewed by a hospital DBA, or approved by a hospital.** The synthetic data used in the runs is not clinical data.

---

## 1. Conventions

| Item | Rule |
|---|---|
| Base URL | the tenant service; in the examples `T=http://127.0.0.1:8000` |
| Bodies | JSON (`Content-Type: application/json`). **Every request model forbids extra fields**: a field the route does not define (an `org_id`, an `actor`, a `created_by`, a `status`, a `roles` on activation) is `422`. |
| Session | the cookie **`clinical_session`** (`HttpOnly`, `Secure`, `SameSite=Strict`, `Path=/`, no `Domain`), set by the login and activation routes; the credential may also be sent as `Authorization: Bearer <token>`. `Secure` means a browser sends it only over https (curl and the examples below work on the loopback address). Idle timeout 30 minutes, absolute 24 hours. |
| CSRF | **There is no Origin or CSRF-token check on the tenant service** (the platform service has one). The control is `SameSite=Strict`. This is unchanged by onboarding and is listed in `TENANT_PLANE_KNOWN_LIMITATIONS.md`. |
| Organisation | **never in a request.** The organisation is the session's, bound in the database from the session token. The one exception is the optional `org_id` of `POST /auth/login`, which is never trusted without the password proof. A path id (user, invitation, patient ...) is a **target resolved inside the caller's own organisation**; another organisation's id is the same `404` as an id that does not exist. |
| Authentication classes | `none` (unauthenticated, throttled per source); `token` (unauthenticated, the one-time token in the body is the credential, throttled); `staff` (a live session whose account has no pending forced password change). The **Administrator** gate is the first statement inside the data-layer method, so a non-Administrator gets the one `403` whatever the request names. |
| Throttles | per source address and per process: **10 attempts per 60 seconds** for the login class (`/auth/login`, `/portal/login`, `/auth/enrol-second-factor/*`) and, as its own window, for the token class (`/auth/activate/*`, `/auth/password-reset/complete`). Over the limit: `429` with `Retry-After`. The window is per process (one worker). |
| One-time secrets | `activation_token` (43 URL-safe characters, 256 bits), the authenticator `secret` and `backup_codes` of `activate/begin`, the `ticket`, the MFA enrolment `code`: each appears **only in the response that created it**, which carries `Cache-Control: no-store`. They are in no later response, no audit row and (checked, section 9) no container log. Put a token in a URL **fragment** if you build a link; never in a path or query string. |
| Step-up (D5) | an act that needs "a fresh second factor" carries the Administrator's **own current authenticator code** in `totp_code` (6 digits, valid for the current 30-second step and one step either side, **single use**: a code already used to log in or for an earlier act is refused until the next step). A backup code is not accepted. A wrong code counts toward the account's lock-out like a wrong login code. Which acts need it is decided by the data layer (D5, **CONFIRMED by the founder 2026-11-29**, extended by WP9): granting `Approver` (the role route, or an invitation that proposes it), **granting `Administrator` to anyone (the role route, or an invitation whose `roles` include it)**, revoking `Administrator`, a password-reset invitation, **the resend of a password-reset invitation (and of a pending invitation that proposes `Administrator`)**, and changing `phone` or `general_email`. Behind the code the data layer holds a short-lived sealed ticket bound to the caller, the organisation, the **act** and the **target**, that dies after one use or 120 seconds; it never reaches a client. Every verified step-up writes an `admin_step_up_verified` audit row in the act's transaction and every refused one an `admin_step_up_refused` row (act, target, fixed reason word; never the code), both visible in `GET /admin/activity`. Without a valid code those acts are `403 {"detail":"step_up_failed"}` and nothing changes; a code sent with an act that does not need one is unused (and spent). |
| D6 | the **last active Administrator** can be neither stripped of the role nor deactivated: `409 {"detail":"last_administrator"}`. |
| Dates | ISO-8601 strings, UTC. |

### 1.1 Error bodies

| Status | Body | Meaning |
|---|---|---|
| 400 | `{"detail":"invalid_or_expired_invitation"}` | any bad token on a token route: unknown, malformed, already used, revoked, expired, belonging to a suspended organisation, a bad ticket, a wrong first authenticator code. **One body, byte-identical.** |
| 400 | fixed text naming the allowed values | a list parameter the data layer refuses (`status`, `state`, `role`, `limit`, `before` ...), after the role gate |
| 401 | `{"detail":"Authentication failed."}` | every authentication failure: no / unknown / ended / expired session, deactivated user, suspended organisation, wrong password, wrong or missing code, locked account, an `org_id` that is not the person's. **One object, byte-identical.** |
| 403 | `{"detail":"Not permitted."}` | the role gate |
| 403 | `{"detail":"step_up_failed"}` | D5 |
| 403 | `{"detail":"password_change_required"}` | the account must change its password first (every route except `/auth/password` and `/auth/logout`) |
| 403 | `{"detail":"second_factor_enrolment_required"}` | login: the password was right and the account has no authenticator |
| 404 | `{"detail":"Not found."}` | absent, malformed, **or another organisation's id** |
| 409 | `{"detail":"<reason>"}` | a state conflict; the reasons are listed per route; `organisation_choice_required` is the login's (section 2) |
| 422 | `{"detail":[{"loc","msg","type"}]}` | a malformed request on the onboarding, token, login and enrolment routes: **no `input` echo**, `loc` cut to 64 characters, at most 20 entries |
| 422 | `{"detail":"<reason>"}` | a value the data layer refuses (`password_policy_refused` + `message`, `invalid_role`, `invalid_email`, `invalid_expiry`, `approver_basis_required`, `approver_basis_not_applicable`, `invalid_input`) |
| 422 | `{"detail":"invalid_request"}` | a body nested thousands of levels deep (every route) |
| 429 | + `Retry-After` | the per-source throttle |
| 503 | `{"detail":"service_unavailable"}` | the token routes when no authenticator key is configured |
| 500 | `{"detail":"Internal Server Error"}` | anything unmapped; no database text, ever |

The older administrative routes (user list and read, `POST /admin/users/{id}/roles` and the like) keep FastAPI's default `422` body, which echoes the caller's own mistyped value in `input`; no secret is in those bodies.

---

## 2. Login and the token routes (no session)

| Method and path | Class | Request | Success | Errors |
|---|---|---|---|---|
| `POST /auth/login` | none, throttled | `email*` (<=320), `password*` (<=1024), `totp_code` (<=32; an authenticator code or an unused backup code), `org_id` (optional uuid) | **204**, empty body, `Set-Cookie: clinical_session` | 401 generic; **403 `second_factor_enrolment_required`**; **409 `organisation_choice_required`** + `organisations: [{org_id, name}]` (`no-store`, no cookie); 422; 429 |
| `POST /auth/activate/inspect` | token, throttled | `token*` (<=256) | 200 `{org_name, email, purpose, roles[], expires_at}`; `no-store`; no organisation id, no invitation id | 400 generic; 422; 429; 503 |
| `POST /auth/activate/begin` | token, throttled | `token*`, `password*` (<=1024), `full_name` (<=200) | 200 `{secret, provisioning_uri, backup_codes[8], ticket, email, org_name, purpose, expires_at}`; `no-store`; **nothing is stored** | 400 generic; 422 `password_policy_refused` (+ `message` naming the rule) or `invalid_input`; 429; 503 |
| `POST /auth/activate/complete` | token, throttled | `token*`, `password*`, `ticket*` (<=8192), `totp_code*` (the **first code of the new authenticator**), `full_name` | **204** + `Set-Cookie`; `no-store`. The account, the factor (secret encrypted, 8 backup codes hashed) and the roles **from the invitation row** are created; an initial administrator's organisation becomes `active`; `password_reset_required` stays false | 400 generic (unknown, used, revoked, expired, suspended, bad ticket, wrong first code: ONE answer); 409 `user_email_in_use`; 422; 429; 503 |
| `POST /auth/password-reset/complete` | token, throttled | `token*`, `new_password*` | **204**, `no-store`; every session of the person ends; the second factor is untouched; **no session is opened** | 400 generic; 422 `password_policy_refused`; 429 |
| `POST /auth/enrol-second-factor/begin` and `/complete` | none, throttled | `email*`, `password*`, `enrolment_code*`, `org_id` (**optional uuid since ONB-52**: omitted, the organisation is resolved from the verified account by the rules of `/auth/login`; there is no 409 here, an ambiguous or unresolvable account is the generic 401, and the one-time `enrolment_code` of exactly one of the accounts behind a shared password selects it); `complete` adds `ticket*`, `totp_code*` and `new_password` (required when the account has `password_reset_required`) | `begin` 200 `{secret, provisioning_uri, backup_codes, ticket}`; `complete` 204 + cookie | 400/401/403; 422 |

Example (activation of an invited person; `$TOKEN` came from the inviter, out of band):

```bash
T=http://127.0.0.1:8000
curl -s -X POST $T/auth/activate/inspect -H 'content-type: application/json' -d "{\"token\":\"$TOKEN\"}"
#   {"org_name":"...","email":"...","purpose":"staff_member","roles":["Interpreter"],"expires_at":"..."}
curl -s -X POST $T/auth/activate/begin -H 'content-type: application/json' \
     -d "{\"token\":\"$TOKEN\",\"password\":\"$MY_PASSWORD\",\"full_name\":\"Dr Example\"}" > begin.json
#   add the "secret" of begin.json to the authenticator app, then send the FIRST code it shows:
curl -s -i -c jar.txt -X POST $T/auth/activate/complete -H 'content-type: application/json' \
     -d "{\"token\":\"$TOKEN\",\"password\":\"$MY_PASSWORD\",\"full_name\":\"Dr Example\",\"ticket\":\"$(jq -r .ticket begin.json)\",\"totp_code\":\"$CODE\"}"
#   HTTP/1.1 204 ... set-cookie: clinical_session=...; HttpOnly; Path=/; SameSite=strict; Secure
```

Password policy (AUTH-14): at least 12 characters; not one character repeated; not equal (after normalisation, ignoring trailing digits and punctuation) to the e-mail address, its local part or the organisation's name; not in the local common-and-compromised list. No composition rules, no expiry.

---

## 3. Invitations and the staff directory (Administrator)

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `POST /admin/invitations` | `email*` (<=320), `roles*` (list of human-assignable roles, never `System`), `approver_basis` (<=500; required with `Approver`, refused without), `expires_in_hours` (1 to 336, default 72), `totp_code` (**required when `roles` contains `Approver` or `Administrator`**; one code covers both) | **201** `{invitation_id, email, purpose:"staff_member", roles[], expires_at, activation_token}`; `no-store` | 403 `Not permitted.` / `step_up_failed`; 409 `invitation_already_pending`, `user_email_in_use`, `organisation_not_active`; 422 `invalid_email`, `invalid_role`, `approver_basis_required`, `approver_basis_not_applicable`, `invalid_expiry`; 429 |
| `GET /admin/invitations?status&limit&offset` | `status` in `pending`, `expired`, `accepted`, `revoked` (expiry is derived from `expires_at`, not stored); `limit` 1 to 200 (default 50) | 200 `{items:[{invitation_id, email, purpose, roles[], status, created_at, created_by_user, expires_at, last_sent_at, resend_count, target_user_id, accepted_at, revoked_at}], total, limit, offset}`; **never a token or hash** | 400, 403 |
| `POST /admin/invitations/{invitation_id}/revocation` | none | **204** | 404; 409 `invitation_not_open` (already accepted, revoked or expired) |
| `POST /admin/invitations/{invitation_id}/resend` | optional `{expires_in_hours, totp_code}`; **`totp_code` is required to resend a password-reset invitation, or a pending invitation that proposes `Administrator`** (WP9), and is not needed for any other resend | 200 as the create response: a **new** token, the old one is dead at once; `no-store` | 403 `step_up_failed` (nothing is rotated, the old token stays valid); 404 (also another organisation's invitation: the gate does not look at it); 409 `invitation_not_open`, `organisation_not_active`; 422 `invalid_expiry` |
| `POST /admin/users/{user_id}/password-reset-invitation` | `totp_code*` (D5), `expires_in_hours` | **201** as the create response with `purpose:"password_reset"`; `no-store` | 403 `step_up_failed`; 404 (absent, another organisation's, a system account); 409 `user_not_resettable` (deactivated, or the caller's own account), `invitation_already_pending` |
| `GET /admin/staff?q&state&role&user_id&limit&offset` | `state` in `invited`, `invitation_expired`, `active`, `mfa_pending`, `locked`, `deactivated`; `role` human-assignable | 200 `{items:[{kind:"user"\|"invitation", id, email, full_name, state, created_at, roles[], password_reset_pending}], total, limit, offset}`; system accounts are never listed | 400, 403 |
| `GET /admin/activity?limit&before&action` | `action` repeatable (allow-listed), `before` = the previous `next_before` | 200 `{items:[{log_id, timestamp, action, resource_type, resource_id, outcome, actor_user_id, actor_kind:"staff"\|"platform", details}], next_before}`; `details` reduced to allow-listed keys (no address, name, token or secret). The allow-list covers invitations, user and role changes, unlocks, MFA code and recovery, identity and profile changes, and the organisation suspend / reactivate / register events | 400, 403 |

A resend of an **expired** staff invitation **rotates it** (200, a new token; observed, check `X.12`), and a new invitation for the same address after an expiry is accepted (`X.30`); revoke an invitation you want withdrawn (`TENANT_PLANE_KNOWN_LIMITATIONS.md`, item 8).

```bash
# as an Administrator holding a session (jar.txt); roles other than Approver need no code
curl -s -b jar.txt -X POST $T/admin/invitations -H 'content-type: application/json' \
     -d '{"email":"lab.person@example.invalid","roles":["Lab technician"],"expires_in_hours":72}'
#   201 {"invitation_id":"...","email":"lab.person@example.invalid","purpose":"staff_member","roles":["Lab technician"],"expires_at":"...","activation_token":"<43 chars, shown once>"}
# an Approver invitation needs the basis and the administrator's own FRESH code:
curl -s -b jar.txt -X POST $T/admin/invitations -H 'content-type: application/json' \
     -d '{"email":"approver@example.invalid","roles":["Approver"],"approver_basis":"Board-certified clinical geneticist, licence 123","totp_code":"123456"}'
```

---

## 4. Users, roles, deactivation (Administrator)

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `GET /admin/users?q&role&disabled&limit&offset` | `limit` 1 to 200 (default 50); the default includes deactivated staff | 200 `{items, total, limit, offset}` | 400, 403 |
| `GET /admin/users/{user_id}` | | 200 `{user_id, email, full_name, registration_number, hospital, disabled, mfa_enrolled, locked_until, password_changed_at, created_at, updated_at, roles}`; no credential field | 403, 404 |
| `PATCH /admin/users/{user_id}` | `full_name*`, `registration_number*`, `hospital*` (<=200 each, all three): the printed identity | **204** | 404; 409 `registration_number_in_use`; 422 `invalid_input` |
| `POST /admin/users/{user_id}/roles` | `role*`, `basis` (Approver), `totp_code` (**required for `Approver` and, WP9, for `Administrator`**: every grant of the Administrator role) | **201** `{assignment_id}` | 400 (vocabulary, basis); 403 (the self-grant of Approver, naming the rule; `step_up_failed`); 404 |
| `DELETE /admin/users/{user_id}/roles/{role}` | optional body `{totp_code}` (**required for `Administrator`**); the role name is URL-encoded (`Lab%20technician`) | 200 `{revoked: n}` | 400, 403 `step_up_failed`, 404, **409 `last_administrator`** |
| `POST /admin/users/{user_id}/disabled` | `{disabled: bool}` | **204**. Deactivation ends the person's sessions at once; reactivation does not revive them | 404; **409 `last_administrator`** |
| `POST /admin/users/{user_id}/unlock` | none | 204 | 403, 404 |
| `POST /admin/users/{user_id}/mfa-enrolment-code` | none | 201 `{code, expires_at}` (24 hours; shown once; refused for the caller's own account and for an account that already has a factor) | 403, 404 |
| `POST /admin/users/{user_id}/mfa-recovery/request` and `/approve` | the two-custodian recovery (D-09): two **different** Administrators, each sending `method*` (`in_person_id_check`, `video_id_check` or `hospital_hr_confirmation`), `reference*`, `verified_by*` (the identity-verification attestation) and `totp_code*` (their own fresh code). The approval clears the person's factor, ends their sessions and issues a new enrolment code | `request` 204; `approve` 201 `{code, expires_at}` (24 hours, once) | 403 (role, or no valid fresh code), 404, 409 (same person twice, no open request, expired request, no attestation) |
| `POST /admin/users/{user_id}/totp` | none | 201 `{secret, backup_codes}`; own factor only under mandatory MFA | 403, 404 |
| `POST /admin/users` | **DEPRECATED (D11)**: `email*`, `password*`, `full_name`, `registration_number`, `hospital` | 201 `{user_id}`. The Administrator chooses the password and therefore knows it; the account has `password_reset_required` and no authenticator | 409, 422 |
| `POST /admin/users/{user_id}/password` | **DEPRECATED (D11)**: `password*` | 204; the person must change it; sessions end | 404, 422 |

Roles that exist: `Orderer`, `Lab technician`, `Interpreter`, `Approver`, `Administrator`, `Auditor`, `Legal and Privacy`, and `System` (machine only, never assignable through this API).

---

## 5. Organisation profile (Administrator)

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `GET /admin/organisation` | none | 200 `{org_id, name, created_at, disabled, org_code, status, updated_at, updated_by_kind, status_changed_at, registration_channel, address_line1, address_line2, city, region, postal_code, country, phone, general_email, authorised_contact_name, authorised_contact_email, authorised_contact_phone, external_reference, editable:{field:bool}}`; **no deployment metadata, no operator identity** | 403, 404 |
| `PATCH /admin/organisation` | any of `address_line1`, `address_line2`, `city`, `region`, `postal_code`, `country` (2 letters), `phone`, `general_email`, `external_reference` (each <=500; `null` clears), and `totp_code` (**required when `phone` or `general_email` changes**) | 200 `{changes:{field:{old,new}}, updated_at}`; an empty `changes` means nothing was written | 403 `step_up_failed`; 409 `organisation_not_active`; 422 for any other field (`name`, `org_code`, `status`, `org_id`, the authorised contact, deployment metadata) and for an empty patch |

The name, code, status, authorised contact and deployment metadata are operator-only (`ORGANISATION_MANAGEMENT_API.md`).

### 5.0 The admin version page (Administrator; ONB-91)

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `GET /admin/system/update-status` | none (the file read is set by `GEPER_UPDATE_STATUS_FILE`, never by the request) | 200 `{state, installed, rollback_available, data, waiting_to_install, urgent_update_waiting, checked_at}`; `state` is `ok`, `not_configured`, `not_checked_yet` or `unreadable` (the last three carry no other facts) | 401; 403 (not an Administrator) |

Read-only and audited (`system_update_status_read`). See `docs/OFFLINE_UPDATES.md`, "The admin version page".

### 5.1 Retention policy (Administrator; ONB-53, option C)

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `GET /admin/organisation/retention-policy` | none | 200 `{artefact_class, retention_days, retention_days_minor, effective_retention_days, effective_retention_days_minor, min_days, max_days, floor_days, floor_minor_days}` (`null` = not set) | 401; 403 (not an Administrator) |
| `PUT /admin/organisation/retention-policy` | `retention_days` (whole number, required), `retention_days_minor` (whole number or `null`/omitted: clears the override), `totp_code` (**always required**: a fresh code of the caller's own) | 200 the policy as `GET` shows it | 401; 403 (not an Administrator, or `step_up_failed`); 422 `below_clinical_floor`, `above_maximum`, `invalid_value` or a malformed body |

The PUT replaces the stored policy. The floor values are an **engineering default pending Clinical's range**: `ONB53_RETENTION_POLICY_ROUTES.md`.

---

## 6. Session routes (any staff session)

| Method and path | Success | Notes |
|---|---|---|
| `POST /auth/logout` | 204, cookie cleared | allowed while a forced password change is pending |
| `GET /auth/me` | 200 `{user_id, org_id}` | the session's own identity; it cannot be pointed at anybody else |
| `GET /auth/me/signing-identity` | 200 `{user_id, full_name, registration_number, hospital}` or 409 when a printed-identity field is missing | |
| `POST /auth/password` | 204 | `current_password*`, `new_password*`; a wrong current password counts toward the lock-out; allowed while a forced password change is pending |

---

## 7. Audit (Auditor) and the rest of the tenant surface

`GET /admin/audit` is the full organisation audit trail and is **Auditor-only**; an Administrator reads the allow-listed `GET /admin/activity` instead (D7). The patient, order, laboratory, review and exception routes (`/clinic/*`, `/lab/*`, `/review/*`, `/exceptions/*`) and the patient portal are not part of staff onboarding; every route, its authentication class and the roles its data-layer method requires are generated from the code in `ROLE_AND_PERMISSION_MATRIX.md`.

---

## 8. Audit actions written by these routes

Written inside the database function that performs the act, in the same transaction, with the **database-derived** actor (never a request field): `staff_invited`, `invitation_resent`, `invitation_revoked`, `invitation_accepted`, `user_activated`, `second_factor_enrolled`, `role_assigned`, `role_revoked`, `password_reset_invited`, `password_reset_completed`, `user_disabled`, `user_enabled`, `user_unlocked`, `clinician_identity_set`, `organisation_profile_updated`, `staff_organisation_profile_read`, `login_succeeded` (for a login that named no organisation), and `invitation_refused` (stage and reason only) for a refused token call. No audit row holds a password, hash, token, authenticator secret, backup code or ticket.

---

## 9. What was checked in the Docker run, and what was not

See `TENANT_ISOLATION_EVIDENCE.md` ("The Docker run") for the counts. In short: every route family in sections 2 to 6 that this document describes by status code was called over HTTP against the real stack by `scripts/compose_validation/validate_onboarding_stack.py`, except those named there as not run (for example, the `429` is provoked only on the two login routes, `T.*`; the `503` of a missing authenticator key and the `500` mappings are covered only by the scratch-database tests). A container log search for every token, password, code and secret the run used found none (check `Z.7`).
