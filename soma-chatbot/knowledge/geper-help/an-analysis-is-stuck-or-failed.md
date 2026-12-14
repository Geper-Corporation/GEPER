---
title: An analysis is stuck or has failed
status: approved
---

# An analysis is stuck or has failed

## What GEPER shows

When an order cannot go forward, GEPER records an exception. An exception is a
work item, not a log line: it says why the order is blocked, which group owns
fixing it, and what has been done about it so far. Administrators, like the
clinical roles, can see the open exceptions on the worklist.

## Who owns what

Each exception has a reason and an owner.

- Consent problems (consent missing or withdrawn) belong to the ordering
  clinician.
- Sample, quality control and data file problems belong to the lab. Examples
  are a sample that cannot be matched, failed quality control, or a data file
  that is missing, unreadable or for the wrong genome build.
- Problems while the analysis runs, such as the Bij AI engine timing out,
  are also handled by the lab.

## Failures that retry by themselves

Short-lived problems, such as an engine timeout or a result that could not be
saved, are retried automatically after a pause that grows each time. Waiting is
often enough.

## Resolving an exception

Resolving an exception records a decision and a note. A decision to retry puts
the failed work back in the queue, where it goes through every check again; if
it still fails, a new exception appears. A decision to accept the failure
leaves it failed. Usually
the owner (the lab or the ordering clinician) makes this decision.

## On a hospital's own servers

Where GEPER runs without an internet link, it refuses analyses when its
reference data is too old (45 days by default). The hospital's IT installs GEPER's
update packages to keep it current (see the note on updates).

## When to raise a ticket

Raise a support ticket in the category "analysis" when the same exception keeps
coming back after a retry, when an exception says the data file changed during
the run, or when nothing moves and no exception appears. Give the reason shown
on the exception and when it started. Never include patient names, MRNs or
report contents.
