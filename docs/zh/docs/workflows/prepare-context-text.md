---
title: 输出标准上下文文本
description: 选择 Memory、Experience、Profile 和 Topic Memory 的输出类别、顺序、条数，以及展示的元数据。
---

# 输出标准上下文文本

本指南面向需要精细控制上下文注入格式的开发者与插件维护者，说明如何在 `POST /v1/context/prepare` 中配置 `assembly`，按类别组织 Markdown、限制条数与字节预算，并按需开启诊断回执（`receipt`）。

传入 `assembly` 后，服务端会按指定顺序输出 Memory、已批准的 Experience、正式 Profile 快照和 Topic Memory，并可附带召回位置与置信度标记。调用方须对目标 Scope 及其引用的 Scope 具备读取权限。

## 选择类别和顺序

将以下请求保存为 `prepare.json`（替换 `scope_id` 为真实 Scope ID）：

```json
{
  "scope_id": "project:demo",
  "query": "修改 OpenAPI 后，如何修复客户端契约不一致的问题？",
  "max_bytes": 8000,
  "assembly": {
    "format": "markdown",
    "sections": [
      {"family": "experience", "limit": 2},
      {"family": "memory", "limit": 5}
    ],
    "show": ["confidence", "recall_rank"]
  }
}
```

### 通过 curl 导出文本

先写入临时文件，确认响应成功后再替换 `context.md`，避免 HTTP 错误被 `jq` 误报为空或清空已有文件（启用鉴权时为 `curl` 添加 `--header "$POWERCONTEXT_AUTH_HEADER"`）：

```bash
set -euo pipefail
tmp_context="$(mktemp "${TMPDIR:-/tmp}/powercontext-context.XXXXXX")"
trap 'rm -f "$tmp_context"' EXIT
curl --fail-with-body -sS http://127.0.0.1:8000/v1/context/prepare \
  -H 'Content-Type: application/json' --data-binary @prepare.json \
  | jq -er 'if .status == "empty" then "" elif .status == "ready" and (.content | type) == "string" then .content else error("unexpected prepare response") end' \
  > "$tmp_context"
mv "$tmp_context" context.md
```

- **外层响应结构**：包含 `schema`、`status`、`content`、`content_bytes` 四个字段。`status: "ready"` 时直接写出或注入 `content`（已内置历史证据提示、章节标题、字面正文、精确引用和截断标记）；空结果为 `status: "empty"`、`content: null`、`content_bytes: 0`。
- **错误处理**：HTTP 4xx/5xx 或响应格式异常会保留原有文件并返回非零退出码。

### 开启诊断回执（`include_receipt`）

需要排查召回与降级细节时，在请求中设置 `"include_receipt": true`：

- **包含内容**：成功生成的 `receipt` 与原四字段并列，按注入顺序列出 Artifact 精确版本与代码行范围，汇总实际检索模式、重排配置、遗漏原因、阶段耗时，以及规范化查询与最终 UTF-8 内容的摘要（空结果时 `content_digest` 为 `null`）。
- **常见诊断字段**：`receipt.retrieval.searches` 区分正常 `fts` 与 `inference_timeout` / `inference_unavailable` 触发的降级 `fts`，查询超过 Embedding 模型的长度上限也记为 `inference_unavailable`；`receipt.omitted` 区分零命中与预算排除。
- **隐私与大小保护**：Receipt 仅记录元数据，不含查询或证据正文，也不作持久读取键（查看原文请调精确读取接口）。若证据不完整或序列化超过 8192 字节，服务端仍返回原内容并省略 `receipt`，同时记录不含内容的诊断日志。省略 `include_receipt` 或传 `false` / `null` 时保持四字段响应；自动召回默认不请求 Receipt。

### 离线分析重复选中的记忆与字节占比

如需统计哪些原子记忆（Atomic Memory）在多次请求中被重复选中，以及它们在已选原子记忆 `rendered_bytes` 中的占比，可将 `POST /v1/context/prepare`（设置 `"include_receipt": true`）或授权的准备诊断导出（`receipt_payload`）按每条请求一行保存为 JSONL，再用 `evaluation/memory/receipt_selection_report/` 下的离线工具生成报告。

