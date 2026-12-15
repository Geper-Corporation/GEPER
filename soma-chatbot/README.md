# SOMA-1

SOMA-1 is a locally run AI assistant prototype built around Ollama. The Python agent orchestrates conversation and tools; Ollama supplies the language model.

## What a teammate gets from GitHub

Cloning this repository downloads the **Python source code and setup files**, not the model weights. Soma's model is Gemma 4 26B (A4B), named in `soma/model.json`. The Windows setup script downloads the model separately through Ollama and creates the local alias `soma-1:latest`.

The model is about 16 to 19 GB to download. On a smaller GPU, `.\setup.ps1 -Fallback` uses Gemma 4 E4B instead (about 7 to 10 GB). Each teammate needs enough disk space and suitable hardware to run it.

## Quick start (Windows)

1. Install Git and Python 3.10+.
2. Install Ollama for Windows from https://ollama.com/download.
3. Open PowerShell and run:

   ```powershell
   git clone https://github.com/kislay-prasad/SOMA-chatbot.git
   cd SOMA-chatbot
   .\setup.ps1
   ```

4. If setup reports all required support modules are present, start SOMA:

   ```powershell
   .\.venv\Scripts\python.exe .\soma_web.py
   ```

   This opens the web interface at http://127.0.0.1:8765. For the terminal version run `soma_agent.py` instead.

The setup script checks Ollama, downloads `gemma4:26b` (or `gemma4:e4b` with `-Fallback`) if needed, creates the `soma-1:latest` Ollama alias, warns if Ollama does not list tool support for it, and prepares a Python virtual environment. Then run `scripts\check_model.py` to confirm the model calls Soma's tools in English and Hindi.

If PowerShell blocks local scripts, run this once in that PowerShell window, then retry setup:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

## Current repository contents and limitations

- `soma_web.py`, `soma/web/` — web interface. To add integrations see `docs/WEB_ARCHITECTURE.md`.
- `soma_agent.py` — terminal program, model conversation and tool routing.
- `soma/` — GEPER backend client, VCF intake, comparison, reports and the chat session.
- `clinvar_tool.py`, `local_clinvar_tool.py`, `variant_validator.py` — ClinVar lookups and identity checks.
- `github_inspector_v2.py` — read-only GitHub API inspector for `Geper-Corporation/GEPER`.
- `tests/` — automated tests using synthetic data only.
- `setup.ps1`, `requirements.txt` — Windows setup.

Not included in this repository: the model weights, the ClinVar SQLite snapshot, patient JSON files and `geper_knowledge.md`. Set `SOMA_CLINVAR_DB` to the full path of your `clinvar_snapshot.sqlite`, or place it at `data\clinvar_snapshot.sqlite`.

## Working with the GEPER backend

SOMA reads from a running GEPER clinical API with **your own** GEPER account, so GEPER's roles, consent checks and audit log apply. SOMA does not start or install GEPER.

```powershell
$env:SOMA_GEPER_URL = "http://127.0.0.1:8000"
```

A server on another machine must use `https`. Then, inside SOMA:

