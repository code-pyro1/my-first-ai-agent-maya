# My First AI Agent Maya

A local-only website assistant for the fictional **Example Design Studio**, starring
**Maya**, the studio's friendly chat assistant. This repository currently contains
**Stage 0 + B0 + B1 + B2 + B3**: the foundation, visitor
enquiry form and administrator inbox, plus the document dashboard and a chat assistant
that answers from administrator-published documents. B4/B5
(recovery, reindex/reset, evaluation) come later.

The product source of truth is [`docs/PRD.md`](docs/PRD.md). Decisions are in
[`docs/decisions.md`](docs/decisions.md); what was actually executed is in
[`docs/implementation-status.md`](docs/implementation-status.md).

## What works in this build

| Flow | State |
|---|---|
| F00 local diagnostics | Partial — storage, schema, administrator and model reachability |
| F01 upload / extract documents | Working — PDF (readable text), `.docx`, UTF-8 `.txt`; one file at a time, 10 MiB |
| F02 publish knowledge | Working — manual preview-then-publish; drafts are invisible to visitors |
| F03 assistant answers | Working — grounded local answers from published documents; the chat shows the answer only (citations are validated internally, not displayed) |
| F04 visitor enquiry and save | Working, including retry and conflict handling |
| F05 administrator inbox | Working, including filters, statuses, delete and retention |

Everything runs on `127.0.0.1:8000` with SQLite. No email is sent, no analytics or
remote assets are loaded, and Ollama cloud is disabled.

## About Maya

Maya is the assistant visitors actually talk to. She is designed to feel like a
helpful person on the studio's front desk, not a search box:

- **She introduces herself first.** The chat opens with “Hi there! I'm Maya, the
  studio assistant. What's your name?” — and she remembers the name for the rest of
  the conversation, using it naturally (“Lovely to meet you, Ada!”).
- **Small talk is instant.** Greetings, “how are you?”, thanks and goodbyes are
  handled straight away without waiting for the AI model, so the conversation
  flows before any real question is asked.
- **Substantive answers stay grounded.** Questions about services, packages,
  prices and timelines are answered only from documents the administrator has
  published on the documents page. If the published material doesn't cover
  something, Maya says so honestly and offers the enquiry form — she never
  invents an answer.
- **No sources on show.** Visitors see the answer itself as a plain chat bubble;
  where the answer came from is checked quietly behind the scenes (decision
  I28 in [`docs/decisions.md`](docs/decisions.md)).
- **Private and temporary.** Maya runs entirely on this computer with a local
  Ollama model (`qwen3:1.7b`, with `nomic-embed-text:v1.5` for document search).
  Conversations live only in memory and expire after 30 minutes idle — nothing
  is stored, sent, or analysed anywhere else.

## Screenshots

