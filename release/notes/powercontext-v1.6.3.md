# PowerContext v1.6.3

## English

Under identical load test conditions, Memory processing throughput increased by **640%** in PowerContext v1.6.3 compared with v1.6.2. P95 latency dropped by **at least 96%** for both writes and recall. You can customize prompts for memory extraction and Profile generation per Scope and check request budgets before model calls. The Gateway can stream eligible Chat Completions replies as they arrive.

- Assign versioned system prompts to individual Scopes. For example, a personal Scope can focus on durable preferences while a team Scope records working agreements. Configure defaults for Atomic Memory, Topic Memory and Profile generation in POWERCONTEXT_SERVER_SYSTEM_PROMPTS before starting the Server. In enforced mode, assigning an entry requires server.admin. Built-in constraints, Scope instructions and examples still apply. If an assigned entry is removed, restore it or clear the assignment to resume affected operations. ([#3134](https://github.com/oceanbase/powercontext/pull/3134))

- Check generation requests against the model context window and output reserve before sending them. Individual operations can impose tighter limits. Embedding adapters split batches to fit the configured token budget and reject a single text that exceeds the limit before dispatch. ([#2631](https://github.com/oceanbase/powercontext/pull/2631), [#3165](https://github.com/oceanbase/powercontext/pull/3165))

- The Gateway streams Chat Completions replies as they arrive when an API-key upstream returns HTTP 200 with text/event-stream, Core protection is disabled and Core grants early_release for that streaming request. A Gateway started with an enforcing Core requires a restart to use this permission. The subsequent release check cannot retract delivered bytes. Streams that exceed the buffer limit continue without capture. Other protection modes, Responses and OAuth subscriptions keep buffered delivery. ([#3035](https://github.com/oceanbase/powercontext/pull/3035))

- Install the community Antigravity plugin with powercontext setup antigravity for recall, prompt capture and Scope-bound MCP tools. Kimi Code and ZCode can delegate prompt-time recall to the Gateway. DSH and Pi can send the workspace Scope to the configured Gateway provider, which skips recall and capture when no usable Scope is available. ([#2876](https://github.com/oceanbase/powercontext/pull/2876), [#2890](https://github.com/oceanbase/powercontext/pull/2890), [#2891](https://github.com/oceanbase/powercontext/pull/2891), [#2965](https://github.com/oceanbase/powercontext/pull/2965), [#2893](https://github.com/oceanbase/powercontext/pull/2893), [#3176](https://github.com/oceanbase/powercontext/pull/3176))

- Browse memories in the active Desktop space, filter by status, inspect a specific revision and copy its citation. Verify and save model settings for a local Server. Desktop also adds an optional preview package for Ubuntu 24.04. Installer signing and installed-platform testing remain separate. ([#3034](https://github.com/oceanbase/powercontext/pull/3034), [#3082](https://github.com/oceanbase/powercontext/pull/3082), [#2911](https://github.com/oceanbase/powercontext/pull/2911))

- PC-Mate can handle explicit implementation requests in selected Feishu groups. Operators can separately enable github.issueAutoCreate to let members of those groups explicitly request a GitHub issue without per-issue approval. This option defaults to off. Comments and labels still require approval. ([#3137](https://github.com/oceanbase/powercontext/pull/3137))

- Add standalone TXT, CSV, DOCX and PPTX parsers to the knowledge-base plugin. CSV records and PowerPoint slides carry source locations. Uploads and directory imports remain limited to Markdown, PNG, JPEG and WebP. ([#3167](https://github.com/oceanbase/powercontext/pull/3167), [#3056](https://github.com/oceanbase/powercontext/pull/3056), [#2980](https://github.com/oceanbase/powercontext/pull/2980))

- Allow one_pass Atomic Memory rechecks to cite any Source in the current window. Batch verification of memory projections and evidence, fix a deadlock during concurrent publication and defer initialization of inference clients in spawned workers. On Linux, set POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE=true to let eligible workers handle up to eight assignments per process. The v1.6.3 load test used this setting. ([#2839](https://github.com/oceanbase/powercontext/pull/2839), [#3249](https://github.com/oceanbase/powercontext/pull/3249), [#3260](https://github.com/oceanbase/powercontext/pull/3260), [#3164](https://github.com/oceanbase/powercontext/pull/3164), [#3259](https://github.com/oceanbase/powercontext/pull/3259))

- Update health alerts that depend on HTTP 503. When only the local Artifact Processing Supervisor fails, GET /health/ready returns HTTP 200 with status degraded so the API can keep serving traffic. Check artifact_processing_supervisor in the checks object when present. A missing entry means the Supervisor was unobserved. Keep API alerts for HTTP 503 and monitor separate background processes through the Supervisor metric. ([#2984](https://github.com/oceanbase/powercontext/pull/2984))

- Connect an existing Gateway to the reference monitoring stack and use the bundled Grafana 12.4.17 image. The stable release workflow tests Linux amd64 and arm64 Server images before publishing the same archives to Docker Hub, Quay and GHCR. Updating the latest tag requires explicit promotion. ([#2843](https://github.com/oceanbase/powercontext/pull/2843), [#3272](https://github.com/oceanbase/powercontext/pull/3272), [#3191](https://github.com/oceanbase/powercontext/pull/3191))

- Upgrade Server, Gateway, SDK, CLI and integrations together. The managed schema advances from v1_6_0 to v1_6_3 on SQLite, seekDB and OceanBase. It adds indexed is_requested and is_dirty flags to pc_artifact_processing_intents and derives their values from existing counters. For an eligible existing database, stop all writers and back up both the database and its pre-upgrade maintenance directory before running powercontext server db-migrate offline in plan, apply and verify order. For SQLite, save the adjacent directory (e.g. memory.db.pc-migration-state for memory.db) or the configured --evidence-dir. If you roll back, restore the database and its matching pre-upgrade directory together. Verify with the matching Server version before restarting. Rebuild development databases and maintenance plans created with the unpublished 000 revision. ([#3208](https://github.com/oceanbase/powercontext/pull/3208))

- Database upgrade support is limited to source versions, artifacts, backends and configurations that pass full Server acceptance. The release matrix covers twelve combinations starting from 1.3.0. It does not certify every intervening release. Databases retaining legacy Artifact plugin registrations or data or Source write plugin registrations still have no supported in-place upgrade path.

```bash
uv tool install --force "powercontext[cli,server]==1.6.3"
```

### Contributors

Thank you to the authors and co-authors of commits and merged pull requests between v1.6.2 and `4f1b1df7`.

[@AlexStocks](https://github.com/AlexStocks), [@AsperforMias](https://github.com/AsperforMias), [@bailu-ZZ](https://github.com/bailu-ZZ), [@ctxloop](https://github.com/ctxloop), [@CX33071](https://github.com/CX33071), [@Fengzdadi](https://github.com/Fengzdadi), [@frf12](https://github.com/frf12), [@happy-v587](https://github.com/happy-v587), [@hidb4ai](https://github.com/hidb4ai), [@hireview001](https://github.com/hireview001), [@jackie-cqz](https://github.com/jackie-cqz), [@jasper-yl](https://github.com/jasper-yl), [@Jking798](https://github.com/Jking798), [@knqiufan](https://github.com/knqiufan), [@Linux2010](https://github.com/Linux2010), [@Lkx-JY](https://github.com/Lkx-JY), [@Lumea-art](https://github.com/Lumea-art), [@PsiACE](https://github.com/PsiACE), [@Qiao-yq](https://github.com/Qiao-yq), [@stvlynn](https://github.com/stvlynn), [@sunlight798](https://github.com/sunlight798), [@Tech-Circle-48](https://github.com/Tech-Circle-48), [@wycocoyu](https://github.com/wycocoyu), [@xixi-box](https://github.com/xixi-box), [@XnLemon](https://github.com/XnLemon), [@xxs588](https://github.com/xxs588), [@yumestk](https://github.com/yumestk), [@Zxf-xufeng](https://github.com/Zxf-xufeng).

[Full changelog](https://github.com/oceanbase/powercontext/compare/powercontext-v1.6.2...powercontext-v1.6.3)

## 中文

相比 v1.6.2，PowerContext v1.6.3 在同等压测条件下，Memory 处理吞吐提升 **6.4 倍**，写入与召回 P95 延迟均降低 **96% 以上**。本版还支持按 Scope 定制记忆提取和画像生成的提示词，并在调用模型前检查请求预算。符合条件的 Chat Completions 请求可通过 Gateway 实时接收流式回复。

- 按 Scope 绑定带版本的系统提示词。例如，个人空间可侧重长期偏好，团队空间可侧重协作约定。启动 Server 前，通过 POWERCONTEXT_SERVER_SYSTEM_PROMPTS 配置 Atomic Memory、Topic Memory 和 Profile 生成的默认指引。启用权限强制检查时，绑定配置项需要 server.admin 权限。内置约束及各 Scope 的自定义指令和示例继续生效。若删除了仍被绑定的配置项，需恢复该项或解除绑定，相关操作才能继续。 ([#3134](https://github.com/oceanbase/powercontext/pull/3134))

- 生成请求发出前会检查模型上下文窗口和预留输出空间，各操作还可设置更严格的限额。Embedding 适配器按配置的 token 预算拆分批次，单条文本超限时在发送前拒绝请求。 ([#2631](https://github.com/oceanbase/powercontext/pull/2631), [#3165](https://github.com/oceanbase/powercontext/pull/3165))

- 使用 API Key 对接上游时，若 Core 已关闭保护并对当前 Chat Completions 流式请求授予 early_release，Gateway 可实时转发上游返回的 HTTP 200、text/event-stream 响应。若 Gateway 启动时 Core 处于 enforcing 模式，需重启 Gateway 才能使用该许可。后续放行检查无法撤回已发送的内容。超出缓冲区上限的流式回复会继续转发，但不会被采集。其他保护模式、Responses 和 OAuth 订阅继续缓冲完整响应后再放行。 ([#3035](https://github.com/oceanbase/powercontext/pull/3035))

- 通过 powercontext setup antigravity 安装社区版 Antigravity 插件，使用记忆召回、提示词采集和绑定 Scope 的 MCP 工具。Kimi Code 和 ZCode 可将提示时召回交给 Gateway。DSH 和 Pi 可向已配置的 Gateway 供应商传递工作区 Scope，无法确定可用 Scope 时，Gateway 跳过召回和采集。 ([#2876](https://github.com/oceanbase/powercontext/pull/2876), [#2890](https://github.com/oceanbase/powercontext/pull/2890), [#2891](https://github.com/oceanbase/powercontext/pull/2891), [#2965](https://github.com/oceanbase/powercontext/pull/2965), [#2893](https://github.com/oceanbase/powercontext/pull/2893), [#3176](https://github.com/oceanbase/powercontext/pull/3176))

- Desktop 可浏览当前空间的记忆，按状态筛选，查看指定版本并复制引用。支持验证和保存本地 Server 的模型设置，并新增可选的 Ubuntu 24.04 预览安装包。安装包签名和各平台安装验收仍需单独完成。 ([#3034](https://github.com/oceanbase/powercontext/pull/3034), [#3082](https://github.com/oceanbase/powercontext/pull/3082), [#2911](https://github.com/oceanbase/powercontext/pull/2911))

- PC-Mate 可处理指定飞书群中明确提出的开发请求。维护者还可单独启用 github.issueAutoCreate，允许这些群的成员通过明确指令创建 GitHub Issue，免去逐条审批。该选项默认关闭，评论和标签操作仍需审批。 ([#3137](https://github.com/oceanbase/powercontext/pull/3137))

- 知识库插件新增 TXT、CSV、DOCX 和 PPTX 独立解析器，可追溯 CSV 记录和 PowerPoint 幻灯片的来源位置。上传和目录导入仍仅支持 Markdown 及 PNG、JPEG、WebP 图片。 ([#3167](https://github.com/oceanbase/powercontext/pull/3167), [#3056](https://github.com/oceanbase/powercontext/pull/3056), [#2980](https://github.com/oceanbase/powercontext/pull/2980))

- Atomic Memory 的 one_pass 复查可引用当前窗口内任意 Source。批量校验记忆投影和证据，修复并发发布时的死锁，并延后子进程中推理客户端的初始化。Linux 部署可设置 POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE=true，允许符合条件的 Worker 在同一进程内最多处理八个任务。本次压测中，v1.6.3 开启了该选项。 ([#2839](https://github.com/oceanbase/powercontext/pull/2839), [#3249](https://github.com/oceanbase/powercontext/pull/3249), [#3260](https://github.com/oceanbase/powercontext/pull/3260), [#3164](https://github.com/oceanbase/powercontext/pull/3164), [#3259](https://github.com/oceanbase/powercontext/pull/3259))

- 若健康告警只看 HTTP 503，请更新判断条件。仅本地 Artifact Processing Supervisor 异常时，GET /health/ready 返回 HTTP 200，状态为 degraded，API 可继续接收请求。请检查 checks 中的 artifact_processing_supervisor，缺少该字段表示未观测到 Supervisor 状态。保留 API 的 HTTP 503 告警，独立后台进程则通过 Supervisor 指标监控。 ([#2984](https://github.com/oceanbase/powercontext/pull/2984))

- 可将已有 Gateway 接入参考监控栈，配套 Grafana 镜像升级至 12.4.17。稳定版发布流程先测试 Linux amd64 和 arm64 的 Server 镜像，再将通过测试的同一份镜像归档发布到 Docker Hub、Quay 和 GHCR。latest 标签仍需手动更新。 ([#2843](https://github.com/oceanbase/powercontext/pull/2843), [#3272](https://github.com/oceanbase/powercontext/pull/3272), [#3191](https://github.com/oceanbase/powercontext/pull/3191))

- 请协调升级 Server、Gateway、SDK、CLI 和集成。SQLite、seekDB 和 OceanBase 的托管数据库版本由 v1_6_0 升至 v1_6_3。迁移为 pc_artifact_processing_intents 增加带索引的 is_requested 和 is_dirty 标记，并根据已有计数器回填。对于符合升级条件的已有数据库，请先停止所有写入，同时备份数据库和升级前的维护目录，再离线依次执行 powercontext server db-migrate 的 plan、apply 和 verify。SQLite 默认使用数据库文件旁的维护目录（例如 memory.db 对应 memory.db.pc-migration-state），若指定了 --evidence-dir，请备份该目录。回滚时须成对恢复数据库和升级前的维护目录。使用对应版本的 Server 验证通过后再重启。使用未发布的 000 版本创建的开发数据库和维护计划需重建。 ([#3208](https://github.com/oceanbase/powercontext/pull/3208))

- 数据库升级支持仅限于通过完整 Server 验收的源版本、产物、后端和配置组合。发布验收矩阵覆盖从 1.3.0 出发的十二种组合，无法据此确认所有中间版本的升级路径。仍保留旧版 Artifact 插件登记、数据或 Source 写入插件登记的数据库，依然不支持原地升级。

```bash
uv tool install --force "powercontext[cli,server]==1.6.3"
```

### 贡献者

感谢从 v1.6.2 到 `4f1b1df7` 期间提交代码、文档和已合并 PR 的作者与共同作者。

[@AlexStocks](https://github.com/AlexStocks), [@AsperforMias](https://github.com/AsperforMias), [@bailu-ZZ](https://github.com/bailu-ZZ), [@ctxloop](https://github.com/ctxloop), [@CX33071](https://github.com/CX33071), [@Fengzdadi](https://github.com/Fengzdadi), [@frf12](https://github.com/frf12), [@happy-v587](https://github.com/happy-v587), [@hidb4ai](https://github.com/hidb4ai), [@hireview001](https://github.com/hireview001), [@jackie-cqz](https://github.com/jackie-cqz), [@jasper-yl](https://github.com/jasper-yl), [@Jking798](https://github.com/Jking798), [@knqiufan](https://github.com/knqiufan), [@Linux2010](https://github.com/Linux2010), [@Lkx-JY](https://github.com/Lkx-JY), [@Lumea-art](https://github.com/Lumea-art), [@PsiACE](https://github.com/PsiACE), [@Qiao-yq](https://github.com/Qiao-yq), [@stvlynn](https://github.com/stvlynn), [@sunlight798](https://github.com/sunlight798), [@Tech-Circle-48](https://github.com/Tech-Circle-48), [@wycocoyu](https://github.com/wycocoyu), [@xixi-box](https://github.com/xixi-box), [@XnLemon](https://github.com/XnLemon), [@xxs588](https://github.com/xxs588), [@yumestk](https://github.com/yumestk), [@Zxf-xufeng](https://github.com/Zxf-xufeng)。

[完整变更](https://github.com/oceanbase/powercontext/compare/powercontext-v1.6.2...powercontext-v1.6.3)
