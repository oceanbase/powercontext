---
title: 保存与召回 Memory
description: 保存项目决策、检索相关历史并纠正过时 Memory。
---

# 保存与召回 Memory

Memory 用于保存持久的决策、约束和事实，每条新记忆对应独立的 `atomic-memory` Artifact。完整接口、四态与旧 API 兼容见[使用 Atomic Memory](atomic-memory.md)。

`PreparedContext` 为单次请求筛选相关历史，属于临时结果，不会写入新的 Memory。

## 保存、召回与纠正

1. 完成 [Quick Start](../get-started/quickstart.md)，让不同会话解析到相同 Scope。
2. 显式请 Agent 保存信息。直接调用 `remember_memory` 不需要模型。
3. 使用 `search_memory` 搜索，或在宿主提供对应工具时用 `list_memory_entries` 和 `get_memory_entry` 检查条目。
   引用结果时保留返回的精确 ArtifactRef；精确历史按 Atomic Memory revision 读取。
4. 使用通用 Artifact Replace 修订正文，或通过 Atomic lifecycle 将记忆设为 forgotten；正文和历史保留，
   可使用恢复接口重新在役。修订正文需要当前正文 ETag，遗忘需要精确引用和 state_version。

各宿主工具名称不同，见[接入 Agent](../integrations/index.md)。完整请求结构和并发要求见 [HTTP API](../develop/http-api.md)。

### FTS 查询归一化与准入规则

FTS 的候选检索与准入共用同一组归一化查询词，且直接搜索、上下文准备与放宽后的 recall gate 均遵循相同规则（存储文本和向量查询保持不变）：

- **虚词与指令过滤**：归一化会排除较长查询中的常见英语虚词，并过滤问题前后独立的执行指令（如 “Use only supplied context”、“Do not call tools, read files, inspect old sessions, or delegate” 等），避免指令词误匹配无关事实。
- **保留规则**：显式加引号的词始终参与检索（包括 `"AND" "OR" precedence` 中作为标识符的虚词）；包含领域信息的指令、未识别措辞，以及整个查询只包含执行指令时，均保留查询词参与匹配。
- **默认准入门槛**：要求匹配剩余不同查询词的 25% 且至少 2 个词；仅含 1–2 个词的查询只需匹配 1 个词。

## 在 Dashboard 中比较相似记忆

打开一条有效记忆并选择「查找相似记忆」。每次搜索或重试仅在当前空间使用所选版本的正文执行文字搜索，无需嵌入服务。正文超过 8,192 个字符时，面板会提示只使用了开头部分。结果按搜索顺序列出至多五条其他有效记忆，供你判断，不会自动判定冲突。

可打开结果链接查看确切版本，或选择「比较正文」。左侧用删除线标记原文删减，右侧用下划线标记新增内容。例如，比较 Python 3.11 和 Python 3.12，检查前后各行中的适用环境。两侧均显示 ID、类型和版本号。后续编辑不会替换所选版本。若版本不可用，请重新选择。选择「返回结果」可回到列表，收起「查找相似记忆」会清空结果，两条记忆均保持原样。

## 自动上下文与提取

- **召回 Hook**：向 Server 请求带大小上限的 `PreparedContext`，无相关信息时返回 `empty` 属正常结果；历史内容仅作参考，不覆盖当前指令或项目现状。
- **上下文组装**：按[输出标准上下文文本](prepare-context-text.md)选择 Memory、Experience、Profile 和 Topic Memory，并配置输出顺序与条数上限。
- **后台提取与向量**：采集 Prompt 生成 Source 证据，是否提取为 Memory 由后台处理模型决定。按[模型配置](../get-started/configure-models.md)启用生成模型，按[向量搜索](configure-vector-search.md)配置 Embedding，并在记录项目信息前确认宿主的采集开关。
- **Topic Memory 入口**：通过 `search_topic_memory` 和 `get_topic_memory` 独立检索；显式写入 Memory 不会自动启用 Topic Memory，相关设置见[配置](../operate/configuration.md)。
- **其他载体**：交接任务边界使用 [Handoff](memory-and-handoff.md)，保留原始证据使用 [Sources](sources.md)。
