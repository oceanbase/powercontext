---
title: HTTP API
description: 通过 HTTP 调用 PowerContext Server，并找到完整 OpenAPI 契约。
---

# HTTP API

HTTP API 是访问 PowerContext Server 的语言无关接口，默认 base URL 为 `http://127.0.0.1:8000`。

如果要将 PowerContext 接入自己的 AI 应用，建议先完成[HTTP API 生命周期教程](api-quickstart.md)。本页作为路径、契约和错误语义参考。

## 查看契约

本地未启用鉴权的 Server 运行后，打开 `/docs` 查看交互式 Scalar API 参考，或访问 `/openapi.json` 获取该进程实际提供的契约。

仓库契约源文件位于 [`openapi/powercontext.yaml`](https://github.com/oceanbase/powercontext/blob/master/openapi/powercontext.yaml)，生成客户端或核对字段时以此为准。

- **启用鉴权后的 `/docs`**：参考页仍可公开渲染，但在页面内直接发起接口请求时仍需鉴权。
- **启用鉴权后的 `/openapi.json`**：要求携带 `Authorization: Bearer <token>` 请求头。请通过带鉴权的命令或可信代理下载，不要把 token 放进 URL。

## 不触发就绪探测的连接身份

`GET /v1/connection/identity` 返回 `server_id`、`authentication`（`disabled`/`authenticated`）、`access_mode` 和可为空的 `principal`（SDK 对应 `get_connection_identity()`）。

- **低开销校验**：沿用请求鉴权与 `access.self`，不要求 `server.observe`，也不触发模型或 Provider 就绪探测。
- **匿名与异常边界**：仅当认证与 Access 强制授权均关闭时才返回匿名身份；401、403 或 503 均属于请求异常。服务就绪检查仍使用 `/health/ready`。

## 请求鉴权

默认的 loopback 安装不启用鉴权。启用鉴权后，所有 API 和 MCP 请求都需携带 Bearer 请求头：

```http
Authorization: Bearer <token>
```

下文示例使用两个可选 shell 变量：

```bash
POWERCONTEXT_URL=http://127.0.0.1:8000
POWERCONTEXT_AUTH_HEADER="Authorization: Bearer ${POWERCONTEXT_CLIENT_API_TOKEN}"
```

未启用鉴权时，去掉命令中的 `--header "$POWERCONTEXT_AUTH_HEADER"`。`/health/live` 和 `/health/ready` 始终公开；开放远程访问前请阅读[部署 Server](../operate/deploy-server.md)。

启用鉴权后，下载当前进程的 OpenAPI 契约：

```bash
curl --fail \
  --header "$POWERCONTEXT_AUTH_HEADER" \
  --output powercontext-openapi.json \
  "$POWERCONTEXT_URL/openapi.json"
```

## 保存并搜索一条 Memory

将 `POWERCONTEXT_SCOPE_ID` 设为 `create_scope` 返回的已有 ID 并在跨会话间复用（会话 ID 不能替代持久项目身份）。

保存一条已整理好的 Memory：

```bash
curl --fail \
  --request POST \
  --header 'Content-Type: application/json' \
  --header "$POWERCONTEXT_AUTH_HEADER" \
  --data "{
    \"scope_id\": \"${POWERCONTEXT_SCOPE_ID}\",
    \"kind\": \"decision\",
    \"text\": \"公开 API 保持异步。\"
  }" \
  "$POWERCONTEXT_URL/v1/memory/remember"
```

响应的 `records` 返回每条记忆的 `artifact`、正文、状态和 `state_version`。

后续按精确 `ArtifactRef` 查历史、用通用 Artifact 接口加内容 ETag 编辑、用 Atomic Memory 接口遗忘或恢复，见[原子记忆](../workflows/atomic-memory.md)。

在同一个 Scope 中搜索活跃记忆：

```bash
curl --fail \
  --request POST \
  --header 'Content-Type: application/json' \
  --header "$POWERCONTEXT_AUTH_HEADER" \
  --data "{
    \"scope_id\": \"${POWERCONTEXT_SCOPE_ID}\",
    \"query\": \"公开 API\",
    \"limit\": 5
  }" \
  "$POWERCONTEXT_URL/v1/memory/search"
```

`POST /v1/memory/search` 和 `POST /v1/context/prepare` 的 `query` 默认最多允许 8192 个 Unicode 码点，首尾空白也计入长度。
超过[配置上限](../operate/configuration.md)（`POWERCONTEXT_SERVER_RECALL_QUERY_MAX_CHARS`）时，Server 在检索前返回 HTTP `422`。
OpenAPI 和生成的 SDK 对这两个接口的查询均不设固定的 `maxLength`。如果旧版 SDK 限制了可发送的查询长度，请升级 SDK。
Server 在解析前按字节检查整个 HTTP 请求体（`POWERCONTEXT_SERVER_HTTP_MAX_REQUEST_BODY_BYTES`），超限返回 HTTP `413`。
Embedding 模型的输入 Token 上限、宿主的提示词长度限制、Memory 正文写入上限和响应预算 `max_bytes` 均独立生效。

调高上限可以提交更多文本，文本检索的排序规则保持不变。长日志里的无关词项可能淹没末尾的问题。
把查询精简为相关报错和一个具体问题，通常更容易找到相关结果。

## Scope 内的操作提示词

操作提示词使用 `family=prompt`，遵循 Artifact 的 Scope 权限边界。

### 权限与读取

- **读写权限**：启用 Access 后，创建、替换、切换 Auto 和恢复历史版本均需 `scope.admin`；读取当前内容或历史版本需 `artifact.read`。Scope 读取角色继承提示词的读取和使用权限，创建者拥有该逻辑 Prompt；目前不支持直接分享 Prompt 角色。
- **读取当前配置**：`GET /v1/scopes/{scope_id}/prompts/{prompt_key}` 只读不写入、不触发推理，需 `scope.read`（已有保存记录时另需 `artifact.read`）。未启用的操作仍可查看；外部注入组件自行管理提示词，其 `effective` 和 `builtin` 均为 `null`。
- **写回注意**：读取结果不能直接原样写回；保存 Auto 模式时，`powercontext.prompt.v1` 的 `instructions` 和 `demonstrations` 保持为空。

`GET /v1/scopes/{scope_id}/prompts/{prompt_key}` 的核心返回字段：

- **`mode`、`status`、`reason`**：当前模式，以及该操作是否支持自定义。
- **`effective`**：Custom 返回 Scope 保存的指令和示例。Auto 使用内置指令时返回其正文，使用部署指导时返回 `null`。
- **`builtin`**：当前部署的内置指令、版本及适用 profile（如记忆抽取匹配 `coding` 或 `conversation`）。
- **`artifact` 与 `artifact_etag`**：已保存版本引用与条件更新标记（首次保存前均为 `null`；保存为 Auto 后仍保留版本引用，实际指令来自运行时）。
- **`system_prompt_id` 与 `system_prompt_version`**：当前 key 生效的部署条目标识和版本，响应省略部署指导正文。

Prompt 内容使用 `powercontext.prompt.v1`。拥有 `server.admin` 权限的管理员可在
`/v1/scopes/{scope_id}/prompt-assignment` 读取和更新独立绑定。PUT 比较 `expected_revision` 与当前绑定版本。

### Dashboard 编辑与版本回滚

`/dashboard/prompts` 展示所有已配置 Prompt。其中 `profile.generate` 支持在页面内直接编辑（入口：**Profile → 画像生成提示词**），其他 Prompt key 保持只读：

- **编辑与保存**：选择 Scope 后可查看 Auto/Custom 模式、生效指令、内置默认值、能力状态及已保存版本。首次切到 Custom 时以内置默认值为起点；保存新版本不会调用推理、启用生成或重处理历史 Source。
- **冲突与能力限制**：创建冲突（`409`）和版本冲突（`412`）会保留草稿并把提交目标更新为最新 ETag。`enforced` 模式下写入需 `scope.admin`。仅当 `profile.generate` 能力为 `supported` 时允许保存 Custom 指令；能力为 `disabled` 时可查看并切回 Auto，不能保存新 Custom 指令。
- **历史与回滚**：通过 `GET /v1/scopes/{scope_id}/artifacts/prompt/{prompt_key}/revisions` 查看不可变历史，通过 `POST /v1/scopes/{scope_id}/prompts/{prompt_key}/demonstrations` 生成可编辑示例（不自动保存）。回滚时先读历史版本再携带当前 `If-Match` 替换，生成新版本（如当前版本 3 恢复版本 2 会创建版本 4）。恢复 Auto 使用当前部署的内置指令；定时与手动推理共用同一配置。

## 把一个逻辑 Handoff 授予接收者

`scope_id` 仅标识数据分区，访问权限需通过 Binding 显式授予。Handoff owner 或获授权的 delegator 可创建一个 Binding，将逻辑 committed Handoff 授予接收者的已认证 Principal：

```bash
curl --fail \
  --request POST \
  --header 'Content-Type: application/json' \
  --header "$POWERCONTEXT_AUTH_HEADER" \
  --data '{
    "subject": {"type": "user", "id": "idp:user-b", "description": "用户 B"},
    "resource": {
      "type": "artifact",
      "scope_id": "project:example",
      "identity": {"family": "handoff", "artifact_id": "handoff-42"},
      "selector": null
    },
    "role": "handoff.receiver",
    "idempotency_key": "handoff-42-to-user-b"
  }' \
  "$POWERCONTEXT_URL/v1/access/bindings/create"
```

### 接收者可见范围与 Access 接口

接收者可读取并确认该 Handoff 的历史、当前及未来 Revision，但仅能对已绑定的逻辑 Handoff 请求 `latest`。

调用 `continue` 时会自动展示并检查不可变 manifest 中的 citation，无需逐条创建 Binding；但不会授予通用 Source、Memory、Artifact 或父 Scope 访问权。

常用 Access 管理接口：

| 路径 | 用途与约束 |
| --- | --- |
| `/v1/access/me` | 查询当前已建立的 Principal、Access 模式、Provider 能力及各 Artifact Family 启用状态 |
| `/v1/access/check` | 检查由 `all` 或 `any` 组合的权限要求 |
| `/v1/access/resources/list` | 列出当前身份已获授权的资源，隐藏未授权对象 |
| `/v1/access/bindings/create` | 按授权者与 `idempotency_key` 幂等创建 Binding；撤销时须提交 `binding_id` 与 `expected_version` |
| `/v1/access/bindings/replace` | 原子撤销不可变 Binding，并以相同 Resource 和 role 创建后继 Binding（角色通过 `many_per_resource` 或 `one_per_resource` 声明数量约束） |
| `/v1/access/audit/list` | 供 Server 管理员查看关系变更与决策事件；代办执行时同时记录独立的 effective `principal` 与可信 `actor` |

### Resource 模型与跨 Scope 发布

- **三类 Resource Kind**：Access 契约仅使用 `server`、`scope` 和 `artifact`。Artifact Resource 使用逻辑身份 `{family, artifact_id}`（不含 Revision）；Atomic Memory 逐条独立授权，不使用 entry selector（旧 `memory_entry` selector 仅用于迁移前身份）。未知 Family、未实现生命周期的 `prompt` 或不匹配的 selector/role 均会拒绝创建 Binding。
- **跨 Scope 发布**：统一使用 `POST /v1/artifact-publications`。请求指定精确 source Revision，但授权检查逻辑身份上的 `artifact.share` 与目标 Scope 上的 `scope.admin`，同时记录实际复制的精确 Revision 与 provenance。host-local 本地副本受对应 Scope 与 Artifact 权限保护。
- **不支持跨 Scope 发布的 Family**：Atomic Memory 不支持跨 Scope 发布；Prompt 发布返回 `422 / artifact_publication_unsupported`。要在另一个 Scope 配置 Prompt，请用 `POST /v1/scopes/{scope_id}/artifacts`（指定 `family=prompt` 和已注册 `prompt_key`）创建，并用 `PUT /v1/scopes/{scope_id}/artifacts/prompt/{prompt_key}` 加 `If-Match` 更新。

### Skill 生命周期与多用户鉴权

标准 Skill 生命周期复用同一套 Access 边界，所有公开 API 都在查询或文件系统操作之前完成鉴权检查：

| 操作 | 所需权限 / 凭据 |
| --- | --- |
| Library 列表 | `scope.read` |
| 生命周期变更 | `artifact.write` |
| Package manifest / 下载 | `artifact.read` |
| Package proposal | `scope.contribute`（替换已有 Skill 时另需 `artifact.write`） |
| Usage capture | `scope.contribute` 与 `artifact.read` |
| 远端 target 管理 | `scope.admin`（发布精确 Revision 另需该 Skill 的 `artifact.read`） |
| Target 注册与 Receiver 同步 | 注册用一次性 enrollment code；reconcile / download / receipt 使用独立签发的 `TargetBearerAuth` |

> [!NOTE]
> 内置静态 token 仅代表单个本地管理员，无法区分多用户。多用户部署需为每位调用者认证独立 Principal 并接入 Authorization Provider。HTTP 与 MCP 共用同一鉴权策略；MCP 列表可见的工具在调用时仍受当前身份权限约束。

## 查找操作

| 领域 | 主要路径 | 用途 |
| --- | --- | --- |
| 健康与能力 | `/health/*`、`/v1/capabilities` | 探测部署状态并查看已启用的 Runtime 行为 |
| Access Control | `/v1/access/*` | 查看身份、检查决策，并管理 role、Binding 和审计事件 |
| Source 与 Context | `/v1/sources/content`、`/v1/sources/content/batch`、`/v1/scopes/{scope_id}/subject-sources`、`/v1/context/prepare` | 采集证据、向业务与主体 Scope 写入 Source，并准备有界 Context |
| 工作连续性 | `/v1/work/*` | 创建 Work Contract、准备或确认 Handoff、记录 Outcome |
| 底层 Handoff | `/v1/handoff/*` | activate、prepare、finalize、commit 或 continue Handoff |
| Atomic Memory | `/v1/atomic-memory/*`、`/v1/scopes/{scope_id}/artifacts/*`（`family=atomic-memory`） | 检索、管理列表、状态、合并、遗忘和恢复；创建、读取、修订正文及查询历史 |
| Memory 兼容入口 | `/v1/memory/*` | 保留 flush、remember、search、list 和旧身份读取；旧集合修改返回明确的不支持错误 |
| Topic Memory | `/v1/topic-memory/*`、`/v1/scopes/{scope_id}/artifacts/*`（`family=topic-memory`） | 请求后台处理、检索和展开主题；创建、读取、修订正文及查询历史 |
| Profile | `/v1/profile/*`、`/v1/scopes/{scope_id}/profile-policy`、`/v1/scopes/{scope_id}/artifacts/*`（`family=profile`） | 处理画像生成、配置生成策略、读写画像及查询历史 |
| Experience 与 Skill | `/v1/experience/*`、`/v1/skill/*`、`/v1/skills/*` | propose、review、打包、治理、分发并读取 managed Skill Revision |
| 审核 | `/v1/candidates/*` | 列出、检查、修订、批准或拒绝 pending Candidate |
| 外部 Skill | `/v1/external-skills/*` | 扫描已配置 target，解析或导入 package |
| Handoff Report | `/v1/handoff-reports/*` | 按 Scope selection 生成只读报告 |
| 统计 | `/v1/stats` | 读取指定 scope 的使用统计 |

创建 Artifact 统一使用 `POST /v1/scopes/{scope_id}/artifacts` 并指定 `family`，Profile 审核复用 `/v1/candidates/*`。

完整路径与 schema 以 OpenAPI 契约为准，高层工作流和 Python 示例见[接口](interfaces.md)。

## 处理错误和并发变更

错误统一使用以下 JSON envelope：

```json
{
  "error": {
    "code": "invalid_request",
    "message": "The request violates the API contract.",
    "details": {}
  }
}
```

`invalid_request` 的 `details` 在路由拒绝已知的请求级条件时可能包含 `{"reason": "<stable-code>"}`（固定小写标识，如 `context-binding-required`，不回显请求内容）；Gateway 使用该错误码报告不可重试的拒绝。完整错误及替代操作见[原子记忆](../workflows/atomic-memory.md)。

常见 HTTP 状态码：

| 状态码 | 含义 |
| --- | --- |
| `401` | Server 要求有效的 Bearer token |
| `403` | 已认证 Principal 无权对目标资源执行请求的 action |
| `404` | 请求的不可变值不存在 |
| `409` | 请求与当前资源状态或 `expected_version` 冲突 |
| `412` | 条件更新的 `If-Match` 版本已过期 |
| `413` | 选中的 Handoff Report 超过输出限制 |
| `422` | JSON body 不符合传输或应用契约（含 Atomic Memory 正文超过 8192 UTF-8 字节） |
| `428` | 新内容编辑请求缺少 `If-Match` 请求头 |
| `503` | 必需的 Runtime 绑定或依赖不可用 |
| `500` | Server 内部错误（响应已脱敏，不含内部细节） |

并发与排障要点：

- **旧 Memory 操作错误**：旧 citation 读取、修订、停用和集合级并发前提返回 `legacy_memory_operation_unsupported`，不要删除并发前提后自动重试，替代操作见[原子记忆](../workflows/atomic-memory.md)。
- **请求追踪与乐观锁**：每个响应均携带 `X-PowerContext-Request-ID`，排障时请记录该 ID。编辑记忆须保留读取时的内容 ETag；遗忘须提供精确 `ArtifactRef` 和 `state_version`。
- **Candidate 并发冲突**：审核写操作需要当前 `expected_version`；收到 `409` 后请先重新读取 Candidate，再决定是否重试。
