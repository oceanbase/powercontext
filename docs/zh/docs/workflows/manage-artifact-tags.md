---
title: 使用标签整理内容
description: 为 Scope 内的逻辑制品添加标签，通过精确标签过滤查找当前内容。
---

# 使用标签整理内容

本指南面向需要按业务维度归类和筛选制品的开发者，说明如何通过 Python Client 与 HTTP API 为 Scope 内的 Artifact 读写标签、执行精确过滤，以及理解标签的权限与存储规则。

标签绑定在制品的逻辑 ID 上，读写标签不会产生新正文 Revision，也不改动 lineage 或检索向量。Dashboard 支持管理 Atomic Memory 的启动选择；其他标签编辑及 Scope 范围查询通过 Python Client 或 HTTP API 管理。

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

## 为会话启动选择记忆

在**记忆**中打开详情，使用**会话启动**区域。区域分别读取选中记忆的标签和编辑权限。
标签读取失败不代表未选择；权限检查失败不会抹掉已知的选择状态。只有当前活跃版本可编辑。

选择**加入启动候选…**或**移除启动选择…**，阅读说明后确认。取消不会发送写请求。
Dashboard 使用已登录会话，页面脚本不携带凭据。操作仅修改 `bootstrap-context`，保留其他标签及其
显示拼写，不创建内容 revision。选择跟随同一逻辑记忆的后续版本。历史页面展示的是逻辑记忆的当前标签，
不是历史标签记录。

选择保存在记忆所属的 Scope。启用启动上下文且具有充分 Scope 访问权限的会话，可能直接使用或通过直接
Context Reference 消费它。选择不会启用宿主，也不保证注入，Runtime 类型过滤、候选数量和字节预算仍然生效。
秘密 kind 不能通过此区域添加选择；已有选择可在正常权限和标签容量约束下移除。kind 过滤不代表正文安全审查。

移除影响新建的 bootstrap 事件。已经准备、处于 pending 的事件仍可能重建原有精确引用，已经交付的上下文
不会撤回。验证选择变化时使用新的 event ID。

更新将标签 GET 返回的不透明 ETag 放入 `If-Match`。冲突保留其他操作的标签，要求重新读取并确认。
内容 revision、生命周期状态版本检查与标签事务分开，不构成联合快照，也不能排除读取之间的变化。
回读发现记忆变化时，标签可能已经保存，Dashboard 不会自动回滚。标签 ETag 描述内容，修改后恢复标签
可能恢复原 ETag，因此不能保证严格只执行一次或识别全部中间修改。

条件 PUT 返回冲突时，本次更改未写入，先前读取的标签不再作为当前选择状态展示；
需要重新读取以核实其他操作留下的状态。

成功需要明确的写入成功响应，并核实完整标签集合、当前 revision、active 状态和状态版本。
超时或响应丢失不会自动重试；重新读取只报告当前状态，不推断是哪次操作造成的。写入被接受但核实失败时，
区域会明确说明。登录恢复返回安全的 GET 地址，不重放写请求。

更新后的完整集合必须满足部署标签上限。添加时不会删除普通标签。管理员调低上限后，即使移除启动标签，
剩余标签仍超限也可能被拒绝，需要使用现有标签工作流清理。重新读取区域保留外部搜索和分页上下文；
**打开当前版本**会显式导航到当前版本，同时更新 URL 和正文，保留已校验的搜索、筛选和分页，
并清除与旧版本绑定的比较和版本游标参数。

脚本不可用时，详情页提供独立全页设置视图的入口。该视图使用相同的授权、条件写入和回读规则；
提交成功或被拒绝时都能在无需脚本的情况下渲染结果状态，并展示 Scope、记忆标识、审阅版本和最多 2000 个字符的
转义正文预览。登录恢复返回此设置页并保留已校验的浏览上下文，包括未显式指定记录的 Notes 列表或搜索地址。
区域中的**重新读取状态**链接执行 GET。
刷新 POST 结果页时，浏览器可能提示重新提交旧表单，应改用**重新读取状态**。标签 ETag 不是一次性凭据；
标签改变后又恢复原集合时，旧表单仍可能被接受。
独立设置页链接在加载完成、请求失败或响应损坏后仍然可用。
