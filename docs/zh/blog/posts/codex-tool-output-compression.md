---
title: "Codex 额度少了，工作没少，怎么办？"
description: "把工具输出从一万 Token 压到两千，真能省下八千吗？我们翻了 Codex 的调用记录，发现模型会换着命令把删掉的代码读回来。于是，我们开始算整道题的账。"
slug: codex-tool-output-compression
date: 2026-12-04
authors:
  - frf12
categories:
  - 工程实践
cover: assets/blog/codex-tool-output-compression/cover.png
cover_alt: 剪刀从一页代码中剪下一行，蓝色箭头又把这行代码指回原来的缺口。
draft: false
pin: false
---

OpenAI 发现大家的 Codex 额度居然还用不完。

于是，他们决定修复这个 Bug。

这就有了大家最近收到的[用量调整邮件](https://community.openai.com/t/codex-used-less-of-your-allowance-than-intended/1420514)。大意是，之前 Codex 里部分 GPT-6.2 Astra 和 Sol 请求的用量算得偏低，现在修正了。也就是说，同样的用法，额度可能比以前更早见底。

[![OpenAI 发来的英文原始邮件截图，说明部分请求此前少计了用量，订阅价格不变。](../../../assets/blog/codex-tool-output-compression/usage-notice.png)](../../../assets/blog/codex-tool-output-compression/usage-notice.png)

图 1　我收到的用量调整邮件原始截图。邮件里没有给出具体降幅。

然后社区纷纷开始算账。

[![中文社区讨论原始截图，作者估算 Sol 可用额度减少约 17%，Astra 至少减少 48%。](../../../assets/blog/codex-tool-output-compression/community-estimate.png)](../../../assets/blog/codex-tool-output-compression/community-estimate.png)

图 2　社区流传的原始截图。图中的 17% 和 48% 是社区估算，具体怎么折算还有争议。

如果你天天让 Agent 干活，最直观的感受大概就是额度更不经用了。

可工作并没有少。代码还得写，Bug 还得修，昨天没看完的 PR 今天还在那里。用惯了好模型，实在很难再换回去。跟一个能听懂你在说什么的模型沟通，确实省心。

为了继续用自己喜欢的模型，我们能不能用更少的 Token 完成同样的工作？

做着做着，我们才发现，最容易想到的办法，效果可能没那么好。

## GitHub 上两个很火的答案

在 GitHub 上找过省 Token 工具的人，大概见过 [RTK](https://github.com/rtk-ai/rtk) 和 [Headroom](https://github.com/headroomlabs-ai/headroom)。11 月 27 日我们看时，两个项目分别有约 8.79 万和 8.09 万颗星。看来大家都开始心疼自己的额度了。

这两款工具都注意到一个问题。工具返回的东西太长了。

跑一次测试，终端刷出几百行，大部分都在说“通过”。看一次 Git 状态，里面有不少重复的路径和提示。搜一个符号，结果里夹着一堆暂时用不上的内容。这些东西原样塞给模型，看着就觉得浪费。

**RTK 从命令输出下手。** 它知道不同命令的结果大致长什么样，可以过滤噪声、合并重复项。比如，一长串成功的测试记录可以用一行汇总代替，失败的位置再单独保留。

**Headroom 处理的范围更广。** 在工具输出和上下文进入模型之前，它会按内容类型和当前查询筛选、压缩。原始内容还可以保留下来，需要时再取回。

假如一万 Token 的输出压到两千，省掉的八千清清楚楚，压缩率也很好看。

我们一开始也是这么想的。于是沿着这个方向，自己做了一版工具输出压缩，放进网关里跑。结果却让我们回头重新翻了一遍调用记录。

## 模型刚刚已经挑过一次了

现在的模型读代码时，往往比我们想象得更有数。

它先搜一个函数名，给搜索结果加个行数上限。找到文件之后，用 `sed` 读指定的几十行。发现问题可能在调用方，再顺着引用往上找。我们翻实验轨迹时，就见过不少 `grep ... | head -240` 这样的命令，后面紧跟着用 `sed` 读指定行的操作。

假设模型要判断一个异常是在哪一层被吞掉的。它选中的那段代码里，既有正常分支，也有异常处理。中间的压缩器觉得内容太长，又删掉一段。偏偏判断所需的细节就在那一段里。

缺了这段信息，它只好再读一次。

<figure class="fig" id="fig-reread">
<div class="fig-canvas" style="--fw:960;--fh:148" role="img" aria-label="压缩器删掉了异常处理分支，Agent 只好再读一次原文。">
<svg viewBox="0 0 960 148">
<path class="fig-wire" d="M204 38 L246 38" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M456 38 L498 38" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M708 38 L750 38" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M858 76 L858 128 Q858 138 848 138 L112 138 Q102 138 102 128 L102 82" marker-end="url(#fig-arrow-accent)"/>
</svg>
<div class="fig-box" style="--x:0;--y:0;--w:204;--h:76"><b>读取选定片段</b><span>包含异常处理分支</span></div>
<div class="fig-box" style="--x:252;--y:0;--w:204;--h:76"><b>压缩工具输出</b><span>删掉部分代码</span></div>
<div class="fig-box" style="--x:504;--y:0;--w:204;--h:76"><b>缺少判断依据</b><span>异常在哪里被吞掉？</span></div>
<div class="fig-box accent" style="--x:756;--y:0;--w:204;--h:76"><b>再次读取</b><span>要求返回原文</span></div>
<span class="fig-label center accent" style="--x:480;--y:108">换一条命令，补读同一个文件</span>
</div>
<figcaption>图 3　删掉一个关键分支，可能多花一次工具调用和一轮模型推理。</figcaption>
</figure>

换个行范围，给文件加上行号，或者干脆要求展开原文。刚才少给它的内容，又通过另一轮工具调用拿了回来。还得多做一轮推理，带上更长的上下文。我们在一次测试中就看到，一次读取被截断后，紧接着出现了多条补读同一个源码文件的命令。

Headroom 的维护者也注意到了这个问题。项目的[源码注释](https://github.com/headroomlabs-ai/headroom/blob/c9d7eae7e6254ff9864f1c1bd505ae1e37adca31/headroom/transforms/content_router.py#L850-L878)记录过，文件读取被有损压缩后，Agent 会换着命令重新读，轮次增加，任务表现也可能变差。因此，Headroom 对这类原始文件读取做了专门保护。

对于重复日志，压缩当然有用。但模型为了眼前的问题，已经主动选出来的那段代码，再替它删一遍，就未必帮得上忙。

**压缩掉多少内容，很容易统计。为了把内容找回来，又花了多少，才是容易漏掉的账。**

## 后来，我们开始看它怎么干活

这也改变了我们做 [PowerContext](https://github.com/oceanbase/powercontext) 的着力点。

修一个 Bug，真正让人着急的，常常是 Agent 还没找到该改哪里，就已经忙了很久。刚看完一个文件，又想起来还得看配置。配置读完，再去找测试。搜过的目录，过几轮又搜一次。终端一直在滚动，额度也一直在走。

这些动作单独看都有道理。连起来看，却有不少路可以少绕。

比如，问题已经指向一个模块，就可以一起定位相关实现、调用位置和测试。几项互不依赖的读取，放在同一轮完成。找到相关函数后，按需读原文，保留判断所需的细节。改完先跑与改动相关的测试，再看结果决定要不要扩大验证范围。

<figure class="fig" id="fig-task-workflow">
<div class="fig-canvas" style="--fw:960;--fh:112" role="img" aria-label="一起定位相关文件，按需阅读原文，再用相关测试验证修改。">
<svg viewBox="0 0 960 112">
<path class="fig-wire" d="M280 56 L334 56" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M620 56 L674 56" marker-end="url(#fig-arrow)"/>
</svg>
<div class="fig-box" style="--x:0;--y:0;--w:280;--h:112"><b>定位相关代码</b><span>实现与调用位置</span><span>相关测试</span></div>
<div class="fig-box accent" style="--x:340;--y:0;--w:280;--h:112"><b>合并读取</b><span>保留原文</span><span>核对异常分支</span></div>
<div class="fig-box" style="--x:680;--y:0;--w:280;--h:112"><b>修改与验证</b><span>先跑相关测试</span><span>按结果扩大验证范围</span></div>
</div>
<figcaption>图 4　把独立的读取合在一轮，保留模型判断改法所需的细节。</figcaption>
</figure>

PowerContext 用代码检索帮 Agent 找到相关位置，再用工作指导把读取、修改和验证的要求交代清楚。少跑一轮听上去没有“压缩 80%”那么抓人眼球。可如果当前上下文已经有 5 万 Token，再把整段上下文送一遍，光这一轮就又有至少 5 万输入 Token。缓存命中能降低其中一部分的单价，输入量依然算在内。

所以我们后来更愿意盯着一个指标。**从接到任务，到交出结果，总共用了多少 Token？**

## 到底能省多少？

[PowerContext 公布的这组实验](https://github.com/oceanbase/powercontext/blob/69c28d450/docs/benchmarks/token-savings/README_CN.md)比较了 SWE-bench Pro 中各组都跑完的同一批 24 道题，解出的和没解出的都算。对照组关掉网关，PowerContext 组同时开启代码检索、工作指导和项目记忆。两组最终解出了相同的 16 道题。

| 统计范围 | Token 用量 | 相比对照组少用 |
| --- | ---: | ---: |
| 对照组 | 26,410,221 | — |
| PowerContext 只算解题 | 15,766,986 | 40.30% |
| PowerContext 解题加记忆生成 | 17,808,978 | 32.57% |

单看解题，40.30% 确实更好看。但后台生成记忆还用了 **2,041,992** 个 Token，这笔开销也得算。把它加回来，才有了我们放在最显眼位置的 **32.57%**。

这批题取自各组完成任务的交集，没有经过随机抽样。解题过程中没有观察到非空的记忆注入，所以这组结果只能说明三项功能一起开启时的总用量，不能单独证明跨任务记忆带来了多少收益。每一道题的结果都可以在[逐题记录](https://github.com/oceanbase/powercontext/blob/69c28d450/docs/benchmarks/token-savings/cases.md)里核对。

## 记忆也不能越用越贵

光是生成记忆就用了 204 万 Token，看着也挺吓人。我在 X 上见过有人吐槽，记忆生成太贵，用了一段时间就关掉了。

可要让模型下次用上这回的经验，总得把经验留下来。那就得想办法让生成记忆便宜一点。

一种常见做法是先写一段生成记忆的系统提示词，再把刚才工作的上下文全部接在后面，一股脑儿发给模型。长任务结束时，上下文已经满满当当。换了开头，原先那段输入就很难复用前缀缓存。

拿 [GPT-6.2 Astra 的短上下文标准费率](https://developers.openai.com/api/docs/models/gpt-6.2-astra)举例，每百万普通输入 Token 是 8 美元，缓存命中的输入是 0.40 美元，后者只有前者的二十分之一。这里仅比较输入单价，和这组评测采用的计费假设分开看。

于是我们在网关里做了前缀缓存记忆抽取。沿用 Agent 刚才发给模型的那份上下文，只在后面加上提取记忆的要求。前面相同的内容就有机会命中缓存。

这组实验里，**有缓存字段的记忆生成调用**中，846,962 个输入 Token 有 821,504 个命中了缓存，约占 97%。没有记录缓存字段的调用，实际命中率仍然未知。

上面那 204 万 Token 包含输入和输出，全部计入了总用量。缓存能让部分输入便宜下来，生成记忆还会产生单价更高的输出。按评测的固定费率，用已知命中率推算缺失部分，模型成本估算降低 **15.42%**。如果不做这个外推，就无法确认一定省钱。这个估算也没有计入嵌入等辅助费用。

遇到已有的相似记忆，我们会要求模型跳过重复输出。项目里有用的记忆积累起来后，下次就有机会少查几轮，也少写几条重复的记忆。

## 不写代码，也用得上

离开代码编辑器，类似的重复其实到处都是。

**个人助理。** 昨天刚交代过自己的偏好和接下来要办的事，今天换个聊天，又得说一遍。像 OpenClaw 这样的助理接入 PowerContext 后，可以在长对话压缩前存下要点，新会话需要时再取回来。

**月报。** 数据从哪里取、按什么口径汇总、报告怎么排版，上个月明明已经一起调顺了，下个月还得再教一遍。PowerContext 可以把跑通过的流程整理成技能，审核后交给办公 Agent 复用。下次从这套做法开始，只处理这个月新出现的问题。

**团队知识库。** 文档和图片可以接成知识库，Agent 找到资料时还能指回具体章节。工单和事故记录通过插件接进来，整理成可检索的摘要。负责故障诊断的 Agent 再遇到类似问题，就能先看看以前怎么查、怎么处理。任务中断后，还可以接着已有进度往下做。

**用户画像。** 做面向用户的应用时，可以按业务用户 ID 分别积累画像。客服或服务助理下次接待同一个人时，能取回他之前表达过的需求和偏好。即使换了负责对话的 Agent，也不用再从“请问您有什么要求”开始。

这些 [PowerContext 使用场景](https://github.com/oceanbase/powercontext/blob/master/README_CN.md#使用场景)有个共同点。我们希望这次花 Token 理清楚的事，下次还能接着用。省下反复交代、重新查找的功夫，人才有时间往前做新的事。

[微信原文](https://mp.weixin.qq.com/s/xKl9uh7FxDSpX5f8xJzI3A)
