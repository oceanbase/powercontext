---
title: "RFC 3449: Two-Stage Knowledge Base RAG Evaluation on Public Datasets"
description: "Establish a reproducible two-stage public-dataset RAG benchmark driven through the production Knowledge Base HTTP API: Phase 1 (non-LLM retrieval evaluation) scores retrieval and ranking with standard IR metrics (ir-measures) and evidence-span diagnostics at zero LLM cost, Phase 2 (with-LLM generation evaluation) runs a fixed external generator and Ragas judge over the same traces for end-to-end answer accuracy, abstention, and faithfulness, and Phase 1 concludes by retiring the legacy offline script and migrating parser regressions into tests."
---

- Proposal Name: `knowledge_base_rag_evaluation`
- Start Date: 2026-12-22
- RFC PR: [oceanbase/powercontext#3449](https://github.com/oceanbase/powercontext/pull/3449)
- Tracking Issue: [oceanbase/powercontext#3423](https://github.com/oceanbase/powercontext/issues/3423)

# Summary

Building on the public dataset survey and review consensus around [Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320), this RFC proposes a reproducible, low-maintenance RAG evaluation suite for the PowerContext Knowledge Base plugin ([RFC 2570](2570-knowledge-base.md)):

1. **Deliver Phase 1 in two sequential steps and finish with a single evaluation suite.** In **Phase 1A**, implement the new suite in `evaluation/knowledge_base_rag/` alongside the existing `evaluation/knowledge_base/` without modifying legacy files, parser unit tests, or CI until baselines stabilize. As the **final step of Phase 1 (Phase 1B)**, open a dedicated cleanup PR to move the required parser regression fixtures and assertions into `tests/knowledge_base/` and remove the legacy offline cosine CLI and `dry-run` CI job, leaving one knowledge-base evaluation suite to maintain.
2. **Structure evaluation into two clear stages: Phase 1 (non-LLM retrieval evaluation) and Phase 2 (with-LLM generation evaluation).**
   - **Phase 1 (non-LLM retrieval evaluation):** Document localization (ID sets and ranking) is computed with the information-retrieval community's standard library **`ir-measures`** (`Recall@K`, `Precision@K`, `MRR@K`, `MAP@K`, `Hit@K`, optional `NDCG@K`) at zero LLM cost and fully deterministic results; the evidence-span diagnostic (local substring matching over delivered contexts) is an internal development observation only and never decides cross-product comparisons. Phase 1 introduces no LLM (generator or judge), no model credentials, and no Ragas dependency. PowerContext-owned code stays limited to dataset adapters, a production HTTP driver, trace conversion, and reproducible run manifests, and never re-implements third-party metric definitions.
   - **Phase 2 (with-LLM generation evaluation):** Reuses the `retrieval_trace.jsonl` files saved in Phase 1, invokes a **fixed external generator LLM** in the harness over the contexts delivered by `/retrieve` to produce full answers (no dependency on built-in generative QA inside the Knowledge Base plugin), and scores them with an external judge LLM via Ragas 0.4.x `ragas.metrics.collections` on **`AnswerAccuracy`** (including unanswerable abstention accuracy) and **`Faithfulness`**. Context semantic diagnostics (`ContextRelevance`, `ContextPrecisionWithReference`, `ContextRecall`) remain optional Phase 2 supplements enabled according to dataset annotation characteristics.
3. **Exercise ingestion, parsing, chunking, retrieval, and context assembly end to end in Phase 1 with zero production code changes.** All Phase 1 runs execute through the production HTTP API (`/v1/plugins/knowledge-base/api`) without inventing separate scoring systems for parsing or chunking (recording only ingestion failure counts). Quantitative scoring focuses on the retrieval and context assembly output returned by `/retrieve` across `fts`, `vector`, and `hybrid` modes and context expansion options. Document-level IR metrics are insensitive to chunking and expansion parameters, so those changes are observed in Phase 1 through the internal evidence-span diagnostic and quantified in Phase 2 through generation metrics and optional `ContextRelevance`.
4. **Use a bilingual Phase 1 baseline (MultiHop-RAG + DuReader-retrieval) covering English multi-document retrieval and Chinese retriever evaluation, reported strictly per dataset, then extend to Chinese generation and original PDF/Office files.**
   - **English multi-document primary baseline (MultiHop-RAG, ODC-BY):** 609 news articles / 2,556 queries; empirical verification confirms 100% alignment on document `url`s and verbatim `fact` evidence sentences alongside multi-hop `answer` labels and 301 `null_query` unanswerable items, allowing the same dataset to span both Phase 1 (non-LLM retrieval) and Phase 2 (with-LLM generation).
   - **Chinese retrieval baseline (DuReader-retrieval / MTEB `DuRetrieval`):** Provides standard Chinese `corpus`, `queries`, and `relevance` tables to exercise jieba Chinese tokenization, Chinese full-text search, `BAAI/bge-small-zh-v1.5` vector recall, and RRF fusion in Phase 1. Because the full dev corpus contains 100,001 short passages, Phase 1 defaults to fixed-seed query sampling with a pinned background negative pool (excluded from Phase 2 generation), and both datasets are reported separately with **no merged cross-language composite score**.
   - **Later extensions:** Empirical verification shows that **CRUD-RAG** lacks a stable `corpus-to-qrels` document mapping and is therefore positioned as a later **Chinese generation (with-LLM)** candidate rather than a document-level IR benchmark; **FinanceBench** and **InduOCRBench** follow once PDF/Office parsers are registered, ingesting original unmodified files.

# Motivation

## Current codebase state and gaps

The product implementation of the Knowledge Base plugin (`plugins/knowledge-base/`) is largely in place:

- **Parser and locator contracts.** `parser_contract.py` defines versioned `ParsedDocument`, `ParsedBlock`, `Coverage`, and 9 locator kinds. `content.py` currently registers 3 format families in `PARSERS`: Markdown (`.md`, `.markdown`), HTML (`.html`, `.htm`), and standalone images (`.jpg`, `.jpeg`, `.png`, `.webp` via RapidOCR). Five additional modules (`parse_txt.py`, `parse_csv.py`, `docx.py`, `pptx.py`, `xlsx.py`) are implemented but not yet registered in `PARSERS`; PDF parsing is not yet implemented (`pypdfium2==5.15.2` is pinned only in the `knowledge-base-formats` extra).
- **Retrieval and context assembly.** `store.py` and `service.py` implement full-text search (SQLite FTS5 `bm25` or OceanBase `MATCH ... AGAINST` with jieba Chinese tokenization), vector search (pinned `BAAI/bge-small-zh-v1.5`, revision `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`, 512-token limit), and RRF hybrid fusion across SQLite, SeekDB, and OceanBase. `POST /retrieve` supports `mode ∈ {hybrid, fts, vector}`, `limit`, and context expansion controls (`expand_document`, `expand_section`, `expand_links`, `include_outline`).
- **Automated tests.** The plugin is covered by 22 unit test files under `tests/knowledge_base/` and 10 end-to-end test files under `tests/e2e/test_knowledge_base*.py`.

By contrast, the existing `evaluation/knowledge_base/` harness does not measure production retrieval quality:

- **Bypasses production retrieval.** `score_retrieval` embeds parsed blocks directly and computes offline file-level maximum cosine similarity, skipping `POST /uploads`, `POST /retrieve`, structural chunking, jieba tokenization, full-text indexing, RRF fusion, and context expansion.
- **Tiny synthetic corpus at file granularity.** It covers only 11 synthetic files (5 of whose extensions are not yet in `PARSERS`), uses provisional unmeasured thresholds (`recall@3=0.90`, `mrr@3=0.70`), and runs only `dry-run` in CI (`knowledge-base-evaluation`).
- **Cannot guide retrieval improvements.** On real document corpora, contributors cannot measure the recall delta between `fts`, `vector`, and `hybrid`, the effect of chunk size and overlap, or the precision/recall trade-off of context expansion.

## Why evaluation is split into non-LLM retrieval and with-LLM generation

RAG evaluation tooling is already well-established in the ecosystem, but retrieval experiments and generation experiments differ fundamentally in authoritative metric sources, cost structure, and diagnostic goals:

- **Phase 1: non-LLM retrieval evaluation ("did we retrieve the right documents and evidence, and at what rank?"):** A standard information-retrieval problem. `Recall@K`, `Precision@K`, `MRR@K`, `MAP@K`, `Hit@K`, and `NDCG@K` have universally accepted mathematical definitions and are produced by `ir-measures`, the neutral library used across the TREC / BEIR ecosystem, introducing zero custom parameters. Paired with zero-LLM evidence-span diagnostics over delivered contexts, computation costs zero tokens, is fully deterministic, and fits regular PR CI and rapid retrieval tuning. The definitions correspond to the `MRR@10` / `MAP@10` / `Hits@K` reported by the MultiHop-RAG paper (`RR@10` / `AP@10` / `Success@K`), but the paper judges relevance by **evidence-sentence** containment in a single chunk while we judge it by **gold documents**, so granularity and relevance definition differ and absolute values are not directly comparable to the paper's table.
- **Phase 2: with-LLM generation evaluation ("given the contexts delivered by `/retrieve`, can a fixed model answer accurately, abstain when evidence is missing, and stay grounded without hallucinating?"):** Retrieval metrics alone cannot measure end-to-end answer accuracy, multi-document synthesis, unanswerable abstention, or context assembly noise. The harness calls a **fixed external generator LLM** over the delivered contexts (without waiting for built-in generative QA inside the Knowledge Base plugin) and scores outputs using Ragas 0.4.x `ragas.metrics.collections` (wired to standard model clients through `llm_factory`) on **`AnswerAccuracy`** and **`Faithfulness`**, with optional context semantic diagnostics (such as `ContextRelevance`) layered as needed. Because generation and judging introduce token cost, output variance, and credential management, Phase 2 serves as lower-frequency end-to-end acceptance and release comparison rather than the default CI path.

Persisted traces (`retrieval_trace.jsonl`) cleanly decouple the two stages: Phase 2 reads the saved `retrieved_contexts` from Phase 1 without re-ingesting corpora or re-running retrieval, incurring no duplicated cost. If the Knowledge Base plugin later adds a native generative QA endpoint, Phase 2 can switch the response source from the fixed external generator to the plugin output while reusing the exact same scoring pipeline.

One Phase 1 blind spot must be stated explicitly: document-level IR metrics only look at the retrieved document-ID set and its ranking, so **context-assembly** changes such as chunking parameters, `expand_section` / `expand_document`, and `context_max_chars` often leave IR scores completely flat. Phase 1 provides partial observability through the internal evidence-span diagnostic ("does the evidence sentence still appear in the delivered context?"); the net effect of assembly on answer quality and signal-to-noise is formally quantified in Phase 2 via generation metrics and optional `ContextRelevance`.

## Goals and non-goals

**Goals:**

- Drive knowledge-base creation, settings, uploads, ingestion, retrieval, and context assembly solely through the production HTTP API with zero production code changes.
- **Phase 1 (non-LLM retrieval evaluation):** Establish an offline-rescorable, reproducible zero-LLM retrieval baseline on **MultiHop-RAG** (English multi-document) and **DuReader-retrieval** (Chinese retrieval, fixed-seed sampling with a pinned background pool) using `ir-measures` and internal evidence-span diagnostics, comparing `fts`, `vector`, and `hybrid` modes and reporting per dataset.
- Bring up and stabilize the new suite alongside the existing script first, then retire `evaluation/knowledge_base/` and migrate parser regression tests into `tests/knowledge_base/` as the final cleanup PR of Phase 1 so only one evaluation suite remains.
- **Phase 2 (with-LLM generation evaluation):** Run a fixed external generator LLM and Ragas judge over the same `retrieval_trace.jsonl` files to measure end-to-end answer accuracy (including `null_query` abstention) and faithfulness, while keeping clean extension points for optional context semantic diagnostics, Chinese generation datasets (CRUD-RAG), and original-file PDF/Office benchmarks.

**Non-goals:**

- Do not modify `plugins/knowledge-base/` production behavior or add evaluation-only backdoor endpoints.
- Do not introduce any LLM (generator or judge), model credentials, or Ragas dependency in Phase 1; all with-LLM experiments belong to Phase 2.
- Do not merge scores across languages or granularities into a single composite score, and do not push the full 100k-passage DuReader-retrieval corpus into routine regression; Chinese generation corpora (CRUD-RAG) and PDF/Office datasets are later extensions.
- Do not implement private metrics or collapse multiple metrics into a single composite score; cross-product primary metrics come only from recognized third-party standard libraries.
- Do not use LLM-generated synthetic datasets or hand-authored private datasets as the primary benchmark.
- Do not mix cross-session memory or long-context benchmarks (`LoCoMo`, `LongMemEval`, `AA-LCR`, `LongBench v2`) into Knowledge Base RAG evaluation; memory benchmarks remain under `evaluation/memory/`.
- Do not run single-document-scoped QA benchmarks (such as Qasper paper-relative questions without per-document isolation) as corpus-wide retrieval tasks.
- Do not build cross-product comparison tables by copying third-party blog numbers produced under different splits, models, or judges; valid cross-product comparisons require re-running all systems through the same harness, split, context budget, and scoring setup.

# Guide-level explanation

## End-to-end workflow

The new suite lives under `evaluation/` as a standalone `powercontext-eval` subpackage (`evaluation/knowledge_base_rag/`), isolating `ir-measures`, its provider backend, and `rapidfuzz` behind an optional `knowledge-base-rag` extra (Phase 1 ships no `ragas` or LLM clients). Execution is split into `prepare`, `run`, and `score` (Phase 1), plus `generate` / LLM `score` over the same traces (Phase 2), decoupling expensive ingestion and live retrieval from metric scoring and answer generation:

```mermaid
flowchart LR
  D["Public Datasets<br/>MultiHop-RAG (EN)<br/>DuReader-retrieval (ZH)"] --> P["prepare<br/>Download, verify, prepare corpus files"]
  P --> R["run<br/>Production HTTP ingest and /retrieve"]
  R --> T["retrieval_trace.jsonl<br/>Raw hits, delivered contexts, and run manifest"]
  T --> S1["Phase 1: non-LLM Retrieval Evaluation<br/>ir-measures standard IR + evidence-span diagnostics (when annotated)"]
  T --> G2["Phase 2: with-LLM Generation Evaluation<br/>Fixed external LLM generation + Ragas judge<br/>(MultiHop-RAG: AnswerAccuracy / abstention / Faithfulness)"]
  S1 --> O["report.json + report.md<br/>Per-dataset tracks, diagnostics, and details"]
  G2 --> O
```

Using `retrieval_trace.jsonl` as the stage boundary lets contributors iterate on IR metrics or context budgets offline without re-uploading corpora or restarting the server, and lets Phase 2 with-LLM generation experiments run directly over the exact same traces.

## Minimal configuration, defaults, and CLI example

Configuration separates **required fields** from **sensible built-in defaults**. Running a basic evaluation requires only a minimal YAML file; retrieval modes, `top_k`, server chunking defaults, context expansion, and IR metrics all default automatically:

```yaml
# Minimal runnable config (for example configs/multihop_rag_smoke.yaml)
dataset:
  adapter: multihop_rag
  sample_docs: 30
  seed: 42
server:
  base_url: http://127.0.0.1:8123
```

Additional overrides are specified only when running ablations (Phase 1 configs carry no LLM generation or judge fields; Phase 2 generation and judge configuration is described in Reference section 5.3):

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
ir:
  metrics: [recall, mrr, map, hit, ndcg]   # Standard IR document layer, zero LLM cost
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

# 4. Score saved retrieval traces offline with ir-measures, rendering JSON + Markdown reports (zero LLM cost)
uv run --project evaluation kb-rag-eval score \
  --work-dir .artifacts/kb-eval/multihop_rag
```

Smoke tests reuse small, reproducible fixed-seed subsets of the Phase 1 datasets (`configs/multihop_rag_smoke.yaml`, `configs/dureader_retrieval_smoke.yaml`) without maintaining a separate smoke dataset adapter.

## Dataset selection and phasing

Datasets are selected against six criteria:

1. **Alignment with original task assumptions.** Corpus-wide retrieval queries must be **self-contained** so target documents are uniquely identifiable across the full corpus; single-document-only questions (such as paper-relative *"What datasets are used?"*) are not repurposed for corpus-wide retrieval.
2. **Minimal preprocessing and reusable original annotations.** Source corpora should map cleanly to registered parsers without structural rewriting so upstream document IDs and evidence text remain directly reusable.
3. **Complete direct download.** Corpus and ground-truth labels must be directly downloadable without mock external search APIs.
4. **Authoritative public ground truth.** No LLM-generated synthetic datasets as primary benchmarks.
5. **Parser stage fit.** Phase 1 aligns with currently registered parsers; Phase 2 PDF/Office benchmarks ingest original unmodified files.
6. **Clear licensing and strong industry adoption.**

### Phase 1 datasets (bilingual baseline: MultiHop-RAG + DuReader-retrieval)

| Role | Dataset | Language & scale | Ground-truth annotations & empirical characteristics | License | Evaluation role |
| --- | --- | --- | --- | --- | --- |
| **English multi-doc primary baseline** | [MultiHop-RAG](https://github.com/yixuantt/MultiHop-RAG) (COLM 2024) | English; 609 news articles (`corpus.json`) / 2,556 queries (`MultiHopRAG.json`, including 2,255 answerable queries and 301 `null_query` items) | Natively designed for **corpus-wide multi-document retrieval** across 2–4 articles with self-contained queries; empirical verification confirms 609/609 unique `corpus.json` URLs, 6,084/6,084 exact `evidence_list[].url` matches against the corpus, and 6,084/6,084 verbatim `evidence_list[].fact` substrings inside `body` (length median 161 chars, P90 257 chars, max 538 chars); `answer` values are highly concise (among answerable queries, 59.6% are `Yes`/`No`, 79.6% are single words, and 99.5% are ≤ 3 words), and `null_query` is fixed to `"Insufficient information."` | ODC-BY | Phase 1 (non-LLM retrieval) English baseline, with a fixed-seed small subset serving as the smoke test; also directly supports Phase 2 (with-LLM generation) for multi-hop answer accuracy, `null_query` abstention, and faithfulness |
| **Chinese retrieval baseline** | [DuReader-retrieval](https://aclanthology.org/2022.emnlp-main.357/) ([MTEB `DuRetrieval`](https://huggingface.co/datasets/mteb/DuRetrieval), revision `8d9b3d6a6a62b7fd2d4df0821d612366dc52d14e`) | Chinese; `dev` split has 100,001 passages (`corpus`) / 2,000 queries (`queries`) / 9,839 relevance pairs (`default`) | Provides standard `(_id, text, title)` and `(query-id, corpus-id, score)` tables for standard IR `qrels`; empirical samples are 150–400-char web-search short passages (mostly empty `title`), with **no reference answer or evidence-sentence labels** | Card states no explicit open-source license (upstream DuReader typically restricts to academic/non-commercial research); verify before external publication, internal evaluation by default | Phase 1 (non-LLM retrieval) Chinese baseline: exercises jieba tokenization, Chinese FTS, `BAAI/bge-small-zh-v1.5` vector recall, and RRF fusion; because ingesting all 100k passages over per-file HTTP uploads and locked CPU embedding is prohibitively slow, defaults to **fixed-seed query sampling + pinned background negative pool**; excluded from evidence-span diagnostics and Phase 2 generation |

Phase 1 maintains two independent adapters (`multihop_rag`, `dureader_retrieval`), reported on separate tracks with **no merged cross-language score**. Chinese generation corpora (CRUD-RAG) and PDF/Office datasets are Phase 2 and later extension candidates, listed below.

### Phase 2 and later-extension datasets

| Dataset | Domain & scale | License & publication boundary | Role & prerequisites |
| --- | --- | --- | --- |
| [CRUD-RAG](https://github.com/IAAR-Shanghai/CRUD_RAG) | Chinese news end-to-end RAG; 80,000+ articles (`80000_docs`) / single- and multi-doc QA tasks | Apache-2.0 | **Positioned as a later Chinese generation (with-LLM) candidate, not a standard document-level IR benchmark:** verification against the official archive and upstream issues (#34, #33, #30, #21, #7) shows QA reference articles (`news1`–`news3`) have almost zero exact matches in `80000_docs`, 2doc/3doc tasks omit URLs, and a small fraction of items have construction errors, leaving no stable `corpus-to-qrels` mapping; onboarding requires fixing task splits, corpus construction, and error-exclusion rules to leverage its full Chinese reference answers for end-to-end QA and semantic scoring |
| [FinanceBench](https://github.com/patronus-ai/financebench) | English SEC filing PDFs; 150 expert-verified open-source questions (10,231 total) | Paper carries CC BY-NC-ND restrictions; verify license before any external publication | PDF parser merged and registered in `PARSERS`; **must ingest original PDF files directly**; full reference answers fit Phase 2 generation and semantic recall |
| [InduOCRBench](https://huggingface.co/datasets/qihoo360/InduOCRBench) | Industrial OCR + RAG; 570 PDFs / 3,402 pages / 2,071 RAG QA across 11 layout challenge types | Academic and non-commercial research only; internal evaluation only | PDF parser and OCR pipeline ready; **must ingest original PDF files directly** to capture real parser/OCR impact |
| [LegalBench-RAG](https://github.com/zeroentropy-ai/legalbenchrag) / [DuReader-vis](https://github.com/baidu/DuReader) / Office suites | English contract span retrieval / Chinese 158K document image QA / real DOCX, XLSX, PPTX corpora | Public | Register corresponding format parsers first; ingest PDF and Office files unmodified |

### Explicitly excluded from corpus-wide primary benchmarks

- **Qasper** (AI2): Originally a **single-paper QA** dataset containing paper-relative questions (such as *"What datasets are used?"* or *"What is the baseline?"*) that become ambiguous and misleading when evaluated across a multi-paper corpus. If used later for intra-document chunk retrieval, it must be scoped strictly per paper via `path_prefix` rather than run corpus-wide.
- **watsonxDocsQA**: Only 30 test queries (3.33% weight each), 2/3 model-synthesized, and minimal industry adoption; smoke runs reuse a fixed-seed subset of the Phase 1 primary dataset instead of maintaining a separate adapter.
- **CRAG / BrowseComp-Plus**: Rely on mock web/KG search APIs or multi-turn open-web research rather than local document ingestion.
- **AA-LCR / LongBench v2 / LoCoMo / LongMemEval**: Target long-context reasoning or cross-session agent memory (covered under `evaluation/memory/`), not document knowledge-base retrieval.

## Metrics and reading reports

Each stage has its own primary protocol, and scores are never collapsed across layers:

### Phase 1: non-LLM retrieval evaluation (default on, zero LLM cost)

| Layer | Source | Metrics | Purpose and credibility |
| --- | --- | --- | --- |
| **1. Document localization (primary)** | **`ir-measures`** standard library (provider backend `pytrec_eval-terrier`) | `Recall@K`, `Precision@K`, `MRR@K`, `MAP@K`, `Hit@K` (`Success@K`), optional `NDCG@K` | The **only primary protocol** in Phase 1: universally defined mathematics, no custom hyperparameters; the definitions correspond to MultiHop-RAG's `MRR@10` / `MAP@10` / `Hits@K`, but relevance object and granularity differ (see the reading rules below), and cross-product comparisons and release gates cite this layer alone |
| **2. Evidence-span diagnostics (internal)** | Built-in text-matching diagnostics over delivered contexts | `exact` / `fuzzy` / `missing` counts, with `exact` as the headline | **Internal development diagnostics only**: grounded on MultiHop-RAG's 100% verbatim `fact` excerpts to locate whether an evidence sentence was split away, truncated by assembly, or altered by wrapping; never a cross-product referee |

### Phase 2: with-LLM generation evaluation (reusing the same traces, landed in a dedicated PR after Phase 1 stabilizes)

| Layer | Source | Metrics | Role and prerequisites |
| --- | --- | --- | --- |
| **Generation QA (primary)** | Fixed external generator LLM in harness + `ragas.metrics.collections` judge | **`AnswerAccuracy`** (including `null_query` abstention accuracy), **`Faithfulness`**; optional `AnswerRelevancy` (requires embeddings); `NoiseSensitivity` reserved for datasets with full long-form reference answers | **Phase 2 primary protocol:** requires no built-in QA endpoint in the Knowledge Base plugin; reads delivered contexts from `retrieval_trace.jsonl` to generate complete "brief rationale + final conclusion" answers and scores them (see 5.3) |
| **Optional context semantic diagnostics** | `ragas.metrics.collections` judge | `ContextRelevance` (reference-free, recommended for `expand_*` signal-to-noise ablations); `ContextPrecisionWithReference`, `ContextRecall` (enabled per dataset annotation profile, see 5.4) | **Optional Phase 2 supplement:** inspects assembly signal-to-noise and semantic coverage without requiring generated answers |

Phase 1 reports present IR metrics in separate per-dataset `mode × top_k` tables (MultiHop-RAG and DuReader-retrieval listed independently) and **never collapse them across datasets or metrics into a single composite score**; reading rules:

- **The IR layer is the only Phase 1 gate and cross-product protocol.** `Recall@K` / `MRR@K` must not regress; high-frequency iteration and regression run this layer alone (zero cost, deterministic, CI-friendly). Cross-version comparisons on DuReader-retrieval must keep the sampling seed and background negative pool size identical (changing pool size shifts absolute IR scores).
- **The IR layer is insensitive to assembly changes.** Changing only chunking, `expand_section`, `expand_document`, or `context_max_chars` often leaves the document-ID hit set unchanged, so IR scores stay flat. Phase 1 observes such changes through the internal evidence-span diagnostic (does the evidence sentence still appear in the delivered context?), while their net effect on answer quality and signal-to-noise is quantified in Phase 2 via generation metrics and optional `ContextRelevance`; until then "IR scores did not move" must not be read as "the assembly change had no benefit".
- **Stage metrics are read side by side, never as substitutes.** Once Phase 2 lands, retrieval and generation/semantic metrics diagnose failures jointly (low IR + low generation → retrieval engine; high IR + missing evidence or low generation → parsing / chunking / assembly or multi-hop synthesis; high IR + accurate answer but low `ContextRelevance` → excessive assembly noise; high IR + low `Faithfulness` → hallucination or distracting context).
- **Relationship to the MultiHop-RAG paper's protocol.** The official retrieval evaluation judges relevance by whether an evidence sentence appears in full inside a single retrieved chunk's text and scores by chunk rank (`MRR@10` / `MAP@10` / `Hits@4` / `Hits@10`); we judge relevance by gold documents and score by each document's first-hit rank, so the two layers' numbers are not directly comparable. Reports may additionally emit a "paper protocol" column computed strictly by the official rules (see 5.2), used only for comparison with the paper's table.

Every report includes a run manifest header (dataset version, license, seed, chunking settings, expansion flags, pinned embedding model revision, `ir-measures` version and provider backend, diagnostic matching algorithm / threshold / normalization) plus ingestion-failure and empty-result summaries, evidence-span diagnostics (three-class counts), and lowest-scoring queries for debugging; the optional "paper protocol" column may be appended. Phase 2 additionally records the fixed generator model, generation prompt version, judge model, temperature, and Ragas version.

## Impact on existing contributors and Phase 1 cleanup

- **Zero disruption during Phase 1A.** The new suite is developed in `evaluation/knowledge_base_rag/`, leaving `evaluation/knowledge_base/`, its six dependent parser unit tests, and the CI `knowledge-base-evaluation` job completely untouched while baselines stabilize.
- **Single suite by the end of Phase 1 (Phase 1B).** Once the new suite stabilizes, the final cleanup PR of Phase 1 migrates the required parser regression fixtures and `score_parse` into `tests/knowledge_base/` and retires the legacy `evaluation/knowledge_base/` script and `dry-run` CI job. Parser contracts remain protected via `uv run pytest tests/knowledge_base`, and the repository maintains only one knowledge-base RAG evaluation suite.

# Reference-level explanation

## 1. Two-step Phase 1 delivery and legacy `evaluation/knowledge_base/` retirement

Six unit test files under `tests/knowledge_base/` (`test_docx.py`, `test_docx_renderer.py`, `test_evaluation.py`, `test_pptx.py`, `test_text_csv_parsers.py`, `test_xlsx.py`) currently import fixtures or `score_parse` from `evaluation/knowledge_base/`, and `.github/workflows/master.yml` invokes `dry-run` in `knowledge-base-evaluation`. Phase 1 executes in two ordered PR milestones so initial bring-up stays isolated while Phase 1 finishes with a single suite:

### Phase 1A: New suite bring-up and baseline stabilization

- Leave all files under `evaluation/knowledge_base/`, the six dependent unit test imports, and the `knowledge-base-evaluation` job in `.github/workflows/master.yml` **untouched**.
- Land the complete new suite under `evaluation/knowledge_base_rag/` (Phase 1 is IR-only with annotation-gated internal evidence-span diagnostics, no Ragas dependency, and two baseline adapters: MultiHop-RAG and DuReader-retrieval), pass offline unit tests, and establish repeatable live-server baselines. Add `evaluation/knowledge_base_rag/**` to `.github/ci-paths.toml` and `.github/CODEOWNERS`.

### Phase 1B: Final Phase 1 cleanup PR (retiring the legacy script)

Once Phase 1A stabilizes on repeatable baselines, conclude Phase 1 with a dedicated cleanup PR:

| Existing file / workflow | Phase 1B action | Rationale |
| --- | --- | --- |
| `evaluation/knowledge_base/fixtures.py` | Move to `tests/knowledge_base/parser_fixtures.py` | Preserves deterministic synthetic fixtures and expected annotations for parser unit tests |
| `evaluation/knowledge_base/raster_assets.json` | Move to `tests/knowledge_base/fixtures/raster_assets.json` | Supports OCR and raster image fixture generation |
| `score_parse`, `text_similarity`, `matches_locator` in `evaluation/knowledge_base/__main__.py` | Move to `tests/knowledge_base/parser_scoring.py` | Keeps block-level contract assertions in `test_docx.py`, `test_xlsx.py`, `test_text_csv_parsers.py`, and `test_evaluation.py` working |
| `score_retrieval`, `dry-run` CLI, `manifest.json`, `dependencies.json` in `evaluation/knowledge_base/` | Remove | Offline file-level cosine scoring and provisional thresholds are superseded by the new suite; dependency pins live in root `uv.lock` |
| `evaluation/knowledge_base/legacy.py`, `legacy-baseline.json` | Confirm disposition before cleanup (see Unresolved questions) | Used only for legacy parser output hash comparison |
| `knowledge-base-evaluation` job in `.github/workflows/master.yml` | Remove (keep `knowledge-base` unit and E2E job) | Previously executed only legacy `dry-run` |

## 2. Package layout, configuration defaults, and dependency isolation

Following `evaluation/README.md`, the new suite is packaged as a standalone `powercontext-eval` subpackage under `evaluation/knowledge_base_rag/`:

```text
evaluation/knowledge_base_rag/
├── README.md
├── configs/
│   ├── multihop_rag.yaml
│   ├── multihop_rag_smoke.yaml
│   ├── dureader_retrieval.yaml
│   └── dureader_retrieval_smoke.yaml
├── src/powercontext_eval_knowledge_base_rag/
│   ├── __init__.py
│   ├── cli.py                # kb-rag-eval: prepare / run / score
│   ├── config.py             # Pydantic config contract and defaults
│   ├── models.py             # CorpusDocument / EvalQuestion / RetrievalTrace / RunManifest
│   ├── adapters/
│   │   ├── base.py           # DatasetAdapter protocol and deterministic sampling helpers
│   │   ├── multihop_rag.py   # Phase 1 English multi-doc adapter (also carrying Phase 2 generation)
│   │   └── dureader_retrieval.py  # Phase 1 Chinese retrieval adapter (fixed-seed sampling + pinned background pool)
│   ├── client.py             # Production Knowledge Base HTTP client
│   ├── pipeline.py           # prepare / ingest / retrieve orchestration
│   ├── ir_eval.py            # qrels / run construction and ir-measures metric computation (incl. empty-hit and ingest-failure rules)
│   ├── evidence_diagnostics.py  # Zero-LLM-cost evidence-span diagnostics (internal)
│   ├── generator.py          # Added in Phase 2: fixed external generator LLM driver over delivered trace contexts
│   ├── ragas_eval.py         # Added in Phase 2: Ragas 0.4.x collections generation & optional semantic metrics, llm_factory
│   └── reporting.py          # JSON + Markdown report rendering
└── tests/
    ├── test_adapters.py
    ├── test_client.py
    ├── test_ir_eval.py
    ├── test_ragas_eval.py    # Added in Phase 2
    └── test_reporting.py
```

### Configuration surface and defaults

| Config section | Required fields | Optional fields & defaults |
| --- | --- | --- |
| `dataset` | `adapter` (Phase 1: `multihop_rag` / `dureader_retrieval`) | `split` (adapter default), `sample_docs` / `sample_queries`, `background_pool_size` (required or pinned default for DuReader-retrieval), `seed` (`42`), `cache_dir` |
| `server` | `base_url` | `api_prefix` (`/v1/plugins/knowledge-base/api`), `api_key_env` (optional, no auth header by default), `timeout_seconds` (`120`) |
| `knowledge_base` | none | `chunking` (uses KB server defaults unless explicitly set, in which case `PATCH /settings` is called) |
| `retrieval` | none | `modes` (`[fts, vector, hybrid]`), `top_k` (`[3, 5, 10]`), `expand_document` (`true`), `expand_section` (`false`), `expand_links` (`0`), `context_max_chars` (`null`, unbounded) |
| `ir` | none | `metrics` (default `[recall, precision, mrr, map, hit]`, optional `ndcg`), `cutoffs` (defaults to `retrieval.top_k`) |
| `evidence_diagnostics` | none | `enabled` (`true`), `threshold` (`0.85`), `algorithm` (default whitespace-normalized local substring matching); internal observation only, never part of external comparisons |
| `generation` (added in Phase 2) | none | `enabled` (`false`), `generator_llm` (fixed external generator config, temperature `0`), `prompt_template` (instructs "brief rationale + final conclusion" with explicit abstention when evidence is insufficient); Phase 1 does not read this section |
| `ragas` (added in Phase 2) | none | `metrics` (default generation primary layer `AnswerAccuracy`, `Faithfulness`; optional context semantic diagnostics enabled on demand), `llm_metrics_enabled` (`false`), `evaluator_llm` (below); Phase 1 does not read this section |

Phase 1 configs carry **no LLM (generator or judge), provider, or model credential fields**; `server.api_key_env` is only for Knowledge Base HTTP auth and is unrelated to model credentials.

### Phase 2 with-LLM generator and judge provider and credential handling

When Phase 2 enables `generation.enabled: true` or `ragas.llm_metrics_enabled: true`, model selection, provider setup, and credentials for both the external generator and judge follow Ragas and existing `evaluation/` conventions (such as `evaluation/memory/longmemeval_v2/`):

- **Use standard provider SDK clients and Ragas `llm_factory`.** Both `generator_llm` and `evaluator_llm` accept `provider` (default `openai-compatible`), `model`, optional `base_url` (falling back to standard env vars such as `OPENAI_BASE_URL`), `temperature` (default `0`), and `timeout_seconds`. For judging, the harness constructs the standard provider SDK client and passes it to `ragas.llms.llm_factory(model, client=...)` instead of building custom HTTP LLM wrappers.
- **Credentials live strictly in environment variables.** API keys are resolved from standard provider environment variables (such as `OPENAI_API_KEY`) or an optional `api_key_env` variable name. Config validation rejects inline plaintext `api_key` values in YAML, and secret values are never written to `retrieval_trace.jsonl`, `generation_trace.jsonl`, `report.json`, or logs.

### Dependency isolation

Updates to `evaluation/pyproject.toml`:

- `[project.scripts]`: `kb-rag-eval = "powercontext_eval_knowledge_base_rag.cli:main"`
- `[project.optional-dependencies]` (Phase 1): `knowledge-base-rag = ["ir-measures>=0.4,<0.5", "pytrec_eval-terrier", "rapidfuzz>=3,<4", "httpx>=0.28,<1", "pyyaml>=6,<7"]`. `ir-measures` does not compute metrics on its own and requires a provider backend (default `pytrec_eval-terrier`); exact compatible bounds are pinned in `evaluation/uv.lock` during implementation.
- `[project.optional-dependencies]` (Phase 2): a separate extra (such as `knowledge-base-rag-llm = ["ragas>=0.4,<0.5"]`), decoupled from the Phase 1 extra so Phase 1 baselines stay free of LLM dependencies and credential requirements.
- Register the subpackage in `[tool.hatch.build.targets.wheel]`, `[tool.ty.src]`, and `[tool.pytest.ini_options]`. Tests that require `ir-measures` skip cleanly when the optional extra is not installed, and tests hitting external datasets or live servers are marked `@pytest.mark.live`.

The root `pyproject.toml` and runtime `powercontext` package **add zero `ir-measures`, `pytrec_eval-terrier`, or `ragas` dependencies**.

## 3. Unified dataset adapter contract

All datasets normalize into typed Pydantic models through a shared `DatasetAdapter` protocol:

```python
class CorpusDocument(BaseModel):
    doc_id: str                 # Stable logical document ID (e.g. MultiHop-RAG canonical URL hash)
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
| **MultiHop-RAG** (Phase 1 English baseline, also carrying Phase 2) | `corpus.json` (`title`, `body`, `url`, `source`, `published_at`) + `MultiHopRAG.json` (`query`, `answer`, `question_type`, `evidence_list[].url` & `fact`) | `.md` | 91.2% (2,331/2,556) of queries explicitly mention `source` and 18.0% (459/2,556) mention dates, whereas `title + body` contains `source` in only 44.5% of cases and ISO dates in 0% (official `simple_retrieval.py` also injects all three into node metadata). The `.md` wrapper therefore renders `title` as an H1 heading followed by `Source` and `Published` metadata lines while keeping `body` **verbatim without altering paragraph splits**. Empirical verification confirms 609/609 unique `url`s, 6,084/6,084 exact `evidence_list[].url` matches mapped directly to `doc_id`, and 6,084/6,084 verbatim `evidence_list[].fact` substrings reused directly as `reference_contexts`; the adapter still runs a startup consistency assertion |
| **DuReader-retrieval** (Phase 1 Chinese retrieval baseline) | MTEB `DuRetrieval` `dev` split: `corpus` (`_id`, `text`, `title`, 100,001 passages) + `queries` (`_id`, `text`, 2,000 queries) + `default` (`query-id`, `corpus-id`, `score`, 9,839 pairs) | `.md` (optionally switch to `.txt` once `TXT_ADAPTER` is registered) | Keep passage `text` verbatim (render `title` only when non-empty; never insert synthetic headings for empty titles); map `_id` directly to `doc_id` and build standard IR `qrels` from the relevance table (adapter verifies unique `query-id`/`corpus-id` resolution and `score` grading rules). Carries no `reference_contexts` or `reference_answer` and runs the Phase 1 standard IR layer only |
| **CRUD-RAG** (later Chinese generation candidate) | `80000_docs` plain-text `.txt` Chinese news articles + QA splits (`1doc`/`2docs`/`3docs_QA.json`) | `.md` (switch back to `.txt` once `TXT_ADAPTER` is registered) | Keep article bytes verbatim without inserting synthetic headings. Empirical verification confirms near-zero exact matching between `news1`–`news3` and `80000_docs`, missing URLs in 2doc/3doc splits, and a small fraction of construction errors; therefore **never fabricate `reference_doc_ids` or document-level qrels**. Position CRUD-RAG for Phase 2 and later Chinese generation (with-LLM end-to-end QA and semantic scoring) once task splits, corpus construction, and error-exclusion rules are fixed |
| **FinanceBench / InduOCRBench / Office** (Phase 2 and later) | Original `.pdf` / `.docx` / `.xlsx` / `.pptx` | **Original unmodified files** | Requires registering the corresponding format parsers in `PARSERS`; no external format pre-conversion |

### Deterministic sampling and unanswerable questions

- **Deterministic sampling and pinned background negative pools:**
  - **MultiHop-RAG:** All 609 articles can be ingested directly; smoke configs use document-grouped sampling (`sample_docs` + fixed `seed`), guaranteeing that **every `reference_doc_id`** of every selected query—plus a fixed share of distractor articles—is ingested to prevent missing-gold artifacts.
  - **DuReader-retrieval:** The full dev corpus has 100,001 passages; ingesting all of them through per-file HTTP `POST /uploads`, a single-lock 2-thread CPU ONNX embedder (`batch_size=1`), and full-table SQLite cosine scans takes hours and is unsuitable for routine baselines. Phase 1 defaults to **fixed-seed query sampling + a pinned-size random background negative pool** (ingesting all relevant positive passages for the sampled queries together with a fixed number of sampled background negatives), recording `sample_queries`, `background_pool_size`, and `seed` in `manifest`. Cross-version comparisons must use the exact same pool size so absolute IR scores do not drift.
- **Unanswerable question isolation.** Questions with `has_answer == False` (such as MultiHop-RAG `null_query`) have empty `reference_doc_ids` and `reference_contexts`. They are physically excluded from the scoring inputs before aggregation into a separate `unanswerable_slice`; **they never enter any positive metric aggregate**. Otherwise a standard IR library would treat them as unjudged queries, while Phase 2 Ragas LLM metrics would mix them with answerable queries. The unanswerable slice reports hit counts and score distribution in Phase 1 and **abstention accuracy** separately in Phase 2, matching the official MultiHop-RAG retrieval evaluation, which also skips `null_query`. Note the distinction from empty results: questions with `has_answer == True` that return no hits are **not** isolated and score 0 inside the primary metric denominator (see 5.1).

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

### Mapping `/retrieve` hits to IR runs and context lists

The trace converter deterministically transforms each `/retrieve` response into two inputs per query:

- **Document-level `run` (for `ir-measures`):** Walk `hits` in ranked order, map each hit's `document_id` (or `relative_path`) back to its logical dataset `doc_id` using the ingestion map, and deduplicate while preserving first-hit rank, producing `{query_id: {doc_id: rank_score}}`. A document hit by multiple chunks is counted once at its first (best) rank, matching standard IR document-level relevance. In parallel, build `qrels` from `reference_doc_ids` of `has_answer == True` queries with binary relevance (`1`); `null_query` items enter neither `qrels` nor `run`, while answerable queries with no hits stay in `qrels` with no `run` entries and score 0 (see 5.1).
- **Context list (for evidence-span diagnostics and Phase 2 generation / semantic scoring):** Collect each hit's delivered text (chunk body plus any expanded document, section, or linked context returned when `expand_*` flags are enabled), bounded by an optional `context_max_chars` budget. Phase 1 runs the evidence-span diagnostic over this list ("does the evidence sentence still appear in the delivered context?", with the matching object and three-class counts defined in 5.2); the optional "paper protocol" column instead judges whole-sentence containment per hit at chunk granularity; Phase 2 feeds the same list directly into the fixed external generator LLM and Ragas scoring (plus optional context semantic diagnostics), directly measuring the net impact of expansion off vs on and of different `context_max_chars` budgets on end-to-end answer quality and signal-to-noise.
- **Trace persistence:** Each line of `retrieval_trace.jsonl` stores `query_id`, `mode`, `top_k`, `latency_ms`, raw `hits` (`chunk_id`, `document_id`, `score`, `source_locator`), derived `retrieved_context_ids` and `retrieved_contexts`, and a `gold_docs_ingested` flag.

## 5. Metric computation and scoring contract

`kb-rag-eval score` loads `retrieval_trace.jsonl` and `EvalQuestion` records, grouped by `(mode, top_k)`:

### 5.1 Document localization layer: `ir-measures` standard IR metrics (the only Phase 1 primary protocol, zero LLM cost)

Computed with `ir_measures.calc_aggregate` / `calc`, using standard TREC/BEIR definitions (provider backend defaults to `pytrec_eval-terrier`):

```python
import ir_measures
from ir_measures import R, P, RR, AP, Success, nDCG

MEASURES = [R@k, P@k, RR@k, AP@k, Success@k, nDCG@k]  # k comes from retrieval.top_k
result = ir_measures.calc_aggregate(MEASURES, qrels, run)
```

- **Metric set:** `Recall@K` (`R@K`), `Precision@K` (`P@K`), `MRR@K` (`RR@K`), `MAP@K` (`AP@K`), `Hit@K` (`Success@K`), optional `NDCG@K`. `K` follows `retrieval.top_k`, so each `mode × top_k` combination produces one matching `@K` metric set.
- **Why it replaces Ragas's legacy `IDBased*`:** `ir-measures` metrics have standard mathematical definitions with no custom thresholds or custom reranking logic; `RR@K` is rank-sensitive and `AP@K` / `nDCG@K` use ranking-aware definitions (legacy `IDBased*` only did set intersection and ignored ranking). `RR@10` / `AP@10` / `Success@K` correspond to the `MRR@10` / `MAP@10` / `Hits@K` reported by the MultiHop-RAG paper, but the paper judges relevance by evidence-sentence containment in chunk text while we judge it by gold documents, so absolute values are not directly comparable (see the comparison column in 5.2).
- **Distribution and counts:** Besides means, reports retain per-query score distributions and sample counts (`ir_measures.evaluator(...).calc(run).per_query`) for locating low-scoring queries.
- **Unanswerable questions:** `null_query` items enter neither `qrels` nor `run`; they are reported separately in `unanswerable_slice`.
- **Answerable queries with empty results must score 0 and stay in the denominator:** When `has_answer == True` but the query has no hits in `run` (`/retrieve` returned `hits=[]`), the query stays in `qrels`, every IR metric scores `0`, and it remains inside the primary mean denominator; it must not be skipped, recorded as `NaN`, or dropped from `per_query`. Reports additionally break out `empty_result_queries` counts and share for debugging (common causes: empty tokenized/FTS query, vector-search failure, wrong `scope`, incomplete ingestion, filters). Offline unit tests must include an "answerable + empty hits" fixture asserting this behavior, pinning provider handling of missing queries instead of relying on defaults.
- **Transparent ingestion-failure accounting:** When a gold document failed ingestion, the query stays in `qrels` with its gold ID but has no matching hit in `run`, so it naturally scores 0 (reflecting true end-to-end failure). Reports also break out `ingest_failed_queries` and a retrieval-only score over successfully ingested gold documents.

### 5.2 Evidence-span diagnostics (internal, zero LLM cost)

When the dataset provides non-empty `reference_contexts` (in Phase 1, MultiHop-RAG's `evidence_list[].fact`), lightweight text diagnostics answer whether the evidence sentence carrying the answer appears in the **delivered context**:

- **The matching object is the delivered context:** match against the trace's `retrieved_contexts` (already including `expand_document` / `expand_section` / `expand_links` output and the `context_max_chars` budget) rather than individual chunks; **the harness never concatenates or rebuilds text**, and assembly comparisons are done by sweeping production parameters (chunking, `expand_*`, `context_max_chars`).
- **Three-class counting with `exact` as the headline:** after whitespace normalization, each gold evidence sentence against each delivered context is classified as `exact` (the sentence appears in full as a contiguous substring — the headline diagnostic), `fuzzy` (not complete but `rapidfuzz.fuzz.partial_ratio` ≥ threshold, default `0.85` — usually pointing at parsing / text wrapping such as punctuation, Markdown wrapping, or OCR), or `missing` (the document was retrieved but the sentence cannot be found — usually pointing at chunk boundaries, truncation, or expansion settings).
- **Empty contexts score 0 hits:** For an answerable query with empty `retrieved_contexts`, the evidence-span hit rate scores `0` and stays in the denominator; it is never skipped.
- **Explicitly not a cross-product primary protocol:** it depends on an empirically chosen matching algorithm and threshold and only measures literal evidence coverage, not semantic paraphrase; external comparisons and release gates cite only 5.1.
- **It is the only Phase 1 signal for assembly changes:** chunking and `expand_*` / `context_max_chars` changes usually leave IR scores flat, so such experiments are observed through this diagnostic in Phase 1, with formal quantification of end-to-end answer quality and signal-to-noise arriving in Phase 2.
- **Optional "paper protocol" comparison column:** compute one additional column strictly by the official MultiHop-RAG rules — strip spaces and newlines from both the evidence sentence and the retrieved chunk text, require the sentence to appear as a contiguous substring inside a **single** chunk, and score by chunk rank (`MRR@10` / `MAP@10` / `Hits@4` / `Hits@10`) — used only for comparison with the paper's Table 5. Two wording differences must be noted: the paper describes `Hit@K` as the fraction of evidence appearing in top-K while the official script computes the fraction of queries with at least one hit, and the paper describes `MAP@K` as average retrieval precision while the script normalizes by the number of gold sentences and accumulates only at ranks with newly found evidence. In addition, MultiHop-RAG `fact` spans 65–538 characters (median 161, P90 257), so finer chunking easily splits long evidence sentences across adjacent chunks; this column is therefore sensitive to chunk boundaries and is never our headline diagnostic.
- When a subset lacks reference passages, this group is skipped and reported with `evidence_coverage = 0%`.

### 5.3 Phase 2: with-LLM generation evaluation (fixed external generator + Ragas 0.4.x judge)

Phase 2 reuses the `retrieval_trace.jsonl` files persisted in Phase 1 and **does not require the Knowledge Base plugin to ship built-in generative QA first**. The harness calls a fixed external generator LLM over each query's `retrieved_contexts` to produce answers (`generation_trace.jsonl`), then scores them with an external judge LLM via Ragas 0.4.x `ragas.metrics.collections` (async `ascore(...)` interface, never calling legacy `evaluate()`):

- **Generation contract (fixed external generator LLM):**
  - Pin the generator model, `temperature=0`, and a versioned system prompt;
  - Instruct the model to answer **solely from the provided contexts** in a complete "brief rationale + final conclusion" format (never forcing bare single-word `Yes`/`No` outputs, so `Faithfulness` can decompose statements and verify grounding), and to abstain explicitly when the context lacks sufficient evidence;
  - When the Knowledge Base plugin later ships native generative QA, only the response source changes; the scorer and report schema remain unchanged.
- **Primary generation metrics (calibrated to MultiHop-RAG short answers and unanswerable queries):**

| Ragas metric class | Inputs | Role & MultiHop-RAG empirical adaptation notes |
| --- | --- | --- |
| **`AnswerAccuracy`** | `user_input`, `response`, `reference` | **Phase 2 primary metric:** verifies semantic equivalence with an LLM judge, eliminating the false positives of MultiHop-RAG's official whitespace token-intersection script (`qa_evaluate.py`, where `"Sam Altman"` matches `"Sam Bankman-Fried"` on `"sam"`) while accepting valid synonyms (`yes`/`true`/`consistent`). On the 301 `null_query` items (gold `"Insufficient information."`), reports **abstention accuracy** in a dedicated slice rather than mixing it with answerable queries |
| **`Faithfulness`** | `user_input`, `response`, `retrieved_contexts` | **Phase 2 primary metric:** reference-free; checks whether each claim in the generated response is supported by `retrieved_contexts`, directly measuring hallucination (requires complete responses with brief rationale) |
| `AnswerRelevancy` (optional) | `user_input`, `response` (requires embeddings) | Optional supplement when generating complete-sentence answers |
| `NoiseSensitivity` (dataset-dependent) | `user_input`, `response`, `reference`, `retrieved_contexts` | Decomposes the response into claims and checks correctness against `reference`. Because 59.6% of MultiHop-RAG answerable references are `Yes`/`No` (79.6% single-word, 99.5% ≤ 3 words), short gold labels easily misjudge supporting explanation sentences; use cautiously on MultiHop-RAG and reserve primarily for datasets with full long-form reference answers (such as CRUD-RAG and FinanceBench) |

- **Invocation and anti-degradation rules:**
  - Construct the judge LLM via `ragas.llms.llm_factory(model, client=...)` at default temperature `0`, support `--repeats 2` to observe judge variance, and log generator model, prompt version, judge model, and Ragas version in `manifest`;
  - For an answerable query with empty `retrieved_contexts`, skip calling the generator/judge (or apply the deterministic empty-context abstention rule) so no metric emits `NaN` or is silently dropped;
  - Ragas 0.4.x `collections` metrics are incompatible with legacy `evaluate()`; this suite never calls `evaluate()` and never imports legacy classes from `ragas.metrics`.

### 5.4 Optional Phase 2 supplement: context semantic diagnostics (Ragas 0.4.x)

When evaluating context assembly without answer generation—or diagnosing context noise alongside generation metrics—optional context semantic diagnostics may be enabled over the same `retrieval_trace.jsonl`:

| Ragas metric class | Inputs | Description & MultiHop-RAG empirical boundary |
| --- | --- | --- |
| **`ContextRelevance`** (recommended) | `user_input`, `retrieved_contexts` | Dual-judge context signal-to-noise; **reference-free**, unaffected by short answers, and best suited for `expand_document` / `expand_section` / `context_max_chars` ablations and unlabeled slices |
| `ContextPrecisionWithReference` (optional) | `user_input`, `reference`, `retrieved_contexts` | Judges each retrieved context for usefulness and aggregates as average precision (rank-sensitive); on MultiHop-RAG's ~60% `Yes`/`No` multi-hop queries, judge verdicts on single-hop partial clues can vary across models, so pair with `--repeats 2` |
| `ContextRecall` (reference-profile dependent) | `user_input`, `retrieved_contexts`, `reference` | Decomposes `reference` into atomic statements and measures attribution to retrieved contexts. **Empirical constraint:** because 99.5% of MultiHop-RAG `answer` labels are ≤ 3 words, never pass the bare `answer` as `reference` to `ContextRecall` (it cannot decompose into 2–4 hop claims). If enabled on MultiHop-RAG, pass `evidence_list[].fact` as reference statements, or reserve `ContextRecall` for datasets with full long-form reference answers (CRUD-RAG, FinanceBench, InduOCRBench) |

- **Empty contexts never call the judge:** When `retrieved_contexts` is empty, record `0`, keep the query in the denominator, and count it in `empty_result_queries`; no metric may produce `NaN` or be silently dropped.

### 5.5 Metric activation and degradation rules

1. **Document-level IR metrics (Phase 1 default on):** Computed per 5.1 whenever `has_answer == True` and `reference_doc_ids` is non-empty; datasets lacking a stable document mapping (such as CRUD-RAG) never fabricate `reference_doc_ids` and skip this layer.
2. **Evidence-span diagnostics (Phase 1 auto-enabled when annotated, internal):** Computed when the dataset provides non-empty `reference_contexts`, counted as `exact` / `fuzzy` / `missing`; otherwise skipped and reported with `evidence_coverage = 0%`.
3. **Answerable empty results never degrade:** Empty-result queries stay in the primary denominator with score `0` (see 5.1 / 5.2); they must not be skipped or recorded as `NaN`.
4. **Transparent ingestion-failure accounting:** Queries whose gold document failed ingestion remain in the primary aggregate as zero-recall misses (reflecting true end-to-end failure) while reports also break out `ingest_failed_queries` and a retrieval-only score over successfully ingested gold documents.
5. **Phase 2 with-LLM experiments are explicit opt-in:** Generation and optional context semantic layers run only when Phase 2 config enables them and environment-variable credentials are available (see 5.3 / 5.4); no such path exists in Phase 1.

## 6. Report formats, reproducibility manifest, licensing, and validation plan

Every `kb-rag-eval score` run produces both a machine-readable `report.json` and a human-readable `report.md`:

- **Machine-readable report (`report.json`):** Contains top-level `schema` (`powercontext.kb-rag-eval-report/v1`), `manifest` (full run manifest with zero secret values), `ingest_summary` (total documents, succeeded count, `ingest_failures` list, and affected `query_id`s), `metrics_by_config` (per-`(mode, top_k)` IR metric means, sample counts, and per-query distributions), `evidence_diagnostics` (internal diagnostics with `exact` / `fuzzy` / `missing` counts and `evidence_coverage`), optional `paper_protocol` (comparison column computed strictly by the official MultiHop-RAG rules), `empty_result_queries` (answerable empty-result `query_id`s, count, and share), `unanswerable_slice` (hit count and score distribution on unanswerable queries), and `per_query` (per-query scores, latency, and `gold_docs_ingested` flag).
- **Human-readable report (`report.md`):** Displays the run manifest and dataset license notice at the top, presents document-level IR metrics in a `mode × top_k` table (no composite score), and appends ingestion failure summaries, empty-result summaries, evidence diagnostics (three-class counts), and lowest-scoring examples for debugging; the optional "paper protocol" column may be appended.

`manifest` records the full reproducibility context:

- **System identity:** git commit, database backend (SQLite / SeekDB / OceanBase), Knowledge Base plugin version, pinned embedding model and revision (`BAAI/bge-small-zh-v1.5`, `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`).
- **Experiment config:** effective `chunking` settings, `retrieval` sweep (`modes`, `top_k`, `expand_*`, `context_max_chars`), recorded `published_revision`s.
- **Dataset and evaluator identity:** dataset name, upstream version/commit (including MTEB revision), SHA-256 checksums, license tag, sampling seed and counts (for DuReader-retrieval, also `sample_queries` and `background_pool_size`), `ir-measures` version and provider backend identity, metric definitions (`R@K` / `P@K` / `RR@K` / `AP@K` / `Success@K` / optional `nDCG@K`), and the evidence-diagnostic matching algorithm, threshold, whitespace normalization, and three-class counting rules; when the paper-protocol column is enabled, also record its rule source (the official `retrieval_evaluate.py` commit). Phase 2 additionally records the Ragas version, fixed external generator (provider/model/temperature/prompt version), and judge model (provider/model/temperature), never secret values.

**License governance:**

- `ODC-BY` (MultiHop-RAG, Phase 1 English baseline) may be used for internal baselines and public reports with attribution; the later-extension `Apache-2.0` (CRUD-RAG) may be used the same way.
- **DuReader-retrieval** (Phase 1 Chinese retrieval baseline; the MTEB `DuRetrieval` card states no explicit open-source license and upstream DuReader terms typically limit use to academic/non-commercial research) as well as Phase 2 datasets carrying non-commercial or no-derivatives terms (FinanceBench paper restrictions and InduOCRBench) are restricted to **internal evaluation by default**; verify upstream license terms before any external publication.

**Validation plan and CI boundaries (distinguishing fixtures/mocks from live runs):**

| Validation tier | Execution & dependencies | What it verifies | In PR CI? |
| --- | --- | --- | --- |
| **Offline unit tests & local fixtures** | `uv run --directory evaluation pytest -m "not live"`; static miniature dataset fixtures and a local mock HTTP server | Dataset adapter conversion (MultiHop-RAG / DuReader-retrieval), deterministic sampling and background-pool construction, minimal YAML defaults, HTTP request/retry/error handling, `retrieval_trace.jsonl` → IR `run`/`qrels` mapping, zero-scoring rules for answerable empty results and ingestion failures, three-class counting in the evidence-sentence diagnostic, metric activation/degradation, and report rendering | Yes (no network, live models, or paid APIs) |
| **Live local server smoke** | Real PowerContext Server + Knowledge Base plugin (SQLite/SeekDB/OceanBase) on small fixed-seed configs (`multihop_rag_smoke.yaml`, `dureader_retrieval_smoke.yaml`) | Real `/uploads`, async import polling, `/retrieve` response mapping, and end-to-end bilingual IR scoring | No (`@pytest.mark.live` / manual or scheduled acceptance) |
| **Public dataset baseline runs** | Real PowerContext Server + MultiHop-RAG (full) and DuReader-retrieval (fixed-seed sample + pinned background pool) | Produces reproducible bilingual retrieval baselines to guide Knowledge Base optimization | No (manual or dedicated baseline runs, avoiding external network flakiness and compute cost in PR CI) |

# Drawbacks

1. **`ir-measures` dependency footprint and provider backend.** `ir-measures` does not compute metrics on its own and requires a provider backend (such as `pytrec_eval-terrier`), and both continue to evolve. Isolating them in the optional `knowledge-base-rag` extra of `evaluation/pyproject.toml` with pinned bounds protects the core package and other evaluation suites, and this suite relies only on stable, public APIs (`ir_measures.calc_aggregate` and `evaluator(...).calc(run).per_query`). Phase 2 introduces `ragas` through a separate extra, keeping 0.4.x API churn out of Phase 1.
2. **Short-lived directory coexistence during Phase 1A.** Between Phase 1A bring-up and Phase 1B cleanup, both `evaluation/knowledge_base/` and `evaluation/knowledge_base_rag/` exist in the repository; clear README boundaries and completing cleanup as Phase 1B keep this transition window short.
3. **Phase 1 cannot quantify context-assembly gains.** Document-level IR metrics only see the retrieved document-ID set and its ranking, so chunking parameters, `expand_section` / `expand_document`, and `context_max_chars` changes often leave IR scores completely flat. Phase 1 provides only partial observability through the internal evidence-span diagnostic, while formal quantification of end-to-end answer quality and signal-to-noise arrives in Phase 2; until then, "IR scores did not change" must not be read as "the assembly change had no benefit".
4. **Evidence-span diagnostics are sensitive to chunk boundaries and text wrapping.** The internal diagnostic relies on local string matching; when an evidence span straddles two chunks or lightweight text wrapping alters whitespace, scores can under-report. It is an internal development observation only and never used for external comparison; read it alongside document-level standard IR metrics and Phase 2 end-to-end generation outcomes.
5. **Phase 1 omits PDF/OCR and generative QA.** Because PDF parsing is not yet registered and Phase 1 stays zero-LLM, Phase 1 baselines do not measure scanned PDFs, complex tables, or answer hallucination; those are covered in Phase 2 via the fixed external generator + judge and original PDF/Office files.
6. **Asymmetric impact of the single pinned embedding model across English and Chinese baselines.** Because `plugins/knowledge-base/` currently pins `BAAI/bge-small-zh-v1.5` (a Chinese-oriented embedding model), English MultiHop-RAG vector recall is constrained by cross-lingual capacity, whereas Chinese DuReader-retrieval (from the same C-MTEB ecosystem) benefits from strong in-domain vector fit. Both are genuine product signals (highlighting the value of comparing `fts`, `vector`, and `hybrid`), and English vs Chinese scores must be interpreted on separate tracks.
7. **Phase 2 with-LLM experiments add cost, variance, and short-answer constraints.** External generation and Ragas judging introduce token cost and output variance, so they live in Phase 2 behind explicit opt-in. In addition, MultiHop-RAG's concise `answer` labels (59.6% `Yes`/`No`) cannot be fed directly into `ContextRecall` or `NoiseSensitivity`, and must follow the adaptation boundaries in 5.3 / 5.4.
8. **DuReader-retrieval short-passage granularity, sampling sensitivity, and licensing.** DuReader-retrieval consists of web-search short passages (~150–400 Chinese characters, mostly empty titles) that rarely trigger long-document chunking or `expand_section`/`expand_document` assembly; it reflects tokenization, FTS, embeddings, and RRF rather than document parsing. Because ingesting all 100k passages over per-file HTTP takes hours, Phase 1 uses fixed-seed sampling with a pinned background negative pool (scores shift with pool size and cannot be compared across different pool sizes), and upstream license verification is required before external publication.
9. **Evidence-sentence diagnostics are not directly comparable to the paper's protocol.** The official evaluation judges relevance by whole-sentence containment inside a single chunk and scores by chunk rank, while we judge by gold documents and score by first-hit document rank, so the two layers cannot corroborate each other numerically; comparisons must use the optional "paper protocol" column (see 5.2).

# Rationale and alternatives

| Decision | Chosen approach | Alternatives considered | Why alternatives were rejected |
| --- | --- | --- | --- |
| **Document localization metric source** | Use the **`ir-measures`** standard IR library (provider backend `pytrec_eval-terrier`) for `R@K`, `P@K`, `RR@K`, `AP@K`, `Success@K` (optional `nDCG@K`) | (1) Continue using legacy Ragas `IDBasedContextPrecision` / `IDBasedContextRecall`; (2) build a thin `BaseMetric` implementation in powercontext | (1) is deprecated in 0.4.x with no `collections` equivalent; its `IDBasedContextPrecision/Recall` only compute set intersection, ignore ranking, and are incompatible with 0.4.x `evaluate()`. (2) private metrics and custom thresholds lack credibility in cross-product comparisons and cannot correspond to MultiHop-RAG's `MRR@10` / `MAP@10` / `Hits@K` definitions. `ir-measures` is the recognized TREC / BEIR standard with transparent mathematics and no custom parameters |
| **Evidence-span matching** | Match text over the **delivered context** and count `exact` / `fuzzy` / `missing`, with `exact` as the headline; `fuzzy` uses whitespace-normalized `rapidfuzz.fuzz.partial_ratio` (default threshold `0.85`) as internal observation only | (1) Use whole-string edit distance (Levenshtein / Jaro-Winkler); (2) provide no zero-cost evidence matching at all; (3) use the official "whole sentence inside a single chunk" containment as the headline diagnostic | (1) whole-string distances are systematically diluted by long chunks / `expand_document=true`: at 1,200–5,000 characters a true hit and unrelated text are nearly indistinguishable (e.g. Jaro-Winkler 0.512 vs 0.495). (3) is sensitive to chunk boundaries (a split sentence counts as a miss) and our chunking is finer than the paper's 256-token split, so it would read systematically low; the official rule therefore stays an optional "paper protocol" column, while the headline uses `exact` and `fuzzy` / `missing` are counted separately to localize causes. Counting classes instead of a single hit rate lets reports separate "parsing / wrapping" failures from "chunking / assembly" failures |
| **Whether Phase 1 introduces an LLM** | Zero LLM in Phase 1: only the standard IR layer plus internal evidence-span diagnostics; all with-LLM generation and semantic experiments move to Phase 2 | (1) Explicitly enable Ragas semantic or generation layers in Phase 1; (2) build a private LLM judge in Phase 1 | Both options push token cost, output variance, credential management, and external model availability into Phase 1 baselines and high-frequency regression, making them hard to run in regular CI and hard to reproduce; persisted traces let Phase 2 reuse the exact same traces later without duplicated cost |
| **Phase 2 answer generation mechanism** | Invoke a **fixed external generator LLM** in the harness over `/retrieve` delivered contexts using a "brief rationale + conclusion" prompt, independent of built-in plugin QA | (1) Wait for the Knowledge Base plugin to ship a native generative QA endpoint before running generation evaluation; (2) constrain generation to bare `Yes`/`No` and score with official `qa_evaluate.py` token intersection | Option (1) couples evaluation progress to the product QA roadmap; option (2) suffers from false positives in token intersection and prevents `Faithfulness` from decomposing claims. A fixed external generator unblocks end-to-end acceptance while remaining drop-in compatible with future native QA |
| **Phase 2 evaluation framework (Ragas 0.4.x)** | Ragas 0.4.x `ragas.metrics.collections`: primary generation layer `AnswerAccuracy` + `Faithfulness`, optional semantic diagnostics `ContextRelevance` (plus dataset-profile-aware `ContextPrecisionWithReference` / `ContextRecall`) | (1) Legacy `LLMContextPrecisionWithReference` / `LLMContextRecall` / `ResponseRelevancy` with `evaluate()`; (2) passing MultiHop-RAG's bare short `answer` directly into `ContextRecall` | Option (1) uses deprecated classes incompatible with `collections`; option (2) fails to decompose 59.6% `Yes`/`No` answers into multi-hop claims and distorts `ContextRecall`. `collections` is Ragas's mainline, and matching metrics to dataset reference profiles avoids distortion |
| **Evaluation framework** | Phase 1 uses a single standard IR library (`ir-measures`) plus internal diagnostics; Phase 2 layers a fixed external generator and Ragas `collections` onto the same traces, never collapsing into a composite score | Build a bespoke L1–L4 scoring engine, custom evidence aligner, and custom LLM client | Mature RAG evaluation tooling already exists; a private scoring framework duplicates effort and maintenance. The standard-library combination covers retrieval localization (Phase 1) and generation/semantic scoring (Phase 2), and targeted diagnostics can be added later only where needed |
| **Legacy `evaluation/knowledge_base/`** | Execute Phase 1 in two steps: parallel bring-up in Phase 1A, followed by a dedicated Phase 1B cleanup PR moving parser fixtures to `tests/knowledge_base/` and retiring the old script | (1) Delete `evaluation/knowledge_base/` and refactor 6 unit tests + CI in the initial PR; (2) Defer retirement indefinitely beyond Phase 1 | Option (1) couples new benchmark bring-up with legacy test/CI churn; option (2) leaves two evaluation suites to maintain long-term. Two ordered Phase 1 PRs keep risk low while finishing Phase 1 with a single suite |
| **Phase 1 dataset selection** | **Bilingual baseline:** English **MultiHop-RAG** (609-article multi-document retrieval, ODC-BY, preserving `Source`/`Published` metadata lines and carrying both stages) + Chinese **DuReader-retrieval** (MTEB `DuRetrieval`, fixed-seed sampling + pinned background negative pool for Chinese tokenization/FTS/vector/RRF), reported on separate tracks | (1) Use **CRUD-RAG** as a Phase 1 standard Chinese IR benchmark; (2) Keep Phase 1 English-only without Chinese retrieval coverage; (3) Use **Qasper** directly for corpus-wide retrieval; (4) Maintain a separate **watsonxDocsQA** smoke adapter | Option (1) fails empirical verification: CRUD-RAG QA reference articles have near-zero exact matches in `80000_docs`, omit URLs in 2doc/3doc splits, and contain construction errors, leaving no stable `corpus-to-qrels` mapping; CRUD-RAG belongs to later Chinese generation (with-LLM) evaluation instead. Option (2) leaves jieba tokenization, Chinese FTS, and Chinese vector recall unmeasured in Phase 1, whereas DuReader-retrieval provides clean `corpus`/`queries`/`relevance` tables and covers Chinese non-LLM retrieval cheaply via fixed-seed sampling. Qasper is natively a single-paper QA dataset with paper-relative questions; `watsonxDocsQA` has only 30 test queries (2/3 synthetic), and reusing small subsets of the Phase 1 datasets avoids maintaining an extra adapter |
| **Phase 2 PDF / Office inputs** | Upload original unmodified `.pdf` / `.docx` / `.xlsx` / `.pptx` files | Pre-convert PDFs to Markdown inside the evaluation adapter | Pre-conversion bypasses the Knowledge Base parser and OCR pipeline and hides real ingestion failures |
| **Phase 1 pipeline scope** | Run the full production HTTP pipeline and score retrieval/ranking with the standard IR layer at `/retrieve`, observing assembly changes through internal diagnostics and placing generation in Phase 2 | Wire end-to-end LLM answer generation and judging in Phase 1, or compute offline cosine similarity | Phase 1 stays zero-LLM and deterministic for CI and rapid regression, while offline cosine misses uploads, chunking, jieba/FTS, RRF fusion, and `expand_*` context expansion |

**Impact of not doing this:** Improvements to Knowledge Base chunking, tokenization, RRF fusion, link/section expansion, future multilingual embeddings, or rerankers would continue without reproducible public-dataset evidence, relying only on small synthetic unit tests.

# Prior art

- **[Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320):** Surveyed public enterprise-document, multi-hop, Chinese, and OCR RAG datasets along with industry adoption metrics, establishing the direction of reusing established evaluation tooling for a lean Phase 1 retrieval baseline on representative public datasets.
- **PowerContext internals:** [RFC 2570](2570-knowledge-base.md) defines the Knowledge Base plugin architecture and APIs; `evaluation/memory/longmemeval_v2/`, `evaluation/coding/swebench_pro/`, and `evaluation/artifact_evolution/` establish the `powercontext-eval` subpackage layout, environment-variable credential handling, optional-dependency isolation, and offline-rescorable trace pattern.
- **[Ragas](https://docs.ragas.io/)** ([arXiv:2309.15217](https://arxiv.org/abs/2309.15217), used in Phase 2): Widely adopted RAG evaluation library; the 0.4.x mainline provides LLM-judged metrics in `ragas.metrics.collections` such as `AnswerAccuracy`, `Faithfulness`, `AnswerRelevancy`, `NoiseSensitivity`, `ContextRelevance`, `ContextPrecisionWithReference`, and `ContextRecall` (async `ascore` interface) plus `llm_factory` model wiring. The legacy `IDBasedContextPrecision` / `IDBasedContextRecall` and `NonLLMContextPrecisionWithReference` / `NonLLMContextRecall` classes are deprecated in `ragas.metrics` and removed in v1.0, with no direct equivalents in `collections`.
- **[ir-measures](https://github.com/terrierteam/ir_measures)** (used in Phase 1): Standard information-retrieval evaluation library for the TREC / BEIR ecosystem, providing `R@K`, `P@K`, `RR@K`, `AP@K`, `Success@K`, and `nDCG@K` with recognized definitions (through a provider backend such as `pytrec_eval-terrier`), corresponding to the IR protocols of datasets such as MultiHop-RAG.
- **[MultiHop-RAG](https://arxiv.org/abs/2401.15391)** ([official retrieval evaluation script](https://github.com/yixuantt/MultiHop-RAG/blob/main/retrieval_evaluate.py) / [official QA evaluation script](https://github.com/yixuantt/MultiHop-RAG/blob/main/qa_evaluate.py)): The shared English baseline dataset across Phase 1 and Phase 2; its retrieval script judges relevance by whole-sentence containment inside a single retrieved chunk and scores `MRR@10` / `MAP@10` / `Hits@10` / `Hits@4` by chunk rank, which differs from this RFC's document-level primary protocol and therefore serves only as a comparison reference (see the paper-protocol column in 5.2); its QA script relies on whitespace token intersection, which suffers high false-positive rates on short entity names and abstentions, motivating the Ragas LLM judge in Phase 2.
- **[DuReader-retrieval](https://aclanthology.org/2022.emnlp-main.357/)** ([MTEB `DuRetrieval`](https://huggingface.co/datasets/mteb/DuRetrieval)): A large-scale Chinese web passage retrieval benchmark providing standard `corpus`, `queries`, and `relevance` tables, used in Phase 1 to exercise Chinese tokenization, full-text search, Chinese vector recall, and hybrid ranking.
- **[OpenViking `benchmark/RAG`](https://github.com/volcengine/OpenViking/tree/main/benchmark/RAG):** Reference pattern for lightweight dataset adapters, YAML-driven run configs, and document-grouped sampling.
- **[KnowEval](https://github.com/knowflow-ai/KnowEval)**, [ALCE](https://arxiv.org/abs/2305.14627), and **[InduOCRBench](https://arxiv.org/abs/2605.00911):** Reference methodologies for Phase 2 extensions covering abstention calibration, sentence-level citation verification, and linking OCR fidelity to RAG recall degradation.

# Unresolved questions

Four implementation details should be confirmed during review or task breakdown in [Issue #3423](https://github.com/oceanbase/powercontext/issues/3423):

1. **Phase 1 sampling sizes and DuReader-retrieval background pool rules.** Confirm whether MultiHop-RAG defaults to the full 609-article corpus (smoke: 20–30 documents) and finalize `unanswerable_slice` fields; in parallel, confirm DuReader-retrieval's baseline `sample_queries`, pinned `background_pool_size` (e.g., 5,000 or 10,000 passages), `score` grading/binarization rules, and upstream license check before any external publication.
2. **Whether Phase 1 ships a default assembly ablation sweep.** Document-level IR metrics are insensitive to `expand_*` and `context_max_chars`, so Phase 1 runs a single default assembly setting and observes assembly changes through the internal evidence-span diagnostic; confirm whether MultiHop-RAG baseline configs should additionally include an `expand_document=false` vs `true` comparison (for internal diagnostics only) or leave it entirely to override configs.
3. **Legacy parser hash baseline disposition.** When executing Phase 1B cleanup of `evaluation/knowledge_base/`, confirm whether `legacy.py` and `legacy-baseline.json` still provide regression value worth moving into `tests/knowledge_base/` or can be removed with the old CLI.
4. **Fixed corpus contract before Phase 2 CRUD-RAG onboarding.** Before starting the Chinese generation extension, confirm CRUD-RAG's target task splits, fixed corpus construction, and error-exclusion list.

**Intentionally out of scope for Phase 1 (tracked separately):**

- Phase 2 with-LLM generation evaluation (fixed external generator + Ragas `AnswerAccuracy` / abstention / `Faithfulness` and optional context semantic diagnostics), landed as a dedicated PR once Phase 1 baselines stabilize.
- Chinese generation dataset extensions (such as CRUD-RAG), including fixed corpus construction, error-exclusion lists, and end-to-end baselines, landed as dedicated PRs once the Phase 1 baseline stabilizes.
- Registering existing TXT / CSV / DOCX / PPTX / XLSX parser modules in `content.py` and implementing a PDF parser (product capability work, independent of Phase 1 evaluation).
- Adding generative QA capabilities inside the Knowledge Base plugin (does not block Phase 2 evaluation; once available, Phase 2 can switch the response source directly).
- Cross-product multi-system benchmark orchestration and public leaderboard publication.

# Future possibilities

- **Phase 2: with-LLM generation evaluation and optional context semantic diagnostics.** On top of stabilized Phase 1 baselines, attach a fixed external generator LLM and Ragas judge over the same `retrieval_trace.jsonl` files, enabling `AnswerAccuracy` (including `null_query` abstention accuracy) and `Faithfulness` to quantify end-to-end QA quality, plus optional `ContextRelevance` to measure context assembly signal-to-noise; when native generative QA lands in the Knowledge Base plugin, switch the response source seamlessly.
- **Chinese generation dataset extension (CRUD-RAG).** Once the Phase 1 bilingual retrieval baselines and Phase 2 generation pipeline stabilize, onboard **CRUD-RAG** (with fixed task splits, corpus construction, and error-exclusion rules) to evaluate Chinese end-to-end answer quality, faithfulness, and semantic context recall using its full Chinese long-form reference answers, forming a Chinese dual-track pairing alongside Phase 1 DuReader-retrieval.
- **Phase 2 original-file PDF, Office, and OCR benchmarks.** Once PDF and additional office parsers are registered, ingest original unmodified files for **FinanceBench** (enterprise annual reports and tables) and **InduOCRBench** (11 industrial OCR challenge categories) to measure parser/OCR-to-RAG recall and answer-accuracy degradation, plus optional **LegalBench-RAG** and **DuReader-vis**.
- **Intra-document long-paper chunk retrieval.** If dedicated single-document chunk retrieval evaluation is needed later, **Qasper** can be introduced under its original task assumptions by scoping retrieval strictly to a single paper via `path_prefix`, separate from corpus-wide retrieval benchmarks.
- **Multilingual embeddings and reranking experiments.** When the Knowledge Base plugin lifts the single-model `BAAI/bge-small-zh-v1.5` constraint or adds reranking, reuse the exact same datasets and traces to measure cross-lingual and reranking gains.
- **Cross-product comparisons.** Reuse the dataset adapters, fixed splits, context budgets, `ir-measures` version, and Ragas scoring stage with thin HTTP adapters for peer knowledge-base systems to produce fair side-by-side comparisons.
