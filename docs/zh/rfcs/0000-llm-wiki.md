---
title: "RFC 0000：将 LLM Wiki 页面接入 PowerContext"
description: "将编辑过的页面导入指定 Scope，在 Prepared Context 中引用精确版本，并提供可选的只读同步。"
---

- Proposal Name: `llm_wiki`
- Start Date: 2026-12-25
- RFC PR: [oceanbase/powercontext#0000](https://github.com/oceanbase/powercontext/pull/0000)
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

在宿主已有的分区后追加该家族。例如，已有 Memory 分区的宿主可将下列请求体中的 Scope ID 替换为真实值后发送到 `POST /v1/context/prepare`。保留原分区顺序，并为页面段落留出足够的请求预算。

```json
{
  "scope_id": "scp_example",
  "query": "Can we retry after a timeout?",
  "assembly": {
    "sections": [
      {"family": "memory", "limit": 4},
      {"family": "wiki-page", "limit": 2}
    ]
  }
}
```

通过 `GET /v1/scopes/{scope_id}/artifacts/wiki-page/{artifact_id}/revisions/{revision}` 打开引用的版本，再沿 Source 引用查看导入快照。页面更新后，旧引用仍应指向原段落。

# Reference-level explanation

## Capture and attribution

拟议的导入器通过 [Source 插件](../docs/workflows/source-plugins.md)的写入路径执行一次性导入，同步则使用定时采集。两者共用解析器和快照格式。按相对路径顺序读取 `wiki/**/*.md` 下的 UTF-8 普通文件，包含顶层页面。明确拒绝符号链接、越界路径、无效编码和超限文件。禁止截断、执行前置元数据、抓取远程链接或写回项目。页面文本按不可信证据处理。

保留相对路径和 Markdown 原文，包括前置元数据、换行和别名。标题、链接和段落偏移量单独派生。解析 `[[page|alias]]` 时依次尝试当前页面目录、Wiki 根目录、唯一同名页面。保留锚点，对歧义或缺失目标给出提示。跳过代码中的示例。反向链接从当前链接关系派生，目标变化无需改写相邻页面。

将 `wiki/sources/` 下的页面标为摘要。仅凭前置元数据中的路径无法证明来源。只有经授权单独采集的 Source 能定位到原件的精确版本时，才允许引用原件。否则引用页面，报告原件缺失并继续导入。默认不导入 `raw/` 和附件。

## Identity and replay

页面身份由 `(scope_id, project_key, relative_path)` 确定。路径相对项目根目录，以斜杠分隔，保留大小写，导入前拒绝路径冲突。移动项目目录时沿用项目标识即可保留身份。页面改名产生新身份。同一 Scope 内同一项目的导入与同步串行执行。

将原文字节的摘要与该页最近一次接收的快照比较。与当前快照相同则跳过。发生变化时，对页面标识、前驱事件 ID、操作及摘要做无歧义编码，生成稳定的事件 ID。提交前持久化待提交事件，重试复用原 ID。A → B → A 的前驱不同，因此保留三个事件。检查点丢失时，先按已接收事件恢复，再继续采集。

[Artifact 插件](../docs/develop/plugins.md)消费带版本的事件投影。在 `generate` 中用 `writer.stable_id` 生成稳定页面 ID，检查前驱，通过 `tx.put` 提交事件 ID、原文、路径和 `source_refs`。已应用的事件跳过，缺少前驱时暂缓处理。事务提交后才报告发布成功。启用同步前必须验证跨批次的有序恢复。

## Retrieval and sync

按 Scope、页面 ID 和版本索引标题与段落范围。`search_artifacts` 先限定有权访问的当前页面，再按词项匹配排序。每页返回最匹配的原文段落、版本和章节标题。返回前核对当前版本和生命周期。遵守分区条数与剩余字节预算，计入引用开销。没有可容纳的有效段落时跳过该结果。索引可从已发布版本重建，无需重新读取项目。

启用同步后，跨批次暂存文件清单。只有确认项目根目录正确、完整扫描结束且所有批次均已确认接收后，才可列出待删除项。用户明确确认缺失路径后，再次检查文件仍不存在才发送删除事件。已确认删除的页面退出新检索，历史版本保留可读。根目录缺失、权限错误、取消或批次不完整均不得触发删除。文件重新出现时，以新事件恢复同一页面 ID。

## Acceptance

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

首个经过验证的分区配置应随哪个宿主交付？在现有检查点限制下，runner 能否从已接收的 Source 恢复前驱状态，还是同步需要插件自行维护清单存储？

# Future possibilities

后续单独评估改名识别和基于链接的排序。双向编辑、从原件重建 Wiki 和图谱界面不在本提案范围内。
