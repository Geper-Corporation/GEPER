---
title: Updates and the installed version
status: approved
---

# Updates and the installed version

## Who installs updates

A hospital that runs GEPER on its own servers without an internet link gets
updates as signed packages from GEPER. The hospital's IT team installs them by
hand on the GEPER host, at a quiet time, with GEPER's update tool. Installing
is never done from the GEPER staff app, and an Administrator cannot install or
roll back an update there.

There are two kinds of package. A full package comes monthly and carries new
reference data, models and software. A security package carries only software
fixes, so a fix does not wait for the next month.

The host refuses a whole package if its signature does not check out or any
file in it was changed, missing or added. An install will not run while an
analysis is running, and if the new release does not start properly the host switches back
to the old one.

## What an Administrator sees

Only an Administrator can see GEPER's admin version page. It shows the last
update check: the installed version and when it was installed, whether a
rollback is available, how old the reference data is and whether it is getting
old or too old, any package waiting to install, whether one of them is urgent,
and when the check last ran. The page is read-only, and every visit is
recorded.

The page can also say:

- Not configured: offline updates are not set up here (for example, a
  hospital on GEPER's shared servers).
- Not checked yet: the update check has not run on this host yet.
- Unreadable: the status file is damaged, so nothing from it is shown.

## What to do

If the data is getting old, too old, or an urgent package is waiting, tell the
hospital's IT team so they can install it. GEPER refuses analyses when the
reference data is too old. If the last check is old, ask IT to run the update
check again.

## When to raise a ticket

Raise a support ticket in the category "other" if the page stays unreadable,
if IT reports that a package was refused, or if an install keeps switching
back to the old release. Say which version is installed and which was waiting.
