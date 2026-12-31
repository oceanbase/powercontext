---
title: 使用标签整理内容
description: 为 Scope 内的逻辑制品添加标签，通过精确标签过滤查找当前内容。
---

# 使用标签整理内容

本指南面向需要按业务维度归类和筛选制品的开发者，说明如何通过 Python Client 与 HTTP API 为 Scope 内的 Artifact 读写标签、执行精确过滤，以及理解标签的权限与存储规则。

标签绑定在制品的逻辑 ID 上，读写标签不会产生新正文 Revision，也不改动 lineage 或检索向量。标签通过 Python Client 或 HTTP API 管理（Dashboard 仅用于只读浏览）。

### 支持的 Family 与权限映射

支持为 `atomic-memory`、`topic-memory`、`experience`、`skill`、`handoff`、`profile`、`prompt` 设置标签：

- **固定 ID 约定**：`profile` 的 `artifact_id` 固定为 `profile`；`prompt` 的 `artifact_id` 为提示词 key（如 `atomic_memory.extract`）。标签仅可附加在已保存的制品上，内置默认 Prompt 须先保存为制品才能打标。
- **权限规则**（启用访问控制时，权限不足返回 **403**，撤销分享立即失效）：

| 对象类型 | 读取标签 | 修改标签 |
| --- | --- | --- |
| `atomic-memory`、`profile`、`experience`、`skill`、`handoff` | `artifact.read`（含只读分享者） | `artifact.write` |
| `topic-memory` | `scope.read` | `scope.admin` |
| `prompt` | Prompt 读权限 | 当前 `scope.admin`（撤销后不可凭保留所有权修改） |
| 跨对象标签查询 | `scope.read` | — |

可以通过下文的 Python Client 或公开 API 管理标签。Dashboard 不提供通用的标签编辑或查询页面，只能为原子记忆添加或移除 `bootstrap-context` 这一个标签。

## 在 Dashboard 中选择会话启动记忆

带有 `bootstrap-context` 标签的在役原子记忆，是 Agent 宿主在会话启动时准备上下文的候选内容。例如，可以选入一条已审阅的记忆“使用 `make test` 运行测试”，以后不必重复说明。

1. 在 Dashboard 中打开**记忆**，选择 Scope，然后打开一条在役记忆的当前版本。**会话启动**显示这条记忆是否已选入，并列出它的其他标签。
2. 选择**选入会话启动…**，阅读说明后选择**确认选入**。选择**取消**不会发送写请求。
3. 如需撤销，选择**移出会话启动…**，然后选择**确认移出**。

选择的作用：

- 适用于使用当前 Scope 的新会话，以及直接引用当前 Scope 的其他 Scope。已经收到这条记忆的会话不受影响。
- 跟随这条记忆。在移除标签之前，后续版本会一直保持选入。更改标签不会产生新的内容版本，其他标签全部保留。
- 只让记忆成为候选。Agent 宿主必须已开启启动上下文，例如设置 [`POWERCONTEXT_CLAUDE_BOOTSTRAP_CONTEXT`](../integrations/claude-code.md) 或 [`POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT`](../integrations/codex.md)；6 条记忆的上限和字节预算仍然有效。Dashboard 不会更改宿主设置。

历史版本和非在役记忆只能阅读。更改选择需要该记忆的 `artifact.write` 权限；只有读取权限时只能查看状态。内容类型表示机密信息的记忆（如 `api-key`）不会进入启动上下文，因此 Dashboard 不提供选入操作。标签数量已达上限的记忆，需要先移除其他标签才能选入。

Dashboard 会重新读取标签和当前版本，然后才报告成功。你也可能看到以下提示：

| 提示 | 处理方式 |
| --- | --- |
| 打开这条记忆后，标签已被更改 | 另一个窗口或客户端先更改了标签，此页面没有保存任何内容。选择**重新读取启动状态**，确认标签后再试。 |
| 无法读取标签 | 状态未知，不等于未选入。选择**重新读取启动状态**。 |
| 没有收到可用的响应，或无法重新读取保存的标签 | 更改可能已保存，也可能未保存。先选择**重新读取启动状态**，再决定是否重试。 |

## 使用 Python Client

准备运行中的 Server 以及已有的 Scope ID 和制品 ID（请从 Dashboard 或 API 获取 ID，不要用标题代替）：

```bash
export POWERCONTEXT_TAG_SCOPE='已有的-scope-id'
export POWERCONTEXT_TAG_FAMILY='skill'
export POWERCONTEXT_TAG_ARTIFACT='已有的-artifact-id'
```

在已安装 `powercontext` 的环境中运行以下示例（启用认证时通过环境变量 `POWERCONTEXT_SERVER_AUTH_TOKEN` 传入 Bearer token）：

