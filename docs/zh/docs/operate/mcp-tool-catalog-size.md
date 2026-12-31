---
title: 测量 MCP 工具目录
description: 保存完整的 MCP tools/list 响应，找出最大的工具定义，并离线预览更小的工具集。
---

# 测量 MCP 工具目录

宿主在调用任何工具之前，会先通过 `tools/list` 收到全部工具定义。本指南说明哪些定义占据了目录的大部分体积，
以及缩小工具集后能减少多少。请在源码仓库中运行。

整个过程分为两个独立步骤：

1. **导出**：将一份完整的 `tools/list` 响应保存到文件。只列出工具，不调用任何工具。
2. **报告**：离线读取该文件。无需凭据、网络连接或运行中的 Server，只依赖 Python 标准库。

报告不会修改输入文件、Server、工具注册或任何宿主配置。

## 导出目录

按要测量的对象选择来源。

| 来源 | 命令 | 包含的可选工具 |
| --- | --- | --- |
| 仓库目录 | `uv run python scripts/mcp_catalog.py --output catalog.json` | Handoff 报告工具 `get_handoff_report`，与默认 Server 一致 |
| 不含 Handoff 报告的仓库目录 | `uv run python scripts/mcp_catalog.py --output catalog.json --without-handoff-report` | 无，与 `POWERCONTEXT_SERVER_HANDOFF_REPORT_ENABLED=false` 一致 |
| 运行中的本地 Server | `uv run python scripts/mcp_catalog.py --url http://127.0.0.1:8000/mcp/ --output catalog.json` | 该 Server 启用的全部工具，包括插件工具 |

仓库目录在进程内构建 Server 的 MCP 投影。它不加载插件，因此插件工具只会出现在运行中 Server 的导出结果里。

如果 Server 要求 Bearer 认证，请将 Token 放入环境变量，并传入变量名。Token 只发送给 `--url`，不会写入导出文件。

```bash
export PC_TOKEN="<server token>"
uv run python scripts/mcp_catalog.py --url http://127.0.0.1:8000/mcp/ --token-env PC_TOKEN --output catalog.json
```

导出工具会跟随每个 `nextCursor`，因此文件始终包含完整目录。完成后它会输出工具数量和发现的可选工具。
请将这几行与测量结果一起记录：

```text
Exported 63 tools from http://127.0.0.1:8000/mcp/.
Optional Handoff reporting tool: present
Plugin tools: none
```

> [!NOTE]
> 也可以用任意 MCP 客户端生成输入。请保存 JSON-RPC 响应对象，例如
> `{"jsonrpc":"2.0","id":1,"result":{"tools":[...]}}`。对于分页目录，请读取每一页，将工具合并为一个
> `result.tools` 数组，并移除 `nextCursor`。导出文件包含完整的描述和 Schema，请妥善保管。

## 报告大小

```bash
python3 scripts/generate_mcp_tool_size_report.py catalog.json
```

报告包含：

