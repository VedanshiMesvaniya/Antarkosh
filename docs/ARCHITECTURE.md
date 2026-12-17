# Antarkosh Deep Architecture & Context Map

This document is the **definitive architecture and data-flow guide** to the Antarkosh project. Paired with `CLAUDE.md` (engineering conventions and coding standards), it describes how every subsystem, pipeline stage, safety guardrail, provider route, and frontend view actually operates in the current codebase.

---

## 1. Core Architecture Philosophy

Antarkosh is an enterprise-grade **Hybrid Document RAG & Multi-Database Cognitive Text-to-SQL** platform built around a core operational constraint: **operate entirely on free-tier LLM APIs paired with local embeddings/reranking while rivaling paid enterprise systems in accuracy, tenant safety, latency, and resiliency.**

Key architectural pillars:
- **Dynamic Multi-Provider LLM Routing (`config/providers.yaml`, `src/core/provider_client.py`):** Workloads are routed by task complexity across **OpenRouter**, **Groq**, **Google Gemini**, and **NVIDIA NIM** with comma-separated multi-key rotation, non-sleeping deferred failure recording, `413` circuit-breaker exemption, and automatic failover.
- **Local Semantic Indexing & Reranking (`src/rag/stages/s10_embeddings.py`, `src/rag/retrieval.py`):** Document embeddings (**`BAAI/bge-m3`** 1024-dimensional dense + sparse lexical vectors) and cross-encoder reranking (**`BAAI/bge-reranker-v2-m3`**) run locally in-process via `FlagEmbedding`, backed by **Qdrant** (Cloud or local, with in-memory fallback for ephemeral dev runs).
- **Zero-ORM JSON Application State + Durable Vector Registry:** Chat history, messages, settings, and sessions use atomic cross-platform file-locked JSON files in `data/` (`src/core/state.py`, `src/core/file_lock.py`). Document identity and version lineage live durably in Qdrant (`Antarkosh_documents` collection via `src/rag/metadata_store.py`).
- **Multi-Database Cognitive Text-to-SQL (`src/sql/`):** Connects read-only to **5 SQL engines** (**SQLite**, **MySQL**, **PostgreSQL**, **Microsoft SQL Server**, and **Oracle**) with isolated per-database knowledge packs (`databases/<db_id>/`), an automated 12-phase schema sync orchestrator, AST validation, and multi-stage safety guards.
- **Session Isolation & Access Control (`src/api/auth.py`, `src/api/db_resolution.py`):** Enforces cookie-based sessions (`alpha_session`), private owner-scoped chats, per-document `allowed_users`, and per-database `allowed_users` (routing regular users with no assigned database automatically to document-only RAG).

---

## 2. System Architecture & Flow Diagrams

### 2.1 High-Level Component Architecture

```mermaid
flowchart LR
    UI["Antarkosh UI (React 19 / Vite 8 / Zustand 5)"]
    API["FastAPI Service (src/main.py, src/api/*)"]
    CLI["Antarkosh CLI (src/cli.py)"]

    subgraph Core["Core Orchestration & Compute"]
        AUTH["Auth & DB Resolver (auth.py, db_resolution.py)"]
        QP["QueryPipeline (src/pipeline/query.py)"]
        ING["IngestionPipeline (src/rag/ingestion.py)"]
        SYNC["Sync Orchestrator (src/sql/sync + src/sql/sa)"]
        LOCAL["Local ML (BAAI/bge-m3 + bge-reranker-v2-m3)"]
        PR["ProviderRouter + RateLimiter + CircuitBreaker"]
    end

    subgraph Providers["Free-Tier LLM Providers"]
        OR["OpenRouter (Gemma 4 31B/26B, Nemotron VL)"]
        GR["Groq (Qwen 3.8 27B SQL-only, GPT-OSS 120B)"]
        GM["Google Gemini (3.6 Flash SQL, 3.1 Flash-Lite)"]
        NM["NVIDIA NIM (Nemotron 3.5 Lightning / Ultra / VL)"]
    end

    subgraph Storage["Storage, State & Data Sources"]
        QD["Qdrant (Antarkosh chunks + schema + Antarkosh_documents)"]
        JSON["Local State (data/chats, messages, sessions, traces)"]
        PACKS["Per-DB Knowledge Packs (databases/db_id/*)"]
        DBS["5 Read-Only SQL Engines (SQLite, MySQL, Postgres, MSSQL, Oracle)"]
    end

    UI --> API
    CLI --> QP
    CLI --> ING
    API --> AUTH
    AUTH --> QP
    API --> ING
    API --> SYNC
    QP --> LOCAL
    ING --> LOCAL
    QP --> PR
    ING --> PR
    SYNC --> PR
    PR --> OR
    PR --> GR
    PR --> GM
    PR --> NM
    ING --> QD
    QP --> QD
    API --> JSON
    SYNC --> PACKS
    SYNC --> DBS
    QP --> PACKS
    QP --> DBS
```

