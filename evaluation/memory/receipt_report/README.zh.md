# 分析上下文准备回执中的原子记忆

[English](README.md)

在仓库根目录运行。采集与离线分析相互独立。仓库中的 `fixtures/window-*.jsonl` 来自本地真实 PowerContext Server，
通过进程内 ASGI 和临时 SQLite 库使用合成数据，不调用模型或外部客户端。
生成脚本将同一问题连续查询两次，再查询一次无匹配的问题。进入第二个窗口前，用 ETag 校验替换原记忆。
脚本仅导出计量字段并统一替换标识符。请指定新的目录。

```bash
suite=evaluation/memory/receipt_report
uv run --locked python "$suite/collect_example.py" .powercontext/receipt-example
# Server 已停止，以下两个命令只需要 Python 标准库。
python "$suite/report.py" "$suite/fixtures/window-1.jsonl"
python "$suite/report.py" .powercontext/receipt-example/window-{1,2}.jsonl --json
```

使用获授权的客户端，在每次 `POST /v1/context/prepare` 请求中设置 `include_receipt=true`，并将 `SCOPE_ID` 设为该次请求的 Scope。
对每个成功响应执行一次下面的过滤命令，每个窗口写入独立的本地文件。请勿公开原始文件。
获授权的诊断导出也可以采用相同结构的 `scope_id` 和 `receipt_payload` 字段。

```bash
jq -c --arg scope "$SCOPE_ID" '
  {scope_id: $scope, receipt: (.receipt | if . == null then null else
    {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
      {kind, artifact_address, rendered_bytes, truncated}]}
  end)}' >> window-1.jsonl
```

每个非空文件对应一个请求 Scope。有效空列表计入请求数，缺少回执单列。同一窗口内，回执 ID 相同且原子记忆选择投影和顺序相同的记录只计一次。
冲突副本或无效记录会停止报告并提示行号。不同回执即使问题相同也分别计数。

按选择次数和字节占比分别列出前十条，同值按别名排序。来源 Scope 和制品 ID 共同确定一条记忆。
两个窗口共用本次报告内的别名。各修订版是记忆的明细，不重复计入分母。占比以入选原子记忆的 `rendered_bytes` 之和为分母。
总字节为零时，占比和百分点变化均不可用。变化值为第二个窗口减去第一个窗口，缺席项按零字节计算。
这些数据不能证明相关性、已送达智能体或实际节省了 token。
