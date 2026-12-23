---
title: "RFC 3449: Knowledge Base RAG Evaluation Built on Ragas and Public Datasets"
description: "Add a reproducible, Ragas-based public dataset RAG evaluation suite driven through the production Knowledge Base HTTP API while keeping the existing offline parser script intact until the new suite stabilizes."
---

- Proposal Name: `knowledge_base_rag_evaluation`
- Start Date: 2026-12-22
- RFC PR: [oceanbase/powercontext#3449](https://github.com/oceanbase/powercontext/pull/3449)
- Tracking Issue: [oceanbase/powercontext#3423](https://github.com/oceanbase/powercontext/issues/3423)

# Summary

Building on the public dataset survey and community consensus in [Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320), this RFC proposes a reproducible, low-maintenance RAG evaluation suite for the PowerContext Knowledge Base plugin ([RFC 2570](2570-knowledge-base.md)):

1. **Build the new suite alongside the existing script first.** Implement the public-dataset RAG suite in a separate `evaluation/knowledge_base_rag/` directory while leaving the existing `evaluation/knowledge_base/` files, dependent parser unit tests, and CI job untouched in Phase 1. Once the new suite stabilizes and produces repeatable baselines, migrate the needed parser regression fixtures into `tests/knowledge_base/` and retire the legacy script in a dedicated follow-up PR.
2. **Build a thin adapter layer on top of Ragas.** Reuse [Ragas](https://docs.ragas.io/) (`SingleTurnSample`, `EvaluationDataset`, `evaluate`) and its built-in metrics instead of building a custom end-to-end evaluation framework or inventing a bespoke scoring taxonomy. PowerContext-owned code stays limited to dataset adapters, a production HTTP driver, and reproducible run manifests.
3. **Exercise ingestion, parsing, chunking, retrieval, and context assembly end to end, scoring recall at the retrieval output with Ragas.** Because the Knowledge Base plugin does not yet ship generative QA, Phase 1 runs the full production HTTP pipeline (`/v1/plugins/knowledge-base/api`) with zero production code changes and does not invent separate scoring systems for parsing or chunking (recording only ingestion failure counts). Quantitative scoring focuses on the retrieval and context assembly output returned by `/retrieve` across `fts`, `vector`, and `hybrid` modes and context expansion options, directly reusing Ragas retrieval metrics (`IDBasedContextPrecision`, `IDBasedContextRecall`, `NonLLMContextPrecisionWithReference`, `NonLLMContextRecall`, plus optional LLM-judged `LLMContextPrecisionWithReference` and `LLMContextRecall`).
4. **Roll out datasets and generation in phases.** Phase 1 starts with 1–2 representative public datasets that work directly with currently registered parsers (English **Qasper** and Chinese **CRUD-RAG**, plus optional **watsonxDocsQA** for fast internal smoke checks and **MultiHop-RAG** / **DuReader_retrieval** as optional supplements). Phase 2 adds **FinanceBench** and **InduOCRBench** once PDF/OCR parser services are merged and registered, and enables Ragas `Faithfulness`, `AnswerAccuracy`, and `ResponseRelevancy` when answer generation is attached.

# Motivation

## Current codebase state and gaps

The product implementation of the Knowledge Base plugin (`plugins/knowledge-base/`) is largely in place:

- **Parser and locator contracts.** `parser_contract.py` defines versioned `ParsedDocument`, `ParsedBlock`, `Coverage`, and 9 locator kinds. `content.py` currently registers 3 format families in `PARSERS`: Markdown (`.md`, `.markdown`), HTML (`.html`, `.htm`), and standalone images (`.jpg`, `.jpeg`, `.png`, `.webp` via RapidOCR). Five additional modules (`parse_txt.py`, `parse_csv.py`, `docx.py`, `pptx.py`, `xlsx.py`) are implemented but not yet registered in `PARSERS`; PDF parsing is not yet implemented (`pypdfium2==5.15.2` is pinned only in the `knowledge-base-formats` extra).
- **Retrieval and context assembly.** `store.py` and `service.py` implement full-text search (SQLite FTS5 `bm25` or OceanBase `MATCH ... AGAINST` with jieba Chinese tokenization), vector search (pinned `BAAI/bge-small-zh-v1.5`, revision `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`, 512-token limit), and RRF hybrid fusion across SQLite, SeekDB, and OceanBase. `POST /retrieve` supports `mode ∈ {hybrid, fts, vector}`, `limit`, and context expansion controls (`expand_document`, `expand_section`, `expand_links`, `include_outline`).
- **Automated tests.** The plugin is covered by 22 unit test files under `tests/knowledge_base/` and 10 end-to-end test files under `tests/e2e/test_knowledge_base*.py`.

By contrast, the existing `evaluation/knowledge_base/` harness does not measure production retrieval quality:

- **Bypasses production retrieval.** `score_retrieval` embeds parsed blocks directly and computes offline file-level maximum cosine similarity, skipping `POST /uploads`, `POST /retrieve`, structural chunking, jieba tokenization, full-text indexing, RRF fusion, and context expansion.
- **Tiny synthetic corpus at file granularity.** It covers only 11 synthetic files (5 of whose extensions are not yet in `PARSERS`), uses provisional unmeasured thresholds (`recall@3=0.90`, `mrr@3=0.70`), and runs only `dry-run` in CI (`knowledge-base-evaluation`).
- **Cannot guide retrieval improvements.** On real English and Chinese documents, contributors cannot measure the recall delta between `fts`, `vector`, and `hybrid`, the effect of chunk size and overlap, or the precision/recall trade-off of context expansion.

## Why build on Ragas

RAG evaluation tooling is already well-established in the ecosystem. Rather than investing heavy Phase 1 engineering effort to build and maintain a private scoring engine, custom evidence aligner, and bespoke judge orchestrator, integrating **Ragas** delivers faster, more sustainable value:

- **Expose real retrieval defects quickly.** Establishing a reproducible baseline on public datasets immediately surfaces chunking, tokenization, indexing, and ranking issues to guide Knowledge Base optimization.
- **Avoid duplicating standard metrics.** Reusing Ragas data models and metric definitions reduces ongoing maintenance cost and keeps metric semantics transparent.
- **Scale cleanly to Phase 2.** Phase 1 focuses on retrieval quality using Ragas retrieval metrics; once generative QA is wired in, `Faithfulness`, `AnswerAccuracy`, and `ResponseRelevancy` plug into the same `SingleTurnSample` pipeline with no schema rewrite.

## Goals and non-goals

**Goals:**

- Keep the existing `evaluation/knowledge_base/` script and parser unit tests untouched in Phase 1 while adding the new Ragas-based suite in an independent directory, deferring legacy retirement until the new suite stabilizes.
- Drive knowledge-base creation, settings, uploads, ingestion, retrieval, and context assembly solely through the production HTTP API with zero production code changes.
- Establish an offline-rescorable, reproducible Ragas baseline across representative English and Chinese public datasets and `fts` / `vector` / `hybrid` modes.
- Keep the architecture cleanly extensible for Phase 2 PDF/OCR datasets and generative QA metrics.

**Non-goals:**

- Do not delete or modify `evaluation/knowledge_base/`, existing parser unit test imports, or `.github/workflows/master.yml` in Phase 1.
- Do not modify `plugins/knowledge-base/` production behavior or add evaluation-only backdoor endpoints.
- Do not invent a private scoring taxonomy or collapse multiple metrics into a single composite score.
- Do not use LLM-generated synthetic datasets or hand-authored private datasets as the primary benchmark.
- Do not mix cross-session memory or long-context benchmarks (`LoCoMo`, `LongMemEval`, `AA-LCR`, `LongBench v2`) into Knowledge Base RAG evaluation; memory benchmarks remain under `evaluation/memory/`.
- Do not build cross-product comparison tables by copying third-party blog numbers produced under different splits, models, or judges; valid cross-product comparisons require re-running all systems through the same harness, split, context budget, and Ragas setup.

# Guide-level explanation

## End-to-end workflow

The new suite lives under `evaluation/` as a standalone `powercontext-eval` subpackage (`evaluation/knowledge_base_rag/`), isolating `ragas` and its dependencies behind an optional `knowledge-base-rag` extra. Execution is split into three composable stages—`prepare`, `run`, and `score`—so expensive ingestion and live retrieval are decoupled from metric evaluation:

```mermaid
flowchart LR
  D["Public Datasets<br/>Qasper / CRUD-RAG"] --> P["prepare<br/>Download, verify, convert to Markdown"]
  P --> R["run<br/>Production HTTP ingest and /retrieve"]
  R --> T["retrieval_trace.jsonl<br/>Raw hits and run manifest"]
  T --> S["score<br/>Map to Ragas SingleTurnSample"]
  S --> M["Ragas Metrics<br/>IDBased / NonLLM / optional LLM"]
  M --> O["report.json + report.md<br/>Per-mode comparison and trace details"]
```

Persisting `retrieval_trace.jsonl` lets contributors iterate on Ragas metric combinations, string-matching thresholds, or judge models offline without re-uploading corpora or restarting the server.

## Configuration and CLI example

Each public dataset is configured via a declarative YAML file that pins the dataset split, sampling seed, Knowledge Base chunking parameters, retrieval matrix, and enabled Ragas metrics:

```yaml
schema: powercontext.kb-rag-eval/v1
dataset:
  adapter: qasper
  split: validation
  sample_docs: 100
  seed: 42
  license: CC-BY-4.0
server:
  base_url: http://127.0.0.1:8123
  api_prefix: /v1/plugins/knowledge-base/api
knowledge_base:
  chunking:
    max_chars: 360
    overlap: 40
    table_row_mode: packed
retrieval:
  modes: [fts, vector, hybrid]
  top_k: [3, 5, 10]
  expand_document: true
  expand_section: false
  expand_links: 0
  context_max_chars: 6000
ragas:
  metrics:
    - id_based_context_precision
    - id_based_context_recall
    - non_llm_context_precision
    - non_llm_context_recall
  llm_metrics_enabled: false
```

Typical local execution flow:

```bash
# 1. Sync the evaluation environment with the optional knowledge-base-rag extra
uv sync --project evaluation --extra knowledge-base-rag --locked

# 2. Download, verify, and convert the public dataset to upload-ready files
uv run --project evaluation kb-rag-eval prepare \
  --config evaluation/knowledge_base_rag/configs/qasper.yaml \
  --work-dir .artifacts/kb-eval/qasper

# 3. Drive a running PowerContext server for ingestion and retrieval, saving traces
uv run --project evaluation kb-rag-eval run \
  --config evaluation/knowledge_base_rag/configs/qasper.yaml \
  --work-dir .artifacts/kb-eval/qasper

# 4. Score saved retrieval traces offline with Ragas and render JSON + Markdown reports
uv run --project evaluation kb-rag-eval score \
  --work-dir .artifacts/kb-eval/qasper
```

## Dataset selection and phasing

Datasets are selected against five criteria: complete direct download of corpus and labels, alignment with local document RAG, authoritative public ground truth, compatibility with currently registered parsers in Phase 1, and clear licensing with strong industry adoption.

### Phase 1 datasets (retrieval and assembly baseline, no PDF blocker)

| Role | Dataset | Language & scale | Ground-truth annotations | License | Phase 1 role |
| --- | --- | --- | --- | --- | --- |
| **English primary** | [Qasper](https://huggingface.co/datasets/allenai/qasper) (AI2) | English; 1,585 NLP papers / 5,049 questions | Structured sections and paragraphs, paragraph-level `evidence`, sentence-level `highlighted_evidence`, gold answers, `unanswerable` flags | CC BY-4.0 | Primary English benchmark: high adoption (25k+ HF 30-day downloads, 630 citations), clean Markdown conversion with no PDF blocker, supports both ID-based and evidence-text Ragas metrics |
| **Chinese primary** | [CRUD-RAG](https://github.com/IAAR-Shanghai/CRUD_RAG) | Chinese; 80,000+ news documents / 4 task types including QA | Chinese retrieval and QA ground truth suited to Chinese chunking and retrieval | Apache-2.0 | Primary Chinese benchmark: exercises jieba tokenization, Chinese full-text search, and `BAAI/bge-small-zh-v1.5` vector recall |
| **Internal smoke (optional)** | [watsonxDocsQA](https://huggingface.co/datasets/ibm-research/watsonxDocsQA) (IBM) | English; 1,144 product docs / 75 questions (45 dev + 30 test) | Native `md_document` / `html_document`, gold doc IDs, evidence text | Apache-2.0 | Fast internal engineering smoke check only: **not for external or cross-product comparisons** (only 30 test questions at 3.33% weight each, 50/75 model-synthesized, minimal industry adoption) |
| **Optional Phase 1 supplements** | [MultiHop-RAG](https://github.com/yixuantt/MultiHop-RAG) / [DuReader_retrieval](https://arxiv.org/abs/2203.10232) | English 609 news docs, 2,556 queries / Chinese 90K query qrels | MultiHop-RAG tests 2–4 doc multi-hop recall and unanswerable queries; DuReader_retrieval provides standard Chinese IR qrels | ODC-BY / Public | Add as needed after the primary English and Chinese baselines stabilize |

### Phase 2 datasets (after PDF / OCR parsers and generation land)

| Dataset | Domain & scale | License & publication boundary | Prerequisite |
| --- | --- | --- | --- |
| [FinanceBench](https://github.com/patronus-ai/financebench) | English SEC filing PDFs; 150 expert-verified open-source questions (10,231 total) | Paper carries CC BY-NC-ND restrictions; verify license before any external publication | PDF parser merged and registered in `PARSERS` |
| [InduOCRBench](https://huggingface.co/datasets/qihoo360/InduOCRBench) | Industrial OCR + RAG; 570 PDFs / 3,402 pages / 2,071 RAG QA across 11 layout challenge types | Academic and non-commercial research only; internal evaluation only | PDF parser and OCR pipeline ready; quantifies RAG recall drop caused by OCR degradation |
| [LegalBench-RAG](https://github.com/zeroentropy-ai/legalbenchrag) / [DuReader-vis](https://github.com/baidu/DuReader) | English contract character-span retrieval / Chinese 158K document image QA | Public | Optional extensions for precise span retrieval and Chinese image OCR retrieval |

### Explicitly excluded datasets

- **CRAG** (Meta KDD Cup 2024): Relies on mock web and mock KG APIs rather than local document ingestion.
- **BrowseComp-Plus**: Targets multi-turn deep-research web agents rather than document RAG.
- **AA-LCR / LongBench v2**: Evaluate long-context reasoning rather than retrieval augmentation; track separately if needed.
- **LoCoMo / LongMemEval**: Target cross-session agent memory, already covered under `evaluation/memory/`.

## Metrics and reading reports

Phase 1 directly reuses built-in Ragas retrieval metrics without inventing a custom scoring taxonomy:

| Phase | Ragas metric classes | Granularity & mechanism | What it measures |
| --- | --- | --- | --- |
| **Phase 1 default (zero LLM cost)** | `IDBasedContextPrecision`, `IDBasedContextRecall` | Document-ID level (set/rank comparison) | Whether gold documents are retrieved and ranked near the top of top-K |
| **Phase 1 default (zero LLM cost)** | `NonLLMContextPrecisionWithReference`, `NonLLMContextRecall` | Evidence-text level (`rapidfuzz` string similarity) | Whether the passages carrying the actual evidence appear in the returned chunks |
| **Phase 1 optional (LLM judge enabled)** | `LLMContextPrecisionWithReference`, `LLMContextRecall` | Semantic level (LLM judge against gold answer) | Whether retrieved context supports the reference answer when verbatim evidence spans are absent or paraphrased (such as CRUD-RAG) |
| **Phase 2 (generation attached)** | `Faithfulness`, `AnswerAccuracy`, `ResponseRelevancy` | End-to-end answer level | Groundedness against retrieved context, factual correctness, and answer relevance |

Reports present document-level and evidence-level metrics side by side in a `mode × top_k` table without collapsing them into a single composite score. Every report includes a run manifest header (dataset version, license, seed, chunking settings, expansion flags, pinned embedding model revision, and Ragas version) plus ingestion-failure summaries and lowest-scoring queries for debugging.

## Impact on existing contributors and parallel coexistence

- **Zero breaking changes in Phase 1.** The existing `evaluation/knowledge_base/` commands (`python -m evaluation.knowledge_base dry-run / parse / retrieve`), the six parser unit test files that import from it, and the CI `knowledge-base-evaluation` job remain completely unchanged during Phase 1.
- **Clear separation of duties.** During coexistence, `evaluation/knowledge_base/` remains limited to the existing synthetic parser-contract baseline, while `evaluation/knowledge_base_rag/` owns the Ragas-based public-dataset RAG benchmark against a live server (run manually or on scheduled baselines, with offline suite unit tests in the `evaluation` pytest suite).
- **Smooth deferred retirement.** Once `evaluation/knowledge_base_rag/` stabilizes and produces repeatable Phase 1 baselines, a dedicated follow-up PR will move the parser regression fixtures and `score_parse` into `tests/knowledge_base/` and retire the legacy `evaluation/knowledge_base/` script.

# Reference-level explanation

## 1. Coexistence with `evaluation/knowledge_base/` and deferred retirement

Six unit test files under `tests/knowledge_base/` (`test_docx.py`, `test_docx_renderer.py`, `test_evaluation.py`, `test_pptx.py`, `test_text_csv_parsers.py`, `test_xlsx.py`) currently import fixtures or `score_parse` from `evaluation/knowledge_base/`, and `.github/workflows/master.yml` invokes `dry-run` in `knowledge-base-evaluation`. This RFC follows a two-step **parallel bring-up, then deferred retirement** path:

### Step 1: Parallel coexistence in Phase 1 (initial implementation scope)

- Leave all files under `evaluation/knowledge_base/`, the six dependent unit test imports, and the `knowledge-base-evaluation` job in `.github/workflows/master.yml` **untouched**.
- Place the new suite in an independent `evaluation/knowledge_base_rag/` directory and document the boundary clearly in `evaluation/README.md` and both suite READMEs.
- Add `evaluation/knowledge_base_rag/**` to the `knowledge_base` path group in `.github/ci-paths.toml` and `.github/CODEOWNERS` as needed.

### Step 2: Deferred legacy retirement (separate follow-up PR after stabilization)

Once the new suite produces repeatable baselines on Qasper and CRUD-RAG, retire the legacy offline script in a dedicated follow-up PR:

| Existing file / workflow | Follow-up retirement action | Rationale |
| --- | --- | --- |
| `evaluation/knowledge_base/fixtures.py` | Move to `tests/knowledge_base/parser_fixtures.py` | Preserves deterministic synthetic fixtures and expected annotations for parser unit tests |
| `evaluation/knowledge_base/raster_assets.json` | Move to `tests/knowledge_base/fixtures/raster_assets.json` | Supports OCR and raster image fixture generation |
| `score_parse`, `text_similarity`, `matches_locator` in `evaluation/knowledge_base/__main__.py` | Move to `tests/knowledge_base/parser_scoring.py` | Keeps block-level contract assertions in `test_docx.py`, `test_xlsx.py`, `test_text_csv_parsers.py`, and `test_evaluation.py` working |
| `score_retrieval`, `dry-run` CLI, `manifest.json`, `dependencies.json` in `evaluation/knowledge_base/` | Remove | Offline file-level cosine scoring and provisional thresholds are superseded by the stabilized Ragas suite; dependency pins live in root `uv.lock` |
| `evaluation/knowledge_base/legacy.py`, `legacy-baseline.json` | Confirm disposition before retirement (see Unresolved questions) | Used only for legacy parser output hash comparison |
| `knowledge-base-evaluation` job in `.github/workflows/master.yml` | Remove (keep `knowledge-base` unit and E2E job) | Previously executed only legacy `dry-run` |

## 2. Package layout and dependency isolation

Following `evaluation/README.md`, the new suite is packaged as a standalone `powercontext-eval` subpackage under `evaluation/knowledge_base_rag/`:

```text
evaluation/knowledge_base_rag/
├── README.md
├── configs/
│   ├── qasper.yaml
│   ├── crud_rag.yaml
│   └── watsonx_smoke.yaml
├── src/powercontext_eval_knowledge_base_rag/
│   ├── __init__.py
│   ├── cli.py                # kb-rag-eval: prepare / run / score
│   ├── config.py             # Pydantic config contract
│   ├── models.py             # CorpusDocument / EvalQuestion / RetrievalTrace / RunManifest
│   ├── adapters/
│   │   ├── base.py           # DatasetAdapter protocol and deterministic sampling helpers
│   │   ├── qasper.py
│   │   ├── crud_rag.py
│   │   └── watsonx.py
│   ├── client.py             # Production Knowledge Base HTTP client
│   ├── pipeline.py           # prepare / ingest / retrieve orchestration
│   ├── ragas_eval.py         # SingleTurnSample mapping and Ragas evaluate wrapper
│   └── reporting.py          # JSON + Markdown report rendering
└── tests/
    ├── test_adapters.py
    ├── test_client.py
    ├── test_ragas_eval.py
    └── test_reporting.py
```

Updates to `evaluation/pyproject.toml`:

- `[project.scripts]`: `kb-rag-eval = "powercontext_eval_knowledge_base_rag.cli:main"`
- `[project.optional-dependencies]`: `knowledge-base-rag = ["ragas>=...", "rapidfuzz>=...", "httpx>=0.28,<1", "pyyaml>=6,<7"]` (exact compatible bounds pinned in `evaluation/uv.lock` during implementation)
- Register the subpackage in `[tool.hatch.build.targets.wheel]`, `[tool.ty.src]`, and `[tool.pytest.ini_options]`. Tests that require `ragas` skip cleanly when the optional extra is not installed, and tests hitting external datasets, live servers, or external LLM judges are marked `@pytest.mark.live`.

The root `pyproject.toml` and runtime `powercontext` package **add zero `ragas` dependencies**.

## 3. Unified dataset adapter contract

All datasets normalize into typed Pydantic models through a shared `DatasetAdapter` protocol:

```python
class CorpusDocument(BaseModel):
    doc_id: str                 # Stable logical document ID within the dataset
    relative_path: str          # Normalized relative path (e.g. "papers/1909.00694.md") accepted by plugin upload validation
    content_bytes: bytes        # Raw or converted document bytes
    title: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

class EvalQuestion(BaseModel):
    query_id: str
    question: str
    reference_doc_ids: list[str]
    reference_contexts: list[str] = Field(default_factory=list)
    reference_answer: str | None = None
    has_answer: bool = True
    question_type: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
```

### Format conversion and parser registry compatibility

`plugins/knowledge-base/pc_knowledge_base/content.py` currently registers `.md`/`.markdown`, `.html`/`.htm`, and `.jpg`/`.jpeg`/`.png`/`.webp` in `PARSERS`. Phase 1 adapters write compatible files without distorting source text:

| Dataset | Upstream format | `prepare` output format | Conversion rule |
| --- | --- | --- | --- |
| **Qasper** | JSON (`title`, `abstract`, `full_text.section_name` + `paragraphs`) | `.md` | Render sections and paragraphs as standard Markdown while preserving paragraph boundaries |
| **CRUD-RAG** | 80,000+ `.txt` Chinese news articles | `.md` | Preserve article body verbatim with a `.md` extension (switchable to `.txt` once `TXT_ADAPTER` is registered) |
| **watsonxDocsQA** | JSON/Parquet with `md_document` / `html_document` | `.md` (or `.html`) | Write `md_document` directly (optional `.html` comparison) |
| **MultiHop-RAG** (supplement) | JSON news corpus with title, timestamp, body | `.md` | Render title and body as Markdown; retain metadata in `metadata` |
| **FinanceBench / InduOCRBench** (Phase 2) | Raw PDFs | `.pdf` | Requires PDF parser registration in `PARSERS` |

### Deterministic sampling and unanswerable questions

- **Document-grouped sampling.** Large corpora (such as Qasper's 1,585 papers or CRUD-RAG's 80k+ articles) support configurable `sample_docs` with a fixed `seed`. Sampling selects documents first (or guarantees that every `reference_doc_id` for sampled questions plus distractor documents is included) so evaluation never drops gold documents from the indexed pool.
- **Unanswerable question isolation.** Questions with `has_answer == False` (such as Qasper `unanswerable` or MultiHop-RAG `null_query`) have empty `reference_doc_ids` and `reference_contexts`. During retrieval scoring, they are isolated into an `unanswerable_slice` summary (reporting hit counts and score distribution) rather than polluting positive Precision / Recall averages.

## 4. Production HTTP execution and context assembly mapping

The client interacts exclusively with the public Knowledge Base HTTP routes under `/v1/plugins/knowledge-base/api` (supporting configured auth headers such as Bearer tokens or API keys), without importing plugin internals or touching plugin storage directly.

### HTTP execution contract

| Stage | HTTP route | Contract |
| --- | --- | --- |
| 1. Space setup | `GET /me/default-space` or `POST /spaces` | Resolve or create an isolated evaluation space |
| 2. KB creation | `POST /knowledge-bases` | Create an isolated `scope_id` per run (or reuse by config fingerprint) bound to `space_scope_id` |
| 3. Chunking settings | `PATCH /scopes/{scope_id}/settings` | Apply configured `chunking` (`max_chars`, `overlap`, `table_row_mode`, `max_chunks_per_doc`) and record the returned settings `version` |
| 4. Document upload | `POST /scopes/{scope_id}/uploads` | Binary upload per file (validated ≤ 16 MB) with deterministic `idempotency_key` derived from `(dataset_fingerprint, doc_id)` and `relative_path`; persist `doc_id ↔ (relative_path, document_id, request_id)` map |
| 5. Import completion | `GET /scopes/{scope_id}/imports/{request_id}` | Poll until terminal state (`completed` or failure); record `published_revision` and any failures in `ingest_failures` without silently dropping affected queries |
| 6. Retrieval sweep | `POST /scopes/{scope_id}/retrieve` | Sweep `modes × top_k` with configured `expand_document`, `expand_section`, `expand_links`, and `include_outline`; record raw `hits`, latency, and assembled context |

### Mapping `/retrieve` hits to Ragas inputs

The trace converter deterministically transforms each `/retrieve` response into Ragas fields:

- **`retrieved_context_ids`:** Walk `hits` in ranked order, map each hit's `document_id` (or `relative_path`) back to its logical dataset `doc_id` using the ingestion map, and deduplicate while preserving first-hit rank. Document-level `IDBasedContextPrecision` and `IDBasedContextRecall` therefore evaluate document ranking accurately even when multiple chunks from the same document appear in top-K.
- **`retrieved_contexts`:** Collect each hit's delivered text (chunk body plus any expanded document, section, or linked context returned when `expand_*` flags are enabled), bounded by an optional `context_max_chars` budget. Comparing runs with expansion off vs on or across budgets directly measures context assembly impact on `NonLLMContextRecall` and `NonLLMContextPrecisionWithReference`.
- **Trace persistence:** Each line of `retrieval_trace.jsonl` stores `query_id`, `mode`, `top_k`, `latency_ms`, raw `hits` (`chunk_id`, `document_id`, `score`, `source_locator`), derived `retrieved_context_ids` and `retrieved_contexts`, and a `gold_docs_ingested` flag.

## 5. Ragas metric wiring and scoring contract

`kb-rag-eval score` loads `retrieval_trace.jsonl` and `EvalQuestion` records, grouping samples by `(mode, top_k)` into `ragas.EvaluationDataset`:

| `SingleTurnSample` field | Source | Applicability |
| --- | --- | --- |
| `user_input` | `EvalQuestion.question` | All phases |
| `retrieved_context_ids` | Deduplicated, rank-ordered logical `doc_id`s from trace | Document-level retrieval metrics |
| `reference_context_ids` | `EvalQuestion.reference_doc_ids` | Document-level retrieval metrics |
| `retrieved_contexts` | Ranked chunk / assembled context strings from trace | Evidence-text & semantic retrieval metrics; Phase 2 generation |
| `reference_contexts` | `EvalQuestion.reference_contexts` (when provided) | Non-LLM evidence-text retrieval metrics |
| `reference` | `EvalQuestion.reference_answer` (when provided) | Optional LLM retrieval metrics; Phase 2 answer accuracy |
| `response` | Generated answer (omitted in Phase 1) | Phase 2 `Faithfulness`, `AnswerAccuracy`, `ResponseRelevancy` |

### Metric activation and degradation rules

1. **Document-level retrieval (default on):** Enabled whenever `has_answer == True` and `reference_context_ids` is non-empty, running `IDBasedContextPrecision` and `IDBasedContextRecall`.
2. **Evidence-text retrieval (auto-enabled when annotated):** Enabled when the dataset provides `reference_contexts` (such as Qasper `evidence` / `highlighted_evidence` or watsonxDocsQA `ground_truths_contexts`), running `NonLLMContextPrecisionWithReference` and `NonLLMContextRecall` via `rapidfuzz` with the configured similarity threshold recorded in the manifest. Datasets lacking verbatim evidence passages skip this group and report `evidence_coverage = 0%`.
3. **LLM-judged semantic retrieval (explicit opt-in):** Enabled only when `llm_metrics_enabled: true`, judge model credentials are configured, and `reference` is present, running `LLMContextPrecisionWithReference` and `LLMContextRecall`. Judge temperature is pinned to `0`, judge model/version and Ragas version are logged in the manifest, and `--repeats 2` is supported to measure judge variance.
4. **Transparent ingestion-failure accounting:** Queries whose gold document failed ingestion remain in the primary aggregate as zero-recall misses (reflecting true end-to-end failure) while reports also break out `ingest_failed_queries` and a retrieval-only score over successfully ingested gold documents.

## 6. Report formats, reproducibility manifest, licensing, and validation plan

Every `kb-rag-eval score` run produces both a machine-readable `report.json` and a human-readable `report.md`:

- **Machine-readable report (`report.json`):** Contains top-level `schema` (`powercontext.kb-rag-eval-report/v1`), `manifest` (full run manifest), `ingest_summary` (total documents, succeeded count, `ingest_failures` list, and affected `query_id`s), `metrics_by_config` (per-`(mode, top_k)` Ragas metric means, sample counts, and `evidence_coverage`), `unanswerable_slice` (hit count and score distribution on unanswerable queries), and `per_query` (per-query scores, latency, and `gold_docs_ingested` flag).
- **Human-readable report (`report.md`):** Displays the run manifest and dataset license notice at the top, presents document-level and evidence-level Ragas metrics side by side in a `mode × top_k` table (no composite score), and appends ingestion failure summaries and lowest-scoring examples for debugging.

`manifest` records the full reproducibility context:

- **System identity:** git commit, database backend (SQLite / SeekDB / OceanBase), Knowledge Base plugin version, pinned embedding model and revision (`BAAI/bge-small-zh-v1.5`, `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`).
- **Experiment config:** `chunking` settings, `retrieval` sweep (`modes`, `top_k`, `expand_*`, `context_max_chars`), recorded `published_revision`s.
- **Dataset and evaluator identity:** dataset name, upstream version/commit, SHA-256 checksums, license tag, sampling seed and counts, Ragas version, `rapidfuzz` threshold, and optional LLM judge model and temperature.

**License governance:**

- `Apache-2.0` (CRUD-RAG, watsonxDocsQA), `CC BY-4.0` (Qasper), and `ODC-BY` (MultiHop-RAG) may be used for internal baselines and public reports with attribution.
- Datasets carrying non-commercial or no-derivatives terms (such as Phase 2 FinanceBench paper restrictions and InduOCRBench) are restricted to internal evaluation; verify upstream license terms before any external publication.

**Validation plan and CI boundaries (distinguishing fixtures/mocks from live runs):**

| Validation tier | Execution & dependencies | What it verifies | In PR CI? |
| --- | --- | --- | --- |
| **Offline unit tests & local fixtures** | `uv run --directory evaluation pytest -m "not live"`; static miniature dataset fixtures and a local mock HTTP server | Dataset adapter conversion, deterministic document-grouped sampling, HTTP request/retry/error handling, `retrieval_trace.jsonl` → `SingleTurnSample` mapping, metric activation/degradation, and report rendering | Yes (no network, live models, or paid APIs) |
| **Live local server smoke** | Real PowerContext Server + Knowledge Base plugin (SQLite/SeekDB/OceanBase) on a small sampled config (such as `watsonx_smoke.yaml` or a small Qasper subset) | Real `/uploads`, async import polling, `/retrieve` response mapping, and end-to-end Ragas scoring | No (`@pytest.mark.live` / manual or scheduled acceptance) |
| **Public dataset baseline runs** | Real PowerContext Server + full or fixed-seed sampled Qasper / CRUD-RAG, optionally with an LLM judge | Produces reproducible retrieval baselines to guide Knowledge Base optimization | No (manual or dedicated baseline runs, avoiding external network flakiness and compute/model cost in PR CI) |

# Drawbacks

1. **Ragas dependency footprint and API churn.** Ragas pulls in third-party dependencies (`rapidfuzz`, `datasets`, `langchain-core`, etc.) and has changed metric class APIs across minor releases. Isolating it in the optional `knowledge-base-rag` extra of `evaluation/pyproject.toml` with pinned bounds protects the core package and other evaluation suites.
2. **Temporary coexistence of two directories.** Keeping `evaluation/knowledge_base/` and `evaluation/knowledge_base_rag/` side by side during Phase 1 can momentarily confuse new contributors. Clear README boundaries and a defined post-stabilization retirement follow-up keep the transition window bounded.
3. **Sensitivity of non-LLM string metrics to chunk boundaries.** `NonLLMContextPrecisionWithReference` and `NonLLMContextRecall` rely on `rapidfuzz` string distance; when an evidence span straddles two chunks or Markdown conversion alters whitespace, scores can under-report true recall. Pairing them with `IDBased*` document metrics and optional `LLMContextRecall` mitigates blind spots.
4. **Phase 1 omits PDF/OCR and generative QA.** Because PDF parsing is not yet registered and the plugin has no built-in generator, Phase 1 baselines do not measure scanned PDFs, complex tables, or answer hallucination; those are deferred to Phase 2.
5. **Single pinned embedding model impacts English recall.** Because `plugins/knowledge-base/` currently pins `BAAI/bge-small-zh-v1.5` (a Chinese-oriented embedding model), English vector recall on Qasper will reflect that product limitation. This is a genuine signal worth surfacing (and highlights the contribution of FTS in hybrid mode), but English and Chinese scores must be interpreted with this constraint noted explicitly.

# Rationale and alternatives

| Decision | Chosen approach | Alternatives considered | Why alternatives were rejected |
| --- | --- | --- | --- |
| **Evaluation framework** | Thin adapter layer on Ragas reusing built-in metrics | Build a bespoke L1–L4 scoring engine with custom evidence aligner, ALCE NLI, and custom failure taxonomy | Mature RAG evaluation tooling already exists; building and maintaining a private scoring framework duplicates effort and slows Phase 1 delivery. Targeted diagnostics can be added later only if Ragas proves insufficient |
| **Legacy `evaluation/knowledge_base/`** | Keep the legacy script untouched in Phase 1 while building `evaluation/knowledge_base_rag/`; migrate parser fixtures to `tests/knowledge_base/` and retire the old CLI in a follow-up PR once the new suite stabilizes | Delete `evaluation/knowledge_base/` and refactor 6 parser unit tests + CI in the initial Phase 1 PR | Coupling new benchmark bring-up with legacy test and CI migration increases Phase 1 review and regression risk; an additive Phase 1 lets the new suite prove itself before retiring the old baseline |
| **Phase 1 English primary dataset** | Qasper (paired with CRUD-RAG for Chinese; watsonxDocsQA optional internal smoke only) | Use watsonxDocsQA as the primary English benchmark | As measured in [Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320), `watsonxDocsQA` has only 75 questions (30 test questions at 3.33% weight each), 2/3 model-synthesized, and ~397 30-day HF downloads with no cross-product adoption. Qasper offers high adoption (25k+ downloads, 630 citations), CC BY-4.0 licensing, and rich paragraph/sentence evidence annotations |
| **Phase 1 pipeline scope** | Ingestion, parsing, chunking, retrieval, and context assembly first | Wire end-to-end LLM answer generation and judging in Phase 1 | The Knowledge Base plugin does not yet ship generative QA; decoupling retrieval first yields faster, lower-variance baselines while keeping the Ragas schema ready for Phase 2 generation |
| **Execution boundary** | Drive production HTTP `/uploads` and `/retrieve` | Call internal Python modules or compute offline cosine similarity | Only the production HTTP path exercises upload validation, async ingestion, chunking settings, jieba/FTS, RRF fusion, and `expand_*` context assembly |

**Impact of not doing this:** Improvements to Knowledge Base chunking, tokenization, RRF fusion, link/section expansion, future multilingual embeddings, or rerankers would continue without reproducible public-dataset evidence, relying only on small synthetic unit tests.

# Prior art

- **[Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320):** Surveyed public enterprise-document, multi-hop, Chinese, and OCR RAG datasets along with industry adoption metrics, converging on reusing Ragas for a lean Phase 1 retrieval baseline and gradually superseding the legacy offline script.
- **PowerContext internals:** [RFC 2570](2570-knowledge-base.md) defines the Knowledge Base plugin architecture and APIs; `evaluation/memory/longmemeval_v2/`, `evaluation/coding/swebench_pro/`, and `evaluation/artifact_evolution/` establish the `powercontext-eval` subpackage layout, optional-dependency isolation, and offline-rescorable trace pattern.
- **[Ragas](https://docs.ragas.io/)** ([arXiv:2309.15217](https://arxiv.org/abs/2309.15217)): Widely adopted RAG evaluation library providing both deterministic retrieval metrics (`IDBasedContextPrecision`, `IDBasedContextRecall`, `NonLLMContextPrecisionWithReference`, `NonLLMContextRecall`) and LLM-based metrics (`LLMContextPrecisionWithReference`, `LLMContextRecall`, `Faithfulness`, `AnswerAccuracy`, `ResponseRelevancy`).
- **[OpenViking `benchmark/RAG`](https://github.com/volcengine/OpenViking/tree/main/benchmark/RAG):** Reference pattern for lightweight dataset adapters, YAML-driven run configs, and document-grouped sampling over public datasets including Qasper and FinanceBench.
- **[KnowEval](https://github.com/knowflow-ai/KnowEval)**, [ALCE](https://arxiv.org/abs/2305.14627), and **[InduOCRBench](https://arxiv.org/abs/2605.00911):** Reference methodologies for Phase 2 extensions covering abstention calibration, sentence-level citation verification, and linking OCR fidelity to RAG recall degradation.

# Unresolved questions

Four points should be confirmed before or during implementation:

1. **Phase 1 default dataset set and sample sizes.** Confirm launching with **Qasper** (English) and **CRUD-RAG** (Chinese) as the primary pair (with `watsonxDocsQA` retained only as an optional fast smoke config), and agree on default sampled sizes (for example 100–200 documents / 200–300 queries with a fixed seed) for routine baselines versus full-split runs.
2. **CRUD-RAG default Phase 1 metric set.** Because CRUD-RAG focuses on Chinese QA rather than verbatim span annotations, confirm how the adapter extracts `reference_context_ids` / `reference_contexts` and whether Phase 1 defaults to non-LLM metrics only or enables `LLMContextRecall` / `LLMContextPrecisionWithReference` for CRUD-RAG.
3. **Context assembly sweep and budget.** Confirm which `/retrieve` expansion combinations (`expand_document=false` vs `true`, `expand_section`, `expand_links`) and `context_max_chars` cap are included in the default Phase 1 sweep.
4. **Exit criteria for retiring the legacy script.** Confirm what stability milestone triggers the follow-up PR to retire `evaluation/knowledge_base/` (for example repeatable Phase 1 baselines on both Qasper and CRUD-RAG) and whether `legacy.py` and `legacy-baseline.json` should be migrated into `tests/knowledge_base/` or deleted at that time.

**Intentionally out of scope for Phase 1 (tracked separately):**

- Retiring `evaluation/knowledge_base/`, migrating its parser fixtures into `tests/knowledge_base/`, and removing the `knowledge-base-evaluation` CI job (deferred to a dedicated follow-up PR after `evaluation/knowledge_base_rag/` stabilizes).

- Registering existing TXT / CSV / DOCX / PPTX / XLSX parser modules in `content.py` and implementing a PDF parser (product capability work, independent of Phase 1 evaluation).
- Adding generative QA capabilities inside the Knowledge Base plugin.
- Cross-product multi-system benchmark orchestration and public leaderboard publication.

# Future possibilities

- **Deferred retirement of the legacy offline script.** Once `evaluation/knowledge_base_rag/` stabilizes, open a dedicated follow-up PR to move the parser regression fixtures and `score_parse` from `evaluation/knowledge_base/` into `tests/knowledge_base/` and remove the legacy offline cosine script and CI `dry-run` job.
- **Phase 2 PDF and OCR benchmarks.** Once PDF and additional office parsers are registered, integrate **FinanceBench** (enterprise annual reports and tables) and **InduOCRBench** (11 industrial OCR challenge categories) to measure OCR-to-RAG recall degradation, plus optional **LegalBench-RAG** and **DuReader-vis**.
- **Phase 2 generative QA and citation evaluation.** Once answer generation is attached, enable Ragas `Faithfulness`, `AnswerAccuracy`, and `ResponseRelevancy` on the same `SingleTurnSample` pipeline and add abstention tracking on unanswerable splits (`Qasper`, `MultiHop-RAG`).
- **Multilingual embeddings and reranking experiments.** When the Knowledge Base plugin lifts the single-model `BAAI/bge-small-zh-v1.5` constraint or adds reranking, reuse the exact same datasets and traces to measure cross-lingual and reranking gains.
- **Cross-product comparisons.** Reuse the dataset adapters, fixed splits, context budgets, and Ragas scoring stage with thin HTTP adapters for peer knowledge-base systems to produce fair side-by-side comparisons.
