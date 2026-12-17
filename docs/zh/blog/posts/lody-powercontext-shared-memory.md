---
title: "在 Lody 里换个 Agent，项目约定不用再讲一遍"
description: "Lody 从 v0.121.0 起支持把 PowerContext 接为记忆体服务。前半篇讲接入步骤和实际效果，后半篇讲集成方式、两种接法的取舍和实测中的发现。"
slug: lody-powercontext-shared-memory
cover: assets/blog/lody-powercontext-shared-memory/cover.png
cover_alt: 纸艺拼贴的海底场景。海底有一堆记忆卡片，前面的牌子写着 PowerContext。三艘不同的潜艇分别带着 Pi、Claude Code 和 Codex 的图标，都用蓝色探照灯照着卡片堆顶上的同一张卡片，那张卡片上印着 PowerContext 的标志。Lody 的蓝绿色水母在上方漂着。
date: 2026-12-14
authors:
  - fengzc
categories:
  - 工程实践
draft: false
pin: false
---

Lody 可以在同一个项目里调度不同的 coding agent：这个任务交给 Claude Code，下一个换成 Pi 或 Codex。但这些 Agent 各有各的记忆，彼此不通。在 Claude Code 里刚讲清楚的项目约定，换到 Pi 的新会话里，往往还要再讲一遍。写进仓库的说明文件能解决一部分问题，可很多约定是在对话里临时定下的，很少有人当场去改文档。

从 v0.121.0 开始，Lody 可以把 PowerContext 接为记忆体服务。接上之后，已连接的 Agent 会把每一轮的提示词采集到你自己的 PowerContext Server。Server 定期从中整理出记忆，比如一条项目约定。之后任何一个已连接的 Agent 开始新一轮对话时，PowerContext 会按这一轮的提示词召回相关记忆，放进 Agent 的上下文。

后文还会用到两个词：Source 和 Scope。Source 是采集下来的原始材料，比如一轮提示词。Scope 是 PowerContext 隔离数据的边界，Source 和记忆都属于某个 Scope。通常一个项目对应一个 Scope，不同 Scope 的记忆互相看不到。

这篇文章分两部分。前半部分写给想接入的用户：需要什么版本、怎么接，以及接上之后的真实效果。后半部分写给关心集成做法的开发者：Lody 和 PowerContext 靠什么对接，两种接法各有什么取舍，实测中发现了什么问题，以及 PowerContext 这边做了哪些改进、还有哪些限制。

## 三步接上 PowerContext

### 准备

- Lody v0.121.0 或更新版本。
- PowerContext v1.6.2 或更新版本，Server 已经在运行。
- 想接入的 Agent 已经装好。目前支持 Claude Code、Codex、Kimi Code、OpenCode 和 Pi。

