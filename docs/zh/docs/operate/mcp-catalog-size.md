---
title: 测量 MCP 工具目录体积
description: 导出完整的 MCP tools/list 快照，并离线预览排除部分工具后的体积变化。
---

# 测量 MCP 工具目录体积

使用 `scripts/check_mcp_catalog_size.py` 查看完整的 MCP `tools/list` 目录体积，并预览排除指定工具名称后的变化。导出与离线分析相互独立：分析脚本不会连接运行中的 Server、不需要凭据、不会执行任何工具，也不会修改输入文件。

## 导出完整的 `tools/list` 目录

### 方式 1：通过仓库目录辅助脚本导出

运行 `scripts/mcp_catalog.py`，在不执行业务操作的情况下导出 Server 的公开 MCP 目录：

```bash
uv run --locked python scripts/mcp_catalog.py --output mcp-tools-list.json
```

默认不包含需显式开启的 Handoff 报告工具（`handoff_report_enabled=False`）。如需一并导出，请加上 `--include-handoff-report`：

```bash
uv run --locked python scripts/mcp_catalog.py --include-handoff-report --output mcp-tools-list.json
```

### 方式 2：从本地运行的 PowerContext Server 导出

向本地 Server 的 `/mcp` 端点发送标准 MCP `tools/list` JSON-RPC 请求（如启用鉴权，请附带对应请求头），并将包含 `result.tools` 的完整 JSON 响应保存为文件。若响应包含分页（非空的 `result.nextCursor`），请先拉取所有分页并合并到同一个 `result.tools` 数组中，再执行离线分析。

## 运行离线报告

分析脚本仅依赖 Python 标准库，可完全离线运行：

```bash
python3 scripts/check_mcp_catalog_size.py mcp-tools-list.json
```

预览排除一个或多个工具名称（重复名称仅计一次并在诊断中提示；未知名称会被标记并忽略）：

```bash
python3 scripts/check_mcp_catalog_size.py mcp-tools-list.json \
  --exclude search_memory \
  --exclude get_scope
```

也可以从 UTF-8 文本文件读取排除列表（每行一个工具名，忽略空行和 `#` 注释），并输出结构化 JSON：

```bash
python3 scripts/check_mcp_catalog_size.py mcp-tools-list.json \
  --exclude-file exclusions.txt \
  --format json
```

文本与 JSON 输出由同一份报告对象渲染，计数、字节数、百分比、Token 估算与诊断信息完全一致。两种格式都不会输出工具描述、Schema 或其他定义正文，仅输出工具名称、测量值和诊断信息。

## 计量规则与校验

- 紧凑 JSON 体积按 `len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))` 计算。
- 尽管报告不展示定义正文，计算每个工具大小时仍会保留其全部字段。
- 体积最大的前 10 个工具按 UTF-8 字节数降序排列，字节数相同时按 `name` 升序稳定排序。
- 排除预览会对保留的工具列表重新序列化为数组，以准确计入分隔符；空数组 `[]` 占 `2` 字节。
- 无效 JSON、非对象根节点、缺少 `result.tools`、非对象工具条目、缺失或空工具名、重复工具名以及未完成的分页响应（非空 `result.nextCursor`）都会以退出码 `2` 失败，并在 stderr 输出可操作的错误信息。

## Token 估算说明

报告包含一个启发式 Token 估算值（`method: utf8_bytes_div_4_ceil`），假设紧凑 JSON 大约每 `4` 个 UTF-8 字节约等于 `1` 个 Token（向上取整）。这仅为粗略估算，不代表实测的模型用量或账单节省；实际上下文占用取决于宿主的工具加载方式、提示词格式和模型分词器。
