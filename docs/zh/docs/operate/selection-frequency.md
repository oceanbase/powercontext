---
title: 分析记忆重复入选与字节占比
description: 基于离线准备回执统计 Atomic Memory 的重复入选频次、修订明细与上下文渲染字节占比。
---

# 分析记忆重复入选与字节占比

在调整召回配置后，您可以通过离线回执分析工具评估同一批 Atomic Memory 是否仍在大多数
`POST /v1/context/prepare` 请求中重复出现、哪些精确修订占用了最多的上下文渲染字节，以及截断发生的频次。

`evaluation/memory/selection_frequency/` 下的离线分析工具直接读取一个或两个 JSONL 文件（每个文件对应一个观测窗口），
无需连接数据库、运行 Server 或配置模型凭据。

## 保存准备回执

调用 `POST /v1/context/prepare` 时启用 `"include_receipt": true`，并通过 `jq` 仅保留请求 Scope、回执 ID
与 Atomic Memory 入选字段：

```bash
jq -c --arg scope "$SCOPE_ID" '
{scope_id: $scope, receipt: (.receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

如果数据来自授权导出的诊断日志（每行一条 JSON 记录），可改用 `scope_id` 与 `receipt_payload` 字段投影：

```bash
jq -c '
{scope_id, receipt_payload: (.receipt_payload | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' diagnostics.jsonl > window-1.jsonl
```

请勿公开发布原始诊断日志或完整的准备响应。服务端因证据不完整或大小超限省略回执时会产生 `"receipt": null`，
需与有效的空入选结果（`"selected": []`）区分保留。

## 运行离线报告

分析单个观测窗口（输出 Markdown）：

```bash
uv run python evaluation/memory/selection_frequency/run.py window-1.jsonl
```

对比同一请求 Scope 的两个观测窗口（输出 Markdown 或 JSON）：

```bash
uv run python evaluation/memory/selection_frequency/run.py window-1.jsonl window-2.jsonl
uv run python evaluation/memory/selection_frequency/run.py window-1.jsonl window-2.jsonl --json
```

同时导出 `report.md` 与 `report.json` 到指定目录：

```bash
uv run python evaluation/memory/selection_frequency/run.py \
  window-1.jsonl window-2.jsonl \
  --output-dir .powercontext/selection-frequency-report
```

也可以直接运行仓库内置的脱敏样例数据：

```bash
uv run python evaluation/memory/selection_frequency/run.py \
  evaluation/memory/selection_frequency/fixtures/window-1.jsonl \
  evaluation/memory/selection_frequency/fixtures/window-2.jsonl
```

## 统计口径与安全约束

- **仅统计 Atomic Memory**：忽略非 `atomic-memory` 类型的入选条目；有效的空入选（`selected: []`）仍计入有效测量请求数。
- **缺失回执单独报告**：`receipt: null` 或 `receipt_payload: null` 的记录单独统计并排除在有效测量请求之外。
- **去重与校验**：同一窗口内完全相同的重复 `receipt_id` 会自动去重而不放大计数；内容冲突的重复回执与格式错误行会按行号报错，且不回显任何原始行内容或原始 ID。
- **分组与字节占比**：按 `(source_scope_id, artifact_id)` 及精确 `revision` 分组，不合并来自不同来源 Scope 的同 ID 条目。
  `rendered_bytes` 仅对入选的 Atomic Memory 累加一次；当总渲染字节为 `0` 时，占比标注为 `unavailable`。
- **别名与脱敏**：所有 Scope ID 与 Artifact ID 在跨窗口对比中映射为一致的稳定别名（`scope-1`、`memory-1` 等），
  报告与错误信息绝不包含查询文本、记忆正文、准备上下文内容、凭据、原始 ID 或摘要哈希。

## 度量边界

本报告仅统计服务端观测到的 Atomic Memory 入选次数与渲染字节数，不能用于证明记忆的相关性、是否已实际交付给 Agent，
或实际节省的 Token 数量。
