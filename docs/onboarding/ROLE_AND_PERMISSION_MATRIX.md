# Role and permission matrix

Who may do what in the GEPER clinical services, **derived from the code** rather than written by hand: `scripts/compose_validation/generate_role_permission_matrix.py` imports the real FastAPI applications (`clinical.app`, `clinical.platform_app`), walks every served route, reads the route's authentication dependency, parses the handler to find the `DataAccess` methods it calls, and parses `clinical/data_access.py` for the role gates, step-up checks and separation-of-duty checks those methods run (following calls to other `self._...` helpers). The tables in the generated block below are its output, unedited.

**Reading it correctly.** The derivation is *static*. It reports what the source requires, not what a deployed instance has been observed to enforce; the observed enforcement is the cross-organisation and separation scenarios of the Docker run (`TENANT_ISOLATION_EVIDENCE.md`, checks `E.*` and `F.*`). A rule that depends on data (for example "the preparer of this report cannot approve it") appears as a **flag** on the method, not as a role. A cell `?` is a gate whose role the static reader could not resolve. **No independent assessment, DBA review or hospital approval of this matrix exists.**

Regenerate with the clinical virtual environment (the tool imports the applications; no database is needed):

```bash
PYTHONPATH=. python3 scripts/compose_validation/generate_role_permission_matrix.py --update-doc docs/onboarding/ROLE_AND_PERMISSION_MATRIX.md
PYTHONPATH=. python3 scripts/compose_validation/generate_role_permission_matrix.py --check-isolation-coverage   # every id-carrying tenant route is in the Docker isolation scenario
```

---

## 1. The roles

