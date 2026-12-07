# PowerContext v1.6.2

## English

PowerContext v1.6.2 introduces PC-Mate, an independently deployed maintainer agent that connects GitHub and Feishu conversations to repository work: assess requests, consult evidence and memory, implement accepted tasks in isolated Git worktrees, and open pull requests when explicitly enabled. This release also improves Gateway recall, Desktop and processing reliability.

- **PC-Mate maintainer agent.** Introduce PC-Mate, an always-on repository maintainer agent. It groups related GitHub or Feishu messages, distinguishes questions, bug reports and feature requests, and reads repository instructions, documentation and PowerContext evidence before responding. Accepted implementation tasks run in their own Git worktrees; questions and replies continue the same work item. PC-Mate is an independent Rust program deployed separately from the Python Server and remains under community review. ([#2921](https://github.com/oceanbase/powercontext/pull/2921), [#2981](https://github.com/oceanbase/powercontext/pull/2981))

- **From implementation to review and reusable memory.** When explicitly configured, PC-Mate commits and pushes completed work, opens a pull request, invites reviewers and follows up on feedback. It records implementation lessons through the public PowerContext Memory API and recalls them in later work. The default observe mode sends no replies or external writes; GitHub issue, comment and label writes require approval of the exact text. PC-Mate never merges or approves its own PR, and resolving a problem requires an explicit confirmation with evidence. ([#3042](https://github.com/oceanbase/powercontext/pull/3042), [#3059](https://github.com/oceanbase/powercontext/pull/3059))

- **Better Gateway recall.** Add opt-in follow-up recall disambiguation for API upstreams with `PC_GATEWAY_CONTEXT_DISAMBIGUATION=on` (default off). Eligible turns may add one model call. Queue prepared-context recall token accounting and retain explicit compatibility warnings for legacy Gateway behavior. ([#2888](https://github.com/oceanbase/powercontext/pull/2888), [#2844](https://github.com/oceanbase/powercontext/pull/2844), [#2925](https://github.com/oceanbase/powercontext/pull/2925))

- **More reliable Agent integrations.** Route OpenCode sessions to their exact Scope and register the Gateway as a DSH model route with per-session switching. Read setup-saved credentials in OpenCode and Pi, and add `setup --remove` to undo one Agent integration. ([#2903](https://github.com/oceanbase/powercontext/pull/2903), [#3020](https://github.com/oceanbase/powercontext/pull/3020), [#2931](https://github.com/oceanbase/powercontext/pull/2931), [#2889](https://github.com/oceanbase/powercontext/pull/2889))

- **Configurable Experience and Skill approval.** Allow per-Scope automatic approval of generated Experience and Skill candidates, recording the reviewer while retaining existing proposal read paths. Enabling this setting publishes without human review; Skill export, installation and execution remain explicit operations. ([#2936](https://github.com/oceanbase/powercontext/pull/2936))

- **A refreshed Desktop experience.** Update Desktop navigation, Memory editing and service visibility. Add per-connection CA trust, open-at-login settings and offline notifications, and improve recovery after invalid connections or Scope access changes. Desktop installer signing and installed-platform qualification remain separate release gates. ([#2730](https://github.com/oceanbase/powercontext/pull/2730), [#2964](https://github.com/oceanbase/powercontext/pull/2964), [#2978](https://github.com/oceanbase/powercontext/pull/2978), [#3033](https://github.com/oceanbase/powercontext/pull/3033), [#2963](https://github.com/oceanbase/powercontext/pull/2963))

- **Simpler installation with embedded seekDB.** Default Server Docker images and Agent installation guidance to embedded seekDB. Improve team installation guidance and managed archive verification. Existing databases still require explicit compatibility checks and offline maintenance; a changed installation default does not migrate data. ([#3012](https://github.com/oceanbase/powercontext/pull/3012), [#3049](https://github.com/oceanbase/powercontext/pull/3049), [#2995](https://github.com/oceanbase/powercontext/pull/2995), [#3030](https://github.com/oceanbase/powercontext/pull/3030))

- **More reliable memory processing.** Improve spawned worker isolation, background discovery stability and final-attempt Topic Memory rejection reporting. Return redacted 503 responses for invalid inference output, release retained request errors, preserve timeout evidence and recover pending Profile ownership safely. ([#2962](https://github.com/oceanbase/powercontext/pull/2962), [#2983](https://github.com/oceanbase/powercontext/pull/2983), [#2897](https://github.com/oceanbase/powercontext/pull/2897), [#2982](https://github.com/oceanbase/powercontext/pull/2982), [#3054](https://github.com/oceanbase/powercontext/pull/3054), [#3007](https://github.com/oceanbase/powercontext/pull/3007))

- **Plugin packaging and knowledge-base foundations.** Add `.pluginignore` for directory plugin packaging and establish the knowledge-base parser contract and evaluation baseline. ([#3015](https://github.com/oceanbase/powercontext/pull/3015), [#2880](https://github.com/oceanbase/powercontext/pull/2880))

### Installation and compatibility

```bash
uv tool install --force "powercontext[cli,server]==1.6.2"
```

Use `powercontext-v1.6.2` for integration refs and reopen Agent sessions. Upgrade Server, Gateway, SDK, CLI and integrations together. PC-Mate is deployed separately; Desktop remains independently versioned.

This release adds no schema revision; the SQLite and MySQL-family managed schema heads remain `v1_6_0`. Databases at earlier released schema revisions require explicit offline maintenance. Databases and recovery plans created with unpublished migrations must be rebuilt. The embedded seekDB installation default does not migrate existing data.

## 中文

PowerContext v1.6.2 引入 PC-Mate：独立部署的维护者 Agent，将 GitHub 与飞书中的讨论衔接到仓库工作，识别请求、检索证据与记忆，在隔离的 Git worktree 中处理已接受的任务，并在显式启用后提交 PR。本次还改进 Gateway 召回、Desktop 与处理可靠性。

- **引入 PC-Mate 维护者 Agent。** 引入常驻仓库维护者 Agent PC-Mate。它汇总 GitHub 或飞书中的相关消息，区分问答、缺陷报告和功能请求，结合仓库规范、文档与 PowerContext 证据作出响应。已接受的实现任务在各自的 Git worktree 中执行，遇到问题可追问，并在同一工作项中继续。PC-Mate 是独立于 Python Server 部署的 Rust 程序，目前处于社区评审阶段。 ([#2921](https://github.com/oceanbase/powercontext/pull/2921), [#2981](https://github.com/oceanbase/powercontext/pull/2981))

- **衔接实现、评审与经验复用。** 显式配置后，PC-Mate 可提交和推送已完成的工作、创建 PR、邀请评审并跟进反馈；通过 PowerContext 公共 Memory API 记录实现经验，供后续任务检索。默认 observe 模式不回复、不向外部写入；GitHub Issue、评论和标签写入需审批准确文本。PC-Mate 不合并、不自批 PR，问题解决需由人工携带证据明确确认。 ([#3042](https://github.com/oceanbase/powercontext/pull/3042), [#3059](https://github.com/oceanbase/powercontext/pull/3059))

- **改进 Gateway 召回。** 为 API 上游提供可选的追问召回消歧，通过 `PC_GATEWAY_CONTEXT_DISAMBIGUATION=on` 开启（默认关闭）；符合条件的轮次可能增加一次模型调用。将 prepared-context 召回 token 记账移入队列，并为 Gateway 旧版兼容行为保留明确警告。 ([#2888](https://github.com/oceanbase/powercontext/pull/2888), [#2844](https://github.com/oceanbase/powercontext/pull/2844), [#2925](https://github.com/oceanbase/powercontext/pull/2925))

- **Agent 集成更稳定。** 将 OpenCode 会话路由到对应的精确 Scope，在 DSH 中将 Gateway 注册为模型路由并支持按会话切换。OpenCode 和 Pi 可读取 setup 保存的凭证，新增 `setup --remove` 用于移除单个 Agent 的集成配置。 ([#2903](https://github.com/oceanbase/powercontext/pull/2903), [#3020](https://github.com/oceanbase/powercontext/pull/3020), [#2931](https://github.com/oceanbase/powercontext/pull/2931), [#2889](https://github.com/oceanbase/powercontext/pull/2889))

- **Experience 与 Skill 审批可配置。** 支持按 Scope 自动审批生成的 Experience 和 Skill 候选，记录审批者并保留既有提案的读取路径。开启后将不经人工审阅直接发布；Skill 导出、安装和执行仍需显式操作。 ([#2936](https://github.com/oceanbase/powercontext/pull/2936))

- **更新 Desktop 使用体验。** 更新 Desktop 导航、Memory 编辑和服务状态展示。新增按连接配置 CA 信任、登录时启动设置和离线通知，改善无效连接或 Scope 权限变化后的恢复。Desktop 安装包签名与安装平台验收仍是独立发布门禁。 ([#2730](https://github.com/oceanbase/powercontext/pull/2730), [#2964](https://github.com/oceanbase/powercontext/pull/2964), [#2978](https://github.com/oceanbase/powercontext/pull/2978), [#3033](https://github.com/oceanbase/powercontext/pull/3033), [#2963](https://github.com/oceanbase/powercontext/pull/2963))

- **使用嵌入式 seekDB 简化安装。** Server Docker 镜像和 Agent 安装指引默认使用嵌入式 seekDB。完善团队安装指引和托管归档校验。已有数据库仍需显式兼容性检查和离线维护；安装默认值变化不会迁移数据。 ([#3012](https://github.com/oceanbase/powercontext/pull/3012), [#3049](https://github.com/oceanbase/powercontext/pull/3049), [#2995](https://github.com/oceanbase/powercontext/pull/2995), [#3030](https://github.com/oceanbase/powercontext/pull/3030))

- **记忆处理更可靠。** 改进派生 Worker 隔离、后台发现稳定性以及 Topic Memory 最后一次尝试的拒绝原因报告。对无效推理输出返回脱敏的 503 响应，释放被保留的请求错误、保留超时证据，并安全恢复待处理的 Profile 所有权。 ([#2962](https://github.com/oceanbase/powercontext/pull/2962), [#2983](https://github.com/oceanbase/powercontext/pull/2983), [#2897](https://github.com/oceanbase/powercontext/pull/2897), [#2982](https://github.com/oceanbase/powercontext/pull/2982), [#3054](https://github.com/oceanbase/powercontext/pull/3054), [#3007](https://github.com/oceanbase/powercontext/pull/3007))

- **完善插件打包与知识库基础。** 新增 `.pluginignore` 用于目录插件打包，并建立知识库解析器契约和评测基线。 ([#3015](https://github.com/oceanbase/powercontext/pull/3015), [#2880](https://github.com/oceanbase/powercontext/pull/2880))

### 安装与兼容性

```bash
uv tool install --force "powercontext[cli,server]==1.6.2"
```

集成的版本引用请使用 `powercontext-v1.6.2`，更新后重新打开 Agent 会话。Server、Gateway、SDK、CLI 与集成需协调升级。PC-Mate 单独部署；Desktop 保持独立版本管理。

本版本不新增数据库迁移，SQLite 与 MySQL 系列后端的托管 schema head 均保持为 `v1_6_0`。处于更早已发布 schema revision 的数据库仍需显式离线维护；使用未发布迁移创建的数据库和恢复计划必须重建。默认安装嵌入式 seekDB 不会迁移已有数据。

## Contributors / 贡献者

Thank you to the authors and human co-authors of commits and merged pull requests included since v1.6.1: [@AlexStocks](https://github.com/AlexStocks), [@AsperforMias](https://github.com/AsperforMias), [@baitian0213](https://github.com/baitian0213), [@beatenevo](https://github.com/beatenevo), [@ctxloop](https://github.com/ctxloop), [@Fengzdadi](https://github.com/Fengzdadi), [@frf12](https://github.com/frf12), [@guamiao](https://github.com/guamiao), [@happy-v587](https://github.com/happy-v587), [@hidb4ai](https://github.com/hidb4ai), [@jackie-cqz](https://github.com/jackie-cqz), [@jasper-yl](https://github.com/jasper-yl), [@Junkrat77](https://github.com/Junkrat77), [@knqiufan](https://github.com/knqiufan), [@Lkx-JY](https://github.com/Lkx-JY), [@NeverENG](https://github.com/NeverENG), [@PsiACE](https://github.com/PsiACE), [@sunlight798](https://github.com/sunlight798), [@wycocoyu](https://github.com/wycocoyu), [@xixi-box](https://github.com/xixi-box), [@zhanghuidinah](https://github.com/zhanghuidinah), [@Zxf-xufeng](https://github.com/Zxf-xufeng).

感谢自 v1.6.1 以来已纳入本次发布的提交、已合并 PR 的作者及人工共同作者：[@AlexStocks](https://github.com/AlexStocks), [@AsperforMias](https://github.com/AsperforMias), [@baitian0213](https://github.com/baitian0213), [@beatenevo](https://github.com/beatenevo), [@ctxloop](https://github.com/ctxloop), [@Fengzdadi](https://github.com/Fengzdadi), [@frf12](https://github.com/frf12), [@guamiao](https://github.com/guamiao), [@happy-v587](https://github.com/happy-v587), [@hidb4ai](https://github.com/hidb4ai), [@jackie-cqz](https://github.com/jackie-cqz), [@jasper-yl](https://github.com/jasper-yl), [@Junkrat77](https://github.com/Junkrat77), [@knqiufan](https://github.com/knqiufan), [@Lkx-JY](https://github.com/Lkx-JY), [@NeverENG](https://github.com/NeverENG), [@PsiACE](https://github.com/PsiACE), [@sunlight798](https://github.com/sunlight798), [@wycocoyu](https://github.com/wycocoyu), [@xixi-box](https://github.com/xixi-box), [@zhanghuidinah](https://github.com/zhanghuidinah), [@Zxf-xufeng](https://github.com/Zxf-xufeng)。

## What's Changed
* feat(desktop): replace the Desktop experience by @PsiACE in https://github.com/oceanbase/powercontext/pull/2730
* feat(knowledge-base): establish the parser contract and evaluation baseline by @beatenevo in https://github.com/oceanbase/powercontext/pull/2880
* test(dsh): verify pet memory in the embedded Desktop Dashboard by @knqiufan in https://github.com/oceanbase/powercontext/pull/2907
* feat(dashboard): show passive artifact processing status by @Zxf-xufeng in https://github.com/oceanbase/powercontext/pull/2725
* fix(transport): refuse IPv4-mapped IPv6 as loopback on every Python version by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/2867
* feat(dsh): let the gateway own prompt-time context by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/2873
* fix(opencode): skip the activation probe when the plugin is not configured by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/2898
* fix(inference): record only the settings the provider adapter sends in receipts by @ctxloop in https://github.com/oceanbase/powercontext/pull/2896
* feat(cli): add setup --remove to undo one agent's setup by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/2889
* fix(tests): validate supervisor owner kinds by @guamiao in https://github.com/oceanbase/powercontext/pull/2913
* feat(evaluation): report LoCoMo-Plus refusal outcomes by @Lkx-JY in https://github.com/oceanbase/powercontext/pull/2927
* docs(hermes): mark title and compression requests as internal turns by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/2930
* fix(integrations): read the setup-saved credential in the OpenCode and Pi plugins by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/2931
* ci: guide and enforce internal Linux runner routing by @frf12 in https://github.com/oceanbase/powercontext/pull/2941
* feat(pc-mate): add proposal-only, approval-gated community case maintainer by @AlexStocks in https://github.com/oceanbase/powercontext/pull/2921
* Restore copy and provenance in Desktop memory details by @xixi-box in https://github.com/oceanbase/powercontext/pull/2958
* docs(governance): define module ownership and issue/PR collaboration by @hidb4ai in https://github.com/oceanbase/powercontext/pull/2942
* docs(ci): explain automatic downloads and infrastructure requests by @frf12 in https://github.com/oceanbase/powercontext/pull/2989
* fix(ci): classify runner guidance as preflight-only inputs by @frf12 in https://github.com/oceanbase/powercontext/pull/2990
* build(desktop): align macOS minimum system version with frontend build target by @knqiufan in https://github.com/oceanbase/powercontext/pull/2959
* fix(desktop): clarify Home activity and scope statistics by @knqiufan in https://github.com/oceanbase/powercontext/pull/2955
* fix(website): bundle fonts for offline builds by @frf12 in https://github.com/oceanbase/powercontext/pull/2969
* fix(service): ignore ephemeral st_dev in persisted env-file identity by @wycocoyu in https://github.com/oceanbase/powercontext/pull/2939
* feat(review): enable automatic approval of generated candidates per Scope by @Zxf-xufeng in https://github.com/oceanbase/powercontext/pull/2936
* test(gateway): add real process fixture by @NeverENG in https://github.com/oceanbase/powercontext/pull/2904
* feat(opencode): send the Session Scope to the gateway provider by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/2903
* refactor(integrations): generate the recall query bound from integrations/lifecycle by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/2860
* fix(website): repair homepage animation and link interactions by @frf12 in https://github.com/oceanbase/powercontext/pull/2701
* fix(dsh): document the strict-mode switch for custom Responses providers by @jasper-yl in https://github.com/oceanbase/powercontext/pull/2998
* fix(ci): restore preflight after website test dependency changes by @frf12 in https://github.com/oceanbase/powercontext/pull/3005
* fix(runtime): add hysteresis to background discovery degradation by @PsiACE in https://github.com/oceanbase/powercontext/pull/2983
* docs(blog): publish XiaoZhi desktop pet integration article by @beatenevo in https://github.com/oceanbase/powercontext/pull/2902
* docs(blog): add post on maintaining context for a context project by @PsiACE in https://github.com/oceanbase/powercontext/pull/3004
* feat(website): add bilingual contributor profiles and shareable cards by @zhanghuidinah in https://github.com/oceanbase/powercontext/pull/2997
* fix(desktop): keep window controls and Memory details usable in compact windows by @knqiufan in https://github.com/oceanbase/powercontext/pull/2957
* feat(desktop): add per-connection CA trust by @jackie-cqz in https://github.com/oceanbase/powercontext/pull/2964
* feat(langchain): bind the Server's MCP tools non-strict on the Responses API by @jasper-yl in https://github.com/oceanbase/powercontext/pull/3002
* fix(onboarding): complete Agent and team storage installation guidance by @frf12 in https://github.com/oceanbase/powercontext/pull/2995
* feat(desktop): open Desktop at login by @PsiACE in https://github.com/oceanbase/powercontext/pull/2978
* fix(ci): recover pnpm timeouts and isolate gateway processes by @frf12 in https://github.com/oceanbase/powercontext/pull/3018
* fix(migrations): omit native storage defaults from shared MySQL DDL by @Zxf-xufeng in https://github.com/oceanbase/powercontext/pull/3010
* feat(website): redesign contributor seals, dual-theme cards, and 3D deck by @AsperforMias in https://github.com/oceanbase/powercontext/pull/3028
* fix(ci): report upgrade policy failures in preflight by @sunlight798 in https://github.com/oceanbase/powercontext/pull/2905
* fix(pc-mate): deliver Feishu replies visibly and accept flattened mentions by @AlexStocks in https://github.com/oceanbase/powercontext/pull/2981
* fix(website): align contributor role labels with governance by @hidb4ai in https://github.com/oceanbase/powercontext/pull/3036
* fix(pc-mate): name the triage mode values the config accepts by @AlexStocks in https://github.com/oceanbase/powercontext/pull/3037
* feat(docker): default server images to embedded seekdb by @frf12 in https://github.com/oceanbase/powercontext/pull/3012
* fix(access): preserve pending Profile owner and list corrupt recovery intents by @ctxloop in https://github.com/oceanbase/powercontext/pull/3007
* fix(server): return redacted 503 for invalid inference output by @PsiACE in https://github.com/oceanbase/powercontext/pull/2982
* fix(runtime): isolate spawned artifact worker waits by @xixi-box in https://github.com/oceanbase/powercontext/pull/2962
* feat(plugins): let a plugin keep development files out of its versions with .pluginignore by @jasper-yl in https://github.com/oceanbase/powercontext/pull/3015
* refactor(pi): import the recall query bound from recall-query.ts by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/3023
* docs(opencode): keep the Gateway path's OpenCode turns and tools in one Scope by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/3024
* fix(ops): verify managed Server archives once by @PsiACE in https://github.com/oceanbase/powercontext/pull/3030
* feat(desktop): notify when the active service goes offline by @PsiACE in https://github.com/oceanbase/powercontext/pull/3033
* docs: default agent installation to embedded seekdb by @frf12 in https://github.com/oceanbase/powercontext/pull/3049
* ci(docker): allow 180 seconds for server startup by @frf12 in https://github.com/oceanbase/powercontext/pull/3051
* fix(deps): avoid incompatible FastAPI telemetry dependencies by @frf12 in https://github.com/oceanbase/powercontext/pull/3053
* fix(server): release retained request errors and preserve timeout evidence by @frf12 in https://github.com/oceanbase/powercontext/pull/3054
* test(desktop): streamline form fixtures and restore globals by @frf12 in https://github.com/oceanbase/powercontext/pull/3055
* feat(pc-mate): send a reply once, configure the intents and open a pull request for the work by @AlexStocks in https://github.com/oceanbase/powercontext/pull/3042
* fix(api): declare 409 for artifact replacement by @frf12 in https://github.com/oceanbase/powercontext/pull/2553
* Install and configure PowerContext for Antigravity by @xixi-box in https://github.com/oceanbase/powercontext/pull/2872
* feat(dsh): register the gateway as a model route and switch the plugin per session by @jasper-yl in https://github.com/oceanbase/powercontext/pull/3020
* revert: remove Antigravity integration from PR #2872 by @hidb4ai in https://github.com/oceanbase/powercontext/pull/3058
* fix(gateway): preserve legacy behavior with explicit compatibility warnings by @NeverENG in https://github.com/oceanbase/powercontext/pull/2925
* feat(gateway): disambiguate follow-up recall queries by @happy-v587 in https://github.com/oceanbase/powercontext/pull/2888
* fix(topic-memory): name a recoverable rejection only when the final attempt hit it by @Fengzdadi in https://github.com/oceanbase/powercontext/pull/2897
* fix(desktop): protect Memory drafts during service switches by @xixi-box in https://github.com/oceanbase/powercontext/pull/2954
* fix(desktop): recover invalid connection context by @jackie-cqz in https://github.com/oceanbase/powercontext/pull/2963
* fix(pc-mate): close the restart, worktree and operator gaps, and report failures truthfully by @AlexStocks in https://github.com/oceanbase/powercontext/pull/3059
* docs(website): shorten homepage CTA label to Quickstart by @xixi-box in https://github.com/oceanbase/powercontext/pull/3031
* perf(recall): queue prepared-context recall token accounting by @Junkrat77 in https://github.com/oceanbase/powercontext/pull/2844


**Full Changelog**: https://github.com/oceanbase/powercontext/compare/powercontext-v1.6.1...powercontext-v1.6.2
