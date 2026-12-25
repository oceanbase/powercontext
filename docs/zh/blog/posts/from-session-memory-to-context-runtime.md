---
title: 从会话记忆到 Context Runtime：当 Agent 开始“连续工作三年”，上下文底座该怎么设计？
description: 整理自 2026 年 12 月 12 日 AAIF 北京首届 Meetup 分享实录，拆解超长程 Agent 的上下文瓶颈、PowerContext 三层架构、第三代网关与前缀缓存协同，以及 LoCoMo 与 SWE-bench Pro 实测数据。
slug: from-session-memory-to-context-runtime
date: 2026-12-12
authors:
  - beaten
categories:
  - 工程实践
cover: assets/blog/from-session-memory-to-context-runtime/cover.jpg
cover_alt: AAIF 北京 Meetup 英文冰山示意图：展示“从让 AI 看见，到让 AI 行动”，水面之上是文档、网页、README、笔记、系统配置与任务提示，水面之下是业务知识、业务能力、架构、架构约束、系统生命周期与工程复杂度。
draft: false
pin: false
---

> 2026 年 12 月 12 日，在 **AAIF 北京首届 Meetup 暨成立一周年庆祝酒会**现场，**PowerContext Maintainer 汤庆**分享了议题《从会话记忆到 Context Runtime：面向 Agent 持续工作的上下文底座设计与实践》。
>
> 本文整理自现场实录，带你拆解：**超长程 Agent 的真正瓶颈在哪？为什么必须从“记忆”升级到“Context Runtime”？以及如何在保证更准的同时，把 Token 账单打下来。**

## 本文核心亮点速览

- **视角跃迁**：当 Agent 从“跑三天”走向“跑三年”，真正卡脖子的不是模型封装，而是水面之下的隐性数据与上下文。
- **架构升级**：从 PowerMem（纯记忆）进化到 PowerContext（Context Runtime），用 **Sources → Artifacts → 按需组装** 三层模型 + **Git 式版本溯源**，打破多 Agent 上下文孤岛。
- **成本真相**：揭秘**第三代网关**与前缀缓存的深度协同——为什么“头部加一个时间戳”会让你的账单暴涨十倍？
- **硬核实测**：LoCoMo 准确率 **90%+**、检索耗时降至 **700ms+**；SWE-bench Pro（Codex + GPT-5.6）解决率从 **82% 提至 85% 以上**；**计入后台记忆生成开销后，总 Token 消耗仍直降 32% 以上。**

## 01｜当 Agent 开始“陪伴孩子从高一到高三”，瓶颈藏在水面之下

今年初，在和几位 AI 创业者、研究者交流时，有一个场景给了汤庆极大的触动。

过去大家聊“长程 Agent”，想象的大多是连续跑三五天、一周，顶多半个月的任务。但现在，已经有人在探索**以年为单位——三年、五年，甚至十年、二十年持续运行的超长程 Agent**。

比如一个极具画面感的教育陪伴场景：

> 一个 Agent 从高一开始陪伴孩子，一直走到高三高考。这三年里，孩子的每一次练习、补习计划、薄弱知识点、情绪与学习节奏，都源源不断输入给这个“数字伴侣”。

这说明，Agent 正在走出“写几行代码、跑几个小脚本”的玩具阶段，开始真正融入人类生活与企业的核心业务流。

可问题随之而来：**用几行代码封装大模型跑个 Demo 很容易，但要让一个 Agent 跨天、跨年、跨会话稳定干活，最难的到底是什么？**

答案往往出乎意料——**不是模型，而是数据层。**

拿今天落地最成熟的 Coding Agent（Claude Code、Codex、WorkBuddy 等）来说，Agent 面对的信息其实像一座冰山：

- **水面之上**：你看得见的代码、文件、目录结构；
- **水面之下**：团队日常沟通达成的共识、隐含的业务领域知识、历史架构约束、企业私有域规范……

每个做过 AI 落地的人都有痛感：花一两天做出炫酷 Demo 很简单，但真正进到复杂业务里，Agent 却频频犯错。

**从“AI 看懂代码”到“AI 正确行动”，中间缺的正是把水面之下的隐性上下文，持续、准确地“喂”上去的能力。**

## 02｜为什么从 PowerMem 升级到 PowerContext？

大模型有一个天然的硬约束——**上下文窗口**。

回头看这两年的技术演进：从 **Prompt Engineering（提示词工程）**，到 **RAG（检索增强生成）**，再到 **Memory（会话记忆）**，以及如今 Anthropic、OpenAI 等都在重仓投入的 **Context Engineering（上下文工程）**，其实一直都在死磕同一件事：