### 2.2 End-to-End Query & Hybrid Text-to-SQL Flow

```mermaid
flowchart TD
    REQ["User Query + alpha_session Cookie"] --> RES["resolve_query_target: Admin active DB / Single assigned DB / Unassigned -> RAG-only"]
    RES --> SC["Layer 1 Semantic Cache (db_id:scope_key|acl, cos >= 0.95) in query()"]
    SC -->|Cache Hit| OUT["Return QueryResult (0 LLM tokens)"]
    SC -->|Cache Miss| FU["Follow-up Check + Rewrite (fast_support, tables stripped from history)"]
    FU --> MODE["_classify_auto_mode (sql / rag / hybrid)"]

    MODE -->|effective_mode == sql| CL["Pre-SQL clarify.py (auto_clarify_apply / clarify_shadow)"]
    CL -->|Clarification Needed| ASK["Return Clarification Question (no SQL run)"]
    CL -->|Proceed| SQLB["SQL Branch (SQLRetriever.retrieve)"]

    MODE -->|effective_mode == rag| RAGB["Document Branch (Retriever RRF top-150 + ACL filter)"]
    MODE -->|effective_mode == hybrid/mix| PAR["Hybrid Decompose + asyncio.gather(SQL Branch, RAG Branch)"]

    subgraph SQLFlow["Cognitive Text-to-SQL Engine (src/sql/)"]
        RC["Per-Process _result_cache (256 entries, 300s TTL)"] --> SR["Schema RAG + Policy Glossary + Table Authority + Join Bridges + Schema Contract (4K budget)"]
        SR --> GEN["generate_sql (groq/qwen3.8-27b -> gemini-3.6-flash) + Safeguards 1-5"]
        GEN --> AST["AST Gates: sql_safety, ColumnRegistry, ResultValidator, type_check"]
        AST -->|Validation or DB Error| REP["Delta Repair Loop (up to 3 attempts, <= 500 repair tokens)"]
        REP --> AST
        AST -->|Valid| FAN["fanout.py Shadow Warning (multiplied_totals_shadow) + Read-Only Exec (500-row cap, 25s timeout)"]
        FAN --> VAL["Empty Check (value_check + empty_result_classifier + advisory_links)"]
    end

    SQLB --> SQLFlow
    PAR --> SQLFlow
    PAR --> RAGB

    SQLFlow --> MERGE["Stage 13: Rerank Doc Chunks (bge-reranker-v2-m3) & Pin SQL Chunks"]
    RAGB --> MERGE
    MERGE --> SYN{"Stage 14 Output Strategy"}
    SYN -->|database_only / fast_path| DIRECT["sql/direct or fast_path (COUNT/SUM/LIST) — 0 synthesis LLM tokens"]
    SYN -->|Hybrid or Explanation| LLM["Synthesis LLM (doc chunks only in hybrid; markdown tables stripped + SQL table appended)"]
    DIRECT --> GUARD["Citation / Temporal / Schema Guards + Traces + JSONL Telemetry"]
    LLM --> GUARD
    GUARD --> STREAM["Antarkosh UI: SSE ThinkingTrace, Citations, 10-Row Markdown Table (500-row Excel/PDF)"]
```

### 2.3 Automated 10-Stage Ingestion & 12-Phase Schema Sync Flows

```mermaid
flowchart LR
    subgraph DocIngest["Document Ingestion (src/rag/ingestion.py)"]
        U["File Upload / data/inbox"] --> H["SHA-256 Content Lock & Dedup (IngestionRegistry)"]
        H --> S1["s01 MIME + s02 Structural/Semantic Classify"]
        S1 --> S2["s03 Parse (PyMuPDF, Office) + s04 Vision OCR"]
        S2 --> S3["s05 Layout + s06 pdfplumber/Vision Tables + s07_s08 Visuals"]
        S3 --> S4["s09 Semantic Chunking (500 tok, 12% overlap) -> s10 Local BGE-M3"]
        S4 --> S5["s11 Qdrant Upsert (Antarkosh + Antarkosh_documents)"]
    end

    subgraph DBSync["Multi-DB Schema Sync (src/sql/sync + src/sql/sa)"]
        C["Admin DB Connect / Sync"] --> LK["SyncGuard Lock + Version Snapshot (.sync/versions)"]
        LK --> P1["catalog + procedures + sp_mining (sp_evidence, column_hints, policy_glossary)"]
        P1 --> P2["relationships (11 detectors + optional data_evidence) + table_profiles + join_paths"]
        P2 --> P3["column_meaning (LLM schema_sync) + hints + soft_delete_evidence"]
        P3 --> VALS["validate_generation + Qdrant Schema Chunk Upsert (db_id) + Activate db.yaml"]
    end
```

---

## 3. Repository Map & The Engine Room (`src/core/`, `src/utils/`)

