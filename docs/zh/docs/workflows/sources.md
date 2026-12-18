---
title: Sources 与采集
description: 采集证据、查看 Source 记录并配置后续处理。
---

# Sources 与采集

本指南面向构建上下文采集链路与自定义数据源的开发者，说明如何采集原始证据、查看 Source 记录、配置正文大小上限，以及声明证据权威性与精确位置引用（`locator`）。

Sources 在信息被筛选为长期知识之前保留原始证据：Content Source 保存采集文本，其他 Source 类型引用 Connector 提供的外部材料，Work Contract 与 Task Outcome 也会写入对应 Source 记录。

## 采集与检查

1. **写入 Content Source**：选择已有 Scope，参考 [API Quick Start](../develop/api-quickstart.md) 通过 `POST /v1/sources/content` 采集内容并保留返回的 Source 引用。
2. **浏览与读取**：用 `GET /v1/scopes/{scope_id}/sources` 浏览 Source journal，再用 `GET /v1/scopes/{scope_id}/sources/{source_type}/{source_id}` 读取单条详情。
3. **提炼长期知识**：配置生成模型并启用定时处理或手动执行 Memory flush，详见[启用提取与向量搜索](../get-started/configure-models.md)。

### `metadata` 返回约定

- **原样返回**：列表接口在每个条目上返回、详情接口在记录本身返回随 Content Source 写入的 `metadata`。
- **空值区分**：无调用方元数据的记录（含历史记录）返回 `{}`；连接不支持该字段的旧 Server 时可能返回 `null`，仅显式 `{}` 表示无元数据。
- **身份隔离**：`metadata` 不参与 `content_digest`、Source 身份或 journal position 计算。

采集成功即表示证据已持久化保存，后续是否提炼为记忆取决于后台处理与模型提取结果。追溯结果时请保留原始 Source 引用，避免在同一身份下篡改内容重提。

## Source 正文大小上限

单条 Content Source 默认上限 20 万字符，可通过 `POWERCONTEXT_SERVER_SOURCE_CONTENT_MAX_CHARS`（`1`–`1000000`）调整。

调用 `GET /v1/source-limits` 读取当前生效的 `source_content_max_chars`；超限写入返回 `422 invalid_request` 并提示当前上限。

- **适用范围**：覆盖单条采集、批量采集的每一项、Working Note，以及 `source_type: content` 的 `POST /v1/scopes/{scope_id}/sources`。字符串按原始字符数计算，其他 JSON 值按规范化 JSON 字符数计算。
- **调低上限影响**：调低上限不影响历史记录的读取与后续处理，仅校验新写入。

> [!WARNING]
> 内置集成与 Gateway 目前仍按 20 万字符上限准备采集，尚未动态读取 `GET /v1/source-limits`。将上限调低于 20 万时，可能拒绝介于新上限与 20 万之间的写入。

## 采集一段对话

将下面的 JSON 对象序列化为字符串，通过 `POST /v1/sources/content` 的现有 `content` 字段提交。
批量接口 `POST /v1/sources/content/batch` 的每一项也可使用同样的字符串。

```json
{
  "type": "powercontext.session.v1",
  "session_id": "session-123",
  "messages": [
    {"role": "user", "content": "把示例保留在指南里。"},
    {"role": "assistant", "content": "我移动了示例。"}
  ]
}
```

为每段提交使用一个稳定的 `source_id`。实时采集应在收到 Assistant 最终文本后提交。
导入历史对话时，把一轮或多轮对话按时间顺序放在同一个 `messages` 数组中。两种角色均可连续出现，
也均可出现在首位。调用方在提交前应对两种角色的文本应用隐私过滤。

顶层 `type` 值属于 `powercontext.session.` 命名空间时声明会话 Source。将 `type` 放在首位，
服务端即可在后续 JSON 格式有误时识别会话声明。普通文本、使用其他类型值的 JSON，以及没有顶层会话标记的
JSON 均按原始文本采集。