使用 `jq` 将 `POST /v1/context/prepare` 响应投影为不含正文的 JSONL 行：

```bash
SCOPE_ID="project:demo"
curl --fail-with-body -sS http://127.0.0.1:8000/v1/context/prepare \
  -H 'Content-Type: application/json' --data-binary @prepare.json \
  | jq -c --arg scope_id "$SCOPE_ID" '{
      scope_id: $scope_id,
      receipt: (
        if .receipt == null then null
        else {
          receipt_id: .receipt.receipt_id,
          selected: [
            .receipt.selected[]
            | select(.kind == "atomic-memory")
            | {kind, artifact_address, rendered_bytes, truncated}
          ]
        }
        end
      )
    }' >> window1.jsonl
```

若输入来自授权的准备诊断 JSONL 导出（包含 `scope_id` 和 `receipt_payload`），可按如下方式投影：

```bash
jq -c '{
  scope_id,
  receipt_payload: (
    if .receipt_payload == null then null
    else {
      receipt_id: .receipt_payload.receipt_id,
      selected: [
        .receipt_payload.selected[]
        | select(.kind == "atomic-memory")
        | {kind, artifact_address, rendered_bytes, truncated}
      ]
    }
    end
  )
}' diagnostics.jsonl > window1.jsonl
```

针对同一请求 Scope 的 1 个或 2 个观测窗口离线生成报告（无需连接实时 Server、数据库或模型凭据）：

```bash
uv run --locked python -m evaluation.memory.receipt_selection_report \
  --window1 window1.jsonl \
  --window2 window2.jsonl \
  --output .powercontext/receipt-selection-report
```

该报告仅统计 `kind == "atomic-memory"` 条目：缺失回执的行（`receipt: null` 或 `receipt_payload: null`）会单独计数并排除在已测量请求之外；`selected: []` 的有效回执计入已测量请求；同一窗口内重复且内容一致的 `receipt_id` 会自动去重；冲突重复或格式错误的行会按从 1 开始的行号报错拒绝；原始 Scope 与 Artifact 标识均映射为确定性匿名别名（`S1`、`M1` 等）。输出和报错中均不包含查询文本、记忆正文、组装内容、凭据、原始 ID 或摘要。观测到的选中次数与字节占比不能证明记忆相关性、是否已送达 Agent，或实际节省的 Token 数。

### 如何解读并发写入期间的引用

一次 `prepare` 中，原子记忆和主题记忆各自读取独立的快照。两次读取之间如果有写入提交，返回的证据可能来自不同时间点。
例如，主题记忆先读到了回滚策略的第 1 版。随后有人发布了第 2 版，又写入一条“新策略已生效”的原子记忆。
如果原子记忆检索在这之后读取数据，同一份上下文就可能同时包含这条新事实和第 1 版策略。

如果多轮扩展检索在同一 Scope 内命中了同一条主题记忆或经验的多个合格版本，只有其中版本号最高的一版参与上下文分配，正文和引用来自同一版本。这个规则无法补回各轮都没有读到的版本。显式读取历史版本时，仍返回指定版本。

每条引用都指向该条正文实际采用的版本。不同制品的版本号不能用来比较先后顺序。证据冲突时，可按引用核对原文。
如果操作依赖当前策略，请在执行前读取该策略的最新已发布版本。

### 从 `explain` 和 `reason` 迁移

> [!WARNING]
> 自 PowerContext 1.4.1 升级后，prepare 请求不再接受 `explain`（发送会返回 HTTP `422 invalid_request`），响应也已移除顶层 `reason`。

迁移步骤：

1. 将请求中的 `"explain": true` 改为 `"include_receipt": true`。
2. 读取前确认响应包含 `receipt`（构造失败或超过 8192 字节时会省略）。
3. 从 `receipt.retrieval.searches[]` 读取 `family`、`round`、`mode` 和 `fallback_reason`。

### Python Client 示例

