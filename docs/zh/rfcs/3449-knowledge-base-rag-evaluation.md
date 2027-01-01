---
title: "RFC 3449：基于公开数据集的知识库 RAG 两阶段评测体系"
description: "通过生产 HTTP 接口建立可复现的知识库 RAG 两阶段公开数据集基线：阶段一（non-LLM 检索实验）用标准 IR 指标（ir-measures）与证据句诊断零 LLM 成本评估检索与排序，阶段二（with-LLM 生成实验）在同一批检索轨迹上接入固定外部生成模型与 Ragas 裁判评估端到端问答、拒答与忠实度，并在阶段一收尾完成旧离线脚本退场与解析回归迁移。"
---

- Proposal Name: `knowledge_base_rag_evaluation`
- Start Date: 2026-12-22
- RFC PR: [oceanbase/powercontext#3449](https://github.com/oceanbase/powercontext/pull/3449)
- Tracking Issue: [oceanbase/powercontext#3423](https://github.com/oceanbase/powercontext/issues/3423)

# Summary

本提案基于 [Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320) 的公开数据集调研与评审共识，为 PowerContext 知识库插件（[RFC 2570](2570-knowledge-base.md)）建立一套低工程投入、可复现、可持续运行的公开数据集 RAG 评测体系：

1. **阶段一两步落地，收官时仅保留单一评测套件**：阶段一先在独立目录 `evaluation/knowledge_base_rag/` 并行落地新套件，在不触碰旧脚本与历史单测的前提下跑通并稳定基线（**Phase 1A**）；稳定后，以独立清理 PR 作为**阶段一最后一步（Phase 1B）**，将必要的解析器回归夹具与断言迁入 `tests/knowledge_base/` 并移除旧 `evaluation/knowledge_base/` 离线脚本与 `dry-run` CI 任务，确保阶段一结束时仓库只需维护一套知识库评测套件。
2. **评测分为清晰的两阶段——阶段一“non-LLM 检索实验”与阶段二“with-LLM 生成实验”**：
   - **阶段一（non-LLM 检索实验）**：文档定位层采用信息检索领域公认的标准库 **`ir-measures`** 计算标准 IR 指标（`Recall@K`、`Precision@K`、`MRR@K`、`MAP@K`、`Hit@K`、可选 `NDCG@K`），零 LLM 成本、结果完全确定；证据片段诊断（交付上下文上的局部子串匹配）仅作为研发内部观测项，不参与跨产品胜负判定。阶段一不引入任何 LLM、模型凭证或 Ragas 依赖。PowerContext 侧只负责数据集适配、生产 HTTP 驱动、轨迹转换与运行清单落盘，不重写任何第三方指标定义。
   - **阶段二（with-LLM 生成实验）**：复用阶段一落盘的 `retrieval_trace.jsonl`，由评测侧调用**固定外部生成 LLM** 读取 `/retrieve` 交付上下文生成完整回答（无需等待知识库插件内置 QA 接口，可独立跑通），再由外部裁判 LLM 基于 Ragas 0.4.x `ragas.metrics.collections` 评估 **`AnswerAccuracy`**（含无答案题拒答准确率）与 **`Faithfulness`**；上下文语义层（`ContextRelevance`、`ContextPrecisionWithReference`、`ContextRecall`）作为阶段二的可选辅助诊断，按数据集标注特征按需启用。
3. **阶段一跑通“导入 → 解析 → 分片 → 检索与上下文装配”全链路，不改动任何生产代码**：全部通过生产 HTTP 接口（`/v1/plugins/knowledge-base/api`）端到端执行，不为解析和分片环节另建独立打分体系（仅记录基础的导入失败计数）；真正做量化打分的对象是 `/retrieve` 返回的检索与上下文装配结果，覆盖 `fts` / `vector` / `hybrid` 三种检索模式与上下文展开参数。文档级 IR 指标对分片与展开参数不敏感，这类改动在阶段一通过内部证据片段诊断观测，在阶段二通过生成实验效果与可选 `ContextRelevance` 量化。
4. **阶段一采用中英双基线（MultiHop-RAG + DuReader-retrieval），覆盖英文多文档检索与中文检索器专项，并按数据集分轨报告；后续扩展中文生成与原始 PDF/Office**：
   - **英文多文档主基线（MultiHop-RAG，ODC-BY）**：609 篇新闻 / 2,556 题，经实证 `url` 与逐字 `fact` 100% 对齐，同时自带跨文档推理 `answer` 与 301 道 `null_query` 无答案题，自然贯通阶段一（non-LLM 检索实验）与阶段二（with-LLM 生成实验）。
   - **中文检索基线（DuReader-retrieval / MTEB `DuRetrieval`）**：提供标准中文 `corpus` / `queries` / `relevance` 表，用于阶段一专项检验 jieba 中文分词、中文全文检索、`BAAI/bge-small-zh-v1.5` 向量召回与 RRF 混合排序；由于全量语料达 100,001 条短段落，阶段一默认采用固定种子抽样与锁定背景负样本池规模（不参与阶段二生成实验），且两个数据集按各自任务与语言分别报告，**严禁合并总分**。
   - **后续扩展**：中文数据集 **CRUD-RAG** 经实证缺少稳定的 `corpus-to-qrels` 文档映射，不作为标准 IR 基准，明确归位为后续中文生成实验（with-LLM）候选；待 PDF/Office 解析服务合入注册表后，再直接导入原始文件扩展 **FinanceBench** 与 **InduOCRBench**。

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

## 为什么拆分为“non-LLM 检索实验”与“with-LLM 生成实验”两阶段

RAG 评测的方法论与工具链在社区已经相当成熟，但检索实验与生成实验的权威来源、成本结构与归因目标截然不同：

- **阶段一：non-LLM 检索实验（“有没有把对的文档和证据找出来、排在第几位”）**：这是信息检索领域的标准问题。`Recall@K`、`Precision@K`、`MRR@K`、`MAP@K`、`Hit@K`、`NDCG@K` 有公认数学定义，由 TREC / BEIR 生态通用的中立库 `ir-measures` 产出，不引入任何自定义参数；配合交付上下文上的零 LLM 证据句诊断，全程零 token 费用、结果完全确定，可以直接进常规 PR CI 与高频检索调优。指标定义与 MultiHop-RAG 论文报告的 `MRR@10` / `MAP@10` / `Hits@K` 对应（`RR@10` / `AP@10` / `Success@K`），但论文按**证据句**在单个 chunk 文本中的包含关系判定、我们按**金标文档**判定，粒度与相关性定义不同，因此绝对值不可与论文表格直接对比。
- **阶段二：with-LLM 生成实验（“把检索交付的上下文喂给固定模型后，能不能答对、能不能在无证据时拒答、有没有幻觉”）**：仅靠检索指标无法衡量最终问答准确率、跨文档综合推理、无答案拒答和上下文装配噪音。评测侧通过**固定外部生成 LLM** 读取 `/retrieve` 交付上下文生成回答（无需等待知识库插件内置 QA 接口），再使用 Ragas 0.4.x `ragas.metrics.collections`（通过 `llm_factory` 对接标准模型客户端）计算 **`AnswerAccuracy`** 与 **`Faithfulness`**，并按需叠加可选上下文语义诊断（如 `ContextRelevance`）。由于该阶段引入生成与裁判 token 费用、输出波动与凭证管理，适合作为低频端到端验收与版本对比，而不作为日常回归默认路径。

轨迹落盘（`retrieval_trace.jsonl`）把两阶段彻底解耦：阶段二直接读取阶段一保存的 `retrieved_contexts` 开展生成与裁判打分，无需重新导入语料或重跑检索，也不产生重复成本。若未来知识库插件内置生成式问答接口，阶段二只需将回答来源从外部固定生成模型切换为插件内置输出即可复用同一套评分链路。

需要显式承认的阶段一盲区：文档级 IR 指标只看“命中的文档 ID 集合与排序”，因此分片参数、`expand_section` / `expand_document`、`context_max_chars` 这类**上下文装配**改动往往完全不动 IR 分数。阶段一通过内部证据片段诊断（“承载答案的证据句有没有出现在交付的上下文里”）提供部分可观测性；装配对最终回答质量与信噪比的净影响在阶段二通过生成实验指标与可选 `ContextRelevance` 正式量化。

## 目标与非目标

**目标**：

- 通过知识库真实 HTTP API 驱动“建库 → 配置 → 上传导入 → 检索与装配”，不修改任何生产代码。
- **阶段一（non-LLM 检索实验）**：基于 `ir-measures` 与内部证据句诊断，在 **MultiHop-RAG**（英文多文档）与 **DuReader-retrieval**（中文检索，固定种子抽样 + 锁定背景池）上建立可离线重算、可复现的零 LLM 检索质量基线，覆盖 `fts` / `vector` / `hybrid` 三模式对比并按数据集独立报告。
- 先并行建好并跑稳新套件，随后在阶段一收尾 PR 中完成旧 `evaluation/knowledge_base/` 退场与解析回归迁移，结束阶段一时仅维护一套评测套件。
- **阶段二（with-LLM 生成实验）**：在同一批 `retrieval_trace.jsonl` 上接入固定外部生成 LLM 与 Ragas 裁判，完成端到端回答准确率（含 `null_query` 拒答）与忠实度评估，并为可选上下文语义诊断、中文生成扩展（CRUD-RAG）与原始 PDF/Office 评测预留清晰边界。

**非目标**：

- 不为评测便利修改 `plugins/knowledge-base/` 的生产逻辑或开放测试专用后门接口。
- 阶段一不引入任何 LLM（生成或裁判）、模型凭证或 Ragas 依赖；所有 with-LLM 实验统一归属阶段二。
- 阶段一不将不同语言与粒度的数据集分数合并为单一总分，也不直接用全量 10 万条 DuReader-retrieval 语料硬灌日常回归；中文生成语料（CRUD-RAG）与 PDF/Office 数据集作为后续扩展。
- 不自建私有指标实现，也不把多个指标强行合成为单一总分；对外横评的主口径只使用公认第三方标准库产出的指标。
- 不使用 LLM 生成的合成数据或人工自建标注集作为主评测基准。
- 不将跨会话记忆或纯长上下文评测（如 `LoCoMo`、`LongMemEval`、`AA-LCR`、`LongBench v2`）混入文档知识库评测（记忆评测继续归属 `evaluation/memory/`）。
- 不将依赖单篇文档上下文的题目（如未做单文档隔离的 Qasper 论文问答）直接拿来做跨文档全库检索。
- 不直接拿第三方博客或论文中不同抽样、不同模型的公开数字拼接跨产品排行榜；跨产品横评必须在同一外部 harness、同一题集、同一预算与同一评分配置下同场复跑。

# Guide-level explanation

## 整体工作流

新评测套件作为 `evaluation/` 下的标准独立子套件（`evaluation/knowledge_base_rag/`）集成到 `powercontext-eval` 环境中，并通过可选依赖组 `knowledge-base-rag` 隔离 `ir-measures`、provider 后端与 `rapidfuzz` 等第三方评测包（阶段一不含 `ragas` 与任何 LLM 客户端）。评测拆分为 `prepare`、`run`、`score`（阶段一）以及复用同一轨迹的 `generate` / LLM `score`（阶段二），使耗时的入库与检索过程与打分、生成过程解耦：

```mermaid
flowchart LR
  D["公开数据集<br/>MultiHop-RAG（英）<br/>DuReader-retrieval（中）"] --> P["prepare<br/>下载校验并转为兼容语料"]
  P --> R["run<br/>生产 HTTP 导入与 /retrieve"]
  R --> T["retrieval_trace.jsonl<br/>原始命中块、交付上下文与运行清单"]
  T --> S1["阶段一：non-LLM 检索评测<br/>ir-measures 标准 IR + 证据句诊断（按标注）"]
  T --> G2["阶段二：with-LLM 生成评测<br/>固定外部 LLM 生成回答 + Ragas 裁判<br/>（MultiHop-RAG：AnswerAccuracy / 拒答 / Faithfulness）"]
  S1 --> O["report.json + report.md<br/>按数据集分轨对比、诊断与明细"]
  G2 --> O
```

这种以 `retrieval_trace.jsonl` 为边界的两阶段解耦意味着：只要保留轨迹文件，团队就可以反复调整 IR 指标、上下文预算并离线重算，阶段二的 with-LLM 生成实验也直接在同一批轨迹上运行，无需重新上传语料或重启服务。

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

仅在做参数消融实验时，才需要按需覆盖对应字段（阶段一配置不含任何 LLM 生成或裁判字段；阶段二的生成与裁判配置见参考层 5.3 节）：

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

快速冒烟测试无需独立数据集，直接运行阶段一数据集的固定种子小样本配置（`configs/multihop_rag_smoke.yaml`、`configs/dureader_retrieval_smoke.yaml`）即可。

## 数据集选型与分期

数据集选型遵循六项原则：

1. **原始任务假设匹配**：全库检索数据集的问题必须**语义自包含**，能在多文档语料库中唯一指向目标文档；不把单篇文档内问答（如未做文档隔离的“What datasets are used?”）直接当作全库检索题目。
2. **预处理轻量且原标注可复用**：语料到当前已注册解析格式的转换尽量无损，原始文档 ID 与证据文本可直接复用，不依赖脆弱的启发式重对齐。
3. **语料与标注完整可下载**：不依赖外部 Mock Search API 或失效外链。
4. **自带权威公开标注**：不使用 LLM 生成的合成集作为主评测。
5. **与阶段解析能力匹配**：阶段一兼容当前已注册解析器，阶段二 PDF/Office 直接使用原始文件。
6. **许可清晰且具备行业采用度**。

### 阶段一数据集（中英双基线：MultiHop-RAG + DuReader-retrieval）

| 角色 | 数据集 | 语言与规模 | 标注特点与实证特征 | 许可 | 评测定位 |
| --- | --- | --- | --- | --- | --- |
| **英文多文档主基线** | [MultiHop-RAG](https://github.com/yixuantt/MultiHop-RAG)（COLM 2024） | 英文；609 篇新闻（`corpus.json`）/ 2,556 题（`MultiHopRAG.json`，含 2,255 道可答题与 301 道 `null_query`） | 原生面向**全库跨 2–4 篇文档检索**，问题语义自包含；实证核验 `corpus.json` 609 条 `url` 100% 唯一、6,084 条 `evidence_list[].url` 100% 匹配语料、`evidence_list[].fact` 100% 为对应正文 `body` 的精确逐字子串（长度中位数 161 字符、P90 257 字符、最长 538 字符）；`answer` 高度精简（可答题中 59.6% 为 `Yes`/`No`、79.6% 为单词、99.5% ≤ 3 词），`null_query` 固定为 `"Insufficient information."` | ODC-BY | 阶段一（non-LLM 检索实验）英文主基线，固定种子小样本配置兼作冒烟；同时天然衔接阶段二（with-LLM 生成实验），覆盖跨文档问答准确率、`null_query` 拒答与忠实度评估 |
| **中文检索基线** | [DuReader-retrieval](https://aclanthology.org/2022.emnlp-main.357/)（[MTEB `DuRetrieval`](https://huggingface.co/datasets/mteb/DuRetrieval)，revision `8d9b3d6a6a62b7fd2d4df0821d612366dc52d14e`） | 中文；`dev` split 含 100,001 条段落（`corpus`）/ 2,000 题（`queries`）/ 9,839 条相关性标注（`default`） | 提供标准 `(_id, text, title)` 与 `(query-id, corpus-id, score)` 相关性表，可直接构造标准 IR `qrels`；实证语料为 150–400 字搜索引擎短段落（`title` 多为空），**不含参考答案与证据句标注** | 数据卡未显式声明开源许可（原 DuReader 多限学术/非商业研究）；对外发布前须核查，默认限内部评测 | 阶段一（non-LLM 检索实验）中文基线：专项检验 jieba 分词、中文 FTS、`BAAI/bge-small-zh-v1.5` 向量召回与 RRF 排序；因全量 10 万条经 HTTP 逐篇导入与单锁 CPU Embedding 耗时过高，默认采用**固定种子 query 抽样 + 锁定背景负样本池规模**；不参与证据句诊断与阶段二生成实验 |

阶段一维护两个独立适配器（`multihop_rag`、`dureader_retrieval`），按数据集分轨报告，**不合并中英文总分**。中文生成语料（CRUD-RAG）与 PDF/Office 数据集作为阶段二及后续扩展候选，见下表。

### 阶段二与后续扩展数据集

| 数据集 | 场景与规模 | 许可与发布边界 | 定位与接入前置条件 |
| --- | --- | --- | --- |
| [CRUD-RAG](https://github.com/IAAR-Shanghai/CRUD_RAG) | 中文新闻端到端 RAG；8 万+ 文档（`80000_docs`）/ 单文档与多文档 QA 等任务 | Apache-2.0 | **归位后续中文生成实验（with-LLM）候选，不作为标准文档级 IR 基准**：经官方数据包与上游 Issue（#34、#33、#30、#21、#7）核验，QA 参考新闻 `news1`–`news3` 与 `80000_docs` 几乎不精确匹配、2doc/3doc 缺 URL 且含少量构建错误，缺少稳定的 `corpus-to-qrels` 映射；接入前需明确任务子集、固定语料与异常样本规则，发挥其完整中文参考答案在端到端问答与语义评估上的优势 |
| [FinanceBench](https://github.com/patronus-ai/financebench) | 英文企业年报 PDF；开源 150 题专家复核（全集 10,231 题） | 论文含 CC BY-NC-ND 限制；对外发布前需核查许可 | PDF 解析模块合入并接入 `PARSERS`；**必须直接上传原始 PDF 文件**；完整参考答案适合阶段二生成与语义召回评测 |
| [InduOCRBench](https://huggingface.co/datasets/qihoo360/InduOCRBench) | 工业级 OCR + RAG；570 份 PDF / 3,402 页 / 2,071 条 RAG QA（11 类复杂版式） | 限定学术与非商业研究；仅限内部评测 | PDF 解析与 OCR 链路就位；**必须直接上传原始 PDF 文件**以完整测试解析与 OCR 失真影响 |
| [LegalBench-RAG](https://github.com/zeroentropy-ai/legalbenchrag) / [DuReader-vis](https://github.com/baidu/DuReader) / 办公文档集 | 英文合同片段检索 / 中文 15.8 万张文档图片 QA / DOCX·XLSX·PPTX 真实文档 | 公开 | 对应格式解析器注册后接入；PDF 与 Office 文档均使用原始文件入库 |

### 明确不纳入全库检索主集的数据集

- **Qasper**（AI2）：原生为**单篇论文内问答**数据集，包含大量依赖特定论文上下文的问题（如“What datasets are used?”、“What is the baseline?”），直接用于跨论文全库检索会导致严重歧义与误导分数。若未来需要评估长文档内部切块与段落召回，须显式限定为按 `path_prefix` 隔离的**单文档内检索**场景，不纳入全库检索基准。
- **watsonxDocsQA**：测试集仅 30 题（单题权重 3.33%）、2/3 为早期模型合成且行业采用度极低；冒烟测试改用阶段一主数据集的固定种子小样本即可，不单独维护适配器。
- **CRAG / BrowseComp-Plus**：依赖外部 Mock Web/KG 搜索 API 或开放网页多轮搜索，接口形态与本地知识库不匹配。
- **AA-LCR / LongBench v2 / LoCoMo / LongMemEval**：分别面向超长上下文推理或跨会话 Agent 记忆（记忆评测归属 `evaluation/memory/`），不与知识库检索混算。

## 指标与报告解读

两阶段评测各有一套明确主口径，不跨层混算：

### 阶段一：non-LLM 检索实验（默认启用，零 LLM 成本）

| 层次 | 计算来源 | 指标 | 用途与公信力 |
| --- | --- | --- | --- |
| **1. 文档定位层（主口径）** | **`ir-measures`** 标准库（provider 后端 `pytrec_eval-terrier`） | `Recall@K`、`Precision@K`、`MRR@K`、`MAP@K`、`Hit@K`（`Success@K`）、可选 `NDCG@K` | 阶段一**唯一主口径**：数学定义公认、无自定义超参；指标定义与 MultiHop-RAG 论文的 `MRR@10` / `MAP@10` / `Hits@K` 对应，但判定对象与粒度不同（见下方解读规则），跨产品横评与发版门禁只引用这一层 |
| **2. 证据片段诊断（内部观测）** | 内置文本匹配诊断（对交付上下文） | `exact` / `fuzzy` / `missing` 三类计数，主数字为 `exact` | **仅内部研发诊断**：基于 MultiHop-RAG 100% 逐字原句的 `fact` 标注，定位“证据句有没有被切丢 / 被装配截断 / 被文本封装改写”，不作为对外跨产品胜负裁判 |

### 阶段二：with-LLM 生成实验（复用同一批轨迹，阶段一稳定后按独立 PR 接入）

| 层次 | 计算来源 | 指标 | 定位与前置条件 |
| --- | --- | --- | --- |
| **生成问答主层** | 评测侧固定外部生成 LLM + `ragas.metrics.collections` 裁判 | **`AnswerAccuracy`**（含 `null_query` 拒答准确率）、**`Faithfulness`**；可选 `AnswerRelevancy`（需 Embedding）；`NoiseSensitivity` 仅适用于带完整长参考答案的数据集 | **阶段二主口径**：无需等待知识库内置 QA 接口，直接读取 `retrieval_trace.jsonl` 中交付上下文生成“简要依据 + 最终结论”的完整回答并评分（详见 5.3） |
| **可选上下文语义诊断** | `ragas.metrics.collections` 裁判 | `ContextRelevance`（无需参考答案，推荐用于 `expand_*` 信噪比消融）；`ContextPrecisionWithReference`、`ContextRecall`（按数据集标注特征启用，见 5.4） | **阶段二可选补充**：无需生成回答即可单独观察装配信噪比与语义覆盖 |

阶段一报告按数据集分轨呈现 `mode × top_k` IR 指标表格（MultiHop-RAG 与 DuReader-retrieval 独立列示），**不跨数据集或跨指标合并为单一总分**，解读规则如下：

- **IR 层是阶段一唯一的门禁与横评口径**：`Recall@K` / `MRR@K` 不允许明显退化；高频迭代与回归只跑这一层（零成本、确定性、可进常规 CI）。在 DuReader-retrieval 上跨版本对比时，必须保证抽样种子与背景负样本池规模完全一致（池子规模变化会直接移动绝对分数）。
- **IR 层对装配改动不敏感**：只调整分片、`expand_section`、`expand_document` 或 `context_max_chars` 时，文档 ID 命中集合往往完全不变，IR 分数会“纹丝不动”。这类改动在阶段一只能通过内部证据片段诊断观测（证据句是否仍出现在交付上下文里），其对问答质量与信噪比的净影响在阶段二由生成指标与可选 `ContextRelevance` 量化；在此之前不要用“IR 分数没变”断言装配改动没有收益。
- **两阶段指标并列、不互相替代**：阶段二接入后，检索层与生成/语义层协同归因（检索低 + 生成低 → 检索引擎问题；检索高 + 证据缺失或生成低 → 解析 / 分片 / 装配或跨文档推理问题；检索高 + 回答正确但 `ContextRelevance` 低 → 装配噪音过大；检索高 + `Faithfulness` 低 → 模型幻觉或干扰上下文误导）。
- **与 MultiHop-RAG 论文口径的关系**：官方检索评测按“证据句是否整句出现在单个召回 chunk 文本中”判定相关性，并按 chunk 排名计算 `MRR@10` / `MAP@10` / `Hits@4` / `Hits@10`；我们按金标文档判定并按文档首次命中排名计分，因此两层数值不可直接对比。报告可额外输出严格按官方规则计算的“论文协议”对照列（见 5.2），仅用于与论文表格对照。

报告固定记录完整运行清单（数据集版本、许可、抽样种子、分片参数、检索展开开关、嵌入模型版本、`ir-measures` 版本与 provider 后端、诊断匹配算法 / 阈值 / 归一化方式），并在附录列出导入失败与空命中统计、证据片段诊断（三类计数）与低分样例；可选附“论文协议”对照列。阶段二额外记录固定生成模型、生成 prompt 版本、裁判模型、温度与 Ragas 版本。

## 对现有贡献者的影响与阶段一收尾迁移

- **Phase 1A 期间零破坏性变更**：新套件建在 `evaluation/knowledge_base_rag/`，开发与基线验证期间，现有的 `evaluation/knowledge_base/`、依赖它的 6 个解析器单测及 CI `knowledge-base-evaluation` 任务保持不动。
- **Phase 1B 完成单一套件收尾**：新套件稳定产出基线后，在阶段一最后一步通过独立清理 PR 将必要的解析器夹具与 `score_parse` 迁入 `tests/knowledge_base/`，移除旧 `evaluation/knowledge_base/` 离线脚本与 `dry-run` CI 任务。届时日常解析契约继续通过 `uv run pytest tests/knowledge_base` 守护，仓库中仅保留一套知识库 RAG 评测套件。

# Reference-level explanation

## 1. 阶段一两步推进与旧 `evaluation/knowledge_base/` 退场计划

当前 `evaluation/knowledge_base/` 被 `tests/knowledge_base/` 下 6 个单测文件引用（`test_docx.py`、`test_docx_renderer.py`、`test_evaluation.py`、`test_pptx.py`、`test_text_csv_parsers.py`、`test_xlsx.py`），并由 `.github/workflows/master.yml` 中的 `knowledge-base-evaluation` 任务调用 `dry-run`。阶段一拆分为两个有序 PR 里程碑，既避免初期变更耦合，又保证阶段一收官时只维护单一评测套件：

### Phase 1A：新套件落地与基线稳定

- 现有 `evaluation/knowledge_base/` 全部文件、6 个单测文件的导入路径及 `.github/workflows/master.yml` 中的 `knowledge-base-evaluation` 任务**暂不做改动**。
- 在 `evaluation/knowledge_base_rag/` 落地完整的新套件（阶段一仅标准 IR 层与按标注启用的内部证据片段诊断，不含 Ragas；适配 MultiHop-RAG 与 DuReader-retrieval 两个基线适配器），跑通离线单测以及真实本地服务基线，并在 `.github/ci-paths.toml` 与 `.github/CODEOWNERS` 中补充 `evaluation/knowledge_base_rag/**`。

### Phase 1B：阶段一最终清理 PR（旧脚本退场）

确认 Phase 1A 稳定产出可复现基线后，立即发起独立清理 PR 收尾阶段一：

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
│   ├── multihop_rag_smoke.yaml
│   ├── dureader_retrieval.yaml
│   └── dureader_retrieval_smoke.yaml
├── src/powercontext_eval_knowledge_base_rag/
│   ├── __init__.py
│   ├── cli.py                # kb-rag-eval: prepare / run / score
│   ├── config.py             # Pydantic 配置契约与默认值
│   ├── models.py             # CorpusDocument / EvalQuestion / RetrievalTrace / RunManifest
│   ├── adapters/
│   │   ├── base.py           # DatasetAdapter 协议与确定性抽样工具
│   │   ├── multihop_rag.py   # 阶段一英文多文档适配器（同时衔接阶段二生成实验）
│   │   └── dureader_retrieval.py  # 阶段一中文检索适配器（固定种子抽样 + 锁定背景池）
│   ├── client.py             # 生产 Knowledge Base HTTP 客户端
│   ├── pipeline.py           # prepare / ingest / retrieve 编排
│   ├── ir_eval.py            # qrels / run 构造与 ir-measures 指标计算（含空命中与导入失败口径）
│   ├── evidence_diagnostics.py  # 零 LLM 成本证据片段诊断（内部）
│   ├── generator.py          # 阶段二引入：基于检索轨迹交付上下文的固定外部生成 LLM 驱动
│   ├── ragas_eval.py         # 阶段二引入：Ragas 0.4.x collections 生成层与可选语义层封装、llm_factory
│   └── reporting.py          # JSON + Markdown 报告渲染
└── tests/
    ├── test_adapters.py
    ├── test_client.py
    ├── test_ir_eval.py
    ├── test_ragas_eval.py    # 阶段二引入
    └── test_reporting.py
```

### 配置暴露边界与默认值

| 配置分组 | 必填字段 | 可选字段与内置默认值 |
| --- | --- | --- |
| `dataset` | `adapter`（阶段一为 `multihop_rag` / `dureader_retrieval`） | `split`（适配器默认）、`sample_docs` / `sample_queries`、`background_pool_size`（DuReader-retrieval 必填或默认锁定）、`seed`（`42`）、`cache_dir` |
| `server` | `base_url` | `api_prefix`（`/v1/plugins/knowledge-base/api`）、`api_key_env`（可选，默认无鉴权头）、`timeout_seconds`（`120`） |
| `knowledge_base` | 无 | `chunking`（默认沿用服务端默认设置；显式指定时调用 `PATCH /settings`） |
| `retrieval` | 无 | `modes`（`[fts, vector, hybrid]`）、`top_k`（`[3, 5, 10]`）、`expand_document`（`true`）、`expand_section`（`false`）、`expand_links`（`0`）、`context_max_chars`（`null`，不截断） |
| `ir` | 无 | `metrics`（默认 `[recall, precision, mrr, map, hit]`，可选 `ndcg`）、`cutoffs`（默认沿用 `retrieval.top_k`） |
| `evidence_diagnostics` | 无 | `enabled`（`true`）、`threshold`（`0.85`）、`algorithm`（默认空白归一化局部子串匹配）；仅内部观测，不进入对外横评 |
| `generation`（阶段二引入） | 无 | `enabled`（`false`）、`generator_llm`（固定外部生成模型配置，温度锁定 `0`）、`prompt_template`（要求输出“简要依据 + 最终结论”且支持无证据拒答）；阶段一不读取该分组 |
| `ragas`（阶段二引入） | 无 | `metrics`（默认生成主层 `AnswerAccuracy`、`Faithfulness`；上下文语义层按需启用）、`llm_metrics_enabled`（`false`）、`evaluator_llm`（见下）；阶段一不读取该分组 |

阶段一配置**不含任何 LLM（生成或裁判）、Provider 或模型凭证字段**；`server.api_key_env` 仅用于知识库 HTTP 鉴权，与模型凭证无关。

### 阶段二 with-LLM 生成与裁判的 Provider 与凭证规范

阶段二开启 `generation.enabled: true` 或 `ragas.llm_metrics_enabled: true` 时，外部生成模型与裁判模型的选择、Provider 与凭证处理遵循 Ragas 与本仓库 `evaluation/` 既有惯例（参考 `evaluation/memory/longmemeval_v2/`）：

- **复用标准官方 SDK 客户端与 Ragas `llm_factory`**：`generator_llm` 与 `evaluator_llm` 均接受 `provider`（默认 `openai-compatible`）、`model`、`base_url`（可选，默认读取标准环境变量如 `OPENAI_BASE_URL`）、`temperature`（默认锁定 `0`）与 `timeout_seconds`；评测裁判内部通过标准官方 SDK 客户端初始化后传入 `ragas.llms.llm_factory(model, client=...)`，避免自造 HTTP 推理封装。
- **凭证严禁入配置与产物**：API Key 仅从环境变量读取（默认读取对应 Provider 的标准变量如 `OPENAI_API_KEY`，也支持通过 `api_key_env` 指定自定义变量名），校验层拒绝在 YAML 中直接出现明文 `api_key` 字段，且所有密钥绝不写入 `retrieval_trace.jsonl`、`generation_trace.jsonl`、`report.json` 或日志。

### 依赖隔离

在 `evaluation/pyproject.toml` 中新增：

- `[project.scripts]`：`kb-rag-eval = "powercontext_eval_knowledge_base_rag.cli:main"`
- `[project.optional-dependencies]`（阶段一）：`knowledge-base-rag = ["ir-measures>=0.4,<0.5", "pytrec_eval-terrier", "rapidfuzz>=3,<4", "httpx>=0.28,<1", "pyyaml>=6,<7"]`。`ir-measures` 自身不计算指标，必须搭配 provider 后端（默认 `pytrec_eval-terrier`）；精确兼容版本区间在实现 PR 中结合 `evaluation/uv.lock` 锁定。
- `[project.optional-dependencies]`（阶段二）：新增独立 extra（如 `knowledge-base-rag-llm = ["ragas>=0.4,<0.5"]`），与阶段一 extra 解耦，避免阶段一基线被 LLM 依赖与凭证要求污染。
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
3. **阶段二 PDF / Office 强制使用原始文件**：阶段二接入 `FinanceBench`、`InduOCRBench` 以及 DOCX/XLSX/PPTX 等办公文档数据集时，**必须直接上传原始未转换文件**以端到端检验知识库的真实解析、表格提取与 OCR 链路，严禁在评测侧预先转换为 Markdown 绕过解析器。

| 数据集 | 原始格式与标注字段 | 入库文件格式 | 适配与保真说明 |
| --- | --- | --- | --- |
| **MultiHop-RAG**（阶段一英文基线，衔接阶段二） | `corpus.json`（`title`、`body`、`url`、`source`、`published_at`）+ `MultiHopRAG.json`（`query`、`answer`、`question_type`、`evidence_list[].url` & `fact`） | `.md` | 91.2%（2,331/2,556）的 query 明确提及 `source`、18.0%（459/2,556）提及日期，而 `title + body` 中仅 44.5% 含 `source`、0% 含 ISO 日期（官方 `simple_retrieval.py` 也将三者写入元数据）；因此 `.md` 将 `title` 渲染为一级标题并在其下保留 `Source` 与 `Published` 元数据行，**原样保留 `body` 正文不做段落改写**。实证 `url`（609/609 唯一）与 `evidence_list[].url`（6,084/6,084）100% 匹配，直接映射为 `doc_id`；`evidence_list[].fact`（6,084/6,084）100% 为正文逐字子串，直接复用为 `reference_contexts`；适配器启动时仍执行一致性断言 |
| **DuReader-retrieval**（阶段一中文检索基线） | MTEB `DuRetrieval` `dev` split：`corpus`（`_id`、`text`、`title`，100,001 条）+ `queries`（`_id`、`text`，2,000 条）+ `default`（`query-id`、`corpus-id`、`score`，9,839 条） | `.md`（待 `TXT_ADAPTER` 注册后可选切回 `.txt`） | 保持段落 `text` 逐字不变（仅当 `title` 非空时作为标题，空 `title` 不插合成标题）；`_id` 直接映射为 `doc_id`，相关性表直接构造标准 IR `qrels`（适配器校验 `query-id` / `corpus-id` 唯一命中及 `score` 等级规则）。无 `reference_contexts` 与 `reference_answer`，仅运行阶段一标准 IR 层 |
| **CRUD-RAG**（后续中文生成实验候选） | `80000_docs` 纯文本 `.txt` 中文新闻 + QA 标注集（`1doc`/`2docs`/`3docs_QA.json`） | `.md`（待 `TXT_ADAPTER` 注册后切回 `.txt`） | 保持正文逐字不变，不插入合成标题。实证 `news1`–`news3` 与 `80000_docs` 几乎不精确匹配、2doc/3doc 缺 URL 且存在少量构建错误，因此**不强行伪造 `reference_doc_ids` 或文档级 qrels**，明确归位为阶段二及后续中文生成实验（with-LLM 端到端回答与上下文语义评测），接入前需固定任务子集、语料构建方式与异常样本排除清单 |
| **FinanceBench / InduOCRBench / Office**（阶段二及后续） | 原始 `.pdf` / `.docx` / `.xlsx` / `.pptx` | **保持原始文件格式** | 依赖对应解析器合入并注册到 `PARSERS`，不做外部格式预转换 |

### 确定性抽样与无答案题处理

- **确定性抽样与锁定背景负样本池**：
  - **MultiHop-RAG**：全量 609 篇可直接完整入库；冒烟配置按文档分组设置 `sample_docs` 与固定 `seed`，保证选中题目的**全部 `reference_doc_ids`** 连同固定比例背景文档一并入库，杜绝金标缺失。
  - **DuReader-retrieval**：全量 `corpus` 达 100,001 条，经当前生产 HTTP `POST /uploads` 逐篇上传、单锁 2 线程 CPU ONNX 嵌入（`batch_size=1`）及 SQLite 全表余弦扫描耗时过长（小时级），不适合作为日常基线全量灌入。阶段一默认采用**固定种子 query 抽样 + 锁定规模的随机背景负样本池**（将选中 query 的全部相关正样本 passage 与固定数量的随机背景负样本一并入库），并在 `manifest` 中记录 `sample_queries`、`background_pool_size` 与 `seed`；跨版本对比必须在相同池子规模下进行，避免因池子大小变化导致绝对 IR 分数漂移。
- **无答案题隔离**：当 `has_answer == False`（如 MultiHop-RAG 的 `null_query`）时，其 `reference_doc_ids` 与 `reference_contexts` 为空。构造打分输入前即将其物理剥离至独立切片 `unanswerable_slice`，**不进入任何正向指标聚合**；否则标准 IR 库会因缺少 qrels 将其判为未标注查询，而阶段二的 Ragas LLM 指标也会与可答题混算。无答案切片在阶段一单独统计命中数与最高分分布，在阶段二单独统计**拒答准确率**；这与 MultiHop-RAG 官方检索评测跳过 `null_query` 的做法一致。注意与空命中区分：`has_answer == True` 但检索返回空的题目**不剥离**，按 0 分计入主指标分母（见 5.1）。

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
- **上下文列表（供证据片段诊断与阶段二生成 / 语义评测）**：保留每条命中的最终交付文本（包含 chunk 正文以及启用 `expand_document` / `expand_section` / `expand_links` 后附加的展开上下文），按配置的可选 `context_max_chars` 预算顺序截断或组装。阶段一用它运行证据片段诊断（观测“承载答案的证据句是否仍在交付上下文里”，匹配对象与三类计数见 5.2）；可选的“论文协议”对照列按 chunk 粒度对单条命中文本做整句包含判定；阶段二将同一列表直接喂给固定外部生成 LLM 产出回答并开展 Ragas 生成层打分（以及可选的上下文语义诊断），从而直接量化“关闭展开 vs 开启展开”或不同 `context_max_chars` 对端到端问答质量与信噪比的净影响。
- **元数据与溯源留存**：`retrieval_trace.jsonl` 逐行记录 `query_id`、`mode`、`top_k`、`latency_ms`、原始 `hits`（含 `chunk_id`、`document_id`、`score`、`source_locator`）、构造后的 `retrieved_context_ids` / `retrieved_contexts` 以及 `gold_docs_ingested` 布尔状态。

## 5. 指标计算与打分契约

`score` 子命令读取 `retrieval_trace.jsonl` 与数据集 `EvalQuestion`，按 `(mode, top_k)` 分组：

### 5.1 文档定位层：`ir-measures` 标准 IR 指标（阶段一唯一主口径，零 LLM 成本）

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

当数据集提供非空 `reference_contexts`（阶段一即 MultiHop-RAG 的 `evidence_list[].fact`）时，运行轻量级文本诊断项，回答“承载答案的证据句是否出现在**最终交付的上下文**里”：

- **匹配对象是交付上下文**：对轨迹中的 `retrieved_contexts`（已含 `expand_document` / `expand_section` / `expand_links` 的展开结果与 `context_max_chars` 预算）做匹配，而不是单个 chunk；**不在评测侧拼接或重建文本**，装配类对照通过生产参数扫描（分片、`expand_*`、`context_max_chars`）完成。
- **按三类计数，主数字用 `exact`**：对每条金标证据句与每条交付上下文先做空白归一化，再判定——`exact`（证据句作为连续子串完整出现，主诊断数字）、`fuzzy`（未完整出现但 `rapidfuzz.fuzz.partial_ratio` ≥ 阈值，默认 `0.85`，通常指向解析 / 文本封装如标点、MD 包裹、OCR）、`missing`（文档已召回但交付上下文里找不到，通常指向分片边界、截断或展开参数）。
- **空上下文记 0 命中**：可答题但 `retrieved_contexts` 为空时，该题证据句命中率记 `0` 并计入分母，不跳过。
- **明确不作为跨产品主口径**：该诊断依赖匹配算法与阈值的经验选择，且仅衡量字面证据覆盖，不感知语义改写；对外比较与发版门禁只引用 5.1。
- **它是阶段一观测装配改动的唯一手段**：分片与 `expand_*` / `context_max_chars` 改动通常不动 IR 分数，因此这类实验在阶段一只能看本诊断项；对最终问答与信噪比的正式量化在阶段二完成。
- **可选“论文协议”对照列**：严格按 MultiHop-RAG 官方规则再算一列——证据句与召回 chunk 文本均去除空格与换行后，要求证据句作为连续子串出现在**单个** chunk 内，并按 chunk 排名计算 `MRR@10` / `MAP@10` / `Hits@4` / `Hits@10`；该列仅用于与论文 Table 5 对照。需注明两处口径差异：论文正文称 `Hit@K` 为“出现在 top-K 的证据比例”，官方脚本实际按“至少命中一条的查询比例”计算；论文正文称 `MAP@K` 为“平均检索精度”，脚本实际按金标句数归一化并只在有新命中的 rank 上累加。此外，MultiHop-RAG 实证 `fact` 长度为 65–538 字符（中位数 161、P90 257），较细的 chunk 切分容易将长句切跨相邻块，因此该列对分片边界敏感，不作为我们的诊断主数字。
- 若某子集不含参考证据文本，则自动跳过该组并标明 `evidence_coverage = 0%`。

### 5.3 阶段二：with-LLM 生成实验（固定外部生成模型 + Ragas 0.4.x 裁判）

阶段二直接复用阶段一落盘的 `retrieval_trace.jsonl`，**不要求知识库插件先内置生成式问答接口**：评测侧通过固定外部生成 LLM 读取每道题的 `retrieved_contexts` 生成回答并落盘（`generation_trace.jsonl`），再由外部裁判 LLM 使用 Ragas 0.4.x `ragas.metrics.collections`（异步 `ascore(...)` 接口，不调用旧 `evaluate()`）打分：

- **生成侧契约（固定外部生成 LLM）**：
  - 使用固定模型、`temperature=0` 与版本化的系统提示词；
  - 提示词要求模型**仅依据给定上下文**输出“简要依据 + 最终结论”的完整回答（不压成单字 `Yes`/`No`，以便 `Faithfulness` 拆解陈述并核对忠实度），并在上下文证据不足以支持结论时明确拒答；
  - 未来知识库插件若提供原生生成式问答接口，仅需替换回答来源字段，评分器与报告格式完全复用。
- **生成层主口径（适配 MultiHop-RAG 短答案与无答案题）**：

| Ragas 指标类 | 输入 | 定位与 MultiHop-RAG 实证适配说明 |
| --- | --- | --- |
| **`AnswerAccuracy`** | `user_input`, `response`, `reference` | **阶段二核心主指标**：通过 LLM 裁判核对语义等价，规避 MultiHop-RAG 官方 `qa_evaluate.py` 按空格分词交集判对导致的误判（如答 `Sam Altman` 命中 `Sam Bankman-Fried`），同时支持 `yes`/`true`/`consistent` 等同义表达。对 301 道 `null_query`（金标 `"Insufficient information."`）独立汇总**拒答准确率**，不与可答题混算 |
| **`Faithfulness`** | `user_input`, `response`, `retrieved_contexts` | **阶段二核心主指标**：不依赖 `reference`，逐条核查生成回答中的陈述能否被 `retrieved_contexts` 支撑，直接衡量幻觉率（前提是生成器输出含简要依据的完整回答） |
| `AnswerRelevancy`（可选） | `user_input`, `response`（需 Embedding） | 仅在生成完整句回答时作为补充观测 |
| `NoiseSensitivity`（按数据集启用） | `user_input`, `response`, `reference`, `retrieved_contexts` | 依赖把回答拆陈述并与 `reference` 逐条判正误；MultiHop-RAG 可答题 `answer` 中 59.6% 为 `Yes`/`No`、79.6% 仅 1 词、99.5% ≤ 3 词，短金标容易对附带解释产生误判，因此该指标在 MultiHop-RAG 上慎用，留待带完整长句参考答案的数据集（如 CRUD-RAG、FinanceBench）启用 |

- **调用与防退化约定**：
  - 通过 `ragas.llms.llm_factory(model, client=...)` 构造裁判 LLM，默认温度 `0`，支持 `--repeats 2` 观察裁判噪声区间，并将生成模型、prompt 版本、裁判模型与 Ragas 版本写入 `manifest`；
  - 可答题但 `retrieved_contexts` 为空时，不调用生成或裁判模型（或按空上下文固定拒答规则记录），避免产出 `NaN` 或被静默丢弃；
  - Ragas 0.4.x 的 `collections` 指标对象与旧 `evaluate()` 不兼容，本套件不调用旧 `evaluate()`，也不导入 `ragas.metrics` 下的旧类。

### 5.4 阶段二可选辅助：上下文语义诊断（Ragas 0.4.x）

在不需要生成回答、或需要单独剖析上下文装配质量时，可在同一批 `retrieval_trace.jsonl` 上按需开启上下文语义诊断：

| Ragas 指标类 | 输入 | 说明与 MultiHop-RAG 实证边界 |
| --- | --- | --- |
| **`ContextRelevance`**（推荐） | `user_input`, `retrieved_contexts` | 双裁判评估上下文信噪比，**不依赖 `reference`**，完全不受短答案影响，最适合 `expand_document` / `expand_section` / `context_max_chars` 消融与无金标场景 |
| `ContextPrecisionWithReference`（可选） | `user_input`, `reference`, `retrieved_contexts` | 排名敏感地判断单条上下文是否有用；在 MultiHop-RAG 60% `Yes`/`No` 多跳题上，不同裁判模型对“仅覆盖单跳线索”的判定存在一定漂移，建议配合 `--repeats 2` 观测 |
| `ContextRecall`（按参考形态启用） | `user_input`, `retrieved_contexts`, `reference` | 通过把 `reference` 拆成原子陈述并核对归因计分。**实证约束**：MultiHop-RAG 的 `answer` 99.5% 不超过 3 个词，严禁直接把短 `answer` 作为 `reference` 传入 `ContextRecall`（无法拆出 2–4 跳子陈述）；若在 MultiHop-RAG 上启用该指标，必须改用 `evidence_list[].fact` 作为参考陈述，或将其留给带完整长参考答案的数据集（CRUD-RAG、FinanceBench、InduOCRBench） |

- **空上下文不调用裁判**：`retrieved_contexts` 为空时直接记 `0` 并计入分母，同时计入 `empty_result_queries`；任何指标都不得产出 `NaN` 或被静默丢弃。

### 5.5 指标激活与降级规则

1. **文档级 IR 指标（阶段一默认启用）**：只要题目存在非空 `reference_doc_ids` 且 `has_answer == True`，按 5.1 计算标准 IR 指标；缺少稳定文档映射的数据集（如 CRUD-RAG）不伪造 `reference_doc_ids`，跳过该层。
2. **证据片段诊断（阶段一按标注自动启用，内部诊断）**：当数据集提供非空 `reference_contexts` 时计算，按 `exact` / `fuzzy` / `missing` 三类计数；若缺失则跳过并在报告中标明 `evidence_coverage = 0%`。
3. **可答题空命中不降级**：空命中题目保留在主指标分母中记 `0`（见 5.1 / 5.2），不得跳过或记 `NaN`。
4. **导入失败不掩盖**：若某道题的金标文档存在 `ingest_failures`，该题默认记为 0 分参与主统计（反映端到端真实失分），同时在报告中额外给出 `ingest_failed_queries` 计数与“剔除导入失败后的检索分”供排障定位。
5. **阶段二 with-LLM 实验显式开启**：生成层与可选上下文语义层仅在阶段二配置显式开启且环境变量凭证可用时计算（见 5.3 / 5.4）；阶段一不存在该路径。

## 6. 报告格式、复现性清单、许可合规与验证计划

每次 `score` 运行同时产出机读的 `report.json` 与人读的 `report.md`：

- **机读报告（`report.json`）**：包含顶层 `schema`（`powercontext.kb-rag-eval-report/v1`）、`manifest`（完整运行清单，不含任何密钥）、`ingest_summary`（文档总数、成功数、`ingest_failures` 列表及受影响 `query_id`）、`metrics_by_config`（按 `(mode, top_k)` 分组的 IR 指标均值、样本数与逐题分布）、`evidence_diagnostics`（内部诊断项：`exact` / `fuzzy` / `missing` 三类计数与 `evidence_coverage`）、可选 `paper_protocol`（严格按 MultiHop-RAG 官方规则的对照列）、`empty_result_queries`（可答题空命中的 `query_id`、计数与占比）、`unanswerable_slice`（无答案题命中数与分数分布）以及 `per_query`（逐题得分、延迟与 `gold_docs_ingested` 标记）。
- **人读报告（`report.md`）**：头部汇总运行清单与数据许可声明；主体按 `mode × top_k` 表格展示文档定位层 IR 指标（不合并单一总分）；附录列出导入失败统计、空命中统计、证据片段诊断（三类计数）与最低分样例表，便于直接排障；可选附“论文协议”对照列。

`manifest` 必须固定记录以下复现性字段：

- **系统信息**：仓库 git commit、目标数据库后端（SQLite / SeekDB / OceanBase）、知识库插件版本、嵌入模型名称与 revision（当前固定为 `BAAI/bge-small-zh-v1.5` / `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`）。
- **实验参数**：实际生效的 `chunking` 配置、`retrieval` 参数矩阵（`modes`、`top_k`、`expand_*`、`context_max_chars`）、`published_revision` 列表。
- **数据集与评测框架**：数据集名称、上游版本/commit（含 MTEB revision）、下载文件 SHA-256 校验和、许可证标识、抽样种子与样本数（DuReader-retrieval 额外记录 `sample_queries` 与 `background_pool_size`）、`ir-measures` 版本与 provider 后端标识、指标定义列表（`R@K` / `P@K` / `RR@K` / `AP@K` / `Success@K` / 可选 `nDCG@K`）、证据诊断的匹配算法、阈值、空白归一化方式与三类计数口径；若启用论文协议对照列，额外记录其规则来源（官方 `retrieval_evaluate.py` 的 commit）。阶段二额外记录 Ragas 版本、固定外部生成模型（Provider / 模型 / 温度 / prompt 版本）与裁判模型（Provider / 模型 / 温度），严禁记录密钥值。

**许可合规约束**：

- `ODC-BY`（MultiHop-RAG，阶段一英文基线）可用于内部评测与附带署名的公开报告；后续扩展的 `Apache-2.0`（CRUD-RAG）同样可用于内部评测与署名发布。
- **DuReader-retrieval**（阶段一中文检索基线，MTEB `DuRetrieval` 数据卡未显式声明开源许可，原 DuReader 系列多限学术与非商业研究）以及含非商业或禁止演绎条款的阶段二数据集（FinanceBench 论文条款、InduOCRBench）默认**仅限内部评测**，任何对外发布前必须单独复核原始许可条款。

**验证计划与 CI 边界（明确区分夹具/Mock 与真实服务运行）**：

| 验证层次 | 运行方式与外部依赖 | 验证目标 | 是否纳入常规 PR CI |
| --- | --- | --- | --- |
| **离线单测与本地夹具** | `uv run --directory evaluation pytest -m "not live"`；使用静态微缩数据集夹具与本地 Mock HTTP Server | 验证数据集适配器转换（MultiHop-RAG / DuReader-retrieval）、确定性抽样与背景池构造、最小 YAML 默认值解析、HTTP 请求/重试/错误处理、`retrieval_trace.jsonl` 到 IR `run`/`qrels` 的映射、可答题空命中与导入失败记 0 的口径、证据句诊断的三类计数、指标激活降级与报告渲染 | 是（不依赖外网、真实模型或付费 API） |
| **真实本地服务冒烟** | 启动真实 PowerContext Server + Knowledge Base 插件（SQLite/SeekDB/OceanBase）运行固定种子小样本配置（`multihop_rag_smoke.yaml`、`dureader_retrieval_smoke.yaml`） | 验证真实 `/uploads`、异步导入轮询、`/retrieve` 响应字段映射与中英文端到端 IR 打分打通 | 否（`@pytest.mark.live` / 手动或定时验收） |
| **公开数据集基线运行** | 真实 PowerContext Server + MultiHop-RAG（全量）与 DuReader-retrieval（固定种子抽样 + 锁定背景池） | 产出可复现的中英文检索基线报告并指导知识库检索优化 | 否（手动触发或独立基线任务，避免外网抖动与算力阻塞 PR） |

# Drawbacks

1. **引入 `ir-measures` 依赖栈与 provider 后端**：`ir-measures` 自身不计算指标，必须搭配 provider 后端（如 `pytrec_eval-terrier`），且两者都在持续演进。通过将其严格隔离在 `evaluation/pyproject.toml` 的 `knowledge-base-rag` 可选依赖组中并锁定兼容版本区间，可避免污染核心包与其它评测套件；本套件只依赖稳定、公开的 API 面（`ir_measures.calc_aggregate` 与 `evaluator(...).calc(run).per_query`）。阶段二引入 `ragas` 时同样走独立 extra，把 0.4.x 的 API 演进风险挡在阶段一之外。
2. **Phase 1A 期间两个目录短暂并存**：在 Phase 1A 建基线到 Phase 1B 清理完成的过渡窗口内，仓库同时存在 `evaluation/knowledge_base/` 与 `evaluation/knowledge_base_rag/`；通过在 README 中明确边界并在 Phase 1B 收尾移除旧脚本，可将过渡成本控制在最小窗口内。
3. **阶段一无法量化上下文装配收益**：文档级 IR 指标只看命中的文档 ID 集合与排序，分片参数、`expand_section` / `expand_document`、`context_max_chars` 的改动往往完全不改变 IR 分数。阶段一只能依靠内部证据片段诊断提供部分可观测性，对最终问答效果与信噪比的正式量化留待阶段二完成；在此之前不要用“IR 分数不变”断言装配改动没有收益。
4. **证据片段诊断对分片边界与文本封装敏感**：内部诊断项基于局部字符串匹配，当一条长证据被切分到两个相邻 chunk，或文本封装导致空白微调时，可能出现偏低打分。它只作为内部研发观测项，不用于对外比较；需结合文档级标准 IR 指标与阶段二端到端生成表现综合解读。
5. **阶段一暂不覆盖 PDF / OCR 与生成式回答质量**：受限于当前插件解析注册表与零 LLM 边界，阶段一结果不能反映扫描件 PDF、复杂表格或回答幻觉率，这些能力在阶段二通过固定外部生成模型 + 裁判以及原始 PDF/Office 语料补齐。
6. **单嵌入模型对中英文基线的非对称影响**：知识库插件当前锁定中文优先模型 `BAAI/bge-small-zh-v1.5`，在英文 MultiHop-RAG 上向量召回会受跨语言能力限制，而在中文 DuReader-retrieval（C-MTEB 同生态语料）上向量模型具备较强的域内拟合优势。这两项都属于客观暴露出的产品特性（也凸显对比 `fts`/`vector`/`hybrid` 的价值），解读中英文分数时必须分轨说明。
7. **阶段二 with-LLM 实验带来成本、波动与短答案约束**：生成模型与 Ragas 裁判存在 token 费用与输出波动，因此整体放在阶段二并显式开启；同时 MultiHop-RAG 极短的金标 `answer`（59.6% `Yes`/`No`）不适合直接喂给 `ContextRecall` 或 `NoiseSensitivity`，须按 5.3 / 5.4 的适配边界使用。
8. **DuReader-retrieval 的短段落粒度、抽样敏感性与许可限制**：DuReader-retrieval 源自搜索引擎短段落（约 150–400 字，多无标题），几乎不触发长文档分片或 `expand_section`/`expand_document` 展开，主要反映分词、FTS、向量模型与 RRF 排序，不代表长文档解析能力；受限于 10 万条全量通过生产 HTTP 逐篇导入的耗时，阶段一采用固定种子抽样与锁定背景负样本池（分数随池子大小变化，不可跨池子规模直比）；此外，其对外发布需先核实原始许可条款。
9. **证据句级诊断与论文口径不可直接对比**：官方按“证据句整句出现在单个 chunk 内”判定并按 chunk 排名计分，我们按金标文档判定并按文档首次命中排名计分，两层数值不可互相印证；需要对比时只能启用可选的“论文协议”对照列（见 5.2）。

# Rationale and alternatives

| 设计决策 | 采用方案 | 考虑过的替代方案 | 放弃替代方案的原因 |
| --- | --- | --- | --- |
| **文档定位层指标来源** | 使用 **`ir-measures`** 标准 IR 库（provider 后端 `pytrec_eval-terrier`）计算 `R@K`、`P@K`、`RR@K`、`AP@K`、`Success@K`（可选 `nDCG@K`） | （1）继续使用 Ragas 旧版 `IDBasedContextPrecision` / `IDBasedContextRecall`；（2）在 PowerContext 仓库里自建 `BaseMetric` 薄实现 | 方案（1）在 0.4.x 已弃用且无 `collections` 对应物；其复用的 `IDBasedContextPrecision/Recall` 只做集合交集，不感知排名，甚至与 0.4.x 的 `evaluate()` 互斥。（2）自建指标与自定义阈值在跨产品横评中缺乏公信力，也无法与 MultiHop-RAG 论文的 `MRR@10` / `MAP@10` / `Hits@K` 定义对应。`ir-measures` 是 TREC / BEIR 生态公认标准，数学定义透明、无自定义参数 |
| **证据片段匹配** | 对**交付上下文**做文本匹配，按 `exact` / `fuzzy` / `missing` 三类计数，主数字用 `exact`；`fuzzy` 用空白归一化 `rapidfuzz.fuzz.partial_ratio`（默认阈值 `0.85`），仅作内部观测 | （1）使用整串编辑距离（Levenshtein / Jaro-Winkler）；（2）完全不提供任何零成本证据匹配；（3）直接采用官方“单 chunk 内整句精确包含”作为主诊断数字 | 方案（1）中的整串距离会被长 chunk / `expand_document=true` 系统性稀释：1,200–5,000 字符上下文下真实命中与无关文本的分数几乎不可区分（如 Jaro-Winkler 0.512 vs 0.495）。方案（3）对分片边界敏感（证据句被切开即判未命中），而我们的分片比论文的 256-token 切分更细，会系统性偏低；因此官方规则只作为可选“论文协议”对照列，主诊断数字用 `exact` 并单独统计 `fuzzy` / `missing` 以便定位原因。分类计数而非单一命中率，是为了让报告能区分“解析 / 封装”与“分片 / 装配”两类失败 |
| **阶段一是否引入 LLM** | 阶段一零 LLM：只跑标准 IR 层与内部证据句诊断；所有 with-LLM 生成与语义评测统一放到阶段二 | （1）阶段一即显式开启 Ragas 语义层或生成层；（2）阶段一自建 LLM 裁判 | 方案（1）（2）都会把 token 费用、输出波动、凭证管理与外部模型可用性带进阶段一基线与高频回归，使其难以进常规 CI、也难以复现；轨迹落盘后阶段二可直接复用同一批轨迹，延迟接入不产生重复成本 |
| **阶段二回答生成方式** | 评测侧接入**固定外部生成 LLM** 读取 `/retrieve` 交付上下文生成完整回答（“简要依据 + 结论”），无需等待插件内置 QA | （1）等待知识库插件内置生成式问答接口再做生成评测；（2）约束生成器仅输出单个 `Yes`/`No` 词并用官方 `qa_evaluate.py` 词交集判分 | 方案（1）会把评测进度与产品 QA 路线图强耦合；方案（2）下官方词交集极易误判且 `Faithfulness` 无法拆解陈述。固定外部生成模型既能独立跑通端到端验收，又能与未来插件内置 QA 共享同一评分链路 |
| **阶段二评测框架（Ragas 0.4.x）** | Ragas 0.4.x `ragas.metrics.collections`：生成主层 `AnswerAccuracy` + `Faithfulness`，可选语义诊断 `ContextRelevance`（及按数据特征启用的 `ContextPrecisionWithReference` / `ContextRecall`） | （1）旧版 `LLMContextPrecisionWithReference` / `LLMContextRecall` / `ResponseRelevancy` + `evaluate()`；（2）不区分数据特征直接把 MultiHop-RAG 短 `answer` 喂给 `ContextRecall` | 方案（1）的旧类均已弃用、与 `collections` 不兼容；方案（2）在 59.6% `Yes`/`No` 短答案上无法拆出多跳子陈述，导致 `ContextRecall` 失真。`collections` 是 Ragas 官方主线，按指标与数据集特征匹配才能避免失真 |
| **评测框架** | 阶段一单层标准 IR 库（`ir-measures`）+ 内部诊断，阶段二在同一批轨迹上叠加固定外部生成与 Ragas `collections`，全程不合并总分 | 自行实现 L1–L4 全链路打分引擎、自定义证据对齐规则与私有模型客户端 | 评测领域已有成熟开源框架，自研完整打分体系工程投入高、维护成本大；标准库组合已覆盖检索定位（阶段一）与生成/语义评估（阶段二），缺失的细粒度诊断再按需补充 |
| **旧 `evaluation/knowledge_base/` 处置** | 阶段一拆为两步：Phase 1A 并行新建跑稳，Phase 1B 作为阶段一最后一步通过独立 PR 迁出解析夹具并下线旧脚本 | （1）首 PR 同步删除旧脚本并改写 6 个单测与 CI；（2）把旧脚本无限期拖到阶段一之外 | 方案（1）将新套件搭建与历史测试迁移耦合，放大变更风险；方案（2）导致长期双轨维护。两步都在阶段一收口兼顾了低风险与单一维护面 |
| **阶段一数据集** | **中英双基线**：英文 **MultiHop-RAG**（609 篇多文档全库检索，ODC-BY，入库保留 `Source`/`Published` 元数据，贯通两阶段）+ 中文 **DuReader-retrieval**（MTEB `DuRetrieval`，固定种子抽样 + 锁定背景负样本池，专测中文分词/FTS/向量/RRF），两套结果分轨报告 | （1）阶段一把 **CRUD-RAG** 当中文标准 IR 主测；（2）阶段一仅测英文 MultiHop-RAG 不含中文检索；（3）将 **Qasper** 直接用作全库检索主集；（4）额外维护 **watsonxDocsQA** 冒烟适配器 | 方案（1）经实证不成立：CRUD-RAG 的 QA 参考新闻与 `80000_docs` 几乎不精确匹配、缺 URL 且含少量构建错误，缺少稳定 `corpus-to-qrels` 映射，应归位后续中文生成实验（with-LLM）。方案（2）无法在阶段一观测 jieba 分词、中文 FTS 与中文向量召回，而 DuReader-retrieval 提供标准 `corpus`/`queries`/`relevance` 表，配合固定种子抽样即可低成本补齐中文 non-LLM 检索轨道。Qasper 原生是单篇论文问答，含大量依赖特定论文的歧义问题；`watsonxDocsQA` 测试集仅 30 题且 2/3 为合成题，用阶段一基线的小样本做冒烟即可避免多维护额外适配器 |
| **阶段二 PDF / Office 语料形态** | 直接上传原始 `.pdf` / `.docx` / `.xlsx` / `.pptx` 文件 | 在评测适配器内预先将 PDF 转为 Markdown 再上传 | 预转换会绕过知识库自身的解析与 OCR 链路，无法测出真实导入质量 |
| **阶段一评测范围** | 全链路走生产 HTTP 接口，在 `/retrieve` 出口用标准 IR 层评估召回与排序，装配改动仅作内部诊断观测，生成实验归属阶段二 | 阶段一直接端到端接入生成 LLM 与 LLM 裁判，或仅做离线余弦打分 | 阶段一保持零 LLM 成本与确定性以便高频回归与进 CI，而离线余弦无法覆盖上传、分片、jieba/FTS、RRF 融合与 `expand_*` 上下文展开 |

**不做这件事的影响**：知识库插件的检索优化（如分词改进、分片策略调整、RRF 权重、链接与章节展开、未来更换多语言嵌入模型或引入重排器）将继续缺乏可量化的公开集回归依据，只能依赖少量人工合成单测凭直觉判断效果。

# Prior art

- **[Discussion #3320](https://github.com/oceanbase/powercontext/discussions/3320)**：系统调研了企业文档、多跳、中文与 OCR 公开 RAG 数据集的规模、标注形态、许可与行业采用度，确立了复用成熟评测工具、阶段一先评检索与装配、精选少量代表性公开数据集建基线的方向。
- **PowerContext 现有体系**：[RFC 2570](2570-knowledge-base.md) 定义了知识库插件的数据模型与 API；`evaluation/memory/longmemeval_v2/`、`evaluation/coding/swebench_pro/` 与 `evaluation/artifact_evolution/` 提供了 `powercontext-eval` 套件组织、环境变量凭证管理、可选依赖隔离与可离线重算证据的既有模式。
- **[Ragas](https://docs.ragas.io/)**（[arXiv:2309.15217](https://arxiv.org/abs/2309.15217)，阶段二使用）：成熟的 RAG 评测框架；0.4.x 主线在 `ragas.metrics.collections` 提供 `AnswerAccuracy`、`Faithfulness`、`AnswerRelevancy`、`NoiseSensitivity`、`ContextRelevance`、`ContextPrecisionWithReference`、`ContextRecall` 等 LLM 判定指标（异步 `ascore` 接口）与 `llm_factory` 模型接入方式。原 `IDBasedContextPrecision` / `IDBasedContextRecall`、`NonLLMContextPrecisionWithReference` / `NonLLMContextRecall` 已在 `ragas.metrics` 中标记弃用并在 v1.0 移除，且 `collections` 中无直接等价物。
- **[ir-measures](https://github.com/terrierteam/ir_measures)**（阶段一使用）：面向 TREC / BEIR 生态的标准信息检索评测库，提供 `R@K`、`P@K`、`RR@K`、`AP@K`、`Success@K`、`nDCG@K` 等公认定义的指标计算（需搭配 `pytrec_eval-terrier` 等 provider 后端），指标定义与 MultiHop-RAG 等数据集的 IR 评测口径对应。
- **[MultiHop-RAG](https://arxiv.org/abs/2401.15391)**（[官方检索评测脚本](https://github.com/yixuantt/MultiHop-RAG/blob/main/retrieval_evaluate.py) / [官方 QA 评测脚本](https://github.com/yixuantt/MultiHop-RAG/blob/main/qa_evaluate.py)）：阶段一与阶段二共享的英文基线数据集；检索脚本按“证据句整句出现在单个召回 chunk 文本中”判定相关性并计算 `MRR@10` / `MAP@10` / `Hits@10` / `Hits@4`，与本文档级主口径不同，因此仅作对照参考（见 5.2 的论文协议对照列）；官方 QA 脚本基于空格分词交集判对，在短实体名与拒答场景下存在较高误判风险，因此阶段二改用 Ragas LLM 裁判。
- **[DuReader-retrieval](https://aclanthology.org/2022.emnlp-main.357/)**（[MTEB `DuRetrieval`](https://huggingface.co/datasets/mteb/DuRetrieval)）：面向中文网页段落检索的大规模标准 IR 基准，提供规范的 `corpus` / `queries` / `relevance` 表，用于阶段一专项检验中文分词、全文检索、中文向量召回与混合排序。
- **[OpenViking `benchmark/RAG`](https://github.com/volcengine/OpenViking/tree/main/benchmark/RAG)**：提供了轻量级数据集适配器接口、YAML 驱动配置与按文档抽样的工程参考。
- **[KnowEval](https://github.com/knowflow-ai/KnowEval)**、[ALCE](https://arxiv.org/abs/2305.14627) 与 **[InduOCRBench](https://arxiv.org/abs/2605.00911)**：分别在企业级端到端评测（含拒答三档、置信区间与重复运行噪声底线）、句子级引用核验，以及 OCR 保真度与 RAG 召回损失关联分析上提供了方法论先例，可作为阶段二扩展参考。

# Unresolved questions

在启动实现前，以下四项细节需在评审或 [Issue #3423](https://github.com/oceanbase/powercontext/issues/3423) 的任务拆解中确认：

1. **阶段一抽样规模与 DuReader-retrieval 背景池口径**：确认 MultiHop-RAG 基线默认跑全量 609 篇（冒烟 20–30 篇）以及 `unanswerable_slice` 的统计字段；同时确认 DuReader-retrieval 基线的 `sample_queries`、锁定背景负样本池规模（例如 5,000 或 10,000 条段落）、`score` 相关性等级/二值化规则，以及对外引用前的原始许可条款核查。
2. **阶段一是否默认附带装配消融扫描**：文档级 IR 指标对 `expand_*` 与 `context_max_chars` 不敏感，因此阶段一默认只跑单组装配配置，装配改动通过内部证据片段诊断观测；需确认是否在 MultiHop-RAG 基线配置中额外附带 `expand_document=false` vs `true` 的对照（仅用于内部诊断），还是完全留给进阶 YAML 按需开启。
3. **旧解析器哈希基线的去留**：在 Phase 1B 清理旧 `evaluation/knowledge_base/` 时，确认 `legacy.py` 与 `legacy-baseline.json` 是否仍有回归价值需要迁入 `tests/knowledge_base/`，还是可以随旧 CLI 一并移除。
4. **CRUD-RAG 阶段二接入前的固定语料契约**：在启动中文生成实验扩展前，确认 CRUD-RAG 的目标任务子集、固定语料构建方式与异常样本排除清单。

**刻意排除在阶段一范围之外的后续工作**：

- 阶段二 with-LLM 生成实验（固定外部生成模型 + Ragas `AnswerAccuracy` / 拒答 / `Faithfulness` 与可选上下文语义诊断），在阶段一基线稳定后按独立 PR 推进。
- 中文生成实验扩展（如 CRUD-RAG）的固定语料构建、异常样本清单与端到端基线，待阶段一基线稳定后按独立 PR 推进。
- 将已实现的 TXT / CSV / DOCX / PPTX / XLSX 解析器接入 `content.py` 注册表，以及实现 PDF 解析器（属于知识库产品能力演进，独立推进，不阻塞阶段一评测）。
- 在知识库插件内新增生成式问答接口（不阻塞阶段二评测；未来就位后可直接切换回答来源）。
- 面向多个外部知识库产品的同场横评编排与官网榜单发布。

# Future possibilities

- **阶段二：with-LLM 生成实验与可选上下文语义诊断**：在阶段一稳定基线之上，对同一批 `retrieval_trace.jsonl` 接入固定外部生成 LLM 与 Ragas 裁判，启用 `AnswerAccuracy`（含 `null_query` 拒答准确率）与 `Faithfulness` 量化端到端问答质量，并按需启用 `ContextRelevance` 等可选语义诊断评估上下文装配信噪比；未来知识库内置生成接口就位后可无缝切换回答来源。
- **中文生成实验扩展（CRUD-RAG）**：在阶段一中英检索基线与阶段二生成链路稳定后，接入 **CRUD-RAG**（明确任务子集、固定语料与异常样本规则），依托其完整中文长参考答案评估中文场景下的端到端回答质量、忠实度与上下文语义召回，与阶段一的 DuReader-retrieval 形成中文“纯检索 + 端到端生成”双轨互补。
- **阶段二原始 PDF / Office 与 OCR 评测**：待 PDF 与办公文档解析服务合入注册表后，直接上传原始文件接入 **FinanceBench**（企业年报 PDF 与表格）和 **InduOCRBench**（11 类工业 OCR 挑战场景），量化从解析/OCR 失真到最终检索召回与回答准确率的衰减链路，并按需补充 **LegalBench-RAG** 与 **DuReader-vis**。
- **单文档内长文切块检索专项**：若需专门评估长文档内部切块与段落召回，可在遵循原始任务假设的前提下引入 **Qasper**，严格按 `path_prefix` 隔离至单篇论文范围内检索，不与全库检索混算。
- **多嵌入模型与重排能力对比**：待知识库解除 `BAAI/bge-small-zh-v1.5` 单模型限制或引入 reranker 后，复用同一套固定语料与查询集，量化多语言嵌入模型、查询改写与重排对中英文召回的真实收益。
- **跨产品横向对比**：在不修改数据集适配器、IR run 构造与 Ragas 打分器的前提下，为其他知识库系统提供极薄的 HTTP 适配层，在完全相同的题集、上下文预算、`ir-measures` 版本与 Ragas 版本下开展公平横评。
