---
title: "Codex 额度合并后，实测少烧 1/3 Token 的方法"
description: "同样解出 SWE-bench Pro 的 16 道题，算上后台生成记忆，PowerContext 网关组的总 Token 用量少了 32.57%。这笔账怎么算？手里已有 Codex 订阅，怎么在本机接入？"
slug: codex-gateway-token-savings
date: 2026-12-15
authors:
  - frf12
categories:
  - 工程实践
cover: assets/blog/codex-gateway-token-savings/cover.png
cover_alt: 折叠地图上，一条蓝色直线穿过弯曲的虚线路径，直达装着项目资料的文件夹。
draft: false
pin: false
---

以前用 Codex 写代码，不少人都有一套顺手的省额度办法。先在 ChatGPT 里拉着强模型把方案、边界和改法聊透，再把定好的方案贴回 Codex，换个轻一点的模型照着落地。聊天和写代码各算各的，这么倒腾一圈确实能省下不少额度。

从 12 月起，OpenAI 开始向 Plus、Pro 和 Business 用户推出 [ChatGPT 与 Codex 共享额度](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits)。轮到你的账号后，ChatGPT 里会扣额度的任务和 Codex 就从同一个池子扣。日常用 Instant 进行文字聊天，仍然不占这部分额度。

两边倒腾已经省不出额度了，用惯了好模型也不太想换回弱模型。那就看看，能不能让它干活时少浪费一点。

平时用 Codex 跑大一点的任务，我经常看到两个特别费额度的地方。

一个是**读得太碎**。先读一个文件，回来想想。再读第二个文件，又回来想想。跑出报错了，再回去补读测试。本来一两次就能拿齐的东西拆成七八轮，每一轮还得带上前面的对话和工具输出。上下文一长，这几轮烧得飞快。

另一个是**换个会话又得重查**。昨天花了半天才定下来的根因、排除掉的方案、项目里那些容易踩坑的约定，今天新开个会话，或者切到另一个分支继续改，又得从头把代码翻一遍。

## 同样解出 16 题，总 Token 少了约三分之一

在 PowerContext 1.6 的网关版评测里，我们用 Codex 在 SWE-bench Pro 上跑了一组 24 题的配对对比。网关组同时开启了代码检索、工作指导和项目记忆。两组解出的是**同样的 16 道题**。

| Token 用在哪儿 | 对照组（关闭网关） | PowerContext 网关组 |
| --- | ---: | ---: |
| 解题 | 26,410,221 | 15,766,986 |
| 后台生成记忆 | 0 | 2,041,992 |
| 合计 | 26,410,221 | 17,808,978 |

只算解题，Token 用量少了 **40.30%**。再加上后台生成记忆用掉的 204 万 Token，总用量依然比对照组少了 **32.57%**，省下约 860 万 Token。

费用得另算。按测试费率，用已有记录的缓存命中率推算缺失部分，模型成本估算下降了 **15.42%**。如果不做这个假设，就无法确认成本一定下降。估算也没算上嵌入等辅助费用。