```python
import asyncio
import json
from pathlib import Path

from powercontext.client import PowerContextClient
from powercontext.http import PrepareContextRequest

async def export_context() -> None:
    request = PrepareContextRequest.model_validate(json.loads(Path("prepare.json").read_text(encoding="utf-8")))
    async with PowerContextClient("http://127.0.0.1:8000") as client:
        prepared = await client.prepare_context(request)
    Path("context.md").write_text(prepared.content or "", encoding="utf-8")

asyncio.run(export_context())
```

## 设置输出策略

| 配置 | 行为 |
| --- | --- |
| 省略 `assembly` | 沿用原有输出和选择行为（含当前 Scope 可用的 Topic Memory） |
| `"assembly": {}` | Markdown 格式，先 Memory 上限 6 条，再 Experience 上限 2 条，不含可选元数据与 Topic Memory |
| `"assembly": {"sections": []}` | 完成请求与 Scope 检查后返回空结果，不召回候选 |
| 仅配置 `memory` | 仅召回 Memory，limit 范围 1–8 |
| 仅配置 `experience` | 仅召回已批准 Experience，limit 范围 1–2 |
| 仅配置 `profile` | 读取所选 Scope 当前正式画像快照，limit 范围 1–8 |
| 仅配置 `topic-memory` | 在当前 Scope 检索 Topic Memory，limit 范围 1–8 |
| 配置两到四个 section | 数组顺序决定展示顺序与字节预算优先级；limit 总和不得超过 `context_assembly_max_entries`（默认 8） |
| `show: ["recall_rank"]` | 展示条目在该类别去重候选列表中的位次 |
| `show: ["confidence"]` | 显示 `unknown (not assessed)`（暂不评估数值置信度） |

### 排序、校验与字节预算

- **排序与校验**：同类别内保留召回顺序（含 Memory reranker 排序），前序候选因预算超限时 `recall_rank` 可能不连续。被排除类别不触发召回；重复类别、非法 `limit`、不支持字段（如 `sort_by`、`min_confidence`）或显式 `assembly: null` 均返回 HTTP `422`。
- **字节预算**：`max_bytes` 限制完整 UTF-8 字节数（范围 `512–32768`，默认 `8000`），单条正文上限 `2000` 字节。空间不足时服务端缩短正文或跳过条目，同时保留完整引用与边界。接入端应原样使用正文，避免二次裁剪，可在正文外围附加自有提示。

<details>
<summary>展开查看 Topic 查询向量复用与 Embedding 超时预算</summary>

- 当前 Scope 没有 Topic 时，主题召回直接跳过查询 Embedding。
- 若 Topic 与 Memory 共用同一 Embedding 模型，且查询满足 Topic 限制（64 个不同词项、8,192 字符以内），主题召回直接复用 Memory 的查询向量；否则单独嵌入查询。
- 单独嵌入仅等待 Memory 召回剩余的 `recall_embedding_timeout_seconds` 预算（默认 500 毫秒），预算用尽后改用 FTS。同一次 prepare 的 recall gate 扩展轮次复用该决策，后续请求可重新尝试 Embedding；直接检索 Topic 仍沿用配置的模型超时。

</details>

## 配置组合条数上限

通过服务端环境变量放宽多类别组合条数上限（修改后重启生效）：

```dotenv
POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES=16
```

- **配置方式**：须为正整数（默认 `8`）；嵌入式 Runtime 通过 `BuiltinConfig(runtime=RuntimeConfig(context_assembly_max_entries=16))` 配置。
- **各类别上限**：Memory、Profile、Topic Memory 各上限 8 条，Experience 上限 2 条，四类合计上限 26 条。调高组合上限不会扩大单类召回池或总字节预算。
- **调低阈值注意**：若将配置调低于 `8`，请求须显式传入总和合规的 `sections`（`assembly: {}` 默认请求 6+2=8 条，超限返回 HTTP `422`；`sections: []` 仍有效）。省略 `assembly` 时保持原有选择与 8 条上限。

## 加入 Profile 画像

显式配置 `profile` 章节，可先输出当前 Scope 画像，再输出任务相关记忆：

```json
{
  "sections": [
    {"family": "profile", "limit": 1},
    {"family": "memory", "limit": 6}
  ]
}
```

将该对象填入 `assembly` 或插件组装配置（省略 `assembly` 或传 `{}` 均不包含 Profile）：

