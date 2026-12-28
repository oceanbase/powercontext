---
title: "RFC 3501：将 LLM Wiki 页面接入 PowerContext"
description: "将编辑过的页面导入指定 Scope，在 Prepared Context 中引用精确版本，并提供可选的只读同步。"
---

- Proposal Name: `llm_wiki`
- Start Date: 2026-12-25
- RFC PR: [oceanbase/powercontext#3501](https://github.com/oceanbase/powercontext/pull/3501)
- Tracking Issue: [oceanbase/powercontext#3409](https://github.com/oceanbase/powercontext/issues/3409)

# Summary

一个安装包包含两个插件。Source 插件从 [LLM Wiki](https://github.com/nashsu/llm_wiki) 项目采集已编写好的 Markdown 页面，Artifact 插件在指定 Scope 中发布可检索的 `wiki-page` 版本。即使项目离线，Agent 也能通过 Prepared Context 获取相关段落。首期交付一次性导入，后续单独提供可选的同步功能。

# Motivation

维护者在重试指南中补充了连接被拒绝与请求交付后超时的区别。从旧资料重新生成指南会丢掉这次修订。Agent 询问超时后能否重试时，需要看到修订后的段落，并能查到当时引用的版本。单独把一段话复制到 Memory，后续就难以追踪原页面的修改。

# Guide-level explanation

1. 在 Server 安装两个插件目录。如果项目位于另一台设备，在该设备上也安装采集插件。选择有权限的 runner、目标 Scope、项目根目录和稳定的项目标识，例如 `storage-guide`。写入前展示 Scope 名称和 ID。导入不改变工作区绑定。
2. 在本地预览，不写入数据。展示相对路径、新增、修改和未变更数量，以及忽略的文件、未解析的链接和缺失的原件。用户确认范围后，如果文件发生变化，要求重新预览受影响的文件。
3. 执行一次导入。分别报告已接收的快照、已发布的页面和失败项。重试时沿用项目标识。再次导入不会推断删除。发布后即可关闭 LLM Wiki。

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

通过 `GET /v1/scopes/{scope_id}/artifacts/wiki-page/{artifact_id}/revisions/{revision}` 打开引用的版本，再沿 Source 引用查看导入快照。页面更新后，旧引用仍应指向原段落。

# Reference-level explanation

## Capture and attribution

拟议的导入器通过 [Source 插件](../docs/workflows/source-plugins.md)的写入路径执行一次性导入，同步则使用定时采集。两者共用解析器和快照格式。按相对路径顺序读取 `wiki/**/*.md` 下的 UTF-8 普通文件，包含顶层页面。明确拒绝符号链接、越界路径、无效编码和超限文件。禁止截断、执行前置元数据、抓取远程链接或写回项目。页面文本按不可信证据处理。

保留相对路径和 Markdown 原文，包括前置元数据、换行和别名。标题、链接和段落偏移量单独派生。跳过代码示例。保留别名和锚点，查找目标时将二者剥离。路径遵循 [LLM Wiki v0.6.13](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src/lib/wiki-page-resolver.ts#L118-L145) 的规则。`wiki/…` 从项目根目录解析，其他路径从 Wiki 根目录解析，允许省略 `.md`。仅无目录的名称可按唯一文件名匹配。缺失或歧义目标须报告。反向链接由当前链接关系派生。

将 `wiki/sources/` 下的页面标为摘要。仅凭前置元数据中的路径无法证明来源。只有经授权单独采集的 Source 能定位到原件的精确版本时，才允许引用原件。否则引用页面，报告原件缺失并继续导入。默认不导入 `raw/` 和附件。

## Identity and replay

页面身份由 `(scope_id, project_key, relative_path)` 确定。路径相对项目根目录，以斜杠分隔，保留大小写，导入前拒绝路径冲突。移动项目目录时沿用项目标识即可保留身份。页面改名产生新身份。等待发布会增加同页连续编辑的延迟。同一 Scope 内同一项目的导入与同步串行执行。

将原文字节的摘要与该页最近一次接收的快照比较。仅当当前页面在役、内容相同且无待处理变更时跳过。发生变化时，对页面标识、前驱事件 ID、操作及摘要做无歧义编码，生成稳定的事件 ID。提交前持久化待提交事件，重试复用原 ID。A → B → A 的前驱不同，因此保留三个事件。检查点丢失时，先核对已接收事件与已发布版本，再继续采集。

## Authorization and ordered publication

确认导入后，通过 Server 插件的认证入口提交。定时采集器仅提供候选项。每次变更都须以获授权的主体通过相同的接收检查，更换 runner 后也一样。同步时无法提供该身份就保持未发布状态。

1. Server 按 Scope、项目标识和路径定位页面。创建要求 `scope.contribute`。对已有页面执行替换、退役或恢复，还须在接收前调用 `ctx.require("artifact.write", scope_id, artifact_id=page_id)`。项目标识相同不授予权限。删除确认须绑定用户核对过的页面版本。
2. 在插件持久存储中，以已发布版本为基准，原子地为每页保留至多一项待发布变更。固定主体、页面标识、基准版本（新建为零）、已有页面的治理代次（`governance_generation`）、前驱、操作、快照摘要、事件 ID 和预期 Source 身份。相同重试返回已有结果，拒绝内容变化和并发冲突。通过 `ctx.sources.submit` 提交固定快照并记录回执。中断后沿用原记录和 Source 身份恢复。
3. 同一页面的 E1 **持久接收并发布**后，才能提交 E2。入口遇到未知前驱时，在提交 Source 前拒绝请求。后续编辑保留在导入器的持久队列中。回执丢失时，先核对接收记录和已发布版本，再决定是否重试。

在 `generate` 中，[Artifact 插件](../docs/develop/plugins.md)按可信接收记录核对当前 Source 引用、重新计算的摘要、页面和操作。调用方自报的授权标记无效。在写事务中复核前驱、版本、治理代次（`governance_generation`）和生命周期。页面退役后再恢复，内容版本可能不变。用 `writer.stable_id` 确定页面 ID，通过 `tx.put` 提交固定的 `expected_revision`、事件 ID、Markdown 原文、路径及当前窗口内的 `source_refs`。用 `tx.set_lifecycle` 执行已确认的生命周期变更。核对已提交的事件与生命周期后才释放待发布记录。已完成事件重放无副作用。

如果 Worker 收到未验证的 Source 或前驱冲突的事件，持久记录本次投递被拒绝的原因，保留已发布页面并完成当前窗口，让其他页面继续处理。只能更新与该投递匹配的待发布记录。后续窗口无法引用已跳过的 Source。恢复时先核对当前版本，补发并发布缺失的前驱，再重新授权，用新的 Source 投递身份提交保留的快照。若前驱、操作和原文字节均未变化，保留逻辑事件 ID。在导入报告中关联新投递与原拒绝记录。缺少快照时报告缺口，要求重新导入，禁止虚构历史版本。

## Retrieval and sync

Core 向 `search_artifacts` 提供请求总预算，最终按分区顺序装入结果并计入引用开销。本提案允许 Core 对检索结果做带标记的截断。截断内容仅供预览。若段落以 `…` 结尾或标有截断，依据其中的规则做决定前须读取引用的精确版本。读不到时报告证据不完整，不能因缺少末句就推断允许重试。Core 也可能省略整条结果。

按 Scope、页面 ID 和版本索引标题与段落范围。`search_artifacts` 先限定有权访问的当前页面，再按词项匹配排序。每页返回最匹配的原文段落、版本和章节标题。返回前核对当前版本和生命周期。索引可从已发布版本重建，无需重新读取项目。

启用同步后，跨批次暂存文件清单。只有确认项目根目录正确、完整扫描结束且所有批次均已确认接收后，才可列出待删除项。用户明确确认缺失路径后，再次检查文件仍不存在才发送删除事件。已确认删除的页面退出新检索，历史版本保留可读。根目录缺失、权限错误、取消或批次不完整均不得触发删除。文件重新出现时，以新事件恢复同一页面 ID。

## Acceptance

- 从 `wiki/concepts/guide.md` 解析 `[[entities/retry#Timeout|Retry]]`，即使存在嵌套同名页也须命中 `wiki/entities/retry.md`。仅有 `wiki/archive/timeout.md` 时，`[[deleted/timeout]]` 仍须报缺失。
- 启用访问控制后，无页面写权限的另一位贡献者不能替换或退役页面，直接提交 Source 也不能绕过检查。并发首次导入时验证只有一方成功。在接收与发布之间退役并恢复页面，验证旧的待发布记录无法通过检查。
- 每个窗口仅含一个 Source 时，入口拒绝先于 E1 的 E2。通过公开 Source API 提交无匹配授权的 E2，验证下一窗口仍能处理。再发布 E1 和重新授权的 E2，验证仅有两个版本，各自引用对应的 Source。
- 条目上限设为 8，验证 6 + 2 + 2 校验失败、4 + 2 + 2 通过。设置 1,500 字节预算，先放入 Memory，使 Wiki 在“DO NOT RETRY”之前截断。验证截断标记并通过引用读回完整警告。
- 导入仅含页面的样例，包含人工修订、前置元数据、别名、摘要和断链。逐字节核对快照并验证告警，全程无需调用模型。
- 重放未变化的导入，并在接收后、保存检查点前中断。验证只有一个版本。依次写入 B 和 A，验证同一 ID 下有版本 1、2、3。
- 项目离线时，用真实 Server 和配置好的宿主执行示例。验证修订后的段落、字节预算、再编辑后旧引用的版本，以及无关 Scope 中没有相应证据。另测预算不足以放入引用的情况。
- 同步时中断多批次扫描，验证原有页面仍可命中。完成扫描并确认删除一页，验证仅该页从新检索中消失。

# Drawbacks

完整扫描会读取全部选中字节，历史存储量随变更页面大小累积。应在代表性项目上测量扫描时间、保留字节数和 prepare 延迟。路径身份会使改名后的历史分开。只读导入仍会将内容复制到目标 Scope，预览必须明确展示访问范围。

# Rationale and alternatives

通用 Markdown 导入需要额外处理别名和来源摘要。独立 MCP 查询要求 Agent 额外操作并依赖在线服务。从原件重建无法恢复全部人工修订。

# Prior art

参见 [RFC 2617](2617-source-plugins.md)、[RFC 2549](2549-plugin-interfaces.md) 和 [RFC 2570](2570-knowledge-base.md)。

# Unresolved questions

完成核对后，部署应保留被拒投递记录与可恢复快照多久？哪些 runner 部署可为定时替换提供经过认证的主体？

# Future possibilities

后续单独评估改名识别和基于链接的排序。双向编辑、从原件重建 Wiki 和图谱界面不在本提案范围内。
