# StudioGuide implementation status

**Last updated:** 14 December 2026
**Slice completed:** Stage 0 + B0 + B1 (F04/F05) + B2 (F01/F02 documents) + B3 (F03 chat answers)
**Review gate:** B3. B4/B5 are not started.

This file records only what was executed and observed. Anything not run is marked
"not implemented" rather than "done".

## 1. Flow status

| Flow | Scope | Status | Notes |
|---|---|---|---|
| F00 | Local diagnostics | **Partial** | Storage, schema, administrator count and Ollama reachability are reported in `python -m app.cli check` and `/admin/system`. Memory pressure, disk thresholds and response-time statistics arrive later. |
| F01 | Document upload, extraction, preview | **Implemented** | Bounded PDF/DOCX/TXT parsers, 10 MiB / one file, duplicate refusal, chunk preview before publication. |
| F02 | Publish / withdraw knowledge | **Implemented** | Manual preview-then-publish; `documents.active_version_id` is the sole authority; withdraw takes effect immediately (citations 410). |
| F03 | Assistant answers with sources | **Implemented** | Local embedding retrieval + `qwen3:1.7b` answers in a plain message thread, with expandable source excerpts; invalid model output is rejected, never salvaged. |
| F04 | Visitor enquiry form and save | **Implemented** | Validation, atomic save, receipt, idempotent retry, conflict detection, rate limit, retention stamp. |
| F05 | Administrator inbox | **Implemented** | List, filters, counts, detail, status transitions, stale-version conflict, delete, retention hiding, offline model health. |

## 2. Environment actually used

| Item | Observed value |
|---|---|
| Machine | macOS 27.2.1, arm64 Apple M3, 16 GiB RAM |
| Python | CPython 3.12.16 inside `.venv` (created by `uv`) |
| uv | 0.13.9 (Homebrew, 17 Nov 2026) |
| Ollama | 0.40.22, `OLLAMA_NO_CLOUD=1`, `OLLAMA_HOST=127.0.0.1:11434` |
| Generation model | `qwen3:1.7b`, ID `8f68893c685c`, 1.4 GB — default for chat answers (thinking disabled, I23; speed rationale I26). `qwen3:4b` (`359d7dd4bcda`) remains installed and selectable |
| Embedding model | `nomic-embed-text:v1.5`, ID `0a109f422b47`, 274 MB — used for ingestion and retrieval |

Pins were resolved with `uv pip compile`, not invented:

```text
fastapi==0.168.0     uvicorn==0.56.0      jinja2==3.1.6
pydantic==2.14.4     pwdlib==0.4.2        argon2-cffi==25.1.0
email-validator==2.4.0                    python-multipart==0.0.34
python-dotenv==1.2.4 numpy==2.5.5         langchain-core==1.9.4
langchain-ollama==1.2.0
pytest==9.2.0        pytest-cov==7.1.0    httpx==0.29.0   (dev)
```

## 3. What exists

```text
app/
  main.py            app factory, middleware, error envelope, pages, CSP
  cli.py             bootstrap | create-admin | check | serve | reset-admin-password | purge-expired
  config.py          settings from environment, data-dir creation, secret load/create
  database.py        connection, WAL, transactions, migrations, storage errors
  migrations.py      migration 001: app_state, administrators, admin_sessions,
                     visitor_sessions, enquiries, enquiry_submissions;
                     migration 002: documents, document_versions, chunks
  bootstrap.py       bootstrap report, storage and Ollama probes
  auth.py            password hashing, sessions, CSRF, cookies, login throttle
  clock.py           single time source (replaceable in tests)
  errors.py          error envelope and shared codes
  api/visitor.py     POST /api/visitor/session, POST /api/enquiries,
                     chat conversations/messages/citations
  api/admin.py       login, logout, session, health, list, detail, PATCH, DELETE,
                     documents CRUD, upload, preview, publish/unpublish, retry
  adapters/          document_parsers.py (bounded PDF/DOCX/TXT), local_models.py
                     (OllamaGateway, ModelGate, deadlines, fingerprints)
  services/enquiries.py  validation, idempotency, rate limit, transitions, delete, purge
  services/knowledge.py  document lifecycle, publication authority, snapshot/revalidation
  services/ingestion.py  background extraction→embedding worker, startup recovery
  services/assistant.py  in-memory conversations, retrieval, grounded answers, citations
  templates/         landing, enquiry, sign-in, admin shell, inbox, detail, documents
  static/js/         common.js, visitor.js, admin_common.js, admin_login.js,
                     admin_inbox.js, admin_detail.js, admin_documents.js  (no inline scripts)
  static/css/app.css design tokens from PRD §5.3
tests/               61 tests across submission, validation, inbox, retention, security,
                     pages, documents, publication and chat
docs/                PRD.md, decisions.md, implementation-status.md, evidence/b1/
data/                live local state (gitignored): secret.key 0600, studioguide.sqlite3,
                     uploads/, logs/
```

## 4. Executed evidence

### 4.1 Readiness check