> **怎么在有限的上下文窗口里，把信息塞得更准、更合理、更省钱？**

它们并不是互相替代，而是层层包含的关系：

- **RAG** 解决模型训练知识滞后、读不到企业私有资料的问题；
- **Memory** 解决跨对话“健忘症”（昨天刚交代过，今天新开窗口就全忘）；
- **Context Runtime** 则是回归“上下文”本身——不再把记忆和 RAG 割裂开来，而是把所有碎片化信息统一融合管理，在长程任务的**每一步执行时**，动态、工程化地注入最合适的上下文。

这也是团队在 2025 年做出开源记忆项目 **PowerMem** 之后，今年将其全面升级为 **PowerContext** 的根本原因。

用数据库团队最熟悉的视角来看，PowerContext 构建的是一套完整的**上下文数据飞轮**：

**采集入库（积累价值） → 整理与检索 → 动态注入模型 → 执行结果反哺（Feedback）**

只有形成闭环，人与 Agent 在协作中产生的经验才不会随会话关闭而蒸发，而是越用越厚、越用越聪明。

## 03｜PowerContext 核心设计三大拆解

<figure class="fig" id="fig-powercontext-architecture">
<div class="fig-canvas" style="--fw:960;--fh:524" role="img" aria-label="PowerContext 上下文运行时架构：展示多 Agent 生态接入、证据捕捉—制品提炼—混合召回—上下文包组装四阶段流转、SQLite/OceanBase/seekDB 存储与混合检索底座、上下文治理与溯源，以及来自下一位 Agent 的异步反馈回路。">
<svg viewBox="0 0 960 524">
<path class="fig-wire" d="M204 156 L246 156" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M460 139 L494 139" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M604 182 L604 191 Q604 200 595 200 L362 200 Q356 200 356 206 L356 212" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire" d="M356 312 L356 360" marker-end="url(#fig-arrow)" marker-start="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M460 262 L494 262" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M708 262 L722 262 Q732 262 732 252 L732 189 Q732 180 741 180 L750 180" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire dashed muted" d="M858 132 L858 30 Q858 20 848 20 L230 20 Q220 20 220 30 L220 108 Q220 118 230 118 L246 118" marker-end="url(#fig-arrow-muted)"/>
<path class="fig-wire dashed muted thin" d="M656 306 L656 360" marker-end="url(#fig-arrow-muted)"/>
</svg>
<div class="fig-panel" style="--x:0;--y:40;--w:204;--h:282"><header><b>Agent 生态</b></header></div>
<div class="fig-card center" style="--x:14;--y:92;--w:176;--h:64"><b>编程 Agent</b><span>Codex · Claude Code</span></div>
<div class="fig-card center" style="--x:14;--y:168;--w:176;--h:64"><b>更多 Agent</b><span>DSH · Hermes · Pi</span></div>
<div class="fig-card center" style="--x:14;--y:244;--w:176;--h:64"><b>接入接口</b><span>CLI · HTTP · MCP</span></div>
<div class="fig-panel outline accent" style="--x:236;--y:40;--w:488;--h:282"><header><b>PowerContext Runtime</b><span>Scope 隔离 · 可追溯</span></header></div>
<div class="fig-box" style="--x:252;--y:96;--w:208;--h:86"><b>1. 捕捉证据源</b><span>对话、代码、文档、工具</span></div>
<div class="fig-box" style="--x:500;--y:96;--w:208;--h:86"><b>2. 提炼制品</b><span>记忆、画像、经验与技能</span></div>
<div class="fig-box" style="--x:252;--y:218;--w:208;--h:88"><b>3. 检索与排序</b><span>混合召回、重排与保鲜</span></div>
<div class="fig-box accent" style="--x:500;--y:218;--w:208;--h:88"><b>4. 上下文包组装</b><span>Scope 分区、有界、带溯源</span></div>
<div class="fig-box solid" style="--x:756;--y:132;--w:204;--h:96"><b>下一位 Agent</b><span>通过 Handoff 无缝接续</span></div>
<div class="fig-panel" style="--x:0;--y:366;--w:580;--h:156"><header><b>存储与混合检索底座</b></header></div>
<div class="fig-card center" style="--x:16;--y:416;--w:172;--h:42"><b>SQLite</b></div>
<div class="fig-card center" style="--x:204;--y:416;--w:172;--h:42"><b>OceanBase</b></div>
<div class="fig-card center" style="--x:392;--y:416;--w:172;--h:42"><b>seekDB</b></div>
<div class="fig-card center" style="--x:16;--y:468;--w:548;--h:40"><span>全文检索（FTS5 / BM25）+ 向量检索（HNSW）→ 混合召回与重排</span></div>
<div class="fig-panel" style="--x:604;--y:366;--w:356;--h:156"><header><b>上下文治理与可解释性</b></header></div>
<div class="fig-rows" style="--x:618;--y:416;--w:328;--h:92;--cols:5.4em 1fr"><div><span>版本溯源</span><span>类 Git 版本与证据下钻</span></div><div><span>精确引用</span><span>定位原始证据出处</span></div><div><span>审核观测</span><span>审核、停用与链路观测</span></div></div>
<span class="fig-label muted small" style="--x:366;--y:336">存储与混合召回</span>
<span class="fig-label muted small center" style="--x:540;--y:0">任务结果与反馈回路（异步）</span>
<span class="fig-label muted small" style="--x:666;--y:336">引用与链路观测</span>
</div>
<figcaption>图 1：PowerContext Runtime 采集多 Agent 证据源，基于混合检索底座提炼版本化制品，为下一位 Agent 按需组装有界且带引用的上下文包，并通过异步回路（虚线）回传任务结果与观测记录。</figcaption>
</figure>

### 拆解一：打破多 Agent 孤岛，换个工具说句“继续”就行

如果你同时在用多个 Coding Agent，下面这个痛点一定不陌生：

上午在 Claude Code 里梳理了一半方案，下午想切到 DeepSeek Harness 或 Codex 里接着改代码——结果两边上下文完全不通。你只能自己手写一大段交接提示词，或者让新工具硬着头皮去翻历史 Session。

PowerContext 做了一件很彻底的事：**给所有 Agent 建一个共享的上下文底座。**

不同 Agent 通过 Hooks 等方式统一接入后，不仅底层记忆共享，每次任务还会沉淀显式的 **Handoff（任务交接报告）**。你在 Claude Code 里干到一半，切到 Codex 直接打一句“继续”，它立刻知道前面做过什么、卡在哪里，直接无缝接棒。

### 拆解二：三层核心模型 + Git 式版本溯源

为了让这套底座既能适应千行百业，又能达到企业级可信标准，PowerContext 抽象出三层清晰模型：

**① Sources（证据源）—— 插件化采集**

对话、文档、代码、人员协作与外部信息统统作为 Source 接入。采用插件化设计，哪怕你做的是具身智能或垂直行业应用，只需加一个 Source 插件就能无缝接入专属数据。

**② Artifacts（制品）—— 模块化提炼 + Git 式溯源**

后台推进游标（Cursor），持续将原始 Sources 蒸馏成多类制品：

- **原子记忆**：从碎片对话中提炼事实；
- **主题记忆**：追踪同一件事、同一场讨论的持续演进；
- **知识库（RAG）与关系图谱**；
- **用户画像**：记住你的偏好和习惯（越用越懂你，同样适用于个性化助手与搜广推场景）；
- **Handoff 交接报告**。

这里有一个让企业客户尤为看重的设计——**类 Git 的版本化与可追溯能力**。

市面上很多记忆工具是“黑盒”，写进去就不知道哪来的了。而在 PowerContext 里，所有制品都有明确版本，能一路回溯、下钻到最初生成的原始证据与背景。**可追溯，才是 Agent 进企业的信任底线。**

**③ Context Assembly（按需组装）—— 权重 + 保鲜 + 溯源**

每次跟模型交互前，系统会像人干活一样，根据当前是写代码、做产品设计还是排查故障，按需从原子记忆、主题记忆、用户画像、知识库中抽取片段，拼装成一份精准的**上下文包**。

同时自动做好两件事：分配业务权重，以及管理**信息新鲜度**——昨天的话、前天的结论、去年的约束，保鲜和遗忘策略截然不同，既保证最新，又保留来龙去脉。

### 拆解三：为什么必须把 Gateway（网关）融进 Context Runtime？

谈上下文时，很多人会忽略**模型网关**。其实网关已经走过了三代：

- **第一代网关**：模型聚合平台，统一入口选模型；
- **第二代网关**：智能路由，简单活派便宜模型，难活派强模型；
- **第三代网关**：**与上下文强绑定**——因为 Agent 和模型之间本就靠上下文运转，网关必须看懂上下文，更要看懂模型的缓存机制。

在生产环境算成本账，有两件事非常反直觉：

**第一，用便宜模型未必省钱。**

好模型配合精准上下文 3 步就能漂亮搞定的任务，换成便宜模型吭哧吭哧跑 30 步都解不出来，最后算总账反而贵了一大截。**喂得准、少走弯路，才是最大的省钱。**

**第二，一个不起眼的习惯，就能把你的前缀缓存全部打穿。**

大模型的前缀缓存（KV Cache / Prompt Cache）命中与不命中，成本可以差出**十倍甚至百倍**。但缓存匹配极其严格——不少开发者为了溯源方便，习惯在每次发给模型的上下文头部加一个时间戳。结果就因为这一个时间戳，整段前缀缓存全部失效，每一次调用都被迫走最贵的从头计算。

PowerContext 将 Gateway 与 Context Runtime 深度融合后，坚持**前缀稳定、尾部追加**策略：

- 命中缓存时，绝不破坏已有前缀；
- 一旦网关感知到缓存失效，立即与 Context Runtime 协同处理路由与上下文重排。

最终把一件事做到极致：**更准、更快、更省。**

## 04｜自己吃自己的狗粮：PC-Mate 与云边端数据底座

架构讲得再好，不如先拿自己开刀。

PowerContext 开源社区迭代非常快——基本**一周一个版本**，单周少则五六十个、多则数百个 PR，加上社区群里源源不断的提问和需求讨论，维护压力极大。

于是团队直接基于 PowerContext 打造了常驻维护者 Agent —— **PC-Mate**，拿来管自己的社区和代码库：

- 把群聊讨论、知识库与历史排查经验持续沉淀进 PowerContext；
- 自动响应日常问答、沉淀社区知识；
- 串联起**创建 Issue、拆解需求、提交 PR、参与 Review** 的完整闭环。

而在最底层的存储与检索上，PowerContext 充分发挥了 **OceanBase 团队的数据库基因**——毕竟上下文层离数据最近：

- **服务端 / 大规模场景（OceanBase）**：依托 OceanBase 的向量、全文与混合检索能力，支撑海量上下文的高精度融合召回；
- **端侧 / 嵌入式场景（seekDB）**：面对具身智能、自动驾驶、机器人等边缘设备，机器里放不下也不需要重型数据库，却又必须对轨迹和经验做本地关键词、全文与向量混合检索。嵌入式 **seekDB** 正好把上下文底座轻量化地带到了端侧与物理世界。

## 05｜用实测数据说话：算上后台记忆开销，到底省不省钱？

技术人最关心的还是实测效果。汤庆现场晒出了一组核心评测数据：

**1. 长期记忆评测（LoCoMo）**

- 问答准确率突破 **90%+**（项目实测达 90.78%）；
- 检索延迟最新已优化至 **700 多毫秒**。

**2. 真实代码仓库评测（SWE-bench Pro）**

- 在 Codex（基于 GPT-5.6）的对照测试中，开启 PowerContext 后，在 Codex 本身已经很高的基线上，任务解决率依然从 **82% 提升至 85% 以上**。

**3. 灵魂拷问：后台提取记忆和画像本身也要烧 Token，算总账真的省了吗？**

在 SWE-bench Pro 的实测账本上，答案非常明确：

- **仅看解题阶段**：Token 消耗直降 **40% 以上**；
- **计入全部后台记忆生成开销（约 204 万 Token）**：整体总 Token 消耗依然**净减少 32% 以上**；
- **在复杂、超长程排障任务中**：因为上下文能帮 Agent 迅速锁定根因与错误点，原本要盲目摸索 100 步的任务，可能 35 步左右就能精准收尾——单任务 Token 节省**最高可达 70% 左右**，再叠加 Gateway 的前缀缓存复用，综合成本优势更加可观。

## 06｜以“双螺旋”为纽带，欢迎一起共建

分享的尾声，汤庆展示了 PowerContext 的社区全景图。

作为一款采用 **Apache 2.0** 协议完全开源的项目，PowerContext 在过去一年多里，已经汇聚了 **220 位社区共建者**——其中 **123 位**直接提交了 PR，更多开发者通过 Issue、场景反馈和深度讨论，一起打磨出了今天的 Context Runtime。

而由所有社区贡献者头像拼成的 PowerContext Logo，恰如一条**双螺旋结构**——

> **它象征着跨会话、跨工具、跨时间的上下文交接纽带，把人的思考、Agent 的行动与沉淀的知识紧紧缠绕在一起，让每一次协作都不再从零开始。**

## 立即体验与参与开源共建

如果你正在开发 Coding Agent、长程个人助理或企业级 Agent 应用，欢迎了解和试用 PowerContext：

- **GitHub 仓库**：[oceanbase/powercontext](https://github.com/oceanbase/powercontext)
- **官方文档**：[PowerContext 中文文档](https://powercontext.oceanbase.io/zh/docs/)
