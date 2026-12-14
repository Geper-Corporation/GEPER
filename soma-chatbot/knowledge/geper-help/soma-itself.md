---
title: Problems with Soma itself
status: approved
---

# Problems with Soma itself

## "Soma is already in use"

Soma serves a set number of people at once (10 unless the hospital's server
says otherwise). When every place is in use, a newcomer is told Soma is full.
Places free up when people stop using Soma for a while. Try again in a few
minutes.

## Signing in to Soma

In the hospital, Soma uses the GEPER staff app's sign-in: sign in to the staff
app first, then open Soma. Soma's own sign-in form is switched off there.

## Changing Soma's model

The language model is shared by all staff, so only a GEPER Administrator can
change it.

## Online look-ups are off

In hospital mode Soma keeps every request inside the hospital's own servers.
Online ClinVar search and the GitHub repository reader are switched off; the
local ClinVar copy is used instead.

## Soma answers slowly or not at all

Soma runs its language model on the hospital's own server. If answers stop,
the model service may be down. If it keeps happening, raise a support ticket in
the category "performance" and say when it started.
