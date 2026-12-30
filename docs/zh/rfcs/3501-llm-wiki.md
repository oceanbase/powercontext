---
title: "RFC 3501：将 LLM Wiki 页面接入 PowerContext"
description: "通过一个 Artifact 插件将 LLM Wiki 页面直接导入指定 Scope，在 Prepared Context 中引用精确版本，并提供可选的只读同步。"
---

- Proposal Name: `llm_wiki`
- Start Date: 2026-12-25
- RFC PR: [oceanbase/powercontext#3501](https://github.com/oceanbase/powercontext/pull/3501)
- Tracking Issue: [oceanbase/powercontext#3409](https://github.com/oceanbase/powercontext/issues/3409)

# Summary

只需在 PowerContext Server 安装一个 [Artifact 插件](../docs/develop/plugins.md)。用户在插件页面选择 [LLM Wiki](https://github.com/nashsu/llm_wiki) 项目目录和目标 Scope，插件将 `wiki/` 中的 Markdown 页面直接写成可检索的 `wiki-page` 版本。关闭 LLM Wiki 或断开项目目录后，Agent 仍可通过 Prepared Context 取得原文段落和精确版本。首期支持一次性导入和手动再次导入，后续可选同步复用同一写入路径。

# Motivation

维护者在 LLM Wiki 的重试指南中补充了连接被拒绝与请求交付后超时的区别。从旧资料重新生成指南会丢掉这次修订。Agent 询问超时后能否重试时，需要看到修订后的段落，并能查到当时引用的版本。单独把一段话复制到 Memory，后续就难以追踪原页面的修改。

# Guide-level explanation

1. 在 Server 安装 `llm-wiki` 插件，打开 Dashboard 中的导入页。选择包含 `wiki/` 的 LLM Wiki 项目根目录、目标 Scope 和稳定的项目标识，例如 `gateway-guide`。导入页展示目标 Scope 名称和 ID。项目目录可以在用户设备上，无需安装采集程序，也无需关联某个代码仓库。
2. 在本地扫描并预览。仅向插件发送核对所需的相对路径和摘要，正文留在本地。展示新增、修改和未变更的页面、忽略项、断链、歧义链接及缺失的原件。预览不写入数据。用户确认后，仅提交选中的变更页。文件变化时重新预览受影响的页面。
3. 查看逐页结果，包括已发布的页面 ID 和版本、未变更项、冲突及失败原因。可单独重试失败项。再次导入沿用项目标识，未选中或缺失的页面不会被删除。导入不改变 Agent 的工作区绑定。

例如，首次导入 `wiki/entities/retry.md` 产生版本 1。修改“Timeout”一节再导入，页面 ID 不变，版本变为 2。下次提问可命中新段落，先前的引用仍可读到版本 1。

```text
LLM Wiki 目录 → 插件导入页 → 预览和确认 → tx.put() → wiki-page 版本
Agent 提问 → Prepared Context 调用 search_artifacts() → 原文段落和版本引用
```

## Prepared Context

使用 [Codex](../docs/integrations/codex.md) 时，启用插件、信任 Hook 并开启提示词召回。Codex 和导入器应连接同一 Server。页面发布后，在 Agent 使用这些页面的 Git 工作目录中执行以下命令。将 `PLUGIN_ROOT` 设为已安装的 Codex 插件目录，将 `IMPORT_SCOPE_ID` 设为导入报告中的目标 Scope ID。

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

## Direct import

`llm-wiki` 声明 `ArtifactPlugin(family="wiki-page", ...)`，通过 `PluginPages` 提供目录选择和预览界面，通过 `PluginApi` 提供两个需要认证的插件路由。下表中的路径相对于 `/v1/plugins/llm-wiki/api`，均为提议的插件接口。Core 的 HTTP 契约不变。

| 请求 | 输入 | 结果 |
| --- | --- | --- |
| `POST /scopes/{scope_id}/preview` | `project_key` 和一批相对路径、原文字节摘要 | 每页的变更类型、基准版本、治理代次和生命周期，新建时基准版本为 0 |
| `POST /scopes/{scope_id}/import` | 项目标识、单页路径、完整 Markdown、摘要和预览时的基准状态 | 事务提交后返回页面引用和版本，或报告未变更、冲突或失败 |

导入页按相对路径顺序读取 `wiki/**/*.md` 下的 UTF-8 普通文件，包含顶层页面。只读取用户选定的目录，不跟随符号链接。Server 只接收相对路径与数据，不按客户端提供的路径打开服务器文件。两端校验路径、编码及大小限制，拒绝绝对路径、越界路径、无效编码和超限页面。禁止截断、执行前置元数据、抓取远程链接或写回项目。页面文本按不可信证据处理。

插件直接在请求中写入 Artifact。无需 Source 插件、Source 记录或 `source_refs`，也无需 `on_sources`、定时任务、`generate()` 或后台 Worker。每个已发布版本本身就是可读的导入快照。

## Page content and links

保留相对路径和 Markdown 原文，包括前置元数据、换行和别名。标题、链接和段落偏移量单独派生。解析 Wiki 链接时忽略代码示例，原文中的代码保持不变。保留别名和锚点，查找目标时将二者剥离。路径遵循 [LLM Wiki v0.6.13](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src/lib/wiki-page-resolver.ts#L118-L145) 的规则。`wiki/…` 从项目根目录解析，其他路径从 Wiki 根目录解析，允许省略 `.md`。仅无目录的名称可按唯一文件名匹配。缺失或歧义目标须报告。反向链接由当前链接关系派生。

将 `wiki/sources/` 下的页面标为摘要。前置元数据中的路径仅为线索。首期只引用导入的 Wiki 页面版本，报告缺失或无法核实的原件并继续导入。排除 `raw/` 和附件。

## Identity and publication

页面身份由 `(scope_id, project_key, relative_path)` 确定。使用项目根目录下以斜杠分隔的相对路径，保留大小写，预览时拒绝重复或冲突路径。移动项目目录后沿用项目标识即可保留页面身份。改名产生新身份。导入页中选择的目录与 Agent 读取页面时的工作目录彼此独立。

1. 两条路由均按当前调用者检查 `scope.contribute` 和 `scope.read`。通过 `writer = ctx.writer(scope_id)` 和 `writer.stable_id(scope_id, project_key, relative_path)` 在 Server 确定页面 ID。预览仅通过 `ctx.reads(scope_id)` 核对可见页面。项目标识和客户端提供的基准状态不授予权限。
2. 提交时重新计算 Markdown 原文字节的摘要，与预览摘要不符时拒绝该页。更新已有页面前检查 `ctx.require("artifact.write", scope_id, artifact_id=page_id)`。每个请求仅处理一页，在 `writer.transaction()` 中用 `tx.get(page_id)` 复核当前版本、`governance_generation` 和生命周期。过期基准、未知前驱或已退役页面不得被普通导入覆盖。要求重新预览冲突页。
3. 对当前在役且原文相同的页面返回现有引用。其他有效变更通过 `tx.put(page_id, content=..., expected_revision=base_revision)` 写入。版本内容保存 `project_key`、`relative_path`、`markdown`、`digest` 和由 `request.caller.principal_id` 确定的导入者标识。仅在事务提交后报告发布成功。并发新建时只有一个请求能创建版本 1。
4. 回执丢失时先按原身份核对已发布页面。若当前在役版本已包含相同原文，返回该引用，不追加版本。若已出现不同的后续修改，拒绝旧请求，禁止自动换用最新基准重写。同页连续编辑须基于上一次提交的版本。A → B → A 在同一 ID 下保留三个版本。不同页面可以独立成功或失败。

## Retrieval and sync

Core 向 `search_artifacts` 提供请求总预算，最终按分区顺序装入结果并计入引用开销。本提案允许 Core 对检索结果做带标记的截断。截断内容仅供预览。若段落以 `…` 结尾或标有截断，依据其中的规则做决定前须读取引用的精确版本。读不到时报告证据不完整，不能因缺少末句就推断允许重试。Core 也可能省略整条结果。

`render_artifact()` 从指定版本读取原文。插件在页面提交后按 Scope、页面 ID 和版本索引标题与段落范围。`search_artifacts()` 先限定有权访问的当前在役页面，再按词项匹配排序。每页返回最匹配的原文段落、版本引用和章节标题。返回前核对当前版本和生命周期。索引是派生数据，更新失败时报告待重建，禁止返回过期段落。可从已发布版本重建索引，无需重新读取项目或重复写入页面。

后续可选同步使用同一插件和权限检查。只有核实项目根目录、完成全量扫描且所有批次均成功后，才可列出缺失路径。用户确认后再次检查文件仍不存在，并在事务中复核确认时的版本、治理代次及 `artifact.write` 权限，再通过 `tx.set_lifecycle` 退役页面。新检索排除该页，历史引用仍可读。根目录缺失、权限错误、取消或扫描不完整均不得触发退役。文件重新出现时，经授权确认后恢复同一页面 ID。

## Acceptance

- 从 `wiki/concepts/guide.md` 解析 `[[entities/retry#Timeout|Retry]]`，即使存在嵌套同名页也须命中 `wiki/entities/retry.md`。仅有 `wiki/archive/timeout.md` 时，`[[deleted/timeout]]` 仍须报缺失。
- 仅安装 `llm-wiki` 这一个 Wiki 插件，选取独立于任何代码仓库的 LLM Wiki 目录。验证预览不写入，确认后直接读到 `wiki-page` 版本，无需等待后台处理。页面历史不依赖 Source 引用。
- 启用访问控制后，另一位无页面写权限的贡献者无法替换或退役页面。并发首次导入只创建一个版本。在预览和写入之间退役并恢复页面，验证旧的变更请求被拒绝。
- 在版本 1 尚未提交时，拒绝以它为基准的更新。两个编辑者同时从同一版本提交不同修改时，仅一方成功，另一方需重新预览。文件在预览后发生变化时拒绝原请求。
- 条目上限设为 8，验证 6 + 2 + 2 校验失败、4 + 2 + 2 通过。设置 1,500 字节预算，先放入 Memory，使 Wiki 在“DO NOT RETRY”之前截断。验证截断标记并通过引用读回完整警告。
- 导入仅含页面的样例，包含人工修订、前置元数据、别名、摘要和断链。逐字节核对快照并验证告警，全程无需调用模型。
- 在事务提交后丢弃响应，重试导入相同内容，验证只有一个版本。依次写入 B 和 A，验证同一 ID 下有版本 1、2、3。
- 项目离线时，用真实 Server 和配置好的宿主执行示例。验证修订后的段落、字节预算、再编辑后旧引用的版本，以及无关 Scope 中没有相应证据。另测预算不足以放入引用的情况。
- 模拟页面提交成功而索引更新失败。验证旧段落不会返回，断开项目目录后重建索引，验证新段落可检索且页面版本未增加。
- 同步时中断多批次扫描，验证原有页面仍可命中。完成扫描并确认删除一页，验证仅该页从新检索中消失。

# Drawbacks

完整扫描会读取全部选中字节，历史存储量随变更页面大小累积。应在代表性项目上测量扫描时间、保留字节数和 prepare 延迟。路径身份会使改名后的历史分开。只读导入仍会将内容复制到目标 Scope，预览必须明确展示访问范围。

# Rationale and alternatives

页面已包含需要引用的原文，直接写入使一次页面提交对应一个可读取的版本，省去了异步投递和跨窗口重放。通用 Markdown 导入需要额外处理别名和来源摘要。独立 MCP 查询要求 Agent 额外操作并依赖在线服务。从原件重建无法恢复全部人工修订。

# Prior art

参见 [RFC 2549](2549-plugin-interfaces.md) 和 [RFC 2570](2570-knowledge-base.md)。

# Unresolved questions

不同宿主的目录选择能力如何验证？针对大型 Wiki，预览批次和单页大小上限应如何设置？

# Future possibilities

后续单独评估改名识别和基于链接的排序。双向编辑、从原件重建 Wiki 和图谱界面不在本提案范围内。
