---
title: 离线测量 MCP 工具目录大小
description: 导出完整的 MCP tools/list 结果并离线预览排除部分工具后的目录体积变化。
---

# 离线测量 MCP 工具目录大小

使用 `scripts/mcp_catalog_report.py` 可以离线分析一份完整的 MCP `tools/list` 导出文件，查看哪些工具定义占用了最多字节，并预览排除指定工具名称后紧凑 JSON 数组的体积变化。

导出与离线分析保持分离：

- **导出阶段**：生成包含完整 `result.tools` 数组的 MCP `tools/list` JSON 响应文件。
- **离线分析阶段**：仅依赖 Python 标准库读取该文件，不需要凭据、网络请求、Server 启动或工具执行。

## 1. 导出完整的 `tools/list` 目录

### 方式一：使用仓库自带的目录导出脚本

默认导出包含可选 Handoff 报告工具在内的完整 Server MCP 目录：

```bash
uv run python scripts/mcp_catalog.py --output /tmp/mcp-tools-list.json
```

若要排除可选的 Handoff 报告工具：

```bash
uv run python scripts/mcp_catalog.py --no-handoff-report --output /tmp/mcp-tools-list.json
```

### 方式二：从本地运行的 PowerContext MCP 实例保存响应

若需分析正在运行的本地 PowerContext Server，可将完整的 JSON-RPC `tools/list` 响应保存为 `.json` 文件（需确保已合并所有分页，且不包含非空的 `result.nextCursor`）。

## 2. 运行离线体积报告

```bash
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json
```

预览按名称排除一个或多个工具后的变化（可重复传入 `--exclude`，或通过 `--exclude-file` 指定每行一个名称的文件）：

```bash
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json \
  --exclude query_code \
  --exclude handoff_current_work
```

输出与人类可读报告一致的 JSON 结果：

```bash
python3 scripts/mcp_catalog_report.py /tmp/mcp-tools-list.json \
  --exclude query_code \
  --json
```

## 测量口径与隐私说明

- 体积统计基于不含额外空白且不做 ASCII 转义的紧凑 JSON UTF-8 字节数（`ensure_ascii=False`、`separators=(",", ":")`），包含每个工具定义的全部字段。
- 排除预览会在副本上重新序列化保留的工具数组，从而准确计入数组分隔符（全部排除后空数组 `[]` 为 2 字节）。
- Token 数值为明确标注的启发式估算（`ceil(utf8_bytes / 4)`），不代表实测模型用量或计费节省；实际上下文占用取决于宿主加载、格式化方式与模型分词器。
- 报告仅输出工具名称、体积指标与诊断信息，不会输出工具描述、Schema 正文或其他源内容，且不会修改输入文件。
