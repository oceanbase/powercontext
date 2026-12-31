/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import type { Language } from './i18n';

export interface Release {
  version: string;
  date: string;
  title: Record<Language, string>;
  summary: Record<Language, string>;
  changes: Record<Language, string[]>;
  installCommand: string;
  githubUrl: string;
}

/** A release's anchor on the changelog page, such as `v1-5-2`. */
export const releaseAnchor = (version: string) => version.replaceAll('.', '-');

// Only stable releases belong here; publish pre-release notes on GitHub Releases.
export const releases: Release[] = [
  {
    "version": "v1.6.5",
    "date": "2026-12-31",
    "title": {
      "en": "Online vector backfill · Agent connections · Gateway session coordination",
      "zh": "历史向量在线补算 · Agent 接入 · Gateway 会话协调"
    },
    "summary": {
      "en": "With PowerContext v1.6.5, you can enable vector search for existing memories and resume work while the Server computes their embeddings in the background. Atomic Memory search can report text relevance and vector similarity separately on request. You can create memory spaces and check Agent connections in Desktop, and use the OpenCode plugin with both 1.x and 2.x. Existing managed databases require an offline schema migration before startup.",
      "zh": "PowerContext v1.6.5 支持为已有记忆开启向量检索。Server 在后台为历史记忆补算向量时，用户可以继续读写和检索。检索原子记忆时，可按需分别查看文本相关性和语义相似度。桌面端支持创建记忆空间和检查 Agent 连接，OpenCode 插件同时支持 1.x 和 2.x。所有已有受管数据库都需要在启动前离线迁移。"
    },
    "changes": {
      "en": [
        "On a single managed Server, configure embeddings and run db-migrate offline to prepare storage. After restart, the Server fills in missing vectors for Atomic Memory and Topic Memory while reads, full-text search and writes continue. Interrupted work resumes from the last committed batch. If you also add your first Generation model, enable embeddings first. Then add the Generation model and run db-migrate with --bundle processing. Changing or disabling an existing embedding profile and running multiple Server replicas are outside this workflow.",
        "Check each memory type with GET /v1/capabilities?include_vector_backfill=true. Until that type passes verification, automatic recall uses full-text search and explicit vector or hybrid requests return HTTP 503 with vector_not_ready. Vector recall starts automatically once verification passes.",
        "Set include_scores to true on POST /v1/atomic-memory/search to see scores.text.relevance and scores.vector.similarity for the channels that matched. The score field reports the fused ranking score before any reranking. In vector and hybrid modes, min_similarity filters vector matches only. It accepts values from 0 to 1 and defaults to 0.3. Without an embedding profile, these modes return HTTP 422 with artifact_search_not_supported.",
        "When a query exceeds the embedding model’s input limit, context preparation and automatic search can still return text matches if full-text search has a positive weight. Requests that explicitly require vectors still report the error.",
        "Create and rename memory spaces on supported Desktop connections. With the required local resources, you can install and control a managed Server, inspect its runtime status and review diagnostics for the current session.",
        "Desktop can detect the default Codex and MiniMax Code configurations even when the Server is offline. Copy setup instructions for the selected Agent. To verify recall, save a memory and look it up in a new session.",
        "Update Desktop and Ops together. When you run an Agent health check, Desktop first verifies that the Server is reachable, then attempts MCP initialization with the credential configured for that Agent. It distinguishes authentication failures (HTTP 401) from access denials (HTTP 403). No tools are called.",
        "The native plugin supports OpenCode 1.x from 1.18.21 and 2.x from 2.4.1. Run powercontext setup opencode again after moving from 1.x to 2.x. An open OpenCode 2 terminal picks up saved connection changes for /pc immediately. If you change the connection with powercontext config agent opencode, stop the background service so it reloads the change on restart.",
        "Claude Code, Antigravity and WorkBuddy can turn off automatic recall for each prompt while retaining prompt capture and on-demand MCP tools. The Antigravity hook also restores matching quoted text and prefers the Server URL saved by setup over POWERCONTEXT_CLIENT_SERVER_URL.",
        "Optional Session Epoch coordination lets a trusted adapter reserve one execution at a time for a conversation, including compaction and summary requests. Each Epoch has its own context cache. Setup requires an authenticated Core Unix socket, a Gateway API key and the same token in POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN and PC_GATEWAY_STATE_TOKEN. The adapter must open an Epoch before sending model requests.",
        "Epoch coordination disables early streaming, prefix extraction and optional context disambiguation. An interrupted request marked unknown requires explicit recovery. If Core restarts, restart the Gateway after Core is ready and have the adapter resolve the session again.",
        "The new Gateway Dockerfile and Compose example run Core and Gateway in separate containers connected by a private Unix socket. Use matching image versions. If your registry only supplies Core, build the Gateway image locally.",
        "Gateway reduces repeated JSON decoding and copying of Chat stream content. With context injection off, it skips the extra request snapshot.",
        "Context preparation can run independent reads in parallel. Memory processing reuses embeddings within a processing window and batches updates for new Sources. Set POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_GENERATION_CONCURRENCY to control parallel generation requests per Topic Memory Worker. The default is 1.",
        "On OceanBase, set background.queue in Helm to database or redis to share work across background Pods. With the default memory queue, only the active supervisor runs Workers. The scheduler batches task discovery and queue reads. With POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE=true on Linux, eligible Workers can process up to 128 assignments each, up from eight.",
        "While a model generates an Experience or Skill candidate or derives a Skill from an external Skill, the same Scope can continue to capture Sources.",
        "When a Task Outcome backlog exceeds the model’s request budget, Experience generation processes the entries that fit and continues on the next run. The Dashboard shows recent Dream runs, candidate decisions and how they relate to a selected Artifact revision.",
        "Repeating a Tag approval with the same version returns the saved result. If the candidate was rejected, approval reports that rejection even if the evidence has changed.",
        "For Scopes with assigned deployment guidance, the Dashboard opens an empty editor when you start a custom Profile prompt. Switch back to Auto to restore the assigned guidance.",
        "Changing the configuration of an installed Server service preserves the observability directory set at installation.",
        "Concurrent access changes on SQLite avoid spurious HTTP 409 conflicts. Repeated requests to create, replace or revoke the same binding recheck the saved result after acquiring the lock.",
        "Upgrade Server, Gateway, SDK, CLI and integrations together. The managed schema advances from v1_6_4 to v1_6_5 on SQLite, seekDB and OceanBase. The new Dream history and access relationship indexes require an offline migration even if vector search and Gateway state are disabled. The migration adds backfill and Gateway state tables only for the corresponding enabled features. To use Session Epochs, set POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN before you run plan and apply, or before the Server creates a new database. db-migrate cannot add the Gateway state tables later. If you set the token on a v1_6_5 database without them, the Server stops at startup with incompatible_schema until you remove the token.",
        "Stop all older Server and Worker nodes before starting any upgraded node. Access control now tracks policy changes per Scope. Older nodes can miss a revoked grant. After upgrading, request the first page of /v1/access/resources/list again without the old cursor.",
        "PowerContext sets READ COMMITTED on managed OceanBase and seekDB sessions. If you supply a custom SQLAlchemy engine, configure the same isolation level before upgrading. Access policy writes fail at other isolation levels.",
        "The default search_atomic_memory() response remains compatible with the 1.6.4 Python SDK. To request fusion, reranked and hits[].scores, upgrade both the Server and SDK and set include_scores to true. When querying a 1.6.4 Server, omit include_scores and min_similarity. Sending either field, even include_scores set to false, returns HTTP 422.",
        "Check upgrade support for your source version, backend and configuration. Databases retaining legacy Artifact plugin registrations or data, or Source write plugin registrations, still have no in-place upgrade path. Local SQLite and embedded seekDB migrations require a filesystem that supports native file locks.",
        "In Bub, POWERCONTEXT_BUB_BASE_URL (alias POWERCONTEXT_BUB_SERVER_URL) and POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP now override file settings. When switching Servers, set POWERCONTEXT_BUB_API_TOKEN for the new Server too. Otherwise Bub can send the token from the file to the new address. HTTP consent from the file applies only to the address in that file.",
        "After upgrading the Hermes plugin, check POWERCONTEXT_HERMES_BASE_URL, POWERCONTEXT_HERMES_SERVER_URL and POWERCONTEXT_HERMES_ENDPOINT. The first nonempty value in that order overrides the address in the configuration file. CLI diagnostics use the aliases only if the installed plugin supports them.",
        "Check DSH patch settings before restarting the plugin. Use unquoted true or false for switches such as promptRecall. Invalid patch values or boolean environment variables prevent the plugin from starting. The invalid config log identifies the setting.",
        "If you use the knowledge-base plugin, pause image imports and let queued and running image jobs finish before upgrading to Pillow 13. Back up the plugin database and snapshot directory. If an import fails because its parser profile changed, align the Server and Worker environments and retry with a new idempotency key. Published images remain available.",
        "For an eligible database, stop all writers and back up the database and its maintenance evidence together. SQLite’s --backup auto omits the adjacent .pc-migration-state directory or configured --evidence-dir, so save it separately. Run powercontext server db-migrate offline in plan, apply and verify order before restarting. To roll back, stop the Server. For SQLite, move the current database away together with any -wal and -shm files next to it. Then restore both backups to their original paths and verify with the previous Server.",
        "The offline Processing configuration switch now supports databases with vectors. Use the original embedding profile to preserve searchability. A missing or mismatched profile stops the switch before it writes a plan."
      ],
      "zh": [
        "单实例受管 Server 首次启用向量检索时，先配置嵌入模型，再离线执行 db-migrate 准备存储。重启后，Server 会在后台为原子记忆和主题记忆补齐缺失的向量，期间可以正常读写和全文检索。中断后重启会从上次提交的进度继续。如果还要首次配置生成模型，请先启用嵌入模型，再配置生成模型并执行 db-migrate --bundle processing。此流程不支持更换或停用已有嵌入配置，也不支持多个 Server 副本。",
        "通过 GET /v1/capabilities?include_vector_backfill=true 查看各类记忆的补算状态。某类记忆通过校验前，自动召回会对该类记忆使用全文检索，显式指定 vector 或 hybrid 则返回 HTTP 503 和 vector_not_ready。校验通过后自动开启向量召回。",
        "调用 POST /v1/atomic-memory/search 时将 include_scores 设为 true，即可按命中渠道查看文本相关性 scores.text.relevance 和向量相似度 scores.vector.similarity。总分 score 表示精排前的融合排名分。vector 和 hybrid 模式可通过 min_similarity 设置向量相似度下限，取值范围为 0 到 1，默认值为 0.3，文本匹配不受影响。未配置嵌入模型时，这两种模式返回 HTTP 422 和 artifact_search_not_supported。",
        "查询超出嵌入模型的输入长度限制时，只要全文检索权重大于零，上下文准备和自动检索仍可返回文本匹配结果。显式要求向量的请求仍会报错。",
        "在支持相应操作的 Desktop 连接中，可以创建记忆空间或为其改名。具备所需本地资源时，还可以安装和管理本机 Server，查看运行状态和当前会话的诊断信息。",
        "即使 Server 离线，Desktop 也能检测 Codex 和 MiniMax Code 的本机默认配置。可按 Agent 复制接入提示词。要验证召回效果，请保存一条记忆，再到新会话中检索。",
        "请同时升级 Desktop 和 Ops。手动检查 Agent 健康状态时，Desktop 会先确认 Server 是否可达，再使用该 Agent 配置的凭据尝试初始化 MCP。检查结果会区分认证失败（HTTP 401）和拒绝访问（HTTP 403）。检查过程不会调用任何工具。",
        "原生插件支持 OpenCode 1.18.21 及更高的 1.x 版本、2.4.1 及更高的 2.x 版本。从 1.x 升至 2.x 后，请重新运行 powercontext setup opencode。已打开的 OpenCode 2 终端中，/pc 命令会立即使用新保存的连接。若通过 powercontext config agent opencode 修改连接，请停止后台服务，让它在重启时加载新配置。",
        "Claude Code、Antigravity 和 WorkBuddy 可关闭每轮提示词的自动召回，同时保留提示词采集和按需调用的 MCP 工具。Antigravity Hook 还会还原匹配的引用文本，并优先采用 setup 保存的 Server 地址，避免 POWERCONTEXT_CLIENT_SERVER_URL 意外改变连接。",
        "启用可选的 Session Epoch 协调后，可信适配器需先为会话开启一个 Epoch。同一 Epoch 同时只允许执行一个请求，压缩和摘要请求也遵守这一规则。各 Epoch 的上下文缓存相互隔离。使用此功能需要启用认证的 Core Unix 套接字、Gateway API Key，并将 POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN 与 PC_GATEWAY_STATE_TOKEN 设为同一令牌。",
        "启用 Epoch 协调会关闭提前流式放行、前缀提取和可选的上下文消歧。中断后标为 unknown 的请求需要显式恢复。若 Core 重启，请在 Core 就绪后重启 Gateway，并让适配器重新解析会话。",
        "新增 Gateway Dockerfile 和 Compose 示例，可将 Core 与 Gateway 部署在两个容器中，通过私有 Unix 套接字通信。请使用相同版本的镜像。若镜像仓库只提供 Core，请在本地构建 Gateway 镜像。",
        "Gateway 减少了重复的 JSON 解码和 Chat 流式文本拷贝。关闭上下文注入时，Gateway 会跳过额外的请求快照。",
        "上下文准备可并行执行相互独立的读取。记忆处理会在同一处理窗口内复用向量，并为新增 Source 批量更新待处理位置。可用 POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_GENERATION_CONCURRENCY 设置每个主题记忆 Worker 的并发生成请求上限，默认值为 1。",
        "使用 OceanBase 时，将 Helm 的 background.queue 设为 database 或 redis，可让多个后台 Pod 分担任务。使用默认的 memory 队列时，仅活跃的 Supervisor 运行 Worker。调度器会批量发现任务和读取队列。在 Linux 上开启 POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE=true 后，符合条件的 Worker 进程可处理的任务数上限从 8 个增至 128 个。",
        "模型生成经验候选、生成技能候选或从外部技能派生新技能时，同一记忆空间仍可采集 Source。",
        "积压的任务结果超出单次模型请求预算时，经验生成会先处理能放入请求的部分，下次运行时继续。Dashboard 可查看近期 Dream 运行记录、候选审核结果，以及这些记录与选中制品版本的关系。",
        "使用相同版本号重复批准标签候选时，系统会返回上次的批准结果。若候选已被拒绝，即使证据发生变化，系统也会提示该候选已被拒绝。",
        "对于已绑定部署提示词的记忆空间，在 Dashboard 中开始自定义画像提示词时，编辑框保持空白。切回自动模式即可恢复绑定的提示词。",
        "更改已安装的 Server 服务配置时，系统会保留安装时指定的可观测性目录。",
        "修复了 SQLite 上并发修改权限时误报 HTTP 409 的问题。重复创建、替换或撤销同一绑定时，系统会在取得锁后再次检查幂等请求的已保存结果。",
        "请一并升级 Server、Gateway、SDK、CLI 和集成。SQLite、seekDB 和 OceanBase 的受管数据库结构从 v1_6_4 升至 v1_6_5。所有已有受管数据库都需离线迁移，以添加 Dream 历史和权限关系索引。仅当启用向量检索或 Gateway 状态管理时，迁移才会创建对应的向量补算表或 Gateway 状态表。如需使用 Session Epoch，请在执行 plan 和 apply 之前，或 Server 新建数据库之前设置 POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN。之后 db-migrate 无法补建 Gateway 状态表。如果 v1_6_5 数据库没有这些表却设置了该令牌，Server 会在启动时报 incompatible_schema 并退出，移除令牌后可重新启动。",
        "启动任何新版节点前，先停止所有旧版 Server 和 Worker。权限变更现在按记忆空间（Scope）记录，旧节点可能无法及时识别已撤销的权限。升级后调用 /v1/access/resources/list 时，请丢弃旧游标，从第一页重新查询。",
        "PowerContext 会将受管 OceanBase 和 seekDB 会话设为 READ COMMITTED。使用自定义 SQLAlchemy 引擎时，请在升级前配置相同的隔离级别，否则权限策略写入会失败。",
        "search_atomic_memory() 默认返回 1.6.4 Python SDK 可解析的结果。如需 fusion、reranked 和 hits[].scores，请升级 Server 和 SDK，并将 include_scores 设为 true。查询 1.6.4 Server 时，请省略 include_scores 和 min_similarity，显式传入任一字段都会返回 HTTP 422，包括将 include_scores 设为 false。",
        "请先核对源版本、数据库后端和配置是否支持升级。数据库若仍有旧版 Artifact 插件注册记录或数据，或有 Source 写入插件注册记录，仍无法原地升级。本地 SQLite 和嵌入式 seekDB 迁移要求文件系统支持原生文件锁。",
        "Bub 现在优先使用 POWERCONTEXT_BUB_BASE_URL（别名 POWERCONTEXT_BUB_SERVER_URL）和 POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP，再读取配置文件。切换 Server 时，请同时为新 Server 设置 POWERCONTEXT_BUB_API_TOKEN，否则 Bub 可能把文件中的令牌发往新地址。文件中的明文 HTTP 许可仅对该文件中的地址有效。",
        "升级 Hermes 插件后，请依次检查 POWERCONTEXT_HERMES_BASE_URL、POWERCONTEXT_HERMES_SERVER_URL 和 POWERCONTEXT_HERMES_ENDPOINT。插件会用第一个非空值覆盖配置文件中的地址。仅当已安装的插件支持后两个别名时，CLI 诊断才会使用它们。",
        "重启 DSH 插件前，请检查 patch 配置。promptRecall 等开关应使用不带引号的 true 或 false。若 patch 配置值或布尔环境变量无效，插件将无法启动，可通过 invalid config 日志定位问题。",
        "使用知识库插件时，请在升级至 Pillow 13 前暂停图片导入，等待排队中和处理中的图片任务完成，并备份插件数据库和快照目录。若导入因解析配置变化而失败，请统一 Server 和 Worker 环境，再用新的幂等键重试。已发布的图片仍可使用。",
        "对于符合升级条件的数据库，请停止所有写入，同时备份数据库和维护证据。SQLite 的 --backup auto 不含证据目录，请单独备份数据库旁以 .pc-migration-state 结尾的目录或指定的 --evidence-dir。离线依次执行 powercontext server db-migrate 的 plan、apply 和 verify，验证通过后再重启。回滚时先停止 Server。使用 SQLite 时，将当前数据库文件连同旁边的 -wal 和 -shm 文件一起移走。然后把两份备份恢复到各自的原路径，再用旧版 Server 验证。",
        "已有向量的数据库现可离线切换 Processing 配置。请沿用原嵌入配置，以便继续检索已有向量。配置缺失或不匹配时，切换操作会在写入计划前停止。"
      ]
    },
    "installCommand": "uv tool install --force \"powercontext[cli,server]==1.6.5\"",
    "githubUrl": "https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.6.5"
  },
  {
    "version": "v1.6.4",
    "date": "2026-12-23",
    "title": {
      "en": "Distributed background processing · Gateway routing · Shared agent context · Desktop memory editing",
      "zh": "分布式后台处理 · Gateway 多渠道路由 · Agent 共享项目记忆 · 桌面端记忆管理"
    },
    "summary": {
      "en": "PowerContext v1.6.4 introduces distributed background processing for OceanBase deployments. Multiple processes can share work across Scopes through a database or Redis queue. One Gateway can route requests to multiple API providers and subscription channels. Bind a workspace to a Scope once to share project memories across Codex, Claude Code and DSH. In Desktop, you can edit or forget individual Atomic Memories. On OceanBase and seekDB, hybrid search makes fewer database round trips. Existing managed databases require an offline migration, even with the default in-memory queue.",
      "zh": "PowerContext v1.6.4 支持分布式后台处理。在 OceanBase 部署中，多个后台进程可通过数据库队列或 Redis 分担不同 Scope 的任务。一个 Gateway 可同时接入多个 API 服务商和订阅渠道。将工作区绑定到 Scope 后，Codex、Claude Code 和 DSH 就能共享同一份项目记忆。桌面端支持编辑或遗忘单条原子记忆。OceanBase 和 seekDB 的混合检索减少了数据库往返次数。即使沿用默认内存队列，升级已有受管数据库时也需要先停写并迁移表结构。"
    },
    "changes": {
      "en": [
        "OceanBase deployments can set POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE to database or redis to share work across background processes. The default is memory. Stop all background processes before switching and restart them with the same setting. Worker limits apply per process. Redis requires the redis extra and POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_REDIS_URL. SQLite and embedded seekDB remain single-process deployments.",
        "Each background process claims pending work on the Scope’s processing intent before starting a Worker. The leader can requeue work from these records if a queue message is lost. Retry delays survive restarts and leadership changes. An accepted Dream request can lift a Source window block early while preserving the delay for any unresolved failure.",
        "Configure API-key providers and subscriptions in PC_GATEWAY_CHANNELS or PC_GATEWAY_CHANNELS_FILE. Select a channel with the X-PowerContext-Channel header or a channel/model ID. For each upstream model in a named channel, you can set an output token ceiling. Requests that explicitly exceed it receive HTTP 400 before forwarding.",
        "Use GET /gateway/v1/models to discover models. A compatible single API-key upstream can supply its model list. Subscription channels advertise configured model IDs and aliases. Run pc-gateway subscription-status to check each subscription’s local credentials. Neither the configured list nor the local check confirms account access or quota.",
        "With access control and inference protection both disabled, Core advertises the independent routing capability at Gateway startup. Eligible routes with a local upstream configuration then forward model requests without per-request Core checks. Required target binding and protected deployments retain both checks. Drain and restart the Gateway when changing policy, identity or upstream configuration.",
        "Independent routes stream Chat Completions and Responses for API-key channels and Kimi, Copilot and Grok subscriptions. Qwen streams Chat Completions only and Codex streams Responses only. Tool continuations can reuse the same turn’s recalled context. Eligible Codex continuations send only new input over a reused upstream WebSocket when the history matches.",
        "Set PC_GATEWAY_INJECTION=conversations to inject context only into eligible requests with a conversation ID. Injection remains off by default for standalone HTTP deployments. On independent routes, optional capture saves completed turns asynchronously in conversation order. A full queue or process crash can lose unsaved turns.",
        "You can now set the total time for a managed request with PC_GATEWAY_REQUEST_TIMEOUT_SECONDS (default 180 seconds). On shutdown, PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS gives active requests time to finish (default 25 seconds). PC_GATEWAY_SHUTDOWN_EXIT_SECONDS limits the entire shutdown (default 30 seconds) and must exceed the drain time. All three settings accept whole seconds from 1 to 86400. Invalid settings prevent Gateway from starting.",
        "Chat usage accounting now preserves provider-reported cache hits.",
        "Gateway avoids copying conversation history a second time when assembling Chat Completions and Responses requests. Message formats and tool-call fields stay intact.",
        "A new local benchmark compares latency and throughput for non-streaming Chat requests sent directly or through Gateway. Both paths run the same Core checks against a simulated provider with a fixed response delay.",
        "If your Scope ID is project-alpha, run powercontext scope binding set project-alpha --cwd . from the checkout to share the binding across supported hosts. A linked Git worktree inherits the main checkout’s binding unless you bind it separately. Clearing the shared binding affects all hosts. Hosts with older, host-specific bindings may fall back to them.",
        "Desktop checks the connected Server’s protocol, capabilities and identity to determine which actions are available. On supported connections, edit an Atomic Memory to create a new revision or forget it to exclude it from active recall while retaining revision history.",
        "Hybrid search on OceanBase and seekDB makes fewer database round trips. Atomic Memory and Topic Memory can now be retrieved in parallel using the same query embedding. Concurrent writes may cause the two searches to see different snapshots. Each citation points to the revision actually used. Server and SDK users can configure the connection pool for each OceanBase or seekDB engine created by PowerContext. The default limit is 32 connections per engine.",
        "When the model sees only one eligible source, Core can fill in a missing citation for an Atomic Memory, Topic Memory or Experience candidate. A single source can correct several topics, and equivalent revisions to the same Atomic Memory are written once. Conflicting revisions leave the original memory and processing position unchanged.",
        "The knowledge-base plugin imports HTML and groups Markdown and HTML chunks by heading. Retrieval can include related passages from the same document revision by default. Link expansion is optional. Before using link expansion or path filters on older documents missing an index, review manual edits and reprocess those documents. The standalone XLSX parser does not enable workbook uploads or directory imports.",
        "Use DSH_HOME and --profile to set up a specific DSH profile. Codex and Antigravity can retry one transient, read-only Scope lookup within the hook deadline. Codex explains why a Scope check denied a tool call. Repeated OpenClaw setup restarts the OpenClaw Gateway when it replaces the active plugin with changed code.",
        "The Server reuses a completed data audit within a single startup. Scope subtree queries load only the selected descriptors. Read-only seekDB maintenance can inspect absent or empty targets without creating a lock file.",
        "The 24-task SWE-bench Pro report now lists primary model request counts by task. Gateway received responses to 761 requests in the control group (OFF) and 502 with Memory, CodeGraph and Steering enabled (MCS), a 34.03% reduction. Both runs solved the same 16 tasks. The counts exclude auxiliary calls such as memory generation.",
        "Share a blog post on X with its title and link in the current language. Link previews use the original cover image.",
        "Upgrade Server, Gateway, SDK, CLI and integrations together. On SQLite, seekDB and OceanBase, the managed database schema advances from v1_6_3 to v1_6_4 to support distributed task processing. Existing databases require this migration even if you use the in-memory queue or Redis.",
        "Topic Memory now uses prompt definitions v2 and built-in instructions v3. If you use custom prompts, check that your examples contain concrete content supported by the supplied evidence. Example outputs that contain placeholders or only describe how to coordinate updates can trigger prompt_definition_incompatible, even for saved prompts. Custom prompts without examples remain supported.",
        "Before upgrading, check that your current version, database backend and configuration support an in-place upgrade. Databases with legacy Artifact plugin registrations or data, or Source write plugin registrations, cannot be upgraded in place.",
        "For eligible existing databases, stop all writers and back up the database and its maintenance evidence directory together. For SQLite, save the adjacent .pc-migration-state directory or your configured --evidence-dir separately because --backup auto omits it. Run powercontext server db-migrate offline in plan, apply and verify order before restarting. To roll back, restore both backups together and verify with the previous Server. Knowledge-base deployments should also back up the plugin database and snapshot directory."
      ],
      "zh": [
        "OceanBase 部署可将 POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE 设为 database 或 redis，让多个后台进程分担任务。默认值为 memory。切换前请停止所有后台进程，再用相同配置重启。Worker 并发上限按进程计算。使用 Redis 时需安装 redis 可选依赖并设置 POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_REDIS_URL。SQLite 和嵌入式 seekDB 仍采用单进程部署。",
        "后台进程先在 Scope 的处理记录上认领任务，再启动 Worker。若队列消息丢失，调度进程可根据记录将任务重新入队。重启或调度进程切换后，失败任务仍按原计划等待重试。受理 Dream 请求后，可提前解除对应的 Source 窗口阻塞，已有的失败重试间隔仍然生效。",
        "通过 PC_GATEWAY_CHANNELS 或 PC_GATEWAY_CHANNELS_FILE 配置多个 API Key 服务商和订阅渠道。使用 X-PowerContext-Channel 请求头或 channel/model 形式的模型 ID 选择渠道。可为命名渠道中的各个上游模型设置输出 token 上限。若请求显式指定的值超限，Gateway 会在转发前返回 HTTP 400。",
        "通过 GET /gateway/v1/models 发现模型。兼容的单一 API Key 上游可提供模型列表，订阅渠道则展示已配置的模型 ID 和别名。运行 pc-gateway subscription-status 可逐个检查订阅渠道的本地凭据。订阅模型列表和本地检查均无法确认账号权限或剩余额度。",
        "当访问控制和推理保护均已关闭时，Core 会在 Gateway 启动时声明支持独立路由。符合条件且已在本地配置上游的路由可直接转发模型请求，无需逐次调用 Core 检查。启用强制目标绑定或保护的部署继续执行两阶段检查。修改策略、身份或上游配置时，请先排空请求并重启 Gateway。",
        "独立路由支持 API Key 渠道和 Kimi、Copilot、Grok 订阅实时转发 Chat Completions 与 Responses 流式回复。Qwen 订阅仅支持 Chat Completions，Codex 订阅仅支持 Responses。同一轮中的工具调用可复用已召回的上下文。历史记录匹配时，符合条件的 Codex 续写请求可复用上游 WebSocket，只发送新增输入。",
        "设置 PC_GATEWAY_INJECTION=conversations，仅对带会话 ID 且符合条件的请求注入上下文。独立部署并通过 HTTP 连接 Core 时，默认仍关闭注入。独立路由开启对话采集后，会按会话顺序异步保存已完成的回合。队列满或进程异常退出时，尚未保存的回合可能丢失。",
        "Gateway 支持通过 PC_GATEWAY_REQUEST_TIMEOUT_SECONDS 设置受管请求的总超时时间，默认 180 秒。停机时，PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS 控制等待在途请求完成的时间，默认 25 秒。PC_GATEWAY_SHUTDOWN_EXIT_SECONDS 控制从收到停机信号到进程退出的总时限，默认 30 秒，必须大于等待在途请求完成的时限。三项取值均为 1 到 86400 之间的整数，单位为秒，配置无效时 Gateway 将无法启动。",
        "Chat 用量统计保留服务商返回的缓存命中 token 数。",
        "Gateway 在组装 Chat Completions 和 Responses 请求时减少了对话历史的重复拷贝，保留原有消息格式和工具调用字段。",
        "新增本地基准测试，可对比非流式 Chat 请求直连和经过 Gateway 时的延迟与吞吐量。两条路径执行相同的 Core 检查，并使用响应延迟固定的模拟服务。",
        "假设 Scope ID 为 project-alpha，在工作区内运行 powercontext scope binding set project-alpha --cwd . 即可让支持该功能的宿主共用该绑定。未单独绑定的 Git worktree 会沿用主工作区的绑定。清除共享绑定会影响所有宿主，仍保留旧绑定的宿主可能重新使用各自的绑定。",
        "Desktop 根据所连 Server 的协议、能力和身份确定可用操作。连接支持时，可编辑原子记忆并生成新版本，也可遗忘该条记忆，使其退出日常召回，同时保留历史版本。",
        "OceanBase 和 seekDB 的混合检索减少了数据库往返次数。原子记忆和主题记忆可复用同一份查询向量并行召回。并发写入时，两路检索可能读到不同时间点的数据，每条引用都指向实际采用的版本。在 Server 和 SDK 中，可为 PowerContext 创建的 OceanBase 和 seekDB 引擎配置连接池，默认每个引擎最多使用 32 个连接。",
        "当模型只看到一条符合条件的证据时，Core 可为原子记忆、主题记忆和经验候选补全缺失的引用。同一条来源记录中的多项更正可以分别更新不同主题。对同一条原子记忆的等价修订只写入一次，修订互相冲突时保留原记忆，处理进度也不会前移。",
        "知识库插件支持导入 HTML，并按标题组织 Markdown 和 HTML 分块。默认检索可补充同一文档版本其他章节的相关段落，可按需开启链接展开。旧文档若缺少文档索引，请先核对人工修改并重新处理，再使用链接展开或路径筛选。新增的 XLSX 独立解析器尚未接入工作簿上传或目录导入。",
        "用 DSH_HOME 和 --profile 指定 DSH 插件的安装主目录和目标 profile。Codex 和 Antigravity 在只读 Scope 查询遇到暂时性故障时，可在 Hook 时限内重试一次。Codex 会说明 Scope 检查拒绝工具调用的原因。再次运行 OpenClaw 安装命令时，若替换了正在使用的插件且代码有变更，会重启 OpenClaw Gateway。",
        "Server 在同一次启动中复用已完成的数据校验。查询 Scope 子树时只加载选中的描述信息。对不存在或为空的 seekDB 目标执行只读维护检查时，不再创建锁文件。",
        "SWE-bench Pro 24 题评测报告补充了逐题的主模型请求次数。以网关收到响应为准，对照组（OFF）共计 761 次，启用记忆、CodeGraph 和工作指导后（MCS）为 502 次，减少 34.03%。两组解出了相同的 16 题。统计不含记忆生成等辅助调用。",
        "博客文章可一键分享到 X，自动带上当前语言的标题和链接，链接预览使用文章原始封面。",
        "请一并升级 Server、Gateway、SDK、CLI 和集成。本次升级将 SQLite、seekDB 和 OceanBase 的受管数据库结构从 v1_6_3 升至 v1_6_4，以支持分布式任务处理。即使使用内存队列或 Redis，已有受管数据库也需要执行此次迁移。",
        "主题记忆的提示词定义升级到 v2，内置指令升级到 v3。使用自定义提示词时，请检查示例输出是否包含有证据支持的具体内容。如果示例输出含有占位模板，或仅说明如何协调更新，可能触发 prompt_definition_incompatible。此检查也适用于已保存的提示词。仍可使用只提供指令、不含示例的自定义提示词。",
        "升级前，请确认当前版本、数据库后端和配置支持原地升级。如果数据库中仍有旧版 Artifact 插件的注册记录或数据，或有 Source 写入插件的注册记录，则无法原地升级。",
        "对于符合升级条件的已有数据库，请停止所有写入，同时备份数据库和维护证据目录。SQLite 的 --backup auto 不包含维护证据，请单独保存数据库文件旁以 .pc-migration-state 结尾的目录或指定的 --evidence-dir。离线依次执行 powercontext server db-migrate 的 plan、apply 和 verify，验证通过后再重启。回滚时需成对恢复数据库与升级前的证据目录，再使用旧版 Server 验证。使用知识库时还需备份插件数据库和快照目录。"
      ]
    },
    "installCommand": "uv tool install --force \"powercontext[cli,server]==1.6.4\"",
    "githubUrl": "https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.6.4"
  },
  {
    "version": "v1.6.3",
    "date": "2026-12-14",
    "title": {
      "en": "Per-Scope prompts · Live Chat streaming · Memory processing",
      "zh": "按 Scope 配置提示词 · Chat 实时流式响应 · 记忆处理优化"
    },
    "summary": {
      "en": "Under identical load test conditions, Memory processing throughput increased by 640% in PowerContext v1.6.3 compared with v1.6.2. P95 latency dropped by at least 96% for both writes and recall. You can customize prompts for memory extraction and Profile generation per Scope and check request budgets before model calls. The Gateway can stream eligible Chat Completions replies as they arrive.",
      "zh": "相比 v1.6.2，PowerContext v1.6.3 在同等压测条件下，Memory 处理吞吐提升 6.4 倍，写入与召回 P95 延迟均降低 96% 以上。本版还支持按 Scope 定制记忆提取和画像生成的提示词，并在调用模型前检查请求预算。符合条件的 Chat Completions 请求可通过 Gateway 实时接收流式回复。"
    },
    "changes": {
      "en": [
        "Assign versioned system prompts to individual Scopes. For example, a personal Scope can focus on durable preferences while a team Scope records working agreements. Configure defaults for Atomic Memory, Topic Memory and Profile generation in POWERCONTEXT_SERVER_SYSTEM_PROMPTS before starting the Server. In enforced mode, assigning an entry requires server.admin. Built-in constraints, Scope instructions and examples still apply. If an assigned entry is removed, restore it or clear the assignment to resume affected operations.",
        "Check generation requests against the model context window and output reserve before sending them. Individual operations can impose tighter limits. Embedding adapters split batches to fit the configured token budget and reject a single text that exceeds the limit before dispatch.",
        "The Gateway streams Chat Completions replies as they arrive when an API-key upstream returns HTTP 200 with text/event-stream, Core protection is disabled and Core grants early_release for that streaming request. A Gateway started with an enforcing Core requires a restart to use this permission. The subsequent release check cannot retract delivered bytes. Streams that exceed the buffer limit continue without capture. Other protection modes, Responses and OAuth subscriptions keep buffered delivery.",
        "Install the community Antigravity plugin with powercontext setup antigravity for recall, prompt capture and Scope-bound MCP tools. Kimi Code and ZCode can delegate prompt-time recall to the Gateway. DSH and Pi can send the workspace Scope to the configured Gateway provider, which skips recall and capture when no usable Scope is available.",
        "Browse memories in the active Desktop space, filter by status, inspect a specific revision and copy its citation. Verify and save model settings for a local Server. Desktop also adds an optional preview package for Ubuntu 24.04. Installer signing and installed-platform testing remain separate.",
        "PC-Mate can handle explicit implementation requests in selected Feishu groups. Operators can separately enable github.issueAutoCreate to let members of those groups explicitly request a GitHub issue without per-issue approval. This option defaults to off. Comments and labels still require approval.",
        "Add standalone TXT, CSV, DOCX and PPTX parsers to the knowledge-base plugin. CSV records and PowerPoint slides carry source locations. Uploads and directory imports remain limited to Markdown, PNG, JPEG and WebP.",
        "Allow one_pass Atomic Memory rechecks to cite any Source in the current window. Batch verification of memory projections and evidence, fix a deadlock during concurrent publication and defer initialization of inference clients in spawned workers. On Linux, set POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE=true to let eligible workers handle up to eight assignments per process. The v1.6.3 load test used this setting.",
        "Update health alerts that depend on HTTP 503. When only the local Artifact Processing Supervisor fails, GET /health/ready returns HTTP 200 with status degraded so the API can keep serving traffic. Check artifact_processing_supervisor in the checks object when present. A missing entry means the Supervisor was unobserved. Keep API alerts for HTTP 503 and monitor separate background processes through the Supervisor metric.",
        "Connect an existing Gateway to the reference monitoring stack and use the bundled Grafana 12.4.17 image. The stable release workflow tests Linux amd64 and arm64 Server images before publishing the same archives to Docker Hub, Quay and GHCR. Updating the latest tag requires explicit promotion.",
        "Upgrade Server, Gateway, SDK, CLI and integrations together. The managed schema advances from v1_6_0 to v1_6_3 on SQLite, seekDB and OceanBase. It adds indexed is_requested and is_dirty flags to pc_artifact_processing_intents and derives their values from existing counters. For an eligible existing database, stop all writers and back up both the database and its pre-upgrade maintenance directory before running powercontext server db-migrate offline in plan, apply and verify order. For SQLite, save the adjacent directory (e.g. memory.db.pc-migration-state for memory.db) or the configured --evidence-dir. If you roll back, restore the database and its matching pre-upgrade directory together. Verify with the matching Server version before restarting. Rebuild development databases and maintenance plans created with the unpublished 000 revision.",
        "Database upgrade support is limited to source versions, artifacts, backends and configurations that pass full Server acceptance. The release matrix covers twelve combinations starting from 1.3.0. It does not certify every intervening release. Databases retaining legacy Artifact plugin registrations or data or Source write plugin registrations still have no supported in-place upgrade path."
      ],
      "zh": [
        "按 Scope 绑定带版本的系统提示词。例如，个人空间可侧重长期偏好，团队空间可侧重协作约定。启动 Server 前，通过 POWERCONTEXT_SERVER_SYSTEM_PROMPTS 配置 Atomic Memory、Topic Memory 和 Profile 生成的默认指引。启用权限强制检查时，绑定配置项需要 server.admin 权限。内置约束及各 Scope 的自定义指令和示例继续生效。若删除了仍被绑定的配置项，需恢复该项或解除绑定，相关操作才能继续。",
        "生成请求发出前会检查模型上下文窗口和预留输出空间，各操作还可设置更严格的限额。Embedding 适配器按配置的 token 预算拆分批次，单条文本超限时在发送前拒绝请求。",
        "使用 API Key 对接上游时，若 Core 已关闭保护并对当前 Chat Completions 流式请求授予 early_release，Gateway 可实时转发上游返回的 HTTP 200、text/event-stream 响应。若 Gateway 启动时 Core 处于 enforcing 模式，需重启 Gateway 才能使用该许可。后续放行检查无法撤回已发送的内容。超出缓冲区上限的流式回复会继续转发，但不会被采集。其他保护模式、Responses 和 OAuth 订阅继续缓冲完整响应后再放行。",
        "通过 powercontext setup antigravity 安装社区版 Antigravity 插件，使用记忆召回、提示词采集和绑定 Scope 的 MCP 工具。Kimi Code 和 ZCode 可将提示时召回交给 Gateway。DSH 和 Pi 可向已配置的 Gateway 供应商传递工作区 Scope，无法确定可用 Scope 时，Gateway 跳过召回和采集。",
        "Desktop 可浏览当前空间的记忆，按状态筛选，查看指定版本并复制引用。支持验证和保存本地 Server 的模型设置，并新增可选的 Ubuntu 24.04 预览安装包。安装包签名和各平台安装验收仍需单独完成。",
        "PC-Mate 可处理指定飞书群中明确提出的开发请求。维护者还可单独启用 github.issueAutoCreate，允许这些群的成员通过明确指令创建 GitHub Issue，免去逐条审批。该选项默认关闭，评论和标签操作仍需审批。",
        "知识库插件新增 TXT、CSV、DOCX 和 PPTX 独立解析器，可追溯 CSV 记录和 PowerPoint 幻灯片的来源位置。上传和目录导入仍仅支持 Markdown 及 PNG、JPEG、WebP 图片。",
        "Atomic Memory 的 one_pass 复查可引用当前窗口内任意 Source。批量校验记忆投影和证据，修复并发发布时的死锁，并延后子进程中推理客户端的初始化。Linux 部署可设置 POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE=true，允许符合条件的 Worker 在同一进程内最多处理八个任务。本次压测中，v1.6.3 开启了该选项。",
        "若健康告警只看 HTTP 503，请更新判断条件。仅本地 Artifact Processing Supervisor 异常时，GET /health/ready 返回 HTTP 200，状态为 degraded，API 可继续接收请求。请检查 checks 中的 artifact_processing_supervisor，缺少该字段表示未观测到 Supervisor 状态。保留 API 的 HTTP 503 告警，独立后台进程则通过 Supervisor 指标监控。",
        "可将已有 Gateway 接入参考监控栈，配套 Grafana 镜像升级至 12.4.17。稳定版发布流程先测试 Linux amd64 和 arm64 的 Server 镜像，再将通过测试的同一份镜像归档发布到 Docker Hub、Quay 和 GHCR。latest 标签仍需手动更新。",
        "请协调升级 Server、Gateway、SDK、CLI 和集成。SQLite、seekDB 和 OceanBase 的托管数据库版本由 v1_6_0 升至 v1_6_3。迁移为 pc_artifact_processing_intents 增加带索引的 is_requested 和 is_dirty 标记，并根据已有计数器回填。对于符合升级条件的已有数据库，请先停止所有写入，同时备份数据库和升级前的维护目录，再离线依次执行 powercontext server db-migrate 的 plan、apply 和 verify。SQLite 默认使用数据库文件旁的维护目录（例如 memory.db 对应 memory.db.pc-migration-state），若指定了 --evidence-dir，请备份该目录。回滚时须成对恢复数据库和升级前的维护目录。使用对应版本的 Server 验证通过后再重启。使用未发布的 000 版本创建的开发数据库和维护计划需重建。",
        "数据库升级支持仅限于通过完整 Server 验收的源版本、产物、后端和配置组合。发布验收矩阵覆盖从 1.3.0 出发的十二种组合，无法据此确认所有中间版本的升级路径。仍保留旧版 Artifact 插件登记、数据或 Source 写入插件登记的数据库，依然不支持原地升级。"
      ]
    },
    "installCommand": "uv tool install --force \"powercontext[cli,server]==1.6.3\"",
    "githubUrl": "https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.6.3"
  },
  {
    "version": "v1.6.2",
    "date": "2026-12-07",
    "title": {
      "en": "PC-Mate maintainer agent · Gateway recall · Desktop",
      "zh": "PC-Mate 维护者 Agent · Gateway 召回 · Desktop"
    },
    "summary": {
      "en": "PowerContext v1.6.2 introduces PC-Mate, an independently deployed maintainer agent that connects GitHub and Feishu conversations to repository work: assess requests, consult evidence and memory, implement accepted tasks in isolated Git worktrees, and open pull requests when explicitly enabled. This release also improves Gateway recall, Desktop and processing reliability.",
      "zh": "PowerContext v1.6.2 引入 PC-Mate：独立部署的维护者 Agent，将 GitHub 与飞书中的讨论衔接到仓库工作，识别请求、检索证据与记忆，在隔离的 Git worktree 中处理已接受的任务，并在显式启用后提交 PR。本次还改进 Gateway 召回、Desktop 与处理可靠性。"
    },
    "changes": {
      "en": [
        "Introduce PC-Mate, an always-on repository maintainer agent. It groups related GitHub or Feishu messages, distinguishes questions, bug reports and feature requests, and reads repository instructions, documentation and PowerContext evidence before responding. Accepted implementation tasks run in their own Git worktrees; questions and replies continue the same work item. PC-Mate is an independent Rust program deployed separately from the Python Server and remains under community review.",
        "Connect implementation to review and reusable memory: when explicitly configured, PC-Mate commits and pushes completed work, opens a pull request, invites reviewers and follows up on feedback. It records implementation lessons through the public PowerContext Memory API and recalls them in later work. The default observe mode sends no replies or external writes; GitHub issue, comment and label writes require approval of the exact text. PC-Mate never merges or approves its own PR, and resolving a problem requires an explicit confirmation with evidence.",
        "Add opt-in follow-up recall disambiguation for API upstreams with PC_GATEWAY_CONTEXT_DISAMBIGUATION=on (default off). Eligible turns may add one model call. Queue prepared-context recall token accounting and retain explicit compatibility warnings for legacy Gateway behavior.",
        "Route OpenCode sessions to their exact Scope and register the Gateway as a DSH model route with per-session switching. Read setup-saved credentials in OpenCode and Pi, and add setup --remove to undo one Agent integration.",
        "Allow per-Scope automatic approval of generated Experience and Skill candidates, recording the reviewer while retaining existing proposal read paths. Enabling this setting publishes without human review; Skill export, installation and execution remain explicit operations.",
        "Update Desktop navigation, Memory editing and service visibility. Add per-connection CA trust, open-at-login settings and offline notifications, and improve recovery after invalid connections or Scope access changes. Desktop installer signing and installed-platform qualification remain separate release gates.",
        "Default Server Docker images and Agent installation guidance to embedded seekDB. Improve team installation guidance and managed archive verification. Existing databases still require explicit compatibility checks and offline maintenance; a changed installation default does not migrate data.",
        "Improve spawned worker isolation, background discovery stability and final-attempt Topic Memory rejection reporting. Return redacted 503 responses for invalid inference output, release retained request errors, preserve timeout evidence and recover pending Profile ownership safely.",
        "Add .pluginignore for directory plugin packaging and establish the knowledge-base parser contract and evaluation baseline.",
        "Upgrade Server, Gateway, SDK, CLI and integrations together. This release adds no schema revision: SQLite and MySQL-family managed schema heads remain v1_6_0, with frozen migration resources unchanged. Development databases and plans created with unpublished migrations must be rebuilt. Native migration DDL omits backend-specific storage defaults. Publication requires installed-artifact upgrade acceptance for the declared twelve 1.3.0 source/backend/configuration cases; release preparation does not establish that acceptance."
      ],
      "zh": [
        "引入常驻仓库维护者 Agent PC-Mate。它汇总 GitHub 或飞书中的相关消息，区分问答、缺陷报告和功能请求，结合仓库规范、文档与 PowerContext 证据作出响应。已接受的实现任务在各自的 Git worktree 中执行，遇到问题可追问，并在同一工作项中继续。PC-Mate 是独立于 Python Server 部署的 Rust 程序，目前处于社区评审阶段。",
        "打通实现、评审与经验复用：显式配置后，PC-Mate 可提交和推送已完成的工作、创建 PR、邀请评审并跟进反馈；通过 PowerContext 公共 Memory API 记录实现经验，供后续任务检索。默认 observe 模式不回复、不向外部写入；GitHub Issue、评论和标签写入需审批准确文本。PC-Mate 不合并、不自批 PR，问题解决需由人工携带证据明确确认。",
        "为 API 上游提供可选的追问召回消歧，通过 PC_GATEWAY_CONTEXT_DISAMBIGUATION=on 开启（默认关闭）；符合条件的轮次可能增加一次模型调用。将 prepared-context 召回 token 记账移入队列，并为 Gateway 旧版兼容行为保留明确警告。",
        "将 OpenCode 会话路由到对应的精确 Scope，在 DSH 中将 Gateway 注册为模型路由并支持按会话切换。OpenCode 和 Pi 可读取 setup 保存的凭证，新增 setup --remove 用于移除单个 Agent 的集成配置。",
        "支持按 Scope 自动审批生成的 Experience 和 Skill 候选，记录审批者并保留既有提案的读取路径。开启后将不经人工审阅直接发布；Skill 导出、安装和执行仍需显式操作。",
        "更新 Desktop 导航、Memory 编辑和服务状态展示。新增按连接配置 CA 信任、登录时启动设置和离线通知，改善无效连接或 Scope 权限变化后的恢复。Desktop 安装包签名与安装平台验收仍是独立发布门禁。",
        "Server Docker 镜像和 Agent 安装指引默认使用嵌入式 seekDB。完善团队安装指引和托管归档校验。已有数据库仍需显式兼容性检查和离线维护；安装默认值变化不会迁移数据。",
        "改进派生 Worker 隔离、后台发现稳定性以及 Topic Memory 最后一次尝试的拒绝原因报告。对无效推理输出返回脱敏的 503 响应，释放被保留的请求错误、保留超时证据，并安全恢复待处理的 Profile 所有权。",
        "新增 .pluginignore 用于目录插件打包，并建立知识库解析器契约和评测基线。",
        "Server、Gateway、SDK、CLI 与集成需协调升级。本版本不新增 schema revision：SQLite 与 MySQL 系列后端的托管 schema head 均保持 v1_6_0，冻结迁移资源保持不变。使用未发布迁移创建的开发数据库和维护计划必须重建。原生迁移 DDL 不再携带后端特有的存储默认值。正式发布需通过声明的十二个 1.3.0 源版本、后端与配置组合的安装产物升级验收；发布准备本身不代表已经通过该验收。"
      ]
    },
    "installCommand": "uv tool install --force \"powercontext[cli,server]==1.6.2\"",
    "githubUrl": "https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.6.2"
  },
  {
    "version": "v1.6.1",
    "date": "2026-12-01",
    "title": {
      "en": "Memory processing · Gateway and integration reliability",
      "zh": "记忆处理 · Gateway 与集成可靠性"
    },
    "summary": {
      "en": "PowerContext v1.6.1 improves Atomic Memory processing, Gateway conversation handling, installation and integration reliability, and processing visibility.",
      "zh": "PowerContext v1.6.1 改进 Atomic Memory 处理、Gateway 对话处理、安装与集成可靠性，以及处理状态的可见性。"
    },
    "changes": {
      "en": [
        "Improve Atomic Memory one_pass completeness, candidate retention and prefixed keep-check error handling.",
        "Improve Gateway conversation replay and context deduplication, route model requests to explicit Scopes, and support host-marked internal requests. Extend cost guidance and cached-prefix reuse to Chat Completions; actual savings depend on provider cache behavior.",
        "Install the Gateway alongside the CLI with verified native release binaries. Improve Gateway-owned recall across integrations, linked Git worktree bindings, completion-aware outcome guidance and recognized-credential redaction.",
        "Expose Content Source metadata and configurable size limits, show Source consumption and Topic Memory processing status in the Dashboard, and support viewing and editing Profile generation prompts.",
        "Harden request-body admission and remote Skill enrollment, validate Source scheduling, and clarify offline maintenance when widening Processing capabilities.",
        "Configure per-Artifact and per-query tag limits with POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_PER_ARTIFACT (default 32, maximum 256) and POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_QUERY_LABELS (default 16, maximum 64). Changes take effect after Server restart.",
        "Upgrade Server, Gateway, SDK, CLI and integrations together. This release adds no schema revision; the managed schema head remains v1_6_0. Databases at earlier released schema revisions require explicit offline maintenance; databases created with unpublished migrations must be rebuilt. Installed-artifact upgrade acceptance is required for each supported source, backend and configuration; release preparation alone does not establish that acceptance."
      ],
      "zh": [
        "改进 Atomic Memory one_pass 操作完整性、候选保留和前缀提取路径的 keep-check 错误处理。",
        "完善 Gateway 对话重放与上下文去重，将模型请求路由到显式 Scope，并支持 Host 标记内部请求。将成本引导和缓存前缀复用扩展到 Chat Completions；实际节省取决于供应商缓存行为。",
        "随 CLI 安装经过校验的 Gateway 原生发布二进制。完善各集成中由 Gateway 负责的召回、Git worktree 工作区绑定、任务完成结果引导和已识别凭证的脱敏。",
        "提供 Content Source 元数据和可配置的大小限制，在 Dashboard 中展示 Source 消费进度与 Topic Memory 处理状态，并支持查看和编辑 Profile 生成提示词。",
        "加强请求体准入和远程 Skill 登记限制，校验 Source 调度配置，并在扩展 Processing 能力时明确提示所需的离线维护。",
        "通过 POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_PER_ARTIFACT 配置单个 Artifact 的标签上限（默认 32，最高 256），通过 POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_QUERY_LABELS 配置单次查询的标签上限（默认 16，最高 64）。配置修改在 Server 重启后生效。",
        "Server、Gateway、SDK、CLI 与集成需协调升级。本版本不新增数据库迁移，托管数据库的 schema head 保持为 v1_6_0。处于更早已发布 schema revision 的数据库需要显式离线维护；使用未发布迁移创建的数据库必须重建。每个受支持的源版本、后端和配置组合均需通过安装产物升级验收；发布准备本身不代表已经通过该验收。"
      ]
    },
    "installCommand": "uv tool install --force \"powercontext[cli,server]==1.6.1\"",
    "githubUrl": "https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.6.1"
  },
  {
    "version": "v1.6.0",
    "date": "2026-11-23",
    "title": {
      "en": "Knowledge bases debut · Stable Gateway with cache-aware token savings",
      "zh": "知识库首次发布 · Gateway 正式版，复用缓存节省 token"
    },
    "summary": {
      "en": "PowerContext v1.6.0 introduces knowledge bases and the stable Gateway. Import existing documents into searchable, revisioned knowledge bases, and reuse the Agent conversation's cached prefix to reduce uncached input for memory extraction. Plugin hot reload, Source collection and clearer processing diagnostics complete the release.",
      "zh": "PowerContext v1.6.0 首次发布知识库，并推出 Gateway 正式版。将已有文档导入可检索、可追溯版本的知识库；复用 Agent 对话的缓存前缀，减少记忆提取时重复支付的非缓存输入。本次还带来插件热重载、Source 采集和更清晰的处理诊断。"
    },
    "changes": {
      "en": [
        "Introduce the knowledge-base plugin: organize spaces and knowledge bases, upload Markdown and PNG/JPEG/WebP images or import from allowed Server directories, and use OCR, revisioned chunks and hybrid retrieval. Inspect processing, test retrieval, edit chunks, forget documents and reprocess them in the Dashboard. Exact document revisions retain their evidence and historical chunks. SQLite, seekDB and OceanBase are supported; install the optional knowledge-base dependencies and plugin explicitly. PDF/Office ingestion and generated answers are outside this release.",
        "Release the stable Gateway with optional cache-aware Atomic Memory extraction for Responses conversations. Append extraction instructions to the exact Agent request and final response, preserving the provider-cache prefix. Core uses this path only when its estimate is cheaper than normal extraction; otherwise it falls back. Prefix extraction is enabled by default for supported Gateway upstreams; capture remains opt-in and the Server extraction URL must be configured. Responses requests include built-in cost guidance by default. Set PC_GATEWAY_PREFIX_EXTRACTION=off or PC_GATEWAY_STEERING=off to disable the respective feature. Codex subscriptions support it only with a confirmed non-enforcing Core and use the same subscription account; other subscriptions use normal extraction. Cache hits reduce billed uncached input, not necessarily total input tokens. Cache misses and fallback calls can add cost, and no fixed saving percentage is promised.",
        "Add one_pass Atomic Memory processing and allow its multi-step conversation to run after the cached Agent prefix. It keeps extraction, related-memory reconciliation and re-checks in one conversation, with Core validation before publication. The prefixed path also sends compared existing memories to the Agent model/account. Quality and total cost depend on the workload, model and cache behavior. Configuring the Server extraction callback URL defaults processing to one_pass unless a mode is explicitly set; other Server deployments and direct SDK use retain per_candidate.",
        "Hot-reload directory plugins from validated snapshots, run plugin-owned data upgrades before activation, and expose declared plugin routes through OpenAPI and MCP. Collect Sources with Server and device runners using centrally managed targets. Plugins own their data and upgrade logic; back up plugin databases and local snapshots together with Core storage.",
        "Expand provider-specific OAuth subscription adapters and add a Deep Agents integration. Improve DSH companion-memory support, long-prompt recall, credential forwarding and shared prompt-privacy handling across integrations. Subscription routes retain their documented protocol and protection limits; provider/account usage rules still apply.",
        "Make processing failures and recall decisions easier to inspect in the Dashboard, including publication, model-usage accounting and provider failures. Retain same-execution prepare diagnostics separately from Sources and public body-free Receipts. These private diagnostics can contain queries and candidate/final text and have no automatic expiry. Expose Experience recurrence effectiveness as a read-only projection.",
        "Improve long-candidate recall of short related memories, wait for Source configuration locks, allow Source capture during Experience incubation, drain pending usage writes more reliably, preserve distinct terminal Gateway turns, and forward session-id to the Codex subscription endpoint for conversation continuity.",
        "Upgrade Server, Gateway, SDK, CLI and integrations together. Freeze the cumulative migration as v1_6_0 after the v1_5_0_006 Source collection revision; the 1.6.0 schema head is v1_6_0. This adds the private prepare-diagnostics store without backfilling historical queries. Existing managed databases require explicit maintenance. Databases with retained legacy plugin registrations/data still have no supported in-place upgrade path; uninstalling a plugin does not remove those records. Database upgrade support is limited to source-version, target-artifact, backend and configuration combinations that pass full Server acceptance."
      ],
      "zh": [
        "首次发布知识库插件：按空间和知识库组织资料，上传 Markdown、PNG/JPEG/WebP 图片，或从允许的 Server 目录导入，通过 OCR、版本化分块和混合检索查找内容。在 Dashboard 中查看处理状态、测试召回、编辑分块、遗忘文档和重新处理，精确文档版本保留证据与历史分块。支持 SQLite、seekDB 和 OceanBase；需要显式安装知识库可选依赖和插件。本次不包含 PDF/Office 导入和答案生成。",
        "发布 Gateway 正式版，为 Responses 对话提供可选的缓存感知 Atomic Memory 提取。在 Agent 的精确请求和最终响应后追加提取指令，保留供应商可复用的缓存前缀。Core 仅在估算比常规提取更便宜时采用此路径，否则回退。Gateway 对支持的上游默认开启前缀提取，采集仍需显式开启，并配置 Server 的提取地址。Responses 请求默认包含内置成本引导指令；可分别设置 PC_GATEWAY_PREFIX_EXTRACTION=off 或 PC_GATEWAY_STEERING=off 关闭对应功能。Codex 订阅仅在确认 Core 未强制执行保护时支持此路径，使用同一订阅账户；其他订阅仍走常规提取。缓存命中减少按非缓存价格计费的输入，不一定减少输入 token 总量；缓存未命中和回退调用可能增加成本，不承诺固定节省比例。",
        "新增 one_pass Atomic Memory 处理模式，并支持在 Agent 缓存前缀后运行其多步对话。提取、相关记忆协调和复查在同一对话中完成，发布前仍由 Core 校验。前缀路径还会将参与比较的已有记忆发送给 Agent 使用的模型和账户。质量和总成本取决于负载、模型与缓存情况。配置 Server 提取回调地址后，未显式设置处理模式时默认使用 one_pass；其他 Server 部署和直接使用 SDK 时仍默认使用 per_candidate。",
        "目录插件可从校验后的快照热重载，激活前运行插件自有的数据升级，并通过 OpenAPI 和 MCP 暴露声明的路由。Server runner 与设备 runner 可按集中管理的目标采集 Source。插件负责自身数据和升级逻辑；备份时需同时保留 Core 存储、插件数据库和本地快照。",
        "扩展各供应商的 OAuth 订阅适配器，新增 Deep Agents 集成。完善 DSH 伴侣记忆、长提示词召回、凭证转发，以及跨集成共享的提示词隐私处理。订阅路由仍受文档列明的协议与保护限制约束，并遵循供应商和账户的用量规则。",
        "在 Dashboard 中更清晰地查看处理失败和召回决策，包括发布失败、模型用量记账失败和供应商失败。将同次执行的上下文准备诊断独立于 Source 和公开的不含正文的 Receipt 保存；这些私有诊断可能包含查询及候选和最终文本，且不会自动过期。新增 Experience 重复出现效果的只读视图。",
        "改进长候选对短相关记忆的召回，等待 Source 配置锁，允许在 Experience 孵化期间采集 Source，更可靠地完成待写入的用量记录，保留 Gateway 中不同的终结回合，并向 Codex 订阅端点转发 session-id 以维持会话连续性。",
        "Server、Gateway、SDK、CLI 与集成需协调升级。累计迁移冻结为 v1_6_0，接在 Source 采集迁移 v1_5_0_006 之后；1.6.0 的 schema head 为 v1_6_0。该迁移新增私有上下文准备诊断存储，不回填历史查询。已有托管数据库需要显式维护。仍保留旧插件登记或数据的数据库没有受支持的原地升级路径，卸载插件不会删除这些记录。数据库升级支持仅限于通过完整 Server 验收的源版本、目标产物、后端与配置组合。"
      ]
    },
    "installCommand": "uv tool install --force \"powercontext[cli,server]==1.6.0\"",
    "githubUrl": "https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.6.0"
  },
  {
    "version": "v1.5.2",
    "date": "2026-11-16",
    "title": {
      "en": "Faster memory · Native observability · Easier integrations",
      "zh": "更高效的长期记忆 · 原生可观测性 · 更易用的集成"
    },
    "summary": {
      "en": "PowerContext v1.5.2 makes Agent long-term memory more efficient, transparent and easier to use, with single-Server performance improvements, native Dashboard observability, stronger Desktop and plugin support, OAuth subscription transports, and more reliable cross-tool handoffs.",
      "zh": "PowerContext v1.5.2 让 Agent 的长期记忆更高效、更透明，也更易用。本次更新围绕单 Server 性能、Dashboard 原生可观测性、Desktop 与插件体验、OAuth 订阅传输，以及更可靠的跨工具交接展开。"
    },
    "changes": {
      "en": [
        "Improve single-Server efficiency through batched writes, reusable query structures, optimized vector conversion, and fewer repeated computations and database round trips. Maintainer-provided release measurements report approximately 190% higher write throughput, 171% higher query throughput, and 64%–67% lower CPU cost than v1.5.1. These measurements were not rerun during release preparation. The repository does not include the workload, hardware, concurrency, sample count, measurement date or reproduction command for these figures; they are not independently reproducible release acceptance evidence or a throughput guarantee for every deployment or end-to-end model extraction.",
        "Add native Dashboard observability views for processing progress, failure diagnostics, Token usage and runtime state. Inspect saved Sources, generated Artifacts, Dream inputs and outputs, and read-only processing status. Historical Sources without a recorded save time retain an unknown value.",
        "Improve Desktop local Server installation, recovery and management, package independent Ops resources, and add Linux systemd --user service integration. Protocol checks and local setup support do not replace signed-installer or clean-machine platform acceptance.",
        "Load directory plugins that generate, render, search and change their own Artifacts, with plugin APIs and sandboxed Dashboard pages. Plugins can declare their own Source types. Plugins also gain per-plugin databases on OceanBase and seekdb (`powercontext_plugin_<name>`), Dashboard forwarding to their own Artifact API, Scope listing limited to their own readable Scopes, and fixes for user-change evidence and write/governance consistency. Hot reload, plugin data upgrades, plugin MCP tools and standalone Source collection are not included.",
        "Add Gateway alpha OAuth subscription transports and improve request deadlines, cancellation and bounded shutdown. Provider capabilities differ: Gemini context injection is disabled, and Claude CLI is single-turn/text-only and unavailable under enforcing or unknown Core protection. Gateway continues to buffer complete responses for inspection.",
        "Persist and recover DSH handoff deliveries, expose connection status and update checks, and embed the Dashboard in the sidebar. Add the Claude Desktop Code handoff adapter; native launch stays disabled by default until the receiving environment can be verified. Offer optional PowerContext long-term memory for dsh-pet.",
        "Strengthen privacy handling in DSH automatic recall and capture, request confirmation for OpenCode writes under default permissions, and detect Memory protocol mismatches across Hosts. Improve Codex setup, preserve OpenClaw project bindings during capture, and checkpoint in-session auto-compaction.",
        "Bound Topic Memory related history, preserve the healthy processing prefix before a failing or oversized look-ahead, and prevent concurrent head conflicts from consuming window attempts. Keep Memory merges within the tag limit and allow portable Source exports to retain recorded absolute working directories.",
        "Upgrade Server, SDK, CLI and integrations together. The directory-plugin framework replaces the previous managed plugin APIs and configuration. Migration v1_5_0_005 refuses databases that retain old plugin registrations or data. There is currently no supported in-place upgrade path for these databases. Unloading plugins, deleting plugin directories, or exporting archives does not clear the retained framework records, even when no Artifacts were generated. Keep the database on the previous version until a supported migration is available. A separate fresh database can use the new version, but this does not migrate old plugin data; do not manually delete framework records to bypass the check. Portable Artifact revision records use schema version 3 and still restore version 2. Database upgrade support is limited to source-version, target-artifact, backend and configuration combinations that pass full Server acceptance.",
        "Update imports from `powercontext.server.authz` to `powercontext.builtin.authz`, from `powercontext.cli.env_file` to `powercontext.env_file`, and from `powercontext.cli.inference_notice` to `powercontext.server.inference_notice`. `powercontext.paths.default_scheduler_path` has been removed. The `scheduler_path` argument is deprecated and ignored; passing a non-None value emits `DeprecationWarning`. Remove that argument from runtime construction."
      ],
      "zh": [
        "通过批量写入、查询结构复用、向量转换优化，以及减少重复计算和数据库往返，提升单 Server 的处理效率。维护者提供的发布测量结果相比 v1.5.1，写入吞吐提升约 190%，查询吞吐提升约 171%，CPU 成本降低 64%–67%。本次发布准备未重新运行这些测量。仓库未提供这些数字对应的负载、硬件、并发数、样本数、测量日期或复现命令；它们不构成可独立复现的发布验收证据，也不代表所有部署或端到端模型提取的吞吐保证。",
        "新增 Dashboard 原生可观测性面板，集中展示记忆处理进度、异常诊断、Token 用量和运行状态。可查看已保存的 Source、生成的 Artifact、Dream 输入输出，以及只读处理状态；历史 Source 未记录保存时间时仍显示未知。",
        "完善 Desktop 本地 Server 的安装、恢复与管理，打包独立 Ops 资源，并新增 Linux systemd --user 服务集成。协议检查与本地安装支持不替代签名安装包和各平台干净机器验收。",
        "支持从目录加载插件，由插件生成、展示、搜索和修改自身 Artifact，并提供插件 API 与沙箱化 Dashboard 页面。插件可声明自身 Source 类型。 插件还支持 OceanBase 与 seekdb 独立数据库（`powercontext_plugin_<name>`）、Dashboard 转发自身 Artifact API，以及仅列出自身可读 Scope，并修复用户修改证据和写入与治理状态的一致性问题。本次不包含热重载、插件数据升级、插件 MCP 工具和独立 Source 采集。",
        "Gateway alpha 新增 OAuth 订阅传输支持，完善请求超时、取消和有界关闭。各 Provider 能力不同：Gemini 不启用上下文注入，Claude CLI 仅支持单轮文本，且在 Core 保护处于强制执行或未知状态时不可用。Gateway 仍缓冲完整响应以完成检查。",
        "DSH 支持交接投递的持久化与恢复、连接状态与更新检查，并在侧栏嵌入 Dashboard。新增 Claude Desktop Code 交接适配器；在能够验证接收环境前，原生启动默认保持禁用。为 dsh-pet 提供可选的 PowerContext 长期记忆能力。",
        "加强 DSH 自动召回与采集中的隐私保护，在 OpenCode 默认权限下要求写入确认，并检测跨 Host 的 Memory 协议不匹配。完善 Codex 安装，保留 OpenClaw 采集时的项目绑定，并为会话内自动压缩记录检查点。",
        "限制 Topic Memory 相关历史候选规模，在后续内容失败或过大时保留可正常处理的前缀，并避免并发版本冲突消耗窗口尝试次数。保证 Memory 合并不超过标签上限，支持导出记录了绝对工作目录的 Source。",
        "Server、SDK、CLI 与集成需协调升级。目录插件框架替换旧的托管插件 API 与配置。迁移 v1_5_0_005 会拒绝仍保留旧插件登记或数据的数据库；这些数据库目前没有受支持的原地升级路径。卸载插件、删除插件目录或导出归档不会清除框架保留的记录，即使没有生成 Artifact 也是如此。请保留数据库并继续使用旧版本，等待受支持的迁移方案。可以使用独立的新数据库运行新版本，但这不会迁移旧插件数据；不要手工删除框架记录来绕过检查。可移植 Artifact 修订记录使用 schema version 3，并继续支持恢复 version 2。数据库升级支持仅限于通过完整 Server 验收的源版本、目标产物、后端与配置组合。",
        "将导入路径 `powercontext.server.authz` 改为 `powercontext.builtin.authz`，`powercontext.cli.env_file` 改为 `powercontext.env_file`，`powercontext.cli.inference_notice` 改为 `powercontext.server.inference_notice`。`powercontext.paths.default_scheduler_path` 已移除。`scheduler_path` 参数已废弃且被忽略；传入非 None 值会发出 `DeprecationWarning`。请从运行时构造调用中移除该参数。"
      ]
    },
    "installCommand": "uv tool install --force \"powercontext[cli,server]==1.5.2\"",
    "githubUrl": "https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.5.2"
  },
  {
    version: 'v1.5.1',
    date: '2026-11-09',
    title: {
      en: 'Traceable memory evidence · Subscription providers · Gateway and deployment improvements',
      zh: '可追溯的记忆证据 · 订阅模型接入 · Gateway 与部署体验改进',
    },
    summary: {
      en: 'PowerContext 1.5.1 retains versioned Source evidence and citation positions, protects time qualifiers during automatic Memory processing, and reduces unrelated reconciliation work. It adds Codex and GitHub Copilot subscription providers, managed monitoring, release-aware installers, and clearer Desktop connection and Scope guidance. Gateway alpha gains stronger authentication, bounded request handling, code-evidence reuse, and content-free call records.',
      zh: 'PowerContext 1.5.1 保留版本化 Source 证据与引用位置，在自动记忆处理中保护时间限定信息，并减少无关内容的协调调用。新增 Codex 与 GitHub Copilot 订阅模型接入、托管监控和按版本安装脚本，完善桌面端连接与 Scope 引导。Gateway alpha 加强认证与请求限制，支持代码证据复用，并输出不含正文的调用记录。',
    },
    changes: {
      en: [
        'Retain Source evidence declarations and snapshots bound to exact Atomic Memory revisions. Historical declarations remain inspectable after registration changes and projection rebuilds; undeclared or unverifiable declarations stay neutral. This adds no trust-based ranking or write authority. Preserve Source sequence or line-range locators through citations and readback.',
        'Declare complete, partial or unknown coverage for supported Hermes and Gateway capture projections, with bounded reason codes. Coverage describes the projected content, not completeness of the original conversation, authority, consent or generation eligibility. Historical captures are not backfilled.',
        'Require automatic extraction and reconciliation to retain supported ISO time qualifiers from selected evidence. Reject exact redundant revisions and recover within the existing correction policy without discarding genuinely new facts. Existing undated memories are not backfilled; semantic equivalence and other date formats still depend on model judgment.',
        'With built-in prompts, compare earlier candidates from the same Source window only when they meet the existing related-memory threshold. Vector mode can add embedding work, so fewer reconciliation calls do not establish lower total cost. OceanBase uses native minimum_should_match filtering when supported and retains the legacy path otherwise.',
        'Use openai-codex:<model> with an existing file-backed Codex CLI login or github-copilot:<model> with an existing OAuth token and a Chat Completions model for Memory, Experience and Profile generation. Topic Memory, Dream and built-in inference protection are unsupported for these providers. Codex CLI owns credential renewal; Server and workers reload its login file without refreshing or modifying it.',
        'Strengthen Gateway alpha model-route authentication: non-loopback listeners require a valid key and rejected credentials are handled before body consumption. Core fallback retains its own authentication. Align rendered-request and buffered-response limits with Core inspection capacity, preserve native protocol behavior, and export bounded body-free JSONL records with explicit attempts, release outcomes and unknown usage.',
        'Allow prepared-context reuse to include code evidence, revalidating only the cited files before sending. Gateway code injection remains opt-in and can refresh stale evidence once before a provider send. Gateway alpha still buffers complete responses for inspection; it does not provide real-time token streaming or guarantee client receipt from its delivery observations.',
        'Add opt-in managed monitoring with Grafana, Prometheus, Loki, Tempo and the OpenTelemetry Collector, plus an optional Phoenix profile. The observability CLI installs, checks or connects monitoring for existing Servers and exposes service, Scope, processing and Provider diagnostics without content or credentials. Gateway stdout evidence requires separate collection.',
        'Guide Desktop users from Overview through an existing Server connection, exact Scope selection and the Memory workspace. Add current-Scope inventory and usage, session diagnostics and Runtime observations. Explicit readiness probes are separate from lightweight identity validation and authorized Memory operations. Local setup integration, signed installers and native distribution acceptance remain separate release requirements.',
        'Provide Bash and PowerShell installers that provision prerequisites, select an exact or latest stable release, support independent download mirrors, and align selected Agent integrations with the installed release. Windows remains experimental. Add DSH npm packaging and Desktop v4 message support; registry availability requires successful package publication and first-publisher setup.',
        'Add experimental MiniMax setup, configuration and diagnostics, target Bub 0.6.1, and allow Codex and OpenCode users to disable prompt-time recall independently of capture. Share packaged Skills and Python helpers, preserve explicit Memory kinds, improve Scope failure reporting, and remove duplicate adapter trust notices while retaining Server trust policy and historical-context boundaries. Official MiniMax 0.6.9/0.7.2 plugin-only invocation remains unqualified in the documented affected environment.',
        'Authenticate protected Server requests before reading bodies, reject blank Scope identifiers on Dream, tag and state routes, drain failed SQLite connection workers, and support ownership migration when enabling access enforcement. Add safe Topic Memory failure diagnostics and improve website Markdown exports, SEO, build resource use and release packaging checks.',
        'Upgrade Server, SDK, CLI and integrations together. Source evidence and locator storage add registered migrations through v1_5_0_004; these immutable schema revision names retain their original 1.5.0 numbering. The HTTPX2 provider transition also affects SDK callers injecting MiniMax embedding or Jev reranking clients.',
      ],
      zh: [
        '保留绑定到 Atomic Memory 精确版本的 Source 证据声明与快照。登记信息变化或投影重建后，仍可核查历史声明；缺少声明或声明无法验证时保持中性，不增加基于信任的排序权重或写入权限。引用与读回保留 Source 序号或行范围定位信息。',
        'Hermes 与 Gateway 为受支持的采集投影声明完整、部分或未知的覆盖状态，并提供有界原因码。覆盖声明只描述投影内容，不代表原始对话完整、内容权威、用户同意或生成资格；历史采集记录不回填。',
        '自动提取和协调必须保留所选证据中受支持的 ISO 时间限定信息。拒绝内容完全相同的冗余修订，并按已有纠正策略恢复，保留真正新增的事实。已有无日期记忆不回填；语义等价判断及其他日期格式仍依赖模型判断。',
        '使用内置 Prompt 时，同一 Source 窗口中的前序候选仅在满足已有相关记忆阈值时参与比较。向量模式可能增加 Embedding 工作，因此协调调用减少不等于总成本降低。OceanBase 在支持时使用原生 minimum_should_match 过滤，否则保留原有路径。',
        '通过 openai-codex:<model> 复用已有、保存在文件中的 Codex CLI 登录，或通过 github-copilot:<model> 使用已有 OAuth token 与 Chat Completions 模型，支持 Memory、Experience 和 Profile 生成。这两类 Provider 不支持 Topic Memory、Dream 及内置推理保护。凭据续期由 Codex CLI 负责；Server 与 Worker 每次请求重新读取登录文件，不刷新或改写凭据。',
        '加强 Gateway alpha 模型路由认证：非回环监听必须配置有效密钥，在读取请求正文前拒绝无效凭据；转发到 Core 的请求仍遵守 Core 自身认证。最终请求与响应缓冲限制对齐 Core 检查容量，保留原生协议行为，并输出有界、不含正文的 JSONL 调用记录，明确尝试、放行结果及未知用量。',
        '上下文复用支持代码证据，发送前仅重新验证被引用的文件。Gateway 代码注入仍需显式启用，证据过期时可在发送到 Provider 前刷新一次。Gateway alpha 仍缓冲完整响应以完成检查，不提供实时逐 token 流式输出；交付观测也不证明客户端已收到内容。',
        '提供可选的托管监控，包括 Grafana、Prometheus、Loki、Tempo、OpenTelemetry Collector 和可选 Phoenix。observability CLI 为已有 Server 安装、检查或连接监控，展示服务、Scope、处理进度及 Provider 诊断，不记录正文或凭据。Gateway 标准输出中的调用证据需单独采集。',
        '桌面端 Overview 引导用户连接已有 Server、选择精确 Scope 并进入记忆工作区，增加当前 Scope 的库存与用量、会话诊断及 Runtime 观测。显式就绪检查与轻量身份验证、获授权的记忆操作分开。本地安装整合、签名安装包及原生发行验收仍需独立完成。',
        '新增 Bash 与 PowerShell 安装脚本，准备依赖、选择精确版本或最新稳定版、分别配置下载镜像，并让所选 Agent 集成与已安装发行版本一致。Windows 仍为试验性支持。增加 DSH npm 打包和 Desktop v4 消息兼容；npm 可用性取决于成功发布及首次发布者配置。',
        '新增试验性 MiniMax 安装、配置与诊断，适配 Bub 0.6.1，允许 Codex、OpenCode 单独关闭提示时召回而保留采集。共享打包的 Skill 和 Python 辅助代码，保留显式 Memory 类型，完善 Scope 失败提示，并在保留 Server 信任策略与历史上下文边界的前提下移除重复的适配器提示。官方 MiniMax 0.6.9/0.7.2 在已记录的受影响环境中，仍未通过仅插件路径的调用验收。',
        'Server 对受保护请求先认证再读取正文；Dream、标签和状态路由拒绝空白 Scope 标识；清理失败的 SQLite 连接 Worker；启用访问强制检查时支持所有权迁移。增加安全的 Topic Memory 失败诊断，并改进网站 Markdown 导出、SEO、构建资源使用和发布打包检查。',
        'Server、SDK、CLI 与集成需协调升级。Source 证据和定位信息增加登记迁移，推进至 v1_5_0_004；这些不可变 schema revision 保留原始 1.5.0 编号。HTTPX2 Provider 迁移也影响自行注入 MiniMax Embedding 或 Jev 重排客户端的 SDK 调用方。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==1.5.1"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.5.1',
  },
  {
    version: 'v1.5.0',
    date: '2026-11-02',
    title: {
      en: 'Source and Artifact plugins · Gateway alpha · Historical database migrations',
      zh: 'Source 与 Artifact 插件 · Gateway alpha · 历史数据库迁移',
    },
    summary: {
      en: 'PowerContext 1.5.0 adds managed Source and Artifact plugins, content-free preparation receipts, and a metadata-only Atomic Memory manifest. The Rust PowerContext Gateway debuts in alpha with memory injection and inference admission checks. Migration tooling adds normalization for unmanaged historical Server storage on SQLite, seekDB, and OceanBase, subject to the release upgrade restrictions below. Desktop and local Ops improve connection and Scope selection, identity recovery, credential storage, and managed-runtime installation and repair.',
      zh: 'PowerContext 1.5.0 新增受管 Source 与 Artifact 插件、不含正文的上下文准备回执，以及仅返回元数据的 Atomic Memory 清单。Rust PowerContext Gateway 以 alpha 版本推出，支持记忆注入与推理准入检查。迁移工具增加 SQLite、seekDB 和 OceanBase 未受管历史 Server 存储的归一化能力，使用范围仍受下述发行升级限制约束。桌面端与本地 Ops 完善连接和 Scope 选择、身份恢复、凭据存储，以及受管运行环境的安装与修复。',
    },
    changes: {
      en: [
        'Extend Source ingestion with trusted local plugins for synchronous writes and ongoing collection. Hosts discover capabilities and manage collection targets through the public MCP; separate collect Runtimes retain checkpoints and explicit lifecycle state. Plugin loading requires deployment administration, and local collect process management currently requires Linux.',
        'Generate custom Artifact families with managed plugins, versioned schemas, exact Source lineage, and declared text or vector search. Administrators load, enable, disable, reload, or unload bindings; initial registrations are disabled. Saved results remain readable when generation is disabled or plugin code is removed. Included incident-report and ticket-summary examples demonstrate the workflow.',
        'Request include_receipt during context preparation to inspect selected exact revisions, retrieval and fallback modes, omissions, configuration, and stage timings without returning query or evidence bodies. Receipts are bounded, ephemeral diagnostics; unavailable or oversized receipts leave the original prepared context usable. Normal host injection keeps the default response shape.',
        'Browse a bounded, paginated Atomic Memory manifest before reading selected exact revisions. New writes retain a short description, with a text preview for explicit writes and descriptions generated within existing extraction calls. Historical descriptions can remain absent; reading the manifest never generates summaries. Extraction instructions also preserve subject, scope, and applicability when facts concern different entities.',
        'Opt in to final inference request and complete-response checks at owned provider transports. Enforcing mode refuses forbidden content or incomplete inspection; disabled remains the default. Public context admission and short-lived exact Atomic Memory reuse proofs let external executors check their final payloads and current permissions. This protection does not provide general-purpose redaction or a provider cache.',
        'Introduce the optional Rust PowerContext Gateway in alpha, with OpenAI-compatible Chat Completions and Responses endpoints, request checks before sending, and complete-response checks before release. Opt-in memory injection for Chat Completions and capture of turns that pass release checks support later recall; both are disabled by default. Build and run the Gateway separately, either standalone or alongside Core over a private Unix domain socket. The alpha buffers complete responses for inspection and does not provide real-time token streaming to clients. Its APIs and behavior may change.',
        'Configure reversible input encoding separately for Atomic Memory extraction/reconciliation and Experience generation/incubation. Shadow mode sends original inputs; experimental active mode selects an exactly restorable, smaller representation when eligible. Encoding is off by default and does not establish equivalent model understanding, privacy redaction, or lower total task cost.',
        'Guide Desktop connection activation into exact Scope selection and gate each action on discovered operation compatibility. Revalidate Server and Principal identity around private reads and writes; identity changes clear active context, while uncertain writes retain a read-only recovery draft. Add bounded session diagnostics and Linux Secret Service credential storage, with an explicit session-only option when persistent storage is unavailable.',
        'Install and repair fixed managed local Server runtimes through independent Ops preflight and apply operations, with a constrained native Desktop bridge. Repair preserves configuration and data and leaves the service stopped. Existing managed SQLite startup checks use a private main-file and WAL snapshot through the exact target bundle. Resource candidates remain unqualified; a public production catalog and clean-machine native distribution acceptance are separate requirements.',
        'Add experimental Cindy scoped recall and automatic memory hooks, with a separate native MCP connection for the full tool catalog. Tighten pre-compaction lifecycle handling, bound recall queries in Pi, OpenCode, DSH, and Bub, run Codex SessionStart on forked sessions, and support Claude Code hooks on the macOS system Python 3.9.',
        'Bound all query-embedding waits within one context preparation budget and reduce repeated reads in Candidate review, Experience incubation, Handoff Reports, and archive compatibility checks. Add durable recovery intents for external ownership writes, safe processing failure classifications, and Code publication journals that keep newly orphaned generations reclaimable. Identical rendered code evidence no longer changes with query time.',
        'Deploy API and background roles on Kubernetes using the new Helm chart with an external OceanBase database, pinned image, existing Secrets, and explicit database initialization. Linux and macOS Servers can also use a private Unix domain socket for same-user proxies. Socket transport retains authentication and requires explicit external-scheme configuration for HTTPS Dashboard access.',
        'Default new seekDB and OceanBase selections to the powercontext database while preserving explicit database names. Legacy seekDB data in test requires selecting that database explicitly; no data is moved automatically. Provision only confirmed missing databases during authorized initialization, preserve read-only maintenance, and improve seekDB restart recovery and OceanBase full-text schema reflection.',
        'Add a bilingual website blog with author profiles and evaluation tooling for recovery from failed MCP calls, capture ownership, and encoded-input quality. Evaluation fixtures and published measurements do not certify every Agent host, model, or native platform.',
        'Upgrade Server, Python SDK, CLI, and integrations together: older clients reject the new context capability field even when protection is disabled. Prepare requests no longer accept explain, and responses no longer include top-level reason; use include_receipt and receipt.retrieval.searches[].fallback_reason, checking that the optional receipt is present. Update custom Atomic Memory prompts for the v2 extraction/reconciliation definitions.',
        'Add recognition and normalization of unmanaged historical Server storage through server db-migrate on SQLite, embedded seekDB, and OceanBase. Inspect the actual structure and data state before joining the existing migration chain, preserving Scope identities and compatible extensions. Reuse legacy Memory-to-Atomic and Processing conversions, with read-only plans, existing backup and verification requirements, SQLite rollback, and recoverable native DDL operations. Legacy Memory conversion with vector search requires the configured embedding provider during apply; existing Atomic embeddings remain preserved. Historical normalization does not expand the installed-release acceptance matrix or certify every legacy layout.',
        'Existing managed databases require explicit migration for owner recovery, Atomic Memory descriptions, Source plugin registrations, and Artifact plugin storage through v1_5_0_001. Normal publication requires all twelve installed-1.3.0 upgrade combinations across SQLite, embedded seekDB, and OceanBase, including both seekDB Code configurations, against the exact target artifact. No intermediate release is added automatically; the registered 1.4.0 bridge remains outside that acceptance matrix. The policy remains upgrade-required pending acceptance and review of the support declaration.',
        'Upgrades from 1.3.0 and 1.4.0 require passing full Server acceptance on SQLite, seekDB and OceanBase. These migration paths are not yet verified; do not upgrade existing databases.',
      ],
      zh: [
        '通过可信本地插件扩展 Source 接入，支持同步写入和持续采集。Host 通过公开 MCP 发现能力并管理采集目标；独立的 collect Runtime 保留检查点和明确的生命周期状态。加载插件需要部署管理员权限，本地 collect 进程管理目前要求 Linux。',
        '通过受管插件生成自定义 Artifact family，声明内容版本、精确 Source 血缘，以及文本或向量检索。管理员可加载、启用、停用、重新加载或卸载 binding；首次登记默认停用。生成停用或插件代码移除后，已保存的结果仍可读取；内置事故报告和工单摘要示例展示完整流程。',
        '准备上下文时可指定 include_receipt，查看选中的精确版本、检索与回退方式、遗漏原因、配置和阶段耗时，不返回查询或证据正文。回执是有大小限制的临时诊断；回执不可用或超限时，原始上下文仍可使用。常规 Host 注入保持默认响应结构。',
        '通过有界分页的 Atomic Memory 清单筛选记忆，再读取选中的精确版本。新写入保留简短描述：显式写入默认生成正文预览，自动提取在现有模型调用中生成描述。历史描述可以为空，读取清单不会触发摘要生成；提取规则同时保留不同实体对应的主体、范围与适用条件。',
        '可选启用推理保护，在自有 Provider 传输边界检查最终请求与完整响应。enforcing 模式拒绝禁用内容或覆盖不完整的检查，默认仍为 disabled。公开上下文准入接口和短时有效的 Atomic Memory 精确复用凭据，供外部执行器核对最终载荷与当前权限。该保护不提供通用脱敏或 Provider 缓存。',
        '推出可选的 Rust PowerContext Gateway alpha 版本，提供兼容 OpenAI 的 Chat Completions 与 Responses 入口，在发送前检查请求、放行前检查完整响应。可显式启用 Chat Completions 记忆注入，以及通过放行检查后的对话采集，供后续召回使用；两项功能默认关闭。Gateway 需独立编译和运行，可单独部署，也可通过私有 Unix domain socket 与 Core 组合部署。当前 alpha 会缓冲完整响应以完成检查，不向客户端提供实时逐 token 流式输出；其 API 和行为仍可能调整。',
        '分别配置 Atomic Memory 提取／协调和 Experience 生成／孵化的可逆输入编码。shadow 模式仍发送原始输入；试验性 active 模式在符合条件时选择可精确还原的更小表示。编码默认关闭，不能据此认定模型理解等价、内容已脱敏或任务总成本降低。',
        '桌面端激活连接后引导选择精确 Scope，按发现的操作兼容性控制各项功能。私有读写前后重新核对 Server 与 Principal 身份；身份变化时清除活跃上下文，结果不确定的写入保留只读恢复草稿。新增有界会话诊断和 Linux Secret Service 凭据存储；持久存储不可用时，可显式选择仅会话保存。',
        '独立 Ops 通过预检与执行操作安装、修复固定版本的本地 Server 运行环境，并提供受限的桌面原生桥接。修复保留配置与数据，完成后服务保持停止。已有受管 SQLite 库通过私有主文件和 WAL 快照，由目标运行包执行启动准入检查。运行资源候选尚未取得发行资格；公开生产资源目录和干净机器上的原生发行验收仍需独立完成。',
        '新增试验性 Cindy 按 Scope 召回与自动记忆 Hook，通过独立原生 MCP 连接使用完整工具目录。完善压缩前生命周期处理，限制 Pi、OpenCode、DSH 和 Bub 的召回查询长度，在 Codex 分叉会话中执行 SessionStart，并支持在 macOS 系统 Python 3.9 上运行 Claude Code Hook。',
        '将一次上下文准备中的所有查询 Embedding 等待限制在同一预算内，减少 Candidate 审核、Experience 孵化、Handoff Report 和归档兼容检查的重复读取。为外部所有权写入增加持久恢复意图，提供安全的处理失败分类，并通过 Code 发布日志回收新产生的孤立 generation。相同代码证据的渲染结果不再随查询时间变化。',
        '新增 Helm chart，使用外部 OceanBase、固定镜像、已有 Secret 和显式数据库初始化，在 Kubernetes 部署 API 与后台角色。Linux、macOS Server 也可通过私有 Unix domain socket 连接同用户代理；Socket 传输仍保留认证，HTTPS Dashboard 访问需显式声明外部协议。',
        '新建 seekDB 和 OceanBase 连接默认选择 powercontext 数据库，同时保留显式库名。旧 seekDB 数据位于 test 时需显式选择该库，不自动搬迁数据。仅在获准初始化时创建已确认缺失的库，保持维护查询只读，并完善 seekDB 重启恢复和 OceanBase 全文索引结构识别。',
        '网站新增双语博客与作者资料，并增加 MCP 调用失败恢复、采集归属和编码输入质量的评测工具。评测夹具与已发布测量不代表所有 Agent Host、模型或原生平台均已验收。',
        'Server、Python SDK、CLI 与集成需协调升级：即使推理保护关闭，旧 Client 也会拒绝新的上下文能力字段。上下文准备请求不再接受 explain，响应移除顶层 reason；改用 include_receipt 和 receipt.retrieval.searches[].fallback_reason，并先确认可选回执存在。自定义 Atomic Memory Prompt 需适配 v2 提取／协调定义。',
        '为 server db-migrate 增加 SQLite、嵌入式 seekDB 和 OceanBase 未受管历史 Server 存储的识别与归一化能力。先检查实际结构与数据状态，再接入既有迁移链，保留 Scope 身份与兼容扩展。复用旧 Memory 到 Atomic Memory 及 Processing 转换，保留只读计划、备份与验证要求，并支持 SQLite 回滚和原生 DDL 中断恢复。配置向量检索的旧 Memory 转换在 apply 时需要已配置的 Embedding 服务；已有 Atomic 向量仍保持不变。历史归一化不扩大真实安装包升级验收矩阵，也不代表所有旧库结构均已通过验收。',
        '已有受管数据库需要显式迁移，加入所有权恢复、Atomic Memory 描述、Source 插件登记和 Artifact 插件存储，目标修订为 v1_5_0_001。常规发布要求真实 1.3.0 到准确目标产物的十二个组合全部通过，覆盖 SQLite、嵌入式 seekDB、OceanBase 及向量、Code 开关，包括两个 seekDB Code 配置。不自动纳入中间发行版，已登记的 1.4.0 桥接仍不在该验收矩阵中。验收和支持声明审阅完成前保持 upgrade-required 策略。',
        '从 1.3.0 和 1.4.0 升级，需要通过 SQLite、seekDB、OceanBase 的完整 Server 验收。这些迁移路径尚未验证，请勿升级已有数据库。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==1.5.0"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.5.0',
  },
  {
    version: 'v1.4.1',
    date: '2026-10-26',
    title: {
      en: 'Faster recall and Memory writes · Portable archives · More reliable Agent and Desktop workflows',
      zh: '优化检索与记忆写入 · 支持可移植归档 · 完善 Agent 与桌面工作流',
    },
    summary: {
      en: 'PowerContext 1.4.1 reduces repeated database work during recall and Memory writes, removes duplicate Source text from extraction requests, and adds offline archive export and restore. It also expands Kimi Code workflows, improves Desktop navigation and save recovery, and adds dependency and processing observations alongside managed logs.',
      zh: 'PowerContext 1.4.1 减少检索和记忆写入中的重复数据库操作，移除提取请求中重复的 Source 正文，并支持离线归档导出与恢复。同时扩展 Kimi Code 工作流，完善桌面端导航与保存失败后的恢复操作，增加依赖和处理状态观测，并提供托管日志。',
    },
    changes: {
      en: [
        'Reduce repeated database work by consolidating context recall queries, batching Memory lifecycle and authorization checks, reusing exact evidence revisions, and batching cited Experience reads. Scheduled processing skips consumed Scope windows, and Source capture can proceed while Memory extraction is running.',
        'Remove duplicate Source text from Atomic Memory extraction requests and compact repeated bodies in additional model projections. Skip reconciliation when a candidate has no comparable memories, and return invalid reconciliation decisions to the model for correction within the configured retry budget.',
        'Export, inspect, validate, and restore selected complete Scopes as portable .pcb archives. Preserve exact identities, revisions, evidence, and supported review state; validate conflicts before writes and recognize identical records on replay. This is an offline operator workflow, excludes deployment credentials and derived indexes, and does not replace a complete database backup or schema migration.',
        'Complete the Server migration framework through db-migrate status, plan, apply and verify for registered Server storage. Exact source layouts, reviewed plans, maintenance locks and explicit backup policies guard schema and data transitions; incomplete validation cannot report full Server readiness.',
        'Preserve registered source history and original recovery evidence across interrupted upgrades and idempotent retries. Startup validates authoritative records, search projections, embedding profiles and retained history before serving requests.',
        'Display migration steps as v1_4_1_001 through v1_4_1_003 while preserving existing revision IDs and checksums. The 1.3.0 and 1.4.0 source bridges remain separate; registration does not certify every intermediate software release.',
        'Declare twelve 1.3.0 upgrade combinations across SQLite, embedded seekDB, and OceanBase, with vectors and Code enabled or disabled. Publication requires the ten automatic cases to pass against the exact target artifact. The two seekDB cases with Code enabled remain manual-only, unverified, and excluded from supported upgrades; the 1.4.0 bridge is outside this CI matrix. Failed, skipped, or missing automatic cases block publication, and support remains upgrade-required until acceptance and the reviewed support declaration are complete.',
        'Inspect durable Topic Memory processing blocks and explicitly resume eligible work after correcting its cause. Reject Topic Memory semantic mismatches, make the recall embedding budget configurable, and report why preparation fell back from semantic recall.',
        'Expand the experimental Kimi Code integration with workspace Scope bindings and opt-in recommended/full tool profiles, including Handoff, Experience, managed Skill, and Candidate workflows. Initial setup still defaults to the minimal profile; larger profiles require the corresponding Server capabilities and explicit approval for review operations.',
        'Improve Desktop shared navigation, Scope recovery, exact revision reading, and draft preservation after failed or ambiguous saves. Add an unsigned macOS app and disk-image preview and fix Linux packaged navigation. Protocol checks and hosted-runner tests do not establish signed distribution, clean-machine installation, or complete native accessibility coverage.',
        'Add an independent local Ops tool for inspecting, configuring, and managing a prepared personal Server runtime through explicit preflight and apply operations. Runtime downloading, repair, and the Desktop installation bridge remain separate work. Add a Scope CLI command group and text search for Experiences in the web Dashboard.',
        'Add managed rotating log files and worker log aggregation, plus dependency and processing observations. Bound HTTP request bodies and active responses, authenticate MCP calls per HTTP request, preserve path authorization, and make local write ownership atomic. Repair eligible ownerless migrated memories without inventing historical owners.',
        'Aggregate streamed model output so generation can survive gateway idle timeouts while retaining a complete result. Python applications can explicitly inject the optional Jev reranker with its own credentials and pinned model; it is not enabled by default or configured through the Server environment settings.',
        'Guard automatic prompt capture and context preparation, bound long-prompt recall and WorkBuddy Scope discovery, and improve Codex shim resolution and Windows receipt replacement. Reject blank text Sources at creation so they cannot poison later processing; make tool failures identify the rejected field or reason.',
        'Upgrade Server, clients, and Agent integrations together only when the source version and backend have an accepted path for the exact target artifact. Stop writers, back up data and configuration, and review the migration plan. Drain unsupported queued or running 1.3.0 Dream tasks, preserve the historical embedding configuration, and follow the documented recovery procedure after interruption. Complete migration and full Server readiness verification before restarting services.',
      ],
      zh: [
        '合并上下文召回查询，批量处理 Memory 生命周期与授权检查，复用精确证据版本，并批量读取被引用的 Experience，减少重复数据库操作。定时处理跳过已消费的 Scope 窗口，Memory 提取期间仍可采集新的 Source。',
        '移除 Atomic Memory 提取请求中重复的 Source 正文，并压缩其他模型投影中的重复内容。候选记忆没有可比较对象时跳过协调步骤；模型给出无效协调决策时，在配置的重试预算内反馈原因并请求纠正。',
        '以可移植 .pcb 归档导出、检查、验证和恢复选定的完整 Scope，保留精确身份、历史版本、证据与受支持的审核状态；写入前检查冲突，重复恢复识别已有相同记录。这是离线运维操作，不包含部署凭据与派生索引，也不替代完整数据库备份或结构迁移。',
        '完善 Server 迁移框架，通过 db-migrate status、plan、apply、verify 维护已登记的 Server 存储。以精确来源结构、已审阅计划、维护锁和明确备份策略约束结构与数据转换；校验不完整时不能报告完整 Server 就绪。',
        '中断升级和幂等重试保留已登记来源历史与原始恢复证据。启动前检查权威记录、搜索投影、向量配置和必留历史，再开放服务。',
        '迁移步骤显示为 v1_4_1_001 至 v1_4_1_003，保留原有 revision ID 和校验和。1.3.0、1.4.0 来源桥接独立登记，不能据此推导所有中间软件版本均通过验收。',
        '登记真实 1.3.0 到目标产物的十二个升级组合，覆盖 SQLite、嵌入式 seekDB、OceanBase 及向量、Code 开关。发布要求十个自动验收组合针对目标发行物全部通过；两个启用 Code 的 seekDB 组合暂仅支持手动执行，尚未验收，不计入支持的升级范围。1.4.0 桥接也不在该 CI 矩阵内。自动验收失败、跳过或证据缺失均阻止发布；验收和支持声明审阅完成前保留 upgrade-required 策略。',
        '查看持久化的 Topic Memory 处理阻塞，修正原因后显式恢复符合条件的任务；拒绝语义不一致的 Topic Memory。支持配置召回 Embedding 预算，并说明上下文准备为何回退到非语义检索。',
        '试验性 Kimi Code 集成新增工作目录与 Scope 绑定，并提供需显式选择的 recommended/full 工具档位，覆盖 Handoff、Experience、托管 Skill 与 Candidate 工作流。首次安装仍默认 minimal；更多工具需要相应 Server 能力，审核操作仍需显式批准。',
        '完善桌面端共享导航、Scope 恢复、精确版本读取，以及保存失败或结果不确定时的草稿保留。新增未签名的 macOS 应用与磁盘镜像预览，修复 Linux 打包后的导航。协议检查和托管运行器测试不代表已完成签名发行、干净机器安装或完整原生无障碍验收。',
        '新增独立本地 Ops 工具，通过显式预检与执行操作检查、配置和管理已准备好的个人 Server 运行环境。运行环境下载、修复与桌面安装桥接仍属于独立工作；新增 Scope CLI 命令组和网页 Dashboard 的 Experience 文本搜索。',
        '新增托管轮转日志文件、Worker 日志汇聚，以及依赖和处理状态观测。限制 HTTP 请求体和活跃响应规模，按每次 HTTP 请求认证 MCP 调用，保留路径授权约束，并让本地写入与所有权登记原子提交。修复符合条件的迁移后无主记忆，同时保留历史所有权证据的真实边界。',
        '聚合模型流式输出，让生成过程在网关空闲超时限制下持续接收数据并返回完整结果。Python 应用可显式注入 Jev 重排器，并配置独立凭据与固定模型；该能力默认不启用，也不通过 Server 环境变量配置。',
        '为自动提示采集与上下文准备增加边界检查，限制长提示召回和 WorkBuddy Scope 发现，完善 Codex shim 解析与 Windows 回执替换。在创建时拒绝空白文本 Source，避免阻塞后续处理；工具失败时明确指出被拒绝的字段或原因。',
        '只有来源版本与后端具备针对目标发行物的已验收升级路径时，才能一起升级 Server、Client 与 Agent 集成。先停止写入、备份数据与配置并检查迁移计划；排空不兼容的 1.3.0 queued／running Dream 任务，保持历史向量配置，发生中断时遵循文档中的恢复流程。完成迁移和完整 Server 就绪验证后再重启服务。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==1.4.1"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.4.1',
  },
  {
    version: 'v1.4.0',
    date: '2026-10-19',
    title: {
      en: 'Dream: evolve knowledge · Notes: retain progress · Traceable knowledge changes · Project memory for Kimi Code',
      zh: '梦境，触发知识演进 · 便签，留住当前进展 · 知识变更，有据可回溯 · 让 Kimi Code 接上项目记忆',
    },
    summary: {
      en: 'PowerContext 1.4.0 lets users explicitly start Dream to propose knowledge revisions for review using task outcomes, corrections, and usage feedback, and retain current progress as Working Notes with evidence for Handoff. Browse and compare historical versions, and restore supported content as a new revision with its source and reason recorded. An experimental Kimi Code integration adds project memory saving, search, and relevant context injection in a new session.',
      zh: 'PowerContext 1.4.0 支持显式发起梦境，结合任务结果、纠正与使用反馈提出待审核的知识修订；用便签留住当前进展，为交接保留仍有效的依据；沿历史版本查看、对比内容变化，将支持的历史内容恢复为新修订，并记录来源版本和原因。新增试验性 Kimi Code 集成，支持保存、搜索项目记忆与新会话上下文注入。',
    },
    changes: {
      en: [
        'Dream: evolve knowledge. Use task outcomes, explicit corrections, or usage feedback as a reason to start Dream, selecting the relevant knowledge and evidence for a revision proposal. Propose changes to Atomic Memory, Profile, Topic Memory, Handoff, Prompt configuration, and tags through the unified Candidate review flow. Inspect the proposal and evidence before explicit approval. Available operations depend on Server configuration; Skill revision remains disabled until its trusted evaluation requirement is met. Handoff approval publishes a revision without executing or continuing work.',
        'Notes: retain current progress. Capture findings, progress, and next steps as short-lived Working Notes, and cite still-valid evidence in a Handoff. Supported note kinds cover inspection, abandoned approaches, validation, unresolved questions, and host context. Notes retain exact Source identities and are excluded from automatic generation. Optional expiry prevents new consumption while preserving audit reads; physical cleanup and automatic promotion are not included.',
        'Trace knowledge changes in the Dashboard: browse revision history, compare exact versions, and roll supported historical content forward as a new revision with the source, reason, and actor recorded. Atomic Memory history and comparison are read-only here; restoration uses its separate preview and confirmation flow. New revision timestamps do not invent dates for older records.',
        'Connect Kimi Code to project memory through an experimental integration: save and search memories, read exact revisions, and receive relevant context in a new session. Use an explicitly configured Scope, with setup, diagnostics, native MCP operations, prompt capture, and content-free Hook runtime observations.',
        'Opt in to bounded startup context in Codex and Claude Code. Select active Atomic Memories with the bootstrap-context tag and optionally supply an exact committed Handoff. Delivery receipts support lifecycle deduplication and keep fully delivered exact Memory revisions out of the first ordinary recall; content remains cited, untrusted history and the feature is disabled by default.',
        'Extend Atomic Memory retrieval through the shared Artifact search path, unify Chinese segmentation and English word analysis across supported backends, and configure full-text/vector fusion weights for Atomic Memory and Topic Memory. Preserve supporting Source language during generation, reduce answer-format noise in text queries, and handle long SQLite and OceanBase queries.',
        'Expand DSH to native MCP workflows with catalog checks, Scope enforcement, approval handling, and caller-content secret screening. Refresh generated host guidance while preserving locally edited guidance.',
        'Add scope-local stable handles that permanently name an exact Artifact revision, alongside revision metadata for tracing replacements and restorations. Binding a handle requires Scope administration; resolving it preserves the referenced immutable version.',
        'Add bounded request sanitization for decision backends, including structured subject and evidence values, known sensitive values, and supported provider-key formats. Projection changes do not rewrite authoritative content or decide write policy, and the sanitizer is not a general PII detector. The legacy collection MemoryWriteGate remains unsupported by the Atomic Runtime.',
        'Standardize structured operational logs, metrics, and trace identity, expose extraction diagnostics in CLI capabilities, preserve exact captured Source identities on reads, and pin SQLite content before custom authorization. Improve cancellation cleanup and omit the placeholder x-api-key when Anthropic-compatible requests use an explicitly configured Authorization header.',
        'Add cross-host work-continuity acceptance, offline Memory write-gate evaluation, and Dream generation baselines. Extend Kimi Code and ZCode acceptance workflows and refresh Desktop contract validation. These workflows do not establish a universal quality gain or change Windows Desktop preview qualification.',
        'Upgrade Server, Client, CLI, MCP, and Agent integrations together. Legacy Memory collections and citation models leave online APIs; retained Memory routes return Atomic Memory records, and unsupported collection operations fail explicitly. Back up data, stop writers, and complete offline Atomic Memory conversion and verification. Candidate APIs move from /v1/artifact-candidates/* to /v1/candidates/* without aliases, and Dream requires contract 2. Existing Dream storage needs coordinated migration after draining unfinished runs; the current unified database bundle still reports server_ready=false and does not provide a complete production upgrade path. Do not bypass migration_required or migration_framework_not_ready.',
      ],
      zh: [
        '梦境，触发知识演进：以任务结果、明确纠正或使用反馈为复盘契机，显式发起梦境，对照现有知识与证据提出待审核修订。通过统一 Candidate 流程修订 Atomic Memory、Profile、Topic Memory、Handoff、Prompt 配置及标签，先检查提案与证据，再显式批准。可用操作取决于 Server 配置；Skill 修订在满足可信评测要求前保持关闭。批准 Handoff 会发布新版本，不会执行或续接工作。',
        '便签，留住当前进展：用短期记录承接当前发现、进度和待办，在交接时引用仍有效的依据。支持记录检查结果、放弃的方案、验证证据、未解决问题和 Host 上下文，保留精确 Source 身份，并排除在自动生成之外。可选过期时间会阻止新的消费，同时保留审计读取；不包含物理清理或自动晋升为长期记忆。',
        '知识变更，有据可回溯：在 Dashboard 沿历史版本检查、对比内容变化，按需将支持的历史内容恢复为新修订，记录来源版本、原因和操作者。Atomic Memory 的历史与对比在此只读，恢复使用独立的预览和确认流程。新增修订时间信息不会为旧记录补造日期。',
        '让 Kimi Code 接上项目记忆：通过试验性集成保存、搜索记忆、读取精确历史版本，并在新会话中注入相关上下文。使用显式配置的 Scope，提供安装、诊断、原生 MCP 操作、提示采集及不含内容的 Hook 运行观测。',
        '在 Codex 和 Claude Code 中按需启用有界的会话开场上下文。通过 bootstrap-context 标签选择活跃 Atomic Memory，也可传入一个精确的已提交 Handoff。投递回执支持生命周期去重，并让首次常规召回跳过已完整投递的同一记忆版本；内容始终带有引用、作为不可信历史处理，该功能默认关闭。',
        '将 Atomic Memory 纳入统一 Artifact 检索路径，在支持的后端统一中文分词与英文词语分析，并为 Atomic Memory 和 Topic Memory 配置全文与向量融合权重。生成时保留支撑 Source 的语言，减少回答格式要求对文本查询的干扰，并处理 SQLite 与 OceanBase 长查询。',
        'DSH 扩展原生 MCP 工作流，检查工具目录、执行 Scope 约束、保留审批流程，并筛查调用方内容中的敏感值。更新自动生成的 Host 指引，同时保留本地修改。',
        '新增 Scope 内的稳定句柄，永久指向一个精确 Artifact 版本，并通过修订元数据追踪替换和恢复。绑定句柄需要 Scope 管理权限，解析后仍读取其指向的不可变版本。',
        '为决策后端增加有界的请求脱敏，覆盖结构化主体和证据、已知敏感值及支持的服务商密钥格式。请求投影不会改写权威内容或决定写入策略，脱敏器也不是通用个人信息检测器。Atomic Runtime 仍不支持旧集合式 MemoryWriteGate。',
        '统一结构化运行日志、指标与追踪身份，在 CLI capabilities 中展示提取诊断，精确读取已采集的 Source，并在自定义授权前固定 SQLite 内容快照。改进取消时的连接清理；为 Anthropic 兼容请求显式配置 Authorization 请求头时，不再附加占位 x-api-key。',
        '新增跨 Host 工作连续性验收、Memory 写入门控离线评测及 Dream 生成基线，扩展 Kimi Code、ZCode 验收工作流，并更新 Desktop 契约校验。这些工作流不代表普遍的质量提升，也不改变 Windows Desktop 的预览验收边界。',
        'Server、Client、CLI、MCP 和 Agent 集成需一起升级。旧 Memory 集合与引用模型退出在线 API；保留的 Memory 路由返回 Atomic Memory 记录，不支持的集合操作会明确失败。先备份、停止写入，再完成 Atomic Memory 离线转换与验证。Candidate API 从 /v1/artifact-candidates/* 改为 /v1/candidates/*，不提供别名，Dream 要求契约 2。已有 Dream 存储需先排空未完成任务再协调迁移；当前统一数据库迁移包仍报告 server_ready=false，尚不构成完整的生产升级路径，不应绕过 migration_required 或 migration_framework_not_ready。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==1.4.0"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.4.0',
  },
  {
    version: 'v1.3.0',
    date: '2026-10-12',
    title: {
      en: 'Independent Atomic Memory · Govern decision-model writes · Artifact merge and restoration',
      zh: '独立 Atomic Memory · 决策模型写入治理 · Artifact 合并与恢复',
    },
    summary: {
      en: 'PowerContext 1.3.0 lets users manage each memory independently and adds policy controls, privacy protection, and traceable records when decision models assess which information is worth remembering. Users can also merge duplicate content, restore historical versions, and more easily find memories, Experiences, and Skills, alongside improved Server diagnostics and Agent integrations.',
      zh: 'PowerContext 1.3.0 让每条记忆都能独立管理，并为决策模型判断“哪些信息值得记住”加入策略控制、隐私保护和可追踪记录。同时支持合并重复内容、恢复历史版本，更方便地查找记忆、经验与技能，并完善 Server 诊断和 Agent 集成。',
    },
    changes: {
      en: [
        'Create, read, revise, search, forget, merge, and restore independent Atomic Memory Artifacts with immutable content history and explicit lifecycle state. Existing collection databases require the documented offline Atomic Memory migration before use.',
        'Govern decision-model assessment of Memory write evidence with disabled, shadow, advisory, and enforcing modes. The gate remains opt-in; when enabled, it defaults to shadow and no_external_call, preserving writes without calling a model. Raw content evaluation requires explicit local_only configuration and a loopback backend. Scope-isolated durable observations retain policy versions, references, counts, and outcomes without candidate or evidence text; model failures preserve the write path. Enforcing promotion still requires calibration and evaluation; no public audit dashboard or hosted-redacted transport is included.',
        'Share merge and restoration across Artifact families, preserving exact input revisions and historical evidence. Search Artifacts by family.',
        'Add an unsigned Windows Desktop preview for connecting to an existing Server, selecting a Scope, saving notes, full-text search, reading exact revisions, and copying content and references. The preview also supports English/Chinese, themes, and connection diagnostics; complete native interaction and formal release qualification remain unfinished.',
        'Choose automatic, full-text, semantic, or hybrid Memory search in the web Dashboard and inspect the executed mode, matching channels, and retrieval scores. Local Dashboard access can omit authentication; the Dashboard still requires explicit enablement.',
        'Discover Server protocols and capabilities and inspect persistent deployment identity. Expose read-only extraction diagnostics and optional daily RecallEffort metrics; MCP request counts do not establish successful tool execution.',
        'Import Codex sessions, refresh stale setup endpoints safely, bypass proxies for loopback Client transports, and improve DSH Desktop setup, native MCP catalog diagnostics, and handling of recoverable Server rejections.',
        'Extend the Dify integration with 19 HTTP-backed tools and provide Experience and Skill applicability examples. Add compact Handoff continuity hints and improve ZCode lifecycle workflows and runtime diagnostics.',
        'Persist smaller extraction windows after timeouts, stop redispatching exhausted Topic Memory windows, and classify deterministic rejections separately. Score recall sufficiency using vector relevance and keep SQLite vector searches within the supported result limit.',
        'Expand paired continuation evaluation to Claude Code and Pi, task-completion workloads, and MemoryCode dialogues; report intervals, latency, and usage. These evaluation workflows do not imply a universal quality improvement.',
        'Add a limited unified database migration bundle. The bundle covers four registered Artifact tables and explicitly reports server_ready=false; it is not a complete production Server upgrade path.',
        'Upgrade the Server, clients, and Agent integrations together and reopen Agent sessions. Back up existing databases and follow the Atomic Memory migration guide; do not use the limited unified migration bundle as a replacement for the required migration.',
      ],
      zh: [
        '以独立 Atomic Memory Artifact 创建、读取、修订、搜索、遗忘、合并和恢复单条记忆，保留不可变内容历史与显式生命周期状态。已有集合式 Memory 数据库需先按文档完成离线 Atomic Memory 迁移。',
        '为决策模型判断 Memory 写入证据提供 disabled、shadow、advisory、enforcing 四种策略模式。写入门控需显式启用；启用后默认采用 shadow 与 no_external_call，不调用模型、不阻断写入。评估原始内容需显式配置 local_only 和本地回环模型入口。按 Scope 隔离的持久化观测记录保存策略版本、引用、数量与处理结果，不保存候选或证据正文；模型故障时保留写入流程。进入 enforcing 前仍需校准与评测，本次未提供公开审计界面或托管脱敏调用。',
        '在各 Artifact 类型间共享合并与恢复流程，保留精确的输入 Revision 和历史证据；支持按类型搜索 Artifact。',
        '新增未签名的 Windows 桌面预览，连接已有 Server 后可选择 Scope、保存笔记、全文搜索、读取精确历史版本，以及复制正文和引用；支持中英文、主题切换和连接诊断。完整原生交互与正式发行验收尚未完成。',
        '网页 Dashboard 支持选择自动、全文、语义或混合搜索，查看实际执行模式、命中通道与检索得分；本地访问可不配置认证，Dashboard 仍需显式启用。',
        '发现 Server 协议与能力，查看持久化部署身份；提供只读提取诊断和可选的每日 RecallEffort 指标。MCP 请求计数不代表工具执行成功。',
        '导入 Codex 会话，安全刷新过期的 setup 入口，让 Client 本地回环连接绕过代理，并完善 DSH Desktop 配置、原生 MCP 工具目录诊断及可恢复 Server 拒绝的处理。',
        '为 Dify 集成新增 19 个基于 HTTP 的工具，提供 Experience 与 Skill 适用性选择示例；增加精简 Handoff 续接提示，并完善 ZCode 生命周期工作流与运行诊断。',
        '提取超时后持久化较小窗口，停止重复派发已耗尽的 Topic Memory 窗口，并单独记录确定性拒绝；根据向量相关性判断召回充分性，让 SQLite 向量检索遵守结果数量限制。',
        '将续接对照评测扩展到 Claude Code、Pi、任务完成工作负载和 MemoryCode 对话，并报告区间、延迟与用量。这些评测流程不代表所有任务都能获得相同质量提升。',
        '增加范围有限的统一数据库迁移包。迁移包仅覆盖四张已注册 Artifact 表，并明确返回 server_ready=false，不能作为完整生产 Server 升级路径。',
        'Server、客户端和 Agent 集成需一起升级，并重新打开 Agent 会话。先备份已有数据库，再按 Atomic Memory 迁移指南操作；范围有限的统一迁移包不能替代所需迁移。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==1.3.0"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.3.0',
  },
  {
    version: 'v1.2.0',
    date: '2026-09-29',
    title: {
      en: 'Understand repository code · Bound Memory growth · Assess write evidence · Generate Experiences and import Skills in Codex',
      zh: '理解仓库代码 · 限制 Memory 增长 · 判断写入证据 · 在 Codex 中生成经验、导入技能',
    },
    summary: {
      en: 'PowerContext 1.2.0 adds optional native repository understanding, Memory capacity controls and an evidence-based write gate, and introduces an experimental ZCode integration. In Codex, users can generate Experience and Skill candidates and import external Skills for review. It also adds paired continuation evaluation with Codex and Bub and automates release-version maintenance.',
      zh: 'PowerContext 1.2.0 新增可选的原生仓库代码理解、Memory 容量控制和基于证据的写入门控，并加入试验性 ZCode 集成。用户可以在 Codex 中生成经验和技能候选，并导入外部技能供审核。本次还提供 Codex 与 Bub 的续接任务对照评测和发布版本维护命令。',
    },
    changes: {
      en: [
        'Index mixed Python, JavaScript, TypeScript, and Go Git worktrees; locate definitions, inspect static relationships and possible affected tests, and read source evidence through CLI, HTTP, Python Client, Runtime, and MCP queries. Code understanding requires the code extra, is disabled by default, and needs no generation or embedding model. Local indexing has been verified on Linux; macOS and Windows local indexing remain unverified.',
        'Refresh code evidence with local index and sync commands. Queries detect changed source content and reject stale evidence; optional prepare_context and Codex or Claude Code hook settings can include bounded code context. Embedded seekdb stores graph data in its database with local evidence files; other deployments use a separate SQLite cache. Changing the backend or database path requires a new index, and static relationships do not prove runtime calls or that tests can be skipped.',
        'Inspect Memory capacity through Runtime, Client, HTTP, or MCP. Default per-Revision budgets are 5,000 active entries, 10,000 manifest entries, and 4 MiB of canonical content; writes that increase an exceeded dimension return memory_capacity_exceeded. Optional in-process compaction can remove eligible untagged inactive entries from the current manifest. Compaction is disabled by default and does not delete historical Revisions or cap total database size.',
        'Optionally assess Memory candidates against their cited evidence before writing. Decision assistance and the Memory write gate are both disabled by default. When enabled, the gate can refuse unsupported or over-budget writes and surface reasons through explicit operations, flush results, and worker diagnostics; decision-backend failures fall back to the existing write path. Held extraction windows still advance their cursor and are not automatically retried. Enable and calibrate the gate separately from extraction.',
        'Update Memory full-text and vector search projections incrementally while reusing unchanged embeddings, preserve canonical Memory error details through HTTP, and fix SQLite Topic Memory publication on builds without RETURNING support.',
        'Use Codex tools to generate or propose Experience and Skill candidates and discover or import external Skills, with explicit review before approval. Bind a checkout to an existing Scope for later sessions, reuse saved credentials for native MCP, and distinguish basic connectivity from full tool coverage in doctor diagnostics. External Skill discovery reads configured roots on the Server host; importing or approving a Skill does not install or execute it.',
        'Connect ZCode CLI and Windows desktop through the new community, experimental integration, including setup, doctor, prompt capture, prepared-context injection, MCP operations, and Handoff workflows. Live coverage includes CLI 0.16.9 and Windows desktop 3.14.3; other desktop versions and direct remote HTTPS ingress remain unverified.',
        'Honor Hermes pre-compression checkpoint API v2 and skip automatic writes outside primary Agent contexts. Keep WorkBuddy recall focused on the submitted turn and bound Scope lookup time; allow DSH cold readiness probes to finish. Improve native service startup waits and avoid background throttling on macOS.',
        'Support embedding providers that reject the dimensions request field while retaining configured vector dimensions. Allow bounded Qwen thinking settings for Topic Memory, and record model usage outside model deadlines so accounting failures do not fail the model operation.',
        'Compare PowerContext off and on across independent continuation sessions with either Codex or Bub, recording host, model, and reasoning settings and grading the final recall step. Add LoCoMo-Plus evaluation and a LongMemEval-V2 smoke adapter. LongMemEval-V2 validation is limited to the smoke workflow; full-tier execution remains unvalidated.',
        'Maintain release references with make version-bump VERSION=1.2.0 and verify consistency with make version-check. Before publishing, make release-check also checks for matching bilingual website release notes and installation links. Package versions remain derived from powercontext-v tags, and existing release notes retain their history.',
        'Upgrade the Server, clients, and Agent plugins together, reopen Agent sessions, and back up existing databases before startup schema updates. Check existing Memory against the new capacity defaults before resuming growth. Code indexing, decision assistance, the write gate, and compaction require explicit opt-in. Older deployments with unfinished Artifact processing migration must complete it before starting the new configuration; Windows remains experimental.',
      ],
      zh: [
        '为 Python、JavaScript、TypeScript 和 Go 混合 Git 工作区建立索引，通过 CLI、HTTP、Python Client、Runtime 和 MCP 查询定义、静态关系、可能受影响的测试及源码证据。代码理解需要安装 code 扩展，默认关闭，无需生成或 Embedding 模型；本地索引已在 Linux 验证，macOS 与 Windows 本地索引尚未验证。',
        '通过本地 index 和 sync 命令刷新代码证据；查询检测源码内容变化并拒绝过期证据。可在 prepare_context 及 Codex、Claude Code Hook 中单独启用有预算限制的代码上下文。嵌入式 seekdb 将图数据存入数据库并保留本地证据文件，其他部署使用独立 SQLite 缓存；切换后端或数据库路径后需重建索引。静态关系不能证明运行时调用，也不能作为跳过测试的依据。',
        '通过 Runtime、Client、HTTP 或 MCP 查看 Memory 容量。每个 Revision 默认限制为 5,000 条活跃条目、10,000 条清单条目和 4 MiB 规范内容；继续增大超限维度的写入返回 memory_capacity_exceeded。可选的进程内压缩可从当前清单移除符合条件且未加标签的失活条目，默认关闭，不删除历史 Revision，也不限制数据库总大小。',
        '可在 Memory 写入前依据候选各自引用的证据进行判断。Decision assistance 和 Memory 写入门控均默认关闭；启用后可拒绝证据不足或超出评估预算的写入，并通过显式操作、flush 结果和 Worker 诊断暴露原因。判断模型故障时回退原有写入流程；被拒绝的提取窗口仍会推进游标，不会自动重试。需独立于提取功能配置并校准门控。',
        '按变更增量更新 Memory 全文与向量检索投影，复用未改变的 Embedding；通过 HTTP 保留规范化的 Memory 错误详情，并修复不支持 RETURNING 的 SQLite 环境中的 Topic Memory 发布。',
        '在 Codex 中生成或提议 Experience、Skill Candidate，发现和导入外部 Skill，并经过显式审核后批准。可将工作区绑定到已有 Scope 供后续会话复用，让原生 MCP 复用已保存凭据，并在 doctor 中区分基础连接与完整工具覆盖。外部 Skill 发现读取 Server 主机配置的目录；导入或批准 Skill 不会安装或执行它。',
        '新增 ZCode CLI 与 Windows 桌面端社区试验性集成，支持 setup、doctor、提示采集、准备好的上下文注入、MCP 操作和 Handoff 工作流。真实运行覆盖 CLI 0.16.9 与 Windows 桌面端 3.14.3；其他桌面版本及远程 HTTPS 直接入口尚未验证。',
        '适配 Hermes 压缩前检查点 API v2，并跳过主 Agent 以外上下文的自动写入；让 WorkBuddy 只围绕本次提交的提示召回并限制 Scope 查询耗时，允许 DSH 冷启动就绪探测完成。改进原生服务启动等待，并避免 macOS 后台节流。',
        '支持不接受请求 dimensions 字段的 Embedding 服务，同时保留已配置的向量维度；允许为 Topic Memory 配置有界的 Qwen thinking 设置，并将模型用量记录移出模型调用超时范围，避免统计故障导致模型操作失败。',
        '使用 Codex 或 Bub 在独立续接会话中对比 PowerContext 关闭和开启的效果，记录 Host、模型及推理配置，并以最后的召回步骤评分；新增 LoCoMo-Plus 评测和 LongMemEval-V2 冒烟适配器。LongMemEval-V2 的验证范围为冒烟工作流，全量运行尚未验证。',
        '通过 make version-bump VERSION=1.2.0 维护发布引用，使用 make version-check 检查一致性；发布前再运行 make release-check，检查匹配的双语网站发布说明及安装链接。Python 包版本仍由 powercontext-v 标签生成，已有发布记录保留原样。',
        'Server、客户端和 Agent 插件需一起升级，重新打开 Agent 会话，并在启动时的数据库结构更新前备份数据。恢复 Memory 增长前先检查已有内容是否超过新增的默认容量；代码索引、Decision assistance、写入门控和压缩均需显式启用。尚未完成 Artifact 处理迁移的旧部署应先完成迁移再启动新配置；Windows 仍为试验性支持。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==1.2.0"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.2.0',
  },
  {
    version: 'v1.1.0',
    date: '2026-09-20',
    title: {
      en: 'Expand recall on demand · Review failures and revise Experiences · Unify tag management · Improve Agent handoffs and diagnostics',
      zh: '按需补充检索 · 复盘失败、修订经验 · 统一标签管理 · 增强 Agent 交接与诊断',
    },
    summary: {
      en: 'PowerContext 1.1.0 adds an optional recall sufficiency gate, evidence-based recurring failure records, tags across all built-in Artifact families, and native MiniMax embeddings, alongside expanded Pi and OpenClaw workflows and better Source provenance.',
      zh: 'PowerContext 1.1.0 新增可选召回充分性门控、基于证据的重复失败记录、全部内置 Artifact 类型的标签和 MiniMax 原生 Embedding，并完善 Pi 与 OpenClaw 工作流及 Source 溯源。',
    },
    changes: {
      en: [
        'Optionally expand thin recall with at most two additional searches while preserving Scopes, families, result limits, and byte budgets. The gate is disabled by default. Recognized standalone execution instructions no longer count as lexical evidence; Topic query embedding during preparation falls back to full-text search after 250 ms.',
        'Manage Topic Memory through generic Artifact create, replace, revision, lineage, tag, and publication operations, and customize Topic Memory processing Prompts by Scope.',
        'Organize all seven built-in Artifact families with tags, including Profile and saved Prompt Artifacts. Queries that omit families now cover every built-in family.',
        'Record exact evidence of recurring failures and verified avoidance. Three consecutive recurrences against one Experience revision can trigger a revision proposal for review when the repair surface is Experience content; approval and execution remain explicit.',
        'Use the Pi Full core integration profile for Memory changes, statistics, Topic Memory queries, structured Handoffs, Task Outcomes, candidate generation and inspection, and External Skill discovery and import. Durable writes require confirmation; candidate generation does not approve or install a Skill.',
        'Use OpenClaw /pc commands and work coordination workflows, and follow aligned Agent guidance and layered Skill routing across integrations.',
        'Inspect recalled-context token reduction in Claude Code, OpenCode, and Codex, observe DSH recall and capture status through /pc, and trace Memory writes.',
        'Read Profiles in the personal Dashboard, export the exact rendered Handoff Markdown, and read Experiences through dedicated CLI commands.',
        'Strengthen resource access decisions with shared authorization filters and a transaction snapshot boundary, and reduce database transactions when reading Scope statistics.',
        'Batch SQLite vector completeness checks while detecting stale Memory heads and missing or mismatched vectors.',
        'Use native MiniMax embeddings with separate document and query requests, batching, response validation, and timeout handling.',
        'Preserve registered Source types and identifiers in Artifact provenance, process persisted remote Source evidence for Topic Memory, distinguish missing Memory from pending ownership, support Markdown Handoff Reports over MCP, and extend WorkBuddy prompt Hooks to 30 seconds.',
        'Improve Windows integration setup, command encoding, service inspection, and file URI handling, including native Codex MCP authentication verification. Windows remains experimental.',
        'Upgrade the Server, clients, and Agent integrations together. SourceTypeReference.source_type is now an open string. Back up existing databases and complete startup schema updates with one Server instance before starting other instances. Older deployments with unfinished Artifact processing migration must complete that migration first.',
      ],
      zh: [
        '按需启用召回充分性门控，最多追加两轮搜索，并保留 Scope、类型、条数与字节预算；该功能默认关闭。已识别的独立执行指令不再作为词法证据，准备上下文时的 Topic 查询 Embedding 超过 250 ms 则回退全文检索。',
        '使用通用 Artifact 创建、替换、修订历史、证据链、标签和发布操作管理 Topic Memory，并按 Scope 自定义 Topic Memory 处理 Prompt。',
        '标签覆盖全部七类内置 Artifact，包括 Profile 和已保存的 Prompt；查询省略 families 时覆盖全部内置类型。',
        '记录失败复发与经验证已避免的精确证据；同一 Experience 修订连续复发三次且修复面为经验内容时，可提出待审核修订，批准与执行仍需显式操作。',
        'Pi 达到 Full 核心集成档位，支持 Memory 变更、统计、Topic Memory 查询、结构化 Handoff、Task Outcome、Candidate 生成与查看，以及 External Skill 发现与导入。持久化写入需要确认，生成 Candidate 不会自动批准或安装 Skill。',
        '通过 OpenClaw 的 /pc 命令和工作协调流程延续任务，并在各集成中使用统一的 Agent 指引和分层 Skill 路由。',
        '在 Claude Code、OpenCode 和 Codex 中查看召回上下文的 token 缩减信息，通过 DSH /pc 查看召回与采集状态，并追踪 Memory 写入。',
        '在个人 Dashboard 中读取 Profile，导出与页面内容一致的 Handoff Markdown，并通过专用 CLI 命令读取 Experience。',
        '通过共享权限过滤条件和事务快照边界增强资源访问决策，并减少读取 Scope 统计时使用的数据库事务。',
        '合并 SQLite 向量完整性检查，并识别过期的 Memory 引用及缺失或不匹配的向量。',
        '支持 MiniMax 原生 Embedding，区分文档与查询请求，并提供批量处理、响应校验和超时控制。',
        '保留已注册 Source 的类型与标识，处理远程 Source 的持久化证据，区分 Memory 不存在与所有者信息待写入状态，支持 MCP Markdown Handoff Report，并将 WorkBuddy 提示 Hook 超时扩展到 30 秒。',
        '改进 Windows 集成安装、命令编码、服务检查和文件 URI 处理，包括验证 Codex 原生 MCP 认证。Windows 仍为试验性支持。',
        'Server、客户端和 Agent 集成需一起升级。SourceTypeReference.source_type 改为开放字符串。先备份已有数据库，由一个 Server 实例完成启动时的结构升级后再启动其他实例；尚未完成 Artifact 处理迁移的旧部署需先完成该迁移。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==1.1.0"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.1.0',
  },
  {
    version: 'v1.0.0',
    date: '2026-09-10',
    title: {
      en: 'Guided setup, Topic Memory, and reviewed learning',
      zh: '交互式配置、Topic Memory 与审核式经验沉淀',
    },
    summary: {
      en: 'PowerContext 1.0.0 connects guided onboarding with evolving Topic Memory, scoped Profiles, and a reviewed path from Memory to Experience and Skill, while preserving cross-session Memory and Handoff workflows.',
      zh: 'PowerContext 1.0.0 将交互式配置、持续演进的 Topic Memory、按 Scope 管理的 Profile，以及经过审核的 Memory → Experience → Skill 工作流串联起来，延续跨会话记忆与工作交接。',
    },
    changes: {
      en: [
        'Configure storage, model APIs, Server access, background processing, and Agent connections through an English or Chinese wizard. Persist Agent authorization and generate matching setup commands and next steps.',
        'Turn captured Sources into evolving Topic Memory with evidence and revision history; inspect Sources, topics, and processing state in the personal Dashboard. Automatic processing requires configured model APIs.',
        'Maintain scoped Profiles and subject-attributed Sources, customize processing Prompts by Scope, and select how Profiles and Memory are assembled into prepared context.',
        'Organize Artifacts and Memory entries with tags, manage versioned Prompt Artifacts, and discover Scopes and Sources through the public API.',
        'Run durable background processing for Memory, Topic Memory, and Profiles. Use Dream to propose Experience from exact Memory citations and Skill from approved Experiences; inspect and approve Candidates before they become Artifacts. Approval does not install or execute a Skill.',
        'Connect MiniMax through its native plugin, send Claude Code MCP authorization correctly, and inspect effective DSH configuration and recalled-context snapshots through layered diagnostics.',
        'Start with explicit Memory operations without model credentials; use bilingual documentation search, the installation walkthrough, and guided Jupyter tutorials for further workflows.',
        'Strengthen evidence access checks, enforce revoked Scope contributions, validate raw Skill archive paths, and support weak or multiple If-None-Match validators on Artifact reads.',
        'Upgrade the Server, clients, and Agent integrations together and back up existing databases before startup schema changes. The Dashboard is now an opt-in personal viewer requiring static Bearer authentication; Dream and Candidate review use CLI, Client, or HTTP APIs. Server startup loads a local .env unless disabled, and remote plaintext HTTP requires explicit client consent. Windows remains experimental.',
      ],
      zh: [
        '通过交互式向导配置存储、模型 API、Server 访问、后台处理与 Agent 连接，持久化 Agent 授权，并生成匹配版本的安装命令和后续操作步骤。',
        '将采集到的 Source 整理为持续演进的 Topic Memory，保留证据和修订历史；在个人 Dashboard 中查看 Source、主题与处理状态。自动处理需要配置模型 API。',
        '按 Scope 维护 Profile 和带主体归属的 Source，自定义处理 Prompt，并选择 Profile 与 Memory 在准备好的上下文中的组织方式。',
        '使用标签组织 Artifact 与 Memory 条目，管理带版本的 Prompt Artifact，并通过公开 API 发现 Scope 和 Source。',
        '通过持久化后台任务处理 Memory、Topic Memory 和 Profile；使用 Dream 从精确 Memory 引用提炼 Experience，再从已批准的 Experience 生成 Skill。检查并批准 Candidate 后才会写入 Artifact；批准不会安装或执行 Skill。',
        '支持原生插件接入 MiniMax，修复 Claude Code 的 MCP 授权传递，并通过分层诊断检查 DSH 实际生效的配置与召回上下文快照。',
        '无需模型凭据即可使用显式 Memory 操作；通过中英文文档搜索、安装教程和 Jupyter 示例继续学习其他工作流。',
        '增强生成过程中的证据访问检查，执行撤销后的 Scope 写入权限，校验 Skill 压缩包原始路径，并支持 Artifact 读取中的弱 ETag 和多个 If-None-Match 值。',
        'Server、客户端和 Agent 集成需一起升级，并在启动时的数据库结构变更前备份数据。Dashboard 改为显式启用、使用静态 Bearer 认证的个人内容查看器；Dream 与 Candidate 审核通过 CLI、Client 或 HTTP API 操作。Server 启动默认读取本地 .env，远程明文 HTTP 连接需要客户端明确同意。Windows 仍为试验性支持。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==1.0.0"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/powercontext-v1.0.0',
  },
  {
    version: 'v0.2.0',
    date: '2026-09-07',
    title: {
      en: 'Organize context, control access, and distribute Skills',
      zh: '组织上下文、控制访问、分发 Skill',
    },
    summary: {
      en: 'PowerContext adds Server-owned Scopes, resource-level access control, and a complete Skill package workflow, with native personal services on macOS, Linux, and Windows.',
      zh: 'PowerContext 新增由 Server 管理的 Scope、资源级访问控制和完整的 Skill 包工作流，并支持 macOS、Linux 和 Windows 原生个人服务。',
    },
    changes: {
      en: [
        'Organize Scopes with parent relationships and explicit context references, reuse Agent bindings, and inspect exact, subtree, or all-Scope views in the Dashboard and Handoff Reports.',
        'Apply one access-control boundary across HTTP, MCP, and Dashboard data, with resource roles, revocable Bindings, audit records, and Casbin or AuthZEN adapters.',
        'Review and version complete Skill packages, including scripts and resources; publish to local Codex or Claude Code targets or deliver exact Revisions through a remote Receiver.',
        'Keep a personal Server running through the native service manager on macOS, Linux, or Windows using powercontext service install/status/uninstall.',
        'Create and read Sources, manage Artifact Revisions through scoped REST endpoints, and explore the interactive Scalar API reference.',
        'Configure separate generation, embedding, and reranking endpoints and model settings; inspect process metrics and host-visible integration diagnostics.',
        'Use the redesigned bilingual documentation site, Agent and API tutorials, and benchmark result pages.',
        'Fix sqlite-vec row accumulation on Memory commits, binary cursor-key persistence on Windows, environment-file parsing, and DSH Scope error handling.',
        'Upgrade Server, clients, and integrations together. Unregistered legacy scope_id values now return scope_not_found; older OceanBase identity columns require utf8mb4_bin collation. Review data migration before upgrading an existing database.',
      ],
      zh: [
        '通过父子关系和显式上下文引用组织 Scope，复用 Agent 绑定，并在 Dashboard 和 Handoff Report 中查看单个 Scope、子树或全部 Scope。',
        '为 HTTP、MCP 和 Dashboard 数据统一执行访问控制，支持资源角色、可撤销的 Binding、审计记录，以及 Casbin 或 AuthZEN 适配器。',
        '审核和管理包含脚本及资源文件的完整 Skill 包，将指定 Revision 发布到本机 Codex、Claude Code，或通过远程 Receiver 分发。',
        '通过 powercontext service install/status/uninstall，使用 macOS、Linux 或 Windows 原生服务管理器运行个人 Server。',
        '通过按 Scope 划分的 REST 接口创建和读取 Source、管理 Artifact Revision，并使用 Scalar 交互式 API 参考。',
        '为生成、Embedding 和重排分别配置端点与模型参数，查看进程指标，并在 Agent Host 中获得集成诊断。',
        '使用重新设计的中英文文档网站、Agent 和 API 教程，以及 Benchmark 结果页面。',
        '修复 Memory 提交时 sqlite-vec 行累积、Windows 二进制游标密钥持久化、环境文件解析和 DSH Scope 错误处理问题。',
        'Server、客户端和集成需一起升级。未注册的旧 scope_id 现在返回 scope_not_found；旧 OceanBase 身份列需使用 utf8mb4_bin 排序规则。升级已有数据库前，请先确认数据迁移方案。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==0.2.0"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/powercontext-v0.2.0',
  },
  {
    version: 'v0.1.0',
    date: '2026-08-31',
    title: {
      en: 'A broader, safer context runtime',
      zh: '覆盖更广、更安全的上下文运行层',
    },
    summary: {
      en: 'This release expands PowerContext across Agent hosts and strengthens local and service deployments.',
      zh: '这个版本扩展了 PowerContext 对 Agent Host 的覆盖，并增强了本地与服务化部署能力。',
    },
    changes: {
      en: [
        'Connect Hermes Agent, OpenCode, Pi Coding Agent, OpenClaw, WorkBuddy, Pydantic AI, LangChain, and LangGraph through official integrations and diagnostics.',
        'Run scheduled processing with tracing, inspect scoped Handoff Reports, and configure PowerContext from the CLI.',
        'Use embedded seekdb or bundled sqlite-vec persistence with explicit embedding dimensions and clearer readiness failures.',
        'Apply safer transport defaults and secret-safe persistence diagnostics.',
      ],
      zh: [
        '通过正式集成和诊断能力连接 Hermes Agent、OpenCode、Pi Coding Agent、OpenClaw、WorkBuddy、Pydantic AI、LangChain 和 LangGraph。',
        '运行带 tracing 的定时处理任务，查看按 scope 划分的 Handoff Report，并通过 CLI 配置 PowerContext。',
        '使用嵌入式 seekdb 或内置 sqlite-vec 持久化，显式指定 embedding 维度，并获得更清晰的 readiness 故障信息。',
        '使用更安全的传输默认值，以及不泄露敏感信息的持久化诊断。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==0.1.0"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/powercontext-v0.1.0',
  },
  {
    version: 'v0.0.2',
    date: '2026-08-20',
    title: {
      en: 'Work continuity across Agents',
      zh: '跨 Agent 的工作连续性',
    },
    summary: {
      en: 'This release adds an evidence-backed workflow for carrying work across sessions and Agent hosts.',
      zh: '这个版本提供基于证据的工作流，用于在不同会话和 Agent Host 之间延续工作。',
    },
    changes: {
      en: [
        'Record a Work Contract, prepare a Handoff, acknowledge receipt, and preserve the Task Outcome.',
        'Use official integrations for Codex, Claude Code, DeepSeek Harness, and Hermes Agent.',
        'Inspect current work through the default Handoff Report, with period comparison and Markdown export.',
        'Handle concurrent Memory changes explicitly and trace bounded context-building stages.',
      ],
      zh: [
        '记录 Work Contract，准备 Handoff，确认接收状态，并保留 Task Outcome。',
        '使用 Codex、Claude Code、DeepSeek Harness 和 Hermes Agent 正式集成。',
        '通过默认启用的 Handoff Report 查看当前工作，并进行周期比较和 Markdown 导出。',
        '显式处理并发 Memory 变更，并追踪有界的上下文构建阶段。',
      ],
    },
    installCommand: 'uv tool install --force "powercontext[cli,server]==0.0.2"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/v0.0.2',
  },
  {
    version: 'v0.0.1',
    date: '2026-08-13',
    title: {
      en: 'First PowerContext release',
      zh: 'PowerContext 首个版本',
    },
    summary: {
      en: 'This release establishes durable, project-scoped context across Agent sessions.',
      zh: '这个版本提供跨 Agent 会话、按项目划分的持久上下文。',
    },
    changes: {
      en: [
        'Remember, search, revise, and retire Memory with citations and revision history.',
        'Connect Codex through the plugin, or use the CLI, Python client, HTTP, and MCP interfaces.',
        'Run the local Server with persistent SQLite storage and no required inference provider.',
      ],
      zh: [
        '通过引用与修订历史记录 Memory，并支持搜索、修订和停用。',
        '通过插件连接 Codex，也可以使用 CLI、Python 客户端、HTTP 和 MCP 接口。',
        '本地 Server 使用 SQLite 持久化存储，基础功能不依赖推理服务。',
      ],
    },
    installCommand: 'uv tool install "powercontext[cli,server]==0.0.1"',
    githubUrl: 'https://github.com/oceanbase/powercontext/releases/tag/v0.0.1',
  },
];
