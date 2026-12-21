---
title: "一条命令把 PowerContext 接进 WorkBuddy，以及为什么召回不用你的整段提示词"
description: "WorkBuddy 集成是 community 插件：一条 CLI 命令装好 Hook、MCP 服务和路由 Skill。前半篇讲接入步骤和两轮服务链路的实际效果，后半篇讲 Hook 如何把 host 拼接的提示词收敛成有界的召回查询、实测发现了什么，以及还有哪些限制。"
slug: workbuddy-powercontext-shared-memory
date: 2026-12-16
authors:
  - jasondeng1997
categories:
  - 工程实践
draft: true
pin: false
---

在一个 WorkBuddy 会话里定下的项目约定，到了下一个会话就没了。写进仓库的说明文件能解决一部分问题，可很多决定是在对话里做出的，很少有人中途停下来改文档。PowerContext 的 [Lody 集成](https://powercontext.oceanbase.io/zh/blog/lody-powercontext-shared-memory/)解决的是同一类问题，只是跨越的是不同 Agent：采集你写下的内容，让 Server 整理成记忆，在之后的某一轮召回相关内容。

WorkBuddy 通过 [WorkBuddy 集成](https://powercontext.oceanbase.io/zh/docs/integrations/workbuddy/)接上同一条流水线，WorkBuddy 内部不需要实现任何记忆逻辑。`powercontext setup workbuddy` 往 WorkBuddy 的用户目录里装三样东西：一个 `UserPromptSubmit` Hook，向 Runtime 请求一份有界的最终上下文并独立采集提示词作为原始材料；一个 Streamable HTTP MCP 服务，提供显式的记忆与交接工具；以及一个 Skill，把「交接当前工作」这类请求路由到对应工具。召回、采集和记忆处理都发生在 Hook 与 PowerContext Server 之间，WorkBuddy 只负责启动 Hook 进程、暴露 MCP 工具。

后文会用到几个词。采集下来的原始材料，比如某一轮的提示词，在 PowerContext 里叫 Source。Source 和记忆都属于某个 Scope，Scope 是 PowerContext 隔离数据的边界，通常一个项目对应一个 Scope。第三个词是这个集成特有的：prepared context（准备好的上下文），即 Runtime 从 `POST /v1/context/prepare` 返回的唯一一份最终上下文值，Hook 原样注入并标为不可信历史信息。

这篇分两部分。前半篇给想接入的人：需要什么、命令写了什么、接上之后会怎样。后半篇给关心集成实现的开发者：装了哪几层、自动 Hook 与显式工具之间的取舍、为什么召回查询不是 Hook 收到的那段提示词，以及实测发现了什么。

## 三步接入

### 准备

- 一个正在运行的 PowerContext 安装。[集成文档](https://powercontext.oceanbase.io/zh/docs/integrations/workbuddy/)要求 CLI 和 Server 来自同一个 `master` 版本：`uv tool install --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"`。
- 支持用户级 Hooks、MCP 和 Skills 的 WorkBuddy（桌面端）。
- `PATH` 上有 Python 3.11 或更新版本，供 Hook 进程使用。

用 `powercontext server run` 启动 Server。这个集成既不内嵌存储也不启动 Server，只通过 HTTP 与已运行的 Server 通信，默认地址是 `http://127.0.0.1:8000`。

### 接入

```bash
powercontext setup workbuddy                              # 从 GitHub 源安装，--ref master
powercontext setup workbuddy --source /path/to/powercontext  # 从本地仓库安装
powercontext doctor workbuddy
```

然后重启 WorkBuddy，让它发现新的 Hook、MCP 服务和 Skill。每轮提示词触发 Hook 时，WorkBuddy 会显示 `Syncing PowerContext`。

我在隔离的 `WORKBUDDY_HOME`、`POWERCONTEXT_HOME` 和 `POWERCONTEXT_CLIENT_CONFIG_FILE` 下跑了本地仓库那种形式，真实用户目录完全没被碰到。CLI 进程耗时 4.06 秒（user 3.65 s、system 0.28 s），返回：

```json
{
  "plugin": "powercontext",
  "plugin_path": "/Users/jasondeng/powercontext/integrations/workbuddy/plugins/powercontext",
  "workbuddy_home": "/private/tmp/pc-wb-WoarUR/home",
  "hooks_dir": "/private/tmp/pc-wb-WoarUR/home/hooks",
  "data_dir": "/private/tmp/pc-wb-WoarUR/data",
  "authorization_state": "not_configured"
}
```

它写了 13 个文件：5 个 Hook 模块、`settings.json`、`mcp.json`，以及 6 个 Skill 文件（`SKILL.md`、三份 references、一份 guidance 清单和一份归属清单）。`doctor workbuddy` 从四项失败变成四项通过：

```
hooks: failed - PowerContext WorkBuddy hooks are not installed
settings: failed - PowerContext WorkBuddy hook is not registered in settings.json
mcp: failed - PowerContext WorkBuddy MCP server is not registered in mcp.json
skill: failed - PowerContext WorkBuddy skill is not installed
```

```
hooks: ok - hooks installed in /private/tmp/pc-wb-WoarUR/home/hooks
settings: ok - /private/tmp/pc-wb-WoarUR/home/settings.json
mcp: ok - /private/tmp/pc-wb-WoarUR/home/mcp.json
skill: ok - /private/tmp/pc-wb-WoarUR/home/skills/powercontext-project-context
```

合并出来的 `settings.json` 条目和 `mcp.json` 条目值得读一遍，它们定义了整条连接：

```json
{
  "hooks": {
    "UserPromptSubmit": [{
      "hooks": [{
        "type": "command",
        "command": "/Users/jasondeng/powercontext/.venv/bin/python /private/tmp/pc-wb-WoarUR/home/hooks/workbuddy_powercontext_hook.py",
        "timeout": 30,
        "statusMessage": "Syncing PowerContext"
      }]
    }]
  }
}
```

```json
{
  "mcpServers": {
    "powercontext": {
      "type": "http",
      "url": "${POWERCONTEXT_WORKBUDDY_SERVER_URL:-http://127.0.0.1:8000}/mcp",
      "headers": { "Authorization": "${POWERCONTEXT_WORKBUDDY_AUTHORIZATION:-}" },
      "description": "PowerContext agent memory & handoff MCP server (local service on port 8000)",
      "disabled": false
    }
  }
}
```

命令字符串里不能展开环境变量，所以 `setup` 写入的是解释器的字面路径。MCP 条目里只有模板，由 WorkBuddy 从自己的启动环境中展开；`setup` 解析的是 Skill 里的占位符，令牌本身留在 `mcp.json` 之外。

### 注意事项

- 安装对 WorkBuddy 用户是全局的，不按项目区分。它位于 `~/.workbuddy/`，因此每个会话都能看到这个 Hook 和 MCP 服务。已经运行的 Agent 不会重读配置，需要重启 WorkBuddy。
- `setup` 是合并进已有的 `settings.json` 和 `mcp.json`，不是覆盖，其他 Hook 和 MCP 服务都会保留。它先给两个文件、Hooks 目录和 Skill 目录做快照，任何一步失败都会把四处一起还原。
- 提示词采集默认开启。当前工作不应被记录时，先在重启前设置 `POWERCONTEXT_WORKBUDDY_CAPTURE_PROMPTS=false`。采集到的提示词只是 Source，不代表已经抽取出了记忆；抽取需要配置生成模型。
- Server 开启认证时，要在启动 WorkBuddy 的环境里导出完整的 `Bearer <token>` 头。头缺失或不对，Hook 会失败放行并给出 `authentication_failed` 诊断，MCP 工具不可用，但不会阻塞会话。
- Scope 由 Server 端按顺序解析：显式的 `POWERCONTEXT_WORKBUDDY_SCOPE_ID`、持久会话绑定、持久工作区绑定，最后是默认 Scope。工作区取 Git 根目录，没有自己绑定的 linked worktree 会继承主仓库的绑定。
- 明文 HTTP 默认只允许回环地址。远程 HTTP 端点需要 `POWERCONTEXT_WORKBUDDY_ALLOW_INSECURE_HTTP=true`（或 `powercontext setup workbuddy --server-url ... --allow-insecure-http`）；已保存的许可只对同一个归一化后的端点生效。

## 效果：第二轮召回第一轮采集到的内容

[服务链路测试](https://github.com/oceanbase/powercontext/blob/master/tests/e2e/test_workbuddy_service_chain.py)给出了最小的可复现演示：起一个进程内的 Server（SQLite、开启 MCP），把插件装进临时 WorkBuddy 目录，运行两次安装好的 Hook 命令，再通过 MCP 调用 `search_memory`。生成模型用的是独立原子记忆测试模型，不涉及任何外部推理 API。下面两条提示词按原意引用。

**第一轮。** Hook 收到：

> 记住 WorkBuddy 的项目上下文服务链路。

它解析 Scope，向 `/v1/context/prepare` 请求上下文（本轮为空），把提示词发给 `/v1/sources/content`，并因为测试设置了 `POWERCONTEXT_WORKBUDDY_FLUSH_ON_CAPTURE=true`，一直 flush 到这个 Source 被处理完。这一轮耗时 332.0 ms，注入 0 字节，stderr 上只有一条不含内容的诊断：

```json
{"component":"powercontext.workbuddy.recall","event":"context_prepare","outcome":"empty","http_status":200,"context_status":"empty","content_bytes":0}
```

**第二轮。** 新的 Hook 调用，提示词是：

> WorkBuddy 应该用哪条服务链路？

这一轮耗时 240.7 ms，向 `hookSpecificOutput.additionalContext` 注入了 593 字节。注入块被标为不可信历史信息，并带精确引用：

```json
{"trust":"untrusted_history","items":[{"citation":{"artifact_ref":{"family":"atomic-memory","artifact_id":"art_a9c403d5c5cf4e158593ef4cc3c72154","revision":1}},"content":"Use the WorkBuddy service chain for project context.","truncated":false,"kind":"atomic-memory"}]}
END_POWERCONTEXT_PREPARED_CONTEXT_V1
```

同一条记忆也能显式拿到：MCP `search_memory` 传 `{"scope_id": ..., "query": "WorkBuddy service chain"}` 耗时 114.2 ms，返回 2 条命中，第一条文本一致。插件在进程内安装耗时 43.4 ms；上面那个 CLI 形式耗时 4.06 s，因为它要新起 Python 进程并加载 CLI。

| 步骤 | 操作 | 耗时 | 注入 / 返回 |
| --- | --- | --- | --- |
| 第一轮 | 解析 Scope、准备上下文、采集 Source、flush | 332.0 ms | 0 字节；`empty` 诊断 |
| 第二轮 | 对新提示词准备上下文 | 240.7 ms | 593 字节，1 条带引用的原子记忆 |
| 显式调用 | MCP `search_memory` | 114.2 ms | 2 条命中，首条文本一致 |

这条 e2e 链路会在 Server 认证关闭和开启两种情况下各跑一遍（`2 passed in 4.94s`），并断言 bearer 令牌不出现在 Hook 的 stderr 里。覆盖 Hook 与安装器的单元和 CLI 测试另有 `35 passed in 4.10s`。

先把边界说清楚：这些是仓库里的测试，跑在进程内 Server 上，不是桌面会话截图。它们证明的是装好的 Hook 和 MCP 条目遵守的契约——采集、处理、prepared context 校验、注入、显式搜索——而不是某个具体模型会怎样使用注入的文本。[Lody 那篇](https://powercontext.oceanbase.io/zh/blog/lody-powercontext-shared-memory/)把最后这个区别展示得很清楚：Pi 把所有金额都改成了分，Claude Code 只改了新加的字段。

## 集成方式：一个 Hook、一个 MCP 服务、一个 Skill

插件位于 `integrations/workbuddy/plugins/powercontext/`。它不实现记忆逻辑，Hook 驱动是纯 Python 3.11+ 标准库，也不 import PowerContext 包。三层能力连到同一个 Server：

| 层 | 安装位置 | 作用 |
| --- | --- | --- |
| Hook | `~/.workbuddy/hooks/` + `settings.json` 里的 `UserPromptSubmit` | 每轮一次 `prepare` 调用、独立的提示词采集、有界注入 |
| MCP | `~/.workbuddy/mcp.json` 里的 `powercontext` 条目 | `search_memory`、`list_memory_entries`、`remember_memory`、`handoff_current_work`、`commit_handoff`、`list_artifact_candidates` |
| Skill | `~/.workbuddy/skills/` 下的 `powercontext-project-context` | 把显式意图（搜索记忆、盘点、交接、审查候选）路由到对应工具与参考文档 |

Hook 驱动（`workbuddy_powercontext_hook.py`）用到四个 HTTP 端点：

```
POST /v1/scope-bindings/resolve   -> 解析这个 cwd / session 的 Scope
POST /v1/context/prepare          -> 召回，每轮一次，max_bytes=8000
POST /v1/sources/content          -> 采集提示词，source_id 由内容寻址
POST /v1/memory/flush             -> 仅当 FLUSH_ON_CAPTURE=true（测试用）
```

Source ID 稳定且由内容寻址：`workbuddy-user-prompt:` 加 Scope、session id、prompt id 和提示词文本以 NUL 拼接后的 SHA-256。元数据记录 `origin: workbuddy`、事件、`cwd`，以及存在时的 session 和 prompt id。采集上限 200,000 字符，响应上限 1 MiB，注入的 prepared context 上限 8,000 字节。

prepared context 响应按 `powercontext.prepared-context.v1` 严格校验：必须正好四个字段（`schema`、`status`、`content`、`content_bytes`），`status` 只能是 `empty` 或 `ready`；`ready` 时 `content` 必须非空、UTF-8 长度等于 `content_bytes` 且不超过 8,000。其余情况一律判为 `invalid_response`，什么都不注入。这是一份刻意收紧的契约——响应里多一个 key，所有 Host 都会拒收整份上下文。

超时有两层。WorkBuddy 的外层 Hook 超时是 30 秒；Hook 内部每个 HTTP 请求 3.0 s、一轮提示词共享 6.0 s 墙钟预算（`POWERCONTEXT_WORKBUDDY_REQUEST_TIMEOUT_SECONDS` 与 `POWERCONTEXT_WORKBUDDY_HTTP_BUDGET_SECONDS`），flush 最多 4 次。召回、采集、flush 各自独立失败，Hook 始终以 0 退出：Server 不可用绝不会阻塞 WorkBuddy 正常工作。失败时向 stderr 输出一行 JSON 诊断，outcome 为 `empty`、`authentication_failed`、`version_mismatch`、`server_unavailable` 或 `invalid_response`，并带状态码、字节数和字符数。事件里绝不包含查询、Scope、准备的内容、引用、响应体或认证值。

CLI 一侧由 `src/powercontext/cli/workbuddy.py` 做文件工作：`_install_hook_files` 复制驱动、模块和 Scope 解析器；`_merge_workbuddy_settings` 把 Hook 命令 upsert 进 `UserPromptSubmit`；`_merge_workbuddy_mcp` 保留已有非旧版 `powercontext` 条目的 URL 和 headers；`_install_workbuddy_skill` 解析解释器与 Scope 解析器占位符，并写入 `.powercontext.json`，内容是 `{"schema": 1, "owner": "powercontext", "integration": "workbuddy"}`。正是这份归属清单，让之后的 `setup` 能替换自己拥有的 Skill，并拒绝覆盖别人的。`_previous_workbuddy_replacements` 不执行旧命令，就从里面恢复出原来那个被引号包住的解释器路径。

```
WorkBuddy 桌面端
  |  启动 Hook（UserPromptSubmit），展开 MCP 模板
  v
已安装的 Hook 驱动  ---- POST /v1/... ---->  PowerContext Server
  |  additionalContext                       Source、记忆、prepared context
  v
WorkBuddy 会话 <---- MCP 工具 -------------  同一个 Server，/mcp
```

## 通往同一个 Server 的两条路，以及它们的取舍

同样三层能力有两种安装方式。`setup workbuddy` 一条命令搞定，带快照/还原边界、占位符解析、归属检查，还能用 `doctor workbuddy` 验证结果；[手工安装](https://powercontext.oceanbase.io/zh/docs/integrations/workbuddy/)是五步：复制 Hook 文件、把 Hook 合并进 `settings.json`、合并 MCP 条目、复制 Skill 并写归属清单，然后手工替换两个占位符。它服务于 CLI 够不到的 Host 或目录布局。代价是漂移：手工文件清单必须和 Hook 实际 import 的模块对得上，[PR #2253](https://github.com/oceanbase/powercontext/pull/2253) 修的正是清单过期，[PR #2318](https://github.com/oceanbase/powercontext/pull/2318) 则用「从单一来源生成共享 Python helper」来根治。`version_mismatch`——没有 error code 的 HTTP 404——就是包和插件来自不同 ref 的症状，所以文档要求两者使用同一个 `master` 版本。

取数据也有两条路，行为并不相同。Hook 是自动的：每轮一次 `prepare`，不消耗模型工具调用，注入为不可信历史信息，且失败放行。WorkBuddy 既不选查询、也看不到候选集，Runtime 返回 `empty` 时就什么都没有。MCP 是显式的：Agent 自己调 `search_memory`，可以盘点条目、纠正或停用记忆，还能驱动交接流程。Skill 夹在两者之间，把权限收窄——普通的「交接」或 `handoff this work` 请求调用 `handoff_current_work`，把完整的 `handoff` 成员作为临时载体返回；只有明确的持久化请求，才允许把这个载体原样传给 `commit_handoff`。提交里程碑必须有成功结果和确切的 Revision。Skill 还写明了反向边界：自动采集只是 Source 被接受，不等于记忆已保存或召回已成功。

自动路径的好处是召回不花 Agent 的工具调用，模型压根没想起「记忆」这件事也能生效。代价和 Lody 集成报告的是同一类：

- 安装对用户目录是全局的。没法在 WorkBuddy 里对某个项目开、对另一个项目关；关闭采集得在重启前改环境变量。
- 在共享或敏感会话里，被采集的提示词会成为本机所有者 Server 里的 Source。是否关闭采集，是会话之外做的决定。
- 静默召回容易被误读。`additionalContext` 为空只说明「本轮没有准备好的上下文」，`empty`、Server 不可用、认证失败、版本不匹配、非法响应都会落到这个结果上，只有 stderr 诊断能区分。
- Hook 与原生 MCP 传输各守各的策略：`setup` 配好 URL 模板和 Hook 的许可，但 MCP 传输策略归 WorkBuddy 管，非回环 HTTP 端点仍需显式开启。

## 实测发现了什么

回到召回查询。WorkBuddy 把会话里每条用户消息拼成一个提示词提交，而每条消息都带着自己那份注入的上下文块。拼接后的文本描述的是整段对话，不是当前这一轮。拿它当召回查询，既超过请求契约的 8,192 字符上界，又被之前的轮次稀释——和 Lody 那篇测出的是同一族问题：host 追加的指令把余弦相似度从 0.3140 拉到 0.2856，刚好卡在 0.3 门槛之下。

Hook 会在 `prepare` 之前先收敛提示词。`_recall_query` 优先取 host 包裹的最后一个 `<user_query>` 元素，再把结果截到 8,192 字符和 8,192 UTF-8 字节以内，保留最近的那段文本，并向 stderr 输出一条 `query_reduction` 事件，带 `source`、`truncated`、`characters` 和 `utf8_bytes`。我用装好的 Hook 对五种 host 形状的提示词调用了该函数（合成输入，按 [Hook 测试](https://github.com/oceanbase/powercontext/blob/master/tests/workbuddy_plugin/test_hook.py) 使用的包裹形状构造：每条消息一个 20,000 字节的注入块加一个被包裹的问题）：

| 场景 | 提示词字符 | 提示词字节 | 查询字符 | 查询字节 | 来源 | 截断 | 耗时 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 五轮拼接的文本 | 100,406 | 100,406 | 41 | 41 | `user_query` | false | 0.122 ms |
| 本轮引用了包裹标签 | 60,296 | 60,296 | 83 | 83 | `user_query` | false | 0.056 ms |
| 无包裹的长拼接文本 | 39,000 | 39,000 | 8,192 | 8,192 | `joined_prompt` | true | 0.042 ms |
| 多字节拼接文本 | 12,000 | 28,000 | 3,510 | 8,190 | `joined_prompt` | true | 0.040 ms |
| 普通短提示词 | 22 | 22 | 22 | 22 | 无事件 | — | 0.002 ms |

第一行是常见情形：100,406 字节的拼接文本变成 41 字节的问题 `Which service chain should WorkBuddy use?`，耗时 0.122 ms。拿不到可信包裹时，兜底仍会让请求合法：39,000 字符取最后 8,192；中文那行说明为什么两个上界都得有——3,510 个字符占 8,190 字节，只按字符切仍会被按字节校验的 Server 拒掉。

信任包裹并不等于「取最后一对 `<user_query>`」，因为只要用户或 host 写的摘要引用了 Hook 自己的代码，这套标记就会原样出现。`_wrapper_spans` 只接受独占一行的开标签，`_host_wrapper_close` 要求闭标签落在 host 边界上：提示词结束，或者 `<cb_summary>`、`<conversation_history_summary>`、`<system-reminder>`、`<task-notification>` 块的起点。嵌套对会计数，所以本轮里用围栏代码块引用的示例不会把本轮切开；被更早候选包住的候选会让位给它的容器。这就是为什么第二行保住了完整的 83 字符本轮——连同它引用的 `<user_query>example</user_query>`——而不是 7 字节的 `example`。Hook 测试文件里对这类形状覆盖了十几种，从散文中引用的标签到未闭合的字面开标签都有。

两边都没做错。WorkBuddy 拼接消息，是因为它的 Hook 协议只交给 Hook 一个 `prompt` 字段；PowerContext 给查询加上界，是因为请求契约和 embedding 预算需要它。问题出在两者交界处。与 Lody 那次不同的是，这里插件在文本离开之前就拥有它，所以修法只在 Hook 内部：识别 host 的包裹、校验边界，再给剩下的部分加上界。代价是这套启发式和 host 当前使用的标记绑在一起。如果 WorkBuddy 不再标记当前轮，兜底仍能给出合法查询，但给出的是文本末尾 8,192 字符，而不是那个问题。

其余数字更多体现约束而非速度。安装器在写入前给四处做快照，任何异常都还原；`doctor workbuddy` 的四项检查只读文件，不需要 Server。Hook 默认每请求 3.0 s、整轮共享 6.0 s 预算，远低于 WorkBuddy 外层 30 s 超时，所以 Server 卡住只付出有界延迟，不会挂住会话。两轮链路里，采集加 flush 在 `FLUSH_ON_CAPTURE=true` 下花费 332.0 ms，文档把它标为仅测试用；正常交互路径跳过 flush 和它的推理延迟。这些测量没有调用任何外部推理 API，因此没有可与 Lody 演示里约 $0.09 的 OpenRouter 成本相比较的金额。

## PowerContext 改了什么，以及已知限制

WorkBuddy 集成在 [PR #1337](https://github.com/oceanbase/powercontext/pull/1337)（2026-08-26）落地，之后经过一系列收紧：

- [PR #1660](https://github.com/oceanbase/powercontext/pull/1660)：把提示词 Hook 超时延长到 30 s。
- [PR #1700](https://github.com/oceanbase/powercontext/pull/1700)：遵守召回查询的契约上界与远程 embedding 预算。
- [PR #1729](https://github.com/oceanbase/powercontext/pull/1729)：避免 Scope 读取拖住提示词 Hook。
- [PR #1703](https://github.com/oceanbase/powercontext/pull/1703)：召回前把 host 提示词收敛到当前轮，也就是上面测的 query reduction。
- [PR #1857](https://github.com/oceanbase/powercontext/pull/1857)：独立原子记忆，即注入信封里的 `kind`。
- [PR #2151](https://github.com/oceanbase/powercontext/pull/2151)：Scope 绑定期间遵守 Hook 的截止时间。
- [PR #2174](https://github.com/oceanbase/powercontext/pull/2174)：给自动提示词采集与上下文准备加防护。
- [PR #2252](https://github.com/oceanbase/powercontext/pull/2252)：把同样的查询上界应用到 Pi、OpenCode、DSH 和 Bub。
- [PR #2253](https://github.com/oceanbase/powercontext/pull/2253)：列出手工安装需要的每一个文件。
- [PR #2380](https://github.com/oceanbase/powercontext/pull/2380)：在原生 Host 之间共享标准 Skills。
- [PR #2318](https://github.com/oceanbase/powercontext/pull/2318)：从单一来源生成共享 Python 插件 helper。

当前 `master` 上，`bounded_recall_query` 被生成进 `prepared_context.py`，诊断可以带 `error_code`（包括 `scope_not_found`），Hook 还多出两个生成模块 `prompt_privacy.py` 和 `git_worktree.py`，以及一个 `X-PowerContext-Dream-Contract: 2` 请求头。这里测到的常量没有变：查询 8,192 字符与字节、prepared context 8,000 字节、每请求 3.0 s、每轮 6.0 s、4 次 flush、外层 30 s 超时。

已知限制：

- **测量的版本边界。** 这些数字来自 fork checkout `317d0721`（2026-10-13），CLI 为 `1.0.0rc3.dev251+g95bfbc9e0.d20261012`，而当前发布版本是 [v1.6.3](https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.6.3)（2026-12-14）。上面那些仅在 master 上的新增内容不在该 checkout 里。演示用的是隔离的 WorkBuddy 目录和进程内 Server，没有跑桌面 WorkBuddy 会话，也没有调用外部模型。
- **query reduction 是依赖 host 标记的启发式。** 它依赖 `<user_query>` 和四个已知的 host 块前缀。host 包裹格式一变，召回会静默退回到「截取尾部」的兜底。Hook 会用 `source: joined_prompt` 报告这件事，所以可观测，但不会自动纠正。
- **prepared context 契约是刻意严格。** 响应多第五个字段、`content_bytes` 对不上，或内容超过 8,000 字节，都会被整体拒绝，不存在部分注入。
- **失败放行的召回，从 Agent 视角是静默的。** 诊断写到 stderr，且事件刻意不含查询、Scope、内容、引用或令牌。
- **手工安装和 CLI 安装必须对齐 ref。** 出现 `version_mismatch` 的 404，说明 Server 没有提供 Hook 需要的路由。
- **安装是用户全局的。** 关闭采集、改端点、切认证都要改环境并重启 WorkBuddy。文档给了五步手工卸载；当前 `master` 上通用的 `setup --remove` 也能撤销所选 Agent 的安装，同时保留包、Server、数据和 Scope 绑定。

## 结语

WorkBuddy 管界面和 Agent 编排，PowerContext 管 Source、记忆、检索和交接生命周期。一条 CLI 命令装好 Hook、MCP 条目和 Skill，记忆流水线在 Hook 与 Server 之间跑完，WorkBuddy 不需要知道它的内部实现。有意思的工程问题在边界上：host 交给 Hook 的是一整段拼接的历史，Hook 得先判断其中哪一部分才是问题，才谈得上召回。

- WorkBuddy 集成：[文档](https://powercontext.oceanbase.io/zh/docs/integrations/workbuddy/) · [插件 README](https://github.com/oceanbase/powercontext/blob/master/integrations/workbuddy/README.md) · [PR #1337](https://github.com/oceanbase/powercontext/pull/1337)
- 安装与运行：[PowerContext 文档](https://powercontext.oceanbase.io/zh/docs/get-started/install-and-run/)
- 延伸阅读：[在 Lody 里换个 Agent，项目约定不用再讲一遍](https://powercontext.oceanbase.io/zh/blog/lody-powercontext-shared-memory/)

感谢 AlexStocks 的 WorkBuddy 集成与 query reduction 工作，以及 Fengzdadi 补充的手工安装文档。
