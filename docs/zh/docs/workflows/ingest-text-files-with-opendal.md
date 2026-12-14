---
title: 使用 OpenDAL 采集文本文件
description: 用独立 OpenDAL Connector worker 把 UTF-8 文件捕获为类型化 Source。
---

# 使用 OpenDAL 采集文本文件

本指南面向需要将本地目录或远端对象存储中的文档导入 PowerContext 的开发者。`powercontext-connector-opendal` 作为独立于 Server 的采集 worker 运行，将 UTF-8 文本文件捕获为不可变的快照 Source。

职责在 worker 与 Server 之间清晰隔离：

- **Worker 本地**：管理 OpenDAL 凭据、provider 配置与文件读取逻辑。
- **PowerContext Server**：仅保存声明式 Definition manifest、已提交的 Source observation、文本证据副本与不透明 checkpoint。
- **快照语义**：专注于不可变文件快照的增量采集与断点续传，不维护同一文件路径的跨版本逻辑文档历史。

## 前置条件

该集成要求 Python 3.12 或更高版本。先启动默认监听 `http://127.0.0.1:8000` 的 PowerContext Server，再从 checkout 安装 worker：

```bash
uv tool install --python 3.12 --with-editable ".[client]" ./integrations/opendal
```

运行前先准备命名空间、凭据与目标 Scope：

- **`source_namespace`**：使用稳定值区分不同 storage authority，不要把凭据写入 namespace、Source payload 或 checkpoint。
- **Server 认证**：若 Server 启用了认证，通过 `POWERCONTEXT_TOKEN` 提供 bearer token。
- **目标 Scope**：将 `POWERCONTEXT_SCOPE_ID` 设为 `create_scope` 返回的已有 ID，并配置 Server 地址：

```bash
export POWERCONTEXT_BASE_URL=http://127.0.0.1:8000
export POWERCONTEXT_SCOPE_ID='已有的-scope-id'
```

## 运行一个 binding

下面的独立进程扫描 `/absolute/path/to/project/docs`。`binding_id` 标识 checkpoint continuity，`scope_id` 决定
接受后的 Source 属于哪个 Scope：

```bash
powercontext-connector-opendal \
  --base-url "$POWERCONTEXT_BASE_URL" \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --binding-id project-docs \
  --service fs \
  --storage-option root=/absolute/path/to/project \
  --root docs \
  --source-namespace project-docs
```

访问远端存储时，替换 OpenDAL service 与对应的 `--storage-option KEY=VALUE`。这些 option 只存在于 worker 进程，
不会通过摄取 API 发送给 Server。

Worker 每次执行按顺序完成以下四步，可由 cron、Kubernetes Job 或外部调度器周期触发：

1. 幂等注册 `text-file-snapshot` Definition manifest；
2. 读取当前 binding checkpoint；
3. 提交本轮变化的 snapshot Source；
4. 所有 `accepted` 提交均获得 durable receipt 后，通过 compare-and-swap 推进 checkpoint。

## 嵌入自定义 worker

需要自定义进程监管或多 binding 调度时，可直接使用通用远程 lifecycle：

```python
import asyncio
import os

from powercontext.client import PowerContextClient, RemoteConnectorWorker
from powercontext.sources import ConnectorBinding, SourceDefinitionRegistry
from powercontext_connector_opendal import (
    TEXT_FILE_SNAPSHOT_SOURCE_DEFINITION,
    OpenDALTextFileConnector,
)

connector = OpenDALTextFileConnector.from_service(
    "fs",
    source_namespace="project-docs",
    root="docs",
    storage_options={"root": "/absolute/path/to/project"},
)
binding = ConnectorBinding(
    scope_id=os.environ["POWERCONTEXT_SCOPE_ID"],
    binding_id="project-docs",
    connector_name=connector.name,
    connector_version=connector.version,
)
registry = SourceDefinitionRegistry((TEXT_FILE_SNAPSHOT_SOURCE_DEFINITION,))

async def main() -> None:
    base_url = os.environ.get("POWERCONTEXT_BASE_URL", "http://127.0.0.1:8000")
    token = os.environ.get("POWERCONTEXT_TOKEN")
    async with PowerContextClient(base_url, token=token) as client:
        result = await RemoteConnectorWorker(client=client, registry=registry).run(connector, binding)
    print(result.model_dump_json(indent=2))


if __name__ == "__main__":
    asyncio.run(main())
```

## 运行语义

- **处理状态与幂等**：每条记录返回 `accepted`、`rejected` 或 `failed`；以相同 snapshot identity 和 payload 重复提交会返回一致的 `accepted`。
- **Checkpoint 推进**：只有整轮扫描全部成功且没有任何 `rejected` 或 `failed` 项时，checkpoint 才会推进；否则保留原值，下一次运行从同一位置安全重试。内容摘要未变的文件会自动跳过。
- **证据入库**：接受后的快照 Source 写入目标 Scope 的 Source journal，同时生成 `powercontext.text-evidence` 文本证据副本并在入库前校验 schema。Connector 仅采集 Source 证据，不直接创建 Memory。

## 使用边界

- 默认仅采集 Markdown、纯文本、reStructuredText 与 AsciiDoc 文件。
- 默认每轮最多处理 10,000 个文件，单文件读取上限为 256 KiB（262,144 bytes）。可通过 CLI 的 `--max-file-size` 调高读取阈值，但单条记录仍受 Server 的 Source observation 大小限制约束。
- 仅支持 UTF-8 编码文本。
- 快照身份由 `source_namespace`、文件路径与内容摘要共同生成，每次文件内容更新都会产生一条新的不可变快照 Source（不提供跨版本的逻辑头指针或外部历史版本读取）。
- 全量扫描会从后续 checkpoint 中移除已消失的文件路径，但不会自动删除 Server 中已入库的 Source 证据。
- Connector 本身不监听实时变更流，需要配合 cron 或外部调度器周期性触发运行以捕获后续修改。
