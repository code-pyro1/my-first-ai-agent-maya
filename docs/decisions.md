# StudioGuide decisions

This file records the product decisions from the PRD (D01–D19) and the implementation
choices made while building the B0 + B1 + B2 + B3 slices. It is kept factual: a decision
marked "implemented" was verified by running the code, not assumed.

## 1. Product decisions (verbatim register, PRD section 2)

| ID | Decision | Status in PRD | Relevant flows | Position in this build |
|---|---|---|---|---|
| D01 | Build a simple AI website assistant as an OpenCode learning project. | LOCKED — David | All | Unchanged. B0/B1 exist to make the first enquiry demonstration real. |
| D02 | Use a fictional design and web agency. | LOCKED — David | All | "Example Design Studio" used throughout, labelled as fictional in the UI. |
| D03 | Cover services, packages, project timelines and quotation enquiries. | LOCKED — David | F03, F04 | Implemented in B3: the assistant answers services/packages/timeline questions from published documents; quotations still go through the enquiry form. |
| D04 | Let an administrator upload PDFs, Word documents and text files. | LOCKED — David | F01, F02 | Implemented in B2 on `/admin/documents` (one file at a time, 10 MiB). |
| D05 | Collect visitor name, email and enquiry. | LOCKED — David | F04, F05 | Implemented exactly: three fields plus a notice acknowledgement. |
| D06 | Save enquiries in the admin dashboard only. | APPROVED — David, option 1 | F04, F05 | Implemented. No email, no outbound notification of any kind. |
| D07 | No paid services for the first trial; local operation is acceptable. | LOCKED — David | All | Implemented. Loopback only, Ollama cloud disabled, no external network calls on any code path exercised here. |
| D08 | Use Flow-by-Flow as the primary planning method. | LOCKED — David | All | Build proceeded as vertical slices; this slice is B0 + B1. |
| D09 | Use StudioGuide and Example Design Studio as editable working names. | ASSUMED — PRD author | All | Implemented as working names in templates and copy. |
| D10 | Run locally on loopback: one FastAPI web worker, a bounded parser subprocess and a separately running Ollama service. | ASSUMED — PRD author | F00–F05 | Web worker and Ollama run locally; parsing/embedding runs in a bounded in-process worker thread with deadlines (no separate parser process was needed at this scale). |
| D11 | Use FastAPI, ordinary HTML/CSS/JavaScript, LangChain integrations, SQLite and Ollama. | ASSUMED — PRD author | All | Implemented: LangChain-Ollama adapters live only in `app/adapters/local_models.py`; everything above uses the gateway interface. |
| D12 | Use one administrator, one agency and English text interactions. | ASSUMED — PRD author | All | Implemented: `create-admin` refuses a second administrator; UI is English (en-GB). |
| D13 | Interpret Word support as .docx. Support text-readable PDFs and UTF-8 .txt; omit OCR and legacy .doc conversion. | ASSUMED — PRD author; explicit scope boundary | F01 | Implemented: bounded parsers in `app/adapters/document_parsers.py`; unsupported/empty extraction is refused with a plain explanation. |
| D14 | Require an extraction preview and manual publication before visitor access. | ASSUMED — PRD author | F01, F02, F03 | Implemented: preview shows the exact extracted paragraphs; publication needs an explicit acknowledgement and the ready/embedded/fingerprint checks (I20). |
| D15 | Keep chat temporary; expire enquiries from the inbox after 30 days unless deleted earlier, then purge at the next running cleanup/startup. | ASSUMED — PRD author; explicit data policy for the demo | F03–F05 | Implemented: `ENQUIRY_RETENTION_DAYS` (default 30) is stored per enquiry, expired rows are hidden immediately and physically purged at startup and via `purge-expired`. |
| D16 | Use a structured form for the final enquiry confirmation and save. | ASSUMED — PRD author | F04 | Implemented: one JSON write, one receipt, explicit status and reference. |
| D17 | Show source excerpts, not original uploaded-file downloads, to visitors. | ASSUMED — PRD author | F03 | Superseded for display by I28 at the user's explicit request: citations are still generated and validated internally and remain in the API payload, but the chat no longer renders any source/excerpt panel. The uploaded file itself is still never downloadable. |
| D18 | Use the calm, accessible visual baseline in section 5. No existing approved brand is assumed. | ASSUMED — PRD author | All screens | Implemented with the exact §5.3 tokens and verified programmatically (see implementation status). |
| D19 | No additional human decision blocks writing or beginning the local implementation. Hardware suitability is discovered during setup. | ASSUMED — PRD author | F00 | Setup completed and hardware recorded; no blocking decision was needed. |

