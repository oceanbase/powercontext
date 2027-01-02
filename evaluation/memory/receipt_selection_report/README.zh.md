# Atomic Memory 回执选择与字节占比离线分析

基于已保存的 `POST /v1/context/prepare`（启用 `include_receipt=true`）回执，或经过字段投影的授权诊断导出记录（`receipt_payload`），离线分析 Atomic Memory 的重复选择次数、精确修订版本分布、渲染字节占比及截断次数。

分析过程无需数据库、模型凭据或运行中的 Server，也不会修改任何召回行为。

## 采集回执 JSONL

对于授权的 prepare 请求，启用 `"include_receipt": true`，仅保留分析所需字段后写入本地 JSONL：

```sh
jq -c --arg scope "$SCOPE_ID" '
. as $row
| ($row.receipt // $row.context.receipt) as $receipt
| {scope_id: $scope, receipt: ($receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

若使用授权诊断导出（每行一条记录），将 `$scope` 替换为 `.scope_id`，并将 `$receipt` 改为 `.receipt_payload`。切勿提交原始诊断导出或完整 prepare 响应，并保持缺失回执（`receipt: null`）与合法空选择（`selected: []`）严格区分。

## 离线运行报告

```bash
# 单窗口（输出 Markdown 到 stdout）
uv run python -m evaluation.memory.receipt_selection_report \
  evaluation/memory/receipt_selection_report/fixtures/window-1.jsonl

# 双窗口对比并同时写出 JSON 与 Markdown 报告
uv run python -m evaluation.memory.receipt_selection_report \
  evaluation/memory/receipt_selection_report/fixtures/window-1.jsonl \
  evaluation/memory/receipt_selection_report/fixtures/window-2.jsonl \
  --json-out /tmp/receipt-report.json \
  --markdown-out /tmp/receipt-report.md
```

## 重建合成数据的本地 Server 示例夹具

`capture_demo.py` 会在临时目录启动一个只监听回环地址随机端口的 SQLite PowerContext Server（无需外部模型凭据），写入合成 Atomic Memory，采集包含重复提问（不同回执 ID）、合法空选择以及修订版本变更（rev 1 → rev 2）的两个窗口，脱敏并生成别名夹具后关闭 Server：

```bash
uv run python -m evaluation.memory.receipt_selection_report.capture_demo
```

## 口径与局限性

- 仅统计 `atomic-memory` 选择项；`rendered_bytes` 仅对纳入统计的选择项求和一次（不重复累加修订小计，也不使用完整上下文总字节数）。
- 相同 `receipt_id` 且内容完全一致的重复行会自动去重；冲突重复、跨请求 Scope 不一致以及畸形行会报告行号并拒绝，且不回显原始内容或原始 ID。
- 来自不同来源 Scope 的相同 `artifact_id` 永远不会合并。
- 报告与报错信息不包含查询正文、记忆正文、组装内容、凭据、原始 ID 或摘要值。
- **局限性：** 这些指标仅反映观测到的选择次数和渲染 UTF-8 字节数，不能证明召回相关性、是否已送达代理或实际节省的 token 数。