还没装 PowerContext 的话，参考[安装与运行](https://powercontext.oceanbase.io/zh/docs/get-started/install-and-run/)安装 CLI，用配置向导生成配置，再注册后台服务：

```bash
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash
powercontext config init --output .env
powercontext config validate --env-file .env
powercontext service install --env-file .env
```

有一点要留意：Lody 在后台运行 `powercontext` 时不会读取上面这个 `.env`，因为它用的是登录 shell 的环境变量，工作目录也由 Lody 管理。CLI 默认连接 `http://127.0.0.1:8000`，而配置向导默认建议的端口是 17429。如果 Server 不在 8000 端口，请在登录 shell 的配置文件（比如 `~/.zprofile`）里导出 Server 地址；Server 开启了认证时，也在这里导出 Token。改完后重新打开 Lody。

```bash
export POWERCONTEXT_CLIENT_SERVER_URL=http://127.0.0.1:17429
export POWERCONTEXT_CLIENT_API_TOKEN='<server-token>'   # 仅在开启认证时需要
```

### 连接

1. 打开 Lody 的设置，在左侧选“记忆”，点“添加记忆体”。
2. 在“记忆体服务”对话框里选 PowerContext。右侧会列出支持的 Agent，每一行显示接入方式（Hook 或 MCP）和连接状态。
3. 点某一行右侧的“连接”，或者点“全部连接”。Lody 会先弹出确认框，说明连接会改动什么（图 1），确认无误后点“连接并同步”。

[![Lody 的确认框：同步记忆到 PowerContext](../../../assets/blog/lody-powercontext-shared-memory/connect-confirm.zh.png)](../../../assets/blog/lody-powercontext-shared-memory/connect-confirm.zh.png)

图 1：连接 Claude Code 之前的确认框。截图为 Lody 原始界面。

确认框里的话值得读一遍。最要紧的是，连接是全局的：它写在每个 Agent 自己的全局配置里，你在终端里直接使用 Claude Code 或 Pi 时，它们同样会召回和采集。此外，提示词采集默认开启；在共享会话中，已连接的 Agent 会把所有参与者的提示词采集到本机所有者的 PowerContext。断开同样要先确认，它会移除这些 Agent 上的 PowerContext，Lody 内外都不再生效，并删除这次连接保存的凭据。

演示中，从确认到这一行显示“已连接”，Claude Code 用了 8.6 秒，Pi 用了 6.9 秒。这段时间里，Lody 在后台运行 `powercontext setup`。连接后的样子如图 2。

[![PowerContext 下 Claude Code 和 Pi 都显示已连接](../../../assets/blog/lody-powercontext-shared-memory/connected.zh.png)](../../../assets/blog/lody-powercontext-shared-memory/connected.zh.png)

图 2：Claude Code 和 Pi 都已连接，Pi 一行还提示需要在 Pi 设置中选中扩展。演示环境里只有这两个 Agent。截图为 Lody 原始界面。

### 不同 Agent 的注意事项

| Agent | 接入方式 | 注意事项 |
| --- | --- | --- |
| Claude Code | Hook | 无需额外操作。 |
| Pi | Hook | Lody 里的 Pi 只加载 Lody 设置里选中的扩展。连接后到“AI Providers”里编辑 Pi，在“Pi 扩展”处点“扫描扩展”，勾选 `powercontext.ts` 后保存。断开时 Lody 会自动取消选中。 |
| Kimi Code | Hook | Kimi 的 Hook 和 MCP 共用 `POWERCONTEXT_KIMI_TOKEN`，Server 开启认证时需先在登录 shell 里导出。 |
| Codex | MCP | Hook 要先在 Codex 自己的终端界面里信任才会运行，所以 Lody 只把接入方式标为 MCP：Agent 可以主动搜索和写入记忆，但在信任 Hook 之前，没有每轮的自动召回和采集。Lody 里用账号配置（account profile）运行的 Codex 有自己的 `CODEX_HOME`，看不到这次连接。 |
| OpenCode | Hook | 目前只支持 1.x（1.18.21 及以上）。对 2.x 的支持[还在审阅中](https://github.com/oceanbase/powercontext/pull/3027)。 |

还有几点：

- 连接或断开之后，已经在运行的 Agent 不会重新读取配置，新开会话后才会生效。
- DeepSeek Harness 暂时不在列表里。Lody 里每个 DeepSeek Harness 提供方各有单独的配置（profile）和目录，而 PowerContext 1.6.2 的 `setup` 只支持 web 和 desktop 两种配置。让 `setup` 支持任意配置和目录的改动[正在审阅](https://github.com/oceanbase/powercontext/pull/2968)，合入后 Lody 这边还要做相应适配。
- 在 v0.121.0 里，Lody 窗口是默认大小（宽 900 像素）或更窄时，“添加记忆体”对话框会有一部分超出窗口（[已报告给 Lody](https://github.com/LodyAI/Lody/issues/4241)）。先把窗口拉宽再打开即可。

## 实际效果：Claude Code 里讲过的约定，Pi 照样遵守

演示用的是一个很小的 Python 项目 tiny-ledger。`ledger/invoice.py` 里有 `LineItem` 和 `Invoice` 两个类，金额用浮点数表示，代码里没有任何以“分”为单位的写法。每个会话开始时代码都是这个初始状态，所以后面的会话只能从记忆里得知约定。演示仓库没有绑定 Scope，所有内容都在默认 Scope 里。Server 每 30 秒整理一次记忆（配置向导推荐 60 秒）。提示词原文是英文，下面给出中文意思。

**第一轮，Claude Code。** 说明约定，并让它改代码：

> tiny-ledger 的团队约定，还没写在任何地方：所有金额都以整数“分”存储，字段名或变量名以 `_cents` 结尾（比如 `unit_price_cents`）。请按这个约定修改 `ledger/invoice.py` 里的 `LineItem`，改动尽量小。

PowerContext 采集了这轮提示词，28 秒后 Server 从中提取出一条约束类记忆：

> In the tiny-ledger project, every money amount is stored as an integer number of cents, and its field or variable name ends in `_cents` (for example `unit_price_cents`).

**换到 Pi，开新会话。** 提示词是：

> 给 Invoice 加一个可选的运费，并计入小计。按我们团队存储金额的约定来做。

这一轮的自动召回选中了那条记忆，往上下文里注入了 710 字节。注入的内容标明是“不可信的历史上下文”，并附上记忆出处；Agent 需要结合当前代码和用户指令自己判断怎么用。Pi（模型是 DeepSeek V4 Flash，关闭推理）没有调用任何记忆工具，直接把金额都改成了以分为单位：`unit_price` 改为 `unit_price_cents: int`，`total()` 改为 `total_cents()`，新增 `shipping_fee_cents: Optional[int] = None`，`subtotal()` 改为 `subtotal_cents()`。最后它还跑了一个小测试（图 3）。

[![Pi 在新会话中按约定修改代码后的回复](../../../assets/blog/lody-powercontext-shared-memory/pi-session-reply.png)](../../../assets/blog/lody-powercontext-shared-memory/pi-session-reply.png)

图 3：Pi 在新会话里按约定完成修改。截图为 Lody 原始界面，只保留了对话区域。

**同样的提示词交给 Claude Code。** 记忆也通过 Hook 注入了，但 Claude Code 只给新字段用了 `_cents`（`shipping_fee_cents: int = 0`），`LineItem.unit_price` 仍是浮点数。它在回复里指出，现在的小计会把以分计的运费和以美元计的商品金额加在一起，并询问要不要把 `LineItem` 也改过来。召回把约定送到了，但具体怎么用，不同 Agent 的做法不一样。

**换一种问法，再开一个 Pi 会话。** 这次提示词不提金额：

> 给 Invoice 加一个可选的运费，并计入小计。遵循我们这个代码库的团队约定。

这一轮的自动召回什么也没有返回。Pi 自己调用了两次 `pc_search`，查询分别是“tiny-ledger Invoice shipping fee conventions”和“tiny-ledger conventions code style dataclass”。两次都找到了这条记忆，最后同样把金额全部改成了以分为单位。为什么自动召回没有命中，后面“实测中的发现”一节会讲。

| 会话 | Agent | 提示词 | 自动召回 | 结果 |
| --- | --- | --- | --- | --- |
| 第一轮 | Claude Code | 说明约定，修改 `LineItem` | 无（还没有记忆） | 28 秒后提取出一条约束记忆 |
| 新会话 | Pi | 加运费，按存储金额的约定 | 选中 1 条 | 全部改用 `_cents` |
| 新会话 | Claude Code | 同上 | 选中 1 条 | 只有新字段用 `_cents`，指出单位不一致并询问 |
| 新会话 | Pi | 加运费，按团队约定 | 无 | 两次 `pc_search` 找到记忆，全部改用 `_cents` |

## 集成方式：三条 CLI 命令

Lody 这边的 PowerContext 支持集中在一个文件里（`apps/cli/src/lib/powercontext-provider.ts`）。它没有实现任何记忆逻辑，只调用 PowerContext CLI 的三条命令：

```bash
powercontext doctor claude-code codex kimi-code opencode pi --json   # 读取状态
powercontext setup <host> --json                                     # 连接
powercontext setup <host> --remove --json                            # 断开
```

`<host>` 是 PowerContext 的宿主名。Lody 的每种 Agent 类型都对应一个宿主，比如 `claude` 和 `claude-p` 都对应 `claude-code`。召回、采集和记忆整理都在 Agent 和 PowerContext Server 之间进行，不经过 Lody；Lody 只负责展示状态，并在用户确认后运行命令（图 4）。

有两个宿主需要额外处理。Kimi Code 首次安装必须指定 Scope 来源：Kimi 还没有保存配置时，Lody 会给 `setup` 加上 `--workspace-scope`，让它按工作区确定 Scope。Pi 的扩展要在 Lody 设置里选中才会加载，这一步 `setup` 管不到，所以连接后 Lody 会提示用户手动选中；断开时，Lody 会把已删除的扩展从选中列表里去掉，否则 Pi 会因为找不到扩展文件而无法启动。

<figure class="fig" id="fig-cli-contract">
<div class="fig-canvas" style="--fw:960;--fh:276" role="img" aria-label="Lody 调用三条 powercontext 命令写入或移除 Agent 的全局配置；之后召回和采集在 Agent 和 Server 之间进行">
<svg viewBox="0 0 960 276">
<path class="fig-wire accent" d="M200 60 L294 60" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M580 60 L674 60" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire" d="M750 120 L750 150 Q750 160 740 160 L450 160 Q440 160 440 170 L440 194" marker-end="url(#fig-arrow)"/>
<path class="fig-wire muted" d="M200 238 L294 238" marker-end="url(#fig-arrow-muted)"/>
<path class="fig-wire" d="M586 238 L674 238" marker-end="url(#fig-arrow)" marker-start="url(#fig-arrow)"/>
</svg>
<div class="fig-box" style="--x:0;--y:0;--w:200;--h:120"><b>Lody</b><span>设置 → 记忆</span><span>PowerContext 记忆体</span></div>
<div class="fig-box accent" style="--x:300;--y:0;--w:280;--h:120"><b><code>powercontext</code> CLI</b><span><code>doctor … --json</code></span><span><code>setup &lt;host&gt; --json</code></span><span><code>setup &lt;host&gt; --remove --json</code></span></div>
<div class="fig-box fill" style="--x:680;--y:0;--w:280;--h:120"><b>Agent 的全局配置</b><span>Hook、插件、MCP、凭据</span><span>在 Lody 之外同样生效</span></div>
<div class="fig-box" style="--x:0;--y:200;--w:200;--h:76"><b>Lody 会话</b><span>启动 Agent</span></div>
<div class="fig-box" style="--x:300;--y:200;--w:280;--h:76"><b>Agent 进程</b><span>Claude Code、Pi、Codex 等</span></div>
<div class="fig-box fill" style="--x:680;--y:200;--w:280;--h:76"><b>PowerContext Server</b><span>Source、记忆、召回</span></div>
<span class="fig-label accent small center" style="--x:250;--y:30">三条命令</span>
<span class="fig-label accent small center" style="--x:630;--y:30">写入、移除</span>
<span class="fig-label small center" style="--x:595;--y:132">启动时读取</span>
<span class="fig-label muted small center" style="--x:250;--y:212">启动</span>
<span class="fig-label small center" style="--x:630;--y:212">召回、采集</span>
</div>
<figcaption>图 4：Lody 只通过三条命令和 PowerContext 打交道（蓝色）。每一轮的召回和采集都在 Agent 和 Server 之间进行，不经过 Lody。</figcaption>
</figure>

`doctor --json` 为每个宿主返回一组检查项，Lody 按检查项的名字判断状态：

- 宿主自身命令的检查（比如 `claude_code`）通过，说明本机装了这个 Agent，可以连接；
- `setup` 注册内容的检查（Pi 是 `package`，其他宿主是 `plugin`）通过，就显示为“已连接”；
- 任何一个宿主的 Server 检查（Kimi 叫 `server`，其他宿主叫 `server_liveness`）通过，说明 Server 可用，否则提示连不上 Server；
- 已连接、但宿主的整体状态是失败时，提示检查未通过，并建议在终端运行 `powercontext doctor` 查看是哪一项。

按检查项的名字推断状态，是因为 `doctor` 的输出里还没有稳定的“已连接”字段。这是现阶段的折中：检查项一旦改名，Lody 也要跟着改。

在 Lody 的记忆体服务描述里，PowerContext 设置了 `confirmsEveryChange: true`，所以每次连接和断开都会弹出确认（图 1）。原因前面说过：`setup` 改的是 Agent 的全局配置，影响范围超出了 Lody。

设置页的状态都来自 `doctor`，它的速度直接决定面板多久能显示出来。离线环境下对五个宿主运行一次 `doctor`，PowerContext 1.6.1 要 18.2 秒，原因是即使 OpenCode 还没连接，它的检查也会等待最多 15 秒；1.6.2 改为未连接时跳过这一步，总耗时降到了 2.8 秒。Lody 这边则缓存检查结果，点刷新按钮时才强制重新检查。

Lody 维护者合并 PowerContext 支持后，紧接着在[另一个改动](https://github.com/LodyAI/Lody/pull/4138)里把记忆体服务抽象成了统一接口，并重新设计了设置页：每个服务声明自己是“按角色”还是“全局”，PowerContext 和 EverMe 都是全局的。更多集成细节记录在 Lody 仓库的[设计说明](https://github.com/LodyAI/Lody/blob/main/.agents/notes/implemented/feature/2026-11-28-powercontext-memory-provider.zh.md)里。

对 PowerContext 来说，这次集成说明 CLI 本身就可以作为其他应用的接入接口：外部应用只要调用 `doctor` 和 `setup`、读取 JSON 输出，不需要了解记忆管线的内部实现。

## 两种接法的取舍

Lody 现有的记忆体服务里，Nowledge Mem 走的是另一种接法：Lody 启动 Agent 时通过环境变量 `NMEM_AGENT_ID` 注入按角色区分的身份，记忆按角色隔离，只在 Lody 里生效。PowerContext 则复用自己的 `setup`：Lody 启动 Agent 时不注入任何东西，也不替 Agent 选择身份。

这样做的好处是，Agent 在 Lody 内外用的是同一套连接、同一个 Server。在终端里直接使用 Claude Code 时积累的记忆，Lody 里的 Claude Code 会话也能召回，只要两边落在同一个 Scope。至于落在哪个 Scope，由 PowerContext 按工作目录的绑定决定，Lody 不参与。

代价也很明确：

- 连接是全局的，没法只在 Lody 里开启、在 Lody 外关闭。
- Lody 的隔离会话运行在它自己管理的 worktree 里，这些目录没有 Scope 绑定，记忆会落到默认 Scope，而不是你给项目绑定的那个。
- 这也不是零侵入：`setup` 会在每个 Agent 的全局配置里安装 PowerContext 插件、保存连接凭据。这正是每次连接和断开都要确认的原因。
- 共享会话也受全局连接影响：已连接的 Agent 会把所有参与者的提示词采集到本机所有者的 PowerContext。Lody 在确认框里专门写明了这一点。

两种接法也可以结合。PowerContext 1.6.2 的 Claude Code、Codex、OpenCode、Pi 和 DeepSeek Harness 插件都会读取按宿主命名的 Scope 环境变量，比如 `POWERCONTEXT_PI_SCOPE_ID`。如果 Lody 启动 Agent 时像注入 `NMEM_AGENT_ID` 那样，按项目注入这个变量，隔离会话也能落到正确的 Scope，同时保留 Lody 内外共用一份记忆的好处。Kimi Code 没有对应的变量，它的 Scope 在 `setup` 时用 `--scope-id` 或 `--workspace-scope` 指定。

## 实测中的发现

回到前面那次没有命中的自动召回。

Lody 会在每条用户提示词后面空两行，追加一段给 Agent 的说明，大意是：相关时使用 Lody 的 MCP 工具；第一次创建会话或使用自动化之前，先读对应的帮助；本会话打开的 PR 要用 Lody 的工具关联起来。这段说明对 Agent 有用，但 Hook 收到的提示词也带着它。PowerContext 把整段文字当作召回查询，查询里也就包含了这段和项目无关的内容。

PowerContext 1.6.2 召回时有两道门槛：向量检索要求候选记忆和查询的余弦相似度不低于 0.3；词法检索要求命中至少 25% 的查询词，并且至少命中 2 个词。两路结果再合并排序。

下表是各条查询和那条记忆的余弦相似度。Server 不记录每个候选的得分，这些数字是事后用 Server 配置的同一个嵌入模型（`openai/text-embedding-3-small`）重新算出来的。

| 查询 | 原样（带 Lody 的说明） | 只用用户写的部分 |
| --- | --- | --- |
| 第一轮：说明约定 | 0.6026 | 0.7173 |
| 按存储金额的约定（Pi 和 Claude Code 的新会话） | 0.3409 | 0.3803 |
| 按团队约定（Pi 的新会话） | **0.2856** | 0.3140 |
| Pi 调用 `pc_search` 时自己写的两个查询 | 0.4561、0.4576 | — |
| 只有 Lody 的说明 | 0.1735 | — |

“按团队约定”那一轮，原样查询的相似度是 0.2856，差一点到 0.3；去掉说明后是 0.3140，刚好能过。词法检索也受影响。拿第一轮的提示词去查，原样有 63 个查询词，需要命中 16 个，实际命中 15 个，没有通过；去掉说明后只剩 30 个查询词，需要命中 8 个，同样命中 15 个就通过了。

这不是哪一边做错了。Lody 追加说明，是为了让 Agent 用好 Lody 的工具；PowerContext 设 0.3 的门槛，是为了不把无关的记忆塞进上下文。问题出在两边的衔接处：宿主写给 Agent 的附加说明，成了召回查询的一部分。

那一轮 Pi 自己调用 `pc_search`，用更短、更贴题的查询找到了记忆，相似度在 0.45 以上。这条退路能用，但要靠 Agent 主动去查，也多了两次工具调用。

处理起来并不简单。Hook 拿到的是一整段文本，插件分不清哪部分是用户写的、哪部分是宿主追加的。一种做法是在插件里识别并去掉宿主追加的固定说明，但说明的文字一变就会失效；另一种是由宿主把追加内容和用户输入分开传递，这需要两边配合。具体怎么做还在评估。

另一个发现和会话标题有关。Lody 会另起一个 Pi 进程为会话生成标题，用的是 Pi 提供方的默认模型。因为 Pi 已经连接，这些生成标题的提示词也被采集了：演示结束时 Server 上有 6 个 Source，其中 2 个来自标题生成。它们不是用户写给 Agent 的话，并不需要采集。

最后是成本。整个演示里，Server 的记忆整理和嵌入、Pi 的几轮对话和标题生成，在 OpenRouter 上一共花了约 0.09 美元。其中记忆整理调用了 10 次生成模型，输入约 2.5 万 token，输出约 2 万 token。

## PowerContext 这边的改进和已知限制

为了这次集成，PowerContext 1.6.2 做了两处改动：

- **断开连接**：Lody 需要一个和 `setup` 对称的移除命令，于是有了 [`setup --remove`](https://github.com/oceanbase/powercontext/pull/2889)。PowerContext 版本低于 1.6.2 时，Lody 能识别出 CLI 不支持这个选项，提示先更新再断开。
- **更快的状态检查**：OpenCode 未连接时，`doctor` 会[跳过激活探测](https://github.com/oceanbase/powercontext/pull/2898)，前面提到的耗时从 18.2 秒降到 2.8 秒，靠的就是这一改动。

同期还有两个相关修复：

- **插件读取 `setup` 保存的凭据**：`setup` 会为配置的 Server 地址保存凭据，但 OpenCode 和 Pi 的插件原先只从环境变量读取，所以 Server 开启认证时，只运行过 `setup` 的 Pi 会被拒绝（401）。Lody 的端到端测试也遇到过。[修复这个问题](https://github.com/oceanbase/powercontext/pull/2931)后，两个插件都会读取 `setup` 保存的凭据，这次演示里的 Pi 就是只靠 `setup` 连上的。
- **worktree 沿用主仓库的绑定**：在 Git worktree 里运行的 Agent，现在会[沿用主仓库的 Scope 绑定](https://github.com/oceanbase/powercontext/pull/2875)。不过 Lody 隔离会话的 worktree 挂在它自己的仓库镜像下，这条规则覆盖不到。

正在进行的有 [DeepSeek Harness 任意配置的支持](https://github.com/oceanbase/powercontext/pull/2968)和 [OpenCode 2.x 的支持](https://github.com/oceanbase/powercontext/pull/3027)。

已知的限制：

- “已连接”是按检查项的名字推断的，`doctor` 还没有稳定的状态字段。
- 召回查询里带着 Lody 追加的说明，见上一节。
- 生成会话标题的提示词也会被采集。
- Lody 的隔离会话落在默认 Scope。
- Lody 里用账号配置运行的 Codex 看不到连接。
- Lody 调用 `setup` 时没有指定 `--ref`，Agent 侧的插件默认从 GitHub 上 PowerContext 仓库的 master 分支安装，可能比本机 CLI 版本新；文档建议指定和 CLI 版本对应的标签。

## 写在最后

Lody 让同一个项目可以交给不同的 Agent，PowerContext 让这些 Agent 记得同样的约定。这次集成没有在 Lody 里实现任何记忆逻辑，只用了 PowerContext 现成的 CLI；实测中发现的衔接问题，也都列在了上面。

- Lody 的集成改动：[feat(memory): add PowerContext as a memory provider](https://github.com/LodyAI/Lody/pull/3699)
- PowerContext 文档：[安装与运行](https://powercontext.oceanbase.io/zh/docs/get-started/install-and-run/)

感谢 Lody 维护者 Leeeon233 的审阅和合并，以及随后对记忆体接口的整理。