### Repository Layout

```text
Antarkosh/
├── src/                    # FastAPI backend, API routes, RAG, Multi-DB SQL engine, guards & utils
├── Antarkosh_UI/           # React 19 + Vite 8 + Zustand 5 frontend source
├── frontend/               # Compiled static SPA served directly by FastAPI (from Antarkosh_UI build)
├── config/                 # providers.yaml, feature_flags.example.yaml, features.yaml, iso/glossary JSONs
├── databases/              # Per-DB knowledge packs (erp_main, _template, plus local DB packs)
├── evals/                  # Shared cross-DB benchmark runners (run_eval.py, run_full_eval.py)
├── scripts/                # Operational scripts (analytics/, db/, eval/, golden/, ops/, rollout/, sync/)
├── tests/                  # pytest suite (sql/, rag/, core/, api/) + golden regression sets (golden/)
├── docs/                   # Architecture, deployment, Multi-DB guide, SQL specs, agent logs
├── data/                   # Runtime JSON state, uploads, Qdrant local store, SQLite DBs (gitignored)
├── Dockerfile              # Multi-dependency slim container (CPU Torch + FlagEmbedding + bundled UI)
├── render.yaml             # Render.com web blueprint (healthCheckPath: /api/health)
├── pyproject.toml          # Dependencies, CLI script entrypoint (Antarkosh = src.cli:main), pytest/ruff config
└── CLAUDE.md               # Engineering standards and conventions
```

### `src/core/config.py`
Uses `pydantic_settings.BaseSettings` to load `.env` (`extra="ignore"` ignores removed legacy env vars such as `JINA_API_KEY` or `OCR_SPACE_API_KEY`). Key defaults include:
- **Retrieval & Context Budgets:** `retrieval_top_k=150`, `rerank_top_k=75`, `generation_context_k=10`, `max_context_tokens=6000`, `dedup_near_duplicate_threshold=0.9`, `embedding_cache_size=256`.
- **Chunking & Vision:** `chunk_target_tokens=500`, `chunk_overlap_fraction=0.12`, `ocr_confidence_threshold=0.75`, `vision_concurrency=3`, `vision_timeout_seconds=30.0`, `vision_stage_timeout_seconds=120.0`.
- **Local ML Models:** `bge_m3_model="BAAI/bge-m3"` (`max_length=1024`, `batch_size=8`), `bge_reranker_model="BAAI/bge-reranker-v2-m3"` (`max_length=512`, `batch_size=16`), both `use_fp16=False` for CPU safety.
- **Provider Selection:** `default_provider="auto"` (uses per-task order from `config/providers.yaml`; setting a specific provider pins it ahead of every chain), `openrouter_text_model` / `openrouter_vision_model` (`google/gemma-4-31b-it:free`).
- **Database Bootstrap & Safety:** `db_engine="sqlite"`, `db_query_timeout_seconds=25.0`, `sql_result_cache_ttl_seconds=300.0`, `admin_users=""`, `strict_db_ownership=False`, `cors_allow_origins="http://localhost:5173,http://127.0.0.1:5173"`.

### `src/core/provider_client.py` (Multi-Provider Routing Engine)
- **`LLMProvider` Protocol:** Unified async interface (`chat()`, `chat_stream()`, `vision()`).
- **`OpenAICompatibleProvider`:** Shared cached `AsyncOpenAI` client (`max_retries=0`) for **OpenRouter**, **Groq**, and **NVIDIA NIM** with proactive and reactive comma-separated API key rotation across `chat`, `chat_stream` (before first yielded token), and `vision`.
- **`GeminiProvider`:** Direct REST client via shared `httpx.AsyncClient` passing `x-goog-api-key` headers (no API keys in query URLs). Automatically injects `thinkingConfig` (`{"thinkingBudget": 0}` on Gemini `2.5+`/`3.0`/`3.1`, `{"thinkingLevel": "minimal"}` on Gemini `3.2+` such as `gemini-3.6-flash`).
- **`ProviderRouter` & Anti-Sleep Routing:**
  - Enforces `MIN_THINKING_MAX_TOKENS = 1024` for reasoning models (`gpt-oss`, `qwen3`, `qwq`, `deepseek-r1`, `nemotron-3`, `nemotron-nano`, `magistral`).
  - **Deferred per-pass failure recording:** If a provider has another model later in the same task chain (`_has_more_options_for_provider`), `429`/failure recording in `RateLimiter` and `CircuitBreaker` is deferred so a model-specific throttle does not put all models on that provider into cooldown if a sibling succeeds.
  - **`413` Exemption:** `413` payload-too-large errors are treated as non-transient per-model rejections (`_is_transient_failure` returns `False`, circuit breaker exempts `413`) so large prompts do not trip provider-wide circuit breakers.
  - Supports `_MAX_FALLBACK_PASSES = 2` with `_MAX_RETRY_WAIT_SECONDS = 8.0`.
  - **`build_ingestion_router()`** restricts tasks to ingestion steps with soft-pinned `preferred_provider="gemini"`.

