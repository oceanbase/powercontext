---
title: 测量 MCP 工具目录体积
description: 导出 MCP tools/list 工具目录，并离线生成体积报告与工具排除预览。
---

# 测量 MCP 工具目录体积

使用 `scripts/mcp_catalog.py` 测量 `tools/list` 响应中各 MCP 工具定义的体积占比，并在内存副本上预览排除指定工具名后的体积变化。

导出与离线分析保持严格分离：

- **`export`**：从仓库内置目录辅助函数导出完整的 `tools/list` JSON-RPC 响应。
- **`report`**：仅依赖 Python 3.11+ 标准库完全离线运行，不需要凭据、网络请求、PowerContext 包导入或工具执行。

运行 `report` 不会修改输入文件、线上 Server 注册表、权限配置或宿主设置。

## 1. 导出完整的 `tools/list` 响应

可从仓库目录辅助函数导出，也可直接向本地运行中的 PowerContext Server 采集。

### 通过仓库目录辅助函数导出

导出包含可选工具 `get_handoff_report` 的完整目录：

```bash
uv run python scripts/mcp_catalog.py export --output mcp-tools-list.json
```

传入 `--no-handoff-report` 可省略 `get_handoff_report`，与未开启 Handoff Report 的默认 Server 保持一致：

```bash
uv run python scripts/mcp_catalog.py export --no-handoff-report --output mcp-tools-list.json
```

### 从本地 PowerContext Server 导出

向本地 Server 的 `/mcp/` 端点发送 `tools/list` JSON-RPC 请求，并从 Streamable HTTP 响应中提取 JSON 负载：

```bash
curl -sS -X POST http://127.0.0.1:8000/mcp/ \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
  | sed -n 's/^data: //p' > mcp-tools-list.json
```

如果 Server 启用了鉴权，请在 `curl` 命令中追加 `-H "Authorization: Bearer $POWERCONTEXT_TOKEN"`。建议同时记录该实例启用的可选工具或插件，便于后续复现对比。

## 2. 运行离线报告

直接使用系统 `python3` 分析已保存的 JSON 文件（传入 `-` 可从标准输入读取 UTF-8 JSON）：

```bash
python3 scripts/mcp_catalog.py report mcp-tools-list.json
```

通过可重复的 `--exclude` 参数、`--exclude-file`（每行一个精确工具名，自动忽略空行与 `#` 注释行）或两者组合，预览排除指定工具后的变化：

```bash
python3 scripts/mcp_catalog.py report mcp-tools-list.json \
  --exclude revise_candidate \
  --exclude acknowledge_handoff
```

传入 `--json` 输出与文本报告口径一致的机器可读 JSON：

```bash
python3 scripts/mcp_catalog.py report mcp-tools-list.json \
  --exclude revise_candidate \
  --json
```

## 统计口径与 Token 估算

| 项目 | 规则 |
| --- | --- |
| 紧凑序列化 | 以紧凑 UTF-8 JSON（`ensure_ascii=False`、`separators=(",", ":")`）序列化 `result.tools` 及每个工具定义，包含输入中的全部字段。 |
| Top 10 排序 | 按紧凑 UTF-8 字节数降序列出前 10 个最大工具定义；字节数相同时按工具名字典序稳定排序。 |
| 排除预览 | 在 `result.tools` 副本上过滤并重新序列化剩余数组，精确计入 JSON 方括号与逗号分隔符。空数组 `[]` 占 2 字节。 |
| 未知与重复名称 | 目录中不存在的名称会标记在 `unknown_names` 中；重复指定的排除名仅计算一次，并记录在 `duplicate_exclusions` 中。 |
| Token 估算 | 采用 `ceil(compact_utf8_bytes / 4)`（`method: utf8_bytes_div_4_ceil`），在文本和 JSON 输出中均明确标注为启发式估算。 |

> [!NOTE]
> Token 数值仅为启发式估算，不代表实测模型用量或计费节省。实际上下文占用取决于各 MCP 宿主的加载方式、外层封装格式以及模型分词器。

## 输入校验与输出脱敏

| 条件 | 行为 |
| --- | --- |
| 完整的 `result.tools` 数组（支持空数组 `[]` 及 Unicode 名称/描述） | 正常处理；工具数量与各工具字节数均直接基于传入定义计算。 |
| 存在非空 `result.nextCursor` | 以退出码 `2` 拒绝；请先拉取全部分页并合并为完整响应后再分析。 |
| 非法 JSON、JSON-RPC `error` 响应、缺少 `result.tools`、工具项格式错误、空工具名或重复工具名 | 以退出码 `2` 拒绝，并在 stderr 输出可操作错误信息。 |
| 工具描述、`inputSchema`、`outputSchema`、注解及扩展字段 | 完整计入字节统计，但绝不出现在文本报告、JSON 输出或诊断信息中；输出仅包含工具名称、计量数据与诊断字段。 |