这 24 题取自各组都跑完的任务，包含没解出的题。它们没有经过随机抽样，只覆盖了 SWE-bench Pro 的一小部分。[评测报告](https://github.com/oceanbase/powercontext/blob/master/docs/benchmarks/token-savings/README_CN.md)列出了逐题结果和计算方法。这轮测试没有观察到网关注入非空的项目记忆，因此不能把这笔节省单独归给记忆，也不能把降幅当成默认安装后的预期值。

回到日常写代码，前面提到的两种浪费，可以分开处理。

在当前会话里，网关会把一段简短的工作指导放进请求，提醒模型先做定向搜索，把互相独立的读取合并到一起，减少零碎编辑。少来回跑几轮，重复携带上下文的开销就跟着降下来了。

跨会话时，项目记忆可以把排查结论、方案取舍和项目约束留在会话之外。下次再碰同一块代码，召回相关结论就能接着干。

## 后台整理记忆，自己不也要花钱吗？

要。Agent 刚做完任务，模型明明才读过一整段对话。如果后台整理记忆时又把这段对话重新拼一遍发过去，没命中缓存，就得为同一批输入再付一次全价。

PowerContext 1.6 的网关换了个做法，叫**前缀缓存提取**。当 Core 发起记忆整理时，如果网关还保留着刚才那段对话，就可以把整理指令直接接在原有对话前缀后面，再发给上游模型。

<figure class="fig" id="fig-shared-prefix">
<div class="fig-canvas" style="--fw:960;--fh:190" role="img" aria-label="网关复用原请求的对话前缀，在末尾追加记忆整理指令。">
<span class="fig-label strong" style="--x:0;--y:28">解题请求</span>
<div class="fig-box accent" style="--x:166;--y:0;--w:482;--h:74"><b>相同的对话前缀</b><span>对话消息与工具输出</span></div>
<span class="fig-label strong" style="--x:0;--y:144">记忆提取请求</span>
<div class="fig-box accent" style="--x:166;--y:116;--w:482;--h:74"><b>相同的对话前缀</b><span>对话消息与工具输出</span></div>
<div class="fig-box" style="--x:688;--y:116;--w:272;--h:74"><b>整理指令</b><span>新增、更新或合并记忆</span></div>
<span class="fig-label strong center" style="--x:668;--y:144">+</span>
</div>
<figcaption>图 1　蓝色部分的 Token 完全一致，只有提取请求多了一段整理指令。</figcaption>
</figure>

两次请求开头的一大段内容完全相同。上游一旦命中 Prompt Cache，这部分输入通常可以按更低的缓存价计费。

这里还有 `one_pass` 整理模式的功劳。以前，模型可能得逐条判断候选记忆，每次请求都得重送上下文。换成 `one_pass` 后，模型在一次连续对话里就能决定一整批记忆中哪些该新增、哪些该更新、哪些可以合并。这段整理过程也可以接在原有前缀后面复用缓存。

这套成本引导和前缀复用机制最初支持 Responses 接口，在 [PowerContext 1.6.1](https://powercontext.oceanbase.io/zh/docs/changelog/) 扩展到了 Chat Completions。实际能省多少钱，取决于上游供应商的缓存策略。

缓存命中也要花钱。对话拉得很长之后，带着整段前缀去抽取记忆，可能比只发整理所需的材料还贵。万一上游缓存已经过期，代价就更高了。

<figure class="fig" id="fig-extraction-choice">
<div class="fig-canvas" style="--fw:960;--fh:216" role="img" aria-label="只有前缀可用且预计复用成本更低时，才走前缀提取。">
<svg viewBox="0 0 960 216">
<path class="fig-wire accent" d="M360 74 L360 98 Q360 108 350 108 L250 108 Q240 108 240 118 L240 136" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire" d="M600 74 L600 98 Q600 108 610 108 L710 108 Q720 108 720 118 L720 136" marker-end="url(#fig-arrow)"/>
</svg>
<div class="fig-box" style="--x:240;--y:0;--w:480;--h:74"><b>会话前缀还可用吗？</b><span>复用前缀预计更便宜吗？</span></div>
<div class="fig-box accent" style="--x:36;--y:142;--w:408;--h:74"><b>前缀提取</b><span>在原有前缀上追加指令</span></div>
<span class="fig-label accent center" style="--x:300;--y:82">两项都满足</span>
<div class="fig-box" style="--x:516;--y:142;--w:408;--h:74"><b>普通提取</b><span>只发送整理所需的材料</span></div>
<span class="fig-label center" style="--x:660;--y:82">其他情况</span>
</div>
<figcaption>图 2　选择提取方式时依据的是估算，缓存是否命中由上游确认。</figcaption>
</figure>

所以发请求之前，PowerContext 会先把两种方式的开销估一遍。只有原会话前缀仍可用、估算也更便宜时，才走前缀提取。其余情况走普通提取。上游到底有没有命中缓存，要等请求发出去才知道。

## 有 Codex 订阅就能试，不用另买 API

不少人想试长期记忆，一看要另外买一份 LLM API，再配一个 Embedding API，立马就关了页面。

如果你已经在本机登录 Codex CLI，Core 和网关也能使用这份订阅凭据，PowerContext 就能复用现有登录来做后台记忆提取。你不用单独填模型 API Key，也不用另起代理。检索先用本地全文检索就行。

**后台生成记忆仍会占用 Codex 订阅额度。** 按要求配好网关和 Core 后，用订阅也能走前缀缓存提取。Core Server 直连订阅支持生成 Memory、Experience 和 Profile。Topic Memory、Dream 这类更重的离线整理任务暂时不在支持范围内。

有嵌入 API 的话，可以再加向量检索，找回那些说法不同、意思相近的记录。符合条件的 ChatGPT Pro 或 Business 用户可以按 [OpenAI API 赠送额度说明](https://help.openai.com/en/articles/20001626-api-credits-benefit-for-eligible-chatgpt-subscriptions)领取独立的 API 额度，再用关联的 API 组织配置嵌入模型。这笔额度与 ChatGPT 和 Codex 的共享额度分开计算。

## 直接让 Codex 帮你装

PowerContext 的 [Agent 安装指南](https://powercontext.oceanbase.io/zh/docs/get-started/agent-install/)就是写给 Agent 看的。可以直接把下面这段话发给 Codex。

```text
按照 https://powercontext.oceanbase.io/zh/llms.mdx/docs/get-started/agent-install/content.md 在这台机器上安装 PowerContext。
需要我决定的事先问我，不要猜。不要读取或显示我的任何密钥。
```

<figure class="fig" id="fig-install-checks">
<div class="fig-canvas" style="--fw:960;--fh:76" role="img" aria-label="Codex 检测环境、确认选择、备份配置，最后验证记忆召回。">
<svg viewBox="0 0 960 76">
<path class="fig-wire" d="M204 38 L246 38" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M456 38 L498 38" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M708 38 L750 38" marker-end="url(#fig-arrow-accent)"/>
</svg>
<div class="fig-box" style="--x:0;--y:0;--w:204;--h:76"><b>检测环境</b><span>系统、CLI、登录状态</span></div>
<div class="fig-box" style="--x:252;--y:0;--w:204;--h:76"><b>确认方案</b><span>网关或插件</span></div>
<div class="fig-box" style="--x:504;--y:0;--w:204;--h:76"><b>备份配置</b><span>改动前先确认</span></div>
<div class="fig-box accent" style="--x:756;--y:0;--w:204;--h:76"><b>验收记忆</b><span>在新会话中召回</span></div>
</div>
<figcaption>图 3　最后一步要在新会话里召回已保存的记忆。</figcaption>
</figure>

1. **检测本机环境。** Codex 会检查系统版本、架构、已安装的 Agent 和凭据文件是否存在。符合要求的 Linux 和 macOS 可以用原生网关包。Windows 本机部署可以在 WSL2 里运行网关、Core 和 Codex CLI。
2. **集中确认选择。** 本机自用还是团队部署？走网关还是插件？要不要用现有的嵌入 API 配一个 `text-embedding-3-small` 这样的模型？如果环境支持网关、Codex 订阅也可用，指南会推荐网关加订阅这条路径。
3. **改配置前先备份。** 指南要求 Agent 不读取、不打印 `~/.codex/auth.json` 的内容和任何 API Key。需要密钥时，让它告诉你该填哪个文件的哪一行，由你自己填写。改已有配置前，让它先说明改动，征得同意并备份。
4. **验收记忆。** 确认 Server 和 Gateway 就绪、Codex 请求确实经过网关，再检查对话能否生成记忆，换个会话能否召回。

如果更习惯自己敲命令，可以按[手动安装说明](https://powercontext.oceanbase.io/zh/docs/get-started/install-and-run/)给安装脚本加上 `--gateway`，装好 CLI 和原生网关。PowerContext 1.6.2 的安装指南为兼容环境中的新部署选用[嵌入式 seekdb](https://github.com/oceanbase/seekdb)，没有兼容安装包时使用 SQLite。

接着生成 `.env`，选择 Codex 订阅模型。在独立的 Codex 网关配置中把 `base_url` 指向本地的 `/gateway/v1`，再用 `codex-pc` 开新会话验收。

网关模式本身不用装插件。如果想用 MCP 工具手动交接工作、精确修改某条记忆，或者让多个 Git worktree 自动继承主仓库的 Scope 绑定，可以再装 Codex 插件。

```sh
powercontext setup codex
```

两边一起用时，把插件侧重复的召回和采集关掉，继续让网关负责。想读写同一份项目记忆，记得把两边的 Scope 对齐。

## 接好之后，日常怎么用最省心

走网关模式，平时照常让 Codex 写代码、修 bug 就行。发问题时，网关会带上工作指导和能召回的相关项目记忆。一轮对话结束后，网关把对话存为素材，后台再选择提取方式。你不用每轮都喊它存记忆、查记忆。

有三个小习惯，能让下一次召回的内容更有用。

### 排查收尾时，把最终结论说清楚

查一个复杂 bug，中间往往推翻过好几次假设。临近收尾时，顺口补一句“最后确认根因是 A，方案 B 因为兼容问题排除了，按方案 C 改”。这样后台整理时，更容易把试错过程中的猜测和最终结论分开。

### 跨项目干活时，把 Scope 分开

网关通过请求头 `X-PowerContext-Scope-ID` 或默认 Scope 区分记忆空间。长期并行改多个无关仓库时，给每个项目分配独立的 Scope，免得把 A 项目的约定带进 B 项目的对话。

### 需要立即改动或交接时，用插件明确操作

架构大改，旧约定今天就得作废？任务只做了一半，下个会话得从这里接手？装了插件以后，可以直接让 Codex 更新那条记忆，或者生成一份 Handoff。

这组 24 题里，算上记忆生成，单题降幅最大的是第 456 题，Token 用量少了 **63.49%**。回到自己手上的长任务，我更关心一个简单的问题。明天新开会话，Codex 能不能说清昨天为什么排除了方案 B，接着按方案 C 往下写？

如果手里已经有 Codex 订阅，不妨就拿正在推进的那个任务试一次。

[微信原文](https://mp.weixin.qq.com/s/V0Gaxq7d0KlFu8mlwd4cbw)
