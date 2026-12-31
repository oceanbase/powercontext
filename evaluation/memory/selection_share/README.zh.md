# 原子记忆入选占比

本套件统计 `POST /v1/context/prepare` 反复选中哪些原子记忆，以及每条记忆占已选字节的多少。它读取一个或两个已保存的
JSONL 窗口，写出 `report.json` 和 `report.md`。它不需要 Server、数据库、网络或模型，也不改变召回行为。
[English](README.md)

这些统计只描述观察到的原子记忆入选次数及其渲染字节，不能证明相关性、已交付给 Agent 或实际节省的 Token。

## 保存记录行

每行对应一次准备：请求 Scope，以及其 receipt 中的原子记忆条目。在每次 prepare 请求中设置
`"include_receipt": true`，并将每个成功响应通过下面的过滤器写入文件，其中 `SCOPE_ID` 设为该请求使用的 Scope。
同时设置 `"include_reuse": true` 时，receipt 位于 `context.receipt`，过滤器同样能读取：

```bash
jq -c --arg scope "$SCOPE_ID" '
{scope_id: $scope, receipt: ((.context // .).receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
    {kind, artifact_address, rendered_bytes, truncated}]}
end)}
' >> window-1.jsonl
```

每行一条记录的授权诊断导出在 `scope_id` 和 `receipt_payload` 中携带相同字段。SQLite 导出可能将 `receipt_payload`
存为 JSON 字符串，过滤器会解码它。无效 JSON、不是数组的 `selected` 和不是对象的 `selected` 条目会原样传递为格式错误的行，
因此 `jq` 不会在错误中打印它们。过滤器会丢弃 `failed` 和 `cancelled` 记录，因为它们的上下文从未到达客户端。没有
`receipt_payload` 的 `ready` 或 `empty` 记录是缺失的 receipt：

```bash
jq -c 'select(.status == "ready" or .status == "empty") | {scope_id, receipt: (.receipt_payload
  | if type == "string" then (try fromjson catch "unreadable") else . end
  | if type == "object" then
    {receipt_id, selected: (.selected | if type == "array" then map(if type != "object" then .
      elif .kind == "atomic-memory" then {kind, artifact_address, rendered_bytes, truncated} else empty end)
    else . end)}
  else . end)}' diagnostics.jsonl >> window-1.jsonl
```

每个窗口只保留一个请求 Scope；混合导出请先用 `select(.scope_id == $scope)` 过滤。记录行只保存在本地。它们包含原始
Scope、Artifact 和 receipt ID；完整响应和诊断记录还包含查询、准备好的内容和摘要，切勿公开。

## 运行

在仓库根目录运行：

```bash
uv run --frozen python evaluation/memory/selection_share/run.py \
  --window window-1.jsonl --window window-2.jsonl --output .powercontext/selection-share
uv run --frozen pytest evaluation/memory/selection_share/tests -q
```

传入一个 `--window` 生成单窗口报告，传入两个则进行比较。每个窗口打印一行汇总。当某行格式错误、receipt ID
以不同数据重复，或请求 Scope 不同时，运行以退出码 1 结束且不写出报告，并且只按窗口和行号指出每个问题。无法写出报告
时，运行同样以退出码 1 结束，且不显示路径。

## 计数规则

| 输入 | 处理方式 |
| --- | --- |
| `receipt` 的 `selected: []`，或其中没有原子记忆条目 | 计为一次没有入选的已测量请求 |
| `receipt: null` 或没有 `receipt` | 缺失的 receipt：单独计数，不计入已测量请求 |
| 相同 `receipt_id` 且数据完全相同 | 每个窗口只计一次；同一窗口内的重复报告为重复行 |
| 相同 `receipt_id` 但数据不同，无论在同一窗口内还是跨两个窗口 | 拒绝 |
| 同一问题的不同 `receipt_id` | 分别计为不同请求 |
| `kind` 不是 `atomic-memory` 的条目 | 忽略 |
| `artifact_address.artifact.family` 不一致的 `atomic-memory` 条目 | 作为格式错误拒绝 |

记忆先按来源 Scope（`artifact_address.scope_id`）和 Artifact ID 分组，再按精确版本分组。来自不同来源 Scope 的相同
Artifact ID 保持分开。每条记忆和每个版本分别报告入选次数、不同请求数、渲染字节和被截断的入选次数。窗口的字节总数是
其原子记忆入选条目的 `rendered_bytes` 之和，而不是准备好的上下文大小；字节占比是某条记忆的字节数除以该总数，
总数为零时为 `null`（Markdown 中为 `N/A`）。

每个窗口按入选次数和字节数分别列出前十条记忆。并列时按另一项指标排序，再按别名顺序排序。对同一请求 Scope 的两个
窗口进行比较时，报告每条记忆的字节变化、以百分点表示的占比变化，以及只出现在一个窗口中的记忆。

报告不包含查询、记忆文本、准备好的内容、凭据、原始 ID、摘要或时间戳。Scope 命名为 `S1`、`S2`、…，记忆命名为
`M1`、`M2`、…，按首次出现编号且先读窗口 1，因此本地读者可以将别名映射回对应的记录行。

## 样例数据

[fixtures/local-server-window-1.jsonl](fixtures/local-server-window-1.jsonl) 和
[fixtures/local-server-window-2.jsonl](fixtures/local-server-window-2.jsonl) 由 [capture.sh](capture.sh) 从真实的
本地 Server 采集，该脚本需要 `uv`、`curl`、`jq` 和 `sqlite3`：

```bash
evaluation/memory/selection_share/capture.sh evaluation/memory/selection_share/fixtures
```

脚本在临时目录中以 SQLite 启动 `powercontext server run`，写入四条合成决策，并用上面的过滤器保存两个窗口。窗口 1
将同一问题提问两次，在 900 字节预算下截断一条记忆，并包含一个零命中问题。随后一次替换为一条记忆创建版本 2，再采集
窗口 2。停止 Server 后，脚本检查诊断过滤器从 Server 的 `pc_context_prepare_diagnostics` 记录中得到相同的记录行，
将每个 ID 替换为 `scope-1` 这样的别名，并删除临时目录。当已有其他 Server 在其端口（`PORT`，默认 18361）上响应时，
脚本拒绝启动；它会忽略已导出的 `POWERCONTEXT_*` 设置，因此召回不使用 Embedding 提供方。

[reports/local-server](reports/local-server/) 是这些记录行的固定报告，测试会逐字节比较。修改样例数据或报告格式后，
请重新生成：

```bash
uv run --frozen python evaluation/memory/selection_share/run.py \
  --window evaluation/memory/selection_share/fixtures/local-server-window-1.jsonl \
  --window evaluation/memory/selection_share/fixtures/local-server-window-2.jsonl \
  --output evaluation/memory/selection_share/reports/local-server
```