### `src/core/rate_limiter.py` & `src/utils/circuit_breaker.py`
- **`RateLimiter` (`get_shared_rate_limiter()`):** Tracks `rpm`, `rpd`, `tpm`, and `tpd` per provider, automatically multiplying default single-key quotas by the count of comma-separated keys configured in `.env`. Single-key `DEFAULT_LIMITS`:
  - `gemini`: `15` RPM / `1,500` RPD / `1,000,000` TPM / `5,000,000` TPD
  - `nvidia_nim`: `30` RPM / `5,000` RPD / `300,000` TPM / `5,000,000` TPD
  - `groq`: `30` RPM / `2,000` RPD / `16,000` TPM / `500,000` TPD
  - `openrouter`: `15` RPM / `200` RPD / `20,000` TPM / `500,000` TPD
  - **Never sleeps on limit exhaustion:** `acquire()` raises `RuntimeError` immediately so `ProviderRouter` fails over to the next provider without stalling.
- **`ProviderCircuitBreaker` (`get_shared_circuit_breaker()`):** Trips `OPEN` after `failure_threshold=3` severe failures (`429`, `502`, `503`, `504`, timeout/connection errors) and auto-recovers after `cooldown_seconds=30.0`. Exempts `400`, `401`, `403`, `404`, `410`, `413`, and `422`.

### State, Locking, Security & Infrastructure (`src/core/`, `src/utils/`)
- **`state.py` & `file_lock.py`:** JSON DAO storing `chats.json`, `messages.json`, and `settings.json` in `data/` using cross-platform `portalocker` advisory locks (`SHARED`/`EXCLUSIVE`) and atomic temp-file replacement.
- **`paths.py`:** `safe_basename()` flattens uploaded filenames; `contained_path()` blocks directory traversal on static SPA file serving.
- **`confidence.py`:** Heuristic quality scoring (`check_ocr_confidence`, `check_table_extraction`) before chunk commit.
- **`db_client.py` & `active_db.py`:** Dispatches read-only queries to dialect connectors in `src/sql/connectors/` and tracks per-admin active DB selections in `data/active_databases.json`.
- **`utils/feature_flags.py`:** Combines global switches (`config/features.yaml` / `config/feature_flags.yaml`) with per-DB defaults/overrides (`DB_FEATURE_FLAGS`, `OFF_BY_DEFAULT_FLAGS`, `PINNED_DB_IDS={"erp_main"}`).
- **`utils/query_budget.py`, `telemetry.py`, `trace_writer.py`:** Per-query token/call budgets (`max_tokens=30000`, `max_llm_calls=4`, `max_repairs=3`), structured telemetry (`data/telemetry_events.jsonl`), and span traces (`data/traces.jsonl` + `InMemoryTelemetryAggregator`).

---

## 4. API Layer, Auth & Database Resolution (`src/api/`)

`src/main.py` initializes Qdrant (`ensure_qdrant_running`), reconciles active document flags (`reconcile_active_flags`), optionally runs startup/periodic `data/inbox` ingestion, mounts `auth_router`, `upload_router`, `query_router`, and `ui_router` under `/api`, exposes `GET /api/health`, and serves `frontend/` via `contained_path()`.

### Auth & Session Store (`src/api/auth.py`)
- Cookie `alpha_session` stores a URL-safe random session token; SHA-256 hashes persist in `data/sessions.json` (or `$SESSION_STORE_FILE`) with a 7-day TTL.
- Credentials validate against `config/alpha_users.py:ALPHA_USERS` via `hmac.compare_digest`. Header auth (`X-User-Id`) is disabled unless `ALLOW_HEADER_AUTH` is enabled.
- Admin status (`is_admin_user`) covers `"admin"` plus usernames listed in `ADMIN_USERS`.

### Database Resolution (`src/api/db_resolution.py`)
- **`resolve_target_db(requested, user)`:**
  - Admins resolve `requested` -> saved per-admin `active_db` -> `DEFAULT_DB_ID` (`"erp_main"`), validating ID format, access, and active status.
  - Non-admins cannot explicitly request a `db_id` (`403`); without a `db_id`, they auto-route only if **exactly 1** non-`erp_main` database lists them in `allowed_users` (`0` -> `NoDatabaseAssigned` `403`, `>1` -> `409`, inactive -> `409`).
- **`resolve_query_target(requested, user, mode="auto")`:** Catches `NoDatabaseAssigned` and downgrades unassigned regular users to `(None, DEFAULT_DB_ID, "rag")` so document-only Q&A still succeeds while SQL is skipped.

