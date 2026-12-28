---
slug: minimax-m4-agent-token-efficiency
title: "读 MiniMax M4：Agent 的 Token，到底花在了哪里？"
description: "从 M4 单轮变长、整项任务输出变少的实验说起，分析推理效率与运行时上下文的关系，以及 PowerContext 现有数据能支持什么结论。"
cover: assets/blog/minimax-m4-agent-token-efficiency/cover.png
cover_alt: "纸带绕过散落的笔记，另一条蓝色纸带经过资料柜直达工作台，表现及时提供上下文与减少重复探索。"
date: 2026-12-06
authors:
  - jingshun
categories:
  - 工程实践
draft: false
pin: false
---

从一张“单轮变长、任务变短”的实验图说起，聊聊 M4 怎样训练 Agent 少走弯路，以及 PowerContext 能在运行时做些什么。

2.74 万亿参数，100 万 Token 上下文。

MiniMax M4 的这两个数字，确实很容易让人停下来。但读这份 78 页的技术报告时，我更想展开聊的，是第 38 页的一张图。

那张图里，模型每轮生成的内容变多了，完成整项任务产生的响应 Token 却变少了，通过率还更高。

这个结果很值得琢磨。我们平时让 Agent 省一点，最顺手的要求往往是“简洁回答”“少解释”“直接改代码”。可如果它每次都只想明白一小截，剩下的靠不断调用工具、修改、再修改来补，这笔账未必划算。

想象一个很普通的编码过程：先搜目录，打开文件，读到一半发现入口不对；换关键词，改几行代码，测试报错，又回去读刚才略过的实现。每条回复都挺短，人却已经等了很久。

M4 在训练中认真处理了这件事。顺着它的做法往下看，也就能理解 PowerContext 为什么要关心代码检索、工作指导和项目上下文。模型怎么做事，以及它手里拿到了什么信息，会共同影响这段过程。

先从报告本身说起。

## M4 在算力约束下，怎样继续提高能力

这份报告的标题是 *MiniMax-M4: Scaling Model Intelligence Under Compute Constraints*，讨论的是如何在算力约束下继续提升模型智能。我觉得这个标题很实在，后面的很多设计，都能沿着“手里的计算资源怎样花得更值”来理解。

