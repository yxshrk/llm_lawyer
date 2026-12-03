# LLM Lawyer

[![CI](https://github.com/yxshrk/llm_lawyer/actions/workflows/ci.yml/badge.svg)](https://github.com/yxshrk/llm_lawyer/actions/workflows/ci.yml)

An LLM-assisted document-review platform for litigation, built at the Stanford LLM × Law Hackathon
and hardened afterwards. A lawyer uploads a matter's documents; the system proposes redactions with
a label, confidence, reasoning and the exact source span, rehearses the adversarial questions each
accepted redaction will face, and reviews opposing counsel's production for weaknesses — with every
decision written to an append-only audit trail.

## What it does

Three pipelines share one case workspace and one **Case Context Memo** (parties, jurisdiction, key
issues, privilege rules…), which is injected into every LLM call.

1. **Our production** — upload PDF/DOCX/email → parse → chunk → contextualise → embed → relevancy
   triage → **redaction suggestions** under industry labels (PRIV, WP, PII, PHI, TS), each verified
   against the source text → lawyer accepts / rejects / modifies.
2. **Defence rehearsal** — for every accepted redaction, the question a judge or opposing counsel
   would ask, a suggested answer and legal basis. A consistency scan flags near-identical passages
   that were labelled differently and puts them first.
3. **Opposing production** — challenges to opposing counsel's redactions and gaps in what they
   produced, optionally grounded in live case-law search. Strictly isolated from our own documents.

A **consolidated case brief** rolls all three up into a posture verdict and ranked actions (PDF export).

## Engineering highlights

| | Where |
|---|---|
| **Span verification.** The model is *asked* for verbatim spans; the pipeline *checks*. A proposal survives only if its text occurs in the chunk it cites (exactly or modulo whitespace). Both the JSON and streaming endpoints share one batch loop, so verification can't be skipped, and the number of dropped spans is reported to the UI. Lawyer-edited spans are held to the same rule. | [`pipelines/redaction.py`](src/llm_lawyer/pipelines/redaction.py), [`api/routes/redactions.py`](src/llm_lawyer/api/routes/redactions.py) |
| **Multi-provider fallback.** OpenAI → Gemini → Groq through their OpenAI-compatible APIs, falling through on any SDK error *or* an empty 200. Per-provider kwargs (`max_completion_tokens` vs `max_tokens`) and bounded timeouts/retries mean a failing provider hands over in seconds. Each failure mode has a test. | [`llm/client.py`](src/llm_lawyer/llm/client.py), [`tests/test_llm_client.py`](tests/test_llm_client.py) |
| **Prompt caching by construction.** System prompt + Case Context Memo first (stable per case), conversation history next (append-only), and the per-question retrieved excerpts last — so each turn's request is a prefix of the next. Cached tokens are read back from `usage` and returned per message. | [`llm/prompts.py::build_chat_messages`](src/llm_lawyer/llm/prompts.py) |
| **Map-reduce summarisation.** Chunks are packed into token-bounded batches summarised concurrently under a semaphore (map), then synthesised with the case memo (reduce). Summaries are keyed by chunk ordinal, so a skipped or reordered item can't be attributed to the wrong chunk. | [`pipelines/summarise.py`](src/llm_lawyer/pipelines/summarise.py) |
| **Retrieval.** Contextual Retrieval at ingest (one LLM call per document), legal-domain `voyage-law-2` embeddings, pgvector cosine over-fetch then a `rerank-2.5` cross-encoder. Scope (document / case / own-vs-opposing) is a WHERE clause on the vector query, never a post-filter. | [`rag/`](src/llm_lawyer/rag) |
| **Embedding provenance.** The OpenAI fallback embedder emits vectors of the same width but a different space, so every chunk records the model that embedded it and queries are only compared with same-model vectors. | [`rag/embeddings.py`](src/llm_lawyer/rag/embeddings.py), [`alembic/versions/0011…`](alembic/versions/0011_chunk_embedding_model.py) |
| **Append-only audit trail, enforced by the database.** Triggers reject UPDATE/DELETE/TRUNCATE on `audit_events`; only FK actions (document deletion nulls `document_id`) pass. Audit rows are written in the same transaction as the action. Decisions of record fail closed; informational events are isolated in a savepoint so they can't break the action. | [`audit.py`](src/llm_lawyer/audit.py), [`alembic/versions/0012…`](alembic/versions/0012_audit_append_only.py) |
| **Evaluation.** A benchmark harness drives the real app in-process against a hand-labelled ground truth; checks carry severity, and asymmetric errors (relevant → "uncertain" is fine, relevant → "irrelevant" is a hard miss) are scored as such. | [`bench/`](src/llm_lawyer/bench) |

## Stack

FastAPI (async) · SQLAlchemy 2 + asyncpg · Alembic · Postgres + pgvector (Supabase) · Supabase
Storage · OpenAI / Gemini / Groq · Voyage AI (`voyage-law-2`, `rerank-2.5`) · PyMuPDF ·
python-docx · React 19 + TypeScript + Vite + Tailwind · `uv` / `npm`

## Running it

Prerequisites: Python 3.11+, Node 20.19+, [`uv`](https://docs.astral.sh/uv/), a Postgres with the
`vector` extension available (Supabase works), a Supabase Storage bucket, at least one LLM key and
a Voyage key.

```bash
# backend
cp .env.example .env          # fill in the values
uv sync
uv run alembic upgrade head
uv run uvicorn llm_lawyer.main:app --reload     # http://localhost:8000/docs

# frontend
cd web
cp .env.example .env          # optional; defaults to http://localhost:8000
npm install
npm run dev                   # http://localhost:5173
```

## Tests

```bash
uv run pytest                                   # unit tests — no network, no database
TEST_DATABASE_URL=postgresql+asyncpg://… \
  uv run pytest                                 # + integration tests on a migrated Postgres
uv run python -m llm_lawyer.bench               # scored benchmark against live models
```

* **Unit** — fallback chain, span verification, map-reduce alignment, chunker invariants, prompt
  ordering, embedding provenance, scorer semantics.
* **Integration** (`-m db`) — the append-only triggers, audit savepoint/fail-closed behaviour,
  scoped and model-partitioned retrieval, and every pipeline driven through the real FastAPI app
  and database with only the network edges (LLM, embeddings, storage) faked.
* **E2E** (`-m e2e`) — the full product against live providers; skipped unless keys and a database
  are configured.

CI runs lint, migrations (including a downgrade/upgrade round-trip), and the unit + integration
suites against `pgvector/pgvector:pg16`, plus frontend lint, type-check and build.

## Project layout

```
src/llm_lawyer/
  api/routes/      HTTP layer: validation, orchestration, NDJSON streaming
  pipelines/       framework-free logic: span verification, map-reduce summarisation
  rag/             chunker, contextualizer, embeddings, retriever, reranker, ingest
  llm/             provider client, prompt registry, conversation history
  documents/       PDF/DOCX parsing, Supabase Storage
  db/              SQLAlchemy models + session
  audit.py         audit-trail writer
  bench/           benchmark harness + scorers
alembic/versions/  schema history (0001–0012)
prompts/           curated redaction rules loaded into the redaction prompt
web/               React frontend; web/src/lib/api.ts is the only network boundary
data/              demo corpus + benchmark ground truth
```

## API

```
POST   /cases                                  GET  /cases, /cases/{id}
GET|POST /cases/{id}/memories                  PUT|DELETE /cases/{id}/memories/{mid}
GET    /cases/{id}/documents?production_type=own|opposing
POST   /documents  (multipart: file, case_id, production_type)
GET    /documents, /documents/{id}             DELETE /documents/{id}
POST   /cases/{id}/emails                      POST /cases/{id}/emails/{eid}/materialize

POST   /cases/{id}/relevancy/stream                        NDJSON
POST   /documents/{id}/redactions/stream | /run            NDJSON | JSON
GET    /documents/{id}/redactions              PATCH /redactions/{rid}
POST   /cases/{id}/qa/run                                  NDJSON
GET    /cases/{id}/qa                          PATCH /redaction_challenges/{cid}
POST   /documents/{id}/memo/stream | /memo                 NDJSON | JSON
POST   /documents/{id}/strengths_weaknesses
POST   /documents/{id}/opposing_review/stream              NDJSON
POST   /cases/{id}/consolidated/stream                     NDJSON
GET    /cases/{id}/consolidated.pdf
POST   /chat   {message, document_id | case_id, conversation_id?}
GET    /cases/{id}/audit, /cases/{id}/audit.csv
```

## Known limitations

* **No authentication.** Single-tenant demo; the audit `actor` is a role string, not a user.
  Per-user access would put the permission predicate into the retrieval query alongside the
  existing scope filters.
* **Ingestion is synchronous**, inside the upload request — fine for tens of pages, wrong for
  hundreds. It belongs in a job queue with a progress row.
* **Lexical search is indexed but not ranked.** Ingest writes a weighted `tsvector` (context `A`,
  text `B`); retrieval doesn't yet fuse it with the dense results (reciprocal rank fusion is the
  intended approach, since the two scores aren't on one scale).
* **No OCR** — scanned PDFs are rejected as having no extractable text.
* **The Voyage circuit breaker is per-process** and time-based, not shared or error-rate based.
* **The benchmark ground truth is one hand-labelled case** — it catches regressions, it doesn't
  establish absolute quality.

## Troubleshooting

* **`TimeoutError` during migrations** — the network blocks outbound 5432; use another network.
* **`socket.gaierror` on the database** — the direct `db.*.supabase.co` host is IPv6-only; use the
  session-pooler URI (`aws-*.pooler.supabase.com`) with the `postgresql+asyncpg://` scheme.
* **`insufficient_quota`** — add billing to the OpenAI key or rely on the Gemini / Groq fallback.
