---
title: "RFC 3449：基于公开数据集与标准 IR 指标的知识库 RAG 评测体系"
description: "通过生产 HTTP 接口建立可复现的知识库 RAG 公开数据集基线：一期用标准 IR 指标（ir-measures）零 LLM 成本评估检索与排序，二期在同一批轨迹上接入 Ragas 的 LLM 语义层与生成层，并在一期收尾完成旧离线脚本的退场与解析回归迁移。"
---

- Proposal Name: `knowledge_base_rag_evaluation`
- Start Date: 2026-12-22
- RFC PR: [oceanbase/powercontext#3449](https://github.com/oceanbase/powercontext/pull/3449)
- Tracking Issue: [oceanbase/powercontext#3423](https://github.com/oceanbase/powercontext/issues/3423)

# Summary

本提案基于 [Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320) 的公开数据集调研与评审共识，为 PowerContext 知识库插件（[RFC 2570](2570-knowledge-base.md)）建立一套低工程投入、可复现、可持续运行的公开数据集 RAG 评测体系：

1. **一期两步落地，收官时仅保留单一评测套件**：一期先在独立目录 `evaluation/knowledge_base_rag/` 并行落地新套件，在不触碰旧脚本与历史单测的前提下跑通并稳定基线（**Phase 1A**）；稳定后，以独立清理 PR 作为**一期最后一步（Phase 1B）**，将必要的解析器回归夹具与断言迁入 `tests/knowledge_base/` 并移除旧 `evaluation/knowledge_base/` 离线脚本与 `dry-run` CI 任务，确保一期结束时仓库只需维护一套知识库评测套件。
2. **一期单一主口径：标准 IR 文档定位指标 + 一层内部诊断**：文档定位层（ID 集合与排序）采用信息检索领域公认的标准库 **`ir-measures`** 计算标准 IR 指标（`Recall@K`、`Precision@K`、`MRR@K`、`MAP@K`、`Hit@K`、可选 `NDCG@K`），零 LLM 成本、结果完全确定；证据片段诊断（局部子串匹配）仅作为研发内部观测项，不参与跨产品胜负判定。一期不引入任何 LLM 裁判、模型凭证或 Ragas 依赖。PowerContext 侧只负责数据集适配、生产 HTTP 驱动、轨迹转换与运行清单落盘，不重写任何第三方指标定义。
3. **一期跑通“导入 → 解析 → 分片 → 检索与上下文装配”全链路，出口用标准 IR 指标评估检索质量**：鉴于知识库插件当前尚未提供生成式问答能力，一期全部通过生产 HTTP 接口（`/v1/plugins/knowledge-base/api`）端到端执行，不改动任何生产代码，也不为解析和分片环节另建独立打分体系（仅记录基础的导入失败计数）；真正做量化打分的对象是 `/retrieve` 返回的检索与上下文装配结果，覆盖 `fts` / `vector` / `hybrid` 三种检索模式与上下文展开参数。文档级 IR 指标对分片与展开参数不敏感，这类改动在一期只能通过内部证据片段诊断观测，正式口径留待二期 2A。
4. **一期只用一个符合全库检索前提的公开数据集，二期分两步接入 LLM 评测并扩展数据集与原始 PDF/Office**：一期只适配 **MultiHop-RAG**（英文多文档全库检索，ODC-BY），冒烟测试复用其固定种子小样本配置；先把单数据集的文档级与证据句级两层口径做扎实，中文语料（**CRUD-RAG** 等）与其它数据集作为后续扩展。二期先做 **2A 上下文语义层**（只需外部裁判 LLM，知识库无需改动，启用 Ragas `ContextPrecisionWithReference`、`ContextRecall`、`ContextRelevance`），再做 **2B 生成层**（需知识库先具备生成式问答能力，启用 `Faithfulness`、`AnswerAccuracy`、`AnswerRelevancy`、`NoiseSensitivity`）；二期待 PDF/Office 解析服务合入注册表后直接导入原始文件扩展 **FinanceBench** 与 **InduOCRBench**。

# Motivation

## 当前代码库现状与缺口

知识库插件（`plugins/knowledge-base/`）的产品主体已基本齐备：

- **解析与定位契约**：`parser_contract.py` 提供版本化的 `ParsedDocument` / `ParsedBlock` / `Coverage` 与 9 类定位器；`content.py` 当前在生产注册表 `PARSERS` 中启用了 3 类格式（Markdown `.md`/`.markdown`、HTML `.html`/`.htm`、独立图片 `.jpg`/`.jpeg`/`.png`/`.webp` 走 RapidOCR）。此外，`parse_txt.py`、`parse_csv.py`、`docx.py`、`pptx.py`、`xlsx.py` 5 个模块已实现但尚未接入生产注册表；PDF 解析模块尚未实现（仅在 `knowledge-base-formats` extra 中锁定了 `pypdfium2==5.15.2`）。
- **检索与上下文装配**：`store.py` 与 `service.py` 在 SQLite / SeekDB / OceanBase 上实现了全文检索（SQLite FTS5 `bm25` / OceanBase `MATCH ... AGAINST` + jieba 中文分词）、向量检索（固定嵌入模型 `BAAI/bge-small-zh-v1.5`，revision `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`，512 token 上限）以及 RRF 混合检索；`POST /retrieve` 支持 `mode ∈ {hybrid, fts, vector}`、`limit` 及上下文展开选项（`expand_document`、`expand_section`、`expand_links`、`include_outline`）。
- **测试覆盖**：已有 22 个单元测试文件（`tests/knowledge_base/`）和 10 个端到端测试文件（`tests/e2e/test_knowledge_base*.py`）。

然而，现有的 `evaluation/knowledge_base/` 评测脚本无法反映生产检索链路的真实质量：

- **绕过生产检索路径**：`score_retrieval` 直接读取解析块并离线计算文件级最大余弦相似度，完全没有经过生产 `POST /uploads`、`POST /retrieve`、结构化分片、jieba 分词、全文索引、RRF 融合和上下文展开。
- **语料规模过小且停留在文件级**：仅覆盖 11 份内部合成文件（受限于当前注册表白名单，其中 5 个未注册扩展名在完整模式下甚至无法解析），采用尚未经实测校准的临时阈值（`recall@3=0.90`、`mrr@3=0.70`），且 CI 中的 `knowledge-base-evaluation` 任务只执行 `dry-run`。
- **难以指导检索优化**：面对真实文档语料，团队无法量化 `fts` / `vector` / `hybrid` 各自的召回差异、分片大小与重叠参数的影响、上下文展开带来的收益与噪声，也无法在改动检索算法后给出可信的回归对比。

## 为什么一期只用标准 IR 指标、二期再接 LLM 裁判

RAG 评测的方法论与工具链在社区已经相当成熟，但两类指标的权威来源与成本结构完全不同：

- **文档定位层**（“有没有把对的书找出来、排在第几位”）：这是信息检索领域的标准问题。`Recall@K`、`Precision@K`、`MRR@K`、`MAP@K`、`Hit@K`、`NDCG@K` 有公认数学定义，由 TREC / BEIR 生态通用的中立库 `ir-measures` 产出，不引入任何自定义参数；计算零 LLM 成本、结果完全确定，可以直接进常规 PR CI。指标定义与 MultiHop-RAG 论文报告的 `MRR@10` / `MAP@10` / `Hits@K` 对应（`RR@10` / `AP@10` / `Success@K`），但论文按**证据句**在 chunk 文本中的包含关系判定、我们按**金标文档**判定，粒度与相关性定义不同，因此绝对值不可与论文表格直接对比。
- **上下文语义层与生成层**（“递出去的页面里有没有关键信息、有没有幻觉”）：需要 LLM 裁判才能感知改写、分片边界与装配噪音，Ragas 0.4.x 的主体能力正集中在这里（`ragas.metrics.collections` 提供 `ContextPrecisionWithReference`、`ContextRecall`、`ContextRelevance` 与 `Faithfulness` 等正式指标，通过 `llm_factory` 对接标准模型客户端）。但它同时带来 token 费用、输出波动与凭证管理，不适合作为一期基线与高频回归的默认路径。

因此一期只跑标准 IR 层与零成本内部诊断，把 LLM 语义层与生成层整体放到二期（2A / 2B）。轨迹落盘（`retrieval_trace.jsonl`）保证二期可以对**同一批轨迹**补算语义层与生成层，无需重新导入语料或重跑检索，延迟接入不产生重复成本。

需要显式承认的一期盲区：文档级 IR 指标只看“命中的文档 ID 集合与排序”，因此分片参数、`expand_section` / `expand_document`、`context_max_chars` 这类**上下文装配**改动往往完全不动 IR 分数。一期通过内部证据片段诊断（“承载答案的证据句有没有出现在交付的上下文里”）提供部分可观测性，装配质量的正式口径在二期 2A 由 Ragas 语义层给出。

## 目标与非目标

**目标**：

- 通过知识库真实 HTTP API 驱动“建库 → 配置 → 上传导入 → 检索与装配”，不修改任何生产代码。
- 基于 `ir-measures` 建立可离线重算、可复现的检索质量基线，以 **MultiHop-RAG**（英文多文档全库检索）为基线数据集，覆盖 `fts` / `vector` / `hybrid` 三模式对比，全程零 LLM 成本。
- 先并行建好并跑稳新套件，随后在一期收尾 PR 中完成旧 `evaluation/knowledge_base/` 退场与解析回归迁移，结束一期时仅维护一套评测套件。
- 为二期 2A（Ragas 上下文语义层）、2B（生成层）与基于原始 PDF / Office 文件的解析评测预留清晰扩展边界。

**非目标**：

- 不为评测便利修改 `plugins/knowledge-base/` 的生产逻辑或开放测试专用后门接口。
- 一期不引入任何 LLM 裁判、模型凭证或 Ragas 依赖；LLM 语义层与生成层评测归二期 2A / 2B。
- 一期不引入第二个数据集；中文语料（如 CRUD-RAG）与跨语言基线作为后续扩展。
- 不自建私有指标实现，也不把多个指标强行合成为单一总分；对外横评的主口径只使用公认第三方标准库产出的指标。
- 不使用 LLM 生成的合成数据或人工自建标注集作为主评测基准。
- 不将跨会话记忆或纯长上下文评测（如 `LoCoMo`、`LongMemEval`、`AA-LCR`、`LongBench v2`）混入文档知识库评测（记忆评测继续归属 `evaluation/memory/`）。
- 不将依赖单篇文档上下文的题目（如未做单文档隔离的 Qasper 论文问答）直接拿来做跨文档全库检索。
- 不直接拿第三方博客或论文中不同抽样、不同模型的公开数字拼接跨产品排行榜；跨产品横评必须在同一外部 harness、同一题集、同一预算与同一评分配置下同场复跑。

# Guide-level explanation

## 整体工作流

新评测套件作为 `evaluation/` 下的标准独立子套件（`evaluation/knowledge_base_rag/`）集成到 `powercontext-eval` 环境中，并通过可选依赖组 `knowledge-base-rag` 隔离 `ir-measures`、provider 后端与 `rapidfuzz` 等第三方评测包（一期不含 `ragas`）。评测拆分为 `prepare`、`run`、`score` 三个可独立执行的阶段，使耗时的入库与检索过程与打分过程解耦：

```mermaid
flowchart LR
  D["公开数据集<br/>MultiHop-RAG"] --> P["prepare<br/>下载校验并转为兼容语料"]
  P --> R["run<br/>生产 HTTP 导入与 /retrieve"]
  R --> T["retrieval_trace.jsonl<br/>原始命中块、排序与运行清单"]
  T --> S["score<br/>构造 qrels / run、组装上下文"]
  S --> M["IR 文档定位层<br/>ir-measures 标准指标（零 LLM 成本）"]
  S --> N["证据片段诊断<br/>内部观测（非 LLM）"]
  M --> O["report.json + report.md<br/>分模式对比与明细"]
  N --> O
```

这种两段式落盘（`run` 产出轨迹、`score` 离线打分）意味着：只要保留 `retrieval_trace.jsonl`，团队就可以反复调整指标组合、阈值或上下文预算并重新出报告，无需重新上传语料或重启服务；二期 2A / 2B 的 Ragas 语义层与生成层也直接在同一批轨迹上补算。

## 极简配置、默认值与命令示例

为降低上手成本，配置区分**必填项**与**内置默认值**。运行一次基础检索评测只需极简 YAML（其余参数如 `modes`、`top_k`、分片设置、展开开关与 IR 指标集均自动采用默认值）：

```yaml
# 最小可运行配置（例如 configs/multihop_rag_smoke.yaml）
dataset:
  adapter: multihop_rag
  sample_docs: 30
  seed: 42
server:
  base_url: http://127.0.0.1:8123
```

仅在做参数消融实验时，才需要按需覆盖对应字段（一期配置不含任何 LLM 裁判字段；二期 2A 的裁判配置见参考层 5.3 节）：

```yaml
# 进阶覆盖示例（按需填写，未填项沿用默认值）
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
  metrics: [recall, mrr, map, hit, ndcg]   # 标准 IR 文档定位层，零 LLM 成本
```

开发者按三步运行评测并查看报告：

```bash
# 1. 安装带 knowledge-base-rag 可选依赖的 evaluation 环境
uv sync --project evaluation --extra knowledge-base-rag --locked

# 2. 下载并准备公开数据集（校验文件清单与许可记录）
uv run --project evaluation kb-rag-eval prepare \
  --config evaluation/knowledge_base_rag/configs/multihop_rag.yaml \
  --work-dir .artifacts/kb-eval/multihop_rag

# 3. 驱动运行中的 PowerContext 知识库执行导入与检索，保存原始轨迹
uv run --project evaluation kb-rag-eval run \
  --config evaluation/knowledge_base_rag/configs/multihop_rag.yaml \
  --work-dir .artifacts/kb-eval/multihop_rag

# 4. 使用 ir-measures 对轨迹离线打分并生成 JSON + Markdown 报告（零 LLM 成本）
uv run --project evaluation kb-rag-eval score \
  --work-dir .artifacts/kb-eval/multihop_rag
```

快速冒烟测试无需独立数据集，直接运行同一数据集的小样本配置（`configs/multihop_rag_smoke.yaml`）即可。

## 数据集选型与分期

数据集选型遵循六项原则：

1. **原始任务假设匹配**：全库检索数据集的问题必须**语义自包含**，能在多文档语料库中唯一指向目标文档；不把单篇文档内问答（如未做文档隔离的“What datasets are used?”）直接当作全库检索题目。
2. **预处理轻量且原标注可复用**：语料到当前已注册解析格式的转换尽量无损，原始文档 ID 与证据文本可直接复用，不依赖脆弱的启发式重对齐。
3. **语料与标注完整可下载**：不依赖外部 Mock Search API 或失效外链。
4. **自带权威公开标注**：不使用 LLM 生成的合成集作为主评测。
5. **与阶段解析能力匹配**：一期兼容当前已注册解析器，二期 PDF/Office 直接使用原始文件。
6. **许可清晰且具备行业采用度**。

### 一期数据集（仅 MultiHop-RAG）

| 角色 | 数据集 | 语言与规模 | 标注特点与任务假设 | 许可 | 一期定位 |
| --- | --- | --- | --- | --- | --- |
| **唯一基线** | [MultiHop-RAG](https://github.com/yixuantt/MultiHop-RAG)（COLM 2024） | 英文；609 篇新闻（`corpus.json`）/ 2,556 题（`MultiHopRAG.json`） | 原生面向**全库跨 2–4 篇文档检索**，问题语义自包含；自带 `evidence_list`（每条含 `url`、`title`、`source`、`published_at` 及精确 `fact` 证据句），覆盖 `inference_query` / `comparison_query` / `temporal_query` 与 301 道 `null_query` 无答案题 | ODC-BY | 一期唯一基线数据集：高行业采用度（HF 近 30 天 1.2 万+ 下载、480 引用），同时支撑文档级标准 IR 指标与证据句级诊断；固定种子小样本配置兼作冒烟 |

一期只维护一个适配器（`multihop_rag`）。中文语料（CRUD-RAG 等）与其它数据集作为后续扩展候选，见下表。

### 二期与后续扩展数据集

| 数据集 | 场景与规模 | 许可与发布边界 | 接入前置条件与文件保真要求 |
| --- | --- | --- | --- |
| [CRUD-RAG](https://github.com/IAAR-Shanghai/CRUD_RAG) | 中文新闻全库检索；8 万+ 文档（`80000_docs`）/ QA 等任务 | Apache-2.0 | 后续扩展候选（非一期）：检验 jieba 分词、中文全文检索与 `BAAI/bge-small-zh-v1.5` 向量召回；需先确认 TXT 适配与中文标注提取口径 |
| [FinanceBench](https://github.com/patronus-ai/financebench) | 英文企业年报 PDF；开源 150 题专家复核（全集 10,231 题） | 论文含 CC BY-NC-ND 限制；对外发布前需核查许可 | PDF 解析模块合入并接入 `PARSERS`；**必须直接上传原始 PDF 文件** |
| [InduOCRBench](https://huggingface.co/datasets/qihoo360/InduOCRBench) | 工业级 OCR + RAG；570 份 PDF / 3,402 页 / 2,071 条 RAG QA（11 类复杂版式） | 限定学术与非商业研究；仅限内部评测 | PDF 解析与 OCR 链路就位；**必须直接上传原始 PDF 文件**以完整测试解析与 OCR 失真影响 |
| [LegalBench-RAG](https://github.com/zeroentropy-ai/legalbenchrag) / [DuReader-vis](https://github.com/baidu/DuReader) / 办公文档集 | 英文合同片段检索 / 中文 15.8 万张文档图片 QA / DOCX·XLSX·PPTX 真实文档 | 公开 | 对应格式解析器注册后接入；PDF 与 Office 文档均使用原始文件入库 |

### 明确不纳入全库检索主集的数据集

- **Qasper**（AI2）：原生为**单篇论文内问答**数据集，包含大量依赖特定论文上下文的问题（如“What datasets are used?”、“What is the baseline?”），直接用于跨论文全库检索会导致严重歧义与误导分数。若未来需要评估长文档内部切块与段落召回，须显式限定为按 `path_prefix` 隔离的**单文档内检索**场景，不纳入全库检索基准。
- **watsonxDocsQA**：测试集仅 30 题（单题权重 3.33%）、2/3 为早期模型合成且行业采用度极低；冒烟测试改用一期主数据集的固定种子小样本即可，不单独维护适配器。
- **CRAG / BrowseComp-Plus**：依赖外部 Mock Web/KG 搜索 API 或开放网页多轮搜索，接口形态与本地知识库不匹配。
- **AA-LCR / LongBench v2 / LoCoMo / LongMemEval**：分别面向超长上下文推理或跨会话 Agent 记忆（记忆评测归属 `evaluation/memory/`），不与知识库检索混算。

## 指标与报告解读

一期只有两层指标，且都不需要 LLM：

| 层次 | 计算来源 | 指标 | 用途与公信力 |
| --- | --- | --- | --- |
| **1. 文档定位层（默认，零 LLM 成本）** | **`ir-measures`** 标准库（provider 后端 `pytrec_eval-terrier`） | `Recall@K`、`Precision@K`、`MRR@K`、`MAP@K`、`Hit@K`（`Success@K`）、可选 `NDCG@K` | 一期**唯一主口径**：数学定义公认、无自定义超参；指标定义与 MultiHop-RAG 论文的 `MRR@10` / `MAP@10` / `Hits@K` 对应，但判定对象与粒度不同（见下方解读规则），跨产品横评与发版门禁只引用这一层 |
| **2. 证据片段诊断（默认，零 LLM 成本）** | 内置文本匹配诊断（对交付上下文） | `exact` / `fuzzy` / `missing` 三类计数，主数字为 `exact` | **仅内部研发诊断**：定位“证据句有没有被切丢 / 被装配截断 / 被文本封装改写”，不作为对外跨产品胜负裁判 |

二期的 LLM 层在一期基线稳定后按独立 PR 接入：

| 二期层次 | 计算来源 | 指标 | 前置条件 |
| --- | --- | --- | --- |
| **2A 上下文语义层** | `ragas.metrics.collections` 正式类 | `ContextPrecisionWithReference`、`ContextRecall`、`ContextRelevance` | 只需外部裁判 LLM 与环境变量凭证，知识库无需改动 |
| **2B 生成层** | `ragas.metrics.collections` 正式类 | `Faithfulness`、`AnswerAccuracy`、`AnswerRelevancy`（需 Embedding）、`NoiseSensitivity` | 知识库需先具备生成式问答能力 |

一期报告按 `mode × top_k` 表格展示 IR 指标，**不合并为单一总分**，解读规则如下：

- **IR 层是唯一的门禁与横评口径**：`Recall@K` / `MRR@K` 不允许明显退化；高频迭代与回归只跑这一层（零成本、确定性、可进常规 CI）。
- **IR 层对装配改动不敏感**：只调整分片、`expand_section`、`expand_document` 或 `context_max_chars` 时，文档 ID 命中集合往往完全不变，IR 分数会“纹丝不动”。这类改动在一期只能通过第 2 层内部诊断观测（证据句是否仍出现在交付上下文里），正式口径在二期 2A 由 Ragas 语义层给出；在此之前不要用“IR 分数没变”断言装配改动没有收益。
- **两层并列、不互相替代**：2A 接入后，IR 层与语义层通过 2×2 交叉矩阵解读（IR 低 + 语义低 → 检索引擎问题；IR 高 + 语义低 → 解析 / 分片 / 装配问题；IR 高 + 语义高但 `ContextRelevance` 低 → 装配噪音；IR 低 + 语义高 → 金标或语料重复），该矩阵随二期 2A 启用，一期报告不含语义层。
- **与 MultiHop-RAG 论文口径的关系**：官方评测按“证据句是否整句出现在单个召回 chunk 文本中”判定相关性，并按 chunk 排名计算 `MRR@10` / `MAP@10` / `Hits@4` / `Hits@10`；我们按金标文档判定并按文档首次命中排名计分，因此两层数值不可直接对比。报告可额外输出严格按官方规则计算的“论文协议”对照列（见 5.2），仅用于与论文表格对照。

报告固定记录完整运行清单（数据集版本、许可、抽样种子、分片参数、检索展开开关、嵌入模型版本、`ir-measures` 版本与 provider 后端、诊断匹配算法 / 阈值 / 归一化方式），并在附录列出导入失败与空命中统计、证据片段诊断（三类计数）与低分样例；可选附“论文协议”对照列。

## 对现有贡献者的影响与一期收尾迁移

- **Phase 1A 期间零破坏性变更**：新套件建在 `evaluation/knowledge_base_rag/`，开发与基线验证期间，现有的 `evaluation/knowledge_base/`、依赖它的 6 个解析器单测及 CI `knowledge-base-evaluation` 任务保持不动。
- **Phase 1B 完成单一套件收尾**：新套件稳定产出基线后，在一期最后一步通过独立清理 PR 将必要的解析器夹具与 `score_parse` 迁入 `tests/knowledge_base/`，移除旧 `evaluation/knowledge_base/` 离线脚本与 `dry-run` CI 任务。届时日常解析契约继续通过 `uv run pytest tests/knowledge_base` 守护，仓库中仅保留一套知识库 RAG 评测套件。

# Reference-level explanation

## 1. 一期两步推进与旧 `evaluation/knowledge_base/` 退场计划

当前 `evaluation/knowledge_base/` 被 `tests/knowledge_base/` 下 6 个单测文件引用（`test_docx.py`、`test_docx_renderer.py`、`test_evaluation.py`、`test_pptx.py`、`test_text_csv_parsers.py`、`test_xlsx.py`），并由 `.github/workflows/master.yml` 中的 `knowledge-base-evaluation` 任务调用 `dry-run`。一期拆分为两个有序 PR 里程碑，既避免初期变更耦合，又保证一期收官时只维护单一评测套件：

### Phase 1A：新套件落地与基线稳定

- 现有 `evaluation/knowledge_base/` 全部文件、6 个单测文件的导入路径及 `.github/workflows/master.yml` 中的 `knowledge-base-evaluation` 任务**暂不做改动**。
- 在 `evaluation/knowledge_base_rag/` 落地完整的新套件（一期仅标准 IR 层与内部证据片段诊断，不含 Ragas；只适配 MultiHop-RAG），跑通离线单测以及 MultiHop-RAG 的真实本地服务基线，并在 `.github/ci-paths.toml` 与 `.github/CODEOWNERS` 中补充 `evaluation/knowledge_base_rag/**`。

### Phase 1B：一期最终清理 PR（旧脚本退场）

确认 Phase 1A 稳定产出可复现基线后，立即发起独立清理 PR 收尾一期：

| 现有文件 / 配置 | Phase 1B 处置 | 原因 |
| --- | --- | --- |
| `evaluation/knowledge_base/fixtures.py` | 迁入 `tests/knowledge_base/parser_fixtures.py` | 为解析器单测保留确定性合成夹具与预期标注 |
| `evaluation/knowledge_base/raster_assets.json` | 迁入 `tests/knowledge_base/fixtures/raster_assets.json` | 支撑 OCR 与光栅图片夹具生成 |
| `evaluation/knowledge_base/__main__.py` 中的 `score_parse`、`text_similarity`、`matches_locator` | 迁入 `tests/knowledge_base/parser_scoring.py` | 保留 `test_docx.py`、`test_xlsx.py`、`test_text_csv_parsers.py`、`test_evaluation.py` 的逐块契约断言 |
| `evaluation/knowledge_base/__main__.py` 中的 `score_retrieval`、`dry-run` CLI、`manifest.json`、`dependencies.json` | 移除 | 离线文件级余弦打分与临时阈值已由新套件取代；依赖锁定由根目录 `uv.lock` 统一管理 |
| `evaluation/knowledge_base/legacy.py`、`legacy-baseline.json` | 清理前确认去留（见 Unresolved questions） | 仅用于历史解析器输出哈希对照 |
| `.github/workflows/master.yml` 中的 `knowledge-base-evaluation` 任务 | 移除（保留 `knowledge-base` 单测与 E2E 任务） | 原任务仅运行旧 CLI `dry-run`，不再具备独立门禁价值 |

## 2. 包结构、配置默认值与依赖隔离

新套件按照 `evaluation/README.md` 的约定组织为 `powercontext-eval` 下的独立子包，位于 `evaluation/knowledge_base_rag/`：

```text
evaluation/knowledge_base_rag/
├── README.md
├── configs/
│   ├── multihop_rag.yaml
│   └── multihop_rag_smoke.yaml
├── src/powercontext_eval_knowledge_base_rag/
│   ├── __init__.py
│   ├── cli.py                # kb-rag-eval: prepare / run / score
│   ├── config.py             # Pydantic 配置契约与默认值
│   ├── models.py             # CorpusDocument / EvalQuestion / RetrievalTrace / RunManifest
│   ├── adapters/
│   │   ├── base.py           # DatasetAdapter 协议与确定性抽样工具
│   │   └── multihop_rag.py   # 一期唯一适配器（后续扩展再新增 crud_rag.py 等）
│   ├── client.py             # 生产 Knowledge Base HTTP 客户端
│   ├── pipeline.py           # prepare / ingest / retrieve 编排
│   ├── ir_eval.py            # qrels / run 构造与 ir-measures 指标计算（含空命中与导入失败口径）
│   ├── evidence_diagnostics.py  # 零 LLM 成本证据片段诊断（内部）
│   ├── ragas_eval.py         # 二期 2A / 2B 引入：Ragas 0.4.x collections 指标封装、llm_factory 与上下文组装
│   └── reporting.py          # JSON + Markdown 报告渲染
└── tests/
    ├── test_adapters.py
    ├── test_client.py
    ├── test_ir_eval.py
    ├── test_ragas_eval.py    # 二期 2A / 2B 引入
    └── test_reporting.py
```

### 配置暴露边界与默认值

| 配置分组 | 必填字段 | 可选字段与内置默认值 |
| --- | --- | --- |
| `dataset` | `adapter`（一期仅 `multihop_rag`） | `split`（适配器默认）、`sample_docs`（默认全量或配置指定）、`seed`（`42`）、`cache_dir` |
| `server` | `base_url` | `api_prefix`（`/v1/plugins/knowledge-base/api`）、`api_key_env`（可选，默认无鉴权头）、`timeout_seconds`（`120`） |
| `knowledge_base` | 无 | `chunking`（默认沿用服务端默认设置；显式指定时调用 `PATCH /settings`） |
| `retrieval` | 无 | `modes`（`[fts, vector, hybrid]`）、`top_k`（`[3, 5, 10]`）、`expand_document`（`true`）、`expand_section`（`false`）、`expand_links`（`0`）、`context_max_chars`（`null`，不截断） |
| `ir` | 无 | `metrics`（默认 `[recall, precision, mrr, map, hit]`，可选 `ndcg`）、`cutoffs`（默认沿用 `retrieval.top_k`） |
| `evidence_diagnostics` | 无 | `enabled`（`true`）、`threshold`（`0.85`）、`algorithm`（默认空白归一化局部子串匹配）；仅内部观测，不进入对外横评 |
| `ragas`（二期 2A / 2B 引入） | 无 | `metrics`（默认按标注自动启用语义层）、`llm_metrics_enabled`（`false`）、`evaluator_llm`（见下）；一期不读取该分组 |

一期配置**不含任何 LLM 裁判、Provider 或模型凭证字段**；`server.api_key_env` 仅用于知识库 HTTP 鉴权，与评测裁判凭证无关。

### 二期（2A / 2B）LLM 裁判的 Provider 与凭证规范

二期开启 `ragas.llm_metrics_enabled: true`（2A 语义层或 2B 生成层）时，模型选择、Provider 与凭证处理遵循 Ragas 与本仓库 `evaluation/` 既有惯例（参考 `evaluation/memory/longmemeval_v2/`）：

- **复用 Ragas `llm_factory` 与标准客户端**：`evaluator_llm` 接受 `provider`（默认 `openai-compatible`）、`model`、`base_url`（可选，默认读取标准环境变量如 `OPENAI_BASE_URL`）、`temperature`（默认锁定 `0`）与 `timeout_seconds`，内部通过标准官方 SDK 客户端初始化后传入 `ragas.llms.llm_factory(model, client=...)`，避免自造 HTTP 推理封装。
- **凭证严禁入配置与产物**：API Key 仅从环境变量读取（默认读取对应 Provider 的标准变量如 `OPENAI_API_KEY`，也支持通过 `api_key_env` 指定自定义变量名），校验层拒绝在 YAML 中直接出现明文 `api_key` 字段，且所有密钥绝不写入 `retrieval_trace.jsonl`、`report.json` 或日志。

### 依赖隔离

在 `evaluation/pyproject.toml` 中新增：

- `[project.scripts]`：`kb-rag-eval = "powercontext_eval_knowledge_base_rag.cli:main"`
- `[project.optional-dependencies]`（一期）：`knowledge-base-rag = ["ir-measures>=0.4,<0.5", "pytrec_eval-terrier", "rapidfuzz>=3,<4", "httpx>=0.28,<1", "pyyaml>=6,<7"]`。`ir-measures` 自身不计算指标，必须搭配 provider 后端（默认 `pytrec_eval-terrier`）；精确兼容版本区间在实现 PR 中结合 `evaluation/uv.lock` 锁定。
- `[project.optional-dependencies]`（二期 2A / 2B）：新增独立 extra（如 `knowledge-base-rag-llm = ["ragas>=0.4,<0.5"]`），与一期 extra 解耦，避免一期基线被 LLM 依赖与凭证要求污染。
- `[tool.hatch.build.targets.wheel]`、`[tool.ty.src]`、`[tool.pytest.ini_options]` 加入 `knowledge_base_rag` 子包路径；依赖 `ir-measures` 的测试在未安装该 extra 时跳过，需要真实网络/服务的用例一律标记 `@pytest.mark.live`。

根目录 `pyproject.toml` 与生产包 `powercontext` **不引入任何 `ir-measures`、`pytrec_eval-terrier` 或 `ragas` 依赖**。

## 3. 统一数据集适配器契约

所有公开数据集通过统一的 `DatasetAdapter` 协议归一化为标准结构：

```python
class CorpusDocument(BaseModel):
    doc_id: str                 # 数据集内稳定逻辑文档 ID（如 MultiHop-RAG 规范化 URL 哈希）
    relative_path: str          # 归一化相对路径（如 "news/doc_0001.md"），符合插件上传校验
    content_bytes: bytes        # 原始或最小转换后的文档字节流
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

### 数据集适配、标注复用与格式保真

`plugins/knowledge-base/pc_knowledge_base/content.py` 当前在 `PARSERS` 中注册了 `.md` / `.markdown`、`.html` / `.htm` 与 `.jpg` / `.jpeg` / `.png` / `.webp`。数据集适配须遵守以下保真规则，避免预处理引入评测偏差：

1. **最小预处理与原标注复用**：优先选用无需复杂清洗的数据集，保持上游文档 ID 与证据文本原样复用，不在适配阶段对问题文本或金标证据做重写。
2. **显式记录格式转换影响**：当因当前注册表限制做轻量格式封装时，须确认转换不破坏原始段落与句子边界，并在适配器文档中记录潜在影响。
3. **二期 PDF / Office 强制使用原始文件**：二期接入 `FinanceBench`、`InduOCRBench` 以及 DOCX/XLSX/PPTX 等办公文档数据集时，**必须直接上传原始未转换文件**以端到端检验知识库的真实解析、表格提取与 OCR 链路，严禁在评测侧预先转换为 Markdown 绕过解析器。

| 数据集 | 原始格式与标注字段 | 入库文件格式 | 适配与保真说明 |
| --- | --- | --- | --- |
| **MultiHop-RAG**（一期唯一） | `corpus.json`（`title`、`body`、`url`、`source`、`published_at`）+ `MultiHopRAG.json`（`query`、`answer`、`question_type`、`evidence_list[].url` & `fact`） | `.md` | 仅将 `title` 渲染为一级标题并原样保留 `body` 正文，不做段落改写；`url` 直接映射为 `doc_id`，`evidence_list[].fact` 直接复用为 `reference_contexts` |
| **CRUD-RAG**（后续扩展） | `80000_docs` 纯文本 `.txt` 中文新闻 + QA 标注集（单文档/多文档 QA） | `.md`（待 `TXT_ADAPTER` 注册后切回 `.txt`） | 保持正文逐字不变，仅使用 `.md` 扩展名通过当前白名单，避免人为插入合成标题；原始文档 ID 与参考段落/答案直接复用 |
| **FinanceBench / InduOCRBench / Office**（二期） | 原始 `.pdf` / `.docx` / `.xlsx` / `.pptx` | **保持原始文件格式** | 依赖对应解析器合入并注册到 `PARSERS`，不做外部格式预转换 |

### 确定性抽样与无答案题处理

- **按文档分组抽样**：冒烟与基线配置允许设置 `sample_docs` 与固定 `seed`（MultiHop-RAG 全量 609 篇，冒烟取固定种子小样本）。抽样时必须保证选中题目的**全部 `reference_doc_ids`** 连同固定比例的背景干扰文档一并入库，杜绝“题目在评测集、部分金标文档缺失”的构造失真。
- **无答案题隔离**：当 `has_answer == False`（如 MultiHop-RAG 的 `null_query`）时，其 `reference_doc_ids` 与 `reference_contexts` 为空。构造打分输入前即将其物理剥离至独立切片 `unanswerable_slice`，**不进入任何正向指标聚合**；否则标准 IR 库会因缺少 qrels 将其判为未标注查询，而二期的 Ragas LLM 指标在缺少参考答案时可能产生 `NaN`/空值。无答案切片单独统计命中数与最高分分布，用于观察拒答场景；这与 MultiHop-RAG 官方评测跳过 `null_query` 的做法一致。注意与空命中区分：`has_answer == True` 但检索返回空的题目**不剥离**，按 0 分计入主指标分母（见 5.1）。

## 4. 生产 HTTP 执行契约与上下文装配映射

评测客户端只通过公开 HTTP API（默认前缀 `/v1/plugins/knowledge-base/api`）与运行中的 PowerContext Server 交互，支持配置认证头（通过环境变量注入），不直连插件内部数据库或 Python 模块。

### 执行步骤与调用路由

| 阶段 | HTTP 路由 | 契约要求 |
| --- | --- | --- |
| 1. 准备空间 | `GET /me/default-space` 或 `POST /spaces` | 获取或创建评测专用空间，不污染用户业务知识库 |
| 2. 建库 | `POST /knowledge-bases` | 每次运行（或按配置指纹复用）创建独立 `scope_id`，绑定固定 `space_scope_id` |
| 3. 固定分片配置 | `PATCH /scopes/{scope_id}/settings` | 仅当配置显式覆盖 `chunking` 时调用，写入参数并记录返回的 `version`（未覆盖时读取 `GET /settings` 记入清单） |
| 4. 上传文档 | `POST /scopes/{scope_id}/uploads` | 以二进制方式逐篇上传（单文件校验 ≤ 16 MB），使用基于 `(dataset_fingerprint, doc_id)` 派生的确定性 `idempotency_key` 与 `relative_path`，记录 `doc_id ↔ (relative_path, document_id, request_id)` 映射表 |
| 5. 轮询导入完成 | `GET /scopes/{scope_id}/imports/{request_id}` | 轮询直至终态（`completed` 或失败）；记录每篇文档的 `published_revision` 与失败原因。若部分文档失败，不静默丢弃，写入 `ingest_failures` 并在报告中显式标注受影响的 `query_id` |
| 6. 执行检索 | `POST /scopes/{scope_id}/retrieve` | 遍历 `modes × top_k` 笛卡尔积，按配置传入 `expand_document`、`expand_section`、`expand_links`、`include_outline`，记录原始 `hits`、服务端耗时与上下文组装结果 |

### 从 `/retrieve` 响应构造 IR run 与上下文列表

`POST /scopes/{scope_id}/retrieve` 返回排序后的 `hits` 列表。轨迹转换器按以下确定性规则构造每个查询的两种输入：

- **文档级 `run`（供 `ir-measures`）**：按命中排序遍历 `hits`，将每条命中的 `document_id`（或 `relative_path`）通过入库映射表反查为数据集逻辑 `doc_id`，按首次出现顺序去重，形成 `{query_id: {doc_id: rank_score}}`。同一篇文档命中多个 chunk 只在其首次出现的位置计一次（标准 IR 的文档级相关性按文档计一次，且保留最佳排名）。同时构造 `qrels`：`has_answer == True` 的题目以 `reference_doc_ids` 构造二值相关性（`1`）；`null_query` 不进入 `qrels` 与 `run`；可答题但没有任何命中的题目保留在 `qrels` 中、在 `run` 中无条目，按 0 分计入（见 5.1）。
- **上下文列表（供证据片段诊断与二期 Ragas）**：保留每条命中的最终交付文本（包含 chunk 正文以及启用 `expand_document` / `expand_section` / `expand_links` 后附加的展开上下文），按配置的可选 `context_max_chars` 预算顺序截断或组装。一期用它运行证据片段诊断（观测“承载答案的证据句是否仍在交付上下文里”，匹配对象与三类计数见 5.2）；可选的“论文协议”对照列按 chunk 粒度对单条命中文本做整句包含判定；二期 2A 在同一列表上计算 Ragas `ContextRecall` 与 `ContextPrecisionWithReference`，从而直接量化“关闭展开 vs 开启展开”或不同 `context_max_chars` 对上下文装配的净影响。
- **元数据与溯源留存**：`retrieval_trace.jsonl` 逐行记录 `query_id`、`mode`、`top_k`、`latency_ms`、原始 `hits`（含 `chunk_id`、`document_id`、`score`、`source_locator`）、构造后的 `retrieved_context_ids` / `retrieved_contexts` 以及 `gold_docs_ingested` 布尔状态。

## 5. 指标计算与打分契约

`score` 子命令读取 `retrieval_trace.jsonl` 与数据集 `EvalQuestion`，按 `(mode, top_k)` 分组：

### 5.1 文档定位层：`ir-measures` 标准 IR 指标（一期唯一主口径，零 LLM 成本）

使用 `ir_measures` 的 `calc_aggregate` / `calc` 计算，调用形态与标准 TREC/BEIR 口径一致（provider 后端默认 `pytrec_eval-terrier`）：

```python
import ir_measures
from ir_measures import R, P, RR, AP, Success, nDCG

MEASURES = [R@k, P@k, RR@k, AP@k, Success@k, nDCG@k]  # k 取自 retrieval.top_k
result = ir_measures.calc_aggregate(MEASURES, qrels, run)
```

- **指标集**：`Recall@K`（`R@K`）、`Precision@K`（`P@K`）、`MRR@K`（`RR@K`）、`MAP@K`（`AP@K`）、`Hit@K`（`Success@K`），可选 `NDCG@K`。`K` 与 `retrieval.top_k` 保持一致，因此一个 `mode × top_k` 组合产出一组对应的 `@K` 指标。
- **为何用它替代 Ragas 的旧 `IDBased*`**：`ir-measures` 的指标是标准数学定义，不做自定义阈值或自定义重排逻辑；`RR@K` 与 `AP@K`/`nDCG@K` 是排名敏感的（`IDBased*` 实际只做集合交集，不感知排名）。`RR@10` / `AP@10` / `Success@K` 与 MultiHop-RAG 论文报告的 `MRR@10` / `MAP@10` / `Hits@K` 定义对应，但论文按证据句在 chunk 文本中的包含关系、我们按金标文档判定，绝对值不可直接对比（对照列见 5.2）。
- **分布与样本数**：除均值外，报告保留逐题分数分布与样本数（`ir_measures.evaluator(...).calc(run).per_query`），便于定位低分题。
- **无答案题**：`null_query` 不进入 `qrels`/`run`，在 `unanswerable_slice` 中另行统计。
- **可答题空命中必须记 0 并留在分母**：当 `has_answer == True` 但该题在 `run` 中没有任何命中（`/retrieve` 返回 `hits=[]`）时，该题仍保留在 `qrels` 中，各项 IR 指标记 `0` 并计入主指标均值分母；不得跳过、不得记 `NaN`、不得从 `per_query` 中消失。报告额外给出 `empty_result_queries` 计数与占比，便于定位（常见成因：分词/FTS 查询为空、向量检索失败、`scope` 选错、导入未完成、过滤条件）。离线单测必须包含“可答题 + 空命中”夹具并断言该行为，把 provider 对缺失查询的处理显式钉住，而不是依赖默认实现。
- **导入失败不掩盖**：金标文档导入失败时，该题在 `qrels` 中仍保留金标，但 `run` 里不会有对应命中，因此自然记为 0 分（反映端到端真实失分）；报告同时给出 `ingest_failed_queries` 计数与“剔除导入失败后的检索分”供排障定位。

### 5.2 证据片段诊断（内部，零 LLM 成本）

当数据集提供非空 `reference_contexts`（一期即 MultiHop-RAG 的 `evidence_list[].fact`）时，运行轻量级文本诊断项，回答“承载答案的证据句是否出现在**最终交付的上下文**里”：

- **匹配对象是交付上下文**：对轨迹中的 `retrieved_contexts`（已含 `expand_document` / `expand_section` / `expand_links` 的展开结果与 `context_max_chars` 预算）做匹配，而不是单个 chunk；**不在评测侧拼接或重建文本**，装配类对照通过生产参数扫描（分片、`expand_*`、`context_max_chars`）完成。
- **按三类计数，主数字用 `exact`**：对每条金标证据句与每条交付上下文先做空白归一化，再判定——`exact`（证据句作为连续子串完整出现，主诊断数字）、`fuzzy`（未完整出现但 `rapidfuzz.fuzz.partial_ratio` ≥ 阈值，默认 `0.85`，通常指向解析 / 文本封装如标点、MD 包裹、OCR）、`missing`（文档已召回但交付上下文里找不到，通常指向分片边界、截断或展开参数）。
- **空上下文记 0 命中**：可答题但 `retrieved_contexts` 为空时，该题证据句命中率记 `0` 并计入分母，不跳过。
- **明确不作为跨产品主口径**：该诊断依赖匹配算法与阈值的经验选择，且仅衡量字面证据覆盖，不感知语义改写；对外比较与发版门禁只引用 5.1。
- **它是一期观测装配改动的唯一手段**：分片与 `expand_*` / `context_max_chars` 改动通常不动 IR 分数，因此这类实验在一期只能看本诊断项；正式口径在二期 2A。
- **可选“论文协议”对照列**：严格按 MultiHop-RAG 官方规则再算一列——证据句与召回 chunk 文本均去除空格与换行后，要求证据句作为连续子串出现在**单个** chunk 内，并按 chunk 排名计算 `MRR@10` / `MAP@10` / `Hits@4` / `Hits@10`；该列仅用于与论文 Table 5 对照。需注明两处口径差异：论文正文称 `Hit@K` 为“出现在 top-K 的证据比例”，官方脚本实际按“至少命中一条的查询比例”计算；论文正文称 `MAP@K` 为“平均检索精度”，脚本实际按金标句数归一化并只在有新命中的 rank 上累加。该列对分片边界敏感（证据句被切开即判未命中），不作为我们的诊断主数字。
- 若某子集不含参考证据文本，则自动跳过该组并标明 `evidence_coverage = 0%`。

### 5.3 二期 2A：Ragas 0.4.x `ragas.metrics.collections` 上下文语义层（需 LLM 裁判）

二期 2A 在同一批轨迹上追加语义层，只需外部裁判 LLM，知识库无需改动。Ragas 0.4.x 的新指标全部位于 `ragas.metrics.collections`，采用异步 `ascore(...)` 接口，没有 `evaluate()` 包装：

| Ragas 指标类 | 输入 | 说明 |
| --- | --- | --- |
| `ContextPrecisionWithReference` | `user_input`, `reference`, `retrieved_contexts` | 逐条判定召回上下文对参考答案是否有用，按 Average Precision 汇总（排名敏感） |
| `ContextRecall` | `user_input`, `retrieved_contexts`, `reference` | 把参考答案拆成原子陈述，统计能归因到召回上下文的比例 |
| `ContextRelevance` | `user_input`, `retrieved_contexts` | 双裁判评估上下文信噪比，**不需要参考答案**，适合 `expand_*` 消融与无金标场景 |

- **激活条件**：仅当二期配置 `llm_metrics_enabled: true`、通过环境变量提供裁判凭证且存在 `reference` 时启用；`ContextRelevance` 只需要 `user_input` 与 `retrieved_contexts`，可在无参考答案子集上运行。
- **调用方式**：通过 `ragas.llms.llm_factory(model, client=...)` 构造裁判 LLM，实例化指标类后调用 `await metric.ascore(...)`。默认温度 `0`，将 Provider、模型标识、Ragas 版本写入报告头部；支持 `--repeats 2` 重复打分以观察裁判噪声区间。
- **空上下文不调用裁判**：`retrieved_contexts` 为空时直接记 `0` 并计入分母，同时计入 `empty_result_queries`；任何指标都不得产出 `NaN` 或被静默丢弃。
- **注意**：Ragas 0.4.x 的 `collections` 指标对象与旧 `evaluate()` 不兼容，本套件不调用旧 `evaluate()`，也不导入 `ragas.metrics` 下的旧类。
- **离线重算**：与 IR 层一样，语义层只读取 `retrieval_trace.jsonl` 中保存的 `retrieved_contexts`，不触发重新检索。

### 5.4 二期 2B：Ragas 生成层（需知识库具备生成式问答能力）

在知识库接入生成模型（或通过外部统一生成层拼装回答）后，于同一份轨迹上启用 `Faithfulness`、`AnswerAccuracy`、`AnswerRelevancy`（需 Embedding）与 `NoiseSensitivity`，并利用 MultiHop-RAG 的 `null_query` 无答案题补齐拒答质量评估。2B 的输入契约（`response` 字段来源、生成模型与预算记录）待二期立项时确定。

### 5.5 指标激活与降级规则

1. **文档级 IR 指标（默认启用）**：只要题目存在非空 `reference_context_ids` 且 `has_answer == True`，按 5.1 计算标准 IR 指标。
2. **证据片段诊断（按标注自动启用，内部诊断）**：当数据集提供非空 `reference_contexts` 时计算，按 `exact` / `fuzzy` / `missing` 三类计数；若缺失则跳过并在报告中标明 `evidence_coverage = 0%`。
3. **可答题空命中不降级**：空命中题目保留在主指标分母中记 `0`（见 5.1 / 5.2），不得跳过或记 `NaN`。
4. **导入失败不掩盖**：若某道题的金标文档存在 `ingest_failures`，该题默认记为 0 分参与主统计（反映端到端真实失分），同时在报告中额外给出 `ingest_failed_queries` 计数与“剔除导入失败后的检索分”供排障定位。
5. **二期 LLM 层显式开启**：2A / 2B 仅在二期配置显式开启且凭证可用时计算（见 5.3 / 5.4）；一期不存在该路径。

## 6. 报告格式、复现性清单、许可合规与验证计划

每次 `score` 运行同时产出机读的 `report.json` 与人读的 `report.md`：

- **机读报告（`report.json`）**：包含顶层 `schema`（`powercontext.kb-rag-eval-report/v1`）、`manifest`（完整运行清单，不含任何密钥）、`ingest_summary`（文档总数、成功数、`ingest_failures` 列表及受影响 `query_id`）、`metrics_by_config`（按 `(mode, top_k)` 分组的 IR 指标均值、样本数与逐题分布）、`evidence_diagnostics`（内部诊断项：`exact` / `fuzzy` / `missing` 三类计数与 `evidence_coverage`）、可选 `paper_protocol`（严格按 MultiHop-RAG 官方规则的对照列）、`empty_result_queries`（可答题空命中的 `query_id`、计数与占比）、`unanswerable_slice`（无答案题命中数与分数分布）以及 `per_query`（逐题得分、延迟与 `gold_docs_ingested` 标记）。
- **人读报告（`report.md`）**：头部汇总运行清单与数据许可声明；主体按 `mode × top_k` 表格展示文档定位层 IR 指标（不合并单一总分）；附录列出导入失败统计、空命中统计、证据片段诊断（三类计数）与最低分样例表，便于直接排障；可选附“论文协议”对照列。

`manifest` 必须固定记录以下复现性字段：

- **系统信息**：仓库 git commit、目标数据库后端（SQLite / SeekDB / OceanBase）、知识库插件版本、嵌入模型名称与 revision（当前固定为 `BAAI/bge-small-zh-v1.5` / `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`）。
- **实验参数**：实际生效的 `chunking` 配置、`retrieval` 参数矩阵（`modes`、`top_k`、`expand_*`、`context_max_chars`）、`published_revision` 列表。
- **数据集与评测框架**：数据集名称、上游版本/commit、下载文件 SHA-256 校验和、许可证标识、抽样种子与样本数、`ir-measures` 版本与 provider 后端标识、指标定义列表（`R@K` / `P@K` / `RR@K` / `AP@K` / `Success@K` / 可选 `nDCG@K`）、证据诊断的匹配算法、阈值、空白归一化方式与三类计数口径；若启用论文协议对照列，额外记录其规则来源（官方 `retrieval_evaluate.py` 的 commit）。二期 2A / 2B 接入后追加 Ragas 版本与可选 LLM 裁判 Provider/模型/温度（不记录密钥值）。

**许可合规约束**：

- `ODC-BY`（MultiHop-RAG，一期唯一数据集）可用于内部评测与附带署名的公开报告；后续扩展的 `Apache-2.0`（CRUD-RAG）同样可用于内部评测与署名发布。
- 含非商业或禁止演绎条款的数据集（如二期的 FinanceBench 论文条款、InduOCRBench）仅限内部评测，任何对外发布前必须单独复核原始许可条款。

**验证计划与 CI 边界（明确区分夹具/Mock 与真实服务运行）**：

| 验证层次 | 运行方式与外部依赖 | 验证目标 | 是否纳入常规 PR CI |
| --- | --- | --- | --- |
| **离线单测与本地夹具** | `uv run --directory evaluation pytest -m "not live"`；使用静态微缩数据集夹具与本地 Mock HTTP Server | 验证数据集适配器转换、按文档抽样确定性、最小 YAML 默认值解析、HTTP 请求/重试/错误处理、`retrieval_trace.jsonl` 到 IR `run`/`qrels` 的映射、可答题空命中与导入失败记 0 的口径、证据句诊断的三类计数、指标激活降级与报告渲染 | 是（不依赖外网、真实模型或付费 API） |
| **真实本地服务冒烟** | 启动真实 PowerContext Server + Knowledge Base 插件（SQLite/SeekDB/OceanBase）运行主数据集固定种子小样本配置（`multihop_rag_smoke.yaml`） | 验证真实 `/uploads`、异步导入轮询、`/retrieve` 响应字段映射与端到端 IR 打分打通 | 否（`@pytest.mark.live` / 手动或定时验收） |
| **公开数据集基线运行** | 真实 PowerContext Server + MultiHop-RAG 完整或固定种子基线配置 | 产出可复现的检索基线报告并指导知识库检索优化 | 否（手动触发或独立基线任务，避免外网抖动与算力阻塞 PR） |

# Drawbacks

1. **引入 `ir-measures` 依赖栈与 provider 后端**：`ir-measures` 自身不计算指标，必须搭配 provider 后端（如 `pytrec_eval-terrier`），且两者都在持续演进。通过将其严格隔离在 `evaluation/pyproject.toml` 的 `knowledge-base-rag` 可选依赖组中并锁定兼容版本区间，可避免污染核心包与其它评测套件；本套件只依赖稳定、公开的 API 面（`ir_measures.calc_aggregate` 与 `evaluator(...).calc(run).per_query`）。二期引入 `ragas` 时同样走独立 extra，把 0.4.x 的 API 演进风险挡在一期之外。
2. **Phase 1A 期间两个目录短暂并存**：在 Phase 1A 建基线到 Phase 1B 清理完成的过渡窗口内，仓库同时存在 `evaluation/knowledge_base/` 与 `evaluation/knowledge_base_rag/`；通过在 README 中明确边界并在 Phase 1B 收尾移除旧脚本，可将过渡成本控制在最小窗口内。
3. **一期无法量化上下文装配收益**：文档级 IR 指标只看命中的文档 ID 集合与排序，分片参数、`expand_section` / `expand_document`、`context_max_chars` 的改动往往完全不改变 IR 分数。一期只能依靠内部证据片段诊断提供部分可观测性，装配质量的正式口径要等二期 2A；在此之前不要用“IR 分数不变”断言装配改动没有收益。
4. **证据片段诊断对分片边界与文本封装敏感**：内部诊断项基于局部字符串匹配，当一条长证据被切分到两个相邻 chunk，或文本封装导致空白微调时，可能出现偏低打分。它只作为内部研发观测项，不用于对外比较；需结合文档级标准 IR 指标解读，二期 2A 接入后再与 Ragas `ContextRecall` 交叉验证。
5. **一期暂不覆盖 PDF / OCR 与生成式回答质量**：受限于当前插件解析注册表与无内置 QA 层的现状，一期结果不能反映扫描件 PDF、复杂表格或回答幻觉率，这些能力延后至二期使用原始文件与 2A / 2B 补齐。
6. **单嵌入模型对英文数据集分数的制约**：知识库插件当前锁定中文优先模型 `BAAI/bge-small-zh-v1.5`，而一期唯一数据集 MultiHop-RAG 是英文，向量召回表现会受该模型跨语言能力限制。这属于客观暴露出的产品约束（也是混合检索中 FTS 价值的观察点），解读分数时必须显式说明，不能误归因为评测工具缺陷。
7. **二期 LLM 层带来成本与波动**：2A / 2B 的 Ragas `collections` 指标依赖外部裁判模型，存在 token 费用与输出波动；因此它们整体放在二期并显式开启，一期基线与日常回归只跑零成本、确定性的标准 IR 层。
8. **一期只覆盖英文单数据集**：中文分词（jieba）、中文全文检索与中文向量召回的表现不在一期基线内；CRUD-RAG 等中文数据集作为后续扩展，接入时需重新确认抽样规模与标注提取口径。
9. **证据句级诊断与论文口径不可直接对比**：官方按“证据句整句出现在单个 chunk 内”判定并按 chunk 排名计分，我们按金标文档判定并按文档首次命中排名计分，两层数值不可互相印证；需要对比时只能启用可选的“论文协议”对照列（见 5.2）。

# Rationale and alternatives

| 设计决策 | 采用方案 | 考虑过的替代方案 | 放弃替代方案的原因 |
| --- | --- | --- | --- |
| **文档定位层指标来源** | 使用 **`ir-measures`** 标准 IR 库（provider 后端 `pytrec_eval-terrier`）计算 `R@K`、`P@K`、`RR@K`、`AP@K`、`Success@K`（可选 `nDCG@K`） | （1）继续使用 Ragas 旧版 `IDBasedContextPrecision` / `IDBasedContextRecall`；（2）在 PowerContext 仓库里自建 `BaseMetric` 薄实现 | 方案（1）在 0.4.x 已弃用且无 `collections` 对应物；其复用的 `IDBasedContextPrecision/Recall` 只做集合交集，不感知排名，甚至与 0.4.x 的 `evaluate()` 互斥。（2）自建指标与自定义阈值在跨产品横评中缺乏公信力，也无法与 MultiHop-RAG 论文的 `MRR@10` / `MAP@10` / `Hits@K` 定义对应。`ir-measures` 是 TREC / BEIR 生态公认标准，数学定义透明、无自定义参数 |
| **证据片段匹配** | 对**交付上下文**做文本匹配，按 `exact` / `fuzzy` / `missing` 三类计数，主数字用 `exact`；`fuzzy` 用空白归一化 `rapidfuzz.fuzz.partial_ratio`（默认阈值 `0.85`），仅作内部观测 | （1）使用整串编辑距离（Levenshtein / Jaro-Winkler）；（2）完全不提供任何零成本证据匹配；（3）直接采用官方“单 chunk 内整句精确包含”作为主诊断数字 | 方案（1）中的整串距离会被长 chunk / `expand_document=true` 系统性稀释：1,200–5,000 字符上下文下真实命中与无关文本的分数几乎不可区分（如 Jaro-Winkler 0.512 vs 0.495）。方案（3）对分片边界敏感（证据句被切开即判未命中），而我们的分片比论文的 256-token 切分更细，会系统性偏低；因此官方规则只作为可选“论文协议”对照列，主诊断数字用 `exact` 并单独统计 `fuzzy` / `missing` 以便定位原因。分类计数而非单一命中率，是为了让报告能区分“解析 / 封装”与“分片 / 装配”两类失败 |
| **一期是否引入 LLM 裁判** | 一期零 LLM：只跑标准 IR 层与内部诊断；LLM 语义层与生成层整体放到二期 2A / 2B | （1）一期即显式开启 Ragas 语义层；（2）一期自建 LLM 裁判 | 方案（1）（2）都会把 token 费用、输出波动、凭证管理与外部模型可用性带进一期基线与高频回归，使其难以进常规 CI、也难以复现；轨迹落盘后二期可对同一批轨迹补算，延迟接入不产生重复成本 |
| **上下文语义层来源（二期 2A）** | Ragas 0.4.x `ragas.metrics.collections`（`ContextPrecisionWithReference`、`ContextRecall`、`ContextRelevance`；2B 再加 `Faithfulness`、`AnswerAccuracy`、`NoiseSensitivity`、`AnswerRelevancy`） | （1）旧版 `LLMContextPrecisionWithReference` / `LLMContextRecall` / `ResponseRelevancy` + `evaluate()`；（2）自建裁判 prompt | 方案（1）的旧类均已弃用、与 `collections` 新指标不兼容，且 `ResponseRelevancy` 已更名为 `AnswerRelevancy`；方案（2）重复造轮子且失去行业公认口径。`collections` 是 Ragas 官方主线，`llm_factory` 也已统一 |
| **评测框架** | 一期单层标准 IR 库（`ir-measures`）+ 内部诊断，二期在同一批轨迹上叠加 Ragas `collections`，全程不合并总分 | 自行实现 L1–L4 全链路打分引擎、自定义证据对齐规则与私有模型客户端 | 评测领域已有成熟开源框架，自研完整打分体系工程投入高、维护成本大；标准库组合已覆盖文档定位（一期）与上下文语义（二期）两层，缺失的细粒度诊断再按需补充 |
| **旧 `evaluation/knowledge_base/` 处置** | 一期拆为两步：Phase 1A 并行新建跑稳，Phase 1B 作为一期最后一步通过独立 PR 迁出解析夹具并下线旧脚本 | （1）首 PR 同步删除旧脚本并改写 6 个单测与 CI；（2）把旧脚本无限期拖到一期之外 | 方案（1）将新套件搭建与历史测试迁移耦合，放大变更风险；方案（2）导致长期双轨维护。两步都在一期收口兼顾了低风险与单一维护面 |
| **一期数据集** | 只用 **MultiHop-RAG**（英文多文档全库检索，ODC-BY），冒烟复用固定种子子集 | （1）一期同时维护 **CRUD-RAG** 中文主测；（2）将 **Qasper** 直接用作全库检索主集；（3）额外维护 **watsonxDocsQA** 冒烟适配器 | 方案（1）会把一期范围从“单数据集、两层口径”扩到双数据集，而中文语料还依赖 TXT 适配与中文标注提取口径的额外确认；先把单数据集做扎实更符合一期目标，中文覆盖留作后续扩展。Qasper 原生是单篇论文问答，含大量依赖特定论文的歧义问题（如“What datasets are used?”），直接用于跨论文全库检索会误导结果；`watsonxDocsQA` 测试集仅 30 题且 2/3 为合成题，用主数据集的小样本做冒烟即可避免多维护一套适配器 |
| **二期 PDF / Office 语料形态** | 直接上传原始 `.pdf` / `.docx` / `.xlsx` / `.pptx` 文件 | 在评测适配器内预先将 PDF 转为 Markdown 再上传 | 预转换会绕过知识库自身的解析与 OCR 链路，无法测出真实导入质量 |
| **一期评测范围** | 全链路走生产 HTTP 接口，在 `/retrieve` 出口用标准 IR 层评估召回与排序，装配改动仅作内部诊断观测，暂不绑死生成模型 | 一期直接端到端接入生成 LLM 与 LLM 裁判，或仅做离线余弦打分 | 知识库当前无原生生成式问答能力，而离线余弦无法覆盖上传、分片、jieba/FTS、RRF 融合与 `expand_*` 上下文展开 |

**不做这件事的影响**：知识库插件的检索优化（如分词改进、分片策略调整、RRF 权重、链接与章节展开、未来更换多语言嵌入模型或引入重排器）将继续缺乏可量化的公开集回归依据，只能依赖少量人工合成单测凭直觉判断效果。

# Prior art

- **[Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320)**：系统调研了企业文档、多跳、中文与 OCR 公开 RAG 数据集的规模、标注形态、许可与行业采用度，确立了复用成熟评测工具、一期先评检索与装配、精选少量代表性公开数据集建基线的方向。
- **PowerContext 现有体系**：[RFC 2570](2570-knowledge-base.md) 定义了知识库插件的数据模型与 API；`evaluation/memory/longmemeval_v2/`、`evaluation/coding/swebench_pro/` 与 `evaluation/artifact_evolution/` 提供了 `powercontext-eval` 套件组织、环境变量凭证管理、可选依赖隔离与可离线重算证据的既有模式。
- **[Ragas](https://docs.ragas.io/)**（[arXiv:2309.15217](https://arxiv.org/abs/2309.15217)，二期 2A / 2B 使用）：成熟的 RAG 评测框架；0.4.x 主线在 `ragas.metrics.collections` 提供 `ContextPrecisionWithReference`、`ContextRecall`、`ContextRelevance`、`Faithfulness`、`AnswerAccuracy`、`NoiseSensitivity`、`AnswerRelevancy` 等 LLM 判定指标（异步 `ascore` 接口）与 `llm_factory` 模型接入方式。原 `IDBasedContextPrecision` / `IDBasedContextRecall`、`NonLLMContextPrecisionWithReference` / `NonLLMContextRecall` 已在 `ragas.metrics` 中标记弃用并在 v1.0 移除，且 `collections` 中无直接等价物。
- **[ir-measures](https://github.com/terrierteam/ir_measures)**（一期使用）：面向 TREC / BEIR 生态的标准信息检索评测库，提供 `R@K`、`P@K`、`RR@K`、`AP@K`、`Success@K`、`nDCG@K` 等公认定义的指标计算（需搭配 `pytrec_eval-terrier` 等 provider 后端），指标定义与 MultiHop-RAG 等数据集的 IR 评测口径对应。
- **[MultiHop-RAG](https://arxiv.org/abs/2401.15391)**（[官方评测脚本](https://github.com/yixuantt/MultiHop-RAG/blob/main/retrieval_evaluate.py)）：一期基线数据集；论文报告 `MRR@10` / `MAP@10` / `Hits@10` / `Hits@4`，官方脚本按“证据句整句出现在单个召回 chunk 文本中”判定相关性并按 chunk 排名计分，与本文档级口径不同，因此仅作对照参考（见 5.2 的论文协议对照列）。
- **[OpenViking `benchmark/RAG`](https://github.com/volcengine/OpenViking/tree/main/benchmark/RAG)**：提供了轻量级数据集适配器接口、YAML 驱动配置与按文档抽样的工程参考。
- **[KnowEval](https://github.com/knowflow-ai/KnowEval)**、[ALCE](https://arxiv.org/abs/2305.14627) 与 **[InduOCRBench](https://arxiv.org/abs/2605.00911)**：分别在企业级端到端评测（含拒答三档、置信区间与重复运行噪声底线）、句子级引用核验，以及 OCR 保真度与 RAG 召回损失关联分析上提供了方法论先例，可作为二期扩展参考。

# Unresolved questions

在启动实现前，以下三项细节需在评审或 [Issue #3423](https://github.com/oceanbase/powercontext/issues/3423) 的任务拆解中确认：

1. **MultiHop-RAG 的一期抽样规模与切片口径**：确认一期默认跑全量 609 篇语料还是固定种子子集（冒烟建议 20–30 篇文档 + 对应题目，基线建议全量），以及 `null_query` 切片与 `unanswerable_slice` 的统计字段是否需要补充。一期指标集已固定为标准 IR 层加内部证据片段诊断，无需再确认是否引入 LLM 裁判。
2. **一期是否默认附带装配消融扫描**：文档级 IR 指标对 `expand_*` 与 `context_max_chars` 不敏感，因此一期默认只跑单组装配配置，装配改动通过内部证据片段诊断观测；需确认是否在基线配置中额外附带 `expand_document=false` vs `true` 的对照（仅用于内部诊断），还是完全留给进阶 YAML 按需开启。
3. **旧解析器哈希基线的去留**：在 Phase 1B 清理旧 `evaluation/knowledge_base/` 时，确认 `legacy.py` 与 `legacy-baseline.json` 是否仍有回归价值需要迁入 `tests/knowledge_base/`，还是可以随旧 CLI 一并移除。

**刻意排除在一期范围之外的后续工作**：

- 二期 2A（Ragas 上下文语义层）与 2B（生成层）的 LLM 评测接入，在一期基线稳定后按独立 PR 推进。
- 中文与跨语言数据集扩展（如 CRUD-RAG）的适配器与基线，待一期单数据集基线稳定后按独立 PR 推进。
- 将已实现的 TXT / CSV / DOCX / PPTX / XLSX 解析器接入 `content.py` 注册表，以及实现 PDF 解析器（属于知识库产品能力演进，独立推进，不阻塞一期评测）。
- 在知识库插件内新增生成式问答接口。
- 面向多个外部知识库产品的同场横评编排与官网榜单发布。

# Future possibilities

- **二期 2A：Ragas 上下文语义层**（只需裁判 LLM，知识库无需改动）：在一期稳定基线之上，对同一批 `retrieval_trace.jsonl` 启用 Ragas `ContextPrecisionWithReference`、`ContextRecall`、`ContextRelevance`，并启用 IR 层与语义层的 2×2 交叉诊断矩阵，正式量化分片与上下文装配的收益与噪音代价。
- **二期 2B：生成侧端到端评测**（需知识库具备生成式问答能力）：在同一份轨迹上启用 `Faithfulness`、`AnswerAccuracy`、`AnswerRelevancy`（需 Embedding）与 `NoiseSensitivity`，并利用 MultiHop-RAG 的 `null_query` 无答案题补齐拒答质量评估。
- **中文与跨语言数据集扩展**：在单数据集基线稳定后接入 **CRUD-RAG**（中文新闻全库检索）等数据集，检验 jieba 分词、中文全文检索与中文向量召回，并复用同一套文档级与证据句级口径。
- **二期原始 PDF / Office 与 OCR 评测**：待 PDF 与办公文档解析服务合入注册表后，直接上传原始文件接入 **FinanceBench**（企业年报 PDF 与表格）和 **InduOCRBench**（11 类工业 OCR 挑战场景），量化从解析/OCR 失真到最终检索召回的衰减链路，并按需补充 **LegalBench-RAG** 与 **DuReader-vis**。
- **单文档内长文切块检索专项**：若需专门评估长文档内部切块与段落召回，可在遵循原始任务假设的前提下引入 **Qasper**，严格按 `path_prefix` 隔离至单篇论文范围内检索，不与全库检索混算。
- **多嵌入模型与重排能力对比**：待知识库解除 `BAAI/bge-small-zh-v1.5` 单模型限制或引入 reranker 后，复用同一套固定语料与查询集，量化多语言嵌入模型、查询改写与重排对中英文召回的真实收益。
- **跨产品横向对比**：在不修改数据集适配器、IR run 构造与 Ragas 打分器的前提下，为其他知识库系统提供极薄的 HTTP 适配层，在完全相同的题集、上下文预算、`ir-measures` 版本与 Ragas 版本下开展公平横评。