会话序列化后的总长最多 48,000 字符，包含 JSON 转义和空白。加上紧凑 UTF-8 JSON 序列化的元数据，合计最多
56,000 字符。原子记忆默认输入预算为 64,000 估算 tokens。较低的配置预算或较长的自定义提示词可能使已接收的
单条 Source 超出处理预算，导致 journal cursor 停在原位，直至修正配置。

`session_id` 须为不超过 256 字符的非空白文本；
消息数量为 1–512 条，每条消息包含 `user` 或 `assistant` 角色和非空白的 UTF-8 文本。未知字段、重复的
JSON 对象键、不支持的会话版本及超限返回 HTTP 422。批量请求被拒绝时，本次提交的 Source 均不写入。
较长的历史对话可分段，每段使用不同的 Source ID。单条消息必须能装入一个会话文档。

两个读取接口均返回原始字符串。完全相同的重试沿用原 Source 引用和 journal position。原先按原始文本采集的
Source 在重试时继续沿用原有解释，即使其正文形似无效会话。便携包恢复在写入前校验已标记会话。
同一身份下内容或元数据不同则返回 HTTP 409。不同身份的片段即使内容重叠，也会分别存储。
原子记忆、主题记忆和 Profile 均使用结构化角色。Assistant 的观察提供上下文，工作完成声明须有佐证。
Profile 更新须有用户证据。

部署生效的 Content Source 上限也适用于序列化后的会话。

## 选择采集入口

- **Agent Prompt Hook**：在[接入指南](../integrations/index.md)中开启对应宿主的采集开关。
- **历史 Codex Prompt**：Server 运行期间可执行 `powercontext import-sessions --host codex` 从 `CODEX_HOME` 或 `~/.codex` 导入历史用户 Prompt（支持写入远程 Server）。命令写入普通 Content Source，在 Codex home 下维护与目标 Server 绑定的持久 checkpoint，跳过无法解析 Scope 的 workspace，可先用 `--dry-run` 预览。
- **文件与对象存储**：使用 [OpenDAL Connector](ingest-text-files-with-opendal.md)。
- **Scope Profile 主体证据**：按 [Scope Profile](use-profiles.md) 写入。
- **应用或评测事件**：使用对应适配器；[Bub 采集](../integrations/evaluation.md)须显式启用。

## 声明 Source 权威性

受信任的 adapter 或部署代码可在 Source Definition 上附加可选的 `memory_evidence`（`MemoryEvidenceDeclaration`），声明材料可信度：

- **`authority`**：`untrusted`、`user_asserted`、`repository_attested` 或 `system_attested`。
- **`verification`**：`unknown`、`verified` 或 `not_verified`。
- **信任边界**：仅能由 adapter 或部署代码声明，不能来自 Source 正文、引用、模型输出或检索排名。

```python
from powercontext.sources import AdapterSourceDefinition, MemoryEvidenceDeclaration

definition = AdapterSourceDefinition(
    existing_adapter,
    memory_evidence=MemoryEvidenceDeclaration(
        authority="repository_attested",
        verification="not_verified",
    ),
)
```

远程 Source observation 在受信任部署代码中按精确 Definition 名称、版本与 manifest fingerprint 配置同一声明；缺失、无效或不可用时解析为 `untrusted`/`unknown`，不阻塞采集或检索。

每个 Memory revision 都会记录当时接受的声明与精确 Source 证据作为权威事实（旁路索引属于派生数据，可直接重建）；声明不影响排序权重、检索分数或访问权限。按精确 revision 读回声明：

```python
from powercontext.builtin.runtime import AtomicMemoryEvidenceAnnotation

memory = runtime.atomic_memory.for_scope(scope_id)
annotation: AtomicMemoryEvidenceAnnotation = await memory.evidence(artifact_id, revision=3)
for source in annotation.sources:
    print(source.source_ref.source_type, source.declaration.authority, source.declaration.verification)
```

