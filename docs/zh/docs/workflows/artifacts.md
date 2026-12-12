---
title: 管理 Artifact
description: 读取当前与历史版本，并按 Artifact 家族选择修改方式。
---

# 管理 Artifact

Artifact 用于保存带版本的结果。七个 Artifact 家族（Atomic Memory、Topic Memory、Experience、Skill、Handoff、Profile 和 Prompt）共用同一套 REST 外层路径，但各自有不同的写入、校验和生命周期规则。

## 创建和替换

直接写入 Artifact 主要使用以下两个接口，两者都会生成不可变 Revision，并返回新的 head 和 `ETag`：

| 操作 | 路由 | 语义 |
| --- | --- | --- |
| Create | `POST /v1/scopes/{scope_id}/artifacts` | 按请求体中的 `family` 和 `content` 创建 Artifact 及 Revision 1。除 Handoff 外由服务端生成 `artifact_id`。 |
| Replace | `PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}` | 完整替换指定 Artifact，生成下一条 Revision。必须使用当前 head 的 `If-Match`。 |

请求体按 `family` 区分结构，不同家族的内容不能混用：

- **Atomic Memory**：提交完整的 `kind` 和 `text` 正文；旧 `family=memory` 集合的 Create/Replace 会返回 `422 legacy_memory_operation_unsupported`。
- **Handoff**：在 Scope 内为单例；已存在时 Create 返回 `409`，请改用 Replace。
- **并发校验**：Replace 缺少 `If-Match` 返回 `428`，ETag 过期返回 `412`，接口不执行自动合并。

## 查看当前内容和历史

使用 [API 契约](../develop/http-api.md)中的 Scope 路由：

| 操作 | 路由 |
| --- | --- |
| 列举一个家族 | `GET /v1/scopes/{scope_id}/artifacts/{family}` |
| 读取当前 head | `GET /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}` |
| 列举版本 | `GET /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/revisions` |
| 读取精确证据 | `GET /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/revisions/{revision}` |

引用结果或向另一个 Agent 交付时，保留家族、Artifact ID 和精确 Revision。
当前 head 可以前进，历史 Revision 保持不变。

## 使用 Stable Handle 命名精确 Revision

Stable Handle 为一个精确的 Artifact Revision 提供人类可读、Scope 内有效的名称。通过
`PUT /v1/scopes/{scope_id}/artifact-handles/{family}/{key}` 创建绑定，并通过同一路由的 `GET` 解析绑定。

绑定提交后永久生效，无法更新、释放或删除：

- **幂等与冲突**：重复提交完全相同的绑定是幂等的；将同一 key 绑定到不同 Artifact Revision 会返回 `409 Conflict`。
- **错误更正**：绑定前请核对 family、Artifact ID、Revision 和 key；若绑定有误，请改用新的 key。

### 来源字段与接口参考

- **`sources` 字段**：保留每条来源的 `source_type` 和 `source_id`（包括 `note` 等动态注册类型），读取列表、详情与历史版本时应把 `source_type` 当作开放字符串处理。
- **Unicode 与空格**：`source_id` 保留采集时接受的 Unicode 字符和内部空格（例如 `用户偏好`、`release notes`）。Python Client 直接返回字符串，无需访问枚举 `.value`。
- **Topic Memory 通用写入**：创建和替换直接提交完整的 `title`、`summary` 和 `detail`，不经过语义生成；专用搜索与范围化读取见[使用 Topic Memory](topic-memory.md)。
- **API 详情**：完整字段、响应模型与示例见[完整 HTTP API 参考](/api/)，鉴权与并发控制见 [HTTP API 使用说明](../develop/http-api.md)。

## 检索相关的当前 head

调用 `POST /v1/scopes/{scope_id}/artifacts/{family}/search` 可在单个 Scope 内按相关性检索，返回完整内容与精确 Revision（可选评分仅属于本次响应）。

- **支持范围**：内置入口支持 Experience、托管 Skill、Topic Memory 和 Atomic Memory。
- **细节参考**：准入条件、阈值与故障行为见[检索 Artifact](search-artifacts.md)，Topic 与 Atomic 的 RRF 参数见[融合算法与参数](search-fusion.md)。

## 按对应工作流修改

- [Atomic Memory](atomic-memory.md)：创建、修订、遗忘、合并与恢复独立记忆。
- [Topic Memory](topic-memory.md)：直接提交完整主题内容，或按精确 Revision 读取主题。
- [Experience 与 Skill](experience-and-skill-lifecycle.md)：发布或导出前检查并批准 Candidate。
- [Handoff](handoff-with-codex.md)：检查并提交当前工作边界。
- [Prompt](manage-prompts.md)：在一个 Scope 内自定义操作提示词。
- [标签](manage-artifact-tags.md)：组织逻辑 Artifact；旧 Memory entry target 可映射到迁移后的 Artifact。

直接通过 REST 替换内容时，先读取当前 `ETag`，再通过 `If-Match` 发送。
缺少前置条件返回 `428`，head 已过期返回 `412`。重新读取并协调内容后再重试。
Candidate 审核使用独立的 `expected_version` 契约。两类操作都会检查所选目标的访问权限。
