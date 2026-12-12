# 04. CDSCO Medical Device Software: applicability and classification

> **Superseded 2026-12-09 by [doc 27](27_CDSCO_MDSW_ASSESSMENT.md)**, which covers intended-use options, class, quality system and licensing pathway. Where they differ, doc 27 and doc 18 govern.

> **Corrections from doc 18 (verified 2026-12-08, read against primary text where reachable; counsel still to confirm):**
> 1. CDSCO's software guidance is **final**, not draft: CDSCO/MD/GD/MDSW/01/2026 (21 Jul 2026), known here only from law-firm summaries because the PDF was unreachable.
> 2. MDR 2017 Part II para 1(d) classifies software with the IVD it influences only where it analyses analyser results; otherwise para 1(e) sends it to para 2. Class C (para 2(i)(b)(7), human genetic testing) is plausible, **not established**.
> 3. Rule 23(1) lets a Notified Body inspect Class C/D sites, so "CDSCO directly, not a notified body" below is wrong. The Fifth Schedule does not name ISO 13485; it requires risk management per the IS or ISO 14971.

**Status: an engineering-prepared preliminary analysis. It is not legal advice and not a regulatory determination. GEPER holds
no CDSCO registration, licence, test licence or classification decision.** Regulatory counsel must review it, and the
classification must be confirmed with CDSCO before any commercial supply.

## 1. Intended use (as GEPER is built today)

GEPER takes a laboratory's germline VCF and produces variant annotation, ACMG/AMP-based classification proposals, and a
draft clinical report. A qualified person in the laboratory reviews, approves and releases each report (the clinical
platform enforces this). GEPER does not sequence, does not call variants from raw reads in the clinical path, and does not
deliver a result to a patient without that release.

The legal manufacturer, the intended-use statement and the claims language are **founder decisions**. The classification
below changes if they change. For example, it changes if GEPER claims to diagnose a named disease, or to release results
without human review.

## 2. Is it a medical device in India?

| Point | Source | Verification status |
|---|---|---|
| Software intended for diagnosis is notified as a device under the Drugs and Cosmetics Act | Notification S.O. 648(E), 11 Feb 2020 ("all devices including an instrument … software …") | Read through secondary sources (law firms, CDSCO-listing services). **The gazette text has not been read by engineering**: counsel to confirm |
| Medical Devices Rules, 2017 (MDR 2017) govern devices and IVDs | G.S.R. 78(E), 31 Jan 2017 | Rules text read for the IVD classification schedule; counsel to confirm the current consolidated version |
| IVD software is classified with the IVD it drives or influences | MDR 2017 First Schedule, Part II, para 1(d)–(e) (as described in secondary sources) | Secondary sources only |
| An IVD for "human genetic testing" is Class C | MDR 2017 First Schedule, Part II, para 2(i)(b)(7) (as described in secondary sources) | Secondary sources only |
| CDSCO has issued draft or final guidance on Medical Device Software | CDSCO MDSW guidance documents (2024–2025) | Only reported in secondary sources. **No CDSCO-hosted copy was retrieved and checked**: counsel to confirm the status and text |
| A laboratory-developed-test (in-house use) exemption | None found | **Nothing found.** Absence of evidence: counsel to confirm |

## 3. Preliminary classification

On the intended use in §1, GEPER most likely falls within **IVD software, Class C (moderate-high risk)** under the "human genetic
testing" rule. A clinical-decision-support reading that would put it outside device regulation looks weak: its output is a
proposed pathogenicity classification for a specific patient's genetic test.

## 4. What Class C would require (for counsel to confirm)

| Step | Form (MDR 2017) | Who |
|---|---|---|
| Manufacturing licence for a Class C IVD | MD-7 application → MD-9 licence (Central Licensing Authority) | Manufacturer (legal entity: founder) with regulatory counsel |
| Import, if software is supplied from outside India | MD-14 → MD-15 | Same |
| Test licence for making units for clinical performance evaluation | MD-12 → MD-13 | Same |
| Clinical performance evaluation of a **new IVD** (no predicate in India) | MD-24 application → permission (MD-25) | Manufacturer + laboratory partner (doc 03 supplies the studies) |
| Permission to manufacture or import a new IVD | MD-28 → MD-29 | Same |
| Quality management system | MDR 2017 Fifth Schedule (aligned to ISO 13485) | Founder: QMS owner |
| Notified body / audit | Class C is audited by CDSCO directly, not a notified body (counsel to confirm) | Regulator |

## 5. Engineering evidence that would support a filing (exists or buildable)

* Software lifecycle: versioned releases, pinned dependency, model and database versions (`geper/REPRODUCIBILITY_PROTOCOL.md`).
* Risk controls recorded as tests: release requires an approver with recorded authority; retraction; consent enforcement; report
  content hashes.
* ACMG capability, honestly bounded: audit 02.
* **Missing:** an IEC 62304-style software development plan, software risk file (ISO 14971), cybersecurity file, and usability
  file. These need a QMS owner. Engineering can draft them; it cannot approve them.

## 6. Questions for counsel and CDSCO

1. Under the final intended use, is GEPER an IVD (Class C, 2(i)(b)(7)) or software for a device, and who is the manufacturer when
   a laboratory runs it on its own servers?
2. Is there any route for a laboratory to use GEPER as an in-house tool without a manufacturing licence?
3. Does CDSCO accept performance data from an Indian NABL-accredited laboratory as the MD-24 clinical performance evaluation?
4. Which version of the MDSW guidance applies, and is a classification query (written opinion) available before filing?

**Owners:** regulatory counsel (questions 1–4); founder (intended use, manufacturer, QMS); CDSCO (the decision).