| Command | What it does |
|---|---|
| `/login` | Email, password (hidden) and authenticator code |
| `/patient <patient-uuid>` | Choose a patient; clears the previous patient's data and conversation |
| `/upload <file.vcf> [GRCh38]` | Read a `.vcf` or `.vcf.gz` on this computer |
| `/compare` | Compare with variants of analyses whose reports are all approved or released |
| `/compare <report-uuid>` | Compare with one signed final report, including gene and classification |
| `/report` | Save the last comparison to `reports\` |
| `/logout`, `/status`, `/new`, `/help` | Session control |

Rules the comparison follows:

- Program code compares, not the language model. Only chromosome, position, REF and ALT are compared.
- Draft, under-review, returned and retracted reports are withheld.
- A signed report is used only if its SHA-256 checksum matches.
- `CONCORDANT` is given only when nothing was left unchecked.
- Indels are not left-aligned, so the same indel written at two positions shows as a difference.

### Current limits

- **Files are not sent to GEPER for processing.** The GEPER API accepts a server-side file path, not an upload. This needs a new backend endpoint.
- GEPER has no route that lists a patient's report ids, so `/compare <report-uuid>` needs the id from GEPER.
- The web interface keeps conversations in memory only; they are gone when SOMA stops.
- Tested against GEPER's real HTTP routes with a fake data layer, **not** against a live GEPER server with its database.

## Patients and MRN

Choose a patient by the hospital **MRN** (medical record number) or by the GEPER patient UUID, in the web interface or with `/patient <MRN or UUID>`.

- SOMA shows the patient's MRN, name, date of birth and sex from GEPER, so you can confirm the right person before comparing.
- A conversation holds one patient. The same patient entered by MRN or by UUID counts as the same patient.
- If GEPER has **more than one record with the same MRN**, SOMA refuses to choose and lists the records: a duplicate must be resolved in GEPER.
- Only the identifiers (MRN and UUID) are passed to the language model, never the name or date of birth. Persistent memory never stores messages that mention an MRN.

**What GEPER must provide.** GEPER already has an `external_identifiers` table, unique per organisation, type and value, but no API reads it yet. SOMA expects:

| Request | Answer |
|---|---|
| `GET /clinic/patients?mrn=<value>` | The usual patient page, filtered to exact MRN matches, with `mrn` in every item |
| `GET /clinic/patients/{patient_id}` | The patient, including `mrn` (or `null`) |

Until GEPER does this, SOMA refuses MRN lookups ("this GEPER server cannot look patients up by MRN yet") rather than risk choosing the wrong patient; UUIDs keep working. This is checked against GEPER's real routes in `tests/test_geper_contract.py`.

## Following the GEPER UI and backend specification

SOMA applies the parts of GEPER's UI and backend integration specification that concern a chatbot:

- **Real backend only.** Every GEPER feature calls a route confirmed in GEPER's code; nothing is simulated.
- **Sign-out ends the GEPER session** (`POST /auth/logout`), not just SOMA's copy.
- **Errors are told apart:** expired session, access refused, not found, conflict, invalid input, too many requests, server error and "password change required".
- **Find a patient by name** (`GET /clinic/patients?q=`): the list shows date of birth, sex and MRN, and you choose. A name never selects a patient.
- **Case sheet** shows the patient's consents and orders as GEPER lists them. "Your role cannot read these" is kept apart from "none".
- **Your identity:** after sign-in the account card shows your name and hospital from `GET /auth/me/signing-identity`.
- **The model follows the specification's language rules.** It does not:
  - treat "not assessed" as "normal";
  - call a draft or a generated PDF a released report;
  - use a "Doctor" role;
  - suggest a way around separation of duties, QC, consent or legal holds;
  - offer features GEPER does not have.

**Blocked, not guessed.** GEPER's worklist (`GET /exceptions/worklist`) needs an `owner` value that GEPER does not document or connect to a user's roles, so SOMA does not show a worklist yet.

## Persistent memory

SOMA stores conversations and a small set of long-term facts in a local SQLite file (`data\soma_memory.sqlite` by default, git-ignored; override with `SOMA_MEMORY_DB`). No extra dependencies.

- **Short-term:** every turn of the current conversation is sent to Ollama (`num_ctx` 16384, override with `SOMA_NUM_CTX`). Older turns are folded into a stored summary once history exceeds ~24k characters.
- **Long-term:** explicit statements from *you* ("my name is ...", "our project is called ...", "we selected ...", "I prefer ...", "remember that ...") are saved as facts and injected into every prompt. Ordinary chat, questions and model output are **not** promoted to long-term memory. Messages containing patient/clinical identifiers (GEPER ids, HGVS variants, rsIDs, RefSeq/Ensembl ids, DOB/MRN/SSN, e-mail addresses, long numbers) are stored only as a placeholder, and any turn that runs a patient-data tool is withheld entirely (question, reply, title and derived facts). The filter is identifier-based: free-text patient details with no identifier are not detected.
- **Recall:** questions such as "what did I tell you earlier?" or "what were we discussing yesterday?" retrieve labelled records from stored conversations instead of guessing.
- **Resume:** SOMA resumes the most recent conversation on start.

Commands: `/new [title]`, `/list`, `/resume <id>`, `/memory`, `/forget <memory id>`, `/help`.

Persistent memory is used by the terminal version (`soma_agent.py`). The web interface keeps its conversations in memory only, for the length of the session.

If the database cannot be opened SOMA warns and continues with non-persistent memory.

Repository-inspection questions are answered in their existing isolated, evidence-only path; they are recorded in the conversation but do not receive memory context.

Tests: `python -m unittest discover -s tests -v`. The end-to-end tests use a local stand-in for Ollama, so they verify what SOMA sends to the model, not Gemma's behaviour; `scripts/check_model.py` is the check against the real model. Manual check with the real model: say "My name is Kim." and "Our project is called GEPER.", exit, restart, then ask "What is my name?" and "What is our project called?".

## Hospital version: staff chatbot and voice bot on GEPER's servers

In hospitals Soma is a staff chatbot and voice bot. Everything runs on GEPER's own servers in India: the language model (Ollama), speech-to-text (faster-whisper) and the spoken voice (Chatterbox Multilingual, cloned from a recorded voice sample). Nothing is sent to an outside service.

Set `SOMA_LOCAL_ONLY=1` to turn on hospital mode. In this mode:

- The online ClinVar search (NCBI, in the US) and the GitHub repository tools are turned off. Soma still checks variants against the GEPER backend.
- Voice services must be on the same machine, or on hosts named in `SOMA_VOICE_ALLOWED_HOSTS`.

Voice settings:

| Variable | Meaning |
| --- | --- |
| `SOMA_STT_URL` | Speech-to-text service, for example `http://soma-stt:9001` |
| `SOMA_TTS_URL` | Voice service, for example `http://soma-tts:9002` |
| `SOMA_VOICE_ALLOWED_HOSTS` | Comma-separated hosts the two services may run on |
| `SOMA_WEB_PUBLIC_HOSTS` | Host names staff use to reach Soma behind GEPER's proxy |
| `SOMA_REQUIRE_GEPER_SESSION` | `1`: use the staff app's GEPER sign-in (default with `SOMA_LOCAL_ONLY=1`) |
| `SOMA_USAGE_LOG` | Usage log file in staff sign-in mode |

