---
title: Report, PDF and sign-off problems
status: approved
---

# Report, PDF and sign-off problems

## Where a report stands

A report moves through these states: draft, under review, returned (sent back
for corrections), approved and released (to the patient portal). An
Administrator can read a report's state and its sign-off state, which shows
whether it has been approved, when, and whether it was retracted. It never
shows the report's content.

Only an Approver can approve a report, and never one they prepared themselves.
An Administrator cannot approve, so a report waiting for sign-off needs a
different Approver.

## The final signed PDF

After an Approver signs off, the Approver who signed asks GEPER to generate the
final signed report: a full PDF, a short PDF and a results file. GEPER stores
those exact files once and never generates them again, so every later download
is the same file. Until that step is done there is no final PDF to download.

An Administrator can download the stored full PDF, short PDF or results file.
GEPER checks each file against its stored fingerprint on every download.

## Messages you may see

- The report was retracted: a retracted report's files are never served for
  normal download again. The original is kept for audit.
- The final report could not be generated: nothing was stored. The Approver can
  try again later.
- The report store could not be read: try again in a few minutes.
- The stored file no longer matches its fingerprint: GEPER refuses to serve
  it. Do not try to work around this.

## What you can do yourself

Check the report's state first. If it is approved but has no PDF, ask the
Approver who signed to generate the final report. If it is waiting for review,
make sure the hospital has an Approver other than the person who prepared it.

## When to raise a ticket

Raise a support ticket in the category "reports" if a stored file no longer
matches its fingerprint, if the store stays unreadable, or if the final report
keeps failing to generate. Give the time it happened and the message shown.
Never include patient names, MRNs or report contents, and never attach a
report.
