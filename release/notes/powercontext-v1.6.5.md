# PowerContext v1.6.5

## English

With PowerContext v1.6.5, you can enable vector search for existing memories and resume work while the Server computes their embeddings in the background. Atomic Memory search can report text relevance and vector similarity separately on request. You can create memory spaces and check Agent connections in Desktop, and use the OpenCode plugin with both 1.x and 2.x. Existing managed databases require an offline schema migration before startup.

### Vector search for existing memories

- On a single managed Server, configure embeddings and run db-migrate offline to prepare storage. After restart, the Server fills in missing vectors for Atomic Memory and Topic Memory while reads, full-text search and writes continue. Interrupted work resumes from the last committed batch. If you also add your first Generation model, enable embeddings first. Then add the Generation model and run db-migrate with --bundle processing. Changing or disabling an existing embedding profile and running multiple Server replicas are outside this workflow. ([#3287](https://github.com/oceanbase/powercontext/pull/3287))

- Check each memory type with GET /v1/capabilities?include_vector_backfill=true. Until that type passes verification, automatic recall uses full-text search and explicit vector or hybrid requests return HTTP 503 with vector_not_ready. Vector recall starts automatically once verification passes. ([#3287](https://github.com/oceanbase/powercontext/pull/3287))

- Set include_scores to true on POST /v1/atomic-memory/search to see scores.text.relevance and scores.vector.similarity for the channels that matched. The score field reports the fused ranking score before any reranking. In vector and hybrid modes, min_similarity filters vector matches only. It accepts values from 0 to 1 and defaults to 0.3. Without an embedding profile, these modes return HTTP 422 with artifact_search_not_supported. ([#3433](https://github.com/oceanbase/powercontext/pull/3433), [#3496](https://github.com/oceanbase/powercontext/pull/3496), [#3619](https://github.com/oceanbase/powercontext/pull/3619))

- When a query exceeds the embedding model’s input limit, context preparation and automatic search can still return text matches if full-text search has a positive weight. Requests that explicitly require vectors still report the error. ([#3517](https://github.com/oceanbase/powercontext/pull/3517))

### Desktop and Agent integrations

- Create and rename memory spaces on supported Desktop connections. With the required local resources, you can install and control a managed Server, inspect its runtime status and review diagnostics for the current session. ([#3157](https://github.com/oceanbase/powercontext/pull/3157), [#3045](https://github.com/oceanbase/powercontext/pull/3045), [#3156](https://github.com/oceanbase/powercontext/pull/3156))

- Desktop can detect the default Codex and MiniMax Code configurations even when the Server is offline. Copy setup instructions for the selected Agent. To verify recall, save a memory and look it up in a new session. ([#3332](https://github.com/oceanbase/powercontext/pull/3332), [#3333](https://github.com/oceanbase/powercontext/pull/3333))

- Update Desktop and Ops together. When you run an Agent health check, Desktop first verifies that the Server is reachable, then attempts MCP initialization with the credential configured for that Agent. It distinguishes authentication failures (HTTP 401) from access denials (HTTP 403). No tools are called. ([#3620](https://github.com/oceanbase/powercontext/pull/3620))

- The native plugin supports OpenCode 1.x from 1.18.21 and 2.x from 2.4.1. Run powercontext setup opencode again after moving from 1.x to 2.x. An open OpenCode 2 terminal picks up saved connection changes for /pc immediately. If you change the connection with powercontext config agent opencode, stop the background service so it reloads the change on restart. ([#3027](https://github.com/oceanbase/powercontext/pull/3027), [#3557](https://github.com/oceanbase/powercontext/pull/3557))

- Claude Code, Antigravity and WorkBuddy can turn off automatic recall for each prompt while retaining prompt capture and on-demand MCP tools. The Antigravity hook also restores matching quoted text and prefers the Server URL saved by setup over POWERCONTEXT_CLIENT_SERVER_URL. ([#3441](https://github.com/oceanbase/powercontext/pull/3441), [#3442](https://github.com/oceanbase/powercontext/pull/3442), [#3534](https://github.com/oceanbase/powercontext/pull/3534), [#3492](https://github.com/oceanbase/powercontext/pull/3492))

### Gateway sessions and deployment

- Optional Session Epoch coordination lets a trusted adapter reserve one execution at a time for a conversation, including compaction and summary requests. Each Epoch has its own context cache. Setup requires an authenticated Core Unix socket, a Gateway API key and the same token in POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN and PC_GATEWAY_STATE_TOKEN. The adapter must open an Epoch before sending model requests. ([#3454](https://github.com/oceanbase/powercontext/pull/3454))

- Epoch coordination disables early streaming, prefix extraction and optional context disambiguation. An interrupted request marked unknown requires explicit recovery. If Core restarts, restart the Gateway after Core is ready and have the adapter resolve the session again. ([#3454](https://github.com/oceanbase/powercontext/pull/3454))

- The new Gateway Dockerfile and Compose example run Core and Gateway in separate containers connected by a private Unix socket. Use matching image versions. If your registry only supplies Core, build the Gateway image locally. ([#3308](https://github.com/oceanbase/powercontext/pull/3308))

- Gateway reduces repeated JSON decoding and copying of Chat stream content. With context injection off, it skips the extra request snapshot. ([#3539](https://github.com/oceanbase/powercontext/pull/3539), [#3521](https://github.com/oceanbase/powercontext/pull/3521), [#3531](https://github.com/oceanbase/powercontext/pull/3531), [#3546](https://github.com/oceanbase/powercontext/pull/3546))

### Memory processing and diagnostics

- Context preparation can run independent reads in parallel. Memory processing reuses embeddings within a processing window and batches updates for new Sources. Set POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_GENERATION_CONCURRENCY to control parallel generation requests per Topic Memory Worker. The default is 1. ([#3264](https://github.com/oceanbase/powercontext/pull/3264), [#3265](https://github.com/oceanbase/powercontext/pull/3265))

- On OceanBase, set background.queue in Helm to database or redis to share work across background Pods. With the default memory queue, only the active supervisor runs Workers. The scheduler batches task discovery and queue reads. With POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE=true on Linux, eligible Workers can process up to 128 assignments each, up from eight. ([#3403](https://github.com/oceanbase/powercontext/pull/3403), [#3439](https://github.com/oceanbase/powercontext/pull/3439))

- While a model generates an Experience or Skill candidate or derives a Skill from an external Skill, the same Scope can continue to capture Sources. ([#3544](https://github.com/oceanbase/powercontext/pull/3544))

- When a Task Outcome backlog exceeds the model’s request budget, Experience generation processes the entries that fit and continues on the next run. The Dashboard shows recent Dream runs, candidate decisions and how they relate to a selected Artifact revision. ([#3523](https://github.com/oceanbase/powercontext/pull/3523), [#2885](https://github.com/oceanbase/powercontext/pull/2885))

- Repeating a Tag approval with the same version returns the saved result. If the candidate was rejected, approval reports that rejection even if the evidence has changed. ([#3342](https://github.com/oceanbase/powercontext/pull/3342))

- For Scopes with assigned deployment guidance, the Dashboard opens an empty editor when you start a custom Profile prompt. Switch back to Auto to restore the assigned guidance. ([#3289](https://github.com/oceanbase/powercontext/pull/3289))

- Changing the configuration of an installed Server service preserves the observability directory set at installation. ([#3513](https://github.com/oceanbase/powercontext/pull/3513))

- Concurrent access changes on SQLite avoid spurious HTTP 409 conflicts. Repeated requests to create, replace or revoke the same binding recheck the saved result after acquiring the lock. ([#3518](https://github.com/oceanbase/powercontext/pull/3518))

### Upgrading

- Upgrade Server, Gateway, SDK, CLI and integrations together. The managed schema advances from v1_6_4 to v1_6_5 on SQLite, seekDB and OceanBase. The new Dream history and access relationship indexes require an offline migration even if vector search and Gateway state are disabled. The migration adds backfill and Gateway state tables only for the corresponding enabled features. To use Session Epochs, set POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN before you run plan and apply, or before the Server creates a new database. db-migrate cannot add the Gateway state tables later. If you set the token on a v1_6_5 database without them, the Server stops at startup with incompatible_schema until you remove the token. ([#2885](https://github.com/oceanbase/powercontext/pull/2885), [#3435](https://github.com/oceanbase/powercontext/pull/3435), [#3287](https://github.com/oceanbase/powercontext/pull/3287), [#3454](https://github.com/oceanbase/powercontext/pull/3454))

- Stop all older Server and Worker nodes before starting any upgraded node. Access control now tracks policy changes per Scope. Older nodes can miss a revoked grant. After upgrading, request the first page of /v1/access/resources/list again without the old cursor. ([#3440](https://github.com/oceanbase/powercontext/pull/3440))

- PowerContext sets READ COMMITTED on managed OceanBase and seekDB sessions. If you supply a custom SQLAlchemy engine, configure the same isolation level before upgrading. Access policy writes fail at other isolation levels. ([#3440](https://github.com/oceanbase/powercontext/pull/3440))

- The default search_atomic_memory() response remains compatible with the 1.6.4 Python SDK. To request fusion, reranked and hits[].scores, upgrade both the Server and SDK and set include_scores to true. When querying a 1.6.4 Server, omit include_scores and min_similarity. Sending either field, even include_scores set to false, returns HTTP 422. ([#3433](https://github.com/oceanbase/powercontext/pull/3433), [#3619](https://github.com/oceanbase/powercontext/pull/3619))

- Check upgrade support for your source version, backend and configuration. Databases retaining legacy Artifact plugin registrations or data, or Source write plugin registrations, still have no in-place upgrade path. Local SQLite and embedded seekDB migrations require a filesystem that supports native file locks. ([#3475](https://github.com/oceanbase/powercontext/pull/3475))

- In Bub, POWERCONTEXT_BUB_BASE_URL (alias POWERCONTEXT_BUB_SERVER_URL) and POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP now override file settings. When switching Servers, set POWERCONTEXT_BUB_API_TOKEN for the new Server too. Otherwise Bub can send the token from the file to the new address. HTTP consent from the file applies only to the address in that file. ([#3490](https://github.com/oceanbase/powercontext/pull/3490))

- After upgrading the Hermes plugin, check POWERCONTEXT_HERMES_BASE_URL, POWERCONTEXT_HERMES_SERVER_URL and POWERCONTEXT_HERMES_ENDPOINT. The first nonempty value in that order overrides the address in the configuration file. CLI diagnostics use the aliases only if the installed plugin supports them. ([#3488](https://github.com/oceanbase/powercontext/pull/3488), [#3500](https://github.com/oceanbase/powercontext/pull/3500))

- Check DSH patch settings before restarting the plugin. Use unquoted true or false for switches such as promptRecall. Invalid patch values or boolean environment variables prevent the plugin from starting. The invalid config log identifies the setting. ([#3225](https://github.com/oceanbase/powercontext/pull/3225))

- If you use the knowledge-base plugin, pause image imports and let queued and running image jobs finish before upgrading to Pillow 13. Back up the plugin database and snapshot directory. If an import fails because its parser profile changed, align the Server and Worker environments and retry with a new idempotency key. Published images remain available. ([#3475](https://github.com/oceanbase/powercontext/pull/3475))

- For an eligible database, stop all writers and back up the database and its maintenance evidence together. SQLite’s --backup auto omits the adjacent .pc-migration-state directory or configured --evidence-dir, so save it separately. Run powercontext server db-migrate offline in plan, apply and verify order before restarting. To roll back, stop the Server. For SQLite, move the current database away together with any -wal and -shm files next to it. Then restore both backups to their original paths and verify with the previous Server.

- The offline Processing configuration switch now supports databases with vectors. Use the original embedding profile to preserve searchability. A missing or mismatched profile stops the switch before it writes a plan. ([#3205](https://github.com/oceanbase/powercontext/pull/3205))

```bash
uv tool install --force "powercontext[cli,server]==1.6.5"
```

### Contributors

Thank you to the 23 contributors to PowerContext v1.6.5.

[@AsperforMias](https://github.com/AsperforMias), [@beatenevo](https://github.com/beatenevo), [@CAICAIIs](https://github.com/CAICAIIs), [@ctxloop](https://github.com/ctxloop), [@Doar999](https://github.com/Doar999), [@Fengzdadi](https://github.com/Fengzdadi), [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai), [@hireview001](https://github.com/hireview001), [@jasper-yl](https://github.com/jasper-yl), [@Jking798](https://github.com/Jking798), [@Junkrat77](https://github.com/Junkrat77), [@klT45](https://github.com/klT45), [@knqiufan](https://github.com/knqiufan), [@Lkx-JY](https://github.com/Lkx-JY), [@Lumea-art](https://github.com/Lumea-art), [@MaoMengww](https://github.com/MaoMengww), [@NeverENG](https://github.com/NeverENG), [@PsiACE](https://github.com/PsiACE), [@RCliang](https://github.com/RCliang), [@wycocoyu](https://github.com/wycocoyu), [@XnLemon](https://github.com/XnLemon), [@zhanghuidinah](https://github.com/zhanghuidinah).

[Full changelog](https://github.com/oceanbase/powercontext/compare/powercontext-v1.6.4...powercontext-v1.6.5)

## 中文

PowerContext v1.6.5 支持为已有记忆开启向量检索。Server 在后台为历史记忆补算向量时，用户可以继续读写和检索。检索原子记忆时，可按需分别查看文本相关性和语义相似度。桌面端支持创建记忆空间和检查 Agent 连接，OpenCode 插件同时支持 1.x 和 2.x。所有已有受管数据库都需要在启动前离线迁移。

### 为已有记忆开启向量检索

- 单实例受管 Server 首次启用向量检索时，先配置嵌入模型，再离线执行 db-migrate 准备存储。重启后，Server 会在后台为原子记忆和主题记忆补齐缺失的向量，期间可以正常读写和全文检索。中断后重启会从上次提交的进度继续。如果还要首次配置生成模型，请先启用嵌入模型，再配置生成模型并执行 db-migrate --bundle processing。此流程不支持更换或停用已有嵌入配置，也不支持多个 Server 副本。 ([#3287](https://github.com/oceanbase/powercontext/pull/3287))

- 通过 GET /v1/capabilities?include_vector_backfill=true 查看各类记忆的补算状态。某类记忆通过校验前，自动召回会对该类记忆使用全文检索，显式指定 vector 或 hybrid 则返回 HTTP 503 和 vector_not_ready。校验通过后自动开启向量召回。 ([#3287](https://github.com/oceanbase/powercontext/pull/3287))

- 调用 POST /v1/atomic-memory/search 时将 include_scores 设为 true，即可按命中渠道查看文本相关性 scores.text.relevance 和向量相似度 scores.vector.similarity。总分 score 表示精排前的融合排名分。vector 和 hybrid 模式可通过 min_similarity 设置向量相似度下限，取值范围为 0 到 1，默认值为 0.3，文本匹配不受影响。未配置嵌入模型时，这两种模式返回 HTTP 422 和 artifact_search_not_supported。 ([#3433](https://github.com/oceanbase/powercontext/pull/3433), [#3496](https://github.com/oceanbase/powercontext/pull/3496), [#3619](https://github.com/oceanbase/powercontext/pull/3619))

- 查询超出嵌入模型的输入长度限制时，只要全文检索权重大于零，上下文准备和自动检索仍可返回文本匹配结果。显式要求向量的请求仍会报错。 ([#3517](https://github.com/oceanbase/powercontext/pull/3517))

### 桌面端与 Agent 集成

- 在支持相应操作的 Desktop 连接中，可以创建记忆空间或为其改名。具备所需本地资源时，还可以安装和管理本机 Server，查看运行状态和当前会话的诊断信息。 ([#3157](https://github.com/oceanbase/powercontext/pull/3157), [#3045](https://github.com/oceanbase/powercontext/pull/3045), [#3156](https://github.com/oceanbase/powercontext/pull/3156))

- 即使 Server 离线，Desktop 也能检测 Codex 和 MiniMax Code 的本机默认配置。可按 Agent 复制接入提示词。要验证召回效果，请保存一条记忆，再到新会话中检索。 ([#3332](https://github.com/oceanbase/powercontext/pull/3332), [#3333](https://github.com/oceanbase/powercontext/pull/3333))

- 请同时升级 Desktop 和 Ops。手动检查 Agent 健康状态时，Desktop 会先确认 Server 是否可达，再使用该 Agent 配置的凭据尝试初始化 MCP。检查结果会区分认证失败（HTTP 401）和拒绝访问（HTTP 403）。检查过程不会调用任何工具。 ([#3620](https://github.com/oceanbase/powercontext/pull/3620))

- 原生插件支持 OpenCode 1.18.21 及更高的 1.x 版本、2.4.1 及更高的 2.x 版本。从 1.x 升至 2.x 后，请重新运行 powercontext setup opencode。已打开的 OpenCode 2 终端中，/pc 命令会立即使用新保存的连接。若通过 powercontext config agent opencode 修改连接，请停止后台服务，让它在重启时加载新配置。 ([#3027](https://github.com/oceanbase/powercontext/pull/3027), [#3557](https://github.com/oceanbase/powercontext/pull/3557))

- Claude Code、Antigravity 和 WorkBuddy 可关闭每轮提示词的自动召回，同时保留提示词采集和按需调用的 MCP 工具。Antigravity Hook 还会还原匹配的引用文本，并优先采用 setup 保存的 Server 地址，避免 POWERCONTEXT_CLIENT_SERVER_URL 意外改变连接。 ([#3441](https://github.com/oceanbase/powercontext/pull/3441), [#3442](https://github.com/oceanbase/powercontext/pull/3442), [#3534](https://github.com/oceanbase/powercontext/pull/3534), [#3492](https://github.com/oceanbase/powercontext/pull/3492))

### Gateway 会话与部署

- 启用可选的 Session Epoch 协调后，可信适配器需先为会话开启一个 Epoch。同一 Epoch 同时只允许执行一个请求，压缩和摘要请求也遵守这一规则。各 Epoch 的上下文缓存相互隔离。使用此功能需要启用认证的 Core Unix 套接字、Gateway API Key，并将 POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN 与 PC_GATEWAY_STATE_TOKEN 设为同一令牌。 ([#3454](https://github.com/oceanbase/powercontext/pull/3454))

- 启用 Epoch 协调会关闭提前流式放行、前缀提取和可选的上下文消歧。中断后标为 unknown 的请求需要显式恢复。若 Core 重启，请在 Core 就绪后重启 Gateway，并让适配器重新解析会话。 ([#3454](https://github.com/oceanbase/powercontext/pull/3454))

- 新增 Gateway Dockerfile 和 Compose 示例，可将 Core 与 Gateway 部署在两个容器中，通过私有 Unix 套接字通信。请使用相同版本的镜像。若镜像仓库只提供 Core，请在本地构建 Gateway 镜像。 ([#3308](https://github.com/oceanbase/powercontext/pull/3308))

- Gateway 减少了重复的 JSON 解码和 Chat 流式文本拷贝。关闭上下文注入时，Gateway 会跳过额外的请求快照。 ([#3539](https://github.com/oceanbase/powercontext/pull/3539), [#3521](https://github.com/oceanbase/powercontext/pull/3521), [#3531](https://github.com/oceanbase/powercontext/pull/3531), [#3546](https://github.com/oceanbase/powercontext/pull/3546))

### 记忆处理与诊断

- 上下文准备可并行执行相互独立的读取。记忆处理会在同一处理窗口内复用向量，并为新增 Source 批量更新待处理位置。可用 POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_GENERATION_CONCURRENCY 设置每个主题记忆 Worker 的并发生成请求上限，默认值为 1。 ([#3264](https://github.com/oceanbase/powercontext/pull/3264), [#3265](https://github.com/oceanbase/powercontext/pull/3265))

- 使用 OceanBase 时，将 Helm 的 background.queue 设为 database 或 redis，可让多个后台 Pod 分担任务。使用默认的 memory 队列时，仅活跃的 Supervisor 运行 Worker。调度器会批量发现任务和读取队列。在 Linux 上开启 POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE=true 后，符合条件的 Worker 进程可处理的任务数上限从 8 个增至 128 个。 ([#3403](https://github.com/oceanbase/powercontext/pull/3403), [#3439](https://github.com/oceanbase/powercontext/pull/3439))

- 模型生成经验候选、生成技能候选或从外部技能派生新技能时，同一记忆空间仍可采集 Source。 ([#3544](https://github.com/oceanbase/powercontext/pull/3544))

- 积压的任务结果超出单次模型请求预算时，经验生成会先处理能放入请求的部分，下次运行时继续。Dashboard 可查看近期 Dream 运行记录、候选审核结果，以及这些记录与选中制品版本的关系。 ([#3523](https://github.com/oceanbase/powercontext/pull/3523), [#2885](https://github.com/oceanbase/powercontext/pull/2885))

- 使用相同版本号重复批准标签候选时，系统会返回上次的批准结果。若候选已被拒绝，即使证据发生变化，系统也会提示该候选已被拒绝。 ([#3342](https://github.com/oceanbase/powercontext/pull/3342))

- 对于已绑定部署提示词的记忆空间，在 Dashboard 中开始自定义画像提示词时，编辑框保持空白。切回自动模式即可恢复绑定的提示词。 ([#3289](https://github.com/oceanbase/powercontext/pull/3289))

- 更改已安装的 Server 服务配置时，系统会保留安装时指定的可观测性目录。 ([#3513](https://github.com/oceanbase/powercontext/pull/3513))

- 修复了 SQLite 上并发修改权限时误报 HTTP 409 的问题。重复创建、替换或撤销同一绑定时，系统会在取得锁后再次检查幂等请求的已保存结果。 ([#3518](https://github.com/oceanbase/powercontext/pull/3518))

### 升级说明

- 请一并升级 Server、Gateway、SDK、CLI 和集成。SQLite、seekDB 和 OceanBase 的受管数据库结构从 v1_6_4 升至 v1_6_5。所有已有受管数据库都需离线迁移，以添加 Dream 历史和权限关系索引。仅当启用向量检索或 Gateway 状态管理时，迁移才会创建对应的向量补算表或 Gateway 状态表。如需使用 Session Epoch，请在执行 plan 和 apply 之前，或 Server 新建数据库之前设置 POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN。之后 db-migrate 无法补建 Gateway 状态表。如果 v1_6_5 数据库没有这些表却设置了该令牌，Server 会在启动时报 incompatible_schema 并退出，移除令牌后可重新启动。 ([#2885](https://github.com/oceanbase/powercontext/pull/2885), [#3435](https://github.com/oceanbase/powercontext/pull/3435), [#3287](https://github.com/oceanbase/powercontext/pull/3287), [#3454](https://github.com/oceanbase/powercontext/pull/3454))

- 启动任何新版节点前，先停止所有旧版 Server 和 Worker。权限变更现在按记忆空间（Scope）记录，旧节点可能无法及时识别已撤销的权限。升级后调用 /v1/access/resources/list 时，请丢弃旧游标，从第一页重新查询。 ([#3440](https://github.com/oceanbase/powercontext/pull/3440))

- PowerContext 会将受管 OceanBase 和 seekDB 会话设为 READ COMMITTED。使用自定义 SQLAlchemy 引擎时，请在升级前配置相同的隔离级别，否则权限策略写入会失败。 ([#3440](https://github.com/oceanbase/powercontext/pull/3440))

- search_atomic_memory() 默认返回 1.6.4 Python SDK 可解析的结果。如需 fusion、reranked 和 hits[].scores，请升级 Server 和 SDK，并将 include_scores 设为 true。查询 1.6.4 Server 时，请省略 include_scores 和 min_similarity，显式传入任一字段都会返回 HTTP 422，包括将 include_scores 设为 false。 ([#3433](https://github.com/oceanbase/powercontext/pull/3433), [#3619](https://github.com/oceanbase/powercontext/pull/3619))

- 请先核对源版本、数据库后端和配置是否支持升级。数据库若仍有旧版 Artifact 插件注册记录或数据，或有 Source 写入插件注册记录，仍无法原地升级。本地 SQLite 和嵌入式 seekDB 迁移要求文件系统支持原生文件锁。 ([#3475](https://github.com/oceanbase/powercontext/pull/3475))

- Bub 现在优先使用 POWERCONTEXT_BUB_BASE_URL（别名 POWERCONTEXT_BUB_SERVER_URL）和 POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP，再读取配置文件。切换 Server 时，请同时为新 Server 设置 POWERCONTEXT_BUB_API_TOKEN，否则 Bub 可能把文件中的令牌发往新地址。文件中的明文 HTTP 许可仅对该文件中的地址有效。 ([#3490](https://github.com/oceanbase/powercontext/pull/3490))

- 升级 Hermes 插件后，请依次检查 POWERCONTEXT_HERMES_BASE_URL、POWERCONTEXT_HERMES_SERVER_URL 和 POWERCONTEXT_HERMES_ENDPOINT。插件会用第一个非空值覆盖配置文件中的地址。仅当已安装的插件支持后两个别名时，CLI 诊断才会使用它们。 ([#3488](https://github.com/oceanbase/powercontext/pull/3488), [#3500](https://github.com/oceanbase/powercontext/pull/3500))

- 重启 DSH 插件前，请检查 patch 配置。promptRecall 等开关应使用不带引号的 true 或 false。若 patch 配置值或布尔环境变量无效，插件将无法启动，可通过 invalid config 日志定位问题。 ([#3225](https://github.com/oceanbase/powercontext/pull/3225))

- 使用知识库插件时，请在升级至 Pillow 13 前暂停图片导入，等待排队中和处理中的图片任务完成，并备份插件数据库和快照目录。若导入因解析配置变化而失败，请统一 Server 和 Worker 环境，再用新的幂等键重试。已发布的图片仍可使用。 ([#3475](https://github.com/oceanbase/powercontext/pull/3475))

- 对于符合升级条件的数据库，请停止所有写入，同时备份数据库和维护证据。SQLite 的 --backup auto 不含证据目录，请单独备份数据库旁以 .pc-migration-state 结尾的目录或指定的 --evidence-dir。离线依次执行 powercontext server db-migrate 的 plan、apply 和 verify，验证通过后再重启。回滚时先停止 Server。使用 SQLite 时，将当前数据库文件连同旁边的 -wal 和 -shm 文件一起移走。然后把两份备份恢复到各自的原路径，再用旧版 Server 验证。

- 已有向量的数据库现可离线切换 Processing 配置。请沿用原嵌入配置，以便继续检索已有向量。配置缺失或不匹配时，切换操作会在写入计划前停止。 ([#3205](https://github.com/oceanbase/powercontext/pull/3205))

```bash
uv tool install --force "powercontext[cli,server]==1.6.5"
```

### 贡献者

感谢为 PowerContext v1.6.5 作出贡献的 23 位社区成员。

[@AsperforMias](https://github.com/AsperforMias), [@beatenevo](https://github.com/beatenevo), [@CAICAIIs](https://github.com/CAICAIIs), [@ctxloop](https://github.com/ctxloop), [@Doar999](https://github.com/Doar999), [@Fengzdadi](https://github.com/Fengzdadi), [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai), [@hireview001](https://github.com/hireview001), [@jasper-yl](https://github.com/jasper-yl), [@Jking798](https://github.com/Jking798), [@Junkrat77](https://github.com/Junkrat77), [@klT45](https://github.com/klT45), [@knqiufan](https://github.com/knqiufan), [@Lkx-JY](https://github.com/Lkx-JY), [@Lumea-art](https://github.com/Lumea-art), [@MaoMengww](https://github.com/MaoMengww), [@NeverENG](https://github.com/NeverENG), [@PsiACE](https://github.com/PsiACE), [@RCliang](https://github.com/RCliang), [@wycocoyu](https://github.com/wycocoyu), [@XnLemon](https://github.com/XnLemon), [@zhanghuidinah](https://github.com/zhanghuidinah)。

[完整变更](https://github.com/oceanbase/powercontext/compare/powercontext-v1.6.4...powercontext-v1.6.5)
