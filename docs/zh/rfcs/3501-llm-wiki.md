---
title: "RFC 3501：将 LLM Wiki 页面接入 PowerContext"
description: "通过一个 Artifact 插件调用 LLM Wiki 的 HTTP API，将页面导入指定 Scope，供 Agent 离线检索并引用精确版本。"
---

- Proposal Name: `llm_wiki`
- Start Date: 2026-12-25
- RFC PR: [oceanbase/powercontext#3501](https://github.com/oceanbase/powercontext/pull/3501)
- Tracking Issue: [oceanbase/powercontext#3409](https://github.com/oceanbase/powercontext/issues/3409)

# Summary

PowerContext Server 上的一个 [Artifact 插件](../docs/develop/plugins.md) 通过 [LLM Wiki 的本地 HTTP API](https://github.com/nashsu/llm_wiki/tree/v0.6.13#local-http-api--mcp-server--ai-agent-skill) 列出知识库，读取用户选中的 Markdown 页面，直接在目标 Scope 中发布 `wiki-page` 版本。用户可在 Dashboard 预览并导入，无需选择磁盘目录或安装采集程序。导入后关闭 LLM Wiki，Agent 仍能通过 Prepared Context 检索原文和引用精确版本。首期支持手动导入和再次导入，可选同步留待后续实现。

# Motivation

维护者在 LLM Wiki 的重试指南中补充了连接被拒绝与请求交付后超时的区别。从旧资料重新生成指南会丢掉这次修订。Agent 询问超时后能否重试时，需要看到修订后的段落，并能查到当时引用的版本。单独把一段话复制到 Memory，后续就难以追踪原页面的修改。

# Guide-level explanation

假设你在 LLM Wiki 有一个名为“网关指南”的知识库，想让 Agent 在回答问题时用上其中的内容。

1. **连接一次。** 在 LLM Wiki 的 Settings → API + MCP 中启用 API 并生成令牌。管理员在 PC Server 安装 `llm-wiki` 插件，为导入用户配置连接和令牌。默认地址 `http://127.0.0.1:19828` 要从插件进程可达。若 PC Server 在另一台机器上，需先配置受保护的连接。
2. **选择知识库。** 保持 LLM Wiki 运行，在 PC Dashboard 选择目标 Scope，打开插件导入页。PC 列出你有权导入的知识库。选中“网关指南”，勾选需要的页面或全选。此时 PC 只读取项目和文件清单。
3. **预览并确认。** PC 插件通过 API 读取勾选页的正文，列出新增、修改、未变更的页面及链接问题。预览不会保存正文。核对目标 Scope 的名称和 ID 后确认导入。结果按页显示版本、跳过原因、冲突或失败。可单独重试失败项。

首次导入 `wiki/entities/retry.md` 后，PC 保存版本 1。以后在 LLM Wiki 修改“Timeout”一节，再次选择同一知识库和 Scope 导入，PC 会为同一页面保存版本 2。旧引用仍可打开版本 1。未选中或本次未列出的页面保持原样。导入不改变 Agent 的工作区绑定。

```text
导入时    PC 获取知识库列表 → 用户选择页面 → 预览并确认 → PC 保存页面版本
提问时    Agent 提问 → PC 检索已保存的页面 → 返回相关段落和版本引用
```

## Prepared Context

下面以可选的 [Codex](../docs/integrations/codex.md) 集成为例。启用插件、信任 Hook 并开启提示词召回。Codex 和导入器应连接同一 Server。页面发布后，在 Agent 使用这些页面的 Git 工作目录中执行以下命令。将 `PLUGIN_ROOT` 设为已安装的 Codex 插件目录，将 `IMPORT_SCOPE_ID` 设为导入报告中的目标 Scope ID。

绑定操作也会改变其他受支持宿主使用的共享工作区 Scope。如果工作目录已解析到目标 Scope，可跳过绑定命令。清除客户端配置中的显式 Scope 覆盖，并启动新会话，避免沿用旧会话绑定。

```bash
(
  set -eu
  unset POWERCONTEXT_CODEX_SCOPE_ID
  : "${PLUGIN_ROOT:?Set PLUGIN_ROOT}" "${IMPORT_SCOPE_ID:?Set IMPORT_SCOPE_ID}"
  resolve_workspace() {
    uv run --frozen --quiet --project "$PLUGIN_ROOT" python "$PLUGIN_ROOT/scripts/scope_binding.py" \
      --cwd "$PWD" "$@"
  }
  resolve_workspace --bind-scope "$IMPORT_SCOPE_ID"
  test "$(resolve_workspace)" = "$IMPORT_SCOPE_ID"
  export POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY='{"sections":[{"family":"memory","limit":4},{"family":"experience","limit":2},{"family":"wiki-page","limit":2}]}'
  codex
)
```

提问“Can we retry after a timeout?”，检查返回的 Wiki 段落和版本。[组装上限](../docs/workflows/prepare-context-text.md)按请求中的条数上限之和校验，即使命中数很少也一样。默认 `context_assembly_max_entries=8` 时，给 6 条 Memory 和 2 条 Experience 再加 2 条 Wiki 会返回 HTTP 422（`context-assembly-entry-limit`）。示例从 Memory 中腾出 2 条。部署上限更低时，应相应调低总数。

直接验证时，将以下 `POST /v1/context/prepare` 请求体中的 Scope ID 替换为同一目标 ID。

```json
{
  "scope_id": "scp_example",
  "query": "Can we retry after a timeout?",
  "assembly": {
    "sections": [
      {"family": "memory", "limit": 4},
      {"family": "experience", "limit": 2},
      {"family": "wiki-page", "limit": 2}
    ]
  }
}
```

通过 `GET /v1/scopes/{scope_id}/artifacts/wiki-page/{artifact_id}/revisions/{revision}` 直接查看引用版本保存的相对路径、原文及摘要。即使页面更新，旧引用仍能定位到当时的段落。

# Reference-level explanation

## LLM Wiki API

`llm-wiki` 声明 `ArtifactPlugin(family="wiki-page", ...)`。Dashboard 通过 `PluginPages` 展示导入页，只调用本插件的 `PluginApi`。插件在 Server 端调用 [LLM Wiki v0.6.13 的读取接口](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src-tauri/src/api_server.rs#L763-L988)。导入只用以下三个 GET 接口。

| 上游请求 | 插件如何使用响应 |
| --- | --- |
| `GET /api/v1/projects` | 从 `projects[]` 获取项目名称和 ID。用户选择后固定该 ID，切换当前项目不改变导入目标。 |
| `GET /api/v1/projects/{id}/files?root=wiki&recursive=true&maxFiles=10000` | 遍历 `files` 和目录节点的 `children`，按相对路径列出 `wiki/` 下的 Markdown 文件，包含顶层页面。 |
| `GET /api/v1/projects/{id}/files/content?path=wiki%2Fentities%2Fretry.md` | 将选中页的路径作为查询参数编码。核对 `projectId` 和 `path` 后，读取 `content` 字符串。 |

管理员为连接指定允许的 PC 用户、上游项目和目标 Scope。访问上游前，插件检查当前调用者的 `scope.read`、`scope.contribute` 和连接授权。项目列表只展示授权项，其余请求还须核验选定项目。默认拒绝未授权的组合。Server 保管令牌，通过 [Authorization 请求头](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src-tauri/src/api_server.rs#L601-L619) 发送 `Bearer` 凭据。连接地址由管理员固定，禁止跟随重定向。跨机可使用管理员配置的安全隧道。`127.0.0.1` 指插件所在的网络环境。令牌、绝对路径和上游原始错误不得进入导入报告、日志或 Artifact。

## Dashboard and publication

以下是本提案新增的插件路由，相对于 `/v1/plugins/llm-wiki/api/scopes/{scope_id}`。Core HTTP 契约保持不变。

| 插件请求 | 行为 |
| --- | --- |
| `GET /projects` | 返回授权项目的显示名称和插件生成的 `project_key`。 |
| `GET /projects/{project_key}/pages` | 读取文件树，返回可选的相对路径和忽略项。 |
| `POST /preview` | 接收 `project_key` 和一批选中路径。逐页读取正文并与 PC 中的版本比较，返回摘要、变更类型、基准版本、治理代次、生命周期及告警。新建时基准版本为 0。 |
| `POST /import` | 接收 `project_key`、单页相对路径和预览中的摘要与基准状态。插件向上游重读该页，提交后返回页面引用和版本。 |

项目键只标识已授权的上游项目。插件将它解析为具体 ID，作为单个路径段编码。仅允许清单中规范的 `wiki/` 相对路径，拒绝重复、冲突、绝对路径及越界路径。不接受客户端指定的上游地址、任意文件路径或 Markdown 正文。每次读取校验 HTTP 状态、`ok`、响应结构及项目身份。列表超限、`truncated` 为真或请求中断时标为不完整。认证失败、项目不可用或页面读取失败均须显示原因，保留已发布版本。上游 v0.6.13 的文件树最多包含 10,000 个节点，单页内容上限为 2 MiB，超限返回 HTTP 413。还须遵守 PC 的写入上限。禁止截断后导入。

插件在请求处理函数中直接写入 Artifact。无需 Source 插件、Source 记录、`source_refs`、`generate()` 或后台 Worker。每个已发布版本本身就是导入快照。导入不调用模型、不写回 LLM Wiki、不执行前置元数据或抓取链接。

## Page content and links

保留相对路径和 Markdown 原文，包括前置元数据、换行和别名。标题、链接和段落偏移量单独派生。解析 Wiki 链接时忽略代码示例，原文中的代码保持不变。保留别名和锚点，查找目标时将二者剥离。路径遵循 [LLM Wiki v0.6.13](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src/lib/wiki-page-resolver.ts#L118-L145) 的规则。`wiki/…` 从项目根目录解析，其他路径从 Wiki 根目录解析，允许省略 `.md`。仅无目录的名称可按唯一文件名匹配。缺失或歧义目标须报告。反向链接由当前链接关系派生。

将 `wiki/sources/` 下的页面标为摘要。前置元数据中的路径仅为线索。首期只引用导入的 Wiki 页面版本，报告缺失或无法核实的原件并继续导入。排除 `raw/` 和附件。

## Identity and publication

插件根据稳定的连接标识和 [上游项目 ID](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src-tauri/src/api_server.rs#L773-L862) 派生不暴露原值的 `project_key`。更换令牌不改变连接标识。禁止用显示名称或 `current` 作为身份。上游可能用路径代替 ID，目录迁移导致 ID 变化时要求用户重新确认项目，禁止按同名自动合并。页面身份由 `(scope_id, project_key, relative_path)` 确定。相对路径保留大小写，以斜杠分隔。页面改名产生新身份。

1. 在 Server 端通过 `writer = ctx.writer(scope_id)` 和 `writer.stable_id(scope_id, project_key, relative_path)` 确定页面 ID。预览通过 `ctx.reads(scope_id)` 比较可见页面。项目键和客户端提供的基准状态均不授予权限。
2. 写事务开始前，对重读的 `content` 按 UTF-8 编码计算摘要，保留原换行。与预览摘要不符时要求重新预览该页。更新已有页面前检查 `ctx.require("artifact.write", scope_id, artifact_id=page_id)`。每个请求仅处理一页，在 `writer.transaction()` 中用 `tx.get(page_id)` 复核当前版本、`governance_generation` 和生命周期。过期基准、未知前驱或已退役页面不得被普通导入覆盖。要求重新预览冲突页。
3. 对当前在役且原文相同的页面返回现有引用。其他有效变更通过 `tx.put(page_id, content=..., expected_revision=base_revision)` 写入。版本内容保存 `project_key`、`relative_path`、`markdown`、`digest` 和由 `request.caller.principal_id` 确定的导入者标识。仅在事务提交后报告发布成功。并发新建时只有一个请求能创建版本 1。
4. 回执丢失时先按原身份核对已发布页面。若当前在役版本已包含相同原文，返回该引用，不追加版本。若已出现不同的后续修改，拒绝旧请求，禁止自动换用最新基准重写。同页连续编辑须基于上一次提交的版本。A → B → A 在同一 ID 下保留三个版本。不同页面可以独立成功或失败。

## Retrieval and sync

Core 向 `search_artifacts` 提供请求总预算，最终按分区顺序装入结果并计入引用开销。本提案允许 Core 对检索结果做带标记的截断。截断内容仅供预览。若段落以 `…` 结尾或标有截断，依据其中的规则做决定前须读取引用的精确版本。读不到时报告证据不完整，不能因缺少末句就推断允许重试。Core 也可能省略整条结果。

`render_artifact()` 从指定版本读取原文。插件在页面提交后按 Scope、页面 ID 和版本索引标题与段落范围。`search_artifacts()` 先限定有权访问的当前在役页面，再按词项匹配排序。每页返回最匹配的原文段落、版本引用和章节标题。返回前核对当前版本和生命周期。索引是派生数据，更新失败时报告待重建，禁止返回过期段落。可从已发布版本重建索引，无需重新读取项目或重复写入页面。

后续可选同步复用同一插件的读取和写入流程。仅当同一连接和项目的完整文件清单已核实、所有批次均成功后，才可列出缺失路径。用户确认后再次读取完整清单，核实路径仍缺失。复核 `artifact.write` 权限，在事务中核对确认时的版本和治理代次，再通过 `tx.set_lifecycle` 退役页面。新检索排除该页，历史引用仍可读。上游离线、项目消失、权限错误、取消或结果不完整均不得触发退役。文件重新出现时，经授权确认后恢复同一页面 ID。

## Acceptance

- 仅安装 `llm-wiki` 这一个 Wiki 插件，在运行中的 LLM Wiki 上验证项目列表、嵌套文件树、中文及带空格的路径。切换当前项目后，确认仍从选定项目读取。预览不写入，确认后可直接读取 `wiki-page`，无需等待后台处理。
- 使用无权导入该项目的账号，验证看不到项目和正文，也不能直接提交导入。验证同名项目互不覆盖、更换令牌不产生重复页面、引用不含本机绝对路径。
- 模拟令牌失效、列表超限、单页超限、项目或路径与请求不符、导入中断。验证拒绝异常数据、逐页报告失败、已发布版本仍可读且不会触发删除。
- 从 `wiki/concepts/guide.md` 解析 `[[entities/retry#Timeout|Retry]]`，即使存在嵌套同名页也须命中 `wiki/entities/retry.md`。仅有 `wiki/archive/timeout.md` 时，`[[deleted/timeout]]` 仍须报缺失。
- 启用访问控制后，另一位无页面写权限的贡献者无法替换或退役页面。并发首次导入只创建一个版本。在预览和写入之间退役并恢复页面，验证旧的变更请求被拒绝。
- 在版本 1 尚未提交时，拒绝以它为基准的更新。两个编辑者同时从同一版本提交不同修改时，仅一方成功，另一方需重新预览。文件在预览后发生变化时拒绝原请求。
- 条目上限设为 8，验证 6 + 2 + 2 校验失败、4 + 2 + 2 通过。设置 1,500 字节预算，先放入 Memory，使 Wiki 在“DO NOT RETRY”之前截断。验证截断标记并通过引用读回完整警告。
- 导入仅含页面的样例，包含人工修订、前置元数据、别名、摘要和断链。逐字节核对快照并验证告警，全程无需调用模型。
- 在事务提交后丢弃响应，重试导入相同内容，验证只有一个版本。依次写入 B 和 A，验证同一 ID 下有版本 1、2、3。
- 项目离线时，用真实 Server 和配置好的宿主执行示例。验证修订后的段落、字节预算、再编辑后旧引用的版本，以及无关 Scope 中没有相应证据。另测预算不足以放入引用的情况。
- 模拟页面提交成功而索引更新失败。验证旧段落不会返回，关闭 LLM Wiki 后重建索引，验证新段落可检索且页面版本未增加。
- 同步时中断多批次扫描，验证原有页面仍可命中。完成扫描并确认删除一页，验证仅该页从新检索中消失。

# Drawbacks

预览要读取所选页面的正文，确认时还要重读。大量页面会增加 HTTP 请求次数，历史存储量随变更页面大小累积。用代表性项目测量预览耗时、请求数、存储量和检索延迟。页面改名会拆分历史。预览应说明导入会把内容复制到目标 Scope，并列出访问范围。

# Rationale and alternatives

通过现有 API 可直接选择已登记的知识库，无需共享文件系统。按整页提交保留人工修订，Agent 查询时无需连接 LLM Wiki。仅在提问时调用上游搜索或 MCP 会依赖在线服务，难以保证旧引用仍能打开原版本。链接和反向链接从已导入版本派生，避免在线图谱与所引版本不一致。

# Prior art

参见 [RFC 2549](2549-plugin-interfaces.md) 和 [RFC 2570](2570-knowledge-base.md)。

# Unresolved questions

大型知识库的预览批次和并发读取上限如何确定？当上游的路径型项目 ID 变化时，如何让用户确认并保留历史映射？

# Future possibilities

后续单独评估改名识别和基于链接的排序。双向编辑、从原件重建 Wiki 和图谱界面不在本提案范围内。
