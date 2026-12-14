GEPER help notes for Soma's first-line help to hospital Administrators.

Every note starts as a DRAFT, written only from facts in this repository.
Soma answers hospitals ONLY from approved notes: a draft is never shown to a
hospital. To approve a note, check it, then change `status: draft` to
`status: approved` and commit. Until then Soma says it has no note for that
problem and offers a ticket. GEPER's reviewers can try the drafts on a test
server with SOMA_HELP_DRAFTS=on (never at a hospital).

A solved ticket can suggest a new note: the support console's
"help-note draft" (GET /platform/support/tickets/{id}/help-note-draft) gives a
markdown draft to edit, save here as a new file and approve.

One file per subject, in markdown, with front matter:

    ---
    title: Short title
    status: draft
    ---

Soma searches these notes on the Soma server itself (soma/support.py). They
never hold patient data, and they are not the hospital's own procedure
documents (those live in GEPER's knowledge base).