```text
$ .venv/bin/python -m app.cli check
StudioGuide readiness check
  mode         : demo
  origin       : http://127.0.0.1:8000
  data dir     : /Users/jefferson/agent-trial/data
  permissions  : 0o700
  secret       : present
  storage      : writable
  database     : schema 1, 1 administrator(s)
  ollama       : models present
  qwen3:4b   : present
  nomic-embed-text:v1.5 : present
Core readiness: OK (documents and chat are not part of this slice).
```

`bootstrap` was run twice and reported `secret created: already present` and
`app_state: already present` the second time, so it is idempotent.

### 4.2 Test suite

```text
$ .venv/bin/python -m pytest
61 passed
```

Coverage of the important contracts: duplicate same key returns the same reference,
conflicting payload returns 409, the sixth new submission in an hour returns 429 while a
retry of an existing key at the limit still succeeds, tombstones still consume quota,
retention hides and purges, stale row versions return 409, delete returns 204 and a later
retry returns 410, Origin/CSRF/content-type/session guards return 403/415/401, oversized
bodies return 413, headers include CSP/nosniff/DENY/no-store.

### 4.3 Live walkthrough (real HTTP against the running server)

| Step | Observed |
|---|---|
| Landing page | `200`, notice contains "available to the team for 30 days" |
| Visitor session | `200` with CSRF token and 24-hour expiry |
| Submit enquiry | `201`, reference `cb4a279b-…`, status `new` |
| Repeat identical request | `200`, **same reference and same `saved_at`** (no duplicate row) |
| Admin sign-in | `200`, idle expiry 30 min, absolute expiry 8 h |
| Inbox list | `total: 1`, counts `{all:1,new:1,in_progress:0,handled:0}` |
| `new → in_progress` | `200`, row_version 2 |
| `in_progress → handled` | `200`, row_version 3 |
| `handled → in_progress` (reopen) | `200`, row_version 4 |
| Delete | `204` |
| Detail after delete | `404` |
| Retry submit after delete | `410 SUBMISSION_UNAVAILABLE` |

### 4.4 Ollama stopped

Ollama was killed and the enquiry path repeated before restarting it:

```text
ollama_http = 000 (down)
submit enquiry  -> 201  {"reference": "0dd4ff8c-…", "status": "new"}
admin health    -> {"reachable": false, "generation_present": false,
                    "embedding_present": false, "detail": "unavailable: URLError",
                    "used_by_this_slice": false}
```

After restart, `/api/admin/health` reported `reachable: true` with both models present,
still `used_by_this_slice: false`. Nothing in this slice claims AI is working.

### 4.5 Conflicts and request hardening (live)

| Attempt | Result |
|---|---|
| Two-tab edit: tab B changes v1 → v2, tab A reuses v1 | `409 STALE_RECORD` |
| `PATCH` with `Origin: http://evil.example` | `403 REQUEST_NOT_ALLOWED` |
| `PATCH` with no `X-CSRF-Token` | `403 REQUEST_NOT_ALLOWED` |
| Foreign `Host` header | `403 REQUEST_NOT_ALLOWED` |
| Text/plain body on sign-in | `415 UNSUPPORTED_MEDIA_TYPE` |
| JSON body over 64 KB | `413 REQUEST_TOO_LARGE` |

### 4.6 Browser checks (headless Chrome via Playwright)

Run at 360, 768 and 1440 px, plus a 720 px viewport to represent 200% zoom at 1440 px:

- Horizontal overflow: **0 px on every page at every width** (landing, enquiry, sign-in,
  inbox, system, documents, enquiry detail).
- Assistant panel with the model service irrelevant to B1: contains
  "not available in this build" — no fake chat.
- Tab order begins with the skip link, then brand, navigation, name, email, enquiry and
  the notice checkbox.
- Empty submit moves focus to the name field.
- Real sign-in redirects to `/admin/enquiries` and loads rows.
- Contrast measured from computed colours: body 7.24:1, muted 7.24:1, primary button
  6.29:1, error text 5.91:1, heading 17.06:1 — all above 4.5:1.
- Focus ring: 2 px solid, 2 px offset. Card radius 12 px, field radius 8 px. The primary
  buttons sampled were at least 44 px high.
- No console errors after adding the local SVG favicon (the first run exposed a
  `/favicon.ico` 404; fixed and re-run to `UI_CHECK_OK`).

Screenshots from this run: `docs/evidence/b1/*.png` (landing, enquiry, admin inbox,
admin detail, admin system at each width).

### 4.7 Current local state (demo data only)

One fictional enquiry remains from the offline check — "Offline Check", status
`in_progress`, version 2 — plus one deleted tombstone from the walkthrough. All names,
addresses and text are fabricated for testing. No real contact data is present.

To start clean: stop the server, remove `data/`, then run `bootstrap`, `create-admin`
and `serve` again.

### 4.8 B2/B3 live walkthrough (real browser, published demo document)

The published document is `demo/studio-services.txt` ("Services and packages", 5
paragraphs). Observed end-to-end in headless Chrome against the running server:

