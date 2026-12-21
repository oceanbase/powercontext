# PowerContext v1.6.4

## English

PowerContext v1.6.4 introduces distributed background processing for OceanBase deployments. Multiple processes can share work across Scopes through a database or Redis queue. One Gateway can route requests to multiple API providers and subscription channels. Bind a workspace to a Scope once to share project memories across Codex, Claude Code and DSH. In Desktop, you can edit or forget individual Atomic Memories. Existing managed databases require an offline migration, even with the default in-memory queue.

### Distributed background processing

- OceanBase deployments can set POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE to database or redis to share work across background processes. The default is memory. Stop all background processes before switching and restart them with the same setting. Worker limits apply per process. Redis requires the redis extra and POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_REDIS_URL. SQLite and embedded seekDB remain single-process deployments. ([#3268](https://github.com/oceanbase/powercontext/pull/3268), [#3374](https://github.com/oceanbase/powercontext/pull/3374), [#3387](https://github.com/oceanbase/powercontext/pull/3387))

- Each background process claims pending work on the Scope’s processing intent before starting a Worker. The leader can requeue work from these records if a queue message is lost. Retry delays survive restarts and leadership changes. An accepted Dream request can lift a Source window block early while preserving the delay for any unresolved failure. ([#3268](https://github.com/oceanbase/powercontext/pull/3268), [#3359](https://github.com/oceanbase/powercontext/pull/3359), [#3360](https://github.com/oceanbase/powercontext/pull/3360))

### Gateway routing and streaming

- Configure API-key providers and subscriptions in PC_GATEWAY_CHANNELS or PC_GATEWAY_CHANNELS_FILE. Select a channel with the X-PowerContext-Channel header or a channel/model ID. For each upstream model in a named channel, you can set an output token ceiling. Requests that explicitly exceed it receive HTTP 400 before forwarding. ([#3009](https://github.com/oceanbase/powercontext/pull/3009), [#3356](https://github.com/oceanbase/powercontext/pull/3356))

- Use GET /gateway/v1/models to discover models. A compatible single API-key upstream can supply its model list. Subscription channels advertise configured model IDs and aliases. Run pc-gateway subscription-status to check each subscription’s local credentials. Neither the configured list nor the local check confirms account access or quota. ([#3181](https://github.com/oceanbase/powercontext/pull/3181), [#3369](https://github.com/oceanbase/powercontext/pull/3369), [#3372](https://github.com/oceanbase/powercontext/pull/3372))

- With access control and inference protection both disabled, Core advertises the independent routing capability at Gateway startup. Eligible routes with a local upstream configuration then forward model requests without per-request Core checks. Required target binding and protected deployments retain both checks. Drain and restart the Gateway when changing policy, identity or upstream configuration. ([#3267](https://github.com/oceanbase/powercontext/pull/3267))

- Independent routes stream Chat Completions and Responses for API-key channels and Kimi, Copilot and Grok subscriptions. Qwen streams Chat Completions only and Codex streams Responses only. Tool continuations can reuse the same turn’s recalled context. Eligible Codex continuations send only new input over a reused upstream WebSocket when the history matches. ([#3267](https://github.com/oceanbase/powercontext/pull/3267), [#3364](https://github.com/oceanbase/powercontext/pull/3364))

- Set PC_GATEWAY_INJECTION=conversations to inject context only into eligible requests with a conversation ID. Injection remains off by default for standalone HTTP deployments. On independent routes, optional capture saves completed turns asynchronously in conversation order. A full queue or process crash can lose unsaved turns. ([#3306](https://github.com/oceanbase/powercontext/pull/3306), [#3267](https://github.com/oceanbase/powercontext/pull/3267))

- Chat usage accounting now preserves provider-reported cache hits. ([#3202](https://github.com/oceanbase/powercontext/pull/3202))

### Shared project memories across agents

- If your Scope ID is project-alpha, run powercontext scope binding set project-alpha --cwd . from the checkout to share the binding across supported hosts. A linked Git worktree inherits the main checkout’s binding unless you bind it separately. Clearing the shared binding affects all hosts. Hosts with older, host-specific bindings may fall back to them. ([#2988](https://github.com/oceanbase/powercontext/pull/2988))

### Desktop memory management

- Desktop checks the connected Server’s protocol, capabilities and identity to determine which actions are available. On supported connections, edit an Atomic Memory to create a new revision or forget it to exclude it from active recall while retaining revision history. ([#3155](https://github.com/oceanbase/powercontext/pull/3155), [#3158](https://github.com/oceanbase/powercontext/pull/3158))

### Other improvements

- The knowledge-base plugin imports HTML and groups Markdown and HTML chunks by heading. Retrieval can include related passages from the same document revision by default. Link expansion is optional. Before using link expansion or path filters on older documents missing an index, review manual edits and reprocess those documents. The standalone XLSX parser does not enable workbook uploads or directory imports. ([#2832](https://github.com/oceanbase/powercontext/pull/2832), [#2943](https://github.com/oceanbase/powercontext/pull/2943), [#2994](https://github.com/oceanbase/powercontext/pull/2994))

- Use DSH_HOME and --profile to set up a specific DSH profile. Codex and Antigravity can retry one transient, read-only Scope lookup within the hook deadline. Codex explains why a Scope check denied a tool call. Repeated OpenClaw setup restarts the OpenClaw Gateway when it replaces the active plugin with changed code. ([#2968](https://github.com/oceanbase/powercontext/pull/2968), [#3243](https://github.com/oceanbase/powercontext/pull/3243), [#3255](https://github.com/oceanbase/powercontext/pull/3255), [#3244](https://github.com/oceanbase/powercontext/pull/3244), [#3315](https://github.com/oceanbase/powercontext/pull/3315))

- The Server reuses a completed data audit within a single startup. Scope subtree queries load only the selected descriptors. Read-only seekDB maintenance can inspect absent or empty targets without creating a lock file. ([#3173](https://github.com/oceanbase/powercontext/pull/3173), [#3126](https://github.com/oceanbase/powercontext/pull/3126), [#3130](https://github.com/oceanbase/powercontext/pull/3130))

### Upgrading

- Upgrade Server, Gateway, SDK, CLI and integrations together. The managed schema advances from v1_6_3 to v1_6_4 on SQLite, seekDB and OceanBase. It adds claim_token, claim_expires_at, last_report and report_generation to pc_artifact_processing_intents and creates the empty pc_artifact_processing_queue table for the optional database queue. Rebuild development databases and plans created with the unpublished 000 revision. ([#3268](https://github.com/oceanbase/powercontext/pull/3268), [#3374](https://github.com/oceanbase/powercontext/pull/3374))

- For eligible existing databases, stop all writers and back up the database and its maintenance evidence directory together. For SQLite, save the adjacent .pc-migration-state directory or your configured --evidence-dir separately because --backup auto omits it. Run powercontext server db-migrate offline in plan, apply and verify order before restarting. To roll back, restore both backups together and verify with the previous Server. Knowledge-base deployments should also back up the plugin database and snapshot directory.

- Upgrade support applies only to source versions, installed artifacts, backends and configurations that pass full Server acceptance. The twelve release cases start from 1.3.0 and do not certify every intervening release. Databases retaining legacy Artifact plugin registrations or data, or Source write plugin registrations, still have no supported in-place upgrade path.

```bash
uv tool install --force "powercontext[cli,server]==1.6.4"
```

### Contributors

Thank you to the 26 authors and co-authors of commits and merged pull requests between v1.6.3 and `f6c83f73`.

[@Aias00](https://github.com/Aias00), [@AsperforMias](https://github.com/AsperforMias), [@beatenevo](https://github.com/beatenevo), [@CAICAIIs](https://github.com/CAICAIIs), [@CX33071](https://github.com/CX33071), [@egg666rafa](https://github.com/egg666rafa), [@Fengzdadi](https://github.com/Fengzdadi), [@frf12](https://github.com/frf12), [@happy-v587](https://github.com/happy-v587), [@hidb4ai](https://github.com/hidb4ai), [@hireview001](https://github.com/hireview001), [@jasondeng1997](https://github.com/jasondeng1997), [@jasper-yl](https://github.com/jasper-yl), [@Jking798](https://github.com/Jking798), [@Junkrat77](https://github.com/Junkrat77), [@knqiufan](https://github.com/knqiufan), [@Linux2010](https://github.com/Linux2010), [@lizining1231](https://github.com/lizining1231), [@Lumea-art](https://github.com/Lumea-art), [@sunlight798](https://github.com/sunlight798), [@wycocoyu](https://github.com/wycocoyu), [@xixi-box](https://github.com/xixi-box), [@xxs588](https://github.com/xxs588), [@zhanghuidinah](https://github.com/zhanghuidinah), [@Zxf-xufeng](https://github.com/Zxf-xufeng), [@zzstar101](https://github.com/zzstar101).

[Full changelog](https://github.com/oceanbase/powercontext/compare/powercontext-v1.6.3...powercontext-v1.6.4)

## 中文

PowerContext v1.6.4 支持分布式后台处理。在 OceanBase 部署中，多个后台进程可通过数据库队列或 Redis 分担不同 Scope 的任务。一个 Gateway 可同时接入多个 API 服务商和订阅渠道。将工作区绑定到 Scope 后，Codex、Claude Code 和 DSH 就能共享同一份项目记忆。桌面端支持编辑或遗忘单条原子记忆。即使沿用默认内存队列，升级已有受管数据库时也需要先停写并迁移表结构。

### 分布式后台处理

- OceanBase 部署可将 POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE 设为 database 或 redis，让多个后台进程分担任务。默认值为 memory。切换前请停止所有后台进程，再用相同配置重启。Worker 并发上限按进程计算。使用 Redis 时需安装 redis 可选依赖并设置 POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_REDIS_URL。SQLite 和嵌入式 seekDB 仍采用单进程部署。 ([#3268](https://github.com/oceanbase/powercontext/pull/3268), [#3374](https://github.com/oceanbase/powercontext/pull/3374), [#3387](https://github.com/oceanbase/powercontext/pull/3387))

- 后台进程先在 Scope 的处理记录上认领任务，再启动 Worker。若队列消息丢失，调度进程可根据记录将任务重新入队。重启或调度进程切换后，失败任务仍按原计划等待重试。受理 Dream 请求后，可提前解除对应的 Source 窗口阻塞，已有的失败重试间隔仍然生效。 ([#3268](https://github.com/oceanbase/powercontext/pull/3268), [#3359](https://github.com/oceanbase/powercontext/pull/3359), [#3360](https://github.com/oceanbase/powercontext/pull/3360))

### Gateway 多渠道路由与流式响应

- 通过 PC_GATEWAY_CHANNELS 或 PC_GATEWAY_CHANNELS_FILE 配置多个 API Key 服务商和订阅渠道。使用 X-PowerContext-Channel 请求头或 channel/model 形式的模型 ID 选择渠道。可为命名渠道中的各个上游模型设置输出 token 上限。若请求显式指定的值超限，Gateway 会在转发前返回 HTTP 400。 ([#3009](https://github.com/oceanbase/powercontext/pull/3009), [#3356](https://github.com/oceanbase/powercontext/pull/3356))

- 通过 GET /gateway/v1/models 发现模型。兼容的单一 API Key 上游可提供模型列表，订阅渠道则展示已配置的模型 ID 和别名。运行 pc-gateway subscription-status 可逐个检查订阅渠道的本地凭据。订阅模型列表和本地检查均无法确认账号权限或剩余额度。 ([#3181](https://github.com/oceanbase/powercontext/pull/3181), [#3369](https://github.com/oceanbase/powercontext/pull/3369), [#3372](https://github.com/oceanbase/powercontext/pull/3372))

- 当访问控制和推理保护均已关闭时，Core 会在 Gateway 启动时声明支持独立路由。符合条件且已在本地配置上游的路由可直接转发模型请求，无需逐次调用 Core 检查。启用强制目标绑定或保护的部署继续执行两阶段检查。修改策略、身份或上游配置时，请先排空请求并重启 Gateway。 ([#3267](https://github.com/oceanbase/powercontext/pull/3267))

- 独立路由支持 API Key 渠道和 Kimi、Copilot、Grok 订阅实时转发 Chat Completions 与 Responses 流式回复。Qwen 订阅仅支持 Chat Completions，Codex 订阅仅支持 Responses。同一轮中的工具调用可复用已召回的上下文。历史记录匹配时，符合条件的 Codex 续写请求可复用上游 WebSocket，只发送新增输入。 ([#3267](https://github.com/oceanbase/powercontext/pull/3267), [#3364](https://github.com/oceanbase/powercontext/pull/3364))

- 设置 PC_GATEWAY_INJECTION=conversations，仅对带会话 ID 且符合条件的请求注入上下文。独立部署并通过 HTTP 连接 Core 时，默认仍关闭注入。独立路由开启对话采集后，会按会话顺序异步保存已完成的回合。队列满或进程异常退出时，尚未保存的回合可能丢失。 ([#3306](https://github.com/oceanbase/powercontext/pull/3306), [#3267](https://github.com/oceanbase/powercontext/pull/3267))

- Chat 用量统计保留服务商返回的缓存命中 token 数。 ([#3202](https://github.com/oceanbase/powercontext/pull/3202))

### Agent 共享项目记忆

- 假设 Scope ID 为 project-alpha，在工作区内运行 powercontext scope binding set project-alpha --cwd . 即可让支持该功能的宿主共用该绑定。未单独绑定的 Git worktree 会沿用主工作区的绑定。清除共享绑定会影响所有宿主，仍保留旧绑定的宿主可能重新使用各自的绑定。 ([#2988](https://github.com/oceanbase/powercontext/pull/2988))

### 桌面端记忆管理

- Desktop 根据所连 Server 的协议、能力和身份确定可用操作。连接支持时，可编辑原子记忆并生成新版本，也可遗忘该条记忆，使其退出日常召回，同时保留历史版本。 ([#3155](https://github.com/oceanbase/powercontext/pull/3155), [#3158](https://github.com/oceanbase/powercontext/pull/3158))

### 其他改进

- 知识库插件支持导入 HTML，并按标题组织 Markdown 和 HTML 分块。默认检索可补充同一文档版本其他章节的相关段落，可按需开启链接展开。旧文档若缺少文档索引，请先核对人工修改并重新处理，再使用链接展开或路径筛选。新增的 XLSX 独立解析器尚未接入工作簿上传或目录导入。 ([#2832](https://github.com/oceanbase/powercontext/pull/2832), [#2943](https://github.com/oceanbase/powercontext/pull/2943), [#2994](https://github.com/oceanbase/powercontext/pull/2994))

- 用 DSH_HOME 和 --profile 指定 DSH 插件的安装主目录和目标 profile。Codex 和 Antigravity 在只读 Scope 查询遇到暂时性故障时，可在 Hook 时限内重试一次。Codex 会说明 Scope 检查拒绝工具调用的原因。再次运行 OpenClaw 安装命令时，若替换了正在使用的插件且代码有变更，会重启 OpenClaw Gateway。 ([#2968](https://github.com/oceanbase/powercontext/pull/2968), [#3243](https://github.com/oceanbase/powercontext/pull/3243), [#3255](https://github.com/oceanbase/powercontext/pull/3255), [#3244](https://github.com/oceanbase/powercontext/pull/3244), [#3315](https://github.com/oceanbase/powercontext/pull/3315))

- Server 在同一次启动中复用已完成的数据校验。查询 Scope 子树时只加载选中的描述信息。对不存在或为空的 seekDB 目标执行只读维护检查时，不再创建锁文件。 ([#3173](https://github.com/oceanbase/powercontext/pull/3173), [#3126](https://github.com/oceanbase/powercontext/pull/3126), [#3130](https://github.com/oceanbase/powercontext/pull/3130))

### 升级说明

- 请协调升级 Server、Gateway、SDK、CLI 和集成。SQLite、seekDB 和 OceanBase 的托管数据库版本从 v1_6_3 升至 v1_6_4。迁移为 pc_artifact_processing_intents 新增 claim_token、claim_expires_at、last_report 和 report_generation 四列，并为可选的数据库队列创建空表 pc_artifact_processing_queue。使用未发布的 000 版本创建的开发数据库和维护计划需重建。 ([#3268](https://github.com/oceanbase/powercontext/pull/3268), [#3374](https://github.com/oceanbase/powercontext/pull/3374))

- 对于符合升级条件的已有数据库，请停止所有写入，同时备份数据库和维护证据目录。SQLite 的 --backup auto 不包含维护证据，请单独保存数据库文件旁以 .pc-migration-state 结尾的目录或指定的 --evidence-dir。离线依次执行 powercontext server db-migrate 的 plan、apply 和 verify，验证通过后再重启。回滚时需成对恢复数据库与升级前的证据目录，再使用旧版 Server 验证。使用知识库时还需备份插件数据库和快照目录。

- 升级支持仅限通过完整 Server 验收的源版本、安装产物、后端和配置组合。发布验收的十二种组合均从 1.3.0 出发，无法据此确认所有中间版本的升级路径。仍保留旧版 Artifact 插件登记或数据、Source 写入插件登记的数据库，依然不支持原地升级。

```bash
uv tool install --force "powercontext[cli,server]==1.6.4"
```

### 贡献者

感谢从 v1.6.3 到 `f6c83f73` 期间的 26 位贡献者，包括提交记录的作者、共同作者及已合并 PR 的作者。

[@Aias00](https://github.com/Aias00), [@AsperforMias](https://github.com/AsperforMias), [@beatenevo](https://github.com/beatenevo), [@CAICAIIs](https://github.com/CAICAIIs), [@CX33071](https://github.com/CX33071), [@egg666rafa](https://github.com/egg666rafa), [@Fengzdadi](https://github.com/Fengzdadi), [@frf12](https://github.com/frf12), [@happy-v587](https://github.com/happy-v587), [@hidb4ai](https://github.com/hidb4ai), [@hireview001](https://github.com/hireview001), [@jasondeng1997](https://github.com/jasondeng1997), [@jasper-yl](https://github.com/jasper-yl), [@Jking798](https://github.com/Jking798), [@Junkrat77](https://github.com/Junkrat77), [@knqiufan](https://github.com/knqiufan), [@Linux2010](https://github.com/Linux2010), [@lizining1231](https://github.com/lizining1231), [@Lumea-art](https://github.com/Lumea-art), [@sunlight798](https://github.com/sunlight798), [@wycocoyu](https://github.com/wycocoyu), [@xixi-box](https://github.com/xixi-box), [@xxs588](https://github.com/xxs588), [@zhanghuidinah](https://github.com/zhanghuidinah), [@Zxf-xufeng](https://github.com/Zxf-xufeng), [@zzstar101](https://github.com/zzstar101)。

[完整变更](https://github.com/oceanbase/powercontext/compare/powercontext-v1.6.3...powercontext-v1.6.4)
