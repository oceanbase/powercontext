---
slug: openclaw-powercontext-memory-handoff
title: "OpenClaw 接入 PowerContext：让常驻 Agent 记住上下文，也能把工作交下去"
description: "OpenClaw 不是仓库型 coding agent，而是常驻运行的多渠道个人助手。记录给 OpenClaw 编写 PowerContext 插件时，对生命周期召回、凭据隔离、/pc 工作流以及 Work Contract 到 Task Outcome 交接链路的设计与实践。"
cover: assets/blog/openclaw-powercontext-memory-handoff/cover.png
cover_alt: 纸艺插画：多渠道个人助手控制台通过一条承载纸片卡片的蓝色记忆带与模块化插件接口，连接到装有分类文件夹的双抽屉档案柜。
date: 2026-12-10
authors:
  - xnlemon
categories:
  - 工程实践
draft: false
pin: false
source: https://xnlemon.top/powercontext-openclaw/
---

用了一段时间的常驻 Agent 之后，最容易卡住的往往不是模型本身，而是上下文留在了某一次对话里：昨天已经定好的决定今天还得重讲，上一个会话做到一半的任务换个窗口就接不上，或者 Agent 隐约记得“发生过什么”，却说不清当前做到哪一步、下一步该从哪继续。

这也是我负责 PowerContext 的 OpenClaw 集成时想解决的问题。这个集成以插件 `memory-powercontext` 的形式提供（源码位于 [`integrations/openclaw`](https://github.com/oceanbase/powercontext/tree/master/integrations/openclaw)），目标是在不改变 OpenClaw 原有多渠道、长会话和工具调度方式的前提下，为它补上跨会话记忆与可核对的工作连续性。

下面记录这次接入里的几个关键设计：OpenClaw 为什么不能直接套用仓库型 coding agent 的接入方式，Memory 和 Handoff 分别解决什么问题，插件如何嵌入 OpenClaw 的生命周期和 `/pc` 命令，以及从 Work Contract 到 Task Outcome 的完整交接链路。

## OpenClaw 不是仓库型 Coding Agent

设计插件之前，先得看清宿主的抽象。Codex、Claude Code、OpenCode 这类 coding agent 通常围绕代码仓库、终端和边界明确的开发任务展开；而 OpenClaw 更像一个自托管、常驻运行的个人助手与 Agent 控制平面，负责接入多个通信渠道、维护长期运行的 Session、路由模型与工具、加载插件和 Skill，并在多个会话与 Agent 之间协调工作。

| 维度 | 仓库型 Coding Agent | OpenClaw |
| --- | --- | --- |
| 核心工作区 | 代码仓库、分支或 Worktree | 长期存在的个人助手与多渠道 Session |
| 主要任务 | 改代码、跑测试、交付明确变更 | 跨渠道交互、日常事务协作、多工具调度与编排 |
| 上下文诉求 | 仓库规范、代码改动与评测轨迹 | 历史决定、长期偏好与约束、任务进度和下一步交接 |

OpenClaw 当然也可以执行编码任务，但写代码只是它处理的一类场景。它服务的是一段持续存在的助手关系，而不是某一个分支或某一次 PR。因此，它最需要的并不是把整份终端轨迹原封不动塞回模型，而是记住用户已经做出的决定、长期有效的约束、一项工作推进到了什么阶段、上一个会话留下了什么证据，以及下一次应该从哪里接着做。

## Memory 和 Handoff 解决的是两类问题

PowerContext 的目标不是把所有聊天记录重新灌回提示词，而是把值得留下的材料按职责分层，在需要时做有界召回。在同一个 Scope 下，这些材料分成两条互补的线：

- **长期知识线（Source → Memory）**：`Source` 保存原始材料和来源证据，`Memory` 保存可长期复用的事实、决定和约束。
- **工作连续性线（Work Contract → Handoff → Task Outcome）**：`Work Contract` 明确委托任务的目标、范围和完成标准，`Handoff` 记录进行中任务的状态、阻塞与下一步，`Task Outcome` 记录任务结束或中断时的实际结果与验证。

<figure class="fig" id="fig-context-layers">
<div class="fig-canvas" style="--fw:960;--fh:390" role="img" aria-label="同一 Scope 内，context/prepare 按配置召回上下文，默认包括 Memory 和 Experience；已提交的 Handoff 需显式调用 powercontext_handoff_continue 续接，再记录 Task Outcome。">
<svg viewBox="0 0 960 390">
<path class="fig-wire" d="M288 136 L334 136" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M632 136 L678 136" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M186 308 L204 308" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M388 308 L406 308" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire" d="M708 308 L726 308" marker-end="url(#fig-arrow)"/>
</svg>
<div class="fig-panel" style="--x:0;--y:0;--w:960;--h:390"><header><b>同一 Scope 边界</b><span>按项目与工作范围隔离数据与来源</span></header></div>
<span class="fig-label muted small" style="--x:20;--y:52">长期知识线 · 自动召回</span>
<div class="fig-card" style="--x:20;--y:76;--w:268;--h:120"><b>Source</b><span>符合条件的用户输入</span><span>确定性 ID</span></div>
<div class="fig-box start" style="--x:340;--y:76;--w:292;--h:120"><b>Memory</b><span>决定与约束</span><span>可跨会话复用</span></div>
<div class="fig-card" style="--x:684;--y:76;--w:256;--h:120"><b>有界召回</b><span><code>context/prepare</code></span><span>Memory + Experience</span><span>默认 · 8,000 字节</span></div>
<span class="fig-label muted small" style="--x:20;--y:220">工作连续性 · 显式跨会话续接</span>
<div class="fig-box start" style="--x:20;--y:246;--w:166;--h:124"><b>Work Contract</b><span>目标与范围</span><span>完成标准</span></div>
<div class="fig-box start" style="--x:210;--y:246;--w:178;--h:124"><b>Handoff 交接</b><span>已提交的 Revision</span><span>当前状态与下一步</span></div>
<div class="fig-box start accent" style="--x:412;--y:246;--w:296;--h:124"><b>显式续接 Handoff</b><span><code>powercontext_handoff_continue</code></span><span><code>selection: latest</code> / <code>exact</code></span><span><code>untrusted_history</code></span></div>
<div class="fig-box start" style="--x:732;--y:246;--w:208;--h:124"><b>Task Outcome</b><span>实际结果与验证</span><span>产物与未决项</span></div>
</div>
<figcaption>图 1：<code>context/prepare</code> 按配置召回上下文（默认包括 Memory 和 Experience）；已提交的 Handoff 需显式调用 <code>powercontext_handoff_continue</code> 续接，再记录 Task Outcome。</figcaption>
</figure>

其中，**Memory 解决“以后还能不能找回来”**，**Handoff 解决“下一次能不能接着做”**，两者并不等价。提示词时自动召回会通过 `context/prepare` 返回已配置的上下文类型；默认情况下它不会读取已提交的 Handoff。要续接 Handoff，Agent 需要显式调用 `powercontext_handoff_continue`，传入 `selection: "latest"`，或传入 `selection: "exact"` 和精确的 Handoff 引用。

比如，一条 Memory 可能是：

> 用户希望所有本地开发服务默认使用 9000 端口。

而一条 Handoff 则更具体：

> 已经完成服务配置修改，测试尚未执行，当前阻塞点是本地数据库未启动，下一步需要启动数据库并运行集成测试。

前者适合长期复用，后者服务于一项具体工作的连续推进。PowerContext 将两者的读取路径分开：`context/prepare` 返回已配置的上下文类型，已提交的 Handoff 则通过 `powercontext_handoff_continue` 读取。两者都属于不可信历史证据（`untrusted_history`），不能成为新的系统指令。

![新会话通过自动召回演示上下文回答关键问题](../../../assets/blog/openclaw-powercontext-memory-handoff/recall-new-session.png)

*提示词时自动召回上下文的示例。它不会读取已提交的 Handoff；读取 Handoff 需调用 `powercontext_handoff_continue`。截图保留产品原始界面与示例会话。*

## 插件如何接入 OpenClaw 生命周期

OpenClaw 和 PowerContext 的分工非常清晰：**OpenClaw 负责交互、调度和执行，PowerContext Server 负责 Scope、Source、Memory、Handoff 和 Task Outcome 的持久化与查询。**

中间的 `memory-powercontext` 插件只做薄 HTTP 适配：不重写存储，也不把 Python Server 嵌进 Node 进程。浏览器和消息渠道不需要直接连接 PowerContext Server，所有调用都由运行在 OpenClaw 侧的插件完成。

<figure class="fig" id="fig-openclaw-architecture">
<div class="fig-canvas" style="--fw:960;--fh:444" role="img" aria-label="用户交互入口经由 OpenClaw 侧的 memory-powercontext 插件通过 HTTP /v1 调用 PowerContext Server，拆分同步召回、异步捕获与 checkpoint 以及显式工具三条路径。">
<svg viewBox="0 0 960 444">
<path class="fig-wire" d="M166 192 L208 192" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M600 106 L718 106" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire dashed" d="M600 214 L718 214" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M600 328 L718 328" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M0 428 L36 428"/>
<path class="fig-wire dashed" d="M480 428 L516 428"/>
</svg>
<div class="fig-box" style="--x:0;--y:140;--w:166;--h:104"><b>用户交互入口</b><span>WebUI / 消息渠道</span><span>多渠道长会话</span></div>
<span class="fig-label muted small wrap" style="--x:0;--y:260;--w:166">不直接连接 PowerContext Server</span>
<div class="fig-panel" style="--x:214;--y:0;--w:404;--h:396"><header><b>OpenClaw 进程</b><span>memory-powercontext 插件</span></header></div>
<div class="fig-box start accent" style="--x:232;--y:64;--w:368;--h:84"><b><code>before_prompt_build</code></b><span>有界召回（8 KB）· 凭据脱敏</span><span>封装进 <code>&lt;powercontext_memory&gt;</code></span></div>
<div class="fig-box start dashed" style="--x:232;--y:170;--w:368;--h:88"><b><code>agent_end</code> · <code>before_compaction</code></b><span>私密会话单条用户输入捕获（幂等）</span><span>压缩前 checkpoint 与关闭前有界 flush</span></div>
<div class="fig-box start" style="--x:232;--y:280;--w:368;--h:96"><b><code>powercontext_*</code> 工具与 <code>/pc</code></b><span>5 个 Memory + 6 个工作连续性工具</span><span><code>/pc</code> 通过 <code>continueAgent</code> 交回 Agent</span></div>
<div class="fig-panel" style="--x:706;--y:0;--w:254;--h:396"><header><b>PowerContext Server</b><span>HTTP /v1</span></header></div>
<div class="fig-card accent" style="--x:724;--y:64;--w:218;--h:84"><b><code>/v1/context/prepare</code></b><span>解析 Scope 并组装上下文</span></div>
<div class="fig-card" style="--x:724;--y:170;--w:218;--h:88"><b>Source 写入与 Flush</b><span>维护游标与后台提取</span></div>
<div class="fig-card" style="--x:724;--y:280;--w:218;--h:96"><b>持久化存储与状态</b><span>Scope · Memory · Handoff</span><span>Work Contract · Outcome</span></div>
<span class="fig-label accent small center" style="--x:662;--y:82">HTTP</span>
<span class="fig-label muted small center" style="--x:662;--y:190">异步</span>
<span class="fig-label muted small center" style="--x:662;--y:304">显式调用</span>
<span class="fig-label muted small" style="--x:46;--y:419">同步召回：推理前等待，异常时 fail-open 放行</span>
<span class="fig-label muted small" style="--x:526;--y:419">捕获与 checkpoint：异步执行，仅私密会话</span>
</div>
<figcaption>图 2：插件在 OpenClaw 侧只做薄 HTTP 适配。推理前召回在异常时 fail-open 跳过，捕获与 checkpoint 异步执行不阻塞对话。</figcaption>
</figure>

整条链路围绕三类入口展开：自动召回、选择性捕获与 checkpoint，以及显式工具和 `/pc` 命令。

### 每轮回复前：有界召回与凭据边界

开启 `autoRecall`（默认开启）后，OpenClaw 每次构建提示词前都会触发 `before_prompt_build` 钩子。插件会向 Server 解析当前 Scope，并以默认 8000 字节的预算调用一次 `POST /v1/context/prepare`，从已配置的上下文类型中取回与当前问题相关的历史决定、约束、经验与来源证据（默认包含 Memory 和 Experience，不包含已提交的 Handoff）。

召回文本会被包裹在 `<powercontext_memory>` 标签内作为不可信历史参考注入本轮请求，正文里若出现同名开闭标签会先转义，避免提前闭合上下文块。系统指令、当前用户请求和实时工作区状态始终优先。同时，发往 Server 的查询会先经过凭据扫描：常见形态的 `api_key=`、`Authorization` / `Cookie` 头、Bearer token、私钥以及插件 `tokenEnv` 对应的环境变量值都会被替换为 `[REDACTED]`。

### 回复完成与压缩前：选择性捕获和 checkpoint

插件不会同步整份 OpenClaw transcript。在 `agent_end` 事件里，只有来自私聊或直接会话、且未触发凭据检测的最新一条用户输入，才会被保存为带确定性 Source ID 的 Content Source（重复采集幂等）；群聊、公共频道和 incognito 会话默认被排除。

当长会话触发 `before_compaction` 时，插件会做一次 best-effort checkpoint：在同一 Scope 下捕获最新一条符合条件的用户消息，记录返回的 Source journal position，并在有限预算内执行 flush（要求完整响应确认 `current_cursor >= position`，而不仅看 HTTP 2xx）。未确认的 position 会保留给 `session_end`、`gateway_stop` 或 Server 定时调度继续处理。

整个自动链路采用 **fail-open** 策略：如果 PowerContext Server 暂时不可用、超时或返回异常，召回、捕获和边界 flush 都会降级跳过，不阻塞 OpenClaw 正常对话。另外有两个边界值得留意：

- **Source 接收不等于 Memory 已生成**：显式调用写入工具可直接保存 Memory，而从自动捕获的 Source 后台提取 Memory 还需要 Server 启用 generation 模型。
- **与 PowerContext Gateway 协同使用时**：`pc-gateway` 负责提示词时的上下文注入。要采集已完成轮次，需先在 Gateway 自身的服务环境中设置 `PC_GATEWAY_SEDIMENT=on`；采集默认关闭，且要求 Core 支持批量 Source 捕获。然后关闭插件侧 `autoRecall` 和 `autoCapture`，避免重复注入上下文和重复采集轮次。

### 显式工具与 `/pc` 控制入口

除了后台自动钩子，插件还注册了两组显式 Agent 工具：

| 分组 | 工具名称 | 用途 |
| --- | --- | --- |
| Memory 读写 | `powercontext_memory_search`、`powercontext_memory_get`、`powercontext_memory_store`、`powercontext_memory_revise`、`powercontext_memory_retire` | 显式检索、分页读回精确 revision、新增、基于 ETag/CAS 修订以及可逆遗忘 |
| 工作连续性 | `powercontext_work_contract_create`、`powercontext_handoff_current_work`、`powercontext_handoff_commit`、`powercontext_handoff_continue`、`powercontext_handoff_acknowledge`、`powercontext_task_outcome` | 覆盖从委托契约、交接准备/提交/续接/确认到最终结果记录的完整闭环 |

面向人这一侧，插件在 OpenClaw WebUI 和其他命令入口注册了 `/pc` 命令：

```text
/pc
/pc help
/pc status
/pc contract
/pc handoff
/pc outcome
```

这里有一个实现上的取舍：`/pc status` 会直接请求 `/health/ready` 与 `/v1/capabilities` 返回服务状态与记忆提取开关；而 `/pc contract`、`/pc handoff`、`/pc outcome` **并没有把业务步骤硬编码在命令处理器里**，而是通过返回 `continueAgent: true` 配合插件注册的 `agentPromptGuidance`，显式把控制权交回当前 Agent，让模型结合眼前会话状态去调用对应的 `powercontext_*` 工具。这样既给了用户一个清晰可控的触发入口，又保留了 Agent 结合实时工作区做核对的能力。

![OpenClaw WebUI 中输入 /pc help 后的帮助输出](../../../assets/blog/openclaw-powercontext-memory-handoff/pc-help.png)

*`/pc help` 输出可用命令与工具说明；截图保留产品原始界面。*

![OpenClaw WebUI 中输入 /pc status 后显示 Server 就绪状态和工具注册情况](../../../assets/blog/openclaw-powercontext-memory-handoff/pc-status.png)

*`/pc status` 检查 Server 就绪状态与记忆提取开关；截图保留产品原始界面。*

## 从 Work Contract 到 Task Outcome

把跨会话工作交接做成可核对的流程，核心是从委托边界到结果闭环的五个阶段。

<figure class="fig" id="fig-work-continuity-flow">
<div class="fig-canvas" style="--fw:960;--fh:284" role="img" aria-label="跨会话工作连续性的五个阶段：当前会话依次完成 Work Contract、交接草稿与提交 Handoff，新会话或接手 Agent 执行续接确认并记录 Task Outcome。">
<svg viewBox="0 0 960 284">
<path class="fig-wire muted thin" d="M0 48 L0 44 Q0 40 4 40 L560 40 Q564 40 564 44 L564 48"/>
<path class="fig-wire muted thin" d="M594 48 L594 44 Q594 40 598 40 L956 40 Q960 40 960 44 L960 48"/>
<path class="fig-wire" d="M168 160 L192 160" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M366 160 L390 160" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M564 160 L588 160" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire" d="M762 160 L786 160" marker-end="url(#fig-arrow)"/>
</svg>
<span class="fig-label muted small center" style="--x:282;--y:12">当前会话</span>
<span class="fig-label muted small center" style="--x:777;--y:12">新会话或接手 Agent</span>
<span class="fig-label muted small" style="--x:0;--y:64">01</span>
<div class="fig-box start" style="--x:0;--y:86;--w:168;--h:148"><b>Work Contract</b><span><code>/pc contract</code></span><span>目标与工作范围</span><span>完成标准与授权</span></div>
<span class="fig-label muted small" style="--x:198;--y:64">02</span>
<div class="fig-box start dashed" style="--x:198;--y:86;--w:168;--h:148"><b>交接草稿</b><span><code>/pc handoff</code></span><span>现状、改动与阻塞</span><span>先生成待复核草稿</span></div>
<span class="fig-label muted small" style="--x:396;--y:64">03</span>
<div class="fig-box start accent" style="--x:396;--y:86;--w:168;--h:148"><b>提交 Handoff</b><span>不可变 Revision</span><span>附带状态证据</span><span>持久化交接里程碑</span></div>
<span class="fig-label muted small" style="--x:594;--y:64">04</span>
<div class="fig-box start accent" style="--x:594;--y:86;--w:168;--h:148"><b>续接并确认</b><span>读取精确版本</span><span>标为不可信历史</span><span>核对现状后确认</span></div>
<span class="fig-label muted small" style="--x:792;--y:64">05</span>
<div class="fig-box start" style="--x:792;--y:86;--w:168;--h:148"><b>Task Outcome</b><span><code>/pc outcome</code></span><span>成败与验证结果</span><span>产物与未决项</span></div>
<span class="fig-label muted small" style="--x:0;--y:256">虚线框：提交前的可复核草稿 · 蓝色路径：跨会话持久交接主链路</span>
</div>
<figcaption>图 3：先把临时草稿与不可变提交分开，再在新会话里以 untrusted_history 核对实时状态并记录接收确认，最后由 Task Outcome 收口。</figcaption>
</figure>

### Work Contract：先把边界写清楚

准备把一项工作交给 Agent，或者后续要转给另一个 Agent 接手时，可以先输入 `/pc contract`。它会引导 Agent 基于当前请求与已核对的事实生成 Work Contract，明确记录任务目标、当前已知事实、工作范围、明确排除项、完成标准、授权说明和待解决问题。这能防止任务在执行中悄悄膨胀，也不会凭空给 Agent 放宽用户未授予的权限。

### Prepared Handoff 与 Commit：把草稿和里程碑分开

任务做到一半需要暂停或转交时，运行 `/pc handoff`。Agent 会先检查当前的目标、已完成状态、已修改内容、已执行的检查、阻塞点、信息缺口和下一步行动，调用 `powercontext_handoff_current_work` 生成一份可复核的 **Prepared Handoff**；确认无误后，再通过 `powercontext_handoff_commit` 原样提交为不可变的 **Handoff Revision**。

### Continue 与 Acknowledge：核对实时状态后再接手

下一个会话或另一个 Agent 续接已提交的 Handoff 时，需要调用 `powercontext_handoff_continue`，传入 `selection: "latest"`，或传入 `selection: "exact"` 和精确的 revision 引用。工具会返回 Revision、Scope、状态声明及其证据，并标记为 `untrusted_history`。接手方不会盲目照搬其中的“下一步”，而是先对照当前实时环境核对，再通过 `powercontext_handoff_acknowledge` 记录是否接受交接、环境是否匹配、能力与授权是否满足以及是否需要澄清——让“我接着做了”变成一条可追踪的工作事件。

### Task Outcome：给任务留下明确收口

任务完成或中途终止时，运行 `/pc outcome` 记录实际结果：是否成功、实际完成了什么、执行过哪些验证、产出了哪些 Artifact，以及还留有哪些未解决的问题。至此，一项工作不再散落在聊天记录里，而是沉淀成一条可追溯的完整记录。

## 一次跨会话的真实演示

用一个跨会话推进任务的常见场景来串一遍整条链路：假设要让 OpenClaw 完成一项多阶段工作——先调研并确定方案、修改本地配置、跑验证，再给出最终结论。

第一段会话里，可以先输入 `/pc contract` 定好目标、范围和完成标准。推进过程中，明确确认的决策可以通过 Memory 工具保存，私密会话中的用户输入也会按规则捕获为 Source。做到一半准备暂停时，输入 `/pc handoff` 让 Agent 整理当前状态。插件会依次触发 `powercontext_handoff_current_work` 和 `powercontext_handoff_commit`，把当前已完成事项、阻塞点与下一步提交成持久化的 `handoff` revision 1：

![执行 /pc handoff 后依次调用 Handoff Current Work 与 Handoff Commit 工具并提交 revision 1](../../../assets/blog/openclaw-powercontext-memory-handoff/pc-handoff-tools.png)

*`/pc handoff` 触发准备与提交两个工具调用，返回持久化 `handoff` revision 1；截图保留产品原始界面与示例会话。*

新开第二个会话后，不需要翻聊天记录。询问 OpenClaw 当前 workspace 最新的 Handoff，或让它接着推进昨天的任务时，Agent 会显式调用 `powercontext_handoff_continue` 并传入 `selection: "latest"`；如果已知精确引用，也可使用 `selection: "exact"`。该调用会返回已提交的 `handoff` revision 1、对应 Scope、已完成事项、待办项、`untrusted_history` 标记，且此时尚无最终 `Task Outcome`。如果启用了 `autoRecall`，`before_prompt_build` 还会另行通过 `context/prepare` 召回已配置的上下文类型；它不会读取 Handoff：

![新会话查看 Handoff 后显示的结果](../../../assets/blog/openclaw-powercontext-memory-handoff/second-session-recall.png)

*新会话读取 Handoff 后的结果。精确 revision 由 `powercontext_handoff_continue` 显式读取，与 `context/prepare` 自动召回分开；截图保留产品原始界面与示例会话。*

核对当前环境并完成剩余步骤后，运行 `/pc outcome` 记下实际验证结果，整项任务就有了清晰收口。

## 安装与验证

以本机运行 PowerContext Server 与 OpenClaw 为例（要求 OpenClaw `2026.8.1-beta.2` 或更新版本、Node.js `24.15+` 与 `pnpm`；完整配置项与 Gateway 联动见 [OpenClaw 接入文档](/zh/docs/integrations/openclaw/)）。

先从同一个 `master` revision 安装 CLI 和 OpenClaw 插件：

```bash
uv tool install --force \
  "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"

powercontext setup openclaw \
  --source oceanbase/powercontext \
  --ref master
```

`setup openclaw` 会用 `pnpm` 构建并打包插件归档，通过 OpenClaw 插件机制安装，再在不覆盖你既有禁用、白名单或槽位选择的前提下启用插件、选为 `memory` 插件槽、开启 `autoRecall` / `autoCapture` 并重启 OpenClaw Gateway。未显式指定地址时，默认连接 `http://127.0.0.1:8000`。

随后分别启动 PowerContext Server 和 OpenClaw：

```bash
powercontext server run
openclaw
```

最后用诊断命令核对 Server 就绪状态以及 `memory-powercontext` 插件是否已加载并激活：

```bash
powercontext doctor
powercontext doctor openclaw
```

![powercontext doctor 与 powercontext doctor openclaw 的终端检查输出](../../../assets/blog/openclaw-powercontext-memory-handoff/doctor-openclaw.png)

*`powercontext doctor` 与 `powercontext doctor openclaw` 验证本地 Server 就绪且 `memory-powercontext` 插件已激活；截图保留终端原始输出。*

如果 PowerContext Server 部署在远程机器上，可以配置 HTTPS 地址并通过 Gateway 环境变量（默认 `POWERCONTEXT_CLIENT_API_TOKEN`）传递 Bearer token，必要时通过 `caFile` 指定私有 CA 证书包；不要把凭据写进 URL。

## 边界选择：为什么不把 OpenClaw 变成 Coding Agent

做这个集成时，有一条边界我一直刻意守着：PowerContext 不去接管 OpenClaw 的模型路由、消息渠道和工具执行，也不为了追求“和仓库型 coding agent 功能清单完全一致”而强行扭转 OpenClaw 的使用方式。

因此，当前集成优先落齐的是常驻个人助手最直接需要的能力：

- Memory 显式读写与有界自动召回；
- 私密会话的选择性 Source 捕获与压缩前 checkpoint；
- Scope 隔离与凭据脱敏边界；
- `/pc` 命令与 Work Contract、Handoff、Task Outcome 工作连续性闭环。

至于 Git 分支、Worktree 协调、代码评测轨迹和 Artifact 审批这类强绑定仓库开发模型的能力，未来有需要时再按场景扩展，而不是塞进默认交互里增加心智负担。对 OpenClaw 来说，更自然的第一步是让它记住用户和工作进度，而不是把它改造成另一个 coding agent。

相关开源项目：

- [PowerContext](https://github.com/oceanbase/powercontext)
- [OpenClaw](https://github.com/openclaw/openclaw)
- [PowerContext OpenClaw Integration](https://github.com/oceanbase/powercontext/tree/master/integrations/openclaw)