### Modular UI Routers (`src/api/ui/`) & Endpoints
- **`auth.py`:** `/api/auth/login`, `/api/auth/logout`, `/api/auth/me`.
- **`query.py`:** `POST /api/query` (strips reserved filter keys, injects `user_id`, applies `resolve_query_target`).
- **`upload.py`:** `POST /api/upload`, `/api/upload/batch`, `/api/upload/stream`, `/api/ingest/folder`, `/api/documents/{id}/replace`, `/api/documents/{id}/replace/stream` (all admin-only).
- **`ui/chats.py`:** Owner-private chat CRUD, `POST /api/chats/{id}/messages`, SSE `POST /api/chats/{id}/messages/stream`, `POST .../ingestion`, feedback (triggers `_learn_from_feedback` when `auto_learning` is enabled), Markdown document synthesis, and LLM chat titling.
- **`ui/documents.py`:** Active document listing & version history filtered by `allowed_users`/`user_id`, deletion, `/api/users`, and `/api/documents/{id}/access`.
- **`ui/databases.py` & `ui/active_database.py`:** Multi-DB list (`GET /api/databases`, `GET /api/admin/databases`), engine catalog (`/api/admin/database-engines`), connection test/save/delete, per-DB ACL (`/api/databases/{db_id}/access`), and per-admin active DB (`/api/me/database`).
- **`ui/settings.py` & `ui/telemetry.py`:** Overview, providers/usage, pipeline metrics, settings, `POST /api/settings/sync-schema`, legacy default DB routes, and `< 5ms` in-memory telemetry endpoints (`/api/ui/telemetry/{overview,failures,guards,traces}`).

---

## 5. Document Ingestion & Hybrid RAG Pipeline (`src/rag/`)

### 10-Stage Ingestion Pipeline (`src/rag/ingestion.py`, `src/rag/stages/`, `s01`–`s11`)
`IngestionPipeline` wraps uploads in per-SHA-256 `asyncio.Lock` deduplication (`IngestionRegistry` in `src/rag/ingestion_registry.py` + `QdrantMetadataBackend` collection `"Antarkosh_documents"`), discarding redundant files and keeping ingestion transactional:

1. **`s01_file_detection.py`:** Verifies real MIME headers via `python-magic` -> `filetype` -> `mimetypes`.
2. **`s02_classification.py`:** Structural PDF inspection (`PyMuPDF` char-density classifier: `NATIVE_TEXT`, `SCANNED`, `MIXED`) + semantic document typing (`router.chat("semantic_classification")`).
3. **`s03_parsing.py`:** Extracts text using `PyMuPDF`, `python-docx`, `python-pptx`, `openpyxl`, `csv`, HTML parser, or headless LibreOffice (`.doc`/`.ppt`); flags standalone images `pending_ocr`.
4. **`s04_ocr.py`:** Renders scanned pages at 300 DPI and invokes `router.vision("ocr_vision")` (no local OCR or OCR.space dependency), gated by `check_ocr_confidence()`.
5. **`s05_layout.py`:** Uses PyMuPDF median span font sizing on native PDFs and `router.vision("layout_analysis")` (200 DPI) on scanned pages to reconstruct reading order.
6. **`s06_tables.py`:** Extracts native PDF tables via `pdfplumber` and escalates failed/scanned pages to `router.vision("table_extraction")`.
7. **`s07_s08_visuals.py`:** Extracts PDF embedded figures (`>= 100x100` px) concurrently (`vision_concurrency=3`) via `router.vision("chart_analysis")` / `image_understanding`, writing structured `VISIBLE TEXT` + `MEANING` captions.
8. **`s09_chunking.py`:** Keeps `TABLE` and `FIGURE_CAPTION` blocks atomic and chunks `PROSE` at ~500 tokens with 12% overlap and `parent_chunk_id` links.
9. **`s10_embeddings.py`:** Generates **1024-dimensional dense + sparse lexical vectors** locally with `BAAI/bge-m3` (`FlagEmbedding`). Query embeddings are LRU-cached (`256` entries).
10. **`s11_vector_store.py`:** Upserts points into Qdrant collection `"Antarkosh"` with payload indexes on `active`, `document_id`, `chunk_type`, and `user_id` for RRF hybrid search.

### Hybrid Retrieval, Reranking & Synthesis (`src/rag/retrieval.py`)
- **Stage 12 (`Retriever`):** Expands acronyms (`config/acronym_expansions.json`), enforces per-user `allowed_document_ids`, searches Qdrant via `Prefetch` + `Fusion.RRF` (`retrieval_top_k=150`, exhaustive up to `250`), and suppresses near-duplicate chunks (`Jaccard >= 0.9`).
- **Stage 13 (`Reranker`):** Reranks document chunks using local **`BAAI/bge-reranker-v2-m3`** (with lexical fallback), enforces document diversity, filters low scores (`< 0.01`), and pins live SQL result chunks ahead of synthesis.
- **Stage 14 (`Generator`):** Routes output through deterministic SQL sentences (`sql/direct`), Layer 2 fast-path formatting (`COUNT`/`SUM`/`LIST`), optional `micro_synthesis`, or full task-routed LLM synthesis (`synthesis`) with footnote citation mapping (`[1]`, `**References**`).

