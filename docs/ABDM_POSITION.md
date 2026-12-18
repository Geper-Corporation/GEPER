# Working to the Indian government's digital health rules (ABDM)

Research note, 2026-12-18. **Secondary sources. Nothing here is legal advice, and the two decisions
marked FOR COUNSEL must not be settled from this document.**

## The headline: nothing here forces a rewrite

ABDM participation is **voluntary** for private healthcare providers and labs. ABDM's own FAQ, as quoted
by secondary guides, says participation of a facility "is also voluntary and shall be taken by the
respective management (government or private management)." There is no general legal requirement that a
private hospital, clinic or standalone lab integrate with ABDM.

It becomes effectively required through customers, not through law:

* a hospital empanelled under **AB-PMJAY**, and labs attached to it, falls in a mandatory category
* **state mandates** bite hard: Uttar Pradesh reportedly stopped scheme payments to around 100 private
  hospitals and suspended about 100 more for not moving to the state portal (May 2026)
* insurance and empanelment processes increasingly ask for it

So the trigger for GEPER is **the first hospital customer who is empanelled or in a mandating state**,
not a deadline.

## The constraint that shapes the design, whatever we decide

**A patient may refuse to have an ABHA, and that refusal must not obstruct treatment.** ABHA creation is
voluntary for patients.

Therefore ABHA can never be GEPER's only patient identity. There must always be a patient record that
works without one. That is exactly the shape the repository already has:

* `patients` — the record itself, which needs no external number
* `external_identifiers (org_id, id_type, id_value)` with a UNIQUE index — built for precisely this, and
  currently written by nothing

An ABHA number is `id_type = 'ABHA'`. A hospital MRN is `id_type = 'MRN'`. Both optional, both unique
within an organisation, no schema change. The table that looked like dead weight is the right answer to
a requirement we had not yet read.

This also means the planned duplicate check keeps its value: patients without an ABHA still need
protection from being registered twice.

## What joining ABDM would actually involve

Not a feature. A programme of work:

* integrate against the **sandbox** first; production keys are issued only after testing there
* **milestones**: health record generation in FHIR and linking to ABHA is M2; M3 goes further
* register each facility in the **Health Facility Registry** (nhpr.abdm.gov.in)
* verify clinicians against the **Health Professional Registry (HPR)**
* **functional testing report and certificate are mandatory** before participating
* then certify for live as HIP / HIU / HRP
* governing documents: the HIP/HIU Policy (26 August 2020) and the Health Data Management Policy
  (14 December 2020)

GEPER would be a **HIP** — it generates health records. It is not an HIU.

## Identity and authentication, the ABDM way

Patient verification in ABDM is **mobile OTP against the Aadhaar-linked number, or biometric**. Not email.
A shared ABHA QR code can avoid OTP entirely; an ABHA number spoken aloud requires it.

Consequence for the portal: **if ABDM is the direction, the one-time-code channel is SMS, not email.**
Building email OTP first risks building the channel twice. (Changing a password while logged in needs no
channel at all, and is unaffected.)

## Where the data must live

The DPDP Act does **not** impose blanket health-data localisation: section 16 permits transfer abroad
unless the government restricts a destination by notification, and reportedly none has been restricted
yet. But section 16(2) preserves sector rules, and the **ABDM Health Data Management Policy requires
health data processed within the ABDM ecosystem to be stored in India.**

So the choice of **ap-south-1 (Mumbai)** in the AWS guide was right, and becomes required rather than
merely sensible the moment ABDM is in play.

Sources disagree on whether health data is "sensitive personal data" under the DPDP Act, and on the
compliance dates (13 November 2026 for penalties, 13 May 2027 for full compliance are claimed but
unverified).

## Two questions FOR COUNSEL, not for us

1. **Do the pipeline's external lookups constitute a cross-border transfer?** gnomAD, ClinGen and UniProt
   are reference databases outside India, and what leaves is variant data derived from a patient. This is
   already on the "before real patients" list; ABDM's India-storage rule sharpens it, because a lookup is
   arguably processing, not storage.
2. **Does a genomics platform serving empanelled hospitals inherit their mandatory status?** The sources
   put AB-PMJAY hospitals *and attached labs* in the mandatory category, and do not say where a software
   provider sits.

## Recommendation

**For the engineer:** what this decision means in the code -- what is already there, what needs no
migration, and the trigger for starting -- is in [`ABHA_DEVELOPER_NOTE.md`](ABHA_DEVELOPER_NOTE.md).

1. Build the password change now. It is correct under any of these paths and needs no channel.
2. Do not build email OTP yet. Decide the ABDM direction first, or build SMS.
3. When a hospital customer needs it, wire `external_identifiers` for both MRN and ABHA. Optional always.
4. Treat ABDM certification as its own project, started when a customer requires it — with the official
   sandbox documentation and Indian counsel, not this note.

## Source quality, stated plainly

The ABDM milestone, registry and certification points come from ABDM's own sites (abdm.gov.in, the
sandbox documentation of March 2025, and the ABDM developer forum), though some forum threads are several
years old. The voluntary-status and DPDP points come mostly from vendor and law-firm blogs quoting
official text rather than from the text itself. Before anyone builds or signs to this, read the current
HIP/HIU Guidelines, the Health Data Management Policy and the sandbox documentation directly.
