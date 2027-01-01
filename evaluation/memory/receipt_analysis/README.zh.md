# 分析原子记忆的重复入选情况

[English](README.md)

哪些记忆经常入选？哪个修订占用的字节最多？有多少次入选时发生了截断？
用一个或两个时间窗口里保存的[上下文准备回执](../../../docs/zh/docs/workflows/prepare-context-text.md)即可分析。
报告工具只用 Python 3.11 及以上版本的标准库，无需 Server、数据库、网络或模型凭据。

## 离线运行

在仓库根目录用脱敏的[第一个窗口](fixtures/before.jsonl)和[第二个窗口](fixtures/after.jsonl)试跑。

```bash
suite=evaluation/memory/receipt_analysis
python3 "$suite/report.py" "$suite/fixtures/before.jsonl" --output .artifacts/one
python3 "$suite/report.py" "$suite/fixtures/before.jsonl" "$suite/fixtures/after.jsonl" --output .artifacts/both
```

每条命令都在 `--output` 下写入 `report.md` 和 `report.json`，输入验证通过后会替换已有报告。
遇到格式错误或回执冲突时，程序以非零状态退出，并指出窗口编号和从 1 开始的行号。

| 本地 Server 样例的观测结果 | 窗口 1 | 窗口 2 |
| --- | ---: | ---: |
| 纳入统计的请求数，每个窗口各含一次空结果 | 4 | 3 |
| 原子记忆入选次数 | 4 | 2 |
| 渲染字节数 | 1,571 | 538 |
| S1/M1 的字节数 | 修订 1 的 426 B + 修订 2 的 935 B | 修订 2 的 335 B |
| S1/M1 的字节占比 | 86.63% | 62.27% |
| 截断次数 | 0 | 1 |

S1/M1 减少了 1,026 B，占比下降 24.37 个百分点。差值按未舍入的占比计算。
S1/M2 只在窗口 1 出现，S1/M3 只在窗口 2 出现。

## 每次请求保存一行

用已授权的客户端调用 `POST /v1/context/prepare`，设置 `"include_receipt": true`。
将 `SCOPE_ID` 设为本次请求的 Scope，把每次成功响应通过管道传给下面的过滤器。切换窗口时更换输出文件。
对于已获授权、包含 `receipt_payload` 的诊断导出 JSONL，过滤器会使用记录自身的 `scope_id`。

```bash
umask 077
jq -ce --arg scope "${SCOPE_ID:-}" '
  def project:
    if . == null then null else
      {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
        {kind, artifact_address, rendered_bytes, truncated}]}
    end;
  if has("receipt_payload") then {scope_id, receipt_payload: (.receipt_payload | project)}
  else {scope_id: $scope, receipt: (.receipt | project)} end
' >> window-1.jsonl
```

文件包含 ID，请仅在本地保存。不要分享完整响应或原始诊断记录。分享样例前，需在两份文件中用同一套别名替换
Scope、制品和回执 ID。分别编排别名可能让无关的条目看起来相同。报告会省略原始 ID、查询、正文、准备好的上下文、凭据和摘要值。

输入为 UTF-8 JSONL，修订号须为正整数，`rendered_bytes` 为非负整数，`truncated` 为布尔值。下面是一行脱敏数据。

```json
{"scope_id":"local","receipt":{"receipt_id":"R1","selected":[{"kind":"atomic-memory","artifact_address":{"scope_id":"local","artifact":{"family":"atomic-memory","artifact_id":"A","revision":1}},"rendered_bytes":213,"truncated":false}]}}
```

## 解读报告

- 所有行的请求 Scope 必须相同，包括空结果和缺少回执的请求。报告用 `S1` 表示请求 Scope，并按首次出现顺序
  为两个窗口统一分配别名。`S2/M3` 中的 `S2` 是来源 Scope。来源 Scope 和制品 ID 的每个组合都有独立的记忆别名。
  别名仅在本次运行中有效。
- `selected: []` 计入 `measured_requests`。受证据完整性或大小限制，回执可能缺失或为 null，
  此时只增加 `missing_receipts`。有效回执必须有 ID 和入选数组。同一回执 ID 的原子记忆字段及顺序一致时，
  每个窗口仅统计一次。即使分属两个文件，数据冲突也会报错。同一问题的新回执 ID 会单独计数。
- `distinct_requests` 表示当前层级有入选项的不同请求数。一次请求中的多次入选分别累计次数、渲染字节数和截断次数。
  每个窗口按入选次数、字节占比分别列出前十条记忆，并列时按该窗口内首次出现的顺序排列。
  JSON 榜单中的别名指向 `memories`，其中列出所有记忆及其确切修订。
- 占比的分母只累加原子记忆每次入选的 `rendered_bytes`，不计完整上下文的大小，也不重复累加修订小计。
  变化量按窗口 2 减窗口 1 计算，未出现的条目按 0 B 处理。分母为零时，占比和相关的百分点变化显示为不可用
  （JSON 中为 `null`）。
- 这些观测无法证明记忆是否相关、是否送达智能体或实际节省了多少 token。

## 复现本地采集

仅此可选步骤会写入合成数据。两个终端均从仓库根目录开始。在第一个终端用空闲的本机回环端口
启动临时 SQLite Server，不配置模型。

```bash
uv sync --locked
server="$PWD/.venv/bin/powercontext"
demo="$(mktemp -d)"
(
  cd "$demo" || exit 1
  env -i HOME="$demo" POWERCONTEXT_HOME="$demo" PATH="$PATH" LANG=C.UTF-8 \
    POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1 POWERCONTEXT_SERVER_HTTP_PORT=18080 \
    POWERCONTEXT_SERVER_METRICS_ENABLED=false POWERCONTEXT_SERVER_MCP_ENABLED=false \
    "$server" server run
)
```

Server 就绪后在第二个终端运行下列命令。[采集脚本](fixtures/capture.py)会在新 Scope 中创建三条合成记忆，
重复一次查询，通过 ETag 校验更新第一条记忆，再用两种预算（8,000 B 和 700 B）采集两个窗口。
每个窗口各有一次空结果。脚本只保存替换了 ID 的必要字段。

```bash
suite=evaluation/memory/receipt_analysis
uv run --locked python "$suite/fixtures/capture.py" 18080 .artifacts/capture
```

在第一个终端按 Ctrl+C 停止 Server。在第二个终端比较两个文件，并直接对这批回执 ID 唯一的样例核算字节数。
之后即可清理临时 Server 目录。

```bash
python3 "$suite/report.py" .artifacts/capture/{before,after}.jsonl --output .artifacts/replay
for file in .artifacts/capture/{before,after}.jsonl; do
  jq -s '[.[].receipt.selected[] | select(.kind == "atomic-memory") | .rendered_bytes] | add // 0' "$file"
done
uv run --locked pytest -q tests/evaluation/test_receipt_analysis.py
```
