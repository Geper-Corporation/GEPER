# Running Soma on a laptop, and testing the full version on a rented GPU

This is the short guide for trying the whole Soma prototype yourself: the model, the hospital knowledge base,
speech-to-text and the cloned voice. Everything runs on your own machine (or a machine you rent in India). No outside
AI service is used, and only the synthetic documents in `knowledge/synthetic/` are loaded.

## What a 16 GB laptop without a graphics card can run

| Part | On the laptop | Memory, roughly |
| --- | --- | --- |
| Language model | **Gemma 4 E4B** at 4-bit through Ollama. Gemma 4 26B does not fit. | 7 to 10 GB |
| Embeddings for search | `bge-m3` in the same Ollama | about 1.2 GB |
| Speech-to-text | faster-whisper **small**, on the processor (`int8`) | under 1 GB |
| Cloned voice | Chatterbox Multilingual, **optional**: it works on the processor but is slow, so a short sentence can take a minute or more | a few GB |
| GEPER with the knowledge base | the clinical stack in Docker, database image with pgvector | 2 to 3 GB |

Close other large apps first. If memory runs short, run the voice service on its own, after the model checks.
Answers from E4B on a processor take noticeably longer than on a GPU; that is expected and does not mean it is broken.

`scripts/pick_model.py` checks the machine and prints which size it can run. On a 16 GB laptop with no large GPU it
prints `fallback` (E4B).

## 1. The model

Install Ollama for Windows from https://ollama.com/download, then in PowerShell, in the `soma-chatbot` folder:

```powershell
.\setup.ps1 -Auto          # picks E4B on this laptop, builds soma-1, prepares Python
ollama pull bge-m3         # the embedding model for the knowledge base
.\.venv\Scripts\python.exe .\scripts\check_model.py
```

`-Auto` uses `scripts\pick_model.py`. `-Fallback` forces E4B, and no switch means 26B. On Linux or a Mac,
`deploy/prepare-model.sh --auto` does the same for the hospital layout.

## 2. GEPER with the knowledge base

From the repository root, start the clinical stack with its database (the database image now includes pgvector):

```powershell
docker compose -f docker-compose.clinical.yml --profile with-db up -d
```

Make two test staff accounts in that test GEPER: one Administrator (uploads and removes documents) and one Approver
(approves them). One person may hold both roles in a test setup. Sign in as each and keep the session token in the
environment, never on the command line:

```powershell
$env:SOMA_GEPER_URL = "http://127.0.0.1:8000"
$env:SOMA_GEPER_TOKEN = "<Administrator session token>"
$env:SOMA_GEPER_APPROVER_TOKEN = "<Approver session token>"
```

The session token is the value of the session cookie that `POST /auth/login` sets. Once Soma's own GEPER sign-in
lands, the web app passes it for you and this step is only for the scripts.

Load the synthetic documents and look after them:

```powershell
python scripts\ingest_knowledge.py knowledge\synthetic\sample-labelling-and-transport-sop.md --title "Sample labelling SOP (synthetic)" --source-label "Synthetic" --version-label "v1" --language en
python scripts\knowledge_admin.py list
python scripts\knowledge_admin.py approve <document id>     # with the Approver's token in SOMA_GEPER_TOKEN
python scripts\knowledge_admin.py retire <document id>      # removes it from search; GEPER keeps the record
```

## 3. Speech-to-text and the voice (optional on the laptop)

```powershell
python -m pip install -r voice_services\requirements-stt.txt
python -c "from faster_whisper import download_model; download_model('small', output_dir='models/whisper-small')"
$env:SOMA_STT_MODEL = "$PWD\models\whisper-small"; $env:SOMA_STT_DEVICE = "cpu"
python -m uvicorn voice_services.stt_server:from_environment --factory --port 9001
```

For the voice, in a second window: install `voice_services\requirements-tts.txt`, put the four Chatterbox
Multilingual files (listed in the README's hospital section) in `models\chatterbox`, then set
`SOMA_TTS_MODEL_DIR`, `SOMA_TTS_DEVICE=cpu` and start `voice_services.tts_server:from_environment` on port 9002.
Your own voice clip is used when `SOMA_TTS_VOICE_SAMPLE` points at it.

Then tell Soma where they are: `$env:SOMA_STT_URL = "http://127.0.0.1:9001"` and `$env:SOMA_TTS_URL = "http://127.0.0.1:9002"`.

## 4. One check for everything

```powershell
python scripts\check_everything.py           # the model, embeddings, knowledge base, a cited answer, voice
python scripts\check_everything.py --quick   # skips the slow model steps
python scripts\run_eval.py                   # 20 synthetic questions, English and Hindi, scored
```

`check_everything.py` prints PASS, FAIL or SKIP for each step with what to do next. A step whose settings are missing
is skipped, not failed, so you can run it before the voice is set up. It uploads one synthetic document, approves it,
searches it, asks Soma a question that needs it, speaks a sentence and hears it back when both voice services run, and
removes the test document at the end. `run_eval.py` writes every answer to `eval-results.json` for you to read.

## Testing Gemma 4 26B and the real voice on a rented GPU

The laptop proves the pieces work together. To see the real model and a voice at normal speed, rent a GPU machine
in AWS Mumbai (`ap-south-1`) for a few hours, run the same steps, and shut it down.

| Machine | GPU | Price per hour in Mumbai | Use it for |
| --- | --- | --- | --- |
| `g6.xlarge` | NVIDIA L4, 24 GB | about $0.97 on demand, about $0.36 spot | 26B, then the voice |
| `g5.xlarge` | NVIDIA A10G, 24 GB | about $1.21 on demand, about $0.73 spot | the same, a little faster per answer |

Prices are from DoiT's AWS price pages for `ap-south-1`, read on 2026-12-12 ([g6.xlarge](https://www.doit.com/compute/spot/ap-south-1/g6.xlarge),
[g5.xlarge](https://www.doit.com/compute/spot/ap-south-1/g5.xlarge)); check the AWS console before you start, because
they change. Four hours on `g6.xlarge` on demand is about $4 plus disk.

Steps:

1. In the AWS console, pick the Mumbai region and launch `g6.xlarge` with an Ubuntu "Deep Learning Base GPU" image,
   with about 150 GB of disk. A new AWS account may first need a quota increase for G instances.
2. Allow SSH only from your own address. Do not open any other port to the internet; use an SSH tunnel
   (`ssh -L 8765:127.0.0.1:8765 ...`) to reach Soma's web page from your laptop.
3. Clone the repository, then run `deploy/prepare-model.sh` (26B), `ollama pull bge-m3`, the GEPER stack, and the
   voice services with `SOMA_STT_DEVICE=cuda` and `SOMA_TTS_DEVICE=cuda` (faster-whisper `large-v3` fits here).
4. Run `python scripts/check_everything.py` and `python scripts/run_eval.py`.
5. 24 GB holds 26B or the voice comfortably, but all of them together is tight. If the voice step fails for memory,
   run it after the model steps (Ollama frees the model after a few idle minutes) or switch to E4B for the voice test.
6. **Terminate the instance when you finish**, and delete its disk. A stopped instance still bills for the disk.

Use only synthetic documents and test accounts on the rented machine. No patient data goes there.