M4 是原生多模态 MoE 模型，总参数量 2.74 万亿，每个 Token 激活约 660 亿参数，上下文窗口为 100 万 Token。模型规模很大，报告因此用了大量篇幅讨论怎样提高硬件利用率、控制长上下文的存储开销，以及让后训练投入继续带来能力提升。[报告摘要与第 1 节](https://github.com/MiniMax-AI/MiniMax-M4/blob/main/docs/MiniMax_M4_Technical_Report.pdf)

为了读懂后面的实验，可以先抓住其中两条路线。

一条处理计算和存储。上下文长了，推理时需要保留的中间状态也会占据更多空间。MSA2 用索引分支选择部分上下文块，再由主分支计算注意力；MFlashKV 则配合这种选择，把完整历史 KV 放到 SSD 等存储上，在高速显存 HBM 中保留索引、常用状态和缓存，并提前读取即将需要的数据。

可以把这里的思路理解为：先判断马上会用到哪些数据，再尽量提前准备好，减少昂贵存储空间的压力。当然，系统实际搬运的是推理中的数值状态，并不是在硬盘里搜索一段文字。

另一条处理训练。M4 先并行训练 28 个领域专长模型，再通过多教师在线策略蒸馏，将这些能力汇入一个统一模型。大致可以理解为，先让不同模型在各自的任务上练出本领，再把这些本领集中起来。下面这张原图把两条路线放在了一起。

[![M4 报告 Figure 2：底层模型、系统与硬件协同设计支撑 28 个领域 RL 专家训练，再通过 MOPD 汇入统一模型；右侧展示 RL 计算投入与综合指标的关系。](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-02.png)](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-02.png)

图 1：截取自 MiniMax M4 技术报告第 4 页 Figure 2。右侧虚线与阴影表示对尚未探索区间的延伸预期，不应当作已完成实验的结果。图片版权归原作者所有。

读图时，可以先看底部的系统与硬件基础，再沿左侧的领域训练走向中间的统一模型。右侧讨论的是继续扩大 RL 计算投入的潜力。整张图关心的，是不同环节如何配合，让计算投入产生更多回报。

改造注意力算子、安排大规模训练，离大多数应用开发者还是比较远。可到了第 6.2.3 节，问题突然变得熟悉了：模型已经开始干活，接下来怎么让它少绕几圈？

## 一张值得停下来看的图：单轮变长，整个任务反而变短

M4 在多个推理强度档位上训练模型，从 low 到 max，让用户能选择不同的能力与开销组合。这里先要解决一个问题：怎样给“高效”设定奖励？

最直接的办法是惩罚过长的推理。模型用的 Token 越多，就扣掉一部分奖励。听起来合理，但研究者观察到，模型可能用更多工具调用和修改轮次，补偿前面缩短的思考。

也就是说，它每次少想了一点，却把工作拆成了更多来回。我们想省下来的开销，可能在后面又花了出去。

M4 因而同时考虑推理长度和交互轮数。下面是报告的原始对照图。灰色虚线表示只施加推理长度惩罚，红色实线表示同时施加长度与轮数惩罚。两组训练从相同检查点开始。[报告 §6.2.3，第 36 至 38 页](https://github.com/MiniMax-AI/MiniMax-M4/blob/main/docs/MiniMax_M4_Technical_Report.pdf)

[![M4 报告 Figure 16 的六个子图：联合惩罚提高训练奖励、减少交互轮数与总输出长度，同时增加单轮输出长度；在 mini-SWE-agent 和 OpenCode 上得到更好的通过率与输出长度组合。](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-16.png)](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-16.png)

图 2：截取自报告第 38 页 Figure 16，保留原图的图例、坐标轴与六个子图。红色实线为推理长度与轮数联合惩罚，灰色虚线为仅推理长度惩罚。图片版权归原作者所有。

这张图有六个子图，不用一次看完。先看上排中间的 **(b)**：加上轮数惩罚以后，红线明显往下走，交互轮数减少了。

再看左下角 **(d)**，方向正好反过来。红线往上走，模型平均每轮产生的响应 Token 变多了。

我觉得这就是整张图最值得停一下的地方。研究者并没有把模型训练成一个每次都尽量少输出的 Agent。模型开始在一次交互里完成更多工作，减少后续往返。右上角 **(c)** 则告诉我们，这样做以后，整段轨迹最终仍用了更少的响应 Token。报告给出的结果是，总响应 Token 约减少 20%。

还要看最后两张图 **(e)** 和 **(f)**。横轴是每条轨迹的输出 Token，越靠左开销越少；纵轴是 Pass@1，越靠上通过率越高。在 DeepSWE v1.1 上，无论使用 mini-SWE-agent 还是 OpenCode，联合惩罚都得到了更好的通过率与输出长度组合。报告将其概括为：各推理档位在约少 20% 输出 Token 的情况下，取得更高通过率。

这里的 20% 有明确口径：它描述这组实验的响应或输出 Token。它不等于输入加输出的总 Token 降幅，更不等于服务账单降低 20%。

读到这里，再回头看“简洁回答”这条要求，就会发现它管得太窄了。一次完整的定位和修改，可能需要比一次试探更多的推理；如果它因此省去了几轮返工，总开销仍然可能下降。

多想一会儿有没有价值，要看后面的活是不是因此更顺利。Figure 16 给出了一个具体的正面例子。

<figure class="fig" id="fig-work-paths">
<div class="fig-canvas" style="--fw:960;--fh:370" role="img" aria-label="两种示意流程：反复试改，与先定位再完整修改；均非实测轨迹。">
<svg viewBox="0 0 960 370">
<path class="fig-wire" d="M140 77 L158 77" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M304 77 L322 77" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M468 77 L486 77" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M632 77 L650 77" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M796 77 L814 77" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M216 253 L242 253" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M464 253 L490 253" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M712 253 L738 253" marker-end="url(#fig-arrow-accent)"/>
</svg>
<span class="fig-label strong" style="--x:0;--y:0">零散试探</span>
<div class="fig-box" style="--x:0;--y:40;--w:140;--h:74"><b>搜入口</b></div>
<div class="fig-box" style="--x:164;--y:40;--w:140;--h:74"><b>先试改</b></div>
<div class="fig-box" style="--x:328;--y:40;--w:140;--h:74"><b>遇到错误</b></div>
<div class="fig-box" style="--x:492;--y:40;--w:140;--h:74"><b>补读代码</b></div>
<div class="fig-box" style="--x:656;--y:40;--w:140;--h:74"><b>再次修改</b></div>
<div class="fig-box" style="--x:820;--y:40;--w:140;--h:74"><b>验证结果</b></div>
<span class="fig-label accent strong" style="--x:0;--y:170">先定位，再完整处理</span>
<div class="fig-box accent" style="--x:0;--y:210;--w:216;--h:86"><b>确认约束</b></div>
<div class="fig-box accent" style="--x:248;--y:210;--w:216;--h:86"><b>定向定位</b></div>
<div class="fig-box accent" style="--x:496;--y:210;--w:216;--h:86"><b>完成修改</b></div>
<div class="fig-box accent" style="--x:744;--y:210;--w:216;--h:86"><b>针对性验证</b></div>
<span class="fig-label muted" style="--x:0;--y:340">两条流程都保留必要检查。</span>
</div>
<figcaption>图 3：减少重复探索，同时保留必要验证。步骤为概念示意，不是实测轨迹，也不表示确定的轮数或速度差异。</figcaption>
</figure>

## 少做几轮，不能靠省掉必要的验证

轮数一旦成为优化目标，另一个问题就出现了：模型会不会为了少做几步，过早宣布完成？

M4 在奖励设计中保留了一条约束。效率惩罚的上限必须小于成功样本与失败样本之间的奖励差距。在报告讨论的二元成功奖励设置下，这让一个成功完成的轨迹，不会仅仅因为更长，就被一个短而失败的轨迹超过。

这条约束很合我的理解。十秒钟交出一个错误补丁，再让用户花半小时检查，实在很难叫高效。减少没有必要的重试，与跳过该做的测试，结果完全不同。

报告还处理了长轨迹的另一个难点：如果绝对惩罚很快达到上限，那些特别长的轨迹会一起被扣到顶，训练就难以区分“长”与“更长”。M4 改用同一任务、同一推理档位分组中的较低分位数作为参照，对超出的长度和轮数施加惩罚，让长尾轨迹仍然得到有差别的信号。

照着这个思路看自己的 Agent，也不必立刻规定“最多调用几次工具”。复杂任务本来就需要更多探索。可以先检查具体动作：刚才那次搜索有没有缩小范围，重新打开文件有没有获得新信息，这次测试是否覆盖了刚修改的行为。某一步如果没有推进工作，下一轮就值得换个做法。

必要的验证应当保留。重复劳动省下来了，质量检查也认真做了，这样的效率提升才有意义。

换个角度，报告第 56 页的 Figure 28 也很有意思。它比较的是同一模型的不同推理强度，而不是 Figure 16 的两种训练策略。三张图里，从 low 调到 max，分数与输出用量都提高了，但额外能力所付出的代价，因任务而异。

[![M4 Figure 28：Code++、OSWorld 和 Frontier Finance 上，不同推理强度的得分与每条轨迹输出 Token 的关系。](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-28.png)](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-28.png)

图 4：报告第 56 页 Figure 28。不同任务从 low 到 max，输出用量分别约为原来的 1.5、1.9 和 5.7 倍；纵轴是各自评测分数，三项任务不能直接横向比较分数高低。图片版权归原作者所有。

最右边的金融任务，输出用量增加的倍数明显大于另外两项。看到这里，就很难再相信“统一设成最高档，总是最划算”这样的说法。愿意为额外的通过率花多少成本，需要结合任务来决定。省 Token 的目的，也不该是把所有任务都压到最低推理档位。

## Agent 的成本，要按整项任务来算

为什么多几轮往返会有这么大影响？因为新增的一轮，往往不只带来一段新的回答。

在常见的多轮调用方式下，后续请求会携带仍然保留的历史消息和工具结果。一次过宽的搜索，可能先产生很多输出，再被后续模型调用反复读取。上下文越积越多，模型还可能需要压缩历史，或重新寻找被压缩掉的信息。

并非所有宿主都以相同方式管理历史，也不是每次工具执行都对应一次独立模型调用。缓存、裁剪、并行工具调用和服务端状态都会改变具体开销。因此，我们需要一张完整的账，而不是仅仅统计最终答案的长度。

<figure class="fig" id="fig-task-cost">
<div class="fig-canvas" style="--fw:960;--fh:250" role="img" aria-label="任务核算包含模型请求、工具运行、上下文与辅助工作，并在任务质量可比时比较。">
<div class="fig-box" style="--x:0;--y:0;--w:304;--h:126"><b>模型请求</b><span>缓存／非缓存输入</span><span>所有轮次的输出</span></div>
<div class="fig-box" style="--x:328;--y:0;--w:304;--h:126"><b>工具与运行环境</b><span>搜索、构建、测试、沙箱</span><span>费用与等待时间</span></div>
<div class="fig-box" style="--x:656;--y:0;--w:304;--h:126"><b>上下文与辅助工作</b><span>检索与压缩</span><span>记忆生成</span></div>
<div class="fig-box solid" style="--x:0;--y:186;--w:960;--h:64"><b>在任务完成质量可比的前提下，比较总开销</b></div>
</div>
<figcaption>图 5：任务成本统计范围示意，非 M4 实测数据。Token 数、费用和端到端耗时分别统计，不能互相替代。</figcaption>
</figure>

对单次模型调用，费用可以按“未缓存输入量 × 输入价格 + 缓存输入量 × 缓存价格 + 输出量 × 输出价格”核算，再加总全部调用。工具运行和辅助服务的费用另计。端到端耗时还受到并发和等待影响，也应单独记录。

所以，减少大量缓存输入 Token，未必能按相同比例减少费用；多做一次定位准确的检索，也可能用少量前置成本换来更短的后续过程。哪一种安排划算，要看最终记录。

百万 Token 上下文并没有让这些问题消失。它扩大了模型能处理的信息范围，MSA2 与 MFlashKV 则改善了处理这些信息的计算和存储效率。至于把哪些项目资料交给模型、何时提供、其中哪些结论已经过期，仍然需要应用作出安排。

这里可以再看两张原图，把“模型怎样使用上下文”拆开。

[![M4 Figure 3：左侧堆叠 MSA2 与 MoE 层，右下方索引分支选择 Top-k 上下文块，紫色连线表示提前两层索引。](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-03.png)](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-03.png)

图 6：报告第 5 页 Figure 3。阅读重点是右下角紫色索引分支，以及左侧跨层的 lookahead 连线。其余部分保留原图，便于对照整体架构。图片版权归原作者所有。

先看右下角紫色的 Indexer：它帮助主分支选择需要计算注意力的上下文块。再看左侧的紫色跨层连线，索引工作提前发生，为后面的数据准备留出时间。这个安排与下面的存储时序图是一件事的两个侧面。

[![M4 Figure 11：主计算流、索引流、I/O 流和异步 SSD 读取按时间重叠；索引器提前选择后续层需要的 KV 块。](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-11.png)](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-11.png)

图 7：报告第 21 页 Figure 11。横轴是执行时间，虚线表示异步传输；图中没有给出可以用来计算实际耗时的统一时间刻度。图片版权归原作者所有。

沿着图里的时间轴往右读：主计算还在处理前面的层，索引器已经选出后面要用的块，SSD 读取随后开始。只要数据能在目标注意力计算前到达，这段搬运就能与前面的计算重叠。如果数据来晚了，计算仍然需要等待。报告 §3.3.2 明确保留了这个条件。

这两张图解释的是怎样降低处理长上下文的系统负担。它们并没有决定某个项目的旧结论是否还有效，那是另一层需要处理的问题。

KV 缓存保存的是推理状态。项目记忆管理的是决策、约束和工作证据。理解这两个层次，才能看清 PowerContext 可以从哪里接上来。

## 讲到这里，PowerContext 能接上哪一段

M4 的训练不只面对一种固定的 Agent 外壳。报告提到，它使用了多种 Harness 的轨迹，这些框架的工具定义、提示词、控制循环和上下文压缩策略各不相同。第 6.2.4 节还讨论了对无效工具调用、重复动作和不必要的大范围文件搜索施加行为惩罚。[报告 §5.1 与 §6.2.4](https://github.com/MiniMax-AI/MiniMax-M4/blob/main/docs/MiniMax_M4_Technical_Report.pdf)

这意味着研究对象已经延伸到模型如何使用工具、如何处理历史、如何完成长任务。应用开发者每天面对的，恰好也是这些工作。

但模型再会做事，也得知道眼前这个项目的情况。一个仓库为什么保留某段兼容逻辑，哪个方案已经验证不可行，上一个会话把问题定位到了哪里，这些具体信息仍要通过它能访问的上下文提供。否则，它可能又得探索一遍。

到这里，再引入 PowerContext 就比较自然了。

PowerContext 是面向 Agent 和 Harness 的上下文服务。它通过代码检索、工作指导、项目记忆等能力，帮助应用为当前任务提供相关信息；Memory、Topic Memory 和 Handoff 分别处理持久知识、持续演进的主题与任务交接。实际使用哪些能力，取决于集成方式和配置。[PowerContext 项目介绍](https://github.com/oceanbase/powercontext/blob/master/README_CN.md)

把两者放在一起，可以得到下面这个类比。

<figure class="fig" id="fig-training-runtime">
<div class="fig-canvas" style="--fw:960;--fh:372" role="img" aria-label="M4 训练更新模型行为，PowerContext 组织运行时信息；联合效果尚未测量。">
<div class="fig-panel" style="--x:0;--y:0;--w:466;--h:280"><header><b>MiniMax M4</b><span>训练侧</span></header></div>
<div class="fig-panel accent" style="--x:494;--y:0;--w:466;--h:280"><header><b>PowerContext</b><span>运行侧</span></header></div>
<div class="fig-rows" style="--x:16;--y:62;--w:434;--h:196;--cols:6em 1fr"><div><span>输入</span><span>任务、轨迹与验证信号</span></div><div><span>机制</span><span>推理长度与交互轮数惩罚</span></div><div><span>改变</span><span>模型参数与行为策略</span></div></div>
<div class="fig-rows accent" style="--x:510;--y:62;--w:434;--h:196;--cols:6em 1fr"><div><span>输入</span><span>代码、项目约束与证据</span></div><div><span>机制</span><span>检索、工作指导与上下文组织</span></div><div><span>改变</span><span>Agent 本次获得的信息</span></div></div>
<div class="fig-box solid" style="--x:0;--y:310;--w:960;--h:62"><b>成功完成任务、必要验证、总开销</b></div>
</div>
<figcaption>图 8：训练侧与运行侧的机制类比。PowerContext 不执行 M4 的训练，两者的收益不能直接相加。</figcaption>
</figure>

光看这张图还是有点抽象。我们假设一个具体任务，不把它当成实测案例。

用户要求修复上传接口的重试问题。Agent 读到一个异常处理分支，准备增加重试。可是项目此前已经确认：请求发出后发生超时，服务端可能已经执行；直接重发会产生重复操作。

如果这个约束没有被提供，Agent 需要自己发现风险，也可能先改出一个需要返工的补丁。若相关约束、来源和适用条件在定位代码时就可用，它便有机会更早排除错误路线，把注意力放到状态查询、幂等设计或明确返回不确定结果上。

我更关心的，是信息出现的这个时机。错误补丁写出来以后再纠正，已经多花了一轮。相关约束如果能在修改之前出现，就有机会避免这轮返工。

当然，历史记录也会过期。上下文服务提供的是一条值得检查的线索，Agent 仍然要核对当前实现和任务要求，不能把以前的结论直接当成今天的事实。

<figure class="fig" id="fig-context-timing">
<div class="fig-canvas" style="--fw:960;--fh:410" role="img" aria-label="假设的重试修复：修改后发现约束造成返工；修改前召回证据，并核对当前实现。">
<svg viewBox="0 0 960 410">
<path class="fig-wire" d="M176 90 L190 90" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M372 90 L386 90" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M568 90 L582 90" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M764 90 L778 90" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M216 290 L242 290" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M464 290 L490 290" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M712 290 L738 290" marker-end="url(#fig-arrow-accent)"/>
</svg>
<span class="fig-label strong" style="--x:0;--y:0">修改之后才发现约束</span>
<div class="fig-box" style="--x:0;--y:40;--w:176;--h:100"><b>收到任务</b><span>修复重试</span></div>
<div class="fig-box" style="--x:196;--y:40;--w:176;--h:100"><b>直接重发</b><span>假定失败</span></div>
<div class="fig-box" style="--x:392;--y:40;--w:176;--h:100"><b>发现风险</b><span>可能重复执行</span></div>
<div class="fig-box" style="--x:588;--y:40;--w:176;--h:100"><b>返回修改</b><span>重做方案</span></div>
<div class="fig-box" style="--x:784;--y:40;--w:176;--h:100"><b>验证结果</b><span>检查边界</span></div>
<span class="fig-label accent strong" style="--x:0;--y:194">修改之前拿到相关证据</span>
<div class="fig-box accent" style="--x:0;--y:234;--w:216;--h:112"><b>收到任务</b><span>修复重试</span></div>
<div class="fig-box accent" style="--x:248;--y:234;--w:216;--h:112"><b>召回约束</b><span>超时不等于未执行</span></div>
<div class="fig-box accent" style="--x:496;--y:234;--w:216;--h:112"><b>核对当前实现</b><span>检查证据与状态</span></div>
<div class="fig-box accent" style="--x:744;--y:234;--w:216;--h:112"><b>设计并验证</b><span>选择合适处理</span></div>
<span class="fig-label muted" style="--x:0;--y:382">历史结论可能过期，需要核对适用条件。</span>
</div>
<figcaption>图 9：相关历史提供线索，Agent 仍须核对当前代码、证据与任务要求。步骤为概念示意，不是实测轨迹，也不表示速度差异。</figcaption>
</figure>

工作指导也有类似作用。定向搜索、限定读取范围、合并独立操作、选择相关测试，这些要求不增加模型的参数能力，却可能改变它完成任务的路线。它们与 M4 对重复动作和过宽搜索的关注相呼应。至于能省多少，需要在指定模型、任务和宿主上测量。

## PowerContext 的现有数据，支持什么结论

PowerContext 公开了一组 SWE-bench Pro 对照记录。实验使用 Codex CLI 0.162.1、GPT-5.6 Sol medium 和固定开发构建，比较关闭相关能力的 Gateway OFF，与同时启用 Memory、CodeGraph 代码检索和 Steering 工作指导的 MCS 配置。[评测配置与统计口径](https://github.com/oceanbase/powercontext/blob/master/docs/benchmarks/token-savings/README_CN.md)

在各组已完成任务的 24 题冻结交集中，两组解出了相同的 16 题。以下数字来自原始／冻结选中记录，没有混入后续条件复跑选出的成功结果。

| 统计项 | Gateway OFF | MCS |
| --- | ---: | ---: |
| 解题主模型 Token | 26,410,221 | 15,766,986 |
| 单独计入的记忆生成 Token | 不适用 | 2,041,992 |
| 上述用量合计 | 26,410,221 | 17,808,978 |
| 通过任务 | 16 / 24 | 相同的 16 / 24 |

<figure class="fig" id="fig-token-results">
<div class="fig-canvas" style="--fw:960;--fh:280" role="img" aria-label="Gateway OFF 使用 2641 万 Token；MCS 解题 1577 万加记忆生成 204 万，合计 1781 万。">
<span class="fig-label strong" style="--x:0;--y:0">Gateway OFF · 26.41M</span>
<div class="fig-box fill" style="--x:0;--y:32;--w:960;--h:48"><b>解题</b></div>
<span class="fig-label strong" style="--x:0;--y:112">MCS + 记忆生成 · 17.81M</span>
<div class="fig-box accent" style="--x:0;--y:144;--w:573.1;--h:48"><b>15.77M</b></div>
<div class="fig-box fill" style="--x:573.1;--y:144;--w:74.2;--h:48"><b>2.04M</b></div>
<span class="fig-label small" style="--x:0;--y:216">蓝色：解题 · 灰色小段：记忆生成 · 合计减少 32.57%</span>
<span class="fig-label muted small" style="--x:0;--y:252">24 题完成交集，解出相同的 16 题；尚未包含全部辅助请求。</span>
</div>
<figcaption>图 10：根据 PowerContext 公开记录绘制，条长从零开始，使用同一比例。M 表示百万 Token；用量下降不表示费用同比例下降。</figcaption>
</figure>

只统计解题主模型，降幅是 40.30%。加上记忆生成的 2,041,992 Token，降幅变为 32.57%。把记忆生成加回去，是因为这项工作也使用了模型；它不能被当成免费的后台过程。

不过，写到这个数字，我想多停一下。每次运行都从全新的数据库开始，解题期间没有观察到非空记忆注入。因此，不能拿它证明“历史记忆帮助模型解出了题”，也不能把 32.57% 归因于长期记忆复用。它记录了指定配置下的用量差异，还没有单独确认每个机制的因果贡献。

此外，MCS 使用的 Steering 会影响验证路线：测试无法运行时，指导允许采用 compile/import 检查，而 OFF 没有这段指导。因而，相同通过题数也不代表两组执行了完全相同的验证。

数据中减少最多的是缓存输入 Token；未缓存输入反而有所增加。由此也不能推导出“轮数一定减少了多少”。该批记录没有完整的逐次模型响应，评测说明明确不据此报告推理轮次降幅。

项目还给出了 15.42% 的估算模型成本降幅。这个数字使用固定费率，并把有缓存字段的记忆生成调用所观察到的命中率，外推给缺少相应字段的调用。若不采用该假设，成本估算区间会跨过对照组，无法确认一定更便宜；Embedding 等辅助费用也不在该估算中。因而它不应被写成实际账单节省。

此外，这 24 题是已完成任务的交集，不是随机抽样或完整基准集；对照来自较早批次，测试也采用了特定开发构建。相同的通过题数提供了有用的比较条件，却不足以证明普遍的质量等价或统计显著性。

这些限制不妨碍我们继续研究这条路线，只是不能把结果说满。现有记录提示，围绕检索与工作方式组织运行时上下文，值得继续测量。它与 M4 的实验使用了不同模型、任务和 Token 口径，两个百分比也没有直接比高低的意义。

## 接下来，应该验证哪一件事

M4 已经在训练中鼓励更完整的单轮工作。如果模型本身减少了重复探索，外部上下文服务还能留下多大的改进空间？这是比“两个产品结合一定更强”更值得做的实验。

可以固定模型版本、推理档位、宿主、题目与预算，对比原生配置、只增加工作指导、只增加检索或记忆，以及完整组合。重复运行时记录任务成功率、端到端耗时、各类 Token 与费用，同时检查重复搜索、重复读取和无效修改是否真的减少。所有组都应遵守同样的验证要求，不能让某一组通过少跑必要测试来取得成本优势。

若要验证长期记忆，任务还需要跨越会话或前后相关的工作阶段。先用前序任务形成有来源的知识，再在后续任务上比较其作用，并加入过期或不相关记忆的情况。前序知识的生成和维护成本也应计入。这样才能知道，记忆究竟帮助了后续工作，还是只是多生成了一批记录。

再回到第 38 页那张图。我最喜欢的，还是那两条方向相反的曲线：交互轮数下降，每轮输出却增加了。它提醒我们，不能只盯着眼前这一轮用了多少 Token，还得看后面有没有因此少做几次无用功。

我也希望 PowerContext 沿着这个方向继续做：让相关信息在需要时可用，让已经验证的工作，能够被后续任务检查和复用。最后拿出任务记录，看 Agent 少走了哪些弯路，哪些测试仍然认真做了，完成同样的事又花了多少成本。

如果下一次接手项目时，Agent 不用从头再排查一遍那个已经查清的问题，这样的进步，使用它的人会有很直接的感受。

## 资料与图源

1. [MiniMax M4 Technical Report](https://github.com/MiniMax-AI/MiniMax-M4/blob/main/docs/MiniMax_M4_Technical_Report.pdf)：本文重点解读摘要、§2.1、§3.3.2、§5.1、§6.2.3、§6.2.4 与 §6.5.2；原图来自第 4 页 Figure 2、第 5 页 Figure 3、第 21 页 Figure 11、第 38 页 Figure 16、第 56 页 Figure 28。截图保留原图内容，仅裁去页面其他区域。
2. [PowerContext 项目介绍](https://github.com/oceanbase/powercontext/blob/master/README_CN.md)。
3. [PowerContext Token 节省：证据与统计口径](https://github.com/oceanbase/powercontext/blob/master/docs/benchmarks/token-savings/README_CN.md)。
4. [Memory 与 Handoff](https://github.com/oceanbase/powercontext/blob/master/docs/zh/docs/workflows/memory-and-handoff.md)、[Topic Memory](https://github.com/oceanbase/powercontext/blob/master/docs/zh/docs/workflows/topic-memory.md)。

本文结合报告原文与 PowerContext 公开文档进行分析，未进行 M4 与 PowerContext 的联合实测。文中的上传重试场景为说明机制的假设案例。