- **计数与选择顺序**：每条 Profile 对应一个 Scope 的完整画像快照，`limit` 统计快照数量而非偏好条数。无正式画像的 Scope 不占位；`limit: 1` 按“当前 Scope → 直接 Context References”顺序取首个可用快照。
- **读取边界**：服务端读取所选 Scope 的 `family=profile, artifact_id=profile` 当前正式 Revision，不触发画像生成、不按 `query` 检索，也不含待审或已拒绝 Candidate，且不遍历间接引用或主体绑定（所有引用 Scope 均需读权限）。
- **输出元数据**：保留精确 Revision 引用，正文截断时标注 `Truncated: yes`；`recall_rank` 仅表示快照顺序。

## 组合 Topic Memory 和 Profile

将画像偏好置于相关主题和其他证据之前：

```json
{
  "sections": [
    {"family": "profile", "limit": 1},
    {"family": "topic-memory", "limit": 2},
    {"family": "memory", "limit": 3},
    {"family": "experience", "limit": 2}
  ]
}
```

Topic Memory 按 `query` 仅检索当前 Scope（不遍历 Context References，也不在 prepare 时新建主题），输出标题、摘要、命中片段、Scope 与精确 Revision；详情经 `POST /v1/topic-memory/get` 读取。

## 为插件的自动召回启用配置

以 Codex 为例，启动新会话前通过环境变量传入组装 JSON：

```bash
export POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY='{"sections":[{"family":"experience","limit":2},{"family":"memory","limit":5}],"show":["confidence","recall_rank"]}'
codex
```

各接入端共用同一组装对象结构，配置入口如下：

| 接入端 | 配置入口 |
| --- | --- |
| Codex | `POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY` |
| Claude Code | `POWERCONTEXT_CLAUDE_CONTEXT_ASSEMBLY` |
| WorkBuddy | `POWERCONTEXT_WORKBUDDY_CONTEXT_ASSEMBLY` |
| DeepSeek Harness | `POWERCONTEXT_DSH_CONTEXT_ASSEMBLY` 或插件 `contextAssembly` |
| OpenCode | `POWERCONTEXT_OPENCODE_CONTEXT_ASSEMBLY` |
| Pi | `POWERCONTEXT_PI_CONTEXT_ASSEMBLY` |
| Hermes | `POWERCONTEXT_HERMES_CONTEXT_ASSEMBLY` 或 Provider `context_assembly` |
| LangChain | `POWERCONTEXT_LANGCHAIN_CONTEXT_ASSEMBLY` 或 settings `context_assembly` |
| LangGraph | `POWERCONTEXT_LANGGRAPH_CONTEXT_ASSEMBLY` 或 settings `context_assembly` |
| Pydantic AI | `POWERCONTEXT_PYDANTIC_AI_CONTEXT_ASSEMBLY` 或 settings `context_assembly` |
| Bub | `POWERCONTEXT_BUB_CONTEXT_ASSEMBLY` 或 settings `context_assembly` |
| OpenClaw | `plugins.entries.memory-powercontext.config.contextAssembly` 对象 |

### 升级兼容与缓存说明

- **版本要求**：环境变量传入 JSON 字符串，对象配置传等价对象，移除即可恢复默认输出。启用前须同步升级 Server 与接入端；旧 Server 会拒绝 `assembly`，插件按现有诊断报错，不自动放宽范围重试。
- **Python 适配器安装**：LangChain、LangGraph 和 Pydantic AI 未设置 `context_assembly` 时可搭配 `powercontext==0.2.0` 运行；启用后须使用支持文本组装的 core Client 与 Server（仓库目录下可按需安装）：

```bash
uv pip install ".[client]" ./integrations/langchain
uv pip install ".[client]" ./integrations/langgraph
uv pip install ".[client]" ./integrations/pydantic-ai
```

- **覆盖与缓存隔离**：Hermes 的自动召回、`powercontext_prepare_context` 工具和 `/pc call prepare_context` 共用该配置，手动请求的显式参数优先于默认值。LangGraph 与 Hermes 的缓存同时区分组装配置与字节预算，切换策略后不会串用旧缓存。