---

## 6. Multi-Database Text-to-SQL & Schema Sync Engine (`src/sql/`)

### Query-Time Text-to-SQL Pipeline
1. **Access & Caching (`src/sql/pipeline.py`, `src/sql/semantic_cache.py`):**
   - `SQLRetriever.retrieve()` verifies `can_access_database(db_id, user_id)` and checks per-process `_result_cache` (`256` entries, keyed by `(db_id, normalized_question)`, `300s` TTL).
   - `QueryPipeline.query()` checks Layer 1 `SemanticCache` (`cosine >= 0.95`, `db_id:scope_key|acl_hash`, dynamic TTLs `COUNT/SUM=60s`, `LIST/OTHER=3600s`, `POLICY=86400s`) when `scope_key` / `Antarkosh_ERP_INSTANCE_ID` is active.
2. **Pre-SQL Clarification (`src/sql/clarify.py`):** Behind `auto_clarify_apply` (`clarify_shadow` when off), catches explicit missing placeholders (`selected ...`, `for a/an/one <glossary term>`) and policy-marked ambiguous terms (`policy_ambiguous_terms` with `mixes` trigger rules) before any SQL is generated.
3. **Schema Retrieval, Routing & Compaction (`schema_retrieval.py`, `table_router.py`, `policy_glossary.py`, `retrieval_terms.py`, `paths/route_index.py`, `schema_contract.py`, `schema_budget.py`, `schema_compactor.py`):**
   - Combines Qdrant hybrid schema chunks (filtered by `db_id`) with domain anchors (`routing_hints.json`), confirmed whole-word `policy_glossary` anchors (`auto_policy_glossary_apply`, max 3 tables/query), IDF column-index matches (`auto_retrieval_apply`), canonical table authority (`auto_prompt_hints_apply`), route bridges & endpoints (`join_paths.json` under `auto_prompt_inject`), and 1-hop FK neighbors.
   - Connected schema contracts (`schema_contract.py`, `auto_schema_contract_apply`) prune disconnected weak matches while protecting anchor/evidence/top-vector tables, enforcing a **`4,000`-token budget** (`DEFAULT_SCHEMA_TOKEN_BUDGET`) via `compact_ddl()`.
4. **Intent & Dialect Prompt Assembly (`intent.py`, `prompt_builder.py`):** Extracts analytical/temporal/soft-delete intent and builds a dialect-tailored prompt incorporating scoped ERP readability rules, `behavioral_atlas.json`, `relationships.json`, `soft_delete_spec`, static `policy_mappings` / `policy_value_encodings`, `country_guard` hints, `column_glossary.json`, confirmed learned terms (`auto_learning_apply`), and `PatternLearner` few-shots.
5. **Generation, Safeguards 1–5 & Delta Self-Repair (`generation.py`, `repair/`, `safety/`):**
   - Generates SQL via `reasoning` chain (`groq/qwen/qwen3.8-27b` -> `gemini-3.6-flash` -> NIM/OpenRouter).
   - Enforces **5 pre-execution safeguards**: (1) `sqlglot` `Select`/`Union` syntax & read shape, (2) missing `ON`/`USING` multi-table join repair, (3) mandatory soft-delete injection + `soft_delete_guard`, (4) unrequested status filter rejection, and (5) `country_guard` validation.
   - **AST Gate & Delta Repair Loop (`execute_with_delta_repair`, up to `3` repairs <= `500` tokens on `repair` chain):** Runs Stage 0 `sql_safety` (blocking DDL/DML, `CROSS JOIN`, non-`COUNT` `SELECT *`, comma joins, CTE table shadowing, Oracle qualified dangerous calls), Stage 1–2 `ColumnRegistry`, Stage 3 `ResultValidator` + `type_check`, and Stage 4 `is_safe_read_query`.
6. **Execution, Fanout Logging & Serialization (`db_client.py`, `connectors/*`, `safety/fanout.py`, `generation.py`, `fast_path.py`):**
   - Emits log-only `multiplied_totals_shadow` (`fanout.py`) when `SUM`/`AVG`/`COUNT` risks join multiplication.
   - Executes read-only across **SQLite**, **MySQL**, **PostgreSQL**, **MSSQL**, and **Oracle** with `25.0s` timeout and `MAX_ROWS = 500` (`100` Cartesian).
   - Inspects zero-row results via `value_check.py`, `empty_result_classifier.py`, `advisory_links.py`, and `data_recency.py`.
   - `sanitize_rows()` retains up to `500` rows in `sql_payload` (setting `row_count_capped` when the 500-row cap is reached without a smaller explicit limit); `format_rows_as_markdown()` collapses newlines, escapes `|`, and displays up to `MAX_DISPLAY_ROWS = 10` rows (or `100` in `fast_path` list mode).

