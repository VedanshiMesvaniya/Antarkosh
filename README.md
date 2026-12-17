# Antarkosh

<div align="center">

**Enterprise-Grade Zero-Cost Hybrid RAG & Multi-Database Cognitive Text-to-SQL Pipeline**

*Operates entirely on free-tier LLM APIs paired with local embeddings and reranking while rivaling paid enterprise systems in accuracy, security, tenant isolation, latency, and throughput.*

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.111+-009688?style=for-the-badge&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![React](https://img.shields.io/badge/React-19.2-61DAFB?style=for-the-badge&logo=react&logoColor=black)](https://react.dev/)
[![Vite](https://img.shields.io/badge/Vite-8.1-646CFF?style=for-the-badge&logo=vite&logoColor=white)](https://vitejs.dev/)
[![Qdrant](https://img.shields.io/badge/Qdrant-Hybrid_RRF-DC382D?style=for-the-badge&logo=qdrant&logoColor=white)](https://qdrant.tech/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](https://opensource.org/licenses/MIT)

[![Architecture](https://img.shields.io/badge/Architecture-10--Stage_Ingest_+_Multi--DB_SQL-blue?style=flat-square)](docs/ARCHITECTURE.md)
[![SQL Engines](https://img.shields.io/badge/SQL_Engines-SQLite_%7C_MySQL_%7C_PG_%7C_MSSQL_%7C_Oracle-teal?style=flat-square)](docs/MULTI_DB_STRUCTURE.md)
[![ERP Benchmark](https://img.shields.io/badge/ERP_Benchmark_(erp__main)-96.3%25_(157%2F163)-brightgreen?style=flat-square)](databases/erp_main/evals/README.md)
[![Tests](https://img.shields.io/badge/Pytest_Suite-3%2C161_Collected_Tests-success?style=flat-square)](pyproject.toml)
[![Cache SLA](https://img.shields.io/badge/Cache_Hit_Latency-<0.8s_(cos_%E2%89%A5_0.95)-blueviolet?style=flat-square)](src/sql/semantic_cache.py)
[![Adversarial Defense](https://img.shields.io/badge/Adversarial_Defense-Read--Only_AST_%2B_ACL-success?style=flat-square)](src/sql/safety/sql_safety.py)

</div>

---

## 📑 Table of Contents

1. [Executive Summary & Core Philosophy](#-executive-summary--core-philosophy)
2. [High-Level System Architecture](#-high-level-system-architecture)
3. [Core Engine 1: 10-Stage Ingestion & Hybrid Retrieval Pipeline](#-core-engine-1-10-stage-ingestion--hybrid-retrieval-pipeline)
4. [Core Engine 2: Multi-Database Cognitive Text-to-SQL Engine](#-core-engine-2-multi-database-cognitive-text-to-sql-engine)
5. [3-Layer Latency Acceleration Architecture](#-3-layer-latency-acceleration-architecture)
6. [Quality Guardrails & Security Defenses](#-quality-guardrails--security-defenses)
7. [Intelligent Multi-Provider LLM Routing & Key Pools](#-intelligent-multi-provider-llm-routing--key-pools)
8. [Benchmark & Evaluation Suite](#-benchmark--evaluation-suite)
9. [Modern React Frontend (Antarkosh UI)](#-modern-react-frontend-antarkosh-ui)
10. [Observability, Tracing & Telemetry](#-observability-tracing--telemetry)
11. [Complete REST API Reference](#-complete-rest-api-reference)
12. [CLI Reference](#-cli-reference)
13. [Developer & Operations Scripts](#-developer--operations-scripts)
14. [Repository Directory Structure](#-repository-directory-structure)
15. [Getting Started & Installation](#-getting-started--installation)
16. [Configuration Reference (.env)](#-configuration-reference-env)
17. [Production Deployment Guide](#-production-deployment-guide)
18. [Concurrency, Portability & Safety](#-concurrency-portability--safety)
19. [Running Tests](#-running-tests)
20. [License](#-license)

---

## 💡 Executive Summary & Core Philosophy

Enterprise knowledge bases and analytical databases pose severe challenges to traditional LLM implementations:
- **Unstructured Documents** contain multi-column prose, complex nested tables, embedded charts, and scanned pages that defeat naive chunking and flat retrieval.
- **Enterprise Relational Databases (ERP/MES)** span 50–100+ normalized tables across heterogeneous engines (`SQLite`, `MySQL`, `PostgreSQL`, `SQL Server`, `Oracle`) with polymorphic entities (e.g., `party` holding both customers and suppliers), denormalization gaps, soft-delete markers, implicit joins, and domain enum codes (`'P'`, `'V'`, `'B'`).
- **Commercial API Costs & Data Isolation** create spiraling token bills, strict rate limits, and risk of cross-user or cross-database data leakage when multiple users share one deployment.

**Antarkosh** solves these challenges under a strict design constraint:
> **It operates on free-tier LLM APIs paired with local open-weight embeddings and reranking while rivaling paid enterprise systems in accuracy, tenant isolation, resiliency, latency, and safety.**

By combining **dynamic multi-provider routing**, a **10-stage ingestion + 3-stage hybrid retrieval pipeline**, a **multi-database Cognitive Text-to-SQL engine** with a **12-phase automated schema sync pipeline**, a **3-layer latency acceleration architecture**, **session-scoped ACL isolation**, and **AST-level mathematical query validation**, Antarkosh delivers sub-second cached response times, 96.3% historical Text-to-SQL accuracy on the `erp_main` benchmark, and deterministic SQL safety guardrails without paid LLM inference.

---

## 🏛️ High-Level System Architecture

Antarkosh's unified orchestrator (`src/pipeline/query.py`) bridges unstructured document RAG and multi-database structured Text-to-SQL behind cookie-session authentication (`alpha_session`) and database/document access control:

<div align="center">
  <img src="docs/architecture_diagram.jpg" alt="Antarkosh System Architecture" width="720" />
  <br>
  <em>End-to-end architecture and request flow across document ingestion, multi-DB Text-to-SQL, local BGE-M3 retrieval, and multi-provider streaming synthesis.</em>
</div>

```mermaid
flowchart TD
    UI["Antarkosh UI (React 19 / Vite 8)"] --> API["FastAPI API + alpha_session Auth"]
    API --> RES["resolve_query_target (Admin Active DB / Single Assigned DB / Unassigned -> RAG-only)"]
    RES --> QP["QueryPipeline (src/pipeline/query.py)"]
    QP --> L1["Layer 1 Semantic Cache (db_id:scope_key|acl, cos >= 0.95)"]
    L1 -->|Miss| MODE["_classify_auto_mode (sql / rag / hybrid)"]

    MODE -->|SQL| CL["Pre-SQL Clarify Gate (clarify.py)"]
    CL -->|Ask Back| OUT["Clarification Reply (no SQL executed)"]
    CL -->|Run SQL| SQL["SQLRetriever (Schema RAG, Policy Glossary, 4K Contract, AST Gates, Delta Repair, 500-Row Exec)"]

    MODE -->|RAG| RAG["Hybrid Doc Search (Qdrant RRF top-150 + BGE-M3 + bge-reranker-v2-m3)"]
    MODE -->|Hybrid| PAR["Hybrid Decompose + asyncio.gather(SQL Branch, RAG Branch)"]
    PAR --> SQL
    PAR --> RAG

    SQL --> GEN["Stage 14 Output: sql/direct, Layer 2 fast_path, or Privacy-Isolated Synthesis"]
    RAG --> GEN
    GEN --> GRD["Citation / Temporal / Schema Guards + Fanout Shadow + JSONL Telemetry"]
    GRD --> SSE["SSE Stream (ThinkingTrace, Citations, 10-Row Tables, Excel/PDF Export)"]
```

For a deeper component map and end-to-end traces, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## 📄 Core Engine 1: 10-Stage Ingestion & Hybrid Retrieval Pipeline

Unstructured documents undergo a decoupled, content-addressed ingestion pipeline (`src/rag/ingestion.py` and `src/rag/stages/`, `s01`–`s11`), followed by Qdrant hybrid RRF retrieval, cross-encoder reranking, and cited synthesis (`src/rag/retrieval.py`). Duplicate byte uploads acquire per-hash async locks and skip cleanly without polluting vectors or re-spending quota.

```text
[Input File] ──> s01: MIME Detection ──> s02: Structure & Classification ──> s03: Parsing (PyMuPDF/Office)
                     │                                                            │
                     ├── Scanned / Image? ──> s04: Vision LLM OCR ────────────────┤
                     │                                                            │
                     ├── Dense / Scanned? ──> s05: Layout Analysis ───────────────┤
                     │                                                            │
                     ├── PDF Tables? ───────> s06: pdfplumber + Vision Fallback ──┤
                     │                                                            │
                     └── Embedded Figures? ─> s07/s08: Vision Chart/Image Captions┘
                                                        │
                                                        ▼
                                            s09: Semantic Token Chunking
                                                        │
                                                        ▼
                                       s10: Local BGE-M3 Dense (1024-d) + Sparse
                                                        │
                                                        ▼
                              s11: Qdrant Commit ("Antarkosh" + "Antarkosh_documents")
                                                        │
                                                        ▼
                        s12: Hybrid RRF (top-150) ──> s13: bge-reranker-v2-m3 (top-75)
                                                        │
                                                        ▼
                                   s14: ProviderRouter Synthesis + Citation Guard [1]
```

### Pipeline Stages Breakdown:

1. **Secure File Detection (`s01_file_detection.py`):**
   - Uses `python-magic`, `filetype`, `mimetypes`, and extension checks to inspect real file headers across PDF, DOCX, PPTX, XLSX, XLS, DOC, PPT (via headless LibreOffice), CSV, TSV, Markdown, Plaintext, HTML, XML, JSON, and image formats.
2. **Structural & Semantic Classification (`s02_classification.py`):**
   - Evaluates PDF text density via PyMuPDF (`NATIVE_TEXT`, `SCANNED`, `MIXED`) and classifies parsed text (`semantic_classification` task) to guide downstream extraction heuristics.
3. **Deep Text Extraction (`s03_parsing.py`):**
   - Employs `PyMuPDF` (`fitz`) for native PDFs, `python-docx` for Word, `python-pptx` for PowerPoint, `openpyxl` for Excel, and `csv`/HTML parsers for structured text.
4. **Vision OCR Fallback (`s04_ocr.py`):**
   - Renders `SCANNED` PDF pages at 300 DPI and standalone images and dispatches them through `ProviderRouter.vision("ocr_vision")` (OpenRouter Vision / NVIDIA NIM / Gemini), scored by `check_ocr_confidence()` (threshold `0.75`).
5. **Layout & Multi-Column Analysis (`s05_layout.py`):**
   - Applies median span font-size heading reconstruction on native PDFs and dispatches scanned pages to `router.vision("layout_analysis")` (200 DPI) to preserve natural reading order.
6. **Hybrid Table Extraction (`s06_tables.py`):**
   - Extracts native PDF tables with `pdfplumber`, validates quality via `check_table_extraction()`, and escalates complex or scanned tables to `router.vision("table_extraction")`.
7. **Visual & Chart Analysis (`s07_s08_visuals.py`):**
   - Crops PDF embedded figures (`>= 100x100` px) and runs parallel bounded vision requests (`asyncio.Semaphore(vision_concurrency=3)`) via `chart_analysis` and `image_understanding` tasks (`nvidia/nemotron-3.5-super-vl`, `google/gemma-4`, `gemini-3.1-flash-lite`) to emit structured `VISIBLE TEXT` + `MEANING` captions.
8. **Semantic Chunking (`s09_chunking.py`):**
   - Keeps tables (`TABLE`) and visual captions (`FIGURE_CAPTION`) atomic while splitting prose into ~500-token chunks (`chunk_overlap_fraction=0.12`) with `parent_chunk_id` links.
9. **Local Dual-Representation Embeddings (`s10_embeddings.py`):**
   - Encodes chunks locally in-process via **`BAAI/bge-m3`** (`FlagEmbedding`), producing **1024-dimensional dense semantic vectors** alongside **lexical sparse vectors** in a single pass, plus a 256-entry LRU query embedding cache (`QueryEmbeddingCache`).
10. **Qdrant Commit & Durable Registry (`s11_vector_store.py`):**
    - Upserts dense + unnamed `"text_sparse"` vectors into Qdrant collection **`Antarkosh`** with payload indexes (`active`, `document_id`, `chunk_type`, `user_id`) and stores versioned registry state in **`Antarkosh_documents`**.
11. **Hybrid RRF Retrieval (`src/rag/retrieval.py` — `s12`):**
    - Expands acronyms (`config/acronym_expansions.json`), enforces per-user `allowed_document_ids`, pulls top `retrieval_top_k=150` candidates via `Prefetch` + `Fusion.RRF`, and applies `0.9` Jaccard near-duplicate suppression.
12. **Local Cross-Encoder Reranking (`src/rag/retrieval.py` — `s13`):**
    - Re-scores retrieved chunks locally with **`BAAI/bge-reranker-v2-m3`** (`rerank_top_k=75`, lexical fallback if unavailable), enforces document diversity, and keeps the best `generation_context_k=10` chunks (uncapped for exhaustive queries).
13. **Generative Synthesis & Citations (`src/rag/retrieval.py` — `s14`):**
    - Synthesizes answers via `ProviderRouter`, formats `[1]` footnote citations and `**References**`, and verifies claim grounding with `evaluate_rag_citations()`.

### Content-Addressed Identity & Deduplication

- Every uploaded document is hashed with **SHA-256** and protected by per-hash async locks (`_lock_for_hash`).
- The durable registry (`src/rag/ingestion_registry.py` + `src/rag/metadata_store.py`) persists hashes, version chains, and `allowed_users` ACLs in Qdrant collection `Antarkosh_documents` (falling back to local `data/ingested_files.json` when Qdrant is unset).
- Byte-identical uploads are skipped automatically (saving embedding and vision quotas), while updated versions uploaded via `/documents/{id}/replace` perform atomic active-flag cutovers.
- Files dropped in `data/inbox/` are handled by `src/rag/folder_ingestion.py` on startup (`AUTO_INGEST_ON_STARTUP=true`) or periodic intervals (`AUTO_INGEST_INTERVAL_SECONDS`).

---

## 🗄️ Core Engine 2: Multi-Database Cognitive Text-to-SQL Engine

Enterprise databases vary widely across dialects, naming conventions, missing foreign keys, and domain policies. Antarkosh replaces hardcoded single-DB logic with a modular multi-database Text-to-SQL engine (`src/sql/`) spanning **5 SQL engines** (`SQLite`, `MySQL`, `PostgreSQL`, `MSSQL`, `Oracle`) and isolated per-database knowledge packs (`databases/<db_id>/`):

```text
[User Query + Auth Session]
        │
        ▼
[1. DB Resolution & Caches] ──> Admin Active DB / Auto-Assigned DB (or Unassigned -> RAG-Only)
        │                       Layer 1 Semantic Cache (cos >= 0.95) & Result Cache (300s)
        ▼
[2. Pre-SQL Clarify Gate] ────> Missing Placeholders ("selected ...") or Ambiguous Policy Terms
        │                       (auto_clarify_apply: ask back without writing SQL; shadow if off)
        ▼
[3. Intent, Anchors & RAG] ───> Analytical Intent + Policy Glossary + Routing Hints + DB-Scoped Schema RAG
        │                       + Table Authority + Route Bridges + Schema Contract (4,000-Token Budget)
        ▼
[4. Dialect Prompt & Gen] ────> Dialect Profile (5 Engines) + Atlas + Scoped Policies + Qwen 3.8 / Gemini 3.6
        │
        ▼
[5. Safeguards & AST Gate] ───> Safeguards 1-5 (Join, Soft-Delete Guard, Status Guard, Country Guard)
        │                       sqlglot Read-Only + ColumnRegistry + ResultValidator + type_check
        │                 │
      (Pass)           (Fail / Empty Suspicious) ──> [6. Delta Self-Repair Loop] (<= 3 retries, <= 500 tokens)
        │                 │                                    │
        ▼                 ◄────────────────────────────────────┘
[7. Safe Execution + Shadow] ─> Fanout Shadow Warning (multiplied_totals_shadow)
        │                       Async Read-Only Engine (25s Timeout, 500-Row Execution Cap)
        ▼
[8. Result Serialization] ────> Up to 500 Sanitized Rows (Excel/Payload, row_count_capped flag)
        │                       Escaped Markdown Table Preview (10 rows; 100 in list fast-path)
        ▼
[9. Output & Fast Path] ──────> sql/direct, Layer 2 Fast Path, or Privacy-Isolated Hybrid Synthesis
```

### Query-Time Execution Stages:

1. **DB Resolution, ACLs & Dual-Level Caching (`src/api/db_resolution.py`, `src/sql/pipeline.py`):**
   - Admins query their selected database (`data/active_databases.json`, defaulting to `erp_main`); non-admins auto-route only if assigned a single non-default database via `allowed_users`, while unassigned regular users fall back cleanly to RAG-only document Q&A.
   - `SQLRetriever._result_cache` stores successful non-empty query results per `(db_id, normalized_question)` (`256` entries, `300s` default TTL).
2. **Pre-SQL Clarification Gate (`src/sql/clarify.py`):**
   - Under per-DB flag `auto_clarify_apply` (`clarify_shadow` log when off), detects unfilled parameters (`selected country`, `for a QN`) and `policy_ambiguous_terms` (`mixes` conditions authored in local policy scripts) before SQL generation.
3. **Intent, Policy Anchoring & Schema Retrieval (`intent.py`, `schema_retrieval.py`, `policy_glossary.py`, `retrieval_terms.py`):**
   - Extracts metrics, dimensions, temporal bounds, sorting/limits, and trade directionality (`"bought from us"` -> sales vs `"buy from suppliers"` -> procurement).
   - Combines Qdrant schema chunks filtered by `db_id` with domain rules (`semantics/routing_hints.json`), confirmed whole-word glossary terms (`policy_glossary`), IDF column-index matches (`auto_retrieval_apply`), canonical table authority (`table_profiles.json`), and route bridges (`join_paths.json`).
4. **Connected Schema Contract & 4,000-Token Compaction (`schema_contract.py`, `schema_budget.py`, `schema_compactor.py`):**
   - Under `auto_schema_contract_apply`, prunes weakly connected tables while preserving anchors/evidence tables, marks unique keys (`UQ`), appends approved route hints, and compacts DDLs within a **`4,000`-token budget**.
5. **Dialect-Aware Prompt & SQL Generation (`prompt_builder.py`, `generation.py`):**
   - Assembles dialect constraints (`sqlite`, `mysql`, `postgresql`, `mssql`, `oracle`), live date, scoped ERP rules, `behavioral_atlas.json`, `relationships.json`, `soft_delete_spec`, static `policy_mappings`, `country_guard` hints, `column_glossary.json`, confirmed learned phrasings (`auto_learning_apply`), and `PatternLearner` few-shots; invokes the `reasoning` model chain (`groq/qwen/qwen3.8-27b` primary, `gemini-3.6-flash` fallback).
6. **Pre-Execution Safeguards & Multi-Stage AST Gate (`generation.py`, `safety/`):**
   - **Safeguards 1–5:** Enforce `Select`/`Union` syntax, repair join-free multi-table queries, apply mandatory soft-delete filters + `soft_delete_guard`, reject unrequested status filters, and verify country filter placement (`country_guard`).
   - **AST Gate:** Runs `sql_safety` (rejecting DDL/DML, `CROSS JOIN`, non-`COUNT` `SELECT *`, comma joins, CTE table shadowing, and Oracle qualified dangerous calls), `ColumnRegistry`, `ResultValidator`, `type_check`, and `is_safe_read_query`.
7. **Delta Self-Repair & Empty-Result Recovery (`src/sql/repair/delta_repair.py`, `safety/value_check.py`, `empty_result_classifier.py`):**
   - Syntax/schema errors and suspicious 0-row queries trigger up to `3` surgical repairs (`repair` task chain, `<= 500` repair tokens) using column-owner hints, join context, `value_check` live distinct sampling (including unrequested invented status literals like `'A'`/`'I'`), and `advisory_links`.
8. **Shadow Fanout Logging & Safe Read-Only Execution (`safety/fanout.py`, `src/core/db_client.py`, `src/sql/connectors/`):**
   - Logs `multiplied_totals_shadow` before execution when `SUM`/`AVG`/`COUNT` sits on a join path that may multiply rows (non-blocking, log-only).
   - Executes over engine-specific read-only connectors (`aiosqlite`, `aiomysql`, `asyncpg`, `pyodbc`/`aioodbc`, `oracledb`) with a **25.0s query timeout** and **500-row execution cap** (`100` for unjoined Cartesian queries).
9. **Sanitization, Row Capping & Serialization (`generation.py`, `src/rag/retrieval.py`):**
   - Retains up to `500` sanitized rows in `sql_payload` (setting `row_count_capped = True` and labeling `"at least 500"` when capped without a smaller explicit limit), escapes bare pipes and collapses newlines for clean Markdown rendering, and displays a concise **`10`-row Markdown preview** (`100` rows in `fast_path` list format) while keeping all retrieved rows exportable to Excel/PDF.

### 12-Phase Automated Schema Sync & Knowledge Engine (`src/sql/sync/`, `src/sql/sa/`)

When an admin connects and syncs a database (`POST /api/settings/sync-schema`), `SyncOrchestrator` runs a file-locked transactional pipeline (`SyncGuard` with rollback and `.sync/versions/` up to 5 snapshots, plus optional `ResyncPlanner` incremental skipping and `stale.py` chunk cleanup):

1. **Scaffold & Live Qdrant Embedding (`scaffold_if_enabled`):** Creates `databases/<db_id>/` from `_template/` and indexes table chunks tagged with `db_id`.
2. **SA Introspection & Mining (`catalog`, `procedures`, `sp_mining`):** Reflects `schema.json`, reads DB routines and local `procedures/*.sql`, parses routine ASTs (`sqlglot` v30) into `sp_evidence.json`, and extracts policy views (`policy_mappings`, `policy_glossary`, `policy_ambiguous_terms`) into `schema/column_hints.json`.
3. **Relationship, Authority & Path Discovery (`relationships`, `table_profiles`, `join_paths`):** Runs 11 relationship detectors + type/key/twin gates (plus optional aggregate-only `data_evidence` checks), profiles primary vs backup tables (`table_profiles.json`), and pre-computes 2–5 hop routes into `schema/join_paths.json`.
4. **Semantic Enrichment & Soft-Delete Verification (`column_meaning`, `hints`, `soft_delete_evidence`):** Generates cited meanings (`semantics/column_dictionary.json`, `column_glossary.json`, `semantic_review.json`) via `schema_sync` LLM calls, updates `routing_hints.json`, probes aggregate-only soft-delete markers (`soft_delete_evidence.json`), and activates `db.yaml`.

---

## ⚡ 3-Layer Latency Acceleration Architecture

To deliver sub-second responses without exhausting free-tier quotas, Antarkosh combines three speed layers:

```text
User Request
    │
    ▼
┌────────────────────────────────────────────────────────┐
│ Layer 1: Semantic Cache (src/sql/semantic_cache.py)    │ ── Hit ──> Response in < 0.8s
└────────────────────────────────────────────────────────┘            (0 LLM tokens used)
    │ Miss
    ▼
┌────────────────────────────────────────────────────────┐
│ Layer 2: Template Fast Path (src/sql/fast_path.py)     │ ── Hit ──> Direct Markdown / SQL Answer
└────────────────────────────────────────────────────────┘            (Synthesis LLM bypassed)
    │ Miss
    ▼
┌────────────────────────────────────────────────────────┐
│ Layer 3: Async Parallelization (src/pipeline/query.py) │ ── Hybrid Query Split + asyncio.gather
└────────────────────────────────────────────────────────┘    (SQL & Document RAG in parallel)
```

### Layer 1: Semantic Cache (`src/sql/semantic_cache.py`) & Result Cache (`src/sql/pipeline.py`)
- **Sub-Second Semantic Hit:** Matches incoming questions against BGE-M3 embeddings with cosine similarity **$\ge 0.95$** inside `QueryPipeline.query()` (active when `scope_key` or `Antarkosh_ERP_INSTANCE_ID` is set).
- **Dynamic TTL by Query Type (`src/sql/query_classifier.py`):** `COUNT` (`60s`), `SUM` (`60s`), `LIST` (`3,600s`), `POLICY` (`86,400s`), `OTHER` (`3,600s`).
- **Tenant & ACL Isolation:** Keys entries on `f"{db_id}:{scope_key}|{_cache_acl_signature(user_id)}"` (incorporating each user's allowed document hashes).
- **Per-Process Result Cache:** `SQLRetriever._result_cache` caches validated non-empty SQL responses per `(db_id, normalized_question)` (`256` entries, `300s` TTL). Empty or failed queries are never cached.

### Layer 2: Template Fast Path (`src/sql/fast_path.py`) — The "Direct" Path
- **Bypasses Synthesis LLM:** Formats deterministic Markdown outputs directly for factual `COUNT`, `SUM`, and `LIST` SQL results (plus `sql/direct` single-sentence summaries when `database_only` triggers, and optional `micro_synthesis` for aggregates when enabled).
- **Analytical Disqualifier Guard:** Automatically escalates explanatory or comparative questions (`why`, `compare`, `versus`, `how come`, `recommend`) to the full `synthesis` chain.
- **Self-Monitoring Breaker:** Falls back to full synthesis automatically if template formatting error rates exceed `1%` (`FAIL_RATE_THRESHOLD = 0.01` after `50+` calls).

### Layer 3: Async Parallelization (`src/pipeline/query.py`) — The "Fast" Path
- **Hybrid Query Decomposition:** When `mode="auto"` classifies a query as `"hybrid"` (or explicit `"mix"`), `_decompose_hybrid_query()` separates SQL vs document clauses and runs `_run_sql()` and `_run_rag()` concurrently via `asyncio.gather()` (or `asyncio.create_task` in streaming mode).
- **Hybrid SQL Row Privacy (`src/sql/safety/sql_privacy.py`):** Even in hybrid queries, live SQL result rows are withheld from the external synthesis LLM prompt and re-attached cleanly before `**References**`.

---

## 🛡️ Quality Guardrails & Security Defenses

Antarkosh enforces proactive runtime validation, authentication isolation, and AST gates before answering users:

| Guard / Defense | Location | Mechanism & Purpose |
|---|---|---|
| **Session Auth & ACL Resolution** | `src/api/auth.py`, `src/api/db_resolution.py` | Cookie sessions (`alpha_session`, SHA-256 `sessions.json`), private user chats, per-doc/per-DB `allowed_users`, and automatic RAG-only fallback for unassigned regular users. |
| **Pre-SQL Clarification Gate** | `src/sql/clarify.py` | Catches explicit missing parameters (`selected country`, `for a QN`) and `policy_ambiguous_terms` before generating SQL (`auto_clarify_apply`, `clarify_shadow` when off). |
| **RAG Citation Guard** | `src/guards/citation_guard.py` | Enforced `<1ms` token/ID verification ensuring inline `[1]` claims stay grounded in retrieved chunks (`guard_rag_citation_enforce: true`). |
| **Temporal & Schema Guards** | `src/guards/temporal_guard.py`, `schema_guard.py` | Telemetry-integrated `<1ms` checks verifying date constraints in SQL filters and expected entity table coverage (shadow-logged by default). |
| **AST SQL Safety & Registries** | `src/sql/safety/sql_safety.py`, `column_registry.py`, `type_check.py` | Read-only `Select`/`Union` enforcement via `sqlglot`, CTE table-shadowing block, Oracle qualified dangerous-call blocking, column/type verification, and `100`-row Cartesian clamping. |
| **Soft-Delete, Country & Status Guards** | `src/sql/soft_delete_spec.py`, `country_guard.py`, `value_check.py` | Mandatory soft-delete injection + optional evidence-based guard, misplaced country filter blocking, unrequested status filter removal, and invented status-code repair. |
| **Join-Fanout Shadow Warning** | `src/sql/safety/fanout.py` | Logs `multiplied_totals_shadow` when `SUM`/`AVG`/`COUNT` risks row multiplication across non-unique join hops without blocking queries. |
| **Path Traversal & File Locks** | `src/core/paths.py`, `src/core/file_lock.py` | `safe_basename()` and `contained_path()` sanitize uploads/SPA static paths; `portalocker` + temp-file swaps protect JSON state atomically. |

---

## 🧠 Intelligent Multi-Provider LLM Routing & Key Pools

Single-provider pipelines fail under free-tier `429 Too Many Requests` throttles and `503` outages. Antarkosh’s `ProviderRouter` (`src/core/provider_client.py`), `RateLimiter` (`src/core/rate_limiter.py`), `ProviderCircuitBreaker` (`src/utils/circuit_breaker.py`), and `config/providers.yaml` work together with anti-sleep guarantees:

### Rotating Multi-Key Pools
Configure comma-separated API keys in `.env`:
```ini
GEMINI_API_KEY=AIzaSyKey1,AIzaSyKey2
GROQ_API_KEY=gsk_key1,gsk_key2,gsk_key3
NVIDIA_NIM_API_KEY=nvapi-key1,nvapi-key2
OPENROUTER_API_KEY=sk-or-key1,sk-or-key2
```
- **Quota Scaling & Rotation:** `RateLimiter` scales single-key quotas (`gemini` `15` RPM/`1,500` RPD, `groq` `30` RPM/`2,000` RPD/`16,000` TPM, `nvidia_nim` `30` RPM/`5,000` RPD, `openrouter` `15` RPM/`200` RPD) by key count while `OpenAICompatibleProvider` and `GeminiProvider` rotate keys proactively and on `429` errors across chat, streaming, and vision calls.
- **Anti-Sleep Failover & `413` Exemption:** `RateLimiter.acquire()` never sleeps on exhausted quotas, model-level failures on a provider defer recording when another model on the same provider exists in the chain, `ProviderCircuitBreaker` opens for `30s` only after 3 consecutive severe failures, and `413` payload-too-large errors never trip circuit breakers.

### Task Routing & Fallback Matrix (`config/providers.yaml`)

| Task Category | Priority 1 (Primary) | Priority 2 | Priority 3 | Priority 4 / Fallback |
|---|---|---|---|---|
| **SQL Reasoning** | Groq (`qwen/qwen3.8-27b`) | Google Gemini (`gemini-3.6-flash`, `thinkingLevel: minimal`) | NVIDIA NIM (`nvidia/nemotron-3-ultra-550b-a55b`) | OpenRouter (`nemotron-3-ultra-550b-a55b:free` -> `gemma-4-31b-it:free`) |
| **Delta SQL Repair** | Groq (`qwen/qwen3.8-27b`) | Google Gemini (`gemini-3.6-flash`) | NVIDIA NIM (`nemotron-3-ultra-550b-a55b` -> `nemotron-3.5-lightning-30b-a3b`) | OpenRouter (`nemotron-3-ultra-550b-a55b:free` -> `gemma-4-31b-it:free`) |
| **Large RAG Synthesis** | Google Gemini (`gemini-3.1-flash-lite`) | NVIDIA NIM (`nemotron-3.5-lightning-30b-a3b` -> `nemotron-3-ultra-550b-a55b`) | OpenRouter (`google/gemma-4-31b-it:free`) | Groq (`openai/gpt-oss-120b`) |
| **General QA / Summary / Extraction / Titles / Micro-Synthesis** | OpenRouter (`google/gemma-4-31b-it:free`) | OpenRouter (`google/gemma-4-26b-a4b-it:free`) | Groq (`openai/gpt-oss-120b`) | NVIDIA NIM (`nemotron-3.5-lightning-30b-a3b`) -> Gemini (`gemini-3.1-flash-lite`) |
| **Schema Sync (`column_meaning`)** | NVIDIA NIM (`nvidia/nemotron-3.5-lightning-30b-a3b`) | Groq (`openai/gpt-oss-120b`) | OpenRouter (`google/gemma-4-31b-it:free`) | Google Gemini (`gemini-3.1-flash-lite`) |
| **Vision, OCR, Layout, Tables & Charts** | OpenRouter (`nvidia/nemotron-3.5-super-vl:free`) | OpenRouter (`gemma-4-31b-it:free` -> `gemma-4-26b-a4b-it:free`) | NVIDIA NIM (`nvidia/nemotron-3.5-super-vl-120b-a12b`) | Google Gemini (`gemini-3.1-flash-lite`) |
| **Embeddings (Local)** | `BAAI/bge-m3` (1024-d Dense + Sparse) | — | — | — |
| **Reranking (Local)** | `BAAI/bge-reranker-v2-m3` Cross-Encoder | Lexical Overlap Fallback | — | — |
| **Vector Store** | Qdrant (Cloud / Local Server / `:memory:`) | — | — | — |

- **`DEFAULT_PROVIDER=auto`:** Keeps task-specific chains (like Groq `qwen/qwen3.8-27b` for SQL vs Gemini `gemini-3.1-flash-lite` for large synthesis) intact unless a user soft-pins a provider in the composer footer (`ProviderStatus.jsx`) or `.env`.
- **Provider Health Verification:** Run `python scripts/ops/check_providers.py` to ping all configured endpoints and check slug availability.

---

## 📊 Benchmark & Evaluation Suite

Antarkosh includes cross-database benchmarks and regression suites covering both the **70-table ERP benchmark (`erp_main`, 163 questions)** and the **17-question QTS golden regression set (`qts_ais`)**:

```text
databases/erp_main/evals/
├── questions.jsonl         # 163 canonical questions across 46 schema tables
├── build_questions.py      # Question generator and rubric synthesizer
├── run_eval.py             # Database-specific offline validator & live runner
└── reports/                # Coverage matrices and historical accuracy reports

evals/
├── run_eval.py             # Shared cross-database eval runner (--db <id> --offline)
└── run_full_eval.py        # Shared baseline v2 benchmark runner

tests/golden/
├── qts_ais_question_set.json  # 17-question QTS regression bank + reference SQL + schema subset
├── question_set_scorer.py     # sqlglot AST fact validator (SQL + clarify expectations)
├── run_question_set.py        # CLI runner (--baseline | --answers | --live)
├── v1_benchmark.json & fixtures/  # 52 unit/pipeline fixture cases + repair cases
```

### Schema Traps Tested (`erp_main` 163-Question Suite)

| Schema Trap | Business Question Example | Correct Resolution |
|---|---|---|
| **No money column on orders** | *"What is the total value of all sales orders?"* | Dynamically derive `SUM(product.rate * qty)` from line items. |
| **Numeric stock stored as string** | *"How much stock is currently in the warehouse?"* | Explicitly `CAST(stock.qty AS DECIMAL(10,2))` before summing. |
| **Polymorphic entity table** | *"How many active suppliers do we have?"* | Deduce supplier status via `party.id IN (SELECT party_id FROM purchase)`. |
| **Soft-deleted rows** | *"List total products in our catalog."* | Filter out archived records with `deleted_at IS NULL`. |
| **Planned vs actual variance** | *"How accurate was our factory production?"* | Join `production.qty` against `actual_production.apq`. |
| **Multi-contact columns** | *"Whose birthday is this month?"* | Check across `birthdate1`, `birthdate2`, and `birthdate3`. |
| **Enum code values** | *"Which cartons are pending verification?"* | Map to exact physical enum `carton_verify_status = 'P'`. |

### Benchmark & Regression Figures

| Metric / Benchmark | Scope / Target | Measured Score | Status |
|---|---|---|---|
| **ERP Benchmark (`erp_main` 163 Qs)** | Historical baseline run (`databases/erp_main/evals/`) | **96.3%** (157 / 163 scored 1.0) | Recorded Baseline |
| **Adversarial & Safety Defenses** | Historical 5-probe security check (`run_eval.py`) | **100% (5 / 5 Passed)** | Secured |
| **Semantic Cache Hit Latency** | Sub-second SLA ($< 0.8\text{s}$) | **0.64s** ($0.0008\text{s}$ in-process) | Achieved |
| **Cold-Start Pipeline Latency** | Historical unthrottled Groq baseline | **3.5s – 5.5s** | Verified |
| **Average / P95 Token Budget** | Query ceiling `30,000` tokens (`query_budget.py`) | **7,577 avg / 20,365 P95** (`erp_main`) | Compliant |
| **QTS Regression Baseline (`qts_ais`)** | 17 questions pre-policy-glossary/clarify apply | **23.5%** (4 / 17 `PASS`, `--baseline`) | Baseline Pinned |
| **Current Pytest Test Suite** | `tests/{sql,rag,core,api}` (`156` `test_*.py` files) | **3,161 Collected Tests** | Active Suite |

Run offline validation and the QTS baseline without database or API keys:
```bash
python evals/run_eval.py --offline
python -m tests.golden.run_question_set --baseline
```

---

## 💻 Modern React Frontend (Antarkosh UI)

The frontend (`Antarkosh_UI/`) is a responsive single-page application built with **React 19**, **Vite 8**, **Zustand 5**, **Mermaid 11**, and custom Vanilla CSS (`globals.css`), compiled into `frontend/` and served by FastAPI:

- **Cookie-Authenticated Portal & Role Access (`Login.jsx`, `App.jsx`):** Guards all pages behind `alpha_session` authentication (`/`, `/chat`, `/documents`, `/settings`, and admin-only `/databases`). Regular users see only permitted documents and assigned databases.
- **SSE Streaming & Reasoning Traces (`ThinkingTrace.jsx`, `Chat.jsx`):** Real-time token streaming with live collapsible pipeline traces that auto-expand during generation and collapse upon completion, paired with stop/regenerate/edit controls and in-session answer version switching (`1/N`).
- **Chat UX Enhancements (`JumpToLatest.jsx`, `Sidebar.jsx`, `globals.css`):**
  - **Jump to Latest:** Floating circular button inside the composer showing a down arrow when scrolled up or sequential animated three dots during active streaming, automatically pausing and resuming auto-follow as you read.
  - **Minimal Auto-Hiding Scrollbars:** Narrow theme-matched scrollbars (`@property --scrollbar-alpha` with hover and active-scroll reveal and reduced-motion/high-contrast accessibility).
  - **Sidebar Management:** Collapsible rail, client-side pinned/recent chats, marquee hover titles, rename/delete modals, and theme links.
- **Inline Visuals, Paginated Tables & Exports (`MermaidDiagram.jsx`, `MarkdownTable.jsx`, `DatabaseResultCard.jsx`):**
  - Renders streaming-safe inline Mermaid SVG diagrams, paginated Markdown tables (`5` rows/page), and interactive SQL result cards (`PAGE_SIZE=5` preview, copyable syntax-highlighted SQL inspector, **Excel** export via `excelExport.js`, and formatted **PDF** table export via `pdfExport.js`, plus header chat transcript export).
- **In-App Controls (`InputBox.jsx`, `ModeSelector.jsx`, `ProviderStatus.jsx`):** Composer footer exposes mode switching (`Hybrid` / `SQL` / `Documents`) and live provider selection with real-time RPM/RPD/TPM/TPD usage rings.
- **Dedicated Admin Pages (`Documents.jsx`, `Databases.jsx`, `Settings.jsx`):**
  - **`/documents`:** Admin upload/replace with live 10-stage SSE progress (`IngestionCard`), version badges, deletion, and debounced per-document `allowed_users` ACL management.
  - **`/databases`:** Admin multi-database switcher, 5-engine connection tester/creator (`SQLite`, `MySQL`, `PostgreSQL`, `SQL Server`, `Oracle`), on-demand schema sync trigger, and per-database `allowed_users` ACL editor.
  - **`/settings`:** Live `Light` / `Dark` / `System` theme selector with visual previews.

---

## 📈 Observability, Tracing & Telemetry

Antarkosh includes built-in zero-dependency observability:
- **Dual Token & Cost Tracking (`TokenUsage.jsx`, `query_budget.py`):** Tracks prompt, completion, and thinking tokens across providers and calls per query (`max_tokens=30000`, `max_llm_calls=4`).
- **Structured Event, Metric & Span Logs:** Emits JSONL telemetry to `data/telemetry_events.jsonl`, distributed trace spans (`data/traces.jsonl`), and pipeline step metrics (`data/pipeline_metrics.jsonl`), aggregated in memory (`InMemoryTelemetryAggregator`) for `< 5ms` UI reads.
- **Telemetry & Metrics Endpoints:**
  - `GET /api/ui/telemetry/overview` (and `/api/telemetry/overview`) — Pipeline latency, throughput, and token totals.
  - `GET /api/ui/telemetry/failures` — Error taxonomy and failed query logs.
  - `GET /api/ui/telemetry/guards` — Runtime stats for Citation, Temporal, Schema, SQL Safety, and Soft-Delete guards.
  - `GET /api/ui/telemetry/traces` — Span-level distributed trace logs.
  - `GET /api/providers/usage` & `GET /api/pipeline/metrics` — Provider rate-limit utilization and pipeline score summaries.

---

## 🔌 Complete REST API Reference

### Authentication & System Health
| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `GET` | `/api/health` | Public | Service health check and provider availability (`has_any_llm`). |
| `GET` | `/api/overview` | Public | Initialization payload and dashboard status. |
| `POST` | `/api/auth/login` | Public | Authenticates `ALPHA_USERS` and sets `httponly` `alpha_session` cookie. |
| `POST` | `/api/auth/logout` | Public | Deletes session record and clears cookie. |
| `GET` | `/api/auth/me` | Optional | Current user identity, role (`admin` / `user`), and `database_admin` status. |

### Document Ingestion, Storage & ACLs
| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `POST` | `/api/upload` | Admin | Ingest a single uploaded file into Qdrant. |
| `POST` | `/api/upload/batch` | Admin | Upload multiple files concurrently (`Semaphore(3)`). |
| `POST` | `/api/upload/stream` | Admin | Upload with real-time 10-stage SSE progress events. |
| `POST` | `/api/ingest/folder` | Admin | Trigger a content-addressed scan of `data/inbox/`. |
| `GET` | `/api/documents` | User | List active documents accessible to the caller (`allowed_users` filtered). |
| `GET` | `/api/documents/{doc_id}/versions` | User | Retrieve content-addressed lineage history for a document. |
| `POST` | `/api/documents/{old_doc_id}/replace` | Admin | Atomic version replacement in Qdrant (`_stream` variant also supported). |
| `POST` | `/api/documents/{old_doc_id}/replace/stream` | Admin | Streaming atomic document replacement via SSE. |
| `DELETE`| `/api/documents/{doc_id}` | Admin | Purge document vectors from Qdrant and unregister metadata. |
| `GET` / `POST` | `/api/documents/{doc_id}/access` | Admin | Read or update per-document `allowed_users` across document versions. |
| `GET` | `/api/users` | Admin | List user accounts configured in `ALPHA_USERS`. |

### Chat & Query Endpoints
| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `POST` | `/api/query` | User | Stateless RAG/SQL query with `resolve_query_target` and forced caller `user_id` isolation. |
| `GET` / `POST` | `/api/chats` | User | List or create owner-private chat sessions. |
| `PATCH` / `DELETE` | `/api/chats/{chat_id}` | Owner | Rename or delete an owned chat session and its messages. |
| `GET` / `POST` | `/api/chats/{chat_id}/messages` | Owner | Retrieve history or post a non-streaming query in the chat. |
| `POST` | `/api/chats/{chat_id}/messages/stream` | Owner | Stream `thinking`, `chunk`, `done`, and `error` events over SSE. |
| `POST` | `/api/chats/{chat_id}/messages/ingestion` | Session | Record an ingestion card in chat history. |
| `POST` | `/api/chats/{chat_id}/document` | Owner | Restructure a conversation into a Markdown report via LLM. |
| `POST` | `/api/chats/{chat_id}/title` | Owner | Auto-generate a 4–6 word chat title (`chat_title` task). |
| `POST` | `/api/chats/{chat_id}/messages/{msg_id}/feedback` | Optional | Submit thumbs `up`/`down`/comment and trigger `auto_learning` feedback recording. |

### Multi-Database Connections, Providers, Settings & Telemetry
| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `GET` | `/api/databases` | User | List active databases accessible to the current user. |
| `GET` | `/api/admin/databases` | Admin | List all onboarded database packs with owner and sync metadata. |
| `GET` | `/api/admin/database-engines` | Admin | List supported engine metadata (`sqlite`, `mysql`, `postgresql`, `mssql`, `oracle`). |
| `POST` | `/api/databases/connect/test` & `/api/databases/connect` | Admin | Test connection or save + scaffold a new database pack (`config/connections.json`). |
| `GET` / `POST` / `DELETE` | `/api/databases/{db_id}/connection` | Admin | Inspect (redacted password), test/update, or remove a database connection. |
| `GET` / `POST` | `/api/databases/{db_id}/access` | Admin | Manage per-database `allowed_users` inside `databases/<db_id>/db.yaml`. |
| `GET` / `PUT` | `/api/me/database` | User / Admin | Inspect or switch the active database for the authenticated admin. |
| `GET` | `/api/providers` & `/api/providers/usage` | Public | List available providers and live RPM/RPD/TPM/TPD usage metrics. |
| `GET` / `POST` | `/api/settings` | Public | Read or persist UI settings (`theme`, soft-pinned provider). |
| `POST` | `/api/settings/sync-schema` | Admin | Trigger 12-phase live schema reflection, SA mining, and Qdrant sync for a `db_id`. |
| `GET` | `/api/pipeline/metrics` & `/api/ui/telemetry/*` | Public | Pipeline scores, telemetry overview, failures, guards, and span traces. |

---

## ⌨️ CLI Reference

Antarkosh provides a built-in CLI (`Antarkosh`, entrypoint in `src/cli.py`):

```bash
# Display CLI usage
Antarkosh

# Ingest a single file or recursively ingest a directory of documents
Antarkosh ingest ./sample_documents/

# Query the pipeline directly from your terminal
Antarkosh query "What were our total sales in Q3 2025?"

# Check provider connectivity and configured availability
Antarkosh health

# Start the FastAPI web service on 0.0.0.0:8000
Antarkosh serve
```

---

## 🛠️ Developer & Operations Scripts

The `scripts/` directory organizes utilities across `db/`, `eval/`, `analytics/`, `ops/`, `golden/`, `rollout/`, and `sync/`:

| Script | Command | Purpose |
|---|---|---|
| **Provider Health** | `python scripts/ops/check_providers.py` | Pings configured models across providers and flags broken or EOL slugs. |
| **Feature Flag Rollout** | `python scripts/rollout/manage_flags.py status` | Inspect, enable, or disable per-database flags in `config/feature_flags.yaml` with backups. |
| **Sync Version Rollback** | `python scripts/sync/manage_versions.py list --db <id>` | Inspect or roll back database knowledge snapshots stored in `.sync/versions/`. |
| **Learned Term Revocation** | `python scripts/ops/term_pairs.py revoke --db-id <id> "<phrase>"` | Audit or revoke user-confirmed learned phrases (`auto_learning_apply`). |
| **Production Smoke Test** | `python scripts/eval/production_smoke_test.py` | End-to-end canary verification against local or deployed instances. |
| **Adversarial Smoke Test** | `python scripts/eval/adversarial_smoke_test.py` | Executes SQL injection, CTE table shadowing, and prompt injection probes. |
| **DB Setup & Dump Load** | `python scripts/db/setup_db.py` / `load_mysql_dump.py` | Creates demo SQLite DB (`data/live_data.db`) or loads SQL dumps into test DBs. |
| **Metadata Harvesters** | `python scripts/db/auto_harvest_metadata.py` / `build_sql_glossary.py` | Harvests live enum values and builds `glossary.json` / `column_glossary.json`. |
| **Relationships & Atlas** | `python scripts/db/build_sql_relationships.py` / `build_behavioral_atlas.py` | Generates `databases/<db_id>/schema/relationships.json` and `semantics/behavioral_atlas.json`. |
| **Evaluation & Shadow Audit**| `python scripts/eval/run_shadow_audit.py` / `run_batch_eval.py` | Measures guard shadow-mode alerts and batch benchmark accuracy. |
| **Verify Atlas & Telemetry** | `python scripts/db/verify_atlas.py` / `scripts/ops/verify_telemetry.py` | Checks atlas consistency against live schemas and validates telemetry JSONL output. |

---

## 📂 Repository Directory Structure

```text
Antarkosh/
├── .env.example                 # Environment variable template (API keys, Qdrant, DB bootstrap, BGE)
├── Dockerfile                   # Production image (CPU Torch + FlagEmbedding + FastAPI + bundled UI)
├── render.yaml                  # Cloud deployment blueprint (Render)
├── pyproject.toml               # Python 3.11+ dependencies, CLI script, pytest/ruff settings
├── uv.lock                      # Deterministic uv lockfile
├── CLAUDE.md                    # Architectural standards & engineering guidelines
├── README.md                    # This master documentation file
│
├── config/                      # Global configuration registries & glossaries
│   ├── acronym_expansions.json  # Domain acronym expansions for RAG retrieval
│   ├── alpha_users.py           # User directory & role definitions (admin / user accounts)
│   ├── connections.example.json # Multi-DB connection template (secrets live in gitignored connections.json)
│   ├── feature_flags.example.yaml # Global guards & 27 per-DB rollout flag templates
│   ├── features.yaml            # Global pipeline feature switches
│   ├── iso_country_codes.json   # Country ISO codes & country terms for country_guard
│   ├── providers.yaml           # Task-to-provider routing & fallback chains
│   ├── universal_erp_glossary.json # Shared ERP semantic concepts for Release 4 glossary mapping
│   └── validation_thresholds.yaml  # SQL complexity & confidence thresholds
│
├── data/                        # Runtime JSON state, uploads, Qdrant local store, telemetry (gitignored)
│
├── docs/                        # Architecture, deployment, Multi-DB specs & task activity logs
│   ├── ARCHITECTURE.md          # Detailed system architecture, Mermaid flow diagrams & traces
│   ├── architecture_diagram.jpg # Updated visual Antarkosh architecture & flow infographic
│   ├── DEPLOY.md                # Docker and Render deployment guide
│   ├── MULTI_DB_STRUCTURE.md    # Multi-database knowledge pack & engine separation spec
│   ├── document-identity.html   # Content-addressed document identity & version cutover reference
│   ├── databases/               # Engine-specific setup guides (ODBC_DRIVER_SETUP.md)
│   └── sql/                     # SQL architecture, release specs & policy mapping docs
│
├── databases/                   # Isolated per-database knowledge packs
│   ├── _template/               # Starter pack copied on new DB onboarding
│   └── erp_main/                # Default production ERP pack (schema/, semantics/, evals/)
│
├── evals/                       # Shared cross-database evaluation runners (run_eval.py, run_full_eval.py)
│
├── Antarkosh_UI/                # React 19 + Vite 8 SPA source
│   ├── src/
│   │   ├── components/          # Chat, Sidebar, Message, ThinkingTrace, MermaidDiagram, JumpToLatest, DatabaseResultCard, ProviderStatus, ModeSelector, etc.
│   │   ├── pages/               # Home, Documents, Databases, Settings, Login
│   │   ├── services/            # http.js (Axios + auth interceptor) & api.js
│   │   ├── store/               # store.js (Zustand auth, streaming, chats, docs, multi-DB sync)
│   │   ├── styles/              # globals.css (dark/light themes, minimal scrollbars) & markdown.css
│   │   └── utils/               # excelExport.js, pdfExport.js, theme.js, useDialogA11y.js
│   ├── package.json
│   └── vite.config.js           # Builds static bundle into ../frontend
│
├── frontend/                    # Compiled React UI assets served directly by FastAPI
│
├── scripts/                     # Automation & diagnostic scripts
│   ├── analytics/               # Baseline aggregation & ROI/telemetry analyzers
│   ├── db/                      # Atlas, glossary, relationship builders & DB helpers
│   ├── eval/                    # Smoke tests, question suites & shadow audit tools
│   ├── golden/                  # Synthetic golden case & failure ingestion helpers
│   ├── ops/                     # Provider health checks, term-pair revocation, telemetry checks
│   ├── rollout/                 # Per-DB feature flag CLI (manage_flags.py)
│   └── sync/                    # Sync snapshot inspector & rollback CLI (manage_versions.py)
│
├── src/                         # Core Python backend
│   ├── api/                     # FastAPI auth, db_resolution, stateless query, upload & modular ui/* routers
│   ├── core/                    # Config, multi-key ProviderRouter, RateLimiter, portalocker State, DB client
│   ├── guards/                  # Runtime Citation, Temporal & Schema Sufficiency guards
│   ├── models/                  # Pydantic request/response schemas & distributed trace models
│   ├── pipeline/                # QueryPipeline coordinator (query, query_stream, query_with_trace)
│   ├── prompts/                 # Shared prompt templates
│   ├── rag/                     # IngestionPipeline, FolderIngestion, IngestionRegistry, Retriever/Reranker/Generator & stages s01–s11
│   ├── sql/                     # Multi-DB Text-to-SQL engine: connectors/, dialects/, sync/, sa/, safety/, repair/, relationships/, paths/, semantics/, profiles/, clarify.py, generation.py, schema_retrieval.py, semantic_cache.py, fast_path.py
│   ├── utils/                   # CircuitBreaker, error classification, feature_flags, query_budget, telemetry, traces
│   ├── cli.py                   # CLI entrypoint (`Antarkosh`)
│   └── main.py                  # FastAPI entrypoint, startup Qdrant reconcile & SPA static host
│
└── tests/                       # Complete pytest suite (3,161 collected tests + golden benchmarks)
    ├── sql/                     # 99 test modules: dialects, connectors, sync/SA, clarify, fanout, AST safety
    ├── rag/                     # 23 test modules: ingestion s01–s11, Qdrant, RRF retrieval, citations
    ├── core/                    # 28 test modules: multi-key providers, failover, circuit breaker, flags
    ├── api/                     # 6 test modules: auth sessions, multi-DB ACL isolation, chat routes
    └── golden/                  # QTS 17-question regression set, v1 benchmark & repair fixtures
```

---

## 🚀 Getting Started & Installation

### Prerequisites
- **Python 3.11 or newer** (`uv` recommended via `uv.lock`, or standard `venv` + `pip`)
- **Node.js 18+ and npm** (for compiling `Antarkosh_UI`)
- At least one free-tier API key for **OpenRouter**, **Groq**, **Google AI Studio**, or **NVIDIA NIM**
- **Local ML Models:** Document embeddings (`BAAI/bge-m3`) and reranking (`BAAI/bge-reranker-v2-m3`) run locally on CPU/GPU via `FlagEmbedding`
- **Qdrant:** Local Qdrant binary/container or Qdrant Cloud (optional in-memory fallback for ephemeral testing)

### 1. Clone & Set Up Python Virtual Environment
```bash
# Clone the repository
git clone https://github.com/Mihirmaru22/Antarkosh.git
cd Antarkosh

# Create and activate virtual environment (or run `uv sync`)
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install backend dependencies in editable mode
pip install -e .

# (Optional) Install dev tools or SQL database extras
pip install -e ".[dev,mysql,postgresql,mssql,oracle]"
```

### 2. Configure Environment Variables & Local Feature Flags
Copy `.env.example` to `.env` (and optionally `config/feature_flags.example.yaml` to `config/feature_flags.yaml`):
```bash
cp .env.example .env
cp config/feature_flags.example.yaml config/feature_flags.yaml
```
Keep `DEFAULT_PROVIDER=auto` so SQL reasoning/repair routes use Groq `qwen/qwen3.8-27b` -> Gemini `gemini-3.6-flash` while general/vision/synthesis tasks follow `config/providers.yaml`.

### 3. Start Qdrant Locally (Optional)
Download a Qdrant release from <https://github.com/qdrant/qdrant/releases>, extract it outside the repo, and launch it before starting Antarkosh:
```powershell
.\qdrant.exe
```
On macOS or Linux, run `./qdrant`. Verify at <http://localhost:6333/dashboard>. If `QDRANT_URL` is empty, Antarkosh falls back to an in-memory Qdrant instance (vectors reset when the process stops).

### 4. Build the Frontend
```bash
cd Antarkosh_UI
npm install
npm run build
cd ..
```
Compiled assets are output directly into `frontend/`, which FastAPI serves at `/`.

### 5. Initialize Demo Database (Optional)
```bash
python scripts/db/setup_db.py
```

### 6. Launch the Web Application
```bash
uvicorn src.main:app --host 0.0.0.0 --port 8000 --reload
```
Open **[http://localhost:8000](http://localhost:8000)** and sign in with an account from `config/alpha_users.py` (admin accounts can connect databases under `/databases` and upload/ACL-manage files under `/documents`).

### Local Troubleshooting
- **`FlagEmbedding is not installed`:** Run `pip install -e .` (or `uv sync`) in the active virtual environment.
- **CPU embedding/rerank latency:** First ingestion/query downloads `BAAI/bge-m3` and `BAAI/bge-reranker-v2-m3`. Lower `RETRIEVAL_TOP_K` / `RERANK_TOP_K` on CPU-constrained hosts if needed.
- **SQL Server ODBC errors:** Ensure Microsoft `ODBC Driver 18 for SQL Server` is installed — see [docs/databases/ODBC_DRIVER_SETUP.md](docs/databases/ODBC_DRIVER_SETUP.md).
- **Linux CPU-only PyTorch:** Install CPU Torch first via `pip install torch --index-url https://download.pytorch.org/whl/cpu`.

---

## ⚙️ Configuration Reference (.env)

| Variable | Description | Default / Example | Required |
|---|---|---|---|
| `GEMINI_API_KEY` | Google AI Studio key(s) (`gemini-3.6-flash`, `gemini-3.1-flash-lite`). Comma-separate for pooling. | `AIzaSy...,AIzaSy...` | **Recommended** |
| `GROQ_API_KEY` | Groq API key(s) (`qwen/qwen3.8-27b` SQL, `openai/gpt-oss-120b`). Comma-separate for pooling. | `gsk_key1,gsk_key2` | **Recommended** |
| `NVIDIA_NIM_API_KEY` | NVIDIA NIM API key(s) (`nemotron-3.5-*`, `nemotron-3-ultra`). | `nvapi-...` | **Recommended** |
| `OPENROUTER_API_KEY` | OpenRouter key(s) (`google/gemma-4-31b-it:free`, `nemotron-3.5-super-vl:free`). | `sk-or-key1,sk-or-key2` | **Recommended** |
| `DEFAULT_PROVIDER` | Soft-pin provider (`auto`, `groq`, `gemini`, `nvidia_nim`, `openrouter`). Keep `auto` for task chains. | `auto` | No |
| `QDRANT_URL` / `QDRANT_API_KEY` | Qdrant Cloud cluster URL + key, or `http://localhost:6333` with empty key. | `http://localhost:6333` | **Yes for persistent vectors** |
| `DB_ENGINE` | Default SQL engine (`sqlite`, `mysql`, `postgresql`, `mssql`, `oracle`). | `sqlite` (`mysql` in `.env.example`) | No |
| `DB_HOST` / `DB_PORT` / `DB_NAME` | Target DB connection fields (UI saves per-DB connections into `config/connections.json`). | `localhost` / `3306` | If non-SQLite |
| `DB_READONLY_USER` / `DB_READONLY_PASSWORD` | Dedicated read-only database user credentials. | `readonly_user` | If non-SQLite |
| `DB_ODBC_DRIVER` | Installed ODBC driver name for Microsoft SQL Server (`mssql`). | `ODBC Driver 18 for SQL Server` | If MSSQL |
| `ADMIN_USERS` | Comma-separated extra usernames granted admin DB/sync privileges alongside `admin`. | `vedanshi,pm` | No |
| `ALLOW_HEADER_AUTH` / `STRICT_DB_OWNERSHIP` | Enable `X-User-Id` header auth in trusted tooling (`false`), or isolate admin DBs strictly per owner (`false`). | `false` | No |
| `AUTO_INGEST_ON_STARTUP` / `INTERVAL_SECONDS` | Scan `data/inbox/` at boot or periodically in the background. | `false` / `0` | No |
| `CORS_ALLOW_ORIGINS` | Comma-separated allowed cross-origin browser URLs (supports Vite dev origins). | `http://localhost:5173,http://127.0.0.1:5173` | No |

---

## 🚢 Production Deployment Guide

Antarkosh runs as a single container/process (`uvicorn src.main:app`) serving both FastAPI SSE streams and compiled `frontend/` static assets without proxy buffering.

### 1. Run with Docker Locally
```bash
# Build the production container (installs CPU Torch + BGE-M3 + system libs)
docker build -t antarkosh .

# Run with environment variables and optional persistent volume at /app/data
docker run -d --name antarkosh -p 8000:8000 --env-file .env antarkosh

# Access the interface at http://localhost:8000
```

### 2. Deploy to Render (Cloud Blueprint)
Antarkosh ships `render.yaml` (`healthCheckPath: /api/health`, `DEFAULT_PROVIDER: auto`, `DB_ENGINE: sqlite`):
1. Push your repository to GitHub and select **New → Blueprint** in Render.
2. Add your API keys (`GEMINI_API_KEY`, `GROQ_API_KEY`, `NVIDIA_NIM_API_KEY`, `OPENROUTER_API_KEY`) and Qdrant settings (`QDRANT_URL`, `QDRANT_API_KEY`).
3. For persistent runtime state across redeploys, mount a disk at `/app/data` and optionally configure `CONNECTIONS_FILE=/app/data/connections.json`, `LEARNED_DATA_DIR=/app/data/learned`, and `SESSION_STORE_FILE=/app/data/sessions.json`. See [docs/DEPLOY.md](docs/DEPLOY.md) for details.

---

## 🔒 Concurrency, Portability & Safety

1. **Host-Independent Durable Vector Registry:** Document hashes, version cutovers, and `allowed_users` ACLs persist inside Qdrant (`Antarkosh_documents`), surviving container rebuilds and stateless restarts.
2. **Cross-Platform Concurrency & Atomic Persistence:** `portalocker` (`src/core/file_lock.py`) and atomic temp-file replacement protect chat history, user sessions, settings, and multi-DB `.sync/lock` operations on Windows, Linux, and macOS.
3. **Path & Static Asset Sandboxing:** Uploaded filenames collapse via `safe_basename()`, and SPA asset routes enforce `contained_path()` inside `frontend/`.
4. **Session Privacy & Hybrid Row Boundary:** HTTP-only `alpha_session` cookies isolate user chats, documents, and databases; unassigned users run document-only RAG; and hybrid SQL/doc prompts never send live database rows to external LLMs (`sql_privacy.py`).
5. **5-Engine Read-Only SQL Enforcement:** Multi-stage `sqlglot` AST gates permit only `SELECT`/`UNION`, block destructive statements/CTE shadowing/dangerous calls, enforce soft-delete/country rules, cap execution at 500 rows (`25s` timeout), and execute via read-only DB connections.

---

## 🧪 Running Tests

The repository includes **3,161 collected tests** across `tests/sql/` (`99` test modules), `tests/rag/` (`23`), `tests/core/` (`28`), and `tests/api/` (`6`), alongside offline golden benchmarks in `tests/golden/`:

```bash
# Run the SQL, API, and Core suites
.\.venv\Scripts\python.exe -m pytest tests/sql tests/api tests/core -q

# Run the standard 4-file SQL & Gemini regression suite
.\.venv\Scripts\python.exe -m pytest tests/sql/test_phase12_fixes.py tests/sql/test_route_bridges.py tests/sql/test_sync_orchestration.py tests/core/test_provider_gemini.py -q

# Run the full test suite (all testpaths: sql, rag, core, api)
.\.venv\Scripts\python.exe -m pytest -q

# Run the CI blocking lint gate
.\.venv\Scripts\python.exe -m ruff check src tests scripts --select E9,F63,F7,F82 --output-format github

# Score the 17-question QTS golden regression baseline (offline)
.\.venv\Scripts\python.exe -m tests.golden.run_question_set --baseline
```

---

## 📄 License

This project is released under the **MIT License** (see the MIT badge header for license terms). Free for academic, personal, and commercial use.
