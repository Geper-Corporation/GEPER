# GEPER platform operator guide

For the people who run the GEPER **platform plane**: register hospitals, invite each hospital's first administrator, suspend and reactivate hospitals, and manage
the other operators. Written for GEPER operators, not for hospital staff.

**Status. Read this first.**

* This describes **backend behaviour only**. There is no operator console (no UI) in the repository: every step below is an HTTP call (examples use `curl`).
  The route reference, which is also the hand-off contract for the founder's separate UI work, is [ORGANISATION_MANAGEMENT_API.md](ORGANISATION_MANAGEMENT_API.md).
* **No independent security assessment, no hospital DBA review and no hospital approval of migration 0024 or of the platform plane exists.** Everything here was
  exercised on scratch PostgreSQL databases by engineering tests (cited by file name where a statement depends on one). It has not been run on a hospital
  database. It has been run under Docker on ONE host (PostgreSQL 16.15 bundled; final tree: stack validation 394 PASS, 0 FAIL, recovery job 57 PASS, 0 FAIL), not on PostgreSQL 15 or 17 under Docker. See [OPERATOR_PLANE_KNOWN_LIMITATIONS_AND_EXTERNAL_APPROVALS.md](OPERATOR_PLANE_KNOWN_LIMITATIONS_AND_EXTERNAL_APPROVALS.md).
* Decisions D1 to D12 of the design (`docs/review/ONBOARDING_DESIGN.md`, section 4) are **CONFIRMED by the founder (2026-11-29)**; where this guide
  relies on one (D2 handover delivery, D3 bootstrap, D4 suspension and reactivation, D8 break-glass) it says so.
* Where the code differs from the design, this guide states what the **code** does (the differences are listed in the engineering note
  `scratchpad/verify2/WP6a.md` and, for the HTTP surface, in `docs/review/ONBOARDING_DESIGN.md`, "WP2 deviations and platform HTTP contract").

Placeholders used below: `$PLATFORM_URL` is the https address of the platform service on its own host name (for example `https://platform.example.test`);
`$JAR` is a curl cookie file; `<totp>` is a fresh six-digit code from the operator's own authenticator app. Passwords and codes are sent on standard input
(`-d @-`) so that they do not enter the process list or the shell history.

---

## 1. What the platform plane is

| Item | Fact | Source |
|---|---|---|
| Process | A **second** ASGI application, `clinical.platform_app:app`, in the same image as the clinical API, on its own listener (container port 8001, Compose service `clinical-platform`, profile `platform`). It has no tenant route; the tenant API has no platform route. | `clinical/platform_app.py`; `clinical/tests/test_onb_platform_separation.py` (route census of both apps) |
| Database identity | Connects only as the database role `clinical_platform` (DSN `CLINICAL_PLATFORM_DSN`). The tenant API never reads that variable and holds no platform credential. | `clinical/tenancy.py:41,57-68`; `docker-compose.clinical.yml` (`clinical-platform` has no web/auth DSN) |
| Operators | Rows of `platform_operators`, a table with no `org_id`. An operator is **not** a user of any hospital and holds no hospital role. | migration 0024 |
| Authentication | Password **and** an authenticator (TOTP) code, always. There is no password-only path and no setting that turns the second factor off. | `clinical/platform_access.py` module docstring; `clinical/platform_endpoints.py` `LoginRequest` |
| Session | Cookie `__Host-platform_session`: absolute lifetime 8 hours, idle limit 15 minutes, enforced by the database. | `clinical/platform_access.py:86-87`; `clinical/platform_endpoints.py:61` |
| Audit | Every state change writes an audit row inside the database function that makes it (actor role `PlatformOperator`; the bootstrap writes `PlatformBootstrap`). No audit row holds a password, hash, token, code or secret: the database refuses such a key. | design 7.1; `clinical/tests/test_onb_db_audit.py`, `test_onb_platform_organisations.py` |

### 1.1 The four support team roles (migration 0054)

GEPER's own staff hold one of four roles. Before migration 0054 there were two: every `support_admin` became a **support admin** and every
`operator` a **support agent**, so nobody lost an act they could take before. The database holds each role (`_platform_role_allows` and the gate
`_platform_operator_may` in `clinical/migrations/0054_support_team_roles.sql`); the application keeps the same table
(`clinical/platform_access.py` `ROLE_PERMISSIONS`) to refuse early and to tell the console what a person may do (`GET /platform/auth/me` answers
`role` and `permissions`). A refused act is a 403 `role_not_permitted`.

| Act | Support admin | Support lead | Support agent | Support viewer |
|---|---|---|---|---|
| Log in, `me`, logout, change own password | yes | yes | yes | yes |
| Read the ticket queue, a ticket, its attachment, the link inbox | yes | yes | yes | yes |
| Read, list hospitals and their invitations; read the operator audit trail | yes | yes | yes | yes |
| Reply to a ticket; move it between open, in progress, waiting on the hospital and resolved; import a ticket file; reply file; help-note draft | yes | yes | yes | no |
| Pick up a ticket nobody holds; hand back their own | yes | yes | yes | no |
| Read a hospital's settings, staff and error log through its live support-access grant | yes | yes | yes | no |
| Register, edit, publish the listing of, invite the first Administrator of, suspend and reactivate a hospital (fresh code where marked in section 7; reactivation by a different support admin than the requester) | yes | no | no | no |
| Assign any ticket to anyone (an agent, lead or admin; never a viewer) | yes | yes | no | no |
| Close a ticket, or reopen a closed one | yes | yes | no | no |
| Take a safe fix the hospital allowed: unlock, reset sign-in, change an allowed setting (section 13.0a; fresh code) | yes | yes | no | no |
| List team members; propose, approve, issue an activation code for, disable or re-enable one; MFA recovery | yes (each with a fresh code; approval and recovery approval by a **different** support admin) | no | no | no |

A support admin may propose a member in any of the four roles. The first two support admins come from the two-custodian bootstrap (section 4).
Hospital setup is the support admin's alone: inviting a hospital's first Administrator hands that person the whole hospital, so it stays with the same people who approve new team members. A former plain operator, now a support agent, no longer sets up hospitals.

"Fresh code" is a **step-up**: the request body carries `totp_code`, a current authenticator code that has not been used before. The login itself uses up one
code. After a login or any step-up, **wait for the authenticator to show the next code before the next step-up** (a code is single use per 30-second step).
A code that does not match counts as a failed attempt toward the lock-out (5 failures lock the account for 30 minutes); a code that matches but was already
used is refused without counting at a step-up (`clinical/platform_access.py` `_step_up`), but **does** count at login.

