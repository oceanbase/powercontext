---
title: 测量 MCP 工具目录大小
description: 离线测量 MCP tools/list 工具目录的序列化字节数，并在不修改 Server 的情况下预览精简工具集的效果。
---

# 测量 MCP 工具目录大小

使用 `powercontext mcp-catalog-report`（或 `python -m powercontext.mcp_catalog_report`）离线分析完整的 MCP `tools/list` JSON 导出文件，测量目录体积，并预览排除指定工具名后的字节变化。

目录导出与离线分析严格分离：

- 报告工具完全离线运行，不需要凭据、网络访问或执行任何工具。
- 不会修改输入文件、线上工具注册、官方 Profile、权限、插件行为或宿主诊断。
- 输出仅包含工具名、测量值与结构诊断信息，绝不输出工具描述、`inputSchema`、`outputSchema` 或其他定义正文。

## 步骤 1：保存完整的 `tools/list` JSON 导出

可从运行中的本地 PowerContext Server 导出，或直接从本地代码仓库导出。

### 方式 A：从运行中的本地 PowerContext Server 导出

PowerContext 在 `/mcp/` 提供 Streamable HTTP MCP 端点，返回包含 JSON-RPC 响应的 SSE `data:` 行：

```bash
curl -sS -X POST http://127.0.0.1:8000/mcp/ \
  -H 'Accept: application/json, text/event-stream' \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
  | sed -n 's/^data: //p' > tools-list.json
```

如 Server 启用了鉴权，请附带 `-H "Authorization: Bearer $POWERCONTEXT_SERVER_AUTH_TOKEN"`。

### 方式 B：无需启动 Server，直接从本地仓库导出

在本地代码仓库中使用 `scripts/mcp_catalog.py` 生成与 Server 协议格式一致的完整 `tools/list` JSON 响应：

```bash
# 开启 Handoff 报告（Server 默认，包含 get_handoff_report）
uv run python scripts/mcp_catalog.py --output tools-list.json

# 关闭 Handoff 报告（不包含 get_handoff_report）
uv run python scripts/mcp_catalog.py --no-handoff-report-enabled --output tools-list-no-handoff-report.json
```

## 步骤 2：运行离线体积报告

针对保存的导出文件运行报告命令：

```bash
powercontext mcp-catalog-report tools-list.json
```

也可直接运行标准库模块入口（不依赖额外 CLI 组件）：

```bash
python -m powercontext.mcp_catalog_report tools-list.json
```

如需输出结构一致的 JSON 报告，传入 `--format json` 或 `--json`：

```bash
powercontext mcp-catalog-report tools-list.json --format json
powercontext mcp-catalog-report tools-list.json --json
```

## 步骤 3：预览精简工具集

通过 `--exclude`（支持重复传入或逗号分隔）预览排除指定工具名后的体积变化：

```bash
powercontext mcp-catalog-report tools-list.json \
  --exclude continue_handoff \
  --exclude commit_handoff

powercontext mcp-catalog-report tools-list.json \
  --exclude continue_handoff,commit_handoff \
  --format json
```

预览行为说明：

- 对保留的工具重新按紧凑 JSON 数组序列化，精确计入数组方括号和逗号开销（移除全部工具后为 `[]`，占 `2` 个 UTF-8 字节）。
- 输出按名称升序排列的 `removed_tools` 与 `retained_tools`、排除前后的工具数与 UTF-8 字节数、字节差值、降幅百分比及估算 Token 差值。
- 自动对重复排除项去重（每个工具只计算一次），并在 `duplicate_exclusions` 中记录去重项。
- 遇到目录中不存在的排除名时不会报错中断，而是将其标记在 `unknown_exclusions` 中。

## 测量规则与输入校验

| 项目 | 行为 |
| --- | --- |
| 序列化格式 | 使用紧凑 UTF-8 JSON（`separators=(",", ":")`、`ensure_ascii=False`），完整包含每个工具定义中的所有字段。 |
| Top 10 最大工具 | 按单个工具紧凑 UTF-8 字节数降序排列，字节数相同时按工具 `name` 升序做确定性排序。 |
| 可选工具 | 工具数量和体积完全根据 `result.tools` 中实际存在的定义计算，导出包含可选工具时自动计入。 |
| 空目录 | `result.tools: []` 为合法输入，统计为 `0` 个工具、`2` 个 UTF-8 字节（`[]`）。 |
| Unicode 处理 | 非 ASCII 工具名和描述不做 `\uXXXX` 转义，按实际 UTF-8 字节数精确计量；无论重定向输出流的默认编码为何，文本与 JSON 模式均以完整 UTF-8 输出。 |
| 拒绝无效输入 | 遇到文件不可读、非法 JSON、非标准 JSON 常量（`NaN`/`Infinity`）、JSON-RPC 错误响应、缺失或非法的 `result.tools`、缺少非空字符串 `name` 或 JSON 对象 `inputSchema` 的工具定义、重复工具名，或未完成分页的响应（非空 `result.nextCursor`）时，以退出码 `2` 返回明确错误信息。 |

## Token 估算说明

文本与 JSON 输出均包含明确标注的启发式 Token 估算，方法为 `method: "utf8_bytes_div_4_ceil"`、`bytes_per_token: 4`、`formula: "ceil(utf8_bytes / 4)"`。

> [!NOTE]
> 本报告中的 Token 数值仅为本地启发式估算，不代表实际测得的模型 Token 用量或计费节省。实际上下文占用取决于 MCP 宿主的加载策略、提示词封装方式及具体模型的分词器。

## JSON 输出字段

| 字段 | 说明 |
| --- | --- |
| `catalog.total_tools` | `result.tools` 中的工具定义总数。 |
| `catalog.total_utf8_bytes` | 紧凑序列化后的 `result.tools` 数组精确 UTF-8 字节长度。 |
| `catalog.estimated_tokens` | 启发式 Token 估算值（`ceil(total_utf8_bytes / 4)`）。 |
| `serialization` | 序列化参数（`format`、`separators`、`ensure_ascii`）。 |
| `token_estimate` | 估算元数据（`method`、`bytes_per_token`、`formula`、`is_estimate`、`caveat`）。 |
| `largest_tools` | 体积最大的前 10 个工具（`name`、`utf8_bytes`、`estimated_tokens`）。 |
| `preview` | 未指定 `--exclude` 时为 `null`；指定时包含 `requested_exclusions`、`duplicate_exclusions`、`unknown_exclusions`、`removed_tools`、`retained_tools`、`before`、`after` 与 `delta`（`removed_tools`、`saved_utf8_bytes`、`reduction_percent`、`saved_estimated_tokens`）。 |
