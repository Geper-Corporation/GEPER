# 27. CDSCO Medical Device Software assessment (item 10)

> **Every CDSCO statement below is SECONDARY / UNVERIFIED.** The CDSCO MDSW guidance document could not be fetched from this environment
> (cdsco.gov.in unreachable). What is known of its content (**CDSCO/MD/GD/MDSW/01/2026, circular of 21 Jul 2026**) comes from law-firm
> summaries. The Medical Devices Rules 2017 *were* read (a mirror, consolidation date unknown). This is **not a regulatory determination**;
> GEPER holds no licence, no classification decision and no CDSCO correspondence. This document **supersedes doc 04** where they differ.

## 1. Intended use: the decision that drives everything
The classification follows the claim, not the code. Three wordings, with what each means:

| Wording | Example | Effect |
|---|---|---|
| **W1: Research / education tool** | "Not for diagnostic use; results must not be used for clinical decisions" | Probably not a device. But the product today produces patient reports and ACMG classifications for clinicians; this wording would contradict the actual use and **cannot honestly be used to avoid regulation** if the product is marketed for diagnosis. |
| **W2: Decision-support for a qualified geneticist** | "Assists a qualified professional in classifying variants; the professional reviews and issues the final report" | A device (software with a medical purpose) on the guidance as summarised; the review step is a risk control, not an exemption. |
| **W3: Automated diagnostic report** | "Reports a diagnosis / classification to the clinician" | A device in a higher risk tier. |

**Engineering recommendation:** W2, the wording that matches the code (clinician review and sign-off exist). **Founder decision D-1** (with
regulatory counsel). No claim is made that W2 is accepted by CDSCO.

## 2. Is it a medical device?
Under MDR 2017 r.3 and the 2020 notification extending the definition to all devices (`UNVERIFIED`: the gazette text could not be fetched),
software intended for diagnosing or interpreting results of human specimens is a device; the MDSW guidance (secondary) says software
performing analysis for a medical purpose is a device regardless of hosting. Variant interpretation of a patient's sequencing result is such
an analysis. Working assumption: **yes, under W2 or W3.**

## 3. Risk class
* Working class: **Class C, in vitro diagnostic**, under MDR First Schedule Part II 2(i)(b)(7) ("human genetic testing" `read in the MDR text`).
* Para 1(d) puts standalone software with its IVD only where it analyses the analyser's results; otherwise para 1(e) sends the software to
  para 2 on its own. The strictest-rule logic and any drive-hardware rule must also be applied: `UNVERIFIED - COUNSEL`.
* **Class D is not excluded** if the claim touches a fatal or life-threatening disease with a screening role. Final class is CDSCO's.

## 4. Quality management and technical file (what a licence file will need)
| Element | Source | Status in repo |
|---|---|---|
| Quality management system: Fifth Schedule of MDR 2017 (the Fifth Schedule does **not** name ISO 13485; it states requirements) | MDR | **Absent** |
| Risk management ISO 14971 | Fifth Schedule | Hazard-style notes in docs; **no risk file** |
| Software lifecycle IEC 62304 | Guidance (secondary) | Git history and CI exist; **no lifecycle plan, no classification of software safety class** |
| Usability IEC 62366 | Guidance | Absent |
| Cybersecurity and SBOM | Guidance (secondary) | CI scans exist; **no SBOM artefact, no threat model document** (verify in doc 17) |
| Clinical/performance evidence | MDR performance evaluation | Doc 03 programme exists; **no validation executed** |
| AI/ML change control (predetermined change plan) | Guidance (secondary) | **Absent**; no model is validated (doc 17) |
| Labelling, IFU, post-market surveillance, complaint handling, vigilance | MDR | Absent |
| Technical file and device master file | MDR | Absent |

## 5. Licensing pathway (secondary; verify with CDSCO and counsel)
1. Decide the **legal manufacturer**: an Indian entity holding a manufacturing licence, or an importer for a foreign manufacturer (decision D-2).
2. Obtain classification confirmation from CDSCO (the 2026 guidance says it handles it, `UNVERIFIED` mechanism).
3. **Test licence** (Form MD-12 application / MD-13 licence) for performance-evaluation samples; **MD-24/MD-25** for clinical performance
   evaluation of IVD (`UNVERIFIED`: form numbers recalled from the Rules, to be checked).
4. Manufacturing licence: **MD-7 application / MD-9 licence** for Class C/D (central, CDSCO), after site inspection (Rule 23: two
   Medical Device Officers, or a Notified Body).
5. If foreign-made: **MD-14/MD-15** import licence and an Indian Authorized Agent.
6. Portals: the National Single Window System and cdscomdonline (`UNVERIFIED`).
7. Realistic timeline: months to over a year; **no pilot with real patients as a "product" until a decision exists**. A hospital's own
   non-commercial in-house use is a separate question: counsel.

## 6. What engineering can do now (safe)
Keep the intended-use wording in one place and make the UI and reports consistent with W2; run the SBOM generation in CI; start a risk file
and IEC 62304 plan skeleton; finish clinical validation (doc 03). None of this is regulatory approval.
