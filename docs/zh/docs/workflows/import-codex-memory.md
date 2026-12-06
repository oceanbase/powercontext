---
title: 导入已有 Codex Memory
description: 预览并将 Codex memories 目录中的指定派生文件采集为 Source 快照。
---

# 导入已有 Codex Memory

Codex Memory Source 插件读取 `CODEX_HOME/memories` 中已经生成的文本，并将每个文件版本保存为不可变的
`codex-memory-snapshot` Source。它不会创建已审核的 Memory，也不会执行文件内容。保存的 Source 属于不可信证据，
Agent 使用前仍需自行判断。

## 预览文件

使用安装 PowerContext 的 Python 环境运行：

```sh
python -m powercontext_codex_memory preview \
  --codex-home "$HOME/.codex" --path .
```

通过 `uv tool` 安装时，用 `uv tool run --from "powercontext[cli]" python` 替代 `python`。
在源码仓库中，等价命令为 `uv run python -m integrations.codex.memory_source_plugin preview`。

`--path` 相对于 `memories/`，可用 `MEMORY.md` 选择单个文件，或指定子目录。预览会列出相对路径、预期 Source ID、
空文件和有限的失败原因，不会连接 Server。

## 安装插件并采集

wheel 和源码分发包包含 `powercontext_codex_memory` 插件。使用
[安装版插件复制命令](source-plugins.md#codex-历史会话)将其部署到 Server 插件目录，并命名为 `codex-memory-history/`。
也可以从源码仓库复制 `integrations/codex/memory_source_plugin/`。读取文件的 Server 进程或设备 Runner 必须设置
`CODEX_HOME`，指向该机器上的 Codex 主目录。通过当前的 [Source 插件工作流](source-plugins.md) 加载插件并管理目标。

在目标 Scope 中通过 `pc_source_add` 注册采集目标：

```javascript
pc_source_add({
  "scope_id": "SCOPE_ID",
  "runner": "server",
  "capability": "codex-memory-history",
  "parameters": {"path": "."}
})
```

如果文件在其他机器上，将 `server` 改成该设备 Runner 名称，并在 Runner 上安装相同插件。添加目标后即开始采集；插件
会保存发生变化的文件，并将进度记录在目标 checkpoint 中。只需导入一次时，调用 `pc_source_status({"scope_id":"SCOPE_ID"})` 并找到返回的目标 ID。
当 `status.last_success_at` 不早于 `updated_at`、`status.last_error_code` 为 null 且 `status.has_more` 为 false 时，再停用该目标。
单批成功后可能仍有文件待导入。当 `has_more` 为 true 时保持目标启用。先将 Server 和设备 Runner 升级到当前版本，再使用此状态判断：

```javascript
pc_source_target_set_enabled({"scope_id":"SCOPE_ID", "target_id":"TARGET_ID", "enabled":false})
```

可通过 Scope 的 Source API 查看导入结果。重新启用目标会继续跟踪；删除目标会移除 checkpoint，但保留已采集的 Source。
