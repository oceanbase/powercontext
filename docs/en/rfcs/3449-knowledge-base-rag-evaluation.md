---
title: "RFC 3449: Knowledge Base RAG Evaluation Built on Ragas and Public Datasets"
description: "Establish a reproducible, Ragas-based public dataset RAG benchmark driven through the production Knowledge Base HTTP API, concluding Phase 1 by retiring the legacy offline script and migrating parser regressions into tests."
---

- Proposal Name: `knowledge_base_rag_evaluation`
- Start Date: 2026-12-22
- RFC PR: [oceanbase/powercontext#3449](https://github.com/oceanbase/powercontext/pull/3449)
- Tracking Issue: [oceanbase/powercontext#3423](https://github.com/oceanbase/powercontext/issues/3423)

# Summary

Building on the public dataset survey and review consensus around [Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320), this RFC proposes a reproducible, low-maintenance RAG evaluation suite for the PowerContext Knowledge Base plugin ([RFC 2570](2570-knowledge-base.md)):

1. **Deliver Phase 1 in two sequential steps and finish with a single evaluation suite.** In **Phase 1A**, implement the new suite in `evaluation/knowledge_base_rag/` alongside the existing `evaluation/knowledge_base/` without modifying legacy files, parser unit tests, or CI until baselines stabilize. As the **final step of Phase 1 (Phase 1B)**, open a dedicated cleanup PR to move the required parser regression fixtures and assertions into `tests/knowledge_base/` and remove the legacy offline cosine CLI and `dry-run` CI job, leaving one knowledge-base evaluation suite to maintain.
2. **Build a thin adapter layer on top of Ragas.** Reuse [Ragas](https://docs.ragas.io/) (`SingleTurnSample`, `EvaluationDataset`, `evaluate`) and its built-in metrics instead of building a custom end-to-end evaluation framework or inventing a bespoke scoring taxonomy. PowerContext-owned code stays limited to dataset adapters, a production HTTP driver, and reproducible run manifests, with minimal-config YAML defaults and standard Ragas provider/environment-variable credential handling for optional LLM metrics.
3. **Exercise ingestion, parsing, chunking, retrieval, and context assembly end to end, scoring recall at the retrieval output with Ragas.** Because the Knowledge Base plugin does not yet ship generative QA, Phase 1 runs the full production HTTP pipeline (`/v1/plugins/knowledge-base/api`) with zero production code changes and does not invent separate scoring systems for parsing or chunking (recording only ingestion failure counts). Quantitative scoring focuses on the retrieval and context assembly output returned by `/retrieve` across `fts`, `vector`, and `hybrid` modes and context expansion options, directly reusing Ragas retrieval metrics (`IDBasedContextPrecision`, `IDBasedContextRecall`, `NonLLMContextPrecisionWithReference`, `NonLLMContextRecall`, plus optional LLM-judged `LLMContextPrecisionWithReference` and `LLMContextRecall`).
4. **Focus Phase 1 on two corpus-wide public datasets, then expand to original PDF/Office files and generation in Phase 2.** Phase 1 selects **MultiHop-RAG** (English multi-document corpus-wide retrieval, ODC-BY) and **CRUD-RAG** (Chinese corpus-wide news retrieval, Apache-2.0); smoke runs reuse small fixed-seed subsets of those exact two datasets rather than maintaining an extra adapter. Phase 2 ingests original unmodified PDF and Office files for **FinanceBench** and **InduOCRBench** once those parsers are registered, and enables Ragas `Faithfulness`, `AnswerAccuracy`, and `ResponseRelevancy` when answer generation is attached.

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

- Drive knowledge-base creation, settings, uploads, ingestion, retrieval, and context assembly solely through the production HTTP API with zero production code changes.
- Establish an offline-rescorable, reproducible Ragas baseline across two representative English and Chinese public datasets designed for corpus-wide retrieval, comparing `fts`, `vector`, and `hybrid` modes.
- Bring up and stabilize the new suite alongside the existing script first, then retire `evaluation/knowledge_base/` and migrate parser regression tests into `tests/knowledge_base/` as the final cleanup PR of Phase 1 so only one evaluation suite remains.
- Keep the architecture cleanly extensible for Phase 2 original-file PDF/Office benchmarks and generative QA metrics.

**Non-goals:**

- Do not modify `plugins/knowledge-base/` production behavior or add evaluation-only backdoor endpoints.
- Do not invent a private scoring taxonomy or collapse multiple metrics into a single composite score.
- Do not use LLM-generated synthetic datasets or hand-authored private datasets as the primary benchmark.
- Do not mix cross-session memory or long-context benchmarks (`LoCoMo`, `LongMemEval`, `AA-LCR`, `LongBench v2`) into Knowledge Base RAG evaluation; memory benchmarks remain under `evaluation/memory/`.
- Do not run single-document-scoped QA benchmarks (such as Qasper paper-relative questions without per-document isolation) as corpus-wide retrieval tasks.
- Do not build cross-product comparison tables by copying third-party blog numbers produced under different splits, models, or judges; valid cross-product comparisons require re-running all systems through the same harness, split, context budget, and Ragas setup.

# Guide-level explanation

## End-to-end workflow

The new suite lives under `evaluation/` as a standalone `powercontext-eval` subpackage (`evaluation/knowledge_base_rag/`), isolating `ragas` and its dependencies behind an optional `knowledge-base-rag` extra. Execution is split into three composable stages—`prepare`, `run`, and `score`—so expensive ingestion and live retrieval are decoupled from metric evaluation:

```mermaid
flowchart LR
  D["Public Datasets<br/>MultiHop-RAG / CRUD-RAG"] --> P["prepare<br/>Download, verify, prepare corpus files"]
  P --> R["run<br/>Production HTTP ingest and /retrieve"]
  R --> T["retrieval_trace.jsonl<br/>Raw hits and run manifest"]
  T --> S["score<br/>Map to Ragas SingleTurnSample"]
  S --> M["Ragas Metrics<br/>IDBased / NonLLM / optional LLM"]
  M --> O["report.json + report.md<br/>Per-mode comparison and trace details"]
```

Persisting `retrieval_trace.jsonl` lets contributors iterate on Ragas metric combinations, string-matching thresholds, or judge models offline without re-uploading corpora or restarting the server.

## Minimal configuration, defaults, and CLI example

Configuration separates **required fields** from **sensible built-in defaults**. Running a basic evaluation requires only a minimal YAML file; retrieval modes, `top_k`, server chunking defaults, context expansion, and deterministic Ragas metrics all default automatically:

```yaml
# Minimal runnable config (for example configs/multihop_rag_smoke.yaml)
dataset:
  adapter: multihop_rag
  sample_docs: 30
  seed: 42
server:
  base_url: http://127.0.0.1:8123
```

Additional overrides and optional LLM-based metrics are specified only when needed:

```yaml
# Optional overrides (omit any field to keep its default)
dataset:
  adapter: multihop_rag
  sample_docs: 200
  seed: 42
server:
  base_url: http://127.0.0.1:8123
knowledge_base:
  chunking:
    max_chars: 360
    overlap: 40
retrieval:
  modes: [fts, vector, hybrid]
  top_k: [3, 5, 10]
  expand_document: true
  context_max_chars: 6000
ragas:
  llm_metrics_enabled: true
  evaluator_llm:
    provider: openai-compatible   # Wired through Ragas llm_factory with standard SDK clients
    model: gpt-4o-mini
    base_url: https://api.openai.com/v1
    api_key_env: OPENAI_API_KEY   # Credentials come only from env vars, never YAML or reports
    temperature: 0
```

Typical local execution flow:

```bash
# 1. Sync the evaluation environment with the optional knowledge-base-rag extra
uv sync --project evaluation --extra knowledge-base-rag --locked

# 2. Download, verify, and prepare the public dataset files
uv run --project evaluation kb-rag-eval prepare \
  --config evaluation/knowledge_base_rag/configs/multihop_rag.yaml \
  --work-dir .artifacts/kb-eval/multihop_rag

# 3. Drive a running PowerContext server for ingestion and retrieval, saving traces
uv run --project evaluation kb-rag-eval run \
  --config evaluation/knowledge_base_rag/configs/multihop_rag.yaml \
  --work-dir .artifacts/kb-eval/multihop_rag

# 4. Score saved retrieval traces offline with Ragas and render JSON + Markdown reports
uv run --project evaluation kb-rag-eval score \
  --work-dir .artifacts/kb-eval/multihop_rag
```

Smoke tests reuse small, reproducible fixed-seed subsets of the exact same two datasets (`configs/multihop_rag_smoke.yaml`, `configs/crud_rag_smoke.yaml`) without maintaining a separate smoke dataset adapter.

## Dataset selection and phasing

Datasets are selected against six criteria:

1. **Alignment with original task assumptions.** Corpus-wide retrieval queries must be **self-contained** so target documents are uniquely identifiable across the full corpus; single-document-only questions (such as paper-relative *"What datasets are used?"*) are not repurposed for corpus-wide retrieval.
2. **Minimal preprocessing and reusable original annotations.** Source corpora should map cleanly to registered parsers without structural rewriting so upstream document IDs and evidence text remain directly reusable.
3. **Complete direct download.** Corpus and ground-truth labels must be directly downloadable without mock external search APIs.
4. **Authoritative public ground truth.** No LLM-generated synthetic datasets as primary benchmarks.
5. **Parser stage fit.** Phase 1 aligns with currently registered parsers; Phase 2 PDF/Office benchmarks ingest original unmodified files.
6. **Clear licensing and strong industry adoption.**

### Phase 1 datasets (two representative corpus-wide retrieval datasets)

| Role | Dataset | Language & scale | Ground-truth annotations & task fit | License | Phase 1 role |
| --- | --- | --- | --- | --- | --- |
| **English primary** | [MultiHop-RAG](https://github.com/yixuantt/MultiHop-RAG) (COLM 2024) | English; 609 news articles (`corpus.json`) / 2,556 queries (`MultiHopRAG.json`) | Natively designed for **corpus-wide multi-document retrieval** across 2–4 articles with self-contained queries; carries `evidence_list` (`url`, `title`, `source`, `published_at`, exact `fact` excerpts) across `inference_query`, `comparison_query`, `temporal_query`, and 301 `null_query` unanswerable items | ODC-BY | Primary English benchmark: strong adoption (12k+ HF 30-day downloads, 480 citations), directly feeds both `IDBased*` and `NonLLM*` Ragas metrics; small fixed-seed subset serves as English smoke test |
| **Chinese primary** | [CRUD-RAG](https://github.com/IAAR-Shanghai/CRUD_RAG) | Chinese; 80,000+ news articles (`80000_docs`) / QA and related tasks | Natively designed for corpus-wide Chinese news retrieval and QA (single- and multi-document QA), matching Chinese chunking and retrieval workloads | Apache-2.0 | Primary Chinese benchmark: exercises jieba tokenization, Chinese full-text search, and `BAAI/bge-small-zh-v1.5` vector recall; small fixed-seed subset serves as Chinese smoke test |

### Phase 2 datasets (after PDF / Office / OCR parsers and generation land)

| Dataset | Domain & scale | License & publication boundary | Prerequisite & original-file rule |
| --- | --- | --- | --- |
| [FinanceBench](https://github.com/patronus-ai/financebench) | English SEC filing PDFs; 150 expert-verified open-source questions (10,231 total) | Paper carries CC BY-NC-ND restrictions; verify license before any external publication | PDF parser merged and registered in `PARSERS`; **must ingest original PDF files directly** |
| [InduOCRBench](https://huggingface.co/datasets/qihoo360/InduOCRBench) | Industrial OCR + RAG; 570 PDFs / 3,402 pages / 2,071 RAG QA across 11 layout challenge types | Academic and non-commercial research only; internal evaluation only | PDF parser and OCR pipeline ready; **must ingest original PDF files directly** to capture real parser/OCR impact |
| [LegalBench-RAG](https://github.com/zeroentropy-ai/legalbenchrag) / [DuReader-vis](https://github.com/baidu/DuReader) / Office suites | English contract span retrieval / Chinese 158K document image QA / real DOCX, XLSX, PPTX corpora | Public | Register corresponding format parsers first; ingest PDF and Office files unmodified |

### Explicitly excluded from corpus-wide primary benchmarks

- **Qasper** (AI2): Originally a **single-paper QA** dataset containing paper-relative questions (such as *"What datasets are used?"* or *"What is the baseline?"*) that become ambiguous and misleading when evaluated across a multi-paper corpus. If used later for intra-document chunk retrieval, it must be scoped strictly per paper via `path_prefix` rather than run corpus-wide.
- **watsonxDocsQA**: Only 30 test queries (3.33% weight each), 2/3 model-synthesized, and minimal industry adoption; smoke runs reuse fixed-seed subsets of the two Phase 1 datasets instead of maintaining a separate adapter.
- **CRAG / BrowseComp-Plus**: Rely on mock web/KG search APIs or multi-turn open-web research rather than local document ingestion.
- **AA-LCR / LongBench v2 / LoCoMo / LongMemEval**: Target long-context reasoning or cross-session agent memory (covered under `evaluation/memory/`), not document knowledge-base retrieval.

## Metrics and reading reports

Phase 1 directly reuses built-in Ragas retrieval metrics without inventing a custom scoring taxonomy:

| Phase | Ragas metric classes | Granularity & mechanism | What it measures |
| --- | --- | --- | --- |
| **Phase 1 default (zero LLM cost)** | `IDBasedContextPrecision`, `IDBasedContextRecall` | Document-ID level (set/rank comparison) | Whether gold documents are retrieved and ranked near the top of top-K |
| **Phase 1 default (zero LLM cost)** | `NonLLMContextPrecisionWithReference`, `NonLLMContextRecall` | Evidence-text level (`rapidfuzz` string similarity) | Whether the passages carrying the actual evidence appear in the returned chunks |
| **Phase 1 optional (LLM judge enabled)** | `LLMContextPrecisionWithReference`, `LLMContextRecall` | Semantic level (LLM judge against gold answer) | Whether retrieved context supports the reference answer when verbatim evidence spans are absent or paraphrased |
| **Phase 2 (generation attached)** | `Faithfulness`, `AnswerAccuracy`, `ResponseRelevancy` | End-to-end answer level | Groundedness against retrieved context, factual correctness, and answer relevance |

Reports present document-level and evidence-level metrics side by side in a `mode × top_k` table without collapsing them into a single composite score. Every report includes a run manifest header (dataset version, license, seed, chunking settings, expansion flags, pinned embedding model revision, and Ragas version) plus ingestion-failure summaries and lowest-scoring queries for debugging.

## Impact on existing contributors and Phase 1 cleanup

- **Zero disruption during Phase 1A.** The new suite is developed in `evaluation/knowledge_base_rag/`, leaving `evaluation/knowledge_base/`, its six dependent parser unit tests, and the CI `knowledge-base-evaluation` job completely untouched while baselines stabilize.
- **Single suite by the end of Phase 1 (Phase 1B).** Once the new suite stabilizes, the final cleanup PR of Phase 1 migrates the required parser regression fixtures and `score_parse` into `tests/knowledge_base/` and retires the legacy `evaluation/knowledge_base/` script and `dry-run` CI job. Parser contracts remain protected via `uv run pytest tests/knowledge_base`, and the repository maintains only one knowledge-base RAG evaluation suite.

# Reference-level explanation

## 1. Two-step Phase 1 delivery and legacy `evaluation/knowledge_base/` retirement

Six unit test files under `tests/knowledge_base/` (`test_docx.py`, `test_docx_renderer.py`, `test_evaluation.py`, `test_pptx.py`, `test_text_csv_parsers.py`, `test_xlsx.py`) currently import fixtures or `score_parse` from `evaluation/knowledge_base/`, and `.github/workflows/master.yml` invokes `dry-run` in `knowledge-base-evaluation`. Phase 1 executes in two ordered PR milestones so initial bring-up stays isolated while Phase 1 finishes with a single suite:

### Phase 1A: New suite bring-up and baseline stabilization

- Leave all files under `evaluation/knowledge_base/`, the six dependent unit test imports, and the `knowledge-base-evaluation` job in `.github/workflows/master.yml` **untouched**.
- Land the complete Ragas suite under `evaluation/knowledge_base_rag/`, pass offline unit tests, and establish repeatable live-server baselines on MultiHop-RAG and CRUD-RAG. Add `evaluation/knowledge_base_rag/**` to `.github/ci-paths.toml` and `.github/CODEOWNERS`.

### Phase 1B: Final Phase 1 cleanup PR (retiring the legacy script)

Once Phase 1A stabilizes on repeatable baselines, conclude Phase 1 with a dedicated cleanup PR:

| Existing file / workflow | Phase 1B action | Rationale |
| --- | --- | --- |
| `evaluation/knowledge_base/fixtures.py` | Move to `tests/knowledge_base/parser_fixtures.py` | Preserves deterministic synthetic fixtures and expected annotations for parser unit tests |
| `evaluation/knowledge_base/raster_assets.json` | Move to `tests/knowledge_base/fixtures/raster_assets.json` | Supports OCR and raster image fixture generation |
| `score_parse`, `text_similarity`, `matches_locator` in `evaluation/knowledge_base/__main__.py` | Move to `tests/knowledge_base/parser_scoring.py` | Keeps block-level contract assertions in `test_docx.py`, `test_xlsx.py`, `test_text_csv_parsers.py`, and `test_evaluation.py` working |
| `score_retrieval`, `dry-run` CLI, `manifest.json`, `dependencies.json` in `evaluation/knowledge_base/` | Remove | Offline file-level cosine scoring and provisional thresholds are superseded by the stabilized Ragas suite; dependency pins live in root `uv.lock` |
| `evaluation/knowledge_base/legacy.py`, `legacy-baseline.json` | Confirm disposition before cleanup (see Unresolved questions) | Used only for legacy parser output hash comparison |
| `knowledge-base-evaluation` job in `.github/workflows/master.yml` | Remove (keep `knowledge-base` unit and E2E job) | Previously executed only legacy `dry-run` |

## 2. Package layout, configuration defaults, and LLM provider contract

Following `evaluation/README.md`, the new suite is packaged as a standalone `powercontext-eval` subpackage under `evaluation/knowledge_base_rag/`:

```text
evaluation/knowledge_base_rag/
├── README.md
├── configs/
│   ├── multihop_rag.yaml
│   ├── multihop_rag_smoke.yaml
│   ├── crud_rag.yaml
│   └── crud_rag_smoke.yaml
├── src/powercontext_eval_knowledge_base_rag/
│   ├── __init__.py
│   ├── cli.py                # kb-rag-eval: prepare / run / score
│   ├── config.py             # Pydantic config contract and defaults
│   ├── models.py             # CorpusDocument / EvalQuestion / RetrievalTrace / RunManifest
│   ├── adapters/
│   │   ├── base.py           # DatasetAdapter protocol and deterministic sampling helpers
│   │   ├── multihop_rag.py
│   │   └── crud_rag.py
│   ├── client.py             # Production Knowledge Base HTTP client
│   ├── pipeline.py           # prepare / ingest / retrieve orchestration
│   ├── ragas_eval.py         # SingleTurnSample mapping, llm_factory, and Ragas evaluate wrapper
│   └── reporting.py          # JSON + Markdown report rendering
└── tests/
    ├── test_adapters.py
    ├── test_client.py
    ├── test_ragas_eval.py
    └── test_reporting.py
```

### Configuration surface and defaults

| Config section | Required fields | Optional fields & defaults |
| --- | --- | --- |
| `dataset` | `adapter` (`multihop_rag` \| `crud_rag`) | `split` (adapter default), `sample_docs` (full split unless set), `seed` (`42`), `cache_dir` |
| `server` | `base_url` | `api_prefix` (`/v1/plugins/knowledge-base/api`), `api_key_env` (optional, no auth header by default), `timeout_seconds` (`120`) |
| `knowledge_base` | none | `chunking` (uses KB server defaults unless explicitly set, in which case `PATCH /settings` is called) |
| `retrieval` | none | `modes` (`[fts, vector, hybrid]`), `top_k` (`[3, 5, 10]`), `expand_document` (`true`), `expand_section` (`false`), `expand_links` (`0`), `context_max_chars` (`null`, unbounded) |
| `ragas` | none | `metrics` (auto-enables `IDBased*` + `NonLLM*` based on available annotations), `llm_metrics_enabled` (`false`), `evaluator_llm` (below) |

### Optional LLM judge provider and credential handling

When `ragas.llm_metrics_enabled: true` (or when Phase 2 generation metrics are enabled), model selection, provider setup, and credentials follow Ragas and existing `evaluation/` conventions (such as `evaluation/memory/longmemeval_v2/`):

- **Use Ragas `llm_factory` with standard provider SDK clients.** `evaluator_llm` accepts `provider` (default `openai-compatible`), `model`, optional `base_url` (falling back to standard env vars such as `OPENAI_BASE_URL`), `temperature` (default `0`), and `timeout_seconds`. The harness constructs the standard provider SDK client and passes it to `ragas.llms.llm_factory(model, client=...)` instead of building custom HTTP LLM wrappers.
- **Credentials live strictly in environment variables.** API keys are resolved from standard provider environment variables (such as `OPENAI_API_KEY`) or an optional `api_key_env` variable name. Config validation rejects inline plaintext `api_key` values in YAML, and secret values are never written to `retrieval_trace.jsonl`, `report.json`, or logs.

### Dependency isolation

Updates to `evaluation/pyproject.toml`:

- `[project.scripts]`: `kb-rag-eval = "powercontext_eval_knowledge_base_rag.cli:main"`
- `[project.optional-dependencies]`: `knowledge-base-rag = ["ragas>=...", "rapidfuzz>=...", "httpx>=0.28,<1", "pyyaml>=6,<7"]` (exact compatible bounds pinned in `evaluation/uv.lock` during implementation)
- Register the subpackage in `[tool.hatch.build.targets.wheel]`, `[tool.ty.src]`, and `[tool.pytest.ini_options]`. Tests that require `ragas` skip cleanly when the optional extra is not installed, and tests hitting external datasets, live servers, or external LLM judges are marked `@pytest.mark.live`.

The root `pyproject.toml` and runtime `powercontext` package **add zero `ragas` dependencies**.

## 3. Unified dataset adapter contract

All datasets normalize into typed Pydantic models through a shared `DatasetAdapter` protocol:

```python
class CorpusDocument(BaseModel):
    doc_id: str                 # Stable logical document ID (e.g. MultiHop-RAG canonical URL hash or CRUD-RAG file ID)
    relative_path: str          # Normalized relative path (e.g. "news/doc_0001.md") accepted by plugin upload validation
    content_bytes: bytes        # Original or minimally adapted document bytes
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

### Dataset adaptation, annotation reuse, and format fidelity

`plugins/knowledge-base/pc_knowledge_base/content.py` currently registers `.md`/`.markdown`, `.html`/`.htm`, and `.jpg`/`.jpeg`/`.png`/`.webp` in `PARSERS`. Dataset adaptation follows three fidelity rules so preprocessing does not distort evaluation results:

1. **Minimize preprocessing and preserve original annotations.** Select datasets whose corpus maps cleanly to registered parsers without rewriting query text or gold evidence; reuse upstream document IDs and evidence passages verbatim.
2. **Document any format-conversion impact.** Where a lightweight wrapper is needed to satisfy the current upload allowlist, preserve original paragraph and sentence boundaries and document any effect on chunking.
3. **Require original unmodified files for Phase 2 PDF / Office evaluation.** Phase 2 benchmarks (`FinanceBench`, `InduOCRBench`, and DOCX/XLSX/PPTX suites) **must upload the original unmodified files** directly through `/uploads` to exercise the real parser, table extraction, and OCR pipeline—never pre-converting PDF or Office files to Markdown outside PowerContext.

| Dataset | Upstream format & annotation fields | Ingested file format | Adaptation & fidelity notes |
| --- | --- | --- | --- |
| **MultiHop-RAG** (Phase 1 EN) | `corpus.json` (`title`, `body`, `url`, `source`, `published_at`) + `MultiHopRAG.json` (`query`, `answer`, `question_type`, `evidence_list[].url` & `fact`) | `.md` | Render `title` as an H1 heading and keep `body` verbatim without altering paragraph splits; map `url` to `doc_id` and reuse `evidence_list[].fact` directly as `reference_contexts` |
| **CRUD-RAG** (Phase 1 ZH) | `80000_docs` plain-text `.txt` Chinese news articles + QA splits (single- and multi-doc QA) | `.md` (switch back to `.txt` once `TXT_ADAPTER` is registered) | Keep article bytes verbatim with a `.md` extension without inserting synthetic headings; reuse original doc IDs and reference passages/answers directly |
| **FinanceBench / InduOCRBench / Office** (Phase 2) | Original `.pdf` / `.docx` / `.xlsx` / `.pptx` | **Original unmodified files** | Requires registering the corresponding format parsers in `PARSERS`; no external format pre-conversion |

### Deterministic sampling and unanswerable questions

- **Document-grouped sampling.** Large corpora (such as CRUD-RAG's 80k+ articles) and smoke configs support `sample_docs` with a fixed `seed`. Sampling guarantees that **every `reference_doc_id`** of every selected query—plus a deterministic pool of distractor documents—is ingested, preventing missing-gold artifacts.
- **Unanswerable question isolation.** Questions with `has_answer == False` (such as MultiHop-RAG `null_query`) have empty `reference_doc_ids` and `reference_contexts`. During retrieval scoring, they are isolated into an `unanswerable_slice` summary (reporting hit counts and score distribution) rather than polluting positive Precision / Recall averages.

## 4. Production HTTP execution and context assembly mapping

The client interacts exclusively with the public Knowledge Base HTTP routes under `/v1/plugins/knowledge-base/api` (with optional auth headers loaded from environment variables), without importing plugin internals or touching plugin storage directly.

### HTTP execution contract

| Stage | HTTP route | Contract |
| --- | --- | --- |
| 1. Space setup | `GET /me/default-space` or `POST /spaces` | Resolve or create an isolated evaluation space |
| 2. KB creation | `POST /knowledge-bases` | Create an isolated `scope_id` per run (or reuse by config fingerprint) bound to `space_scope_id` |
| 3. Chunking settings | `PATCH /scopes/{scope_id}/settings` | Called only when `chunking` is overridden in config; otherwise read active server defaults via `GET /settings` and record `version` in the manifest |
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
2. **Evidence-text retrieval (auto-enabled when annotated):** Enabled when the dataset provides `reference_contexts` (such as MultiHop-RAG `evidence_list[].fact` or CRUD-RAG reference passages), running `NonLLMContextPrecisionWithReference` and `NonLLMContextRecall` via `rapidfuzz` with the configured similarity threshold recorded in the manifest. Splits lacking reference passages skip this group and report `evidence_coverage = 0%`.
3. **LLM-judged semantic retrieval (explicit opt-in):** Enabled only when `llm_metrics_enabled: true`, provider credentials are available via environment variables, and `reference` is present, running `LLMContextPrecisionWithReference` and `LLMContextRecall` via Ragas `llm_factory`. Temperature defaults to `0`, provider/model identity and Ragas version are logged in the manifest, and `--repeats 2` is supported to observe judge variance.
4. **Transparent ingestion-failure accounting:** Queries whose gold document failed ingestion remain in the primary aggregate as zero-recall misses (reflecting true end-to-end failure) while reports also break out `ingest_failed_queries` and a retrieval-only score over successfully ingested gold documents.

## 6. Report formats, reproducibility manifest, licensing, and validation plan

Every `kb-rag-eval score` run produces both a machine-readable `report.json` and a human-readable `report.md`:

- **Machine-readable report (`report.json`):** Contains top-level `schema` (`powercontext.kb-rag-eval-report/v1`), `manifest` (full run manifest with zero secret values), `ingest_summary` (total documents, succeeded count, `ingest_failures` list, and affected `query_id`s), `metrics_by_config` (per-`(mode, top_k)` Ragas metric means, sample counts, and `evidence_coverage`), `unanswerable_slice` (hit count and score distribution on unanswerable queries), and `per_query` (per-query scores, latency, and `gold_docs_ingested` flag).
- **Human-readable report (`report.md`):** Displays the run manifest and dataset license notice at the top, presents document-level and evidence-level Ragas metrics side by side in a `mode × top_k` table (no composite score), and appends ingestion failure summaries and lowest-scoring examples for debugging.

`manifest` records the full reproducibility context:

- **System identity:** git commit, database backend (SQLite / SeekDB / OceanBase), Knowledge Base plugin version, pinned embedding model and revision (`BAAI/bge-small-zh-v1.5`, `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`).
- **Experiment config:** effective `chunking` settings, `retrieval` sweep (`modes`, `top_k`, `expand_*`, `context_max_chars`), recorded `published_revision`s.
- **Dataset and evaluator identity:** dataset name, upstream version/commit, SHA-256 checksums, license tag, sampling seed and counts, Ragas version, `rapidfuzz` threshold, and optional LLM judge provider/model/temperature (never secret values).

**License governance:**

- `ODC-BY` (MultiHop-RAG) and `Apache-2.0` (CRUD-RAG) may be used for internal baselines and public reports with attribution.
- Datasets carrying non-commercial or no-derivatives terms (such as Phase 2 FinanceBench paper restrictions and InduOCRBench) are restricted to internal evaluation; verify upstream license terms before any external publication.

**Validation plan and CI boundaries (distinguishing fixtures/mocks from live runs):**

| Validation tier | Execution & dependencies | What it verifies | In PR CI? |
| --- | --- | --- | --- |
| **Offline unit tests & local fixtures** | `uv run --directory evaluation pytest -m "not live"`; static miniature dataset fixtures and a local mock HTTP server | Dataset adapter conversion, deterministic document-grouped sampling, minimal YAML defaults and secret rejection, HTTP request/retry/error handling, `retrieval_trace.jsonl` → `SingleTurnSample` mapping, metric activation/degradation, and report rendering | Yes (no network, live models, or paid APIs) |
| **Live local server smoke** | Real PowerContext Server + Knowledge Base plugin (SQLite/SeekDB/OceanBase) on small fixed-seed configs (`multihop_rag_smoke.yaml`, `crud_rag_smoke.yaml`) | Real `/uploads`, async import polling, `/retrieve` response mapping, and end-to-end Ragas scoring | No (`@pytest.mark.live` / manual or scheduled acceptance) |
| **Public dataset baseline runs** | Real PowerContext Server + full or fixed-seed sampled MultiHop-RAG / CRUD-RAG, optionally with an LLM judge | Produces reproducible retrieval baselines to guide Knowledge Base optimization | No (manual or dedicated baseline runs, avoiding external network flakiness and compute/model cost in PR CI) |

# Drawbacks

1. **Ragas dependency footprint and API churn.** Ragas pulls in third-party dependencies (`rapidfuzz`, `datasets`, `langchain-core`, etc.) and has changed metric class APIs across minor releases. Isolating it in the optional `knowledge-base-rag` extra of `evaluation/pyproject.toml` with pinned bounds protects the core package and other evaluation suites.
2. **Short-lived directory coexistence during Phase 1A.** Between Phase 1A bring-up and Phase 1B cleanup, both `evaluation/knowledge_base/` and `evaluation/knowledge_base_rag/` exist in the repository; clear README boundaries and completing cleanup as Phase 1B keep this transition window short.
3. **Sensitivity of non-LLM string metrics to chunk boundaries.** `NonLLMContextPrecisionWithReference` and `NonLLMContextRecall` rely on `rapidfuzz` string distance; when an evidence span straddles two chunks or lightweight text wrapping alters whitespace, scores can under-report true recall. Pairing them with `IDBased*` document metrics and optional `LLMContextRecall` mitigates blind spots.
4. **Phase 1 omits PDF/OCR and generative QA.** Because PDF parsing is not yet registered and the plugin has no built-in generator, Phase 1 baselines do not measure scanned PDFs, complex tables, or answer hallucination; those are deferred to Phase 2 using original files.
5. **Single pinned embedding model impacts English recall.** Because `plugins/knowledge-base/` currently pins `BAAI/bge-small-zh-v1.5` (a Chinese-oriented embedding model), English vector recall on MultiHop-RAG will reflect that product limitation. This is a genuine signal worth surfacing (and highlights the contribution of FTS in hybrid mode), but English and Chinese scores must be interpreted with this constraint noted explicitly.

# Rationale and alternatives

| Decision | Chosen approach | Alternatives considered | Why alternatives were rejected |
| --- | --- | --- | --- |
| **Evaluation framework** | Thin adapter layer on Ragas reusing built-in metrics and `llm_factory` | Build a bespoke L1–L4 scoring engine, custom evidence aligner, and custom LLM client | Mature RAG evaluation tooling already exists; building and maintaining a private scoring framework duplicates effort and slows Phase 1 delivery. Targeted diagnostics can be added later only if Ragas proves insufficient |
| **Legacy `evaluation/knowledge_base/`** | Execute Phase 1 in two steps: parallel bring-up in Phase 1A, followed by a dedicated Phase 1B cleanup PR moving parser fixtures to `tests/knowledge_base/` and retiring the old script | (1) Delete `evaluation/knowledge_base/` and refactor 6 unit tests + CI in the initial PR; (2) Defer retirement indefinitely beyond Phase 1 | Option (1) couples new benchmark bring-up with legacy test/CI churn; option (2) leaves two evaluation suites to maintain long-term. Two ordered Phase 1 PRs keep risk low while finishing Phase 1 with a single suite |
| **Phase 1 dataset selection** | **MultiHop-RAG** (EN) + **CRUD-RAG** (ZH), reusing small fixed-seed subsets for smoke tests | (1) Use **Qasper** directly for corpus-wide retrieval; (2) Maintain a third **watsonxDocsQA** adapter for smoke tests | Qasper is natively a single-paper QA dataset with paper-relative questions (e.g., *"What datasets are used?"*) that produce misleading corpus-wide results; `watsonxDocsQA` has only 30 test queries (2/3 synthetic), and reusing subsets of the two primary datasets avoids maintaining an extra adapter |
| **Phase 2 PDF / Office inputs** | Upload original unmodified `.pdf` / `.docx` / `.xlsx` / `.pptx` files | Pre-convert PDFs to Markdown inside the evaluation adapter | Pre-conversion bypasses the Knowledge Base parser and OCR pipeline and hides real ingestion failures |
| **Phase 1 pipeline scope** | Run the full production HTTP pipeline and score retrieval/assembly with Ragas at `/retrieve`, deferring generation | Wire end-to-end LLM answer generation in Phase 1, or compute offline cosine similarity | The Knowledge Base plugin does not yet ship generative QA, while offline cosine misses uploads, chunking, jieba/FTS, RRF fusion, and `expand_*` context expansion |

**Impact of not doing this:** Improvements to Knowledge Base chunking, tokenization, RRF fusion, link/section expansion, future multilingual embeddings, or rerankers would continue without reproducible public-dataset evidence, relying only on small synthetic unit tests.

# Prior art

- **[Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320):** Surveyed public enterprise-document, multi-hop, Chinese, and OCR RAG datasets along with industry adoption metrics, establishing the direction of reusing Ragas for a lean Phase 1 retrieval baseline on representative public datasets.
- **PowerContext internals:** [RFC 2570](2570-knowledge-base.md) defines the Knowledge Base plugin architecture and APIs; `evaluation/memory/longmemeval_v2/`, `evaluation/coding/swebench_pro/`, and `evaluation/artifact_evolution/` establish the `powercontext-eval` subpackage layout, environment-variable credential handling, optional-dependency isolation, and offline-rescorable trace pattern.
- **[Ragas](https://docs.ragas.io/)** ([arXiv:2309.15217](https://arxiv.org/abs/2309.15217)): Widely adopted RAG evaluation library providing deterministic retrieval metrics (`IDBasedContextPrecision`, `IDBasedContextRecall`, `NonLLMContextPrecisionWithReference`, `NonLLMContextRecall`), LLM-based metrics (`LLMContextPrecisionWithReference`, `LLMContextRecall`, `Faithfulness`, `AnswerAccuracy`, `ResponseRelevancy`), and standard `llm_factory` model wiring.
- **[OpenViking `benchmark/RAG`](https://github.com/volcengine/OpenViking/tree/main/benchmark/RAG):** Reference pattern for lightweight dataset adapters, YAML-driven run configs, and document-grouped sampling.
- **[KnowEval](https://github.com/knowflow-ai/KnowEval)**, [ALCE](https://arxiv.org/abs/2305.14627), and **[InduOCRBench](https://arxiv.org/abs/2605.00911):** Reference methodologies for Phase 2 extensions covering abstention calibration, sentence-level citation verification, and linking OCR fidelity to RAG recall degradation.

# Unresolved questions

Three implementation details should be confirmed during review or task breakdown in [Issue #3423](https://github.com/oceanbase/powercontext/issues/3423):

1. **CRUD-RAG Phase 1 metric set and sampling sizes.** Confirm which CRUD-RAG QA subset(s) (single- and multi-doc QA), `reference_context_ids` / `reference_contexts` extraction rules, default smoke/baseline sample sizes (for example 20–30 docs for smoke and 200 docs for routine baselines with a fixed seed), and whether non-LLM metrics are the default without requiring an LLM judge.
2. **Default context assembly sweep.** Confirm whether the default Phase 1 run compares `expand_document=false` vs `true` (and `expand_section` / `expand_links`) out of the box or runs one default setting while leaving ablation sweeps to override configs.
3. **Legacy parser hash baseline disposition.** When executing Phase 1B cleanup of `evaluation/knowledge_base/`, confirm whether `legacy.py` and `legacy-baseline.json` still provide regression value worth moving into `tests/knowledge_base/` or can be removed with the old CLI.

**Intentionally out of scope for Phase 1 (tracked separately):**

- Registering existing TXT / CSV / DOCX / PPTX / XLSX parser modules in `content.py` and implementing a PDF parser (product capability work, independent of Phase 1 evaluation).
- Adding generative QA capabilities inside the Knowledge Base plugin.
- Cross-product multi-system benchmark orchestration and public leaderboard publication.

# Future possibilities

- **Phase 2 original-file PDF, Office, and OCR benchmarks.** Once PDF and additional office parsers are registered, ingest original unmodified files for **FinanceBench** (enterprise annual reports and tables) and **InduOCRBench** (11 industrial OCR challenge categories) to measure parser/OCR-to-RAG recall degradation, plus optional **LegalBench-RAG** and **DuReader-vis**.
- **Intra-document long-paper chunk retrieval.** If dedicated single-document chunk retrieval evaluation is needed later, **Qasper** can be introduced under its original task assumptions by scoping retrieval strictly to a single paper via `path_prefix`, separate from corpus-wide retrieval benchmarks.
- **Phase 2 generative QA and citation evaluation.** Once answer generation is attached, enable Ragas `Faithfulness`, `AnswerAccuracy`, and `ResponseRelevancy` on the same `SingleTurnSample` pipeline and add abstention tracking on MultiHop-RAG `null_query` items.
- **Multilingual embeddings and reranking experiments.** When the Knowledge Base plugin lifts the single-model `BAAI/bge-small-zh-v1.5` constraint or adds reranking, reuse the exact same datasets and traces to measure cross-lingual and reranking gains.
- **Cross-product comparisons.** Reuse the dataset adapters, fixed splits, context budgets, and Ragas scoring stage with thin HTTP adapters for peer knowledge-base systems to produce fair side-by-side comparisons.
