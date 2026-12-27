# PowerContext v1.6.2

## English

PowerContext v1.6.2 introduces PC-Mate, an independently deployed maintainer agent that connects GitHub and Feishu conversations to repository work: assess requests, consult evidence and memory, implement accepted tasks in isolated Git worktrees, and open pull requests when explicitly enabled. This release also improves Gateway recall, Desktop and processing reliability.

- Introduce PC-Mate, an always-on repository maintainer agent. It groups related GitHub or Feishu messages, distinguishes questions, bug reports and feature requests, and reads repository instructions, documentation and PowerContext evidence before responding. Accepted implementation tasks run in their own Git worktrees; questions and replies continue the same work item. PC-Mate is an independent Rust program deployed separately from the Python Server and remains under community review. ([#2921](https://github.com/oceanbase/powercontext/pull/2921), [#2981](https://github.com/oceanbase/powercontext/pull/2981))

- Connect implementation to review and reusable memory: when explicitly configured, PC-Mate commits and pushes completed work, opens a pull request, invites reviewers and follows up on feedback. It records implementation lessons through the public PowerContext Memory API and recalls them in later work. The default observe mode sends no replies or external writes; GitHub issue, comment and label writes require approval of the exact text. PC-Mate never merges or approves its own PR, and resolving a problem requires an explicit confirmation with evidence. ([#3042](https://github.com/oceanbase/powercontext/pull/3042), [#3059](https://github.com/oceanbase/powercontext/pull/3059))

- Add opt-in follow-up recall disambiguation for API upstreams with PC_GATEWAY_CONTEXT_DISAMBIGUATION=on (default off). Eligible turns may add one model call. Queue prepared-context recall token accounting and retain explicit compatibility warnings for legacy Gateway behavior. ([#2888](https://github.com/oceanbase/powercontext/pull/2888), [#2844](https://github.com/oceanbase/powercontext/pull/2844), [#2925](https://github.com/oceanbase/powercontext/pull/2925))

- Route OpenCode sessions to their exact Scope and register the Gateway as a DSH model route with per-session switching. Read setup-saved credentials in OpenCode and Pi, and add setup --remove to undo one Agent integration. ([#2903](https://github.com/oceanbase/powercontext/pull/2903), [#3020](https://github.com/oceanbase/powercontext/pull/3020), [#2931](https://github.com/oceanbase/powercontext/pull/2931), [#2889](https://github.com/oceanbase/powercontext/pull/2889))

- Allow per-Scope automatic approval of generated Experience and Skill candidates, recording the reviewer while retaining existing proposal read paths. Enabling this setting publishes without human review; Skill export, installation and execution remain explicit operations. ([#2936](https://github.com/oceanbase/powercontext/pull/2936))

- Update Desktop navigation, Memory editing and service visibility. Add per-connection CA trust, open-at-login settings and offline notifications, and improve recovery after invalid connections or Scope access changes. Desktop installer signing and installed-platform qualification remain separate release gates. ([#2730](https://github.com/oceanbase/powercontext/pull/2730), [#2964](https://github.com/oceanbase/powercontext/pull/2964), [#2978](https://github.com/oceanbase/powercontext/pull/2978), [#3033](https://github.com/oceanbase/powercontext/pull/3033), [#2963](https://github.com/oceanbase/powercontext/pull/2963))

- Default Server Docker images and Agent installation guidance to embedded seekDB. Improve team installation guidance and managed archive verification. Existing databases still require explicit compatibility checks and offline maintenance; a changed installation default does not migrate data. ([#3012](https://github.com/oceanbase/powercontext/pull/3012), [#3049](https://github.com/oceanbase/powercontext/pull/3049), [#2995](https://github.com/oceanbase/powercontext/pull/2995), [#3030](https://github.com/oceanbase/powercontext/pull/3030))

- Improve spawned worker isolation, background discovery stability and final-attempt Topic Memory rejection reporting. Return redacted 503 responses for invalid inference output, release retained request errors, preserve timeout evidence and recover pending Profile ownership safely. ([#2962](https://github.com/oceanbase/powercontext/pull/2962), [#2983](https://github.com/oceanbase/powercontext/pull/2983), [#2897](https://github.com/oceanbase/powercontext/pull/2897), [#2982](https://github.com/oceanbase/powercontext/pull/2982), [#3054](https://github.com/oceanbase/powercontext/pull/3054), [#3007](https://github.com/oceanbase/powercontext/pull/3007))

- Add .pluginignore for directory plugin packaging and establish the knowledge-base parser contract and evaluation baseline. ([#3015](https://github.com/oceanbase/powercontext/pull/3015), [#2880](https://github.com/oceanbase/powercontext/pull/2880))

- Upgrade Server, Gateway, SDK, CLI and integrations together. This release adds no schema revision: SQLite and MySQL-family managed schema heads remain v1_6_0, with frozen migration resources unchanged. Development databases and plans created with unpublished migrations must be rebuilt. Native migration DDL omits backend-specific storage defaults. Publication requires installed-artifact upgrade acceptance for the declared twelve 1.3.0 source/backend/configuration cases; release preparation does not establish that acceptance. ([#3010](https://github.com/oceanbase/powercontext/pull/3010))

```bash
uv tool install --force "powercontext[cli,server]==1.6.2"
```

### Contributors

Thank you to the authors and human co-authors of commits and merged pull requests included since v1.6.1 (through preparation baseline `68b0eded`): [@AlexStocks](https://github.com/AlexStocks), [@AsperforMias](https://github.com/AsperforMias), [@baitian0213](https://github.com/baitian0213), [@beatenevo](https://github.com/beatenevo), [@ctxloop](https://github.com/ctxloop), [@Fengzdadi](https://github.com/Fengzdadi), [@frf12](https://github.com/frf12), [@guamiao](https://github.com/guamiao), [@happy-v587](https://github.com/happy-v587), [@hidb4ai](https://github.com/hidb4ai), [@jackie-cqz](https://github.com/jackie-cqz), [@jasper-yl](https://github.com/jasper-yl), [@Junkrat77](https://github.com/Junkrat77), [@knqiufan](https://github.com/knqiufan), [@Lkx-JY](https://github.com/Lkx-JY), [@NeverENG](https://github.com/NeverENG), [@PsiACE](https://github.com/PsiACE), [@sunlight798](https://github.com/sunlight798), [@wycocoyu](https://github.com/wycocoyu), [@xixi-box](https://github.com/xixi-box), [@zhanghuidinah](https://github.com/zhanghuidinah), [@Zxf-xufeng](https://github.com/Zxf-xufeng).

[Full changelog](https://github.com/oceanbase/powercontext/compare/powercontext-v1.6.1...powercontext-v1.6.2)

## 中文

PowerContext v1.6.2 引入 PC-Mate：独立部署的维护者 Agent，将 GitHub 与飞书中的讨论衔接到仓库工作，识别请求、检索证据与记忆，在隔离的 Git worktree 中处理已接受的任务，并在显式启用后提交 PR。本次还改进 Gateway 召回、Desktop 与处理可靠性。

- 引入常驻仓库维护者 Agent PC-Mate。它汇总 GitHub 或飞书中的相关消息，区分问答、缺陷报告和功能请求，结合仓库规范、文档与 PowerContext 证据作出响应。已接受的实现任务在各自的 Git worktree 中执行，遇到问题可追问，并在同一工作项中继续。PC-Mate 是独立于 Python Server 部署的 Rust 程序，目前处于社区评审阶段。 ([#2921](https://github.com/oceanbase/powercontext/pull/2921), [#2981](https://github.com/oceanbase/powercontext/pull/2981))

- 打通实现、评审与经验复用：显式配置后，PC-Mate 可提交和推送已完成的工作、创建 PR、邀请评审并跟进反馈；通过 PowerContext 公共 Memory API 记录实现经验，供后续任务检索。默认 observe 模式不回复、不向外部写入；GitHub Issue、评论和标签写入需审批准确文本。PC-Mate 不合并、不自批 PR，问题解决需由人工携带证据明确确认。 ([#3042](https://github.com/oceanbase/powercontext/pull/3042), [#3059](https://github.com/oceanbase/powercontext/pull/3059))

- 为 API 上游提供可选的追问召回消歧，通过 PC_GATEWAY_CONTEXT_DISAMBIGUATION=on 开启（默认关闭）；符合条件的轮次可能增加一次模型调用。将 prepared-context 召回 token 记账移入队列，并为 Gateway 旧版兼容行为保留明确警告。 ([#2888](https://github.com/oceanbase/powercontext/pull/2888), [#2844](https://github.com/oceanbase/powercontext/pull/2844), [#2925](https://github.com/oceanbase/powercontext/pull/2925))

- 将 OpenCode 会话路由到对应的精确 Scope，在 DSH 中将 Gateway 注册为模型路由并支持按会话切换。OpenCode 和 Pi 可读取 setup 保存的凭证，新增 setup --remove 用于移除单个 Agent 的集成配置。 ([#2903](https://github.com/oceanbase/powercontext/pull/2903), [#3020](https://github.com/oceanbase/powercontext/pull/3020), [#2931](https://github.com/oceanbase/powercontext/pull/2931), [#2889](https://github.com/oceanbase/powercontext/pull/2889))

- 支持按 Scope 自动审批生成的 Experience 和 Skill 候选，记录审批者并保留既有提案的读取路径。开启后将不经人工审阅直接发布；Skill 导出、安装和执行仍需显式操作。 ([#2936](https://github.com/oceanbase/powercontext/pull/2936))

- 更新 Desktop 导航、Memory 编辑和服务状态展示。新增按连接配置 CA 信任、登录时启动设置和离线通知，改善无效连接或 Scope 权限变化后的恢复。Desktop 安装包签名与安装平台验收仍是独立发布门禁。 ([#2730](https://github.com/oceanbase/powercontext/pull/2730), [#2964](https://github.com/oceanbase/powercontext/pull/2964), [#2978](https://github.com/oceanbase/powercontext/pull/2978), [#3033](https://github.com/oceanbase/powercontext/pull/3033), [#2963](https://github.com/oceanbase/powercontext/pull/2963))

- Server Docker 镜像和 Agent 安装指引默认使用嵌入式 seekDB。完善团队安装指引和托管归档校验。已有数据库仍需显式兼容性检查和离线维护；安装默认值变化不会迁移数据。 ([#3012](https://github.com/oceanbase/powercontext/pull/3012), [#3049](https://github.com/oceanbase/powercontext/pull/3049), [#2995](https://github.com/oceanbase/powercontext/pull/2995), [#3030](https://github.com/oceanbase/powercontext/pull/3030))

- 改进派生 Worker 隔离、后台发现稳定性以及 Topic Memory 最后一次尝试的拒绝原因报告。对无效推理输出返回脱敏的 503 响应，释放被保留的请求错误、保留超时证据，并安全恢复待处理的 Profile 所有权。 ([#2962](https://github.com/oceanbase/powercontext/pull/2962), [#2983](https://github.com/oceanbase/powercontext/pull/2983), [#2897](https://github.com/oceanbase/powercontext/pull/2897), [#2982](https://github.com/oceanbase/powercontext/pull/2982), [#3054](https://github.com/oceanbase/powercontext/pull/3054), [#3007](https://github.com/oceanbase/powercontext/pull/3007))

- 新增 .pluginignore 用于目录插件打包，并建立知识库解析器契约和评测基线。 ([#3015](https://github.com/oceanbase/powercontext/pull/3015), [#2880](https://github.com/oceanbase/powercontext/pull/2880))

- Server、Gateway、SDK、CLI 与集成需协调升级。本版本不新增 schema revision：SQLite 与 MySQL 系列后端的托管 schema head 均保持 v1_6_0，冻结迁移资源保持不变。使用未发布迁移创建的开发数据库和维护计划必须重建。原生迁移 DDL 不再携带后端特有的存储默认值。正式发布需通过声明的十二个 1.3.0 源版本、后端与配置组合的安装产物升级验收；发布准备本身不代表已经通过该验收。 ([#3010](https://github.com/oceanbase/powercontext/pull/3010))

```bash
uv tool install --force "powercontext[cli,server]==1.6.2"
```

### 贡献者

感谢自 v1.6.1 以来已纳入本次发布的提交、已合并 PR 的作者及人工共同作者（截至发布准备基线 `68b0eded`）：[@AlexStocks](https://github.com/AlexStocks), [@AsperforMias](https://github.com/AsperforMias), [@baitian0213](https://github.com/baitian0213), [@beatenevo](https://github.com/beatenevo), [@ctxloop](https://github.com/ctxloop), [@Fengzdadi](https://github.com/Fengzdadi), [@frf12](https://github.com/frf12), [@guamiao](https://github.com/guamiao), [@happy-v587](https://github.com/happy-v587), [@hidb4ai](https://github.com/hidb4ai), [@jackie-cqz](https://github.com/jackie-cqz), [@jasper-yl](https://github.com/jasper-yl), [@Junkrat77](https://github.com/Junkrat77), [@knqiufan](https://github.com/knqiufan), [@Lkx-JY](https://github.com/Lkx-JY), [@NeverENG](https://github.com/NeverENG), [@PsiACE](https://github.com/PsiACE), [@sunlight798](https://github.com/sunlight798), [@wycocoyu](https://github.com/wycocoyu), [@xixi-box](https://github.com/xixi-box), [@zhanghuidinah](https://github.com/zhanghuidinah), [@Zxf-xufeng](https://github.com/Zxf-xufeng)。

[完整变更](https://github.com/oceanbase/powercontext/compare/powercontext-v1.6.1...powercontext-v1.6.2)
