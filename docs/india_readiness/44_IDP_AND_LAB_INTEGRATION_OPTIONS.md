# 44. Hospital login (IdP) and lab-system integration: options, not a decision

**Status: options paper. Nothing is built, no standard is chosen, no partner or vendor is named as chosen, and no integration exists.** The choices below are the owner's. Where I describe the current code I read it; where I describe the outside world I say so and it should be confirmed with the specific hospital or lab.

## 1. What GEPER does today
* **Login:** staff and patients sign in with a local password (`clinical/password_policy.py`) plus a TOTP second factor; sessions are server-side tokens (`clinical/session_tokens.py`, `clinical/auth_endpoints.py`, `DataAccess.login`). There is no OIDC, SAML or OAuth code in the clinical service.
* **Lab data out:** `geper/report/export_lims.py` writes JSON/CSV for a LIMS. That was a deliberate choice, documented in `geper/LIMS_EXPORT_MAPPING.md`: a FHIR mapping was left as a later crosswalk "once a real target spec exists".
* **Lab data in:** none. Orders, samples and results are entered through GEPER's own API/UI.
* **Roles and tenancy:** per-organisation roles and database-enforced tenant isolation. Anything that logs a person in must still resolve to one organisation and one GEPER user, or nothing is allowed.

## 2. Decision A — how hospital staff sign in
| Option | What it is | What changes in GEPER | Effort (relative) | Risks / open points |
|---|---|---|---|---|
| A0. Stay local (today) | Password + TOTP per user, GEPER-managed | Nothing | none | Hospitals with a central directory must create and offboard users twice; joiner/leaver lag is a security risk |
| A1. OIDC | Hospital's IdP issues an ID token; GEPER maps `iss`+`sub` to a GEPER user | New callback route, discovery, token validation (signature, `aud`, `nonce`, expiry), a table linking `(issuer, subject)` to `user_id` per organisation, session minted after success | medium | Which IdP each hospital runs is not known to me. Must decide whether the IdP's MFA replaces GEPER's TOTP or both apply. Needs a break-glass path if the IdP is down |
| A2. SAML 2.0 | Same idea via XML assertions | As A1 plus an XML-signature library (a historically error-prone area) | medium-high | Many hospital directories only offer SAML; signature-wrapping bugs are the classic failure, so a vetted library is mandatory |
| A3. Via a broker | One OIDC connection to a broker that fronts each hospital's SAML/OIDC | A1 once, plus an operated broker | medium + operations | A new party in the trust chain and in the data path |

**Constraints that hold for every option (from the existing design, not new rules):** a successful IdP login must resolve to exactly one organisation; role assignment stays inside GEPER (not taken from IdP claims unless explicitly decided); deprovisioning at the IdP must end GEPER access within a stated time (a decision); every login outcome is audited; patient login is a different population and is not covered here.

**Decisions needed:** (1) which option; (2) does IdP MFA replace TOTP; (3) are roles taken from the IdP or kept in GEPER; (4) the maximum acceptable deprovisioning delay; (5) the break-glass procedure; (6) which pilot hospital's IdP is the first target.

## 3. Decision B — how lab systems exchange data
The Indian lab-system landscape (which LIS products, and whether they speak HL7 v2, FHIR or neither) is **not something I can establish from this repository**; confirm it with the target lab before choosing.

| Option | What it is | What changes in GEPER | Effort | Risks / open points |
|---|---|---|---|---|
| B0. Files (today) | JSON/CSV export; manual entry in | Nothing | none | Manual re-keying errors; no order/result round trip |
| B1. Better files | Agreed CSV/JSON in both directions with a validated schema, SFTP or upload | Import endpoint, schema validation, idempotent order intake (the idempotency-key work already exists for writes) | low-medium | Needs the lab to agree a format; still not a standard |
| B2. HL7 v2 (ORM/ORU over MLLP) | Classic lab messaging | MLLP listener or gateway, message parsing, an ACK/NACK policy, mapping to orders/results | medium-high | Local variations are common; usually needs an interface engine; MLLP is not encrypted by itself, so a VPN or TLS wrapper is needed |
| B3. FHIR R4 (REST) | `ServiceRequest` in, `DiagnosticReport` / `Observation` out, optionally the Genomics Reporting IG | FHIR server-style endpoints or a client, resource mapping, the `Provenance` mapping `LIMS_EXPORT_MAPPING.md` already anticipates | high | Requires a real counterpart to test against; terminology binding for genomic variants is non-trivial; consent and minimum-necessary rules still apply to what is sent |
| B4. National health-ID / ABDM-style integration | Linkage to a national digital-health framework | Unknown from here | unknown | **Not assessed.** Whether and how this applies is a regulatory and partner question; I have not verified the current ABDM requirements and do not state any |

**Constraints for every option:** inbound identifiers are untrusted until matched to an existing GEPER patient/order by a rule a person has approved (no silent merge: GEPER already has a duplicate-decision workflow); outbound data is limited to what consent and the contract allow; nothing is sent automatically to a hospital system without an owner-approved configuration; each exchange is audited with counts, not content.

**Decisions needed:** (1) which option for the first lab; (2) which direction first (orders in, or results out); (3) the matching rule for patients and orders; (4) transport and who operates the endpoint; (5) the acceptance test the counterpart will run.

## 4. What I can do after you decide
* A1/A2: implement the login flow behind a configuration that is off by default, with tests against a local test IdP.
* B1: implement the import and schema; B2/B3: implement against a test harness, and say plainly that it is untested against a real counterpart until one exists.
* In every case: separate PRs, draft, no deployment, no real hospital credentials.

## 5. What this paper does not do
It does not pick an option, name a vendor or partner as chosen, claim any compatibility, or assert any regulatory position.