| The revamped homepage | Maya answering a visitor's question |
|---|---|
| ![Example Design Studio homepage with hero and a preview of Maya's chat](docs/screenshots/homepage.png) | ![Maya chat panel answering what the Website Starter package costs, with no source shown](docs/screenshots/maya-chat.png) |
| Packages with published starting prices | On mobile |
| ![Packages section showing Website Starter and Website Growth starting prices](docs/screenshots/packages.png) | ![Homepage on a phone-sized screen](docs/screenshots/mobile.png) |

## Requirements

- macOS (tested on macOS 27.2.1, Apple M3, 16 GiB RAM) or Linux. Windows works with the
  equivalent paths shown in brackets.
- Python **3.12** provisioned with [uv](https://docs.astral.sh/uv/).
- Ollama 0.40 or newer, for the health indicator and future slices.
- Google Chrome, only if you want to run the optional browser checks.

## 1. Install Python dependencies

```bash
uv venv --python 3.12 .venv
uv pip install -r requirements.txt
uv pip install -r requirements-dev.txt   # tests and browser-check client
```

The pins in `requirements.txt` / `requirements-dev.txt` were produced with
`uv pip compile`; they are the installation truth. Replace `.venv/bin/python` with
`.venv\Scripts\python` on Windows.

## 2. Install Ollama

macOS:

```bash
brew install ollama
```

Linux:

```bash
curl -fsSL https://ollama.com/install.sh | sh
```

The models are called by the B2/B3 document and chat paths; the administrator
diagnostics report whether the service is reachable and both models are present.

## 3. Download the two required models

In one terminal:

```bash
export OLLAMA_HOST=127.0.0.1:11434
export OLLAMA_NO_CLOUD=1
ollama serve
```

In another:

```bash
ollama pull qwen3:1.7b
ollama pull nomic-embed-text:v1.5
ollama list
```

Expected local IDs observed during this build:

```text
qwen3:1.7b             8f68893c685c    1.4 GB
nomic-embed-text:v1.5  0a109f422b47    274 MB
```

Both downloads together are roughly 1.7 GB. `qwen3:1.7b` writes answers and
`nomic-embed-text:v1.5` indexes published paragraphs; both run only on loopback.
The 1.7B answer model is the default because it was about three times faster on
this machine (roughly 5–7 seconds per browser answer) while still returning the
exact published prices and timelines; set `GENERATION_MODEL=qwen3:4b` if you prefer
the larger model and can accept slower replies.

## 4. Configure the app

```bash
cp .env.example .env
```

The defaults are correct for loopback use. `OLLAMA_BASE_URL` must stay on loopback;
a remote URL is rejected. The application secret is **not** configured here — bootstrap
creates it.

## 5. Bootstrap the local state

```bash
.venv/bin/python -m app.cli bootstrap
```

This creates `data/` (mode `0700`), the secret (`0600`), the SQLite schema and the
single `app_state` row. It is safe to run repeatedly.

## 6. Create the administrator

```bash
.venv/bin/python -m app.cli create-admin --username admin
```

You will be prompted for a password of at least 12 characters. The password is stored
as an Argon2 hash; it is never written to `.env` or the repository. To change it later:

```bash
.venv/bin/python -m app.cli reset-admin-password
```

This also revokes existing administrator sessions.

## 7. Start the app

```bash
.venv/bin/python -m app.cli serve
```

Open <http://127.0.0.1:8000>. `python -m uvicorn app.main:app` is **not** supported: the
application is built by a factory so that host and origin checks happen before serving.

## 8. Walk through the demo

1. Open `/` and read the retention notice on the enquiry panel.
2. Choose **Make an enquiry**, complete the three fields, tick the notice and submit.
3. Note the reference and the "saved" receipt.
4. Sign in at `/admin/login`.
5. The enquiry appears under **All** and **New**. Open it, change its status, reopen it,
   and delete it to see the tombstone behaviour.
6. Submit the same enquiry again from the same browser session: for an existing record
   you get the original receipt, not a duplicate. After a deletion you get
   `SUBMISSION_UNAVAILABLE` instead of a resurrected record.
7. Open the assistant panel on `/` ("Ask Maya a question"). It is a plain message
   thread with **Maya**, the studio assistant: she greets you and asks your name
   first (“Hi there! I'm Maya… What's your name?”) — reply with just your name, or
   ask a studio question straight away and she will still answer. Type in the
   **Message** box at the bottom and press Enter (or the up-arrow button); answers
   appear as plain bubbles with no source panel. Before anything is published she
   honestly says she has no published information yet (greetings still work). Stop
   Ollama (`pkill ollama`) and repeat — enquiries still save, and **System** reports
   the model service as unreachable.

### Teach the assistant (the documents page, in six steps)

1. Sign in and open `/admin/documents` — the page walks you through six numbered steps.
2. **Step 1–2:** choose a file (try `demo/studio-services.txt`) and press
   **Upload and teach the assistant**. The page shows each stage right under the button:
   sending → robot reads → robot learns → saved.
3. **Step 3–4:** when learning finishes, the exact extracted words appear automatically.
   Read them: this is the only text visitors may be quoted.
4. **Step 5:** tick the acknowledgement and press the green **Show to visitors** button.
5. **Step 6:** open the homepage, press **Ask Maya a question**, say hello and give
   your name if she asks, then type e.g. *"What does the Website Starter package
   cost?"* in the Message box and send it. The answer appears as a normal chat
   bubble on its own — no source is shown in the chat.

   If you press Upload with no file chosen, a plain-English reminder appears right at
   the button telling you to pick a file first. If learning ever fails, the document
   shows a **Try again** button instead of spinning forever. Editing means uploading a
   newer version, previewing it the same way, and publishing again — the old version
   keeps working until you do. **Hide from visitors** withdraws a document immediately.

## 9. Run the checks

```bash
.venv/bin/python -m pytest            # 66 tests, service and HTTP level
.venv/bin/python -m app.cli check     # readiness report
```

Optional browser checks (require Google Chrome and the app running):

```bash
npm install
ADMIN_PASSWORD='your-demo-password' npm run check:ui
npm run check:visual
```

`check:ui` verifies reflow at 360/768/1440 px and 200% zoom, keyboard order, the honest
assistant state, sign-in and admin pages, and writes screenshots to
`docs/evidence/b1/`. `check:visual` measures contrast, target sizes, the focus ring and
corner radii against PRD §5.3. The scripts drive the installed Chrome via Playwright's
`channel: "chrome"`; on a machine without Chrome, install Chromium and remove that
option.

## 10. Where data lives

```text
data/                      mode 0700, gitignored
  secret.key               mode 0600, generated once
  studioguide.sqlite3      mode 0600, SQLite (WAL)
  uploads/                 uploaded document files, private to the app
  logs/                    reserved for diagnostics
```

All current rows are fictional test data. To start from scratch:

```bash
# stop the server first
rm -rf data
.venv/bin/python -m app.cli bootstrap
.venv/bin/python -m app.cli create-admin --username admin
```

## 11. Retention, deletion and retries

- Each enquiry records its retention deadline at save time:
  `ENQUIRY_RETENTION_DAYS` (default **30**).
- The visitor notice always quotes the effective value.
- Expired enquiries disappear from the inbox immediately (queries exclude them) and are
  physically removed at the next startup or `python -m app.cli purge-expired`.
- Deleting an enquiry removes the name, email and text at once and leaves a tombstone so
  that a retried submission cannot bring the data back.
- Five genuinely new submissions are allowed per visitor session per rolling hour.
  Retrying an existing submission key does not consume quota; deleted submissions still
  count until their retention window ends.

## 12. How a request is handled (plain language)

**Enquiry save.** The page opens a visitor session and receives a CSRF token. On submit,
the browser sends one JSON body with a client-generated idempotency key. The server checks
the origin, content type, session, CSRF token and field rules, hashes the payload, and
looks for an existing key. If the same key and payload exist, the original receipt is
returned. Otherwise the rate limit is checked, and one database transaction inserts both
the enquiry and the submission record. No model is involved, which is why the flow works
with Ollama stopped.

**Inbox.** Sign-in verifies the Argon2 hash and creates a session with a derived CSRF
token. Closed endpoints require that session. The list query excludes expired rows and
returns counters per status. Detail reads a single row. Status changes compare the
client's `expected_row_version` inside the transaction, so a second tab cannot silently
overwrite a change. Delete clears the personal fields, writes a tombstone and returns
`204`.

**Documents and chat.** An upload is parsed locally into paragraphs, embedded with the
local embedding model, and held as a draft. Nothing is shown to visitors until the
administrator previews the extracted words and publishes that exact version. A visitor
question is embedded, matched against the published paragraphs, and the best few are
given to the local answer model with instructions to use only those paragraphs and to
name the ones it used. Answers that cite a paragraph not supplied, or that do not parse
as the required structure, are rejected outright — the visitor gets an honest
"could not produce a supported answer" and the question is kept for retry. Conversations
live only in server memory (one per visitor, cleared after 30 idle minutes); no
transcript is ever written to disk.

**Database.** One SQLite file, WAL mode, foreign keys on, `BEGIN IMMEDIATE` writes and a
five-second busy timeout. Writes are atomic; a crash cannot leave a half-saved enquiry.

## 13. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Port 8000 is already in use` | Stop the other process or set `APP_PORT` and `APP_ORIGIN` consistently. |
| `Configuration error` on start | A required setting is missing or invalid; compare `.env` with `.env.example`. |
| System page says models are unavailable | Ollama is stopped or on another port. Start it with `OLLAMA_HOST=127.0.0.1:11434 ollama serve`. Enquiries are unaffected. |
| A model is listed as missing | Run `ollama pull <model>` for the name shown on the System page. |
| Signed out unexpectedly | Administrator sessions idle out after 30 minutes and last at most 8 hours. |
| Write returns `403 REQUEST_NOT_ALLOWED` | The page was loaded from another origin, or the CSRF token is stale. Reload and retry. |
| Write returns `409 STALE_RECORD` | Another tab changed the record. Reload the detail page. |
| Write returns `415` | Send `Content-Type: application/json`. |
| Write returns `413` | The JSON body exceeded 64 KB. |
| Data directory permission warning | `chmod 700 data`; the app expects a private directory. |

## 14. Supported document formats

Text-readable PDF, `.docx` and UTF-8 `.txt`, one file at a time, up to 10 MiB. There
is no OCR and no legacy `.doc` conversion: a scanned-image PDF or an old `.doc` file
is refused with a plain explanation. Uploads are extracted to paragraphs, previewed
by the administrator, and only become visible to visitors after manual publication.

## 15. Security posture

- Loopback only. The server refuses a non-loopback bind and rejects unexpected `Host`
  headers.
- Session cookies are `HttpOnly` and `SameSite=Strict`. They are deliberately **not**
  `Secure` because this demo is served over plain HTTP on loopback.
- Mutations require an exact `Origin` match and a CSRF token; writes require JSON.
- A strict CSP (`script-src 'self'`, no inline scripts), `X-Frame-Options: DENY`,
  `X-Content-Type-Options: nosniff`, and `Cache-Control: no-store` on API and admin
  responses.
- Five failed sign-ins trigger a 15-minute cooldown.
- This is a learning demo, not a hardened public deployment. Do not expose it to a
  network or the internet as-is.

## 16. Next slices

- **B2** — document upload, bounded extraction, preview and publication. **Done.**
- **B3** — retrieval and grounded answers (shown without sources in the chat, per I28). **Done.**
- **B4/B5** — recovery, reindex/reset, evaluation, accessibility and security verification,
  plus `docs/evaluation.md`.