### 1.2 What the plane stores about a hospital

Name, an immutable `org_code`, status (`pending`, `active`, `suspended`), postal and contact profile fields, an authorised contact (name, e-mail, phone: personal
data of the hospital's contact), deployment label and notes (operator-only), and provenance (who registered it, when it was last changed). **No accreditation,
licence or regulatory field exists or is implied**; the profile text is "as supplied by the hospital; GEPER does not verify it".

---

## 2. What an operator can NOT do

By privilege, not by policy. The role `clinical_platform` has **no privilege at all** on `patients`, `users`, `sessions`, `patient_sessions`, `role_assignments`,
`totp_backup_codes`, `patient_logins`, `reports` and every other clinical table, none on `platform_sessions` or on the private binding schema, and **no EXECUTE**
on any `bind_tenant*`, `mint_session`, `tenant_*`, `auth_*` or `worker_*` function. A call the role is not entitled to is refused with SQLSTATE `42501`.

| An operator cannot | Why |
|---|---|
| Read any patient, staff account, report, order or session of any hospital | no table privilege (migration 0024; `clinical/tests/test_onb_db_privileges.py`, `test_onb_platform_privileges.py`) |
| Read a hospital's staff list or which users exist (the invitation read shows only `initial_administrator` rows, never the token hash) | column-level grants and row policies |
| Log in to a hospital, impersonate a hospital user, or obtain a hospital session | no `mint_session`/`bind_tenant*`; a platform cookie presented to the tenant API, or the reverse, is the one generic 401 (`test_onb_platform_separation.py`) |
| Give themselves or anyone an `Administrator` assignment, or choose a hospital user's password | the system never assigns a hospital role to an operator; activation creates the account from the invitation row with the password the invitee chooses |
| Reactivate a hospital alone | needs a request by one operator and the act by a **different** operator within 72 hours (D4) |
| Approve their own proposal, or disable themselves | database rule `two_person_rule`; self-disable is refused so one active `support_admin` always remains |
| Set an `org_code`, `status` or `org_id` by editing | not accepted by `PATCH` (422) |
| Name the acting operator in a request | every body forbids unknown fields; the actor is whoever the database bound to the session cookie |

**What an operator can see that is personal data:** the invited initial administrator's e-mail address, and the hospital's authorised-contact fields. This is by
design (design 2d, D10); nothing tenant-clinical.

**What is NOT closed (residuals, stated plainly).** The platform service verifies operator passwords and authenticator codes itself, using one database role. A compromise of the platform
service is therefore a compromise of the operator namespace and of the platform's database functions (register or suspend hospitals, issue initial-administrator
tokens), but not of hospital clinical data. See the limitations document.

---

## 3. Prerequisites