### 12-Phase Automated Schema Sync & Knowledge Pack Pipeline (`src/sql/sync/`, `src/sql/sa/`)
Each database under `databases/<db_id>/` stores `db.yaml` alongside `schema/` and `semantics/` artifacts (credentials stay isolated in `config/connections.json` via `src/sql/registry.py`):
- **`SyncGuard` (`src/sql/sync/orchestrate.py`, `guard.py`, `resync.py`, `drift.py`, `versions.py`, `validate.py`, `stale.py`):** File-locked transactional sync keeping up to `5` versioned snapshots (`.sync/versions/v0001..v0005`), incremental phase skipping (`auto_resync_apply`), post-generation rollback if tables/columns drift, cache invalidation, and stale Qdrant chunk cleanup (`auto_stale_chunk_cleanup`).
- **SA Reflection & Mining Phases:** `catalog_phase` (`schema.json`, `table_inventory.json`) -> `procedures_phase` (`procedures.json`) -> `mining_phase` (`sp_evidence.json`, `column_hints.json` incl. `policy_glossary` and `policy_ambiguous_terms`) -> `relationships_phase` (11 detectors + gates + optional aggregate-only `data_evidence` probes -> `inferred_relationships.json` & `relationships.json`) -> `profiles_phase` (`table_profiles.json`) -> `paths_phase` (`join_paths.json`) -> `meaning_phase` (`column_dictionary.json`, `column_glossary.json`, `semantic_review.json`) -> `hints_phase` (`glossary.json`, `routing_hints.json`) -> `soft_delete_phase` (`soft_delete_evidence.json`). `behavioral_atlas.json` is built offline via `scripts/db/*behavioral_atlas.py`.

---

## 7. Runtime Guardrails & Quality Gates (`src/guards/`, `src/sql/safety/`)

| Component | Module | Mode / Enforcement Behavior |
|---|---|---|
| **RAG Citation Guard** | `src/guards/citation_guard.py` | Zero-LLM `<1ms` verification of `[1]` claims against retrieved chunks; **enforced** by default (`guard_rag_citation_enforce: true`). |
| **Temporal Guard** | `src/guards/temporal_guard.py` | Verifies temporal query intent appears in SQL `WHERE` filters (shadow-logged by default). |
| **Schema Sufficiency Guard** | `src/guards/schema_guard.py` | Checks expected entity tables against retrieved schema context (shadow-logged; ERP map). |
| **AST SQL Safety & Registry** | `src/sql/safety/sql_safety.py`, `column_registry.py` | Enforces read-only AST (`SELECT`/`UNION`), blocks DDL/DML/Cartesian joins/CTE shadowing, validates schema tables & columns. |
| **Soft-Delete Evidence & Guard** | `src/sql/soft_delete_spec.py`, `soft_delete_evidence.py` | Mandatory soft-delete filter injection plus optional aggregate-verified refusal on uncertain delete markers. |
| **Country & Status Guards** | `src/sql/country_guard.py`, `generation.py`, `value_check.py` | Rewrites/blocks unrequested status filters, invented status literals (`value_check`), and misplaced country column filters (`auto_country_guard_apply`). |
| **Clarify & Fanout Shadow** | `src/sql/clarify.py`, `src/sql/safety/fanout.py` | Pre-SQL clarification (`auto_clarify_apply`) and log-only `multiplied_totals_shadow` warning for join-multiplied aggregates. |

---

## 8. Frontend Architecture (`Antarkosh_UI/`)

Built with **React 19**, **Vite 8**, **Zustand 5**, **React Router 7**, and **Mermaid 11**, compiling into `frontend/` for same-origin FastAPI serving:
- **Authentication Gate & Routing (`App.jsx`, `Layout.jsx`, `Login.jsx`):** Checks `/api/auth/me` on mount, rendering `Login` until authenticated (`401` events clear user state). Routes: `/` & `/chat` (`Home.jsx`), `/documents` (`Documents.jsx` — admin ingestion + 10-stage SSE progress + per-doc `allowed_users` ACL editor), `/databases` (`Databases.jsx` — admin-only 5-engine connection onboarding, test, schema sync trigger, and per-DB `allowed_users` editor), and `/settings` (`Settings.jsx` — `light` / `dark` / `system` themes).
- **Chat Experience (`Chat.jsx`, `Sidebar.jsx`, `Message.jsx`, `InputBox.jsx`):**
  - `JumpToLatest.jsx`: Floating bottom-center button inside the sticky composer showing a down arrow when idle or animated three dots during active streaming when the user scrolls away from bottom.
  - Minimal auto-hiding scrollbars (`globals.css` `@property --scrollbar-alpha` + `Layout.jsx` 900ms scroll timer, `prefers-reduced-motion` & high-contrast safe).
  - Composer footer controls: `ModeSelector.jsx` (`Hybrid`, `SQL`, `Documents`) and `ProviderStatus.jsx` (provider picker with live `/api/providers/usage` utilization rings).
  - Rich message cards: `ThinkingTrace.jsx`, `MermaidDiagram.jsx` (streaming-safe SVG rendering), `MarkdownTable.jsx` (intersect-paginated), `DatabaseResultCard.jsx` (5-row expandable preview, Excel export via `excelExport.js`, highlighted SQL inspector), `TokenUsage.jsx`, version history (`1/N`), edit/regenerate, feedback popover, and modal PDF table export (`pdfExport.js`, plus header `"Chat transcript"` print export).

