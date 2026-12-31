---
title: 分析 Memory 的重复入选
description: 根据保存的上下文准备回执，统计相同原子记忆的入选次数及其占渲染字节的比例。
---

# 分析 Memory 的重复入选

调整召回设置后，可以检查相同的原子记忆是否仍出现在大多数请求中、哪些修订占用的空间最多，以及它们被截断的频率。
将需要统计的上下文准备回执按观测窗口分别保存为文件，再对一个窗口运行离线报告，或比较两个窗口。
报告只读取这些文件，需要 Python 3.11 或更高版本，无需 Server、数据库、网络或模型凭据，也不会改变召回行为。

## 每次请求保存一行

按照[输出标准上下文文本](prepare-context-text.md)中的说明，在每个 `POST /v1/context/prepare` 请求中加入
`"include_receipt": true`。将每次成功的响应通过管道传给下面的过滤器，并把 `SCOPE_ID` 设为该请求使用的 Scope。
每个窗口使用一个新文件。

```sh
jq -c --arg scope "$SCOPE_ID" '
{scope_id: $scope, receipt: (.receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

对于每行一条记录、已获授权的诊断导出，从每条记录中读取 Scope 和回执：

```sh
jq -c '
{scope_id, receipt_payload: (.receipt_payload | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' diagnostics.jsonl > window-1.jsonl
```

每行只保留请求 Scope、回执 ID，以及原子记忆入选项的确切修订、`rendered_bytes` 和 `truncated` 标记：

```json
{"scope_id":"S1","receipt":{"receipt_id":"R1","selected":[{"kind":"atomic-memory","artifact_address":{"scope_id":"S1","artifact":{"family":"atomic-memory","artifact_id":"A1","revision":1}},"rendered_bytes":213,"truncated":false}]}}
```

- `"selected": []` 的回执是有效的空结果，计为一次已统计请求。
- 证据不完整或超过 8,192 字节时，Server 会省略回执，过滤器随后保存 `"receipt": null`。
  报告将这类行计为缺失回执，并将其排除在已统计请求之外。
- 每个请求 Scope 单独保存窗口；混合多个请求 Scope 的窗口会被拒绝。
- 文件包含原始 ID。请仅在本地保存，切勿分享完整的上下文准备响应或诊断记录。
  分享样例前，用同一套别名替换两个窗口中的 ID：

```bash
python3 evaluation/memory/selection_concentration/alias.py window-1.jsonl window-2.jsonl --output shared
```

## 运行报告

在仓库检出目录中运行：

```bash
python3 evaluation/memory/selection_concentration/run.py window-1.jsonl
python3 evaluation/memory/selection_concentration/run.py window-1.jsonl window-2.jsonl --output report
```

不带 `--output` 时，命令输出 Markdown 报告；加上 `--json` 时输出 JSON 报告。带 `--output` 时，命令将
`report.md` 和 `report.json` 写入该目录。两种格式显示相同的数字。

行格式错误、同一回执 ID 重复出现但入选项不同，或请求 Scope 不一致时，命令以状态 1 退出且不写入任何内容。
每条错误都会指出窗口、行号和字段，例如
`error: window 1, line 7: receipt.selected[0].rendered_bytes must be a non-negative integer`。
错误信息和报告都不会重复输入值。

## 解读报告

- **记忆。** 一条记忆是来源 Scope（入选项的 `scope_id`）中的一个制品 ID。两个来源 Scope 中相同的制品 ID
  会作为两条记忆报告。每条记忆按确切修订细分。
- **计数。** 入选次数、不同请求数、渲染字节数和截断次数分别统计。以相同数据保存两次的回执 ID 只计一次，
  并作为忽略的重复行报告。同一问题的两个回执 ID 计为两次请求。其他类别的入选项不计入。
- **请求覆盖率。** 选中该记忆的请求占已统计请求的比例。
- **字节占比。** 记忆的渲染字节数除以该窗口所有纳入统计的原子记忆入选项的 `rendered_bytes` 之和。
  不使用完整准备上下文的大小。该和为 0 时，占比在 Markdown 中显示为 `unavailable`，在 JSON 中为 `null`。
- **排名。** 每个窗口分别按入选次数和字节占比列出前十条记忆。
- **比较。** 对每条记忆和每个修订，报告以字节和百分点显示窗口 2 减窗口 1 的变化，并标出只出现在一个窗口中的条目。
  未出现的条目按 0 B 计算。
- **别名。** 请求 Scope 为 `S1`；其他来源 Scope 和记忆（`M1`、`M2`……）按在两个窗口中首次出现的顺序编号。
  在同一份报告中，相同的别名在两个窗口中指向同一条记忆。

报告只统计观测到的入选次数和字节数，无法证明记忆是否相关、上下文是否送达智能体，或实际节省了多少 token。

## 示例

仓库包含两个替换为别名的窗口，它们录制自使用合成记忆的本地 Server：

```bash
suite=evaluation/memory/selection_concentration
python3 "$suite/run.py" "$suite/fixtures/window-1.jsonl" "$suite/fixtures/window-2.jsonl"
```

两个窗口之间，记忆 `M1` 获得了一个超过 2,000 字节条目上限的修订：

```text
| Memory | Source Scope | Presence | Selections | Requests | Rendered bytes | Byte change | Byte share | Share change | Truncated |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `M1` | `S1` | both | 2 → 3 | 2 → 3 | 426 B → 6,525 B | +6,099 B | 26.74% → 84.78% | +58.04 pp | 0 → 3 |
| `M5` | `S1` | window 2 only | 0 → 1 | 0 → 1 | 0 B → 207 B | +207 B | 0.00% → 2.69% | +2.69 pp | 0 → 0 |
| `M4` | `S1` | window 1 only | 1 → 0 | 1 → 0 | 203 B → 0 B | -203 B | 12.74% → 0.00% | -12.74 pp | 0 → 0 |
| `M2` | `S2` | both | 2 → 2 | 2 → 2 | 544 B → 544 B | 0 B | 34.15% → 7.07% | -27.08 pp | 0 → 0 |
| `M3` | `S1` | both | 2 → 2 | 2 → 2 | 420 B → 420 B | 0 B | 26.37% → 5.46% | -20.91 pp | 0 → 0 |
```

完整的字段说明、样例的录制方式，以及包含重复行、缺失回执和格式错误行的重放步骤，请参阅
[套件 README](https://github.com/oceanbase/powercontext/blob/master/evaluation/memory/selection_concentration/README.md)。