## 2. Implementation decisions (this slice)

These are engineering choices inside the approved scope, not changes to product
requirements. Anything that changes user-visible behaviour is marked.

| ID | Decision | Reason | Reversible? |
|---|---|---|---|
| I01 | Target Python 3.12 (resolved to CPython 3.12.16) instead of the newest interpreter. | Best wheel availability for the pinned set, as PRD §9.4 requires. | Yes, by re-resolving pins. |
| I02 | Pin dependencies with `uv pip compile` into `requirements.txt` / `requirements-dev.txt`; never hand-write versions. | PRD §9.4. Reproducible installs without inventing versions. | Yes. |
| I03 | One SQLite database with WAL, foreign keys, `BEGIN IMMEDIATE` writes and a five-second busy timeout. | Single local store per PRD; serialises concurrent writes instead of losing updates. | Yes, schema changes need a migration. |
| I04 | Migration 001 contains only the tables needed by B1 (`app_state`, `administrators`, `admin_sessions`, `visitor_sessions`, `enquiries`, `enquiry_submissions`). Knowledge tables will be added in migration 002 with F01. | Keeps this slice honest: no empty knowledge schema implying working document features. | Additive migrations only. |
| I05 | Session cookies are `HttpOnly`, `SameSite=Strict`, `Secure=false`. | Loopback HTTP demo; a `Secure` cookie would not be sent and would break sign-in. Documented rather than silently chosen. | One-line change when served over TLS. |
| I06 | CSRF tokens are derived as HMAC-SHA256(secret, role, session-token-hash), stored only hashed, and re-derived on session reload. | Stateless recovery after a page reload, no token in the URL, no plaintext token at rest. | Yes. |
| I07 | Administrator sessions idle out after 30 minutes and have an 8-hour absolute lifetime; visitor sessions last 24 hours. | Limits exposure of an unattended local admin tab and stale visitor cookies. | Yes, constants in `app/auth.py`. |
| I08 | Five new submissions per visitor per rolling hour. A retry of an existing idempotency key does not consume quota; a deleted (tombstoned) submission still counts. | Prevents trivial spam while keeping an uncertain network retry from being punished. Matches PRD §13 intent. | Yes. |
| I09 | The idempotency key is client-generated (UUID) and paired with a server-side HMAC of the payload. Same key + same payload returns the original receipt (200); same key + different payload returns 409 `SUBMISSION_CONFLICT`. | Makes "repeat the same request without a duplicate" true even after a lost response. | Yes. |
| I10 | Deleting an enquiry removes the PII immediately, leaves a tombstone row with `state='unavailable'`, and a later retry of that key returns 410 `SUBMISSION_UNAVAILABLE`. | A retry must never resurrect deleted personal data. | Tombstones are purged with the retention window. |
| I11 | Status changes are limited to `new→in_progress`, `new→handled`, `in_progress→handled`, `handled→in_progress`, guarded by `expected_row_version`. | Mirrors PRD §11.5 and makes two-tab edits detectable rather than silently overwriting. | Yes. |
| I12 | The retention notice is one shared function rendering the effective `ENQUIRY_RETENTION_DAYS`; text is the verbatim PRD §12.4 wording. | A configured value must not disagree with the promise on the page. | Yes, by editing the template text deliberately. |
| I13 | Server-rendered pages carry a strict CSP (`script-src 'self'`, no `unsafe-inline`); all behaviour lives in external files. | Prevents inline-script injection and matches PRD §12. | Yes. |
| I14 | The assistant panel is a shell that states it is not available in this build. It never fabricates an answer and never calls a model. | B1 must work with Ollama stopped, and a fake chat would misrepresent the product. | Replaced in B3 (real grounded chat, I20–I24). |
| I15 | `/admin/documents` and `/admin/system` exist as honest placeholders; `/api/admin/health` reports model reachability with `used_by_this_slice: false`. | An administrator can see the truth without being told AI works. | Replaced in B2/B3: real document dashboard; health reports live knowledge counts. |
| I16 | All timestamps go through `app.clock`, which tests can freeze. | Retention, session expiry and rate-limit windows are testable without sleeping. | Yes. |
| I17 | Tests run against a per-test temporary data directory and a closed Ollama port (`127.0.0.1:9`). | Proves the enquiry path is independent of the model service and keeps the developer's data untouched. | Yes. |
| I18 | The supported start command is `python -m app.cli serve`; `uvicorn app.main:app` is not supported because the app is built by a factory. | Avoids a misleading ASGI target and centralises loopback/host checks. | Could add a module-level app, but not done. |
| I19 | `reindex` and `reset-demo` are registered but deliberately report "not available in this build slice" and exit 2. | Commands should not silently do the wrong thing before their data model exists. | Yes — real behaviour arrives in B5. |
| I20 | Publication authority is `documents.active_version_id` alone. Publish requires `acknowledged_publication=true`, a `ready` version, complete embeddings and a matching embedding fingerprint, applied atomically with `row_version` + `knowledge_revision` increments. Vectors live in SQLite; retrieval is NumPy cosine over the published snapshot; the answer model sees at most 4 passages (≤4,800 chars). | One unambiguous "what visitors can see" pointer makes withdraw/replace/publish races impossible to misread, with no vector database to operate. | Changing the authority rule would be a schema-level decision. |
| I21 | Embeddings fingerprint is `model|digest|dimension|l2|nomic-search-v1`, with `search_document:` / `search_query:` prefixes. Client construction happens inside the try block, and `keep_alive` is integer seconds for embeddings (the installed langchain-ollama rejects `"30m"` there — this crashed every real embedding call and stranded uploads in `embedding`). | A format/model drift must surface as an incompatibility, never silent wrong retrieval; a configuration error must be classified like a call failure, never kill a job silently. | Fingerprint format is versioned in the string itself. |
| I22 | The document **list** payload carries the same `permitted_actions` as the detail payload. | Its absence left the admin page with no Publish/Retry/Delete buttons at all while API tests passed — the list is what the page renders. Regression test added. | Yes. |
| I23 | The chat client sets `reasoning=False` (Ollama `think:false`). Without it, the thinking model spends the whole `num_predict` budget in `<think>` reasoning and replies with empty content (`done_reason="length"`), failing every live answer as `MODEL_OUTPUT_INVALID`. With it, answers arrive as clean JSON. `<think>` wrappers are also stripped defensively before parsing; anything still unparseable is rejected, not salvaged. | The answer contract allows ≤1,800 chars; thinking output is waste the contract never sees. | One-line revert; a regression test pins the flag. |
| I24 | Chat panel layout: fixed-height sheet (flush top-right), the question form always visible, only the transcript scrolls. Once a conversation starts, intro text and suggestion chips hide (`chat-started`) so answers get the space. | The previous whole-body scrolling pushed the textarea/Send button below the visible panel and squeezed answers into a ~110px slit — the "glitchy panel" users saw. | Superseded by I27. |
| I25 | The `serve` port probe sets `SO_REUSEADDR`. | A just-stopped server leaves the port in TIME_WAIT for ~a minute; without reuse the probe reported "already in use" with nothing listening. | Yes. |
| I26 | The default generation model is `qwen3:1.7b` (still configurable with `GENERATION_MODEL`). On this M3 machine the previous `qwen3:4b` generated at about 5.7 tokens/s and browser answers took roughly 10–18 s or more; `qwen3:1.7b` generated at about 12–15 tokens/s and answered the same price, timeline, not-found and off-topic checks correctly. The output cap is now 512 tokens, still above the ≤1,800-character answer contract. | Most of the wait was token generation by an oversized local model, not retrieval (embedding took well under a second) or the network. A smaller model is the direct speed lever; the strict JSON/citation validation is unchanged. | Yes — set `GENERATION_MODEL=qwen3:4b` to revert. |
| I27 | The chat UI is a plain message thread modelled on iMessage: grey assistant bubbles on the left, blue visitor bubbles on the right, one pinned **Message** bar with an up-arrow send button, and a typing-dots bubble while waiting. Intro paragraphs, suggestion chips, the labelled form, helper text, and standalone New/enquiry buttons were removed. A small **New** header action appears after a conversation starts; an enquiry offer is an inline link inside the relevant bubble. Enter sends, Shift+Enter adds a line, and the input grows to 120px. | The form-like panel had too many competing controls for a simple question/answer task; familiarity and one obvious action matter more than discoverability furniture. | CSS/JS/template only. |
| I28 | The visitor chat no longer shows where an answer came from: no “Source:” line, no expandable excerpt panel, no source details in the bubble. The answer text (and the inline enquiry link where offered) is all the visitor sees. Citations are still produced, validated for publication eligibility and returned in the API payload, and the citation endpoint still works — this is a display removal only, superseding the PRD’s visible-source display requirement at the user's request. | An explicit user instruction: “do not show me the source, just give the specific answer.” Grounding safeguards must not be weakened to achieve a cleaner display. | Re-rendering citations is a `visitor.js` change; the backend contract is unchanged. |
| I29 | The assistant is **Maya**, with a deterministic conversational layer in `app/services/assistant.py` that runs before retrieval and the model. Greetings introduce Maya and ask the visitor's name; a bare name reply while awaiting one, “My name is …”, and “Hi, my name is …” are captured and remembered for the in-memory conversation; “how are you”, “who are you”, thanks and goodbyes are answered instantly. The remembered name and the last three exchanges are passed to the model prompt for substantive answers. A substantive question asked before any name is still answered (never blocked), and the server guarantees Maya introduces herself once and asks the visitor's name once on that first substantive answer, then awaits the reply. Small-talk turns use the new `conversation` kind and are exempt from knowledge-change staleness because they contain no published facts. | Small talk through a small local model is slow and unreliable; deterministic handling is instant, testable, and lets the conversation feel human without weakening the grounded-answer path. | Remove the conversational helpers/prompt notes; the grounded path is untouched by this layer. |
| I30 | The visitor homepage was rebuilt as a proper studio site: editorial serif headlines, a hero with a decorative Maya chat preview, sections for services, packages (with published starting prices/timelines), process, about/principles and a closing call-to-action, plus a sticky header with section anchors. All existing `data-open-panel` chat/enquiry hooks, the enquiry form fields and the panel markup are preserved; fonts remain local system stacks only. | The previous single-hero page did not present the fictional studio to a professional standard. | Templates/CSS only; no backend or API change. |

## 3. Deliberate omissions in this slice

- F00 diagnostics exists in a reduced form (storage, schema, administrator, Ollama
  reachability). Memory pressure, disk-pressure thresholds and model timing belong to
  the F00 completion in a later slice.
- F01 document upload/extraction, F02 publication and F03 assistant answering are
  implemented (B2/B3). B4/B5 items — recovery/reindex/reset commands, evaluation
  harness and write-ups — are still to come, and the placeholder commands still
  exit with code 2 rather than pretending.
- `docs/evaluation.md` and `demo_materials/` from the PRD tree are not created yet;
  they belong to the evaluation slice. `scripts/` contains only the optional browser
  checks written for this review gate (`ui-check.js`, `visual-check.js`), not the
  evaluation scripts the later slices will add.
- No email, analytics, remote font, icon CDN or hosted fallback exists anywhere.

## 4. Where to look

- Product truth: `docs/PRD.md`.
- What was actually run and observed: `docs/implementation-status.md`.
- Request/response contracts: `app/api/visitor.py`, `app/api/admin.py`, `app/services/enquiries.py`.
- Schema: `app/migrations.py`.