```python
import asyncio
import os

from powercontext.client import PowerContextClient
from powercontext.http import QueryArtifactTagsRequest, ReplaceArtifactTagsRequest


async def main():
    scope = os.environ["POWERCONTEXT_TAG_SCOPE"]
    family = os.environ["POWERCONTEXT_TAG_FAMILY"]
    artifact = os.environ["POWERCONTEXT_TAG_ARTIFACT"]
    async with PowerContextClient(
        "http://127.0.0.1:8000", token=os.getenv("POWERCONTEXT_SERVER_AUTH_TOKEN")
    ) as client:
        current = await client.get_artifact_tags(scope, family, artifact)
        if current is None:
            raise RuntimeError("An unconditional read must return the current tag set")
        saved = await client.replace_artifact_tags(
            scope, family, artifact,
            ReplaceArtifactTagsRequest.model_validate({"tags": ["customer-a", "release"]}),
            expected_etag=current.etag,
        )
        print(saved.tag_set.model_dump(mode="json")["tags"])
        matches = await client.query_artifact_tags(
            scope, QueryArtifactTagsRequest.model_validate({"tags": ["CUSTOMER-A"]})
        )
        print([item.target.model_dump(mode="json") for item in matches.items])


asyncio.run(main())
```

Atomic Memory 使用同一套 `get_artifact_tags` / `replace_artifact_tags` 方法，传入 `family="atomic-memory"` 与列表或搜索返回的 `artifact_id`。

> [!NOTE]
> 迁移前的 entry 标签接口仍接受旧 `(scope_id, artifact_id, entry_id)` 并在 API 层映射到对应新制品（迁移时已不在旧当前 manifest 中的条目无法通过该逻辑入口定位；新记忆不再生成旧 entry ID）。详见[使用 Atomic Memory](atomic-memory.md)。

## HTTP 接口与检索过滤

| Method | Path | 用途 |
| --- | --- | --- |
| `GET` / `PUT` | `/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/tags` | 读取或替换制品标签 |
| `GET` / `PUT` | `/v1/scopes/{scope_id}/artifacts/memory/{artifact_id}/entries/{entry_id}/tags` | 兼容读写迁移前 entry 的标签 |
| `POST` | `/v1/scopes/{scope_id}/artifact-tags/query` | 跨制品类型精确查找标签对象 |

### 条件写入与检索过滤

- **乐观锁写入**：`PUT` 提交 `{"tags":["customer-a","release"]}` 并通过 `If-Match` 携带 `GET` 返回的 `ETag`。缺少 `If-Match` 返回 **428**，过期或错配返回 **412**，条件 `GET` 未变更返回 **304**（`tag_digest` 仅作规范化摘要，不能替代 `ETag`）。
- **制品列表筛选**：支持重复 `tag` 参数与可选 `tag_match=all|any`（如 `/v1/scopes/{scope_id}/artifacts/skill?tag=release&tag=customer-a&tag_match=all`）；未传 `tag` 时不能单独传 `tag_match`。
- **Atomic Memory 检索筛选**：list/search 传入以下字段（`/v1/memory/search` 等兼容入口仍支持旧 `tag_filter`）：

```json
{"tags":["customer-a","release"],"tag_match":"all"}
```

全文和向量检索均先应用权限与标签过滤，再限制候选数与重排（仅返回在役记忆）。当前 SQLite 和 OceanBase 的 Atomic Memory 向量搜索采用精确距离排序，计算量随候选向量数和维度增长。

### 跨类型标签查询与分页

- **查询与排序**：`artifact-tags/query` 返回精确 Artifact 引用，按制品类型、对象类型、制品 ID、对象 ID 排序。省略 `families` 时查询全部受支持类型（不含旧 `memory` 集合），也可显式筛选如 `{"tags":["release"],"families":["atomic-memory","skill"]}`。标签在内容更新与服务重启后持久保留。
- **游标分页**：翻页时原样传回 `next_cursor` 并保持 Scope、过滤条件和调用方一致。游标有效期 1 小时，无效或不匹配返回 **400**，过期返回 **410**；单页一致，跨页不固定数据库快照。

## 标签规则与存储

- **数量上限**：单制品默认上限 32 个（`POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_PER_ARTIFACT`，范围 1–256）；单次查询默认上限 16 个（`POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_QUERY_LABELS`，范围 1–64）。
- **字符与规范化**：每个标签含 1–64 个 Unicode 码点，首尾不可有空白，禁止控制字符、代理字符或未分配字符。匹配键经 NFC 规范化并做 Unicode case folding（上限 128 码点），显示保留原始写法；规范化后重复的标签（如 `Straße` 与 `STRASSE`）会导致整次请求失败。
- **元数据边界**：标签仅作 Scope 内检索元数据，不进入模型提示词、Skill 包 frontmatter 或发布/导入内容，发布副本不继承源对象标签。非在役记忆的标签仍保存在权威标签表中，重建搜索索引不会删除。
- **合并标签继承**：Atomic Memory 合并结果的初始标签取自各输入；去重后超出上限时，优先保留被更多输入共同携带的标签，再按规范化键的 Unicode 码点顺序补足（与输入顺序无关，可复现）。被合并输入保留原完整标签，恢复后随之生效。

<details>
<summary>展开查看底层表结构与备份顺序</summary>

- **表结构与索引**：所有标签关联存储在 `pc_artifact_tags` 表并通过外键关联制品 head，同时保存完整规范化键与 32 字节 SHA-256 键摘要索引（兼容 OceanBase 外键列长度与 3072 字节索引限制），查询时双重校验。
- **备份与恢复**：相同集合重复替换保留关联时间；已有制品无需回填，默认为空。备份须包含此表，恢复时安排在 Artifact heads 之后。

</details>

完整请求与响应结构见 Server 的 [HTTP API 参考](/api)。
