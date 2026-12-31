---
title: 分析回执入选频次与字节占比
description: 基于已保存的 prepare 回执离线生成 Markdown 和 JSON 报告，查看重复入选的 Atomic Memory、精确修订占比、截断次数及双时间窗口变化。
---

# 分析回执入选频次与字节占比

调整召回参数或修订高频命中的记忆后，运维与研发人员可以离线分析已保存的上下文准备回执（Receipt），查看哪些 Atomic Memory 在多次请求中反复入选、哪些精确修订占用了最多的渲染字节，以及截断发生的频次。

该离线分析工具位于仓库的 `evaluation/memory/receipt_selection/` 目录下，仅依赖 Python 标准库，运行过程无需在线数据库、网络连接、模型凭据，也不会修改任何召回行为。

## 在本地保存准备回执

JSONL 文件中每一行对应一次准备请求。外层 `scope_id` 记录请求 Scope（即便本次入选为空也必须保留），每条入选记录的 `artifact_address.scope_id` 标识其来源 Scope。

### 从 `POST /v1/context/prepare` 响应投影

在已授权客户端的 prepare 请求中开启 `"include_receipt": true`（详见[输出标准上下文文本](../workflows/prepare-context-text.md)）。设置 `SCOPE_ID` 为当前请求 Scope，并用 `jq` 将每次成功的 JSON 响应过滤为仅含分析所需字段的本地 JSONL 行：

```bash
jq -c --arg scope "$SCOPE_ID" '
{scope_id: $scope, receipt: (.receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

生成的 JSONL 文件应保存在本地；如需分享样例数据，请先将原始 Scope、Receipt 和 Artifact ID 替换为稳定别名。

### 从已授权诊断导出投影

如果数据来自已授权的诊断 JSONL 导出（每行一条记录），请改用记录中的 `.scope_id` 和 `.receipt_payload`：

```bash
jq -c '
{scope_id: .scope_id, receipt_payload: (.receipt_payload | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' diagnostics.jsonl > window-1.jsonl
```

切勿公开原始诊断导出或完整的准备响应。

## 运行离线分析报告

在仓库根目录离线执行，无需启动 Server 或连接数据库：

```bash
# 单时间窗口分析
uv run python -m evaluation.memory.receipt_selection \
  --window window-1.jsonl \
  --output /tmp/receipt-selection-single

# 同一请求 Scope 的双时间窗口对比
uv run python -m evaluation.memory.receipt_selection \
  --window window-1.jsonl \
  --compare window-2.jsonl \
  --output /tmp/receipt-selection-compare
```

可通过 `--json-out PATH` 或 `--markdown-out PATH` 指定单独输出文件；如果不传输出文件路径，则通过 `--format markdown` 或 `--format json` 直接输出到标准输出。可通过 `--window-label` 与 `--compare-label` 自定义窗口显示标签。

### 使用已脱敏的本地 Server 样例复现

仓库的 `evaluation/memory/receipt_selection/fixtures/` 目录包含基于一次性本地 SQLite Server 与合成记忆采集并脱敏的双窗口样例：

```bash
# 离线回放仓库内置的已脱敏样例
uv run python -m evaluation.memory.receipt_selection \
  --window evaluation/memory/receipt_selection/fixtures/window-1.jsonl \
  --compare evaluation/memory/receipt_selection/fixtures/window-2.jsonl \
  --output /tmp/receipt-selection-demo

# 使用一次性本地 Server 重新采集脱敏样例
uv run python evaluation/memory/receipt_selection/capture_demo.py \
  --output-dir /tmp/receipt-selection-capture
```

## 统计、对比与校验规则

| 规则 | 行为说明 |
| --- | --- |
| 类别过滤 | 仅统计 `atomic-memory` 入选项（`kind == "atomic-memory"` 且 `artifact.family == "atomic-memory"`），忽略 `topic-memory`、`experience`、`profile`、`code` 等其他类别。 |
| 空入选与缺失回执 | 合法回执中 `selected: []`（或不含 Atomic Memory 入选项）仍计为 1 次已测量请求；缺失回执（`receipt: null` 或 `receipt_payload: null`）单独统计并排除在已测量请求之外。 |
| 分组维度 | 按 `(source_scope_id, artifact_id)` 分组，再按精确 `revision` 分组。不同来源 Scope 下相同 Artifact ID 的条目绝不合并。 |
| 独立计数指标 | 在记忆级与精确修订级分别统计入选次数、不重复请求数、渲染字节数与截断入选次数。 |
| 去重与冲突拒绝 | 同一窗口内完全相同的重复 `receipt_id` 行会去重且不放大总数；同一问题的不同 `receipt_id` 分别计次；内容冲突的重复 `receipt_id` 会按行号拒绝。 |
| 排名与字节占比 | 为每个窗口输出按入选次数与按字节占比排名的前十记忆。对纳入统计的 Atomic Memory `rendered_bytes` 仅求和一次（不重复叠加修订小计，也不使用完整上下文总字节数）。总字节数为 0 时将占比标记为 `unavailable`（JSON 中为 `null`）。 |
| 双窗口对比 | 使用一致别名对比同一请求 Scope 的两个窗口，输出字节绝对变化量、百分点（`pp`）占比变化、精确修订变化，以及仅在单一窗口出现的条目。请求 Scope 不一致时拒绝对比。 |
| 格式错误行 | 按行号指出格式异常的 JSONL 行并以非零退出码中止，绝不回显原始行内容。 |

## 隐私保护与测量边界

- **报告与错误信息不泄露敏感内容**：查询文本、记忆正文、准备好的上下文内容、凭据、原始 ID 和摘要（Digest）均不会出现在 JSON/Markdown 报告或校验错误信息中。所有 Scope 与记忆均以确定性别名（如 `scope-1`、`memory-1`）呈现。
- **仅反映已观测的入选与字节数**：本工具仅统计已保存回执中观测到的 Atomic Memory 入选情况与 `rendered_bytes`，不能用于证明相关性、宿主/Agent 实际交付或真实 Token 节省量。
