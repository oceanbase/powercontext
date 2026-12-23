---
title: "RFC 3449：基于 Ragas 与公开数据集的知识库 RAG 评测体系"
description: "新建基于 Ragas 与公开数据集的知识库 RAG 评测套件，通过生产 HTTP 接口对导入、解析、分片、检索与上下文装配建立可复现基线；旧的离线解析评测脚本先保持并行，待新套件稳定后再评估迁移与下线。"
---

- Proposal Name: `knowledge_base_rag_evaluation`
- Start Date: 2026-12-22
- RFC PR: [oceanbase/powercontext#3449](https://github.com/oceanbase/powercontext/pull/3449)
- Tracking Issue: [oceanbase/powercontext#3423](https://github.com/oceanbase/powercontext/issues/3423)

# Summary

本提案基于 [Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320) 的公开数据集调研与社区共识，为 PowerContext 知识库插件（[RFC 2570](2570-knowledge-base.md)）建立一套低工程投入、可复现、可持续运行的公开数据集 RAG 评测体系：

1. **新建独立评测套件，与旧脚本先并行共存**：在独立目录 `evaluation/knowledge_base_rag/` 下实现新的公开数据集评测套件，一期**保持现有 `evaluation/knowledge_base/`、依赖它的解析器单测及 CI 任务完全不动**，避免将新套件落地与历史测试迁移耦合；待新套件运行稳定并产出可信基线后，再在后续 PR 中将必要的解析器回归夹具迁入 `tests/knowledge_base/` 并下线旧脚本。
2. **基于 Ragas 集成构建薄适配层**：直接复用成熟的 [Ragas](https://docs.ragas.io/) 评测框架（`SingleTurnSample`、`EvaluationDataset`、`evaluate`）及其原生指标体系，不重复建设私有端到端评测框架，也不另起炉灶发明新的评分体系；PowerContext 侧仅负责数据集适配、生产 HTTP 驱动与运行清单落盘。
3. **一期跑通“导入 → 解析 → 分片 → 检索与上下文装配”全链路，出口用 Ragas 评估召回质量**：鉴于知识库插件当前尚未提供生成式问答能力，一期全部通过生产 HTTP 接口（`/v1/plugins/knowledge-base/api`）端到端执行，不改动任何生产代码，也不为解析和分片环节另建独立打分体系（仅记录基础的导入失败计数）；真正做量化打分的对象是 `/retrieve` 返回的检索与上下文装配结果，覆盖 `fts` / `vector` / `hybrid` 三种检索模式与上下文展开参数，直接复用 Ragas 的检索质量指标（`IDBasedContextPrecision`、`IDBasedContextRecall`、`NonLLMContextPrecisionWithReference`、`NonLLMContextRecall`，并按需启用 LLM 判定的 `LLMContextPrecisionWithReference` / `LLMContextRecall`）。
4. **分期推进数据集与生成侧能力**：一期精选 1–2 个与当前已注册解析器兼容、具备代表性的公开数据集（英文主测 **Qasper** + 中文主测 **CRUD-RAG**，辅以可选的 **watsonxDocsQA** 内部冒烟集及 **MultiHop-RAG** / **DuReader_retrieval** 扩展），快速建立检索基线并暴露检索短板；二期待 PDF 等解析服务合入注册表后扩展 **FinanceBench** 与 **InduOCRBench**，并在接入生成侧能力后直接启用 Ragas 的 `Faithfulness`、`AnswerAccuracy` 与 `ResponseRelevancy`。

# Motivation

## 当前代码库现状与缺口

知识库插件（`plugins/knowledge-base/`）的产品主体已基本齐备：

- **解析与定位契约**：`parser_contract.py` 提供版本化的 `ParsedDocument` / `ParsedBlock` / `Coverage` 与 9 类定位器；`content.py` 当前在生产注册表 `PARSERS` 中启用了 3 类格式（Markdown `.md`/`.markdown`、HTML `.html`/`.htm`、独立图片 `.jpg`/`.jpeg`/`.png`/`.webp` 走 RapidOCR）。此外，`parse_txt.py`、`parse_csv.py`、`docx.py`、`pptx.py`、`xlsx.py` 5 个模块已实现但尚未接入生产注册表；PDF 解析模块尚未实现（仅在 `knowledge-base-formats` extra 中锁定了 `pypdfium2==5.15.2`）。
- **检索与上下文装配**：`store.py` 与 `service.py` 在 SQLite / SeekDB / OceanBase 上实现了全文检索（SQLite FTS5 `bm25` / OceanBase `MATCH ... AGAINST` + jieba 中文分词）、向量检索（固定嵌入模型 `BAAI/bge-small-zh-v1.5`，revision `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`，512 token 上限）以及 RRF 混合检索；`POST /retrieve` 支持 `mode ∈ {hybrid, fts, vector}`、`limit` 及上下文展开选项（`expand_document`、`expand_section`、`expand_links`、`include_outline`）。
- **测试覆盖**：已有 22 个单元测试文件（`tests/knowledge_base/`）和 10 个端到端测试文件（`tests/e2e/test_knowledge_base*.py`）。

然而，现有的 `evaluation/knowledge_base/` 评测脚本无法反映生产检索链路的真实质量：

- **绕过生产检索路径**：`score_retrieval` 直接读取解析块并离线计算文件级最大余弦相似度，完全没有经过生产 `POST /uploads`、`POST /retrieve`、结构化分片、jieba 分词、全文索引、RRF 融合和上下文展开。
- **语料规模过小且停留在文件级**：仅覆盖 11 份内部合成文件（受限于当前注册表白名单，其中 5 个未注册扩展名在完整模式下甚至无法解析），采用尚未经实测校准的临时阈值（`recall@3=0.90`、`mrr@3=0.70`），且 CI 中的 `knowledge-base-evaluation` 任务只执行 `dry-run`。
- **难以指导检索优化**：面对真实中英文文档，团队无法量化 `fts` / `vector` / `hybrid` 各自的召回差异、分片大小与重叠参数的影响、上下文展开带来的收益与噪声，也无法在改动检索算法后给出可信的回归对比。

## 为什么选择基于 Ragas 轻量化落地

RAG 评测的方法论与工具链在社区已经相当成熟。与其在一期投入大量工程精力从零编写私有打分引擎、证据对齐器与多阶段裁判编排，不如**以最小工程投入对接 Ragas**：

- **更快暴露真实产品缺陷**：尽快拿到可复现的公开集基线，用数据直接驱动知识库的分片、索引、中文分词、混合检索与上下文装配优化。
- **避免重复造轮子与口径分裂**：直接使用 Ragas 标准数据结构与指标定义，减少团队的长期维护成本与指标解释成本。
- **平滑演进到二期端到端评测**：一期先用 Ragas 检索指标把关召回质量；后续接入生成模型时，无需重构数据管道，直接在同一套 `SingleTurnSample` 上叠加 `Faithfulness`、`AnswerAccuracy` 等生成指标。

## 目标与非目标

**目标**：

- 保持现有 `evaluation/knowledge_base/` 与解析器单测不动，在独立目录新增公开数据集 RAG 评测套件，降低一期落地风险；待新套件稳定后再推进旧脚本退场。
- 通过知识库真实 HTTP API 驱动“建库 → 配置 → 上传导入 → 检索与装配”，不修改任何生产代码。
- 基于 Ragas 建立可离线重算、可复现的检索质量基线，覆盖中英文代表性公开数据集与 `fts` / `vector` / `hybrid` 三模式对比。
- 为二期 PDF / OCR 数据集与生成侧评测预留清晰的扩展接口。

**非目标**：

- 一期不删除或修改 `evaluation/knowledge_base/`、其关联的解析器单测导入路径，以及 `.github/workflows/master.yml` 中的现有任务。
- 不为评测便利修改 `plugins/knowledge-base/` 的生产逻辑或开放测试专用后门接口。
- 不自建全新的私有指标体系，也不把多个指标强行合成为单一总分。
- 不使用 LLM 生成的合成数据或人工自建标注集作为主评测基准。
- 不将跨会话记忆或纯长上下文评测（如 `LoCoMo`、`LongMemEval`、`AA-LCR`、`LongBench v2`）混入文档知识库评测（记忆评测继续归属 `evaluation/memory/`）。
- 不直接拿第三方博客或论文中不同抽样、不同模型的公开数字拼接跨产品排行榜；跨产品横评必须在同一外部 harness、同一题集、同一预算与同一 Ragas 配置下同场复跑。

# Guide-level explanation

## 整体工作流

新评测套件作为 `evaluation/` 下的标准独立子套件（`evaluation/knowledge_base_rag/`）集成到 `powercontext-eval` 环境中，并通过可选依赖组 `knowledge-base-rag` 隔离 `ragas` 等第三方评测包。评测拆分为 `prepare`、`run`、`score` 三个可独立执行的阶段，使耗时的入库与检索过程与打分过程解耦：

```mermaid
flowchart LR
  D["公开数据集<br/>Qasper / CRUD-RAG 等"] --> P["prepare<br/>下载校验并转为 Markdown"]
  P --> R["run<br/>生产 HTTP 导入与 /retrieve"]
  R --> T["retrieval_trace.jsonl<br/>原始命中块与运行清单"]
  T --> S["score<br/>映射为 Ragas SingleTurnSample"]
  S --> M["Ragas 指标计算<br/>IDBased / NonLLM / 可选 LLM"]
  M --> O["report.json + report.md<br/>分模式对比与明细"]
```

这种两段式落盘（`run` 产出轨迹、`score` 离线打分）意味着：只要保留 `retrieval_trace.jsonl`，团队就可以反复调整 Ragas 指标组合、相似度阈值或裁判模型并重新出报告，无需重新上传语料或重启服务。

## 配置与命令示例

每个公开数据集对应一份声明式 YAML 配置，显式固定数据集版本、抽样种子、知识库分片参数、检索模式矩阵和启用的 Ragas 指标：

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

开发者按三步运行评测并查看报告：

```bash
# 1. 安装带 knowledge-base-rag 可选依赖的 evaluation 环境
uv sync --project evaluation --extra knowledge-base-rag --locked

# 2. 下载并转换公开数据集（校验文件清单与许可记录）
uv run --project evaluation kb-rag-eval prepare \
  --config evaluation/knowledge_base_rag/configs/qasper.yaml \
  --work-dir .artifacts/kb-eval/qasper

# 3. 驱动运行中的 PowerContext 知识库执行导入与检索，保存原始轨迹
uv run --project evaluation kb-rag-eval run \
  --config evaluation/knowledge_base_rag/configs/qasper.yaml \
  --work-dir .artifacts/kb-eval/qasper

# 4. 使用 Ragas 对轨迹离线打分并生成 JSON + Markdown 报告
uv run --project evaluation kb-rag-eval score \
  --work-dir .artifacts/kb-eval/qasper
```

## 数据集选型与分期

数据集选型遵循五项原则：语料与标注完整可下载、任务形态与本地文档知识库一致、自带权威公开标注、与当前已注册解析器兼容、许可边界清晰且具备行业共识。

### 一期数据集（检索与装配基线，无 PDF 阻塞）

| 角色 | 数据集 | 语言与规模 | 标注特点 | 许可 | 一期定位 |
| --- | --- | --- | --- | --- | --- |
| **英文主测** | [Qasper](https://huggingface.co/datasets/allenai/qasper)（AI2） | 英文；1,585 篇 NLP 论文 / 5,049 题 | 段落结构清晰，自带段落级 `evidence`、句级 `highlighted_evidence`、参考答案与 `unanswerable` 标记 | CC BY-4.0 | 首期英文主力：高行业采用度（HF 近 30 天 2.5 万+ 下载、630 引用），转为 Markdown 零格式阻塞，同时支撑文档级与证据文本级 Ragas 指标 |
| **中文主测** | [CRUD-RAG](https://github.com/IAAR-Shanghai/CRUD_RAG) | 中文；8 万+ 新闻文档 / QA 等 4 类任务 | 中文检索与问答语料完备，贴近中文长文档切分与检索场景 | Apache-2.0 | 首期中文主力：检验 jieba 分词、中文全文检索与 `BAAI/bge-small-zh-v1.5` 向量召回的真实表现 |
| **内部冒烟（可选）** | [watsonxDocsQA](https://huggingface.co/datasets/ibm-research/watsonxDocsQA)（IBM） | 英文；1,144 篇产品文档 / 75 题（45 dev + 30 test） | 原生 `md_document` / `html_document`，自带金标文档 ID 与证据文本 | Apache-2.0 | 仅作快速工程冒烟与接口联调：**不作对外或跨产品横评**（test 仅 30 题、单题权重 3.33%、50/75 题为模型合成且行业采用度极低） |
| **按需扩展（一期后半）** | [MultiHop-RAG](https://github.com/yixuantt/MultiHop-RAG) / [DuReader_retrieval](https://arxiv.org/abs/2203.10232) | 英文 609 篇新闻 2,556 题 / 中文 90K 查询 qrels | MultiHop-RAG 考察跨 2–4 篇文档多跳召回与无答案题；DuReader_retrieval 提供中文标准 IR qrels | ODC-BY / 公开 | 首期两套主基线稳定后按需接入，分别补足英文跨文档多跳与中文纯检索底座对照 |

### 二期数据集（待 PDF / OCR 解析服务与生成侧就位）

| 数据集 | 场景与规模 | 许可与发布边界 | 接入前置条件 |
| --- | --- | --- | --- |
| [FinanceBench](https://github.com/patronus-ai/financebench) | 英文企业年报 PDF；开源 150 题专家复核（全集 10,231 题） | 论文含 CC BY-NC-ND 限制；对外发布前需核查许可 | PDF 解析模块合入并接入 `PARSERS` 注册表 |
| [InduOCRBench](https://huggingface.co/datasets/qihoo360/InduOCRBench) | 工业级 OCR + RAG；570 份 PDF / 3,402 页 / 2,071 条 RAG QA（11 类复杂版式） | 限定学术与非商业研究；仅限内部评测 | PDF 解析与 OCR 链路就位；用于量化 OCR 失真导致的 RAG 召回损失 |
| [LegalBench-RAG](https://github.com/zeroentropy-ai/legalbenchrag) / [DuReader-vis](https://github.com/baidu/DuReader) | 英文法律合同字符级片段检索 / 中文 15.8 万张文档图片 QA | 公开 | 分别用于强化精准片段定位与中文图片 OCR 检索评测 |

### 明确不纳入的数据集

- **CRAG**（Meta KDD Cup 2024）：依赖外部 mock web / mock KG 搜索 API，接口形态与本地知识库不匹配。
- **BrowseComp-Plus**：面向深度研究 Agent 的多轮开放网页搜索，非文档知识库 RAG。
- **AA-LCR / LongBench v2**：侧重超长上下文推理而非检索增强；若需对标可另立专项。
- **LoCoMo / LongMemEval**：面向跨会话 Agent 记忆，仓库已有 `evaluation/memory/` 独立承接，不与知识库混算。

## 指标与报告解读

一期直接复用 Ragas 的原生检索指标，不额外构造自定义分数：

| 评测阶段 | Ragas 指标类 | 粒度与判定方式 | 回答的问题 |
| --- | --- | --- | --- |
| **一期默认（零 LLM 成本）** | `IDBasedContextPrecision`、`IDBasedContextRecall` | 文档 ID 级（集合/排序比对） | 正确文档是否召回、是否排在 top-K 前列 |
| **一期默认（零 LLM 成本）** | `NonLLMContextPrecisionWithReference`、`NonLLMContextRecall` | 证据文本级（`rapidfuzz` 字符串距离匹配） | 真正承载答案的关键证据片段是否进入返回的上下文块 |
| **一期可选（开启裁判模型）** | `LLMContextPrecisionWithReference`、`LLMContextRecall` | 语义级（LLM 依据参考答案判定上下文支持度） | 面对改写或无逐字证据标注的数据集（如 CRUD-RAG）时，上下文是否足以支撑标准答案 |
| **二期（接入生成后）** | `Faithfulness`、`AnswerAccuracy`、`ResponseRelevancy` | 端到端回答级 | 回答是否忠于检索上下文、是否事实正确、是否切题 |

报告固定按 `mode × top_k` 表格并列展示文档级与证据级指标，不合并为单一总分，同时在报告头部输出完整运行清单（数据集版本、许可、抽样种子、分片参数、检索展开开关、嵌入模型版本与 Ragas 版本），并在附录列出导入失败统计与低分样例，方便研发直接定位问题。

## 对现有贡献者的影响与并行边界

- **一期零破坏性变更**：现有的 `evaluation/knowledge_base/`（`python -m evaluation.knowledge_base dry-run / parse / retrieve`）、依赖它的 6 个解析器单测以及 CI 中的 `knowledge-base-evaluation` 任务在一期全部保持原样，不受影响。
- **职责清晰分工**：并行期间，`evaluation/knowledge_base/` 仅继续承担原有合成语料的解析契约基线；`evaluation/knowledge_base_rag/` 负责基于 Ragas 与公开数据集的生产链路 RAG 评测，面向真实运行中的知识库服务，采用手动或定时基线运行路径（离线单测纳入 `evaluation` 测试集）。
- **后续平滑退场**：待 `evaluation/knowledge_base_rag/` 稳定运行并完成一期基线验证后，再通过独立 PR 将必要的解析器夹具与 `score_parse` 迁入 `tests/knowledge_base/`，并下线旧的 `evaluation/knowledge_base/` 离线脚本。

# Reference-level explanation

## 1. 与现有 `evaluation/knowledge_base/` 的并行及后续退场路径

当前 `evaluation/knowledge_base/` 被 `tests/knowledge_base/` 下 6 个单测文件引用（`test_docx.py`、`test_docx_renderer.py`、`test_evaluation.py`、`test_pptx.py`、`test_text_csv_parsers.py`、`test_xlsx.py`），并由 `.github/workflows/master.yml` 中的 `knowledge-base-evaluation` 任务调用 `dry-run`。本提案采用**先并行建设、稳定后再下线**的两步策略：

### 第一步：一期并行共存（本提案首期落地范围）

- 现有 `evaluation/knowledge_base/` 全部文件、6 个单测文件的导入路径及 `.github/workflows/master.yml` 中的 `knowledge-base-evaluation` 任务**均不做改动**。
- 新套件完整落盘在独立的 `evaluation/knowledge_base_rag/` 目录，在 `evaluation/README.md` 与两个子目录的 `README.md` 中明确区分两者职责。
- 按需在 `.github/ci-paths.toml` 的 `knowledge_base` 路径列表与 `.github/CODEOWNERS` 中补充 `evaluation/knowledge_base_rag/**`。

### 第二步：稳定后的旧脚本退场（后续独立 PR）

待新套件在 Qasper 与 CRUD-RAG 上稳定产出可复现基线后，再单独发起清理 PR 执行下线：

| 现有文件 / 配置 | 后续退场处置 | 原因 |
| --- | --- | --- |
| `evaluation/knowledge_base/fixtures.py` | 迁入 `tests/knowledge_base/parser_fixtures.py` | 为解析器单测保留确定性合成夹具与预期标注 |
| `evaluation/knowledge_base/raster_assets.json` | 迁入 `tests/knowledge_base/fixtures/raster_assets.json` | 支撑 OCR 与光栅图片夹具生成 |
| `evaluation/knowledge_base/__main__.py` 中的 `score_parse`、`text_similarity`、`matches_locator` | 迁入 `tests/knowledge_base/parser_scoring.py` | 保留 `test_docx.py`、`test_xlsx.py`、`test_text_csv_parsers.py`、`test_evaluation.py` 的逐块契约断言 |
| `evaluation/knowledge_base/__main__.py` 中的 `score_retrieval`、`dry-run` CLI、`manifest.json`、`dependencies.json` | 移除 | 离线文件级余弦打分与临时阈值已由新 Ragas 套件稳定替代；依赖锁定由根目录 `uv.lock` 统一管理 |
| `evaluation/knowledge_base/legacy.py`、`legacy-baseline.json` | 下线前确认去留（见 Unresolved questions） | 仅用于历史解析器输出哈希对照 |
| `.github/workflows/master.yml` 中的 `knowledge-base-evaluation` 任务 | 移除（保留 `knowledge-base` 单测与 E2E 任务） | 原任务仅运行旧 CLI `dry-run`，不再具备独立门禁价值 |

## 2. 包结构与依赖隔离

新套件按照 `evaluation/README.md` 的约定组织为 `powercontext-eval` 下的独立子包，位于 `evaluation/knowledge_base_rag/`：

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
│   ├── config.py             # Pydantic 配置契约
│   ├── models.py             # CorpusDocument / EvalQuestion / RetrievalTrace / RunManifest
│   ├── adapters/
│   │   ├── base.py           # DatasetAdapter 协议与确定性抽样工具
│   │   ├── qasper.py
│   │   ├── crud_rag.py
│   │   └── watsonx.py
│   ├── client.py             # 生产 Knowledge Base HTTP 客户端
│   ├── pipeline.py           # prepare / ingest / retrieve 编排
│   ├── ragas_eval.py         # SingleTurnSample 映射与 Ragas evaluate 封装
│   └── reporting.py          # JSON + Markdown 报告渲染
└── tests/
    ├── test_adapters.py
    ├── test_client.py
    ├── test_ragas_eval.py
    └── test_reporting.py
```

在 `evaluation/pyproject.toml` 中新增：

- `[project.scripts]`：`kb-rag-eval = "powercontext_eval_knowledge_base_rag.cli:main"`
- `[project.optional-dependencies]`：`knowledge-base-rag = ["ragas>=...", "rapidfuzz>=...", "httpx>=0.28,<1", "pyyaml>=6,<7"]`（精确兼容版本区间在实现 PR 中结合 `uv.lock` 锁定）
- `[tool.hatch.build.targets.wheel]`、`[tool.ty.src]`、`[tool.pytest.ini_options]` 加入 `knowledge_base_rag` 子包路径；依赖 `ragas` 的测试在未安装该 extra 时跳过或由独立测试命令执行，需要真实网络/服务的用例一律标记 `@pytest.mark.live`。

根目录 `pyproject.toml` 与生产包 `powercontext` **不引入任何 `ragas` 依赖**。

## 3. 统一数据集适配器契约

所有公开数据集通过统一的 `DatasetAdapter` 协议归一化为标准结构，屏蔽上游文件格式与字段差异：

```python
class CorpusDocument(BaseModel):
    doc_id: str                 # 数据集内稳定逻辑文档 ID
    relative_path: str          # 归一化相对路径（如 "papers/1909.00694.md"），符合插件上传校验
    content_bytes: bytes        # 原始或转换后的文档字节流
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

### 格式转换与注册表兼容性

`plugins/knowledge-base/pc_knowledge_base/content.py` 当前在 `PARSERS` 中注册了 `.md` / `.markdown`、`.html` / `.htm` 与 `.jpg` / `.jpeg` / `.png` / `.webp`。一期适配器按如下规则落盘，确保上传不被白名单拒绝且正文不失真：

| 数据集 | 原始格式 | `prepare` 产物格式 | 转换规则 |
| --- | --- | --- | --- |
| **Qasper** | JSON（论文 `title`、`abstract`、`full_text.section_name` + `paragraphs`） | `.md` | 将标题与各节渲染为标准 Markdown 标题与段落，保留原始段落边界 |
| **CRUD-RAG** | 8 万+ 篇 `.txt` 中文新闻 | `.md` | 保持正文逐字不变，保存为 `.md` 扩展名（待 `TXT_ADAPTER` 接入生产注册表后可直接切回 `.txt`） |
| **watsonxDocsQA** | JSON/Parquet 含 `md_document` / `html_document` | `.md`（或 `.html`） | 直接写出 `md_document`（支持可选 `.html` 对照） |
| **MultiHop-RAG**（扩展） | JSON 新闻列表（含标题、发布时间、正文） | `.md` | 渲染标题与正文为 Markdown，元数据记入 `metadata` |
| **FinanceBench / InduOCRBench**（二期） | 原始 PDF | `.pdf` | 依赖 PDF 解析器合入并注册到 `PARSERS` |

### 确定性抽样与无答案题处理

- **按文档分组抽样**：大语料数据集（如 Qasper 1,585 篇论文、CRUD-RAG 8 万+ 新闻）允许在配置中设置 `sample_docs` 与固定 `seed`。抽样时必须先对文档集合做确定性抽样（或先抽题再保证其所有 `reference_doc_ids` 与背景干扰文档一并入库），避免出现“题目在评测集、金标文档未入库”的构造缺陷。
- **无答案题隔离**：当 `has_answer == False`（如 Qasper 的 `unanswerable` 或 MultiHop-RAG 的 `null_query`）时，其 `reference_doc_ids` 与 `reference_contexts` 为空；检索打分阶段将此类题目单独统计在 `unanswerable_slice`（输出命中数与最高分分布），不混入正向题目的 Precision / Recall 均值，避免扭曲检索分数。

## 4. 生产 HTTP 执行契约与上下文装配映射

评测客户端只通过公开 HTTP API（默认前缀 `/v1/plugins/knowledge-base/api`）与运行中的 PowerContext Server 交互，支持配置认证头（如 Bearer Token / API Key），不直连插件内部数据库或 Python 模块。

### 执行步骤与调用路由

| 阶段 | HTTP 路由 | 契约要求 |
| --- | --- | --- |
| 1. 准备空间 | `GET /me/default-space` 或 `POST /spaces` | 获取或创建评测专用空间，不污染用户业务知识库 |
| 2. 建库 | `POST /knowledge-bases` | 每次运行（或按配置指纹复用）创建独立 `scope_id`，绑定固定 `space_scope_id` |
| 3. 固定分片配置 | `PATCH /scopes/{scope_id}/settings` | 写入配置中的 `chunking`（`max_chars`、`overlap`、`table_row_mode`、`max_chunks_per_doc`），将返回的 `version` 记入清单 |
| 4. 上传文档 | `POST /scopes/{scope_id}/uploads` | 以二进制方式逐篇上传（单文件校验 ≤ 16 MB），使用基于 `(dataset_fingerprint, doc_id)` 派生的确定性 `idempotency_key` 与 `relative_path`，记录 `doc_id ↔ (relative_path, document_id, request_id)` 映射表 |
| 5. 轮询导入完成 | `GET /scopes/{scope_id}/imports/{request_id}` | 轮询直至终态（`completed` 或失败）；记录每篇文档的 `published_revision` 与失败原因。若部分文档失败，不静默丢弃，写入 `ingest_failures` 并在报告中显式标注受影响的 `query_id` |
| 6. 执行检索 | `POST /scopes/{scope_id}/retrieve` | 遍历 `modes × top_k` 笛卡尔积，按配置传入 `expand_document`、`expand_section`、`expand_links`、`include_outline`，记录原始 `hits`、服务端耗时与上下文组装结果 |

### 从 `/retrieve` 响应映射到 Ragas 输入

`POST /scopes/{scope_id}/retrieve` 返回排序后的 `hits` 列表。为使检索与上下文装配效果都能被 Ragas 度量，轨迹转换器按以下确定性规则构造每个查询的输出：

- **`retrieved_context_ids`**：按命中排序遍历 `hits`，将每条命中的 `document_id`（或 `relative_path`）通过入库映射表反查为数据集逻辑 `doc_id`，按首次出现顺序去重。该字段确保即便同一篇文档命中多个 chunk，文档级 `IDBasedContextPrecision` / `IDBasedContextRecall` 仍按文档顺序准确计算。
- **`retrieved_contexts`**：保留每条命中的最终交付文本（包含 chunk 正文以及启用 `expand_document` / `expand_section` / `expand_links` 后附加的展开上下文），按配置的可选 `context_max_chars` 预算顺序截断或组装。由此，可以通过对比“关闭展开 vs 开启展开”或不同 `context_max_chars` 的同一批查询，直接量化上下文装配对 `NonLLMContextRecall` 与 `NonLLMContextPrecisionWithReference` 的净影响。
- **元数据与溯源留存**：`retrieval_trace.jsonl` 逐行记录 `query_id`、`mode`、`top_k`、`latency_ms`、原始 `hits`（含 `chunk_id`、`document_id`、`score`、`source_locator`）、构造后的 `retrieved_context_ids` / `retrieved_contexts` 以及 `gold_docs_ingested` 布尔状态。

## 5. Ragas 指标映射与打分契约

`score` 子命令读取 `retrieval_trace.jsonl` 与数据集 `EvalQuestion`，按 `(mode, top_k)` 分组构建 `ragas.EvaluationDataset`：

| `SingleTurnSample` 字段 | 来源 | 适用场景 |
| --- | --- | --- |
| `user_input` | `EvalQuestion.question` | 全阶段 |
| `retrieved_context_ids` | 轨迹中去重保序的逻辑 `doc_id` 列表 | 文档级检索指标 |
| `reference_context_ids` | `EvalQuestion.reference_doc_ids` | 文档级检索指标 |
| `retrieved_contexts` | 轨迹中排序后的 chunk / 装配上下文文本列表 | 证据文本级与语义检索指标、二期生成指标 |
| `reference_contexts` | `EvalQuestion.reference_contexts`（若数据集提供） | 非 LLM 证据文本级检索指标 |
| `reference` | `EvalQuestion.reference_answer`（若数据集提供） | 可选 LLM 检索指标、二期回答正确性指标 |
| `response` | 二期生成模型输出（一期留空） | 二期 `Faithfulness`、`AnswerAccuracy`、`ResponseRelevancy` |

### 指标自动激活与降级规则

1. **文档级检索（默认启用）**：只要题目存在非空 `reference_context_ids`（且 `has_answer == True`），运行 `IDBasedContextPrecision` 与 `IDBasedContextRecall`。
2. **证据文本级检索（按标注自动启用）**：当数据集提供非空 `reference_contexts`（如 Qasper 的 `evidence` / `highlighted_evidence`、watsonxDocsQA 的 `ground_truths_contexts`）时，运行 `NonLLMContextPrecisionWithReference` 与 `NonLLMContextRecall`（使用 `rapidfuzz` 计算相似度，阈值可在 YAML 中显式配置并写入报告头部）。若数据集不含参考证据段落（例如仅提供文档 ID 与参考答案），则自动跳过该组指标并在报告中标明 `evidence_coverage = 0%`。
3. **语义级 LLM 检索指标（显式开启）**：仅当配置 `llm_metrics_enabled: true` 且配置了评测裁判模型凭证与 `reference` 字段时，运行 `LLMContextPrecisionWithReference` 与 `LLMContextRecall`。为控制裁判方差，固定温度为 `0`，将模型标识、版本号与 Prompt/Ragas 版本写入报告头部，并支持通过 `--repeats 2` 重复打分以观察噪声区间。
4. **导入失败不掩盖**：若某道题的金标文档存在 `ingest_failures`，该题默认记为 0 分参与主统计（反映端到端真实失分），同时在报告中额外给出 `ingest_failed_queries` 计数与“剔除导入失败后的检索分”供排障定位。

## 6. 报告格式、复现性清单、许可合规与验证计划

每次 `score` 运行同时产出机读的 `report.json` 与人读的 `report.md`：

- **机读报告（`report.json`）**：包含顶层 `schema`（`powercontext.kb-rag-eval-report/v1`）、`manifest`（完整运行清单）、`ingest_summary`（文档总数、成功数、`ingest_failures` 列表及受影响 `query_id`）、`metrics_by_config`（按 `(mode, top_k)` 分组的各 Ragas 指标均值、样本数与 `evidence_coverage`）、`unanswerable_slice`（无答案题命中数与分数分布）以及 `per_query`（逐题得分、延迟与 `gold_docs_ingested` 标记）。
- **人读报告（`report.md`）**：头部汇总运行清单与数据许可声明；主体按 `mode × top_k` 表格并列展示文档级与证据级 Ragas 指标（不合并单一总分）；附导入失败统计与最低分样例表，便于直接排障。

`manifest` 必须固定记录以下复现性字段：

- **系统信息**：仓库 git commit、目标数据库后端（SQLite / SeekDB / OceanBase）、知识库插件版本、嵌入模型名称与 revision（当前固定为 `BAAI/bge-small-zh-v1.5` / `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`）。
- **实验参数**：`chunking` 配置、`retrieval` 参数矩阵（`modes`、`top_k`、`expand_*`、`context_max_chars`）、`published_revision` 列表。
- **数据集与评测框架**：数据集名称、上游版本/commit、下载文件 SHA-256 校验和、许可证标识、抽样种子与样本数、Ragas 版本、`rapidfuzz` 距离阈值、可选 LLM 裁判模型与温度。

**许可合规约束**：

- `Apache-2.0`（CRUD-RAG、watsonxDocsQA）、`CC BY-4.0`（Qasper）、`ODC-BY`（MultiHop-RAG）可用于内部评测与附带署名的公开报告。
- 含非商业或禁止演绎条款的数据集（如二期的 FinanceBench 论文条款、InduOCRBench）仅限内部评测，任何对外发布前必须单独复核原始许可条款。

**验证计划与 CI 边界（明确区分夹具/Mock 与真实服务运行）**：

| 验证层次 | 运行方式与外部依赖 | 验证目标 | 是否纳入常规 PR CI |
| --- | --- | --- | --- |
| **离线单测与本地夹具** | `uv run --directory evaluation pytest -m "not live"`；使用静态微缩数据集夹具与本地 Mock HTTP Server | 验证数据集适配器转换、按文档抽样确定性、HTTP 请求/重试/错误处理、`retrieval_trace.jsonl` 到 Ragas `SingleTurnSample` 映射、指标激活降级与报告渲染 | 是（不依赖外网、真实模型或付费 API） |
| **真实本地服务冒烟** | 启动真实 PowerContext Server + Knowledge Base 插件（SQLite/SeekDB/OceanBase）运行小规模抽样配置（如 `watsonx_smoke.yaml` 或小样本 Qasper） | 验证真实 `/uploads`、异步导入轮询、`/retrieve` 响应字段映射与端到端 Ragas 打分打通 | 否（`@pytest.mark.live` / 手动或定时验收） |
| **公开数据集基线运行** | 真实 PowerContext Server + 完整或固定种子抽样的 Qasper / CRUD-RAG，按需接外部裁判模型 | 产出可复现的检索基线报告并指导知识库检索优化 | 否（手动触发或独立基线任务，避免外网抖动与算力/模型费用阻塞 PR） |

# Drawbacks

1. **引入 Ragas 依赖栈与上游 API 演进风险**：Ragas 依赖 `rapidfuzz`、`datasets`、`langchain-core` 等第三方包，且版本迭代较快，可能带来次版本接口变动。通过将其严格隔离在 `evaluation/pyproject.toml` 的 `knowledge-base-rag` 可选依赖组中并锁定兼容版本区间，可避免污染核心包与其它评测套件。
2. **新旧评测目录短暂并存**：一期同时存在 `evaluation/knowledge_base/` 与 `evaluation/knowledge_base_rag/` 两个目录，可能给初次阅读仓库的贡献者造成混淆。通过在各自 `README.md` 明确职责边界，并约定在新套件稳定后发起下线 PR，可将该过渡成本控制在有限窗口内。
3. **非 LLM 字符串距离指标对分片边界敏感**：`NonLLMContextPrecisionWithReference` 与 `NonLLMContextRecall` 基于 `rapidfuzz` 的文本相似度，当一条长证据被切分到两个相邻 chunk，或 Markdown 转换导致空白/格式微调时，可能出现偏低打分。需要结合文档级 `IDBased*` 指标共同解读，并在必要时启用 `LLMContextRecall` 交叉验证。
4. **一期暂不覆盖 PDF / OCR 与生成式回答质量**：受限于当前插件解析注册表与无内置 QA 层的现状，一期结果不能反映扫描件 PDF、复杂表格或回答幻觉率，这些能力延后至二期补齐。
5. **单嵌入模型对英文数据集分数的制约**：知识库插件当前锁定中文优先模型 `BAAI/bge-small-zh-v1.5`，在英文主测集 Qasper 上的向量召回表现会受该模型跨语言能力限制。这属于客观暴露出的产品约束（也是混合检索中 FTS 价值的观察点），解读中英文分数差异时必须显式说明，不能误归因为评测工具缺陷。

# Rationale and alternatives

| 设计决策 | 采用方案 | 考虑过的替代方案 | 放弃替代方案的原因 |
| --- | --- | --- | --- |
| **评测框架** | 基于 Ragas 构建薄适配层，直接复用原生指标 | 自行实现 L1–L4 全链路打分引擎、自定义证据对齐规则、ALCE NLI 与三分类归因框架 | 评测领域已有成熟开源框架，一期自研完整打分体系工程投入高、维护成本大；先用 Ragas 快速建立基线，后续确有 Ragas 无法覆盖的细粒度诊断需求再按需补充 |
| **旧 `evaluation/knowledge_base/` 处置** | 一期先并行保留旧脚本，新建独立的 `evaluation/knowledge_base_rag/`；待新套件稳定后再迁出解析夹具并下线旧 CLI | 在一期直接删除旧脚本并同步改写 6 个解析器单测与 CI 配置 | 同步改造历史测试与 CI 会放大一期 PR 的变更面与回归风险；先做增量落地、验证稳定后再退场更平滑稳妥 |
| **一期英文主数据集** | 选择 Qasper（配 CRUD-RAG 作中文主测，watsonxDocsQA 仅作可选内部冒烟） | 将 watsonxDocsQA 作为英文主评测集 | 如 [Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320) 实测所示，`watsonxDocsQA` 仅 75 题（test 仅 30 题，单题权重 3.33%）、2/3 为早期模型合成且 HF 近 30 天下载仅 397 次，既缺乏统计稳定性也无跨产品共识；Qasper 具备高采用度（2.5 万+ 下载、630 引用）、CC BY-4.0 许可与完整段落/句级证据标注 |
| **一期评测范围** | 聚焦导入、解析、分片、检索与上下文装配，暂不绑死生成模型 | 一期直接端到端接入生成 LLM 与 LLM 裁判 | 知识库当前无原生生成式问答能力；先评估召回与装配质量能以更低成本、更低方差快速暴露检索短板，生成层待需要时再平滑接入同一 Ragas 管线 |
| **被测接口路径** | 全部经由生产 HTTP API（`/uploads` + `/retrieve`）驱动 | 直接调用 Python 内部模块或离线计算向量余弦 | 只有走真实 HTTP 链路才能一并覆盖上传限制、异步导入、分片设置、FTS/jieba、RRF 融合与 `expand_*` 上下文展开 |

**不做这件事的影响**：知识库插件的检索优化（如分词改进、分片策略调整、RRF 权重、链接与章节展开、未来更换多语言嵌入模型或引入重排器）将继续缺乏可量化的公开集回归依据，只能依赖少量人工合成单测凭直觉判断效果。

# Prior art

- **[Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320)**：系统调研了企业文档、多跳、中文与 OCR 公开 RAG 数据集的规模、标注形态、许可与行业采用度，并最终收敛出“复用 Ragas、一期先评检索与装配、精选 1–2 个代表性数据集快速建基线、后续逐步取代旧离线工具”的落地方向。
- **PowerContext 现有体系**：[RFC 2570](2570-knowledge-base.md) 定义了知识库插件的数据模型与 API；`evaluation/memory/longmemeval_v2/`、`evaluation/coding/swebench_pro/` 与 `evaluation/artifact_evolution/` 提供了 `powercontext-eval` 套件组织、可选依赖隔离与可离线重算证据的既有模式。
- **[Ragas](https://docs.ragas.io/)**（[arXiv:2309.15217](https://arxiv.org/abs/2309.15217)）：成熟的 RAG 评测框架，同时提供确定性的非 LLM 检索指标（`IDBasedContextPrecision`、`IDBasedContextRecall`、`NonLLMContextPrecisionWithReference`、`NonLLMContextRecall`）与 LLM 判定指标（`LLMContextPrecisionWithReference`、`LLMContextRecall`、`Faithfulness`、`AnswerAccuracy`、`ResponseRelevancy`）。
- **[OpenViking `benchmark/RAG`](https://github.com/volcengine/OpenViking/tree/main/benchmark/RAG)**：提供了轻量级数据集适配器接口、YAML 驱动配置与按文档抽样的工程参考，且同样采用 Qasper 与 FinanceBench 等公开数据集。
- **[KnowEval](https://github.com/knowflow-ai/KnowEval)**、[ALCE](https://arxiv.org/abs/2305.14627) 与 **[InduOCRBench](https://arxiv.org/abs/2605.00911)**：分别在企业级端到端评测（含拒答三档、置信区间与重复运行噪声底线）、句子级引用核验，以及 OCR 保真度与 RAG 召回损失关联分析上提供了方法论先例，可作为二期扩展参考。

# Unresolved questions

在合入本 RFC 或启动实现前，需确认以下四项细节：

1. **一期首批默认数据集与抽样规模**：确认一期以 **Qasper**（英文）+ **CRUD-RAG**（中文）两套数据集作为首批基线（并将 `watsonxDocsQA` 仅保留为可选快速冒烟配置），同时约定日常开发验证的默认抽样规模（例如每套 100–200 篇文档 / 200–300 题，固定 seed）与完整发布基线的全量口径。
2. **CRUD-RAG 的一期指标组合**：CRUD-RAG 原生侧重中文问答而非逐字证据区间标注，需在实现阶段确认其适配器如何抽取 `reference_context_ids` / `reference_contexts`，以及一期默认仅跑无 LLM 指标，还是为 CRUD-RAG 默认开启 `LLMContextRecall` / `LLMContextPrecisionWithReference`。
3. **上下文装配预算与展开参数扫描**：确认一期默认配置需要对比哪些 `/retrieve` 展开组合（例如基础 chunk 模式 `expand_document=false` 与默认开启 `expand_document=true`、`expand_section`、`expand_links`）以及统一的 `context_max_chars` 截断上限。
4. **旧脚本退场验收门槛**：确认启动旧 `evaluation/knowledge_base/` 下线 PR 的稳定性门槛（例如在 Qasper 与 CRUD-RAG 上连续完成可复现基线运行），以及届时 `legacy.py` 与 `legacy-baseline.json` 是随旧 CLI 移除还是迁入 `tests/knowledge_base/`。

**刻意排除在一期范围之外的后续工作**：

- 下线旧 `evaluation/knowledge_base/` 脚本、迁移解析器回归夹具至 `tests/knowledge_base/` 及清理 `knowledge-base-evaluation` CI 任务（待 `evaluation/knowledge_base_rag/` 稳定后通过独立 PR 推进）。

- 将已实现的 TXT / CSV / DOCX / PPTX / XLSX 解析器接入 `content.py` 注册表，以及实现 PDF 解析器（属于知识库产品能力演进，独立推进，不阻塞一期评测）。
- 在知识库插件内新增生成式问答接口。
- 面向多个外部知识库产品的同场横评编排与官网榜单发布。

# Future possibilities

- **旧离线评测脚本平稳退场**：待 `evaluation/knowledge_base_rag/` 稳定运行后，在独立 PR 中将 `evaluation/knowledge_base/` 的解析器回归夹具与 `score_parse` 迁入 `tests/knowledge_base/`，并下线旧的离线文件级余弦打分脚本与 CI `dry-run` 任务。
- **二期真实企业文档与 OCR 评测**：待 PDF 解析与更多办公文档解析服务合入注册表后，接入 **FinanceBench**（企业年报 PDF 与表格）和 **InduOCRBench**（11 类工业 OCR 挑战场景），评估从 OCR 识别质量到最终检索召回的衰减链路，并按需补充 **LegalBench-RAG** 与 **DuReader-vis**。
- **二期生成侧端到端评测**：在知识库接入生成模型（或通过外部统一生成层拼装回答）后，直接在同一 `SingleTurnSample` 上启用 Ragas 的 `Faithfulness`、`AnswerAccuracy` 与 `ResponseRelevancy`，并利用 Qasper / MultiHop-RAG 的无答案题补齐拒答质量评估。
- **多嵌入模型与重排能力对比**：待知识库解除 `BAAI/bge-small-zh-v1.5` 单模型限制或引入 reranker 后，复用同一套固定语料与查询集，量化多语言嵌入模型、查询改写与重排对中英文召回的真实收益。
- **跨产品横向对比**：在不修改数据集适配器与 Ragas 打分器的前提下，为其他知识库系统提供极薄的 HTTP 适配层，在完全相同的题集、上下文预算与 Ragas 版本下开展公平横评。