1. The clinical stack is up with the `platform` profile, behind a TLS proxy on **its own host name** (not the hospitals' proxy). Cookies are per host, not per
   port, and the cookie is `Secure` with the `__Host-` prefix: it works only over https (or on localhost). See [COMPOSE_DEPLOYMENT_INSTRUCTIONS.md](COMPOSE_DEPLOYMENT_INSTRUCTIONS.md).
2. The two TOTP key shares exist and are mounted into the platform service (the same two custody files as the API). Operator authenticator secrets are encrypted
   under that key. Without the shares the service refuses to start and `/readyz` reports `totp_key_custody_misconfigured`.
3. `curl $PLATFORM_URL/readyz` answers `{"status":"ready","database":"ok","schema":"ok"}`.
4. Each operator has an authenticator app (RFC 6238 TOTP). The authenticator is enrolled during activation (section 5).
5. Two people are named as the **bootstrap custodians** (D3, CONFIRMED). Software cannot enforce that they are two different people.

---

## 4. Two-custodian bootstrap (decision D3)

At install there is no operator, no password and no shared secret. **Each of two custodians, separately,** runs the bootstrap job once. Each run creates one
`support_admin` in the state `pending_activation` and prints that operator's one-time **activation code once, to standard error**. The code is stored only as a
bcrypt hash and lives 24 hours.

### 4.1 Prepare (once per deployment)

```sh
scripts/clinical-secrets.sh                      # creates ./secrets/* (14 files, includes clinical_platform_password and clinical_platform_dsn); never overwrites
scripts/clinical-secrets.sh --check              # verifies; changes nothing
# the two custodians, with the two separate files, create the TOTP key shares (the script never sees the key):
python -m clinical.key_custody split --generate --share-a secrets/clinical_totp_key_share_a --share-b secrets/clinical_totp_key_share_b
```

(`--dir DIR` or `CLINICAL_SECRETS_DIR` moves the secrets directory; keep it outside the repository for anything but a trial.) The stack must be up through the
`clinical-init` job (which applies migration 0024 and creates the role `clinical_platform` as `NOLOGIN`) **and** the platform profile's one-shot `clinical-platform-init`, which gives that role its LOGIN: start the bootstrap with **both** profiles (`--profile platform --profile ops`), as below. Exercised under Docker on 2026-11-29: exit codes 2 (no `--yes`), 0, 0 and 3 (the third run), and each custodian's activation through the running platform service.

### 4.2 Each custodian runs, on their own, one time

```sh
docker compose -f docker-compose.clinical.yml --env-file .env.clinical --profile platform --profile ops run --rm clinical-platform-bootstrap \
    --email custodian1@example.org --display-name "Custodian One" \
    --operating-context "Custodian 1, change ticket <ID>, from <host>" --yes
```

| Fact | Detail |
|---|---|
| Flags | `--email`, `--display-name`, `--operating-context` (all required; 1 to about 400 characters), `--yes` (without it the command prints what it would do and changes nothing, exit 2). `--role` exists but accepts only `support_admin`. |
| Output | standard output: the new operator id. Standard error: `ACTIVATION CODE for <email> (shown ONCE, valid until <time>)` and the code. |
| Exit codes | 0 created; 1 database or connection error; 2 refused before any change (missing flag, `CLINICAL_PLATFORM_DSN`, or `--yes`); 3 **the bootstrap is closed** (two bootstrap operators already exist); 4 invalid input or the e-mail is already an operator. |
| Audit | one `platform_operator_bootstrapped` row, actor `PlatformBootstrap`, no user id; details include your typed operating context plus the OS user and host the process saw. Inside a container the OS user is generic: **the typed context is the real record, put your name and reason in it.** |
| Closes for good | after two bootstrap-origin rows exist, even if one is later disabled. There is no third bootstrap. |

The code goes to the container's standard error. Run the job in the foreground with `--rm` (the container is removed when it exits), do not run it detached, and do not
redirect its output into a shared log. Give the code to its person only, out of band.

Without Compose (a shell that has `CLINICAL_PLATFORM_DSN` set): `python -m clinical.platform_bootstrap --email ... --display-name ... --operating-context ... --yes`.

### 4.3 Activate (each custodian, within 24 hours)

Two calls; **nothing is stored until the second**. The activation code and the password are checked at both; the password must satisfy the AUTH-14 policy
(12 or more characters, not a common password, not based on the e-mail address).

```sh
curl -sS -X POST "$PLATFORM_URL/platform/auth/activate/begin" -H 'Content-Type: application/json' -d @- <<'JSON'
{"email": "custodian1@example.org", "activation_code": "<code>", "password": "<the password you choose>"}
JSON
```

Response (shown once): `secret` and `provisioning_uri` (add the authenticator to your app), `backup_codes` (8; store them offline: each is usable once, at login
only), and `ticket` (valid 15 minutes). Then, with the **first code** the new authenticator shows:

```sh
curl -sS -i -c "$JAR" -X POST "$PLATFORM_URL/platform/auth/activate/complete" -H 'Content-Type: application/json' -d @- <<'JSON'
{"email": "custodian1@example.org", "activation_code": "<code>", "password": "<same password>", "ticket": "<ticket>", "totp_code": "<totp>"}
JSON
```

`204`, and the session cookie is set: the custodian is logged in. A wrong code, wrong ticket or wrong first code is the single generic `401`. Five wrong
activation attempts lock the account for 30 minutes.

**If the code expires before activation.** An `support_admin` who is already active can issue a new one: `POST /platform/operators/{operator_id}/activation-code`
(section 5, step 3). **Both custodians should still not let their codes lapse before either has activated.** If both expire (or one is lost) with nobody active, there is
no support admin to issue a code, the bootstrap is closed and the e-mail address is already used: the only path is the audited break-glass recovery of section 4.4
(finding F-6, resolved by that process).

### 4.4 Recovering a lapsed bootstrap code (break-glass; finding F-6, WP10)

**When.** A bootstrap custodian has NEVER activated (never set a password or an authenticator) and their code is lost or expired, **and no `support_admin` can sign in**.
If any `support_admin` is active, do **not** use this: that operator issues the code with the normal route (`POST /platform/operators/{operator_id}/activation-code`,
section 5, step 3); the command refuses and says so.

**The process has three steps, in this order, and the command line records the first two.**

1. **Hospital authorisation.** Exactly ONE authorised representative of the hospital authorises the recovery **in writing** (letter, signed ticket or e-mail from a
   verified address). The authorisation names the operator (the e-mail address of the custodian), states that the activation code was lost or lapsed, and states that
   the hospital wants the recovery to proceed. *Authorised* means a person the hospital's own governance lets speak for the hospital on this platform (for example the
   hospital's information-security officer or its authorised contact on record); GEPER does not decide who that is. The authorisation is kept by the hospital **and**
   in GEPER's change record; its location or number is the `--hospital-authorisation-reference`.
2. **Independent GEPER Security verification.** Exactly ONE person of GEPER Security, **independent** of the recovery, verifies that the authorisation is genuine (by
   calling back the hospital representative on a number taken from the hospital's own records, never from the request) and that the custodian to be recovered is the person
   the hospital means. *Independent* means: **not the person who runs the command, not the custodian being recovered, not any platform operator** (an `operator`
   or `support_admin` account holder) whose own access this recovery restores, and not the hospital representative. The verifier writes a short record (date, what was
   checked, the call-back number's source, the outcome); its location or number is the `--geper-security-verification-reference`.
3. **Audited recovery.** The person with the owner credential (database administrator or the GEPER engineer on call) runs the command **on a host that holds
   `CLINICAL_BOOTSTRAP_DSN`**, with both names and both references, and hands the printed code to the custodian only.

```sh
export CLINICAL_BOOTSTRAP_DSN=...        # the ADMINISTRATIVE / owner DSN (the one clinical.migrate uses); never the platform role's
python -m clinical.platform_bootstrap reissue-code --email custodian1@example.org \
    --operating-context "Recovery of custodian 1: <who runs this>, <host>, <why>, change ticket <ID>" \
    --hospital-authoriser "<name of the hospital representative>" --hospital-authorisation-reference "<ticket/letter number>" \
    --geper-security-verifier "<name of the GEPER Security verifier>" --geper-security-verification-reference "<record number>" --yes
```

| Fact | Detail |
|---|---|
| Who may run it | **Only** a connection made with the administrative / owner DSN (`CLINICAL_BOOTSTRAP_DSN`). It refuses (exit 2, nothing changed) as `clinical_platform` or any application role, and as a role that cannot call the internal audit helper or does not see every row (not the owner, no BYPASSRLS, not a superuser). It is **not** run by the `clinical-platform-bootstrap` job, which holds only the platform DSN; there is no HTTP route for it. In Compose it is its own one-shot job, `clinical-platform-recovery` (below). |
| Refuses (exit 3, audited) | operator unknown; operator **disabled**; operator **not bootstrap-origin**; operator **already activated** (a password, an authenticator or any session exists); **any active `support_admin` exists** (use the normal route); **3 re-issues already made for this operator** (escalate to the database administrator and the founder: a repair of the database, not a fourth run). |
| Refuses (exit 4, audited) | a missing role (no hospital authoriser, no GEPER Security verifier), a missing reference, the **same name in both slots** (case and spacing ignored) or the same reference in both, a name over 120 or a reference over 200 characters, an operating context that is empty, over 500 characters or not printable, a malformed `--email`. Neither role is accepted in the other's slot. |
| Without `--yes` / no DSN | prints what it would do; exit 2; nothing changed, nothing audited. |
| What it does | in ONE transaction: locks `platform_operators`, re-checks every rule, replaces the code (a new `secrets.token_urlsafe(32)`: 256 bits, 43 characters; stored only as a bcrypt hash; valid 24 hours, never more than 72), and writes the audit row. **The old code stops working at once.** It creates no operator, sets no password, activates nobody, and the bootstrap function stays closed. Standard output: the operator id. **Standard error: the new code, once.** The custodian then activates with section 4.3. A lock-out of the custodian's account (5 wrong attempts) is not cleared; it ends by itself after 30 minutes. |
| Audit | `platform_bootstrap_code_reissued` (outcome `success`) or `platform_bootstrap_reissue_refused` (outcome `denied`, reason only): actor `PlatformBootstrap`, no user id. Success details: operator id, your typed operating context, OS user and host, **both roles with their names and references**, the expiry and which re-issue this is. **Never the code or its hash.** Read it with `GET /platform/audit?action=platform_bootstrap_code_reissued` once an operator can sign in, or in `audit_log` before. |
| Exit codes | 0 re-issued; 1 database or connection error (nothing changed); 2 refused before any change or audit; 3 refused by a rule (audited); 4 invalid input (audited). |

**In Compose: the job `clinical-platform-recovery`** (profile `ops`; it holds only the owner DSN secret `clinical_bootstrap_dsn` and is on the `db` network only; it is not the custodian job). The same command line, after the same two steps:

```sh
docker compose -f docker-compose.clinical.yml --env-file .env.clinical --profile ops run --rm clinical-platform-recovery \
    --email custodian1@example.org --operating-context "Recovery of custodian 1: <who runs this>, <host>, <why>, change ticket <ID>" \
    --hospital-authoriser "<name of the hospital representative>" --hospital-authorisation-reference "<ticket/letter number>" \
    --geper-security-verifier "<name of the GEPER Security verifier>" --geper-security-verification-reference "<record number>" --yes
```

Run it in the foreground; the code is printed once to standard error. **Exercised under Docker on the final tree: 57 PASS, 0 FAIL** (refusals, the real run, activation with the new code, audit rows, the code in no log): `COMPOSE_DEPLOYMENT_INSTRUCTIONS.md` section 4.2. The drill proves the mechanism, not the identities: see the next paragraph.

**What the record is, and where to keep it.** The audit row is the machine record; the two references point at the human records (the hospital's written
authorisation and GEPER Security's verification note). Keep both in the change record of the deployment (the same place as the custodians' appointment, X7), for as
long as the audit trail itself is kept, and note the audit `log_id` in them. Review these rows at the next audit review.

**What software cannot do, plainly.** It cannot verify that a typed name is really an authorised hospital representative or really an independent GEPER Security
person, or that a reference points at a real record. The command **records** two separately named attestations and **refuses** the obvious failures (a missing role or
reference, one name in both slots); the verification is the human procedure above. And whoever holds the database owner credential can already act as the root of
trust of this plane (like the provisioning CLI, D8): this command is audited, **not preventable by software**.

---

## 5. Right after the bootstrap: add a third support admin (finding F-2)

With **only two** `support_admin`s, if one loses their authenticator the other can *request* recovery but nobody can *approve* it (the approver must differ from the
requester and from the operator), and proposing a further admin needs two. **Do this while both custodians are active.**

1. Custodian 1 proposes (the body carries a fresh code):

```sh
curl -sS -b "$JAR" -X POST "$PLATFORM_URL/platform/operators" -H 'Content-Type: application/json' -d @- <<'JSON'
{"email": "operator3@example.org", "display_name": "Operator Three", "role": "support_admin", "totp_code": "<totp>"}
JSON
```

   `201 {"operator_id": "...", "status": "pending_activation"}`. **No activation code exists yet.**
2. Custodian 2 approves (must be a different `support_admin`): `POST /platform/operators/{operator_id}/approval` with `{"totp_code": "<totp>"}`, `204`.
3. An admin **other than the proposer** issues the activation code (returned once, 24 hours): `POST /platform/operators/{operator_id}/activation-code` with
   `{"totp_code": "<totp>"}`, `201 {"operator_id", "expires_at", "activation_code"}`. Hand it to **the new person themselves**: whoever issues the code holds it
   until then. Since ONB-55 the application refuses the proposer (`403 {"detail": "two_person_rule"}`, after the fresh authenticator code, nothing changed); the
   approver or any other `support_admin` issues it. This is an APPLICATION rule: migration 0024's database function does not check it (the migration is frozen), and
   the refusal itself is not an audit row; the `platform_operator_approved` row names `proposed_by` and the `platform_operator_activation_reissued` row names the issuer,
   so a proposer who nevertheless obtained a code by another route is visible after the fact. The bootstrap CLI prints this next step beside the first code (ONB-42).
4. The new operator activates exactly as in section 4.3, with their own e-mail.

Ordinary (non-admin) operators are added the same way with `"role": "operator"`. `GET /platform/operators` lists everyone (status, role, whether a factor is enrolled,
whether an activation code is open, lock state; never a credential).

---

## 6. Login, session and password

```sh
curl -sS -i -c "$JAR" -X POST "$PLATFORM_URL/platform/auth/login" -H 'Content-Type: application/json' -d @- <<'JSON'
{"email": "operator@example.org", "password": "<password>", "totp_code": "<totp or an unused backup code>"}
JSON
```

| Outcome | Meaning |
|---|---|
| `204` + `Set-Cookie: __Host-platform_session` | logged in |
| `401 {"detail":"Authentication failed."}` | **every** failure: unknown e-mail, wrong password, wrong or replayed code, locked, disabled, not yet active. Same body, same cost (one bcrypt check). |
| `403 {"detail":"second_factor_enrolment_required"}` | password right, but a recovery cleared the authenticator: finish activation with the new activation code (section 8) |
| `429` | more than 10 attempts per minute from this source (per process; applies to login and the two activate routes) |

* Limits: 5 failures lock the operator for 30 minutes; absolute session 8 hours; idle 15 minutes (any authenticated request resets the idle clock); at most 20 live
  sessions per operator; the database mints at most 120 sessions a minute overall (`429 too_many_requests`). The cookie has no `Max-Age` (a browser session cookie).
* `GET /platform/auth/me` returns `{operator_id, email, display_name, role}`. `POST /platform/auth/logout` ends exactly this session (`204`, cookie cleared).
* Change your own password: `POST /platform/auth/password` with `{"current_password", "new_password"}`, `200 {"sessions_terminated": n}`: your **other** sessions end. A wrong
  current password counts toward the lock-out.
* Backup codes are accepted at login only (not at a step-up). A used code is gone; ask an `support_admin` to start MFA recovery before you run out.

---

## 7. Registering a hospital and inviting its first administrator

### 7.1 Register (a support admin; no step-up)

```sh
curl -sS -b "$JAR" -X POST "$PLATFORM_URL/platform/organisations" -H 'Content-Type: application/json' -d @- <<'JSON'
{"name": "St Example Hospital", "org_code": "st-example", "city": "Exampleton", "country": "GB",
 "authorised_contact": {"name": "A. Contact", "email": "contact@example.org"},
 "deployment": {"label": "site-1"}}
JSON
```

`201` with the full organisation record, `status: "pending"` (no staff, no administrator; the database holds it as disabled until its first administrator activates).
`org_code` is optional (3 to 64 characters, lower-case letters, digits and single hyphens; generated if absent) and **immutable**. Name or code already in use: `409
organisation_name_in_use` / `organisation_code_in_use` (name uniqueness is enforced only among platform-registered hospitals, case-insensitively). The registering operator is recorded by
the database. Only operators can set the authorised contact and deployment fields (a hospital Administrator may later edit only address, phone, general e-mail, external reference).

Read: `GET /platform/organisations?q=&status=&limit=&offset=` and `GET /platform/organisations/{org_id}` (profile, status and the state of the initial-administrator
invitation; **never staff or patients**). Edit: `PATCH /platform/organisations/{org_id}` with the changed fields and the `expected_updated_at` you read; a stale value is `409
stale_organisation`; a patch that changes nothing writes nothing.

### 7.2 Invite the initial administrator (needs a fresh code)

```sh
curl -sS -b "$JAR" -X POST "$PLATFORM_URL/platform/organisations/$ORG_ID/initial-administrator-invitations" -H 'Content-Type: application/json' -d @- <<'JSON'
{"email": "first.admin@example.org", "expires_in_hours": 72, "totp_code": "<totp>"}
JSON
```

`201 {"invitation_id", "expires_at", "activation_token"}`. The **activation token (43 URL-safe characters, 256 bits) is in this response only, once.** It is not stored
(only its SHA-256), not logged, not audited, and no route returns it again. Default lifetime 72 hours (`expires_in_hours` 1 to 336). Conditions: the hospital is not suspended
and has no active Administrator (`409 organisation_has_administrator`), the address is not already an account there (`409 user_email_in_use`), no invitation for that address is
pending (`409 invitation_already_pending`).

**Delivery is handover (D2, CONFIRMED).** There is no mail channel in the repository. Give the token to the hospital's authorised contact **out of band**, on a different
channel from anything else, and record in your ticket who received it and when. The hospital's first administrator opens the **tenant** API, not this service:
`POST /auth/activate/inspect`, then `/begin`, then `/complete` with the token in the JSON body (documented in `docs/review/ONBOARDING_DESIGN.md`, "WP4 tenant HTTP contract"). They
choose their own password and enrol their own authenticator; the roles come from the invitation row, never from the request; on success the hospital becomes `active`. If a UI builds a
link, the token belongs in the URL **fragment** (never a path or query).

**The residual you must understand (design 2d).** While you hold the token you *could* activate that account yourself before the hospital's contact does. Software does not prevent
it in handover mode. It is detectable: the acceptance is audited with address and user agent (readable by the hospital's Auditor, not by the platform audit route), the invitation
shows `status: accepted` with `accepted_at`, and the hospital sees an Administrator it did not expect. Mitigations in place: single use, short expiry, the authorised contact in the
profile. Do not open the activation page yourself; do not keep the token; hand it over and discard it. An optional mail adapter would remove this residual; none is built.

### 7.3 Follow up: list, revoke, resend

* `GET /platform/organisations/{org_id}/initial-administrator-invitations`: `state` (`pending`, `accepted`, `revoked`, `expired`), `created_at`, `expires_at`, `last_sent_at`, `resend_count`,
  `accepted_at`, `revoked_at`, `created_by_operator_email`. **Never a token or hash.**
* Revoke a pending invitation (no step-up): `POST .../initial-administrator-invitations/{invitation_id}/revocation`, `204`; `409 invitation_not_open` if it is already accepted, revoked or expired.
* Resend = **rotate**: `POST .../{invitation_id}/resend` with `{"expires_in_hours": 72, "totp_code": "<totp>"}` returns a **new** token once and the old one stops working at once. Also revives an
  expired, unaccepted invitation. `409 invitation_not_open` (accepted or revoked) or `organisation_suspended`.
* An address that has an unaccepted, expired invitation is released by the next invite or resend for that hospital.

### 7.4 Suspend and reactivate (D4, CONFIRMED)

* **Suspend** (one operator, a reason, a fresh code): `POST /platform/organisations/{org_id}/suspension` with `{"reason": "<1 to 500 characters>", "totp_code": "<totp>"}`. `200 {"sessions_terminated": n}`:
  **every live staff and patient session of that hospital ends in the same transaction**; the hospital cannot start a new one (a trigger refuses it). `409 organisation_status_unchanged` if already suspended.
  Invitations of a suspended hospital cannot be activated.
* **Reactivate takes two operators.** Operator A: `POST .../reactivation-requests` with `{"reason", "totp_code"}` (`204`; `409 organisation_not_suspended`). Operator B, a **different** operator, within 72 hours:
  `POST .../reactivation` with `{"reason", "totp_code"}` returns the organisation: `active` if it has an active Administrator, otherwise back to `pending`. Without a request, `403 reactivation_needs_request`;
  same operator, `403 two_person_rule`.
* Only an operator can reactivate: the database refuses every tenant role the transition of a non-active hospital to `active`.

---

## 8. MFA recovery of an operator (D-09 two custodians; decision D3)

For an operator who lost their authenticator **and** backup codes. Two distinct `support_admin`s, neither of them the operator concerned, each verify the person's identity
independently and record how. The person must be `active`, and cannot start their own recovery.

1. Custodian 1 (`support_admin`): `POST /platform/operators/{operator_id}/mfa-recovery/request` with `{"method", "reference", "verified_by", "totp_code"}`;
   `method` is `in_person_id_check`, `video_id_check` or `hospital_hr_confirmation`; `reference` (at most 200 characters) is a ticket or case id, **not** a secret or a document;
   `verified_by` (at most 120 characters) is who verified. `204`. The request stays open for **24 hours**.
2. Custodian 2, a **different** `support_admin`, **independently verifies the identity** and calls `POST .../mfa-recovery/approval` with the same four fields. `201 {"operator_id", "expires_at", "activation_code"}`:
   the code is shown once to custodian 2. The operator's authenticator, backup codes and **all their sessions are gone**.
3. Custodian 2 hands the code to the person, out of band. The person logs in with the password (they get `403 second_factor_enrolment_required`), then calls `activate/begin` and `activate/complete` as in section 4.3 with the
   same e-mail, the new code and a (possibly new) password, and enrols a new authenticator.

Both acts are audited (`platform_mfa_recovery_requested`, `platform_mfa_recovery_approved`) with the attestation. **Software cannot check that the two custodians are two different people or that either verified anything**; that is your procedure to adopt and record.
With only two admins this procedure cannot complete for one of them (section 5).

---

## 9. Operator offboarding and disabling

An `support_admin` (never the person themselves) calls `POST /platform/operators/{operator_id}/disabled` with `{"disabled": true, "reason": "<1 to 500 characters>", "totp_code": "<totp>"}`.
`200 {"sessions_terminated": n}`: the operator's sessions end at once; login now returns the generic 401 (the cause is audited as `operator_disabled`). `{"disabled": false}` re-enables (back to `active`, or
`pending_activation` if they never activated). There is no delete route: the rows and the audit trail stay.

Also, outside the software: remove their network path (VPN or bastion), and have them removed from the custodian list and from any key-share custody role. If a credential may be compromised, **disable first, investigate after**.
Keep at least **three** active `support_admin`s so that approvals and recoveries stay possible when one leaves. Disabling one of the two bootstrap custodians does **not** reopen the bootstrap.

---

## 10. Reading the audit trail

`GET /platform/audit?action=&org_id=&before_log_id=&limit=` (every role, the viewer included; `limit` 1 to 500, default 100; newest first). Each item: `log_id`, `org_id`, `user_id` (the operator id; null for bootstrap and
for failed logins), `timestamp`, `actor_role`, `action`, `resource_type`, `resource_id`, `outcome`, `details`, `ip_address`, `operator_email`. The next page: pass the returned `next_before_log_id` as `before_log_id`.

```sh
curl -sS -b "$JAR" "$PLATFORM_URL/platform/audit?action=organisation_suspended&limit=20"
```

You see **only operator-origin rows** (`PlatformOperator`, `PlatformBootstrap`), by a database row policy. Actions recorded include: `platform_operator_bootstrapped`, `platform_bootstrap_code_reissued` and `platform_bootstrap_reissue_refused` (section 4.4), `platform_operator_activated`, `platform_operator_activation_reissued`,
`platform_operator_proposed`, `platform_operator_approved`, `platform_operator_disabled`, `platform_operator_enabled`, `platform_mfa_recovery_requested`, `platform_mfa_recovery_approved`, `platform_password_changed`,
`platform_session_minted`, `platform_session_ended`, `platform_login_failed` (outcome `denied`, reason in details), `organisation_registered`, `organisation_profile_updated`, `organisation_suspended`,
`organisation_reactivation_requested`, `organisation_reactivated`, `initial_administrator_invited`, `invitation_resent`, `invitation_revoked`. You do **not** see hospital-side rows (an administrator's invitations, activations,
role grants) and you do not see the break-glass CLI's row (below).

---

## 11. Break-glass provisioning by CLI (`clinical.provision`, decision D8) and its NULL-actor audit exception

The older operator CLI still exists. D8 (CONFIRMED by the founder): **keep it as documented break-glass until the first hospital has been onboarded through the platform plane, then retire it by founder instruction.**
Use it only when the platform plane is not available (for example a hospital-on-premises deployment without the `platform` profile, or the platform service is down).

```sh
docker compose -f docker-compose.clinical.yml --env-file .env.clinical run --rm clinical-provision \
    --org-name "NAME" --admin-email admin@example.org \
    --operating-context "who is doing this, why, ticket" --yes
```

| Fact | Detail (code: `clinical/provision.py`) |
|---|---|
| Connects as | `clinical_app` (`CLINICAL_DSN`), INSERT-only on four tables |
| Output | stdout `org_id=<uuid>` (the value the tenant login needs); stderr `enrolment_code=...` once, valid 24 hours |
| Password | the first administrator's password is the content of `secrets/clinical_first_admin_password` (or `CLINICAL_FIRST_ADMIN_PASSWORD`, or an interactive prompt). **The operator holds it**; delete the file after use. |
| Result | the organisation is created **active** at once with an `Administrator` whose password you know and who must still enrol a second factor with the code |
| Exit codes | 1 DSN not set or cancelled; 2 a refusal with a safe message (bad input, schema not at the expected version); 3 failed (see the audit `_failed` row) |
| **Audit exception** | one `organisation_provisioned` row with **no user id and no actor role** (an INSERT-only role has no principal). The only record of who ran it is the `--operating-context` you type plus the OS user and host. The platform audit route does **not** return it. |
| Channel | the organisation's `registration_channel` stays `legacy` (the code does not set `provision_cli`) |

This is the one remaining act on the platform with a NULL actor. Record who ran it, why and the ticket in your change record at the time. It cannot add an administrator to an existing organisation.

---

## 12. Troubleshooting

| Symptom | Likely cause |
|---|---|
| Every request is `401` even with a good login | cookie not sent: not https, or a different host name than the one that set it (`__Host-`, host-only, `Path=/`); session idle over 15 minutes; operator disabled |
| `403 forbidden_origin` on a POST | a browser sent `Sec-Fetch-Site` other than same-origin, or an `Origin` that is not the host the request went to; behind a proxy that rewrites `Host`, add the origin to `CLINICAL_PLATFORM_ALLOWED_ORIGINS` |
| `403 step_up_failed` | missing, wrong, replayed or locked-out code; wait for the next code (do not reuse the login's code) |
| Login `429` | per-source throttle; wait the `Retry-After` seconds |
| `/readyz` 503 `dsn_not_configured`, `database_unreachable`, `schema_*`, `totp_key_custody_misconfigured`, `trusted_proxies_invalid` | the named check; `detail` never carries a DSN or a row |
| Every call answers 401 and `/readyz` says `database_unreachable` | for an unauthenticated caller a missing platform DSN or an unreachable database is the same generic 401 (no status oracle); `/readyz` reports it by name |
| `409 stale_organisation` | someone changed the hospital since you read it; read again and resend `expected_updated_at` |
| `403 reactivation_needs_request` / `two_person_rule` | the request is missing, older than 72 hours, or made by you |

---

## 13. Support tickets (migration 0049)

A hospital Administrator raises a ticket through the hospital API (`/admin/support/*`; settings in `docs/CLINICAL_DEPLOYMENT.md`). Every role reads
any hospital's tickets here; who may reply, change a status, assign, close or reopen is the table in section 1.1 (migration 0054). No step-up code is needed. The routes need the
platform session (`POST /platform/auth/login`, section 6). The platform role has no table privilege on the support tables. It reaches them only through the
`platform_support_*` database functions, and those return support tickets and nothing else.

| Method and path | Body | Answer |
|---|---|---|
| `GET /platform/support/tickets?status=&org_id=&assigned_to=&unassigned=&limit=&offset=` | | `200 {tickets: [summary]}`, every hospital, newest change first (`limit` 1 to 200, default 50) |
| `GET /platform/support/assignees` | | `200 {assignees: [{operator_id, display_name, role}]}`, the active team members who work tickets (never a viewer) |
| `GET /platform/support/tickets/{ticket_id}` | | `200` the ticket and its whole thread |
| `GET /platform/support/tickets/{ticket_id}/attachment` | | `200` the file, as a download |
| `POST /platform/support/tickets/{ticket_id}/assignment` | `{"assignee_id": "<operator id>" or null}` | `200` the ticket |
| `POST /platform/support/tickets/{ticket_id}/replies` | `{"body": "<1 to 10000 characters>"}` | `200` the ticket |
| `POST /platform/support/tickets/{ticket_id}/status` | `{"status": "open" / "in_progress" / "waiting_on_hospital" / "resolved" / "closed"}` | `200` the ticket |

* A summary has `ticket_id`, `reference`, `org_id`, `organisation_name`, `subject`, `category`, `priority`, `status`,
  `created_by_name`, the times, `assigned_operator_id`, `assigned_name`, `has_attachment` and `reply_count`. The full ticket adds
  `description`, `assigned_at`, `attachment` and `messages` (each with `author_kind`, `author_operator_id` and `author_name`).
* The hospital sees your replies and status changes as "GEPER support (your display name)".
* Set `waiting_on_hospital` when you need something from the hospital. Their reply moves the ticket back to you. Use `resolved`
  when it is fixed. The hospital can close it or reopen it within 14 days. You can set any status, `closed` included. A closed
  ticket takes no replies until it is reopened.
* Refusals: `401` with no valid session; `404` for an unknown ticket, or an attachment the ticket does not have;
  `409 support_ticket_closed`, `support_status_unchanged` or `support_assignment_unchanged`; `422 invalid_support_status`,
  `invalid_support_reply`, `invalid_assignee` (not an active operator), or a malformed body or id.
* Audit (in the hospital's trail and in `GET /platform/audit`, actor role `PlatformOperator`): `support_ticket_viewed`,
  `support_attachment_read`, `support_ticket_assigned`, `support_ticket_replied` and `support_ticket_status_changed`. The list is not
  audited because it shows subjects only. No subject, description, reply or file name is written to the audit log.
* Ask hospitals not to send patient data. If a ticket holds some, do not copy it anywhere else. Reply asking them to remove it from
  future messages, and record it under your incident process.

### 13.0 Support access: what the hospital lets you see, and for how long

GEPER support has NO standing access to any hospital. When a ticket needs it, the hospital's Administrator presses "Allow support
access" on that one ticket (`POST /admin/support/tickets/{ticket_id}/access`, with `{"hours": 1 to 24}` or nothing for
`CLINICAL_SUPPORT_ACCESS_HOURS`, default 4). While that grant is live you may READ three things of that hospital only:

| Request | Answer |
|---|---|
| `GET /platform/support/tickets/{ticket_id}/access/settings` | the hospital's profile: name, code, status, time zone, address, general email, deployment label and notes |
| `GET /platform/support/tickets/{ticket_id}/access/users` | each staff account: email, name, roles, disabled, locked, failed sign-ins, MFA enrolled, password reset due; never a password hash, authenticator secret or backup code |
| `GET /platform/support/tickets/{ticket_id}/access/errors?days=1-30&limit=1-500` | its failed and refused actions (default the last 7 days, 100 rows): when, which action, which kind of record, the outcome and the role; never the record's id, the details or the address |

* Patient records, reports, samples, orders and results are never reachable this way. The functions behind these three reads cannot
  name those tables, and the platform role holds no privilege on them; tests pin both.
* These three reads change nothing. The few fixes you may make when the hospital allows "read and fix" are in section 13.0a; for
  anything else, tell the Administrator what to do in a reply.
* Without a live grant each read is `403 support_access_not_granted`. The grant ends at its expiry, when the Administrator presses "End
  access" (`POST /admin/support/tickets/{ticket_id}/access/revoke`), or when the ticket is closed by either side. The ticket shows the
  live grant as `support_access` (who granted it, when, until when).
* A grant is only possible while the ticket is `open`, `in_progress` or `waiting_on_hospital`, one at a time.
* Audit: each read writes `support_access_settings_read`, `support_access_users_read` or `support_access_errors_read` to THAT
  hospital's trail with the ticket, the grant and you as the actor. The hospital's own `support_access_granted` and
  `support_access_revoked` rows record who allowed and ended it.
* The onboarding powers operators already had (registering hospitals, suspending, MFA recovery of operators) are unchanged by this;
  support access adds read-only views and nothing else.

### 13.0a Safe fixes, when the hospital allows "read and fix" (migration 0053)

When granting access the Administrator chooses **read only** (the default, everything above) or **read and fix**
(`{"allow_actions": true}` on the same grant request). The ticket shows the choice as `support_access.allows_actions`. With read and fix,
and only while that grant is live, you may make three fixes on THAT hospital. Each needs a fresh authenticator code in the body
(`totp_code`, as for the other sensitive acts in section 6):

| Request | Body | What it does |
|---|---|---|
| `POST /platform/support/tickets/{ticket_id}/actions/unlock` | `{"staff_account_id", "totp_code"}` | clears a staff account's failed sign-ins and lock; its password, sessions, roles and second factor are untouched |
| `POST /platform/support/tickets/{ticket_id}/actions/reset-sign-in` | `{"staff_account_id", "totp_code"}` | ends every session of that person, clears the lock, and emails THEM a one-time link (24 hours) to set their own password; you see only the address it went to |
| `POST /platform/support/tickets/{ticket_id}/actions/setting` | `{"setting", "value", "totp_code"}` | changes one of `address_line1`, `address_line2`, `city`, `region`, `postal_code`, `country`; `null` clears it |

* You never see or set a password, and you never see the reset link: it goes only to the person's own address on file, and the
  database keeps only its SHA-256. Their authenticator is unchanged, so they still need it to sign in.
* A reset is refused for an account holding the Administrator role, the Administrator who granted the access, a disabled account and a
  system account (`403 support_action_target_not_allowed`). Administrators reset each other.
* A reset needs outgoing mail (the SMTP settings) and `CLINICAL_STAFF_SIGN_IN_RESET_URL` (the staff portal's page that finishes a reset)
  on the platform service; without them it is `409 support_reset_needs_mail` and nothing changes. Ask the Administrator to reset instead.
* No other setting can be changed: not the name, code, status, contact phone or email, the authorised contact, deployment fields,
  second-factor rules, the staff network allow-list or retention (`422 field_not_editable`). No role, no account creation or
  disabling, and nothing clinical: patients, orders, samples, reports and sign-off are not reachable, and tests pin that the functions
  behind these routes cannot name those tables.
* Refusals: `403 support_access_not_granted` (no live grant), `403 support_actions_not_allowed` (the grant is read only),
  `403 step_up_failed` (missing, wrong or reused code), `404` (no such ticket, or no such staff account at that hospital),
  `409 support_action_unchanged` (nothing to fix: the account is not locked, or the setting already has that value),
  `409 organisation_not_active`.
* The fixes stop the moment the grant ends: at its expiry, on "End access", or when the ticket is closed. To change read only to read
  and fix, the Administrator ends the grant and grants again; nobody can widen a grant after it was made.
* Every fix writes `support_action_staff_unlocked`, `support_action_sign_in_reset` or `support_action_setting_changed` to THAT hospital's
  trail with the ticket, the grant and you as the actor, and shows on the ticket's `support_actions` list (the hospital sees it as
  "GEPER support (your display name)"). The Administrator who raised the ticket and GEPER support are both emailed.
* Hospitals on their own servers cannot grant support access, so these fixes exist only on GEPER's shared servers.

### 13.1 The first support staff, the sender address and the console's address

GEPER support staff are platform operators: whoever works tickets signs in here like any operator, in one of the four roles of section
1.1, and there is no separate support account type. For the first phase GEPER support is one person, Kislay (`dev@geper.in`). That account is the FIRST bootstrap operator
(section 4), created by the person themself, so no password ever exists anywhere but in their head:

    docker compose -f docker-compose.clinical.yml --env-file .env.clinical --profile platform --profile ops run --rm clinical-platform-bootstrap \
        --email dev@geper.in --display-name "Kislay" --operating-context "First GEPER support operator, <where you run this from>" --yes

Then activate it with the printed code (`POST /platform/auth/activate/begin` and `/complete`) and choose the password and
authenticator. Nothing in the code or the migrations creates this account: an account written into the repository would be one
whose first password someone else knew. The bootstrap stays open for ONE more operator, the second custodian; until a second
`support_admin` exists, nobody can approve a new operator (a proposal and its approval need two different people, sections 4 and 5), so add the second custodian
before the team grows.

* The support emails come from `CLINICAL_SUPPORT_MAIL_FROM`, by default the support address `support@geper.in`, never from the
  hospital Administrator's account. The SMTP account (`CLINICAL_SMTP_USER`) must be allowed to send as that address.
* Put GEPER's support console on its own host name, for example `https://support.geper.in`, and set `CLINICAL_SUPPORT_CONSOLE_URL`
  to it so the emails link there. It is GEPER's app, separate from the hospital's staff console (`CLINICAL_STAFF_CONSOLE_URL`).

### 13.2 Soma in the support console

On a ticket, Soma can help the person working it. It never sends anything: every reply still goes out only when an operator presses Send reply.

- **Summary** (`POST /platform/support/tickets/{id}/soma/summary`): a few sentences on what the hospital needs, what has been said and what the ticket waits on.
- **Similar solved tickets** (`GET /platform/support/tickets/{id}/soma/similar`): up to three resolved or closed tickets whose subject shares words with this one. Only their reference, subject and status are shown; open one to see how it was answered.
- **Draft reply** (`POST /platform/support/tickets/{id}/soma/reply-draft`): a draft built ONLY from help notes in `soma-chatbot/knowledge/geper-help/` (mounted read-only into the platform service at `SUPPORT_HELP_NOTES_DIR`) marked `status: approved`, naming the notes it used. With no approved note that fits, Soma says so and drafts nothing. Draft notes are never used, because a reply goes to a hospital.

Ticket text has anything that looks like patient data (names after a title, MRNs, dates, long numbers) and email addresses taken out before Soma's model sees it, and hospital and staff names are never sent to the model. Opening a ticket for Soma writes the usual audit row.

The model is GEPER's own Soma model (Gemma on Ollama). Set `SUPPORT_SOMA_OLLAMA_URL` on the platform service to its address, on the same machine (`http://127.0.0.1:11434`) or over https, and `SUPPORT_SOMA_MODEL` if it is not `soma-1:latest`. With no address, Soma still works without the model: the summary is put together from the ticket's own words and the draft quotes the best approved help note.

### 13.3 Search, response-time targets, internal notes and metrics (migration 0057)

- **Search** (`GET /platform/support/tickets?q=...`): plain text, case-insensitive, at most 200 characters, matched against the subject, the description, the replies, the internal notes, the hospital's name and the reference (`GS-1A2B3C4D`, or its first characters). `%` and `_` are ordinary characters. `sla=overdue|due_soon|at_risk` keeps the tickets past, or close to, their target.
- **Response-time targets**: every ticket in the list carries `sla`: the stage (`first_response` until GEPER has replied, then `resolution`, `done` once resolved or closed), the time it is due and its state: `on_track`, `due_soon` (a quarter of the target or less is left), `overdue`, `paused` (waiting on the hospital: not counted against GEPER), `met` or `missed` (a solved ticket, against the resolution target), `none` (no target). The targets are minutes from when the ticket was raised, on the clock, every day: `CLINICAL_SUPPORT_SLA_TARGETS` on the platform service (`docs/CLINICAL_DEPLOYMENT.md`), shown by `GET /platform/support/sla-targets`.
- **Internal notes** (`GET` and `POST /platform/support/tickets/{id}/notes`): GEPER's own working notes on a ticket. Every support role reads them; agents, leads and admins add them; nobody edits or deletes one. They are never shown to the hospital, never emailed and never put in an offline reply file: no hospital role holds any privilege on the table and the ticket view the emails and reply files are built from does not include them. The audit row names the ticket, never the note's text.
- **Metrics** (`GET /platform/support/metrics?days=30`, 1 to 365): tickets raised and solved in the period, the median minutes to GEPER's first reply and to solving, how many met each target, and right now the open tickets by status, priority, hospital and assignee, unassigned, overdue and due soon. Aggregates only.
- **Help notes for review** (`GET /platform/support/help-notes`): every note in `SUPPORT_HELP_NOTES_DIR` with its status, so a support admin can read the drafts. Read only: a note is approved by a reviewed change to its `status:` line in the repository, never from the console.