- **Tools**：`result.tools` 中的定义数量，包括其中出现的可选工具。
- **Tools array**：整个 `result.tools` 数组的 UTF-8 字节数，包括方括号和逗号。
- **Largest tool definitions**：按大小排列的前十个定义及其占数组的比例。大小相同时按名称排序。
- **Estimated tokens**：启发式估算，见 [Token 估算](#token-估算)。

所有大小均按紧凑 JSON 计算：Token 之间没有空白，非 ASCII 字符直接写为 UTF-8，而不是 `\u` 转义。
每个定义都按其全部字段计量，包括报告不显示的字段。紧凑的空数组 `[]` 占两个字节。

## 预览排除

用 `--exclude` 传入精确的工具名称，或将名称逐行写入文件并传入 `--exclude-file`。该文件会跳过空行和以 `#` 开头的行。

```bash
python3 scripts/generate_mcp_tool_size_report.py catalog.json --exclude revise_candidate --exclude get_handoff_report
```

报告从目录副本中移除这些名称，并重新序列化剩余数组，因此分隔符的计数是准确的。预览列出：

- **Removed** 与 **Retained**：按目录顺序列出名称，并给出两者的数量。
- **Tools array**：排除前后的大小、减少的字节数以及减少的百分比。
- **Unknown exclusions**：目录中不存在的名称，不会移除任何工具。
- **Repeated exclusions**：传入多次的名称，每个只计算一次。

不传排除项时，预览结果与目录相同。排除全部工具后，剩下两个字节的数组。

## JSON 输出

添加 `--format json` 可获得同一组测量结果的机器可读形式：

| 字段 | 含义 |
| --- | --- |
| `catalog` | 输入目录的 `tool_count`、`array_bytes` 与 `estimated_tokens` |
| `largest_tools` | 最多十项，每项包含 `rank`、`name`、`bytes` 与 `share_percent` |
| `preview.requested_exclusions` | 去重后的请求名称，保持传入顺序 |
| `preview.repeated_exclusions`、`preview.unknown_exclusions` | 按上文规则标记的名称 |
| `preview.removed`、`preview.retained` | 工具名称，按目录顺序 |
| `preview.before`、`preview.after` | 每个数组的 `tool_count`、`array_bytes` 与 `estimated_tokens` |
| `preview.bytes_removed`、`preview.reduction_percent` | 字节差及其占输入数组的百分比，保留两位小数 |
| `token_estimate` | 估算的 `label`、`method` 与 `assumptions` |
| `note` | 宿主如何影响实际上下文用量 |

文本和 JSON 输出只包含工具名称、测量结果和诊断信息，不会包含描述、Schema 或其他定义内容。

## Token 估算

报告将 Token 数标注为 **Estimated tokens (heuristic, not measured)**，计算方法为 `ceil(UTF-8 bytes / 4)`。
它假设：

- 平均每四个 UTF-8 字节对应一个 Token。实际分词器因模型和内容而异。
- 非 ASCII 文本每个字符占用更多字节，因此该比例可能高估或低估这部分 Token。
- 只计算工具数组，不计算宿主的包装、指令以及其他服务器的工具。

实际上下文用量取决于宿主如何加载、格式化和分词工具定义，包括是否延迟加载或过滤工具。请用报告比较不同的工具集，
而不是测量模型用量或费用。

## 输入错误

无法测量输入时，报告以状态码 `2` 退出，并在标准错误输出 `error:` 消息。消息说明问题和修复方法，但不引用文件内容。

| 输入 | 修复方法 |
| --- | --- |
| 无效 JSON、`NaN` 或 `Infinity`、过长或超出可测量范围的数字、重复的对象键，或非 UTF-8 文本 | 重新导出目录 |
| JSON-RPC `error` 响应，或缺少 `result.tools` 数组 | 保存一份成功且完整的 `tools/list` 响应 |
| `result.nextCursor` 不为 `null`（包括空字符串），或 `result.resultType` 不是 `complete` | 完成请求，将所有页面合并为一个 `result.tools` 数组，并移除 `nextCursor` |
| 工具定义格式错误，规则见下文 | 在服务器上修复该定义，然后重新导出目录 |
| 两个定义名称相同 | 导出名称唯一的目录；宿主无法同时加载两者 |

报告会先检查每个定义，再开始测量。消息给出工具的索引和字段，例如 `result.tools[3].inputSchema.type`。
检查规则遵循 MCP 规范的 `Tool` 类型：

- `name` 是非空字符串，`inputSchema` 是对象，且其 `type` 必须恰好为 `"object"`。
- `outputSchema` 如果存在，必须是对象。其 `type` 可省略，也可以是任意 JSON Schema 类型。
- 在这两个 Schema 中，`properties` 将名称映射到 Schema，`required` 是字符串数组，`$schema` 是字符串。
- `title`、`description`、`annotations`、`icons`、`execution` 和 `_meta` 如果存在，必须符合 MCP 定义的类型。

其他字段和 JSON Schema 关键字会被接受并计入大小。嵌套在 `properties` 或其他关键字中的 Schema 不会进一步校验。

## 复现测量结果

导出仓库目录，然后用另一个序列化器独立序列化。脚本会输出最大定义的名称，以及移除它前后的数组大小：

```bash
uv run python scripts/mcp_catalog.py --output /tmp/catalog.json
uv run python - <<'PY'
import json
from pydantic_core import to_json

tools = json.load(open("/tmp/catalog.json", encoding="utf-8"))["result"]["tools"]
largest = min(tools, key=lambda tool: (-len(to_json(tool)), tool["name"]))
print(largest["name"], len(to_json(tools)), len(to_json([tool for tool in tools if tool is not largest])))
PY
```

用该名称运行报告。其中的 `preview.before.array_bytes` 与 `preview.after.array_bytes` 与这两个大小一致：

```bash
python3 scripts/generate_mcp_tool_size_report.py /tmp/catalog.json --exclude "<largest name>" --format json
```