---

## 9. Security Considerations

- **Session Authentication & Owner Privacy:** HTTP-only `alpha_session` cookies (`sessions.json`), timing-safe `hmac.compare_digest` verification, private user chats, and strict stripping of caller-spoofed filter keys on `/api/query`.
- **Document & Database ACL Isolation:** Documents and databases filter strictly by `allowed_users`. Unassigned non-admin users receive document-only answers via `resolve_query_target`; multi-DB ambiguity and inactive DBs fail closed.
- **Hybrid SQL Data Privacy (`src/sql/safety/sql_privacy.py`):** In hybrid responses and follow-up rewrites, raw SQL result rows are stripped before LLM calls so live row values never leak into external LLM synthesis prompts.
- **Path Traversal, File Locks & SQL Sandboxing:** `safe_basename()` + `contained_path()` guard files, `portalocker` guards JSON writes, and 5-engine read-only connections + `sqlglot` AST checks enforce strict read-only SQL execution.

---

## 10. End-to-End Execution Traces

### Trace A: Admin Document Ingestion via UI / CLI
1. Admin uploads `Policy_Manual.pdf` in `/documents` (or runs `Antarkosh ingest`) -> `POST /api/upload/stream`.
2. `IngestionPipeline` hashes bytes (`SHA-256`), acquires per-hash async lock, and validates MIME type (`s01`) + PDF structure (`s02`).
3. `PyMuPDF` & `pdfplumber` parse native pages (`s03`, `s06`), while scanned pages or embedded charts dispatch concurrently to `ProviderRouter` vision tasks (`OpenRouter` Nemotron/Gemma -> `NVIDIA NIM` -> `Gemini`, rotating API keys automatically on `429`).
4. `s09_chunking` produces ~500-token chunks + atomic tables/figures; `s10_embeddings` computes `1024-d` dense + sparse vectors locally via `BAAI/bge-m3`; `s11_vector_store` commits chunks to Qdrant `"Antarkosh"` and records durable lineage in `"Antarkosh_documents"` while streaming 10 stage events to `Documents.jsx`.

### Trace B: Authenticated Hybrid / SQL Streaming Chat Query
1. Authenticated user submits a question via `POST /api/chats/{id}/messages/stream`.
2. `resolve_query_target()` resolves the user's allowed DB (or downgrades unassigned non-admins to `rag`).
3. `QueryPipeline.query_stream()` checks follow-up history, classifies mode (`sql` / `rag` / `hybrid`), and runs `clarification_for()` in SQL mode (returning a clarifying question if `auto_clarify_apply` is enabled and required).
4. `SQLRetriever` retrieves DB-scoped schema chunks + `policy_glossary` anchors + `join_paths.json` bridges + connected contract (`4,000`-token budget), prompts `groq/qwen/qwen3.8-27b` (fallback `gemini-3.6-flash`), enforces AST safety + soft-delete + country guards + Delta Repair, logs `multiplied_totals_shadow` if needed, and executes read-only (`500`-row cap).
5. In hybrid mode, `Retriever` concurrently pulls top-150 Qdrant chunks filtered by `allowed_document_ids`, `Reranker` scores via local `bge-reranker-v2-m3`, and `Generator.generate_stream()` streams SSE `thinking`, `chunk`, and `done` events to `Antarkosh_UI` (`ThinkingTrace`, `DatabaseResultCard`, citations, and `JumpToLatest`).

### Trace C: Multi-Database Onboarding & Automated Sync
1. Admin opens `/databases`, picks an engine (`sqlite`, `mysql`, `postgresql`, `mssql`, `oracle`), enters connection credentials, tests connectivity (`POST /api/databases/connect/test`), and saves (`POST /api/databases/connect`, storing secrets in gitignored `config/connections.json` and scaffolding `databases/<db_id>/`).
2. Admin triggers `POST /api/settings/sync-schema?db_id=<id>`. `SyncOrchestrator` acquires the `.sync/lock`, snapshots existing artifacts, reflects tables/routines/relationships/profiles/paths/meanings/soft-delete evidence via `src/sql/sa/*`, validates outputs (`validate_generation`), updates Qdrant schema chunks tagged with `db_id`, and flips `db.yaml` `enabled: true`.