Without `SOMA_STT_URL` the microphone button is hidden; without `SOMA_TTS_URL` answers are not read aloud.

### Staff sign-in

In hospital mode Soma has no sign-in of its own. It uses the GEPER session the staff member already has in the staff app (`SOMA_REQUIRE_GEPER_SESSION=1`, on by default with `SOMA_LOCAL_ONLY=1`):

- Every `/api/` request needs a live GEPER staff session, which Soma checks with GEPER's `GET /auth/me` (an answer is trusted for one minute). Without one, Soma answers 401 `geper_sign_in_required`, so chat, voice, files and the model switch are closed to anyone who is not signed in.
- Soma reads the session from GEPER's staff cookie (`clinical_session`). The browser sends that cookie only to GEPER's own host name, so **the proxy must serve Soma on the same host as GEPER and the staff app**: route `/soma`, `/api/`, `/static/` and `/ext/` to Soma, and everything else to GEPER and the staff app. Neither GEPER nor the staff app may use those paths. Staff open Soma at `https://<geper-host>/soma`. Set `SOMA_WEB_PUBLIC_HOSTS` to that host name.
- Soma's own sign-in and sign-out (`/api/geper/login`, `/api/geper/logout`) answer 409 `sign_in_through_staff_app`. Soma never ends the GEPER session; signing out of the staff app ends Soma's access too.
- Each staff session gets its own workspace. GEPER decides what that person may read, including which hospital's patients, because Soma calls GEPER with their own session.
- A new sign-in never signs out somebody who is still using Soma. Soma serves at most `SOMA_WEB_MAX_SESSIONS` people at once (default 10); only sessions past their idle or 12-hour limit make room, and otherwise the newcomer gets 503 `soma_full` and can try again later.
- The model is shared by every staff member, so only a GEPER Administrator can change it (Soma asks GEPER's `GET /auth/me/roles` each time). Anyone else gets 403 `administrator_required`.
- All uploaded VCFs together may hold at most `SOMA_WEB_MAX_HELD_VARIANTS` variants in memory (default 1,000,000, about five full-size files), across every person and conversation. A file over that total is refused with 507 `upload_memory_full` and not kept; closing a file or a conversation frees its room.
- Each `/api/` request is written to `SOMA_USAGE_LOG` as one JSON line: time (UTC), GEPER user id, organisation id, method, path and result code. The log holds no question text, answer, search text or patient name. The compose file keeps it in `/srv/soma/usage-log`; back it up with GEPER's audit records.

Set `SOMA_REQUIRE_GEPER_SESSION=0` only for a single-user computer, where Soma's own GEPER sign-in form is used instead.

### Running it

`deploy/docker-compose.hospital.yml` starts Ollama, the two voice services and the web app. The models and voice services sit on an internal network with no route to the internet; only the web app joins GEPER's edge network. Before starting it, place on the server:

- the Ollama model under `/srv/soma/ollama`: run `deploy/prepare-model.sh` (or `--fallback` for E4B) on a GEPER machine that may download, then copy the folder over
- a faster-whisper model folder (for example `large-v3`) under `/srv/soma/models/whisper` (`deploy/fetch-voice-models.sh` downloads it and the Chatterbox files below, pinned to one commit each, with a checksum manifest)
- the Chatterbox Multilingual files (`ve.pt`, `t3_mtl23ls_v2.safetensors`, `s3gen.pt`, `grapheme_mtl_merged_expanded_v1.json`) under `/srv/soma/models/chatterbox`
- optionally, another voice sample (about 10 seconds of clean speech as WAV) at `/srv/soma/voice/sample.wav`, with `SOMA_TTS_VOICE_SAMPLE=/voice/sample.wav`. Without it SOMA speaks in the bundled prototype voice, `voice_services/voices/soma-male.wav` (the founder's own recording, kept in git for the prototype; remove it from the repository's history before the repository is shared more widely or goes to production)

The voice services read only local files (`HF_HUB_OFFLINE=1`). Plan on a GPU with about 20 GB for Gemma 4 26B plus its context cache, or about 10 GB for E4B, plus about 8 GB for speech-to-text and the voice together. Ollama is pinned to the release in `soma/model.json`. After the stack starts, run `python scripts/check_model.py --url http://ollama:11434` from the soma-web container; staff should not use a model that fails it. Chatterbox is MIT licensed and adds an inaudible watermark to every reply it speaks. Only use a voice sample from someone who has agreed to have their voice cloned.

## Hospital knowledge base (prototype)

Staff can ask Soma about the hospital's own procedures (sample labelling, tubes, transport, contacts). Soma's `search_knowledge_base` tool searches the hospital's documents in GEPER and cites the passages it used as [K1], [K2] ...; a citation that the search did not return is removed, and a Sources list is added. The tool is offered in hospital mode too, because it only talks to the local Ollama and to GEPER.

- Search uses the staff member's own GEPER session, from the chat request's `Authorization: Bearer` header, for that request only. GEPER decides the hospital from that session. The token is never logged, stored or put in a prompt.
- GEPER searches only documents that an Approver has approved. Uploads start as drafts.
- `SOMA_GEPER_URL` must be set; without it, or without a sign-in, Soma says the knowledge base is not connected.
- `SOMA_EMBED_MODEL` (default `bge-m3`, 1024 numbers per embedding) runs in the same Ollama: `ollama pull bge-m3`. If embedding fails, the search falls back to GEPER's full-text search.

To upload a document (as an Administrator), put your GEPER session token in `SOMA_GEPER_TOKEN` (used by the ingest script only, never on the command line) and run:

```powershell
python scripts/ingest_knowledge.py my-sop.md --title "Sample labelling SOP" --source-label "Lab SOP binder" --version-label "v3" --language en
```

`--dry-run` only chunks and prints counts, with no network call. `knowledge/synthetic/` holds made-up test documents; they are not real hospital procedures.

`scripts/knowledge_admin.py list | approve <id> | retire <id>` lists the hospital's documents, approves a draft (an Approver's token) or removes a document from search (an Administrator's token; GEPER keeps the record, nothing is deleted).

Trying it yourself: [docs/LAPTOP_AND_CLOUD_GPU.md](docs/LAPTOP_AND_CLOUD_GPU.md) covers a 16 GB laptop (Gemma 4 E4B, picked by `setup.ps1 -Auto`), the one end-to-end check (`scripts/check_everything.py`), the 20-question English and Hindi evaluation (`scripts/run_eval.py`), and renting a GPU in AWS Mumbai for a few hours to test 26B and the voice.

## First-line help for Administrators, and GEPER support tickets

A hospital Administrator can tell Soma what is wrong (a sign-in problem, a
report that will not open, Soma itself). Soma looks in GEPER's help notes,
`knowledge/geper-help/*.md`, and walks them through the steps, citing [H1],
[H2] ... Every note is a **draft** written only from facts in this repository;
edit them and set `status: reviewed` once GEPER has checked one. Soma says when
it relies on a draft note.

When the Administrator says the help did not solve it, Soma drafts a support
ticket (subject, category, priority, the problem and what was tried) and shows
it under its answer. **Soma never raises a ticket itself.** The Administrator
checks the draft, may edit it, and presses **Raise ticket**; Soma then sends it
with the Administrator's own GEPER session to `POST /admin/support/tickets`, so
GEPER records them as the raiser, writes the audit row and emails
support@geper.in and the Administrator. **Discard** drops it.

Before a draft is shown, and again before it is sent, anything that looks like
patient data is taken out: names after a title or the word "patient", MRNs and
other record numbers, dates (a date of birth looks like any other date), long
digit runs and GEPER ids. Only Administrators get drafts; GEPER's role is asked
fresh when the draft is made and again when Raise ticket is pressed. The code is
`soma/support.py` and `soma/web/features/support.py`.

## Settings

| Variable | Default |
|---|---|
| `SOMA_GEPER_URL` | `http://127.0.0.1:8000` |
| `SOMA_MODEL` | `soma-1:latest` |
| `SOMA_OLLAMA_URL` | `http://localhost:11434/api/chat` |
| `SOMA_ALLOW_REMOTE_OLLAMA` | unset; set to `1` only for an approved model server |
| `SOMA_CLINVAR_DB` | `data\clinvar_snapshot.sqlite` |
| `SOMA_WEB_PORT` | `8765` |
| `SOMA_WEB_MAX_SESSIONS` | `10` |
| `SOMA_WEB_MAX_HELD_VARIANTS` | `1000000` |
| `SOMA_MEMORY_DB` | `data\soma_memory.sqlite` |
| `SOMA_NUM_CTX` | `16384` |

A model without tool support (for example `llama3`) can still converse, but cannot use the ClinVar, patient-file or GitHub tools through natural language.

## Tests

```powershell
python -m unittest discover -s tests -v
```

The Markdown renderer has its own test (needs Node): `node tests/js/markdown.test.mjs`.

To include the GEPER contract tests, point at a GEPER checkout first (needs `fastapi` and `uvicorn`):

```powershell
$env:SOMA_GEPER_SRC = "C:\path\to\GEPER"
```

## Model details

- Base model: `gemma4:26b` (Gemma 4 26B A4B, a mixture-of-experts model with about 3.8 billion active parameters); fallback `gemma4:e4b`
- Local SOMA alias: `soma-1:latest`
- The alias is created locally from the base model. It is not a separately trained or fine-tuned model.
- Licence: Gemma 4 is released under Apache 2.0 ([model card](https://ai.google.dev/gemma/docs/core/model_card_4)). Check the licence shipped with the downloaded weights before a hospital deployment.
- `soma/model.json` names the model, the fallback and the pinned Ollama release; change it there, not in the scripts.
- Earlier versions of Soma used `gpt-oss:20b`. Hindi answers and clinical wording are still to be compared against it on an evaluation set before Gemma is used with staff.
- Model weights are downloaded by Ollama, not stored in this Git repository.

## GitHub repository inspection

The inspector reads the `Geper-Corporation/GEPER` repository. It does not write to GEPER. Once that repository is private, set `GITHUB_TOKEN` to a read-only token for it (before that, a token only raises API rate limits). Never commit tokens.

## Safety and privacy

- This is a development prototype, not a clinically validated or regulated diagnostic system.
- Its output is not a substitute for qualified clinical review.
- Never commit real patient records, identifiable health information, database snapshots, API tokens, passwords, virtual environments, or local cache contents.
- This repository is public. Publish only code and documentation you are comfortable making public.