| Step | Observed |
|---|---|
| Upload with no file chosen | Inline error at the Upload button: "Step 1 first: choose a file above…" (no modal, no page jump) |
| Interrupted version after restart | Startup recovery marks it `failed`/`INTERRUPTED` with a visible **Try again** button instead of spinning forever |
| Retry → ready | 5/5 passages embedded; preview appears automatically and contains `350,000` |
| Publish (tick + green button) | `200`; badge "Visitors can see this"; homepage link offered |
| Homepage chat: "What does the Website Starter package cost?" | "The Website Starter package starts at NGN 350,000" with source **Services and packages — Paragraph 3**; expanding it shows the exact paragraph. 4–18 s depending on model warmth |
| Follow-up: typical project length | Grounded multi-part answer (15–20 business days Starter; 4–6 weeks Growth) citing Paragraph 3 |
| Console / page errors | none |

Three compounding bugs were found and fixed during this walkthrough (decisions
I21–I23): the embedding client crashed on construction (`keep_alive="30m"` is
invalid for embeddings) and stranded versions in `embedding`; the document-list
payload omitted `permitted_actions`, so the admin page rendered no
Publish/Retry buttons at all; and `qwen3:4b` spent its whole token budget inside
`<think>` reasoning, returning empty content for every chat answer. Each has a
regression test. The chat panel layout was also reworked so the question form is
always visible and the transcript — not the intro text — gets the space once a
conversation starts (I24).

### 4.9 Current live state

The demo document above is **published** in the live local data directory, so the
homepage assistant answers questions about services and packages right away. The
data directory is still purely local demo state.

### 4.10 Simpler chat UI and faster answers

The form-like chat panel was replaced with a plain message thread (I27), and the
default answer model was changed to `qwen3:1.7b` after timing both models (I26).
Observed in headless Chrome against the running server:

| Check | Observed |
|---|---|
| Chat screen | One greeting bubble, right-aligned visitor bubbles, left-aligned assistant bubbles, one pinned Message bar; no suggestion chips or standalone action buttons in the empty state |
| Send behaviour | Send stays disabled until text is typed; Enter sends, the up-arrow button sends, and typing dots appear immediately |
| "What does the Website Starter package cost?" | Correct NGN 350,000 answer with expandable source in 6.7 s including retrieval |
| Follow-up timeline question | Correct 15–20 business days / 4–6 weeks answer in 5.1 s |
| Source expansion | Exact published paragraph loaded inside the assistant bubble |
| Console / page errors | none |

Direct model timing explained the original wait: `qwen3:4b` generated about
5.7 tokens/s, while `qwen3:1.7b` generated about 12–15 tokens/s. Embedding the
question took well under a second, so model choice — not the page or network — was
the bottleneck.

### 4.11 Maya, source-free answers and the revamped homepage

Three user-requested changes landed together (decisions I28–I30), verified by
the automated suite (66 tests passing) and headless-Chrome runs against the
live server:

| Check | Observed |
|---|---|
| Chat opening | “Hi there! I'm Maya, the studio assistant. What's your name?” |
| Greeting flow | Visitor replies “Ada” → “Lovely to meet you, Ada! …” instantly (0.0 s, no model call); later “Thanks Maya!” → “You're very welcome, Ada!” instantly, using the remembered name |
| Question-first flow | Asking the cost question before any name still answers correctly; Maya introduces herself in that answer and asks the visitor's name once, and a bare “Ada” reply afterwards is captured (guaranteed server-side, I29) |
| Source display | No source line, details or excerpt panel in any bubble (`sourceBoxes: 0`, no “Source:” text); the visitor sees only the answer and, where offered, the inline enquiry link (I28) |
| Homepage revamp | Hero with Maya chat preview, services, packages, process, about and CTA sections all present; mobile layout has no horizontal overflow and no console/page errors (I30) |
| Cold-start note | The first answer after a fresh Ollama start took 17.7 s (model load); warm answers remained in the earlier 5–7 s range, and all small talk is instant |

New regression tests pin the greeting → name → “how are you” → thanks →
identity flow, “Hi, my name is …” capture, the question-first guarantee, and
the revamped homepage sections.

## 5. Known limitations at this gate

- Answers take roughly 5–7 seconds on this machine once the model is warm
  (the first answer after Ollama starts can take longer while the model loads;
  greetings and name replies from Maya are instant). One in-flight request at a
  time; a second visitor during that window gets an honest "assistant is busy"
  message with retry.
- `python -m uvicorn app.main:app` does not resolve; use `python -m app.cli serve`.
- Session cookies are intentionally not `Secure` because the demo is HTTP on loopback.
- There is no CSRF-free no-JS fallback: mutations require the external JavaScript.
- `reindex` and `reset-demo` are placeholders that exit with code 2.
- Retention is enforced at read time and on startup/`purge-expired`; a long-running
  server will not remove expired rows until one of those happens.

## 6. Remaining blocker

None for B3. The next action is the user's review of this gate; B4/B5 (recovery,
reindex/reset, evaluation) begin only after that review.