无法佐证的声明解析为 `untrusted`/`unknown`；若记录与精确 Source 材料不一致，抛出 `AtomicMemoryEvidenceError`（属于 `PowerContextError` 家族）。Source 读写受[Scope 与访问策略](scopes-and-access.md)约束。

<details>
<summary>展开查看 Observation Manifest 序列化与 Alias 校验边界</summary>

- 即使模型禁止额外字段，使用 `validation alias` 也不要求 Worker 改写已序列化的键名。
- 对于 `Union` 类型，只要另一分支的等价扁平基础字段 schema 兼容覆盖 alias 分支的序列化输出，即可继续保留 validation manifest。
- 无法确认分支覆盖时改用 serialization schema，但默认值为 `null` 的字段除外：该字段允许在 payload 中为 `null`，不能用改名形态替换已接受的 manifest；若确需按 alias 输出此类字段，嵌套模型须显式按 alias 序列化以保持键一致。
- 修改已注册 Definition 的序列化格式时，必须升级到新的 Definition 版本。

</details>

## 引用 Source 中的具体位置

Source 引用可附带可选的 `locator`（使用 `name` 代替 `source_type` 的 HTTP 输入同样支持）。Source 身份仍由 `(source_type, source_id)` 唯一确定，`locator` 仅标注证据位置：

```json
{
  "source_type": "document",
  "source_id": "design-note",
  "locator": {
    "kind": "line_range",
    "start_line": 40,
    "end_line": 55,
    "heading_path": "架构 / 约束"
  }
}
```

### 支持的 Locator 类型

| `kind` | 字段与约束 | 校验行为 |
| --- | --- | --- |
| `sequence` | 严格非负整数 `sequence`（当前 journal 从 1 开始） | 须与该 Source 实际记录一致，否则拒绝；零值与省略 locator 可区分 |
| `line_range` | 严格正整数 `start_line`、`end_line`（闭区间，跨度 1–200 行）；可选 `heading_path`（上限 1024 Unicode 字符） | 非法范围返回 `invalid_request`；倒置或超跨度在详情中返回 `source_locator_range`，不静默截断 |

`line_range` 行号对应适配器解码后的准确文本，不引入字节偏移量。

### 提取与传播行为

- **自动附加与原样保留**：Atomic Memory 提取会为内置 Content Source 及无更细位置的 Source 按持久化采集位置附加 journal locator；若适配器在 `LocatedTextEvidence.locator` 中上报 sequence locator，则以实际持久化 journal 位置为准。适配器上报的行范围会随远程 Worker observation 原样保存并在提取时保留，须对应准确证据文本。
- **全链路透传**：`locator` 随 Candidate 负载、Artifact 血缘、Handoff 引用、HTTP/MCP 读取及便携备份导出恢复全程保留。同一 Source 的不同位置视为不同引用；省略 `locator` 时序列化保持向后兼容，精确 Artifact Revision 与 Source 使用校验继续生效。

<details>
<summary>展开查看插件 Schema 版本要求与 v1_5_0_004 数据库迁移细节</summary>

- **插件 Schema 演进**：`TextEvidence`（别名 `TextEvidenceV1`）保留原有结构；需要上报位置的插件须显式采用 `LocatedTextEvidence` 并先升级 Source Definition 版本再注册。内置 Content 与 OpenDAL 的 v1 定义保持不变，其 journal locator 在提取时附加。读取时不扫描文本或回填推测位置。
- **数据库迁移与备份兼容**：Server 修订 `v1_5_0_004` 新增可选表 `pc_artifact_source_locators`，按 Artifact Revision 与来源序号关联。已有托管库须在启动前按[数据库迁移流程](../operate/database-migrations.md)升级，不重写已有血缘行。Atomic Memory 向量不含位置元数据，升级不导致向量失效；Handoff 新增 locator 会改变内容摘要。旧版程序会拒绝含新 `artifact_source_locator` 记录的便携备份，不含该记录的旧备份继续受支持。

</details>