| Role | Held by | What it is for (from the code's gates) |
|---|---|---|
| `Administrator` | a hospital's staff administrator | users, invitations, roles, unlock, MFA enrolment and two-custodian recovery, the organisation profile, the test catalogue, patient portal logins, retention, retraction of a report (`/admin/reports/{id}/retraction` is gated to `Approver`, see the table). **Not** in any patient, order, consent or sample read list: administering the staff does not give access to clinical data. |
| `Orderer` | the ordering clinician | register a patient, record and withdraw consent, create, place and cancel orders; read patients, consents, orders |
| `Lab technician` | the bench | receive a sample, record QC, record the run and VCF; read orders and samples |
| `Interpreter` | the interpreting clinician | interpretations, create a report, claims, submit a report for review |
| `Approver` | the reviewer who signs off | approve, return, release, retract, amend, finalise a report; resolve disagreements; **never their own work** |
| `Auditor` | internal audit | read the organisation's audit trail (`GET /admin/audit`); read orders, consents and samples |
| `Legal and Privacy` | the privacy officer | legal holds on reports (two-person release) |
| `System` | machine accounts only | never assignable through the API; invitations refuse it |
| Platform `support_admin` / `support_lead` / `support_agent` / `support_viewer` (before migration 0054: `operator` / `operator_admin`) | GEPER platform staff | **not tenant roles.** They live in the platform service's own tables, cookie and database role and hold no tenant privilege (below) |

## 2. Separation of duties and self-protection rules

| Rule | Where enforced | Observed over HTTP in the Docker run |
|---|---|---|
| An Interpreter cannot approve; an Administrator cannot approve | role gate in `_approve_report` (`Approver`) | `E.1`, `E.2` |
| **The preparer of a report cannot approve it**, nor can any author of a claim on it, even when the same person also holds `Approver` | `_require_approver_is_not_the_preparer` (application level; no database trigger) | `E.3` (403, report untouched), then `E.4` (a separately invited Approver approves) |
| An Administrator cannot grant **themselves** `Approver`, with or without a fresh code | `SelfRoleGrantError` in `assign_role`; and, as a database backstop, the trigger `trg_role_assignments_no_self_approver` on `role_assignments`, which refuses an Approver self-assignment made **by an application role** (`clinical_web`, `_worker`, `_auth`, `_app`, `_platform`; not by every writer, because many test fixtures insert as the owner: migration 0024, WP1 deviation 7) | `E.5`, `E.6` |
| Granting `Approver` needs a basis **and** the Administrator's own fresh authenticator code (D5), both for the role route and for an invitation that proposes it | `assign_role_confirmed`, the invitation function | `D.2`, `D.20`, `E.7`, `E.8` |
| **Granting `Administrator` to anyone needs a fresh code** (D5, CONFIRMED by the founder 2026-11-29, WP9), both for the role route and for an invitation whose `roles` include it; the plain `assign_role` cannot grant it at all | `assign_role_confirmed` (the one path), `assign_role` (refuses), the invitation function | `test_onb_stepup_admin_grant_*` |
| Revoking `Administrator` needs a fresh code (D5); the **last active Administrator** can be neither stripped nor deactivated (D6) | `revoke_role_confirmed`, `LastAdministratorError` | `D.28`-`D.30` |
| Changing the organisation's `phone` or `general_email` needs a fresh code (D5); the name, code, status, authorised contact and deployment metadata are operator-only | `update_organisation_profile`, the SQL allow-list | `F.P.4`-`F.P.6` |
| No role can be assigned or revoked across organisations | the organisation is the session's; a composite foreign key `(org_id, user_id)` on `role_assignments` | `E.9` |
| An invitation carries the roles; the invitee cannot add any; `System` cannot be invited | `auth_invitation_activate` reads the invitation row | `D.7`, `E.10`-`E.13` |
| A platform operator can never hold a tenant role and cannot read tenant tables | the `clinical_platform` role has no privilege on them; no function inserts a role assignment for an operator | `A.26`-`A.29` |
| Reactivating a suspended hospital needs two **different** operators | `platform_reactivate_organisation` | `G.11`-`G.14` |

Known gaps in these rules (no database backstop for the preparer-cannot-approve rule, the `Legal and Privacy` two-person path not exercised over HTTP, and the report-creation routes that do not exist) are in `TENANT_PLANE_KNOWN_LIMITATIONS.md`.

## 3. Step-up acts (D5), in one place

| Act | Route |
|---|---|
| grant `Approver` | `POST /admin/users/{id}/roles`; `POST /admin/invitations` with `Approver` in `roles` |
| grant `Administrator` (WP9) | `POST /admin/users/{id}/roles` with `"role":"Administrator"`; `POST /admin/invitations` with `Administrator` in `roles` |
| revoke `Administrator` | `DELETE /admin/users/{id}/roles/Administrator` |
| password-reset invitation | `POST /admin/users/{id}/password-reset-invitation` |
| resend of a password-reset invitation, or of one that proposes `Administrator` (WP9) | `POST /admin/invitations/{id}/resend` (the code is required only for those; an ordinary resend needs none) |
| change `phone` or `general_email` | `PATCH /admin/organisation` |
| every change of the retention policy (ONB-53, option C) | `PUT /admin/organisation/retention-policy` (always; bound to the exact values; see `ONB53_RETENTION_POLICY_ROUTES.md`) |
| MFA recovery request and approval | `POST /admin/users/{id}/mfa-recovery/request` and `/approve` |
| every platform operator act with a wide blast radius | suspension, reactivation request and approval, invitation and resend, every `support_admin` act (`ORGANISATION_MANAGEMENT_API.md`) |

## 4. Generated tables

<!-- BEGIN GENERATED: role matrix -->

### Tenant service: every route, its authentication class, the data-layer methods it calls and the roles those methods require

Derived from `clinical.app` (241 method+path pairs) by `scripts/compose_validation/generate_role_permission_matrix.py`. `X` = the role is required (alone, or together with others listed); `x` = the role is one of several accepted by an any-of gate; `any` = a live staff session is enough (the handler calls no role-gated method, so it acts only on the caller's own account or organisation); `?` = a gate whose role the static reader could not resolve; blank = not accepted. `step-up` = the act needs a fresh authenticator code (D5). `flags` = separation-of-duty or self-protection rules the method enforces.

| Method | Path | Auth class | Orderer | Lab tech | Interpreter | Approver | Administrator | Auditor | Legal & Privacy | System | step-up | flags |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| GET | `/` | none |  |  |  |  |  |  |  |  |  |  |
| GET | `/admin/activity` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/admin/audit` | staff session |  |  |  |  |  | X |  |  |  |  |
| GET | `/admin/computers` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/computers` | staff session |  |  |  |  | X |  |  |  | yes |  |
| POST | `/admin/computers/this` | staff session |  |  |  |  | X |  |  |  | yes |  |
| POST | `/admin/computers/{computer_id}/remove` | staff session |  |  |  |  | X |  |  |  | yes |  |
| GET | `/admin/data-contact` | staff session |  |  |  |  | x | x | x |  |  |  |
| PUT | `/admin/data-contact` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/data-principal-requests/{request_id}/erasure-approval` | staff session |  |  |  |  | x |  | x |  |  |  |
| GET | `/admin/erasures` | staff session |  |  |  |  | x | x | x |  |  |  |
| POST | `/admin/erasures/run-due` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/erasures/{erasure_id}/cancellation` | staff session |  |  |  |  | x |  | x |  |  |  |
| GET | `/admin/invitations` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/invitations` | staff session |  |  |  |  | X |  |  |  | yes |  |
| POST | `/admin/invitations/{invitation_id}/resend` | staff session |  |  |  |  | X |  |  |  | yes |  |
| POST | `/admin/invitations/{invitation_id}/revocation` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/admin/network-ranges` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/network-ranges` | staff session |  |  |  |  | X |  |  |  | yes |  |
| POST | `/admin/network-ranges/{range_id}/remove` | staff session |  |  |  |  | X |  |  |  | yes |  |
| GET | `/admin/organisation` | staff session |  |  |  |  | X |  |  |  |  |  |
| PATCH | `/admin/organisation` | staff session |  |  |  |  | X |  |  |  | yes |  |
| GET | `/admin/organisation/retention-policy` | staff session |  |  |  |  | X |  |  |  |  |  |
| PUT | `/admin/organisation/retention-policy` | staff session |  |  |  |  | X |  |  |  | yes |  |
| POST | `/admin/patient-logins/{patient_login_id}/disabled` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/patient-logins/{patient_login_id}/password` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/patient-logins/{patient_login_id}/unlock` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/patients/lookup` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/patients/{patient_id}/logins` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/reports/{report_id}/retraction` | staff session |  |  |  | X |  |  |  |  |  |  |
| GET | `/admin/staff` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/admin/staff-requests` | staff session | any | any | any | any | any | any | any | any |  |  |
| GET | `/admin/staff-requests/{request_id}` | staff session | any | any | any | any | any | any | any | any |  |  |
| POST | `/admin/staff-requests/{request_id}/escalate` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/staff-requests/{request_id}/replies` | staff session | any | any | any | any | any | any | any | any |  |  |
| POST | `/admin/staff-requests/{request_id}/resolve` | staff session | any | any | any | any | any | any | any | any |  |  |
| GET | `/admin/support/contact` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/support/import-reply` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/support/sync` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/admin/support/tickets` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/support/tickets` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/admin/support/tickets/{ticket_id}` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/support/tickets/{ticket_id}/access` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/support/tickets/{ticket_id}/access/revoke` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/admin/support/tickets/{ticket_id}/attachment` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/support/tickets/{ticket_id}/close` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/admin/support/tickets/{ticket_id}/export` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/support/tickets/{ticket_id}/reopen` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/support/tickets/{ticket_id}/replies` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/admin/system/update-status` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/tests` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/tests/{test_id}/retirement` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/admin/users` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/users` | staff session |  |  |  |  | X |  |  |  |  | DEPRECATED (D11) |
| GET | `/admin/users/{user_id}` | staff session |  |  |  |  | X |  |  |  |  |  |
| PATCH | `/admin/users/{user_id}` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/users/{user_id}/disabled` | staff session |  |  |  |  | X |  |  |  |  | last active Administrator is protected (409 last_administrator) |
| POST | `/admin/users/{user_id}/mfa-enrolment-code` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/users/{user_id}/mfa-recovery/approve` | staff session |  |  |  |  | X |  |  |  | yes |  |
| POST | `/admin/users/{user_id}/mfa-recovery/request` | staff session |  |  |  |  | X |  |  |  | yes |  |
| POST | `/admin/users/{user_id}/password` | staff session |  |  |  |  | X |  |  |  |  | DEPRECATED (D11) |
| POST | `/admin/users/{user_id}/password-reset-invitation` | staff session |  |  |  |  | X |  |  |  | yes |  |
| POST | `/admin/users/{user_id}/roles` | staff session |  |  |  |  | X |  |  |  | yes | cannot grant oneself Approver |
| DELETE | `/admin/users/{user_id}/roles/{role}` | staff session |  |  |  |  | X |  |  |  | yes | last active Administrator is protected (409 last_administrator) |
| POST | `/admin/users/{user_id}/totp` | staff session |  |  |  |  | X |  |  |  |  |  |
| POST | `/admin/users/{user_id}/unlock` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/alerts` | staff session |  |  |  |  |  |  |  |  |  |  |
| POST | `/alerts/read-all` | staff session |  |  |  |  |  |  |  |  |  |  |
| POST | `/alerts/{alert_id}/read` | staff session |  |  |  |  |  |  |  |  |  |  |
| POST | `/auth/activate/begin` | none: one-time token in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| POST | `/auth/activate/complete` | none: one-time token in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| POST | `/auth/activate/inspect` | none: one-time token in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| GET | `/auth/computer` | none |  |  |  |  |  |  |  |  |  |  |
| POST | `/auth/computer/register` | none: credentials in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| POST | `/auth/enrol-second-factor/begin` | none: credentials in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| POST | `/auth/enrol-second-factor/complete` | none: credentials in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| POST | `/auth/login` | none: credentials in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| POST | `/auth/logout` | staff session (also while a password change is pending) |  |  |  |  |  |  |  |  |  |  |
| GET | `/auth/me` | staff session | any | any | any | any | any | any | any | any |  |  |
| GET | `/auth/me/roles` | staff session |  |  |  |  |  |  |  |  |  |  |
| GET | `/auth/me/signing-identity` | staff session |  |  |  |  |  |  |  |  |  |  |
| POST | `/auth/password` | staff session (also while a password change is pending) |  |  |  |  |  |  |  |  |  |  |
| POST | `/auth/password-reset/complete` | none: one-time token in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| GET | `/auth/staff-network` | none |  |  |  |  |  |  |  |  |  |  |
| GET | `/clinic/consents/{consent_id}` | staff session | x |  | x | x |  | x |  |  |  |  |
| POST | `/clinic/consents/{consent_id}/withdrawal` | staff session | X |  |  |  |  |  |  |  |  |  |
| GET | `/clinic/corrected-reports` | staff session | X |  |  |  |  |  |  |  |  |  |
| POST | `/clinic/corrected-reports/{notification_id}/read` | staff session | X |  |  |  |  |  |  |  |  |  |
| POST | `/clinic/guardian-authorisations/{authorisation_id}/verification` | staff session |  |  |  |  | x |  | x |  |  |  |
| POST | `/clinic/guardian-authorisations/{authorisation_id}/withdrawal` | staff session | x |  |  |  | x |  | x |  |  |  |
| GET | `/clinic/guardian-consent-policy` | staff session | x |  | x | x | x | x | x |  |  |  |
| PUT | `/clinic/guardian-consent-policy` | staff session |  |  |  |  | X |  |  |  |  |  |
| GET | `/clinic/guardian-reconsent-due` | staff session | x |  | x | x | x | x | x |  |  |  |
| GET | `/clinic/orders` | staff session | x | x | x | x |  | x |  |  |  |  |
| POST | `/clinic/orders` | staff session | X |  |  |  |  |  |  |  |  |  |
| GET | `/clinic/orders/{order_id}` | staff session | x | x | x | x |  | x |  |  |  |  |
| POST | `/clinic/orders/{order_id}/cancellation` | staff session | X |  |  |  |  |  |  |  |  |  |
| POST | `/clinic/orders/{order_id}/placement` | staff session | X |  |  |  |  |  |  |  |  |  |
| GET | `/clinic/orders/{order_id}/reports` | staff session | x | x | x | x |  | x |  |  |  |  |
| GET | `/clinic/patients` | staff session | x |  | x | x |  |  |  |  |  |  |
| POST | `/clinic/patients` | staff session | X |  |  |  |  |  |  |  |  |  |
| POST | `/clinic/patients/duplicate-registration` | staff session | X |  |  |  |  |  |  |  |  |  |
| POST | `/clinic/patients/duplicate-resolution` | staff session | X |  |  |  |  |  |  |  |  |  |
| GET | `/clinic/patients/{patient_id}` | staff session | x |  | x | x |  |  |  |  |  |  |
| PATCH | `/clinic/patients/{patient_id}` | staff session | X |  |  |  |  |  |  |  |  |  |
| GET | `/clinic/patients/{patient_id}/consents` | staff session | x |  | x | x |  | x |  |  |  |  |
| POST | `/clinic/patients/{patient_id}/consents` | staff session | X |  |  |  |  |  |  |  |  |  |
| GET | `/clinic/patients/{patient_id}/genome/chromosomes` | staff session | x |  | x | x |  |  |  |  |  |  |
| GET | `/clinic/patients/{patient_id}/genome/chromosomes/{name}` | staff session | x |  | x | x |  |  |  |  |  |  |
| GET | `/clinic/patients/{patient_id}/genome/map` | staff session | x |  | x | x |  |  |  |  |  |  |
| GET | `/clinic/patients/{patient_id}/genome/map/{name}` | staff session | x |  | x | x |  |  |  |  |  |  |
| GET | `/clinic/patients/{patient_id}/genome/results` | staff session | x |  | x | x |  |  |  |  |  |  |
| GET | `/clinic/patients/{patient_id}/genome/results/{analysis_type}` | staff session | x |  | x | x |  |  |  |  |  |  |
| GET | `/clinic/patients/{patient_id}/guardian-authorisations` | staff session | x |  | x | x | x | x | x |  |  |  |
| POST | `/clinic/patients/{patient_id}/guardian-authorisations` | staff session | X |  |  |  |  |  |  |  |  |  |
| POST | `/clinic/patients/{patient_id}/guardians` | staff session | X |  |  |  |  |  |  |  |  |  |
| POST | `/clinic/patients/{patient_id}/guardians/{guardian_id}/portal-login` | staff session |  |  |  |  | X |  |  |  |  |  |
| PUT | `/clinic/patients/{patient_id}/mrn` | staff session | X |  |  |  |  |  |  |  |  |  |
| GET | `/clinic/tests` | staff session |  |  |  |  |  |  |  |  |  |  |
| GET | `/exceptions/orders/{order_id}` | staff session | x | x | x | x | x | x |  | x |  |  |
| GET | `/exceptions/worklist` | staff session | x | x | x | x | x | x |  | x |  |  |
| PATCH | `/exceptions/{exception_id}` | staff session | x | x | x | x | x | x |  | x |  |  |
| GET | `/healthz` | none |  |  |  |  |  |  |  |  |  |  |
| GET | `/help/administrators` | staff session |  |  |  |  |  |  |  |  |  |  |
| GET | `/help/requests` | staff session | any | any | any | any | any | any | any | any |  |  |
| POST | `/help/requests` | staff session |  |  |  |  |  |  |  |  |  |  |
| GET | `/help/requests/{request_id}` | staff session | any | any | any | any | any | any | any | any |  |  |
| POST | `/help/requests/{request_id}/replies` | staff session | any | any | any | any | any | any | any | any |  |  |
| POST | `/help/requests/{request_id}/resolve` | staff session | any | any | any | any | any | any | any | any |  |  |
| GET | `/knowledge/documents` | staff session |  |  |  | x | x | x |  |  |  |  |
| POST | `/knowledge/documents` | staff session |  |  |  |  | x |  |  |  |  |  |
| POST | `/knowledge/documents/{document_id}/approve` | staff session |  |  |  | x |  |  |  |  |  |  |
| POST | `/knowledge/documents/{document_id}/retire` | staff session |  |  |  |  | x |  |  |  |  |  |
| POST | `/knowledge/search` | staff session | x | x | x | x | x | x |  |  |  |  |
| GET | `/lab/analysis-requests/{request_id}` | staff session |  | x | x | x |  | x |  |  |  |  |
| POST | `/lab/orders/{order_id}/samples` | staff session |  | X |  |  |  |  |  |  |  |  |
| POST | `/lab/qc-corrections/{request_id}/decision` | staff session |  |  |  | X |  |  |  |  |  | two-person approval |
| GET | `/lab/samples` | staff session | x | x | x | x |  | x |  |  |  |  |
| GET | `/lab/samples/{sample_id}` | staff session | x | x | x | x |  | x |  |  |  |  |
| GET | `/lab/samples/{sample_id}/analysis-requests` | staff session |  | x | x | x |  | x |  |  |  |  |
| POST | `/lab/samples/{sample_id}/analysis-requests` | staff session | any | any | any | any | any | any | any | any |  |  |
| GET | `/lab/samples/{sample_id}/fastq-sets` | staff session |  | x | x | x |  | x |  |  |  |  |
| GET | `/lab/samples/{sample_id}/pipeline-runs` | staff session |  | x | x | x |  | x |  |  |  |  |
| POST | `/lab/samples/{sample_id}/pipeline-runs` | staff session | any | any | any | any | any | any | any | any |  |  |
| POST | `/lab/samples/{sample_id}/qc` | staff session |  | X |  |  |  |  |  |  |  |  |
| GET | `/lab/samples/{sample_id}/qc-corrections` | staff session | x | x | x | x |  | x |  |  |  |  |
| POST | `/lab/samples/{sample_id}/qc-corrections` | staff session |  | X |  |  |  |  |  |  |  |  |
| POST | `/portal/login` | none: credentials in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/login/code` | none |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/login/code` | none: credentials in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/logout` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/account` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/breach-notices` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/consent-notice` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/consents` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/data-contact` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/data-summary` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/erasure` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/reports` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/reports/{report_id}` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/reports/{report_id}/document` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/reports/{report_id}/summary` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/request-timelines` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/requests` | patient session |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/me/requests` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/test-details` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/tests` | patient session |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/me/tests/{order_id}/cancellation-requests` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/me/trends` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/oauth/providers` | none |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/oauth/{provider}/callback` | none: credentials in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/oauth/{provider}/start` | none: credentials in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/password` | patient session |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/password-reset` | none: credentials in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/password-reset/complete` | none: credentials in the body (throttled) |  |  |  |  |  |  |  |  |  |  |
| DELETE | `/portal/phone` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/portal/phone` | patient session |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/phone` | patient session |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/phone/authorise` | patient session |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/phone/authorise/confirm` | patient session |  |  |  |  |  |  |  |  |  |  |
| POST | `/portal/phone/confirm` | patient session |  |  |  |  |  |  |  |  |  |  |
| GET | `/readyz` | none |  |  |  |  |  |  |  |  |  |  |
| GET | `/review/breach-incidents` | staff session |  |  |  |  | x | x | x |  |  |  |
| POST | `/review/breach-incidents` | staff session |  |  |  |  | x |  | x |  |  |  |
| GET | `/review/breach-incidents/due-soon` | staff session |  |  |  |  | x | x | x |  |  |  |
| GET | `/review/breach-incidents/{incident_id}` | staff session |  |  |  |  | x | x | x |  |  |  |
| POST | `/review/breach-incidents/{incident_id}/affected` | staff session |  |  |  |  | x |  | x |  |  |  |
| GET | `/review/breach-incidents/{incident_id}/draft` | staff session |  |  |  |  | x |  | x |  |  |  |
| POST | `/review/breach-incidents/{incident_id}/evidence` | staff session |  |  |  |  | x |  | x |  |  |  |
| GET | `/review/breach-incidents/{incident_id}/evidence-bundle` | staff session |  |  |  |  | x | x | x |  |  |  |
| POST | `/review/breach-incidents/{incident_id}/notice-deliveries` | staff session |  |  |  |  | x |  | x |  |  |  |
| GET | `/review/breach-incidents/{incident_id}/notice-worklist` | staff session |  |  |  |  | x |  | x |  |  |  |
| POST | `/review/breach-incidents/{incident_id}/reports` | staff session |  |  |  |  | x |  | x |  |  |  |
| POST | `/review/breach-reports/{report_id}/acknowledgement` | staff session |  |  |  |  | x |  | x |  |  |  |
| POST | `/review/breach-reports/{report_id}/decision` | staff session |  |  |  |  | x |  | x |  |  |  |
| POST | `/review/breach-reports/{report_id}/send-to-affected` | staff session |  |  |  |  | x |  | x |  |  |  |
| POST | `/review/breach-reports/{report_id}/submission` | staff session |  |  |  |  | x |  | x |  |  |  |
| POST | `/review/claims/{claim_id}/acknowledgement` | staff session |  |  |  | X |  |  |  |  |  | two-person approval |
| POST | `/review/claims/{claim_id}/resolution` | staff session |  |  |  | X |  |  |  |  |  | two-person approval |
| GET | `/review/data-principal-request-periods` | staff session |  |  |  |  | x | x | x |  |  |  |
| PUT | `/review/data-principal-request-periods` | staff session |  |  |  |  | x |  | x |  |  |  |
| GET | `/review/data-principal-requests` | staff session |  |  |  |  | x | x | x |  |  |  |
| POST | `/review/data-principal-requests` | staff session |  |  |  |  | x |  | x |  |  |  |
| GET | `/review/data-principal-requests/inbox` | staff session |  |  |  |  | x | x | x |  |  |  |
| POST | `/review/data-principal-requests/{request_id}/events` | staff session |  |  |  |  |  |  | X |  |  |  |
| GET | `/review/final-artifacts/reconciliation` | staff session |  |  |  |  | x | x |  |  |  |  |
| GET | `/review/final-report/renderer-status` | staff session |  |  |  | X |  |  |  |  |  |  |
| GET | `/review/legal-holds` | staff session |  |  |  |  | x | x | x |  |  |  |
| POST | `/review/legal-holds/{hold_id}/release-request` | staff session |  |  |  |  |  |  | X |  |  |  |
| POST | `/review/legal-holds/{hold_id}/release-review` | staff session |  |  |  |  |  |  | X |  |  |  |
| GET | `/review/reports` | staff session |  |  | x | x |  | x |  |  |  |  |
| GET | `/review/reports/{report_id}` | staff session |  |  | x | x | x | x |  |  |  |  |
| POST | `/review/reports/{report_id}/amendment` | staff session |  |  |  | X |  |  |  |  |  |  |
| POST | `/review/reports/{report_id}/approval` | staff session |  |  |  | X |  |  |  |  |  | preparer of the report cannot approve it |
| POST | `/review/reports/{report_id}/concurrence` | staff session |  |  | X |  |  |  |  |  |  |  |
| POST | `/review/reports/{report_id}/disagreement` | staff session |  |  | X |  |  |  |  |  |  |  |
| GET | `/review/reports/{report_id}/disagreements` | staff session |  |  | x | x | x | x |  |  |  |  |
| GET | `/review/reports/{report_id}/document` | staff session |  |  | x | x |  |  |  |  |  |  |
| POST | `/review/reports/{report_id}/final-report` | staff session |  |  |  | X |  |  |  |  |  |  |
| GET | `/review/reports/{report_id}/final-report-record` | staff session |  |  | x | x | x | x |  |  |  |  |
| GET | `/review/reports/{report_id}/final-report/{kind}` | staff session |  |  | x | x | x | x |  |  |  |  |
| POST | `/review/reports/{report_id}/legal-holds` | staff session |  |  |  |  |  |  | X |  |  |  |
| GET | `/review/reports/{report_id}/patient-summary` | staff session |  |  | x | x |  |  |  |  |  |  |
| POST | `/review/reports/{report_id}/patient-summary` | staff session |  |  |  | X |  |  |  |  |  |  |
| POST | `/review/reports/{report_id}/presented-artifacts` | staff session |  |  |  | X |  |  |  |  |  |  |
| POST | `/review/reports/{report_id}/presented-artifacts/verification` | staff session |  |  | x | x | x | x |  |  |  |  |
| POST | `/review/reports/{report_id}/release` | staff session |  |  |  | X |  |  |  |  |  |  |
| GET | `/review/reports/{report_id}/render-gate` | staff session | x |  | x | x | x | x |  |  |  |  |
| GET | `/review/reports/{report_id}/retracted-final-report/{kind}` | staff session |  |  |  |  | x | x |  |  |  |  |
| POST | `/review/reports/{report_id}/return` | staff session |  |  |  | X |  |  |  |  |  |  |
| GET | `/review/reports/{report_id}/review-history` | staff session |  |  | x | x | x | x |  |  |  |  |
| GET | `/review/reports/{report_id}/revision` | staff session |  |  | x | x | x | x |  |  |  |  |
| GET | `/review/reports/{report_id}/signoff-state` | staff session |  |  | x | x | x | x |  |  |  |  |
| POST | `/review/reports/{report_id}/submission` | staff session |  |  | X |  |  |  |  |  |  |  |
| GET | `/review/retraction-notifications` | staff session |  |  |  | x | x | x |  |  |  |  |
| POST | `/review/retraction-notifications/{notification_id}/events` | staff session |  |  |  | x | x |  |  |  |  |  |
| GET | `/review/retraction-reviews` | staff session |  |  |  | x | x | x |  |  |  |  |
| POST | `/review/retractions/{retraction_id}/review-assignment` | staff session |  |  |  | x | x |  |  |  |  | two-person approval |
| POST | `/review/retractions/{retraction_id}/review-completion` | staff session |  |  |  | X |  |  |  |  |  | two-person approval |
| GET | `/review/retractions/{retraction_id}/review-history` | staff session |  |  |  | x | x | x |  |  |  |  |

### Platform service: every route and its operator class

`Op` = any active operator session; `Op-admin` = role `support_admin` (before migration 0054 `operator_admin`; the application checks it for reads, the database for every mutator). `step-up` = the body carries a fresh authenticator code. Whether the two-person rule applies is the route's contract (`docs/review/ONBOARDING_DESIGN.md`, W2.2), listed in the last column when the handler source names it.

| Method | Path | Auth class | Op-admin only | step-up | two-person rule named in handler |
|---|---|---|---|---|---|
| GET | `/healthz` | none |  |  |  |
| GET | `/platform/audit` | operator session (platform cookie) |  |  |  |
| GET | `/platform/audit/initial-administrator-acceptances` | operator session (platform cookie) |  |  |  |
| POST | `/platform/auth/activate/begin` | none: credentials in the body (throttled) |  |  |  |
| POST | `/platform/auth/activate/complete` | none: credentials in the body (throttled) |  | yes |  |
| POST | `/platform/auth/login` | none: credentials in the body (throttled) |  | yes |  |
| POST | `/platform/auth/logout` | operator session (platform cookie) |  |  |  |
| GET | `/platform/auth/me` | operator session (platform cookie) |  |  |  |
| POST | `/platform/auth/password` | operator session (platform cookie) |  |  |  |
| GET | `/platform/operators` | operator session (platform cookie) | yes |  |  |
| POST | `/platform/operators` | operator session (platform cookie) | yes | yes |  |
| POST | `/platform/operators/{operator_id}/activation-code` | operator session (platform cookie) | yes | yes |  |
| POST | `/platform/operators/{operator_id}/approval` | operator session (platform cookie) | yes | yes | yes |
| POST | `/platform/operators/{operator_id}/disabled` | operator session (platform cookie) | yes | yes |  |
| POST | `/platform/operators/{operator_id}/mfa-recovery/approval` | operator session (platform cookie) | yes | yes | yes |
| POST | `/platform/operators/{operator_id}/mfa-recovery/request` | operator session (platform cookie) | yes | yes |  |
| GET | `/platform/organisations` | operator session (platform cookie) |  |  |  |
| POST | `/platform/organisations` | operator session (platform cookie) |  |  |  |
| GET | `/platform/organisations/{org_id}` | operator session (platform cookie) |  |  |  |
| PATCH | `/platform/organisations/{org_id}` | operator session (platform cookie) |  |  |  |
| GET | `/platform/organisations/{org_id}/initial-administrator-invitations` | operator session (platform cookie) |  |  |  |
| POST | `/platform/organisations/{org_id}/initial-administrator-invitations` | operator session (platform cookie) |  | yes |  |
| POST | `/platform/organisations/{org_id}/initial-administrator-invitations/{invitation_id}/resend` | operator session (platform cookie) |  | yes |  |
| POST | `/platform/organisations/{org_id}/initial-administrator-invitations/{invitation_id}/revocation` | operator session (platform cookie) |  |  |  |
| GET | `/platform/organisations/{org_id}/listing` | operator session (platform cookie) |  |  |  |
| PUT | `/platform/organisations/{org_id}/listing` | operator session (platform cookie) |  |  |  |
| PUT | `/platform/organisations/{org_id}/listing/logo` | operator session (platform cookie) |  |  |  |
| POST | `/platform/organisations/{org_id}/listing/publication` | operator session (platform cookie) |  |  |  |
| POST | `/platform/organisations/{org_id}/listing/withdrawal` | operator session (platform cookie) |  |  |  |
| POST | `/platform/organisations/{org_id}/reactivation` | operator session (platform cookie) |  | yes | yes |
| POST | `/platform/organisations/{org_id}/reactivation-requests` | operator session (platform cookie) |  | yes |  |
| POST | `/platform/organisations/{org_id}/suspension` | operator session (platform cookie) |  | yes |  |
| GET | `/platform/support/assignees` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/help-notes` | operator session (platform cookie) |  |  |  |
| POST | `/platform/support/import` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/inbox` | operator session (platform cookie) |  |  |  |
| POST | `/platform/support/inbox/import` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/metrics` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/sla-targets` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/tickets` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/tickets/{ticket_id}` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/tickets/{ticket_id}/access/errors` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/tickets/{ticket_id}/access/settings` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/tickets/{ticket_id}/access/users` | operator session (platform cookie) |  |  |  |
| POST | `/platform/support/tickets/{ticket_id}/actions/reset-sign-in` | operator session (platform cookie) |  | yes |  |
| POST | `/platform/support/tickets/{ticket_id}/actions/setting` | operator session (platform cookie) |  | yes |  |
| POST | `/platform/support/tickets/{ticket_id}/actions/unlock` | operator session (platform cookie) |  | yes |  |
| POST | `/platform/support/tickets/{ticket_id}/assignment` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/tickets/{ticket_id}/attachment` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/tickets/{ticket_id}/help-note-draft` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/tickets/{ticket_id}/notes` | operator session (platform cookie) |  |  |  |
| POST | `/platform/support/tickets/{ticket_id}/notes` | operator session (platform cookie) |  |  |  |
| POST | `/platform/support/tickets/{ticket_id}/replies` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/tickets/{ticket_id}/reply-file` | operator session (platform cookie) |  |  |  |
| POST | `/platform/support/tickets/{ticket_id}/soma/reply-draft` | operator session (platform cookie) |  |  |  |
| GET | `/platform/support/tickets/{ticket_id}/soma/similar` | operator session (platform cookie) |  |  |  |
| POST | `/platform/support/tickets/{ticket_id}/soma/summary` | operator session (platform cookie) |  |  |  |
| POST | `/platform/support/tickets/{ticket_id}/status` | operator session (platform cookie) |  |  |  |
| GET | `/readyz` | none |  |  |  |
| POST | `/support-link/v1/deliver` | none |  |  |  |
| POST | `/support-link/v1/replies` | none |  |  |  |

### Per role: the tenant routes each role can call (by the gates above)

* **Orderer** (39 routes): `GET /clinic/consents/{consent_id}`, `POST /clinic/consents/{consent_id}/withdrawal`, `GET /clinic/corrected-reports`, `POST /clinic/corrected-reports/{notification_id}/read`, `POST /clinic/guardian-authorisations/{authorisation_id}/withdrawal`, `GET /clinic/guardian-consent-policy`, `GET /clinic/guardian-reconsent-due`, `GET /clinic/orders`, `POST /clinic/orders`, `GET /clinic/orders/{order_id}`, `POST /clinic/orders/{order_id}/cancellation`, `POST /clinic/orders/{order_id}/placement`, `GET /clinic/orders/{order_id}/reports`, `GET /clinic/patients`, `POST /clinic/patients`, `POST /clinic/patients/duplicate-registration`, `POST /clinic/patients/duplicate-resolution`, `GET /clinic/patients/{patient_id}`, `PATCH /clinic/patients/{patient_id}`, `GET /clinic/patients/{patient_id}/consents`, `POST /clinic/patients/{patient_id}/consents`, `GET /clinic/patients/{patient_id}/genome/chromosomes`, `GET /clinic/patients/{patient_id}/genome/chromosomes/{name}`, `GET /clinic/patients/{patient_id}/genome/map`, `GET /clinic/patients/{patient_id}/genome/map/{name}`, `GET /clinic/patients/{patient_id}/genome/results`, `GET /clinic/patients/{patient_id}/genome/results/{analysis_type}`, `GET /clinic/patients/{patient_id}/guardian-authorisations`, `POST /clinic/patients/{patient_id}/guardian-authorisations`, `POST /clinic/patients/{patient_id}/guardians`, `PUT /clinic/patients/{patient_id}/mrn`, `GET /exceptions/orders/{order_id}`, `GET /exceptions/worklist`, `PATCH /exceptions/{exception_id}`, `POST /knowledge/search`, `GET /lab/samples`, `GET /lab/samples/{sample_id}`, `GET /lab/samples/{sample_id}/qc-corrections`, `GET /review/reports/{report_id}/render-gate`
* **Lab technician** (17 routes): `GET /clinic/orders`, `GET /clinic/orders/{order_id}`, `GET /clinic/orders/{order_id}/reports`, `GET /exceptions/orders/{order_id}`, `GET /exceptions/worklist`, `PATCH /exceptions/{exception_id}`, `POST /knowledge/search`, `GET /lab/analysis-requests/{request_id}`, `POST /lab/orders/{order_id}/samples`, `GET /lab/samples`, `GET /lab/samples/{sample_id}`, `GET /lab/samples/{sample_id}/analysis-requests`, `GET /lab/samples/{sample_id}/fastq-sets`, `GET /lab/samples/{sample_id}/pipeline-runs`, `POST /lab/samples/{sample_id}/qc`, `GET /lab/samples/{sample_id}/qc-corrections`, `POST /lab/samples/{sample_id}/qc-corrections`
* **Interpreter** (42 routes): `GET /clinic/consents/{consent_id}`, `GET /clinic/guardian-consent-policy`, `GET /clinic/guardian-reconsent-due`, `GET /clinic/orders`, `GET /clinic/orders/{order_id}`, `GET /clinic/orders/{order_id}/reports`, `GET /clinic/patients`, `GET /clinic/patients/{patient_id}`, `GET /clinic/patients/{patient_id}/consents`, `GET /clinic/patients/{patient_id}/genome/chromosomes`, `GET /clinic/patients/{patient_id}/genome/chromosomes/{name}`, `GET /clinic/patients/{patient_id}/genome/map`, `GET /clinic/patients/{patient_id}/genome/map/{name}`, `GET /clinic/patients/{patient_id}/genome/results`, `GET /clinic/patients/{patient_id}/genome/results/{analysis_type}`, `GET /clinic/patients/{patient_id}/guardian-authorisations`, `GET /exceptions/orders/{order_id}`, `GET /exceptions/worklist`, `PATCH /exceptions/{exception_id}`, `POST /knowledge/search`, `GET /lab/analysis-requests/{request_id}`, `GET /lab/samples`, `GET /lab/samples/{sample_id}`, `GET /lab/samples/{sample_id}/analysis-requests`, `GET /lab/samples/{sample_id}/fastq-sets`, `GET /lab/samples/{sample_id}/pipeline-runs`, `GET /lab/samples/{sample_id}/qc-corrections`, `GET /review/reports`, `GET /review/reports/{report_id}`, `POST /review/reports/{report_id}/concurrence`, `POST /review/reports/{report_id}/disagreement`, `GET /review/reports/{report_id}/disagreements`, `GET /review/reports/{report_id}/document`, `GET /review/reports/{report_id}/final-report-record`, `GET /review/reports/{report_id}/final-report/{kind}`, `GET /review/reports/{report_id}/patient-summary`, `POST /review/reports/{report_id}/presented-artifacts/verification`, `GET /review/reports/{report_id}/render-gate`, `GET /review/reports/{report_id}/review-history`, `GET /review/reports/{report_id}/revision`, `GET /review/reports/{report_id}/signoff-state`, `POST /review/reports/{report_id}/submission`
* **Approver** (59 routes): `POST /admin/reports/{report_id}/retraction`, `GET /clinic/consents/{consent_id}`, `GET /clinic/guardian-consent-policy`, `GET /clinic/guardian-reconsent-due`, `GET /clinic/orders`, `GET /clinic/orders/{order_id}`, `GET /clinic/orders/{order_id}/reports`, `GET /clinic/patients`, `GET /clinic/patients/{patient_id}`, `GET /clinic/patients/{patient_id}/consents`, `GET /clinic/patients/{patient_id}/genome/chromosomes`, `GET /clinic/patients/{patient_id}/genome/chromosomes/{name}`, `GET /clinic/patients/{patient_id}/genome/map`, `GET /clinic/patients/{patient_id}/genome/map/{name}`, `GET /clinic/patients/{patient_id}/genome/results`, `GET /clinic/patients/{patient_id}/genome/results/{analysis_type}`, `GET /clinic/patients/{patient_id}/guardian-authorisations`, `GET /exceptions/orders/{order_id}`, `GET /exceptions/worklist`, `PATCH /exceptions/{exception_id}`, `GET /knowledge/documents`, `POST /knowledge/documents/{document_id}/approve`, `POST /knowledge/search`, `GET /lab/analysis-requests/{request_id}`, `POST /lab/qc-corrections/{request_id}/decision`, `GET /lab/samples`, `GET /lab/samples/{sample_id}`, `GET /lab/samples/{sample_id}/analysis-requests`, `GET /lab/samples/{sample_id}/fastq-sets`, `GET /lab/samples/{sample_id}/pipeline-runs`, `GET /lab/samples/{sample_id}/qc-corrections`, `POST /review/claims/{claim_id}/acknowledgement`, `POST /review/claims/{claim_id}/resolution`, `GET /review/final-report/renderer-status`, `GET /review/reports`, `GET /review/reports/{report_id}`, `POST /review/reports/{report_id}/amendment`, `POST /review/reports/{report_id}/approval`, `GET /review/reports/{report_id}/disagreements`, `GET /review/reports/{report_id}/document`, `POST /review/reports/{report_id}/final-report`, `GET /review/reports/{report_id}/final-report-record`, `GET /review/reports/{report_id}/final-report/{kind}`, `GET /review/reports/{report_id}/patient-summary`, `POST /review/reports/{report_id}/patient-summary`, `POST /review/reports/{report_id}/presented-artifacts`, `POST /review/reports/{report_id}/presented-artifacts/verification`, `POST /review/reports/{report_id}/release`, `GET /review/reports/{report_id}/render-gate`, `POST /review/reports/{report_id}/return`, `GET /review/reports/{report_id}/review-history`, `GET /review/reports/{report_id}/revision`, `GET /review/reports/{report_id}/signoff-state`, `GET /review/retraction-notifications`, `POST /review/retraction-notifications/{notification_id}/events`, `GET /review/retraction-reviews`, `POST /review/retractions/{retraction_id}/review-assignment`, `POST /review/retractions/{retraction_id}/review-completion`, `GET /review/retractions/{retraction_id}/review-history`
* **Administrator** (110 routes): `GET /admin/activity`, `GET /admin/computers`, `POST /admin/computers`, `POST /admin/computers/this`, `POST /admin/computers/{computer_id}/remove`, `GET /admin/data-contact`, `PUT /admin/data-contact`, `POST /admin/data-principal-requests/{request_id}/erasure-approval`, `GET /admin/erasures`, `POST /admin/erasures/run-due`, `POST /admin/erasures/{erasure_id}/cancellation`, `GET /admin/invitations`, `POST /admin/invitations`, `POST /admin/invitations/{invitation_id}/resend`, `POST /admin/invitations/{invitation_id}/revocation`, `GET /admin/network-ranges`, `POST /admin/network-ranges`, `POST /admin/network-ranges/{range_id}/remove`, `GET /admin/organisation`, `PATCH /admin/organisation`, `GET /admin/organisation/retention-policy`, `PUT /admin/organisation/retention-policy`, `POST /admin/patient-logins/{patient_login_id}/disabled`, `POST /admin/patient-logins/{patient_login_id}/password`, `POST /admin/patient-logins/{patient_login_id}/unlock`, `POST /admin/patients/lookup`, `POST /admin/patients/{patient_id}/logins`, `GET /admin/staff`, `POST /admin/staff-requests/{request_id}/escalate`, `GET /admin/support/contact`, `POST /admin/support/import-reply`, `POST /admin/support/sync`, `GET /admin/support/tickets`, `POST /admin/support/tickets`, `GET /admin/support/tickets/{ticket_id}`, `POST /admin/support/tickets/{ticket_id}/access`, `POST /admin/support/tickets/{ticket_id}/access/revoke`, `GET /admin/support/tickets/{ticket_id}/attachment`, `POST /admin/support/tickets/{ticket_id}/close`, `GET /admin/support/tickets/{ticket_id}/export`, `POST /admin/support/tickets/{ticket_id}/reopen`, `POST /admin/support/tickets/{ticket_id}/replies`, `GET /admin/system/update-status`, `POST /admin/tests`, `POST /admin/tests/{test_id}/retirement`, `GET /admin/users`, `POST /admin/users`, `GET /admin/users/{user_id}`, `PATCH /admin/users/{user_id}`, `POST /admin/users/{user_id}/disabled`, `POST /admin/users/{user_id}/mfa-enrolment-code`, `POST /admin/users/{user_id}/mfa-recovery/approve`, `POST /admin/users/{user_id}/mfa-recovery/request`, `POST /admin/users/{user_id}/password`, `POST /admin/users/{user_id}/password-reset-invitation`, `POST /admin/users/{user_id}/roles`, `DELETE /admin/users/{user_id}/roles/{role}`, `POST /admin/users/{user_id}/totp`, `POST /admin/users/{user_id}/unlock`, `POST /clinic/guardian-authorisations/{authorisation_id}/verification`, `POST /clinic/guardian-authorisations/{authorisation_id}/withdrawal`, `GET /clinic/guardian-consent-policy`, `PUT /clinic/guardian-consent-policy`, `GET /clinic/guardian-reconsent-due`, `GET /clinic/patients/{patient_id}/guardian-authorisations`, `POST /clinic/patients/{patient_id}/guardians/{guardian_id}/portal-login`, `GET /exceptions/orders/{order_id}`, `GET /exceptions/worklist`, `PATCH /exceptions/{exception_id}`, `GET /knowledge/documents`, `POST /knowledge/documents`, `POST /knowledge/documents/{document_id}/retire`, `POST /knowledge/search`, `GET /review/breach-incidents`, `POST /review/breach-incidents`, `GET /review/breach-incidents/due-soon`, `GET /review/breach-incidents/{incident_id}`, `POST /review/breach-incidents/{incident_id}/affected`, `GET /review/breach-incidents/{incident_id}/draft`, `POST /review/breach-incidents/{incident_id}/evidence`, `GET /review/breach-incidents/{incident_id}/evidence-bundle`, `POST /review/breach-incidents/{incident_id}/notice-deliveries`, `GET /review/breach-incidents/{incident_id}/notice-worklist`, `POST /review/breach-incidents/{incident_id}/reports`, `POST /review/breach-reports/{report_id}/acknowledgement`, `POST /review/breach-reports/{report_id}/decision`, `POST /review/breach-reports/{report_id}/send-to-affected`, `POST /review/breach-reports/{report_id}/submission`, `GET /review/data-principal-request-periods`, `PUT /review/data-principal-request-periods`, `GET /review/data-principal-requests`, `POST /review/data-principal-requests`, `GET /review/data-principal-requests/inbox`, `GET /review/final-artifacts/reconciliation`, `GET /review/legal-holds`, `GET /review/reports/{report_id}`, `GET /review/reports/{report_id}/disagreements`, `GET /review/reports/{report_id}/final-report-record`, `GET /review/reports/{report_id}/final-report/{kind}`, `POST /review/reports/{report_id}/presented-artifacts/verification`, `GET /review/reports/{report_id}/render-gate`, `GET /review/reports/{report_id}/retracted-final-report/{kind}`, `GET /review/reports/{report_id}/review-history`, `GET /review/reports/{report_id}/revision`, `GET /review/reports/{report_id}/signoff-state`, `GET /review/retraction-notifications`, `POST /review/retraction-notifications/{notification_id}/events`, `GET /review/retraction-reviews`, `POST /review/retractions/{retraction_id}/review-assignment`, `GET /review/retractions/{retraction_id}/review-history`
* **Auditor** (46 routes): `GET /admin/audit`, `GET /admin/data-contact`, `GET /admin/erasures`, `GET /clinic/consents/{consent_id}`, `GET /clinic/guardian-consent-policy`, `GET /clinic/guardian-reconsent-due`, `GET /clinic/orders`, `GET /clinic/orders/{order_id}`, `GET /clinic/orders/{order_id}/reports`, `GET /clinic/patients/{patient_id}/consents`, `GET /clinic/patients/{patient_id}/guardian-authorisations`, `GET /exceptions/orders/{order_id}`, `GET /exceptions/worklist`, `PATCH /exceptions/{exception_id}`, `GET /knowledge/documents`, `POST /knowledge/search`, `GET /lab/analysis-requests/{request_id}`, `GET /lab/samples`, `GET /lab/samples/{sample_id}`, `GET /lab/samples/{sample_id}/analysis-requests`, `GET /lab/samples/{sample_id}/fastq-sets`, `GET /lab/samples/{sample_id}/pipeline-runs`, `GET /lab/samples/{sample_id}/qc-corrections`, `GET /review/breach-incidents`, `GET /review/breach-incidents/due-soon`, `GET /review/breach-incidents/{incident_id}`, `GET /review/breach-incidents/{incident_id}/evidence-bundle`, `GET /review/data-principal-request-periods`, `GET /review/data-principal-requests`, `GET /review/data-principal-requests/inbox`, `GET /review/final-artifacts/reconciliation`, `GET /review/legal-holds`, `GET /review/reports`, `GET /review/reports/{report_id}`, `GET /review/reports/{report_id}/disagreements`, `GET /review/reports/{report_id}/final-report-record`, `GET /review/reports/{report_id}/final-report/{kind}`, `POST /review/reports/{report_id}/presented-artifacts/verification`, `GET /review/reports/{report_id}/render-gate`, `GET /review/reports/{report_id}/retracted-final-report/{kind}`, `GET /review/reports/{report_id}/review-history`, `GET /review/reports/{report_id}/revision`, `GET /review/reports/{report_id}/signoff-state`, `GET /review/retraction-notifications`, `GET /review/retraction-reviews`, `GET /review/retractions/{retraction_id}/review-history`
* **Legal and Privacy** (34 routes): `GET /admin/data-contact`, `POST /admin/data-principal-requests/{request_id}/erasure-approval`, `GET /admin/erasures`, `POST /admin/erasures/{erasure_id}/cancellation`, `POST /clinic/guardian-authorisations/{authorisation_id}/verification`, `POST /clinic/guardian-authorisations/{authorisation_id}/withdrawal`, `GET /clinic/guardian-consent-policy`, `GET /clinic/guardian-reconsent-due`, `GET /clinic/patients/{patient_id}/guardian-authorisations`, `GET /review/breach-incidents`, `POST /review/breach-incidents`, `GET /review/breach-incidents/due-soon`, `GET /review/breach-incidents/{incident_id}`, `POST /review/breach-incidents/{incident_id}/affected`, `GET /review/breach-incidents/{incident_id}/draft`, `POST /review/breach-incidents/{incident_id}/evidence`, `GET /review/breach-incidents/{incident_id}/evidence-bundle`, `POST /review/breach-incidents/{incident_id}/notice-deliveries`, `GET /review/breach-incidents/{incident_id}/notice-worklist`, `POST /review/breach-incidents/{incident_id}/reports`, `POST /review/breach-reports/{report_id}/acknowledgement`, `POST /review/breach-reports/{report_id}/decision`, `POST /review/breach-reports/{report_id}/send-to-affected`, `POST /review/breach-reports/{report_id}/submission`, `GET /review/data-principal-request-periods`, `PUT /review/data-principal-request-periods`, `GET /review/data-principal-requests`, `POST /review/data-principal-requests`, `GET /review/data-principal-requests/inbox`, `POST /review/data-principal-requests/{request_id}/events`, `GET /review/legal-holds`, `POST /review/legal-holds/{hold_id}/release-request`, `POST /review/legal-holds/{hold_id}/release-review`, `POST /review/reports/{report_id}/legal-holds`
* **System** (3 routes): `GET /exceptions/orders/{order_id}`, `GET /exceptions/worklist`, `PATCH /exceptions/{exception_id}`
* **Any staff session** (11 routes, no role gate): `GET /admin/staff-requests`, `GET /admin/staff-requests/{request_id}`, `POST /admin/staff-requests/{request_id}/replies`, `POST /admin/staff-requests/{request_id}/resolve`, `GET /auth/me`, `GET /help/requests`, `GET /help/requests/{request_id}`, `POST /help/requests/{request_id}/replies`, `POST /help/requests/{request_id}/resolve`, `POST /lab/samples/{sample_id}/analysis-requests`, `POST /lab/samples/{sample_id}/pipeline-runs`
* **No session** (21 routes): `GET /`, `POST /auth/activate/begin`, `POST /auth/activate/complete`, `POST /auth/activate/inspect`, `GET /auth/computer`, `POST /auth/computer/register`, `POST /auth/enrol-second-factor/begin`, `POST /auth/enrol-second-factor/complete`, `POST /auth/login`, `POST /auth/password-reset/complete`, `GET /auth/staff-network`, `GET /healthz`, `POST /portal/login`, `GET /portal/login/code`, `POST /portal/login/code`, `GET /portal/oauth/providers`, `GET /portal/oauth/{provider}/callback`, `GET /portal/oauth/{provider}/start`, `POST /portal/password-reset`, `POST /portal/password-reset/complete`, `GET /readyz`
* **Patient session** (portal; out of scope of staff administration, 27 routes): `POST /portal/logout`, `GET /portal/me`, `GET /portal/me/account`, `GET /portal/me/breach-notices`, `GET /portal/me/consent-notice`, `GET /portal/me/consents`, `GET /portal/me/data-contact`, `GET /portal/me/data-summary`, `GET /portal/me/erasure`, `GET /portal/me/reports`, `GET /portal/me/reports/{report_id}`, `GET /portal/me/reports/{report_id}/document`, `GET /portal/me/reports/{report_id}/summary`, `GET /portal/me/request-timelines`, `GET /portal/me/requests`, `POST /portal/me/requests`, `GET /portal/me/test-details`, `GET /portal/me/tests`, `POST /portal/me/tests/{order_id}/cancellation-requests`, `GET /portal/me/trends`, `POST /portal/password`, `DELETE /portal/phone`, `GET /portal/phone`, `POST /portal/phone`, `POST /portal/phone/authorise`, `POST /portal/phone/authorise/confirm`, `POST /portal/phone/confirm`

<!-- END GENERATED: role matrix -->
