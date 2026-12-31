---
title: 离线测量 MCP 工具目录大小
description: 导出完整的 MCP tools/list 目录，离线测量紧凑 UTF-8 字节大小并预览按名称排除工具后的变化。
---

# 离线测量 MCP 工具目录大小

`scripts/mcp_catalog_report.py` 报告 MCP `tools/list` 目录中哪些工具定义占用最多字节，并预览按名称排除工具后的目录。导出与分析是两个独立步骤。报告读取保存的 JSON 文件，只使用 Python 标准库，不需要凭据或网络连接，也不会修改输入文件或 Server。

## 导出完整的 `tools/list` 响应

### 使用仓库目录辅助脚本

辅助脚本列出进程内 Server 目录，不需要 HTTP 传输或数据库：

```bash
# Server 默认配置：启用 Handoff Report
uv run python scripts/mcp_catalog.py --output /tmp/mcp-tools-list.json

# 关闭 Handoff Report（POWERCONTEXT_SERVER_HANDOFF_REPORT_ENABLED=false）
uv run python scripts/mcp_catalog.py --no-handoff-report --output /tmp/mcp-tools-list-no-handoff.json
```

辅助脚本会在标准错误中输出工具数量和 Handoff Report 设置。请与结果一起记录该设置，因为它决定目录中是否包含 `get_handoff_report`。辅助脚本不加载插件，因此其目录不含插件工具；如需测量插件工具，请从本地 Server 导出。

### 从本地 Server 导出

当 Server 运行在 `http://127.0.0.1:8000` 时，向 `/mcp/` 请求 `tools/list`。其中的 Python 步骤会解开 `text/event-stream` 响应，也接受纯 JSON 响应：

```bash
curl --fail --silent --show-error \
  --request POST \
  --header 'Content-Type: application/json' \
  --header 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
  http://127.0.0.1:8000/mcp/ \
| python3 -c '
import json, sys
raw = sys.stdin.read().strip()
for line in raw.splitlines():
    if line.startswith("data:"):
        raw = line[5:].strip()
        break
print(json.dumps(json.loads(raw), indent=2, ensure_ascii=False))
' > /tmp/mcp-tools-list.json
```

如果 Server 要求 Bearer 认证，请添加 `--header "Authorization: Bearer ${POWERCONTEXT_CLIENT_API_TOKEN}"`。

`result.nextCursor` 必须省略或设为 `null`。即使是空字符串也表示还有下一页。运行报告前，请获取所有分页，并将工具合并到一个 `result.tools` 数组中。

## 运行报告

使用 Python 3.11 或更高版本，不需要虚拟环境或安装 `powercontext`：

```bash
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json --json
```

传入 `-` 可从标准输入读取目录。输入按 UTF-8 读取，输出按 UTF-8 写出。

| 字段 | 含义 |
| --- | --- |
| `tool_count` | `result.tools` 中的工具定义数量，存在可选工具时一并计入 |
| `total_bytes` | 以 `separators=(",", ":")` 和 `ensure_ascii=False` 序列化 `result.tools` 数组并包含全部字段后的 UTF-8 字节数；`[]` 为 2 字节 |
| `largest_tools` | 按同一口径排序的最多 10 个最大工具定义，大小相同时按 `name` 排序 |
| `token_estimate` | 启发式 Token 估算及其方法、假设和说明 |
| `exclusion_preview` | 已移除和保留的名称及数量、保留数组大小 `after_bytes`、它与 `total_bytes` 的字节差值和缩减百分比，以及未知和重复的名称 |

报告接受带字符串或整数 `id` 的 JSON-RPC 2.0 成功响应，也接受仅含 `result` 的 JSON 对象。如果提供了 `result._meta`，其值必须是对象。

每个工具都必须有唯一且非空的 `name` 和一个 `inputSchema`。`inputSchema` 和可选的 `outputSchema` 都必须在根级别声明 `"type": "object"`。根级别的 `properties` 必须将属性名映射到对象或布尔值形式的子模式，`required` 必须是元素互不重复的字符串数组。这两个字段都可省略。报告还会检查已提供的 `title`、`description`、`annotations`、`icons`、`_meta` 和 `execution` 的类型。导出内容无效或不完整时，报告会输出错误信息并以退出码 1 结束。

## 预览排除效果

重复使用 `--exclude`，或通过 `--exclude-file` 传入每行一个名称的 UTF-8 文本文件。报告会忽略空行和以 `#` 开头的行，并拒绝以 `{` 或 `[` 开头的行，避免误传的目录内容出现在未知名称列表中。

```bash
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json \
  --exclude revise_candidate \
  --exclude acknowledge_handoff \
  --json
```

预览在内存副本上进行，并重新序列化保留的数组，因此方括号和逗号按实际字节计数。排除全部工具后剩下 `[]`，占 2 字节。重复给出的名称只计一次，并列在 `duplicate_exclusions` 中。目录中不存在的名称列在 `unknown_names` 中，不会中断预览。

## Token 估算与输出

估算使用 `character:weighted@1`：在紧凑工具数组上计算 `ceil((ascii_chars + 4 * non_ascii_chars) / 4)`，约为每 4 个 ASCII 字符或每个非 ASCII 字符 1 个 Token。它不是实测的模型用量或账单节省。实际上下文占用取决于宿主如何加载工具、如何格式化工具，以及目标模型如何分词。

两种输出都只包含工具名称、测量值和诊断信息。描述、`inputSchema` 和 `outputSchema` 正文、注解及其他字段计入大小，但不会出现在报告中。
