# PowerContext v1.6.1

## English

PowerContext v1.6.1 improves Atomic Memory processing, Gateway conversation handling, installation and integration reliability, and processing visibility.

- Improve Atomic Memory one_pass completeness, candidate retention and prefixed keep-check error handling. ([#2840](https://github.com/oceanbase/powercontext/pull/2840), [#2841](https://github.com/oceanbase/powercontext/pull/2841))

- Improve Gateway conversation replay and context deduplication, route model requests to explicit Scopes, and support host-marked internal requests. Extend cost guidance and cached-prefix reuse to Chat Completions; actual savings depend on provider cache behavior. ([#2810](https://github.com/oceanbase/powercontext/pull/2810), [#2815](https://github.com/oceanbase/powercontext/pull/2815), [#2837](https://github.com/oceanbase/powercontext/pull/2837))

- Install the Gateway alongside the CLI with verified native release binaries. Improve Gateway-owned recall across integrations, linked Git worktree bindings, completion-aware outcome guidance and recognized-credential redaction. ([#2811](https://github.com/oceanbase/powercontext/pull/2811), [#2875](https://github.com/oceanbase/powercontext/pull/2875), [#2863](https://github.com/oceanbase/powercontext/pull/2863))

- Expose Content Source metadata and configurable size limits, show Source consumption and Topic Memory processing status in the Dashboard, and support viewing and editing Profile generation prompts. ([#2728](https://github.com/oceanbase/powercontext/pull/2728), [#2745](https://github.com/oceanbase/powercontext/pull/2745), [#2727](https://github.com/oceanbase/powercontext/pull/2727), [#2724](https://github.com/oceanbase/powercontext/pull/2724), [#2721](https://github.com/oceanbase/powercontext/pull/2721))

- Harden request-body admission and remote Skill enrollment, validate Source scheduling, and clarify offline maintenance when widening Processing capabilities. ([#2824](https://github.com/oceanbase/powercontext/pull/2824), [#2858](https://github.com/oceanbase/powercontext/pull/2858), [#2758](https://github.com/oceanbase/powercontext/pull/2758), [#2826](https://github.com/oceanbase/powercontext/pull/2826))

- Configure per-Artifact and per-query tag limits with POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_PER_ARTIFACT (default 32, maximum 256) and POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_QUERY_LABELS (default 16, maximum 64). Changes take effect after Server restart. ([#2816](https://github.com/oceanbase/powercontext/pull/2816))

- Upgrade Server, Gateway, SDK, CLI and integrations together. This release adds no schema revision; the managed schema head remains v1_6_0. Databases at earlier released schema revisions require explicit offline maintenance; databases created with unpublished migrations must be rebuilt. Installed-artifact upgrade acceptance is required for each supported source, backend and configuration; release preparation alone does not establish that acceptance.

## 中文

PowerContext v1.6.1 改进 Atomic Memory 处理、Gateway 对话处理、安装与集成可靠性，以及处理状态的可见性。

- 改进 Atomic Memory one_pass 操作完整性、候选保留和前缀提取路径的 keep-check 错误处理。 ([#2840](https://github.com/oceanbase/powercontext/pull/2840), [#2841](https://github.com/oceanbase/powercontext/pull/2841))

- 完善 Gateway 对话重放与上下文去重，将模型请求路由到显式 Scope，并支持 Host 标记内部请求。将成本引导和缓存前缀复用扩展到 Chat Completions；实际节省取决于供应商缓存行为。 ([#2810](https://github.com/oceanbase/powercontext/pull/2810), [#2815](https://github.com/oceanbase/powercontext/pull/2815), [#2837](https://github.com/oceanbase/powercontext/pull/2837))

- 随 CLI 安装经过校验的 Gateway 原生发布二进制。完善各集成中由 Gateway 负责的召回、Git worktree 工作区绑定、任务完成结果引导和已识别凭证的脱敏。 ([#2811](https://github.com/oceanbase/powercontext/pull/2811), [#2875](https://github.com/oceanbase/powercontext/pull/2875), [#2863](https://github.com/oceanbase/powercontext/pull/2863))

- 提供 Content Source 元数据和可配置的大小限制，在 Dashboard 中展示 Source 消费进度与 Topic Memory 处理状态，并支持查看和编辑 Profile 生成提示词。 ([#2728](https://github.com/oceanbase/powercontext/pull/2728), [#2745](https://github.com/oceanbase/powercontext/pull/2745), [#2727](https://github.com/oceanbase/powercontext/pull/2727), [#2724](https://github.com/oceanbase/powercontext/pull/2724), [#2721](https://github.com/oceanbase/powercontext/pull/2721))

- 加强请求体准入和远程 Skill 登记限制，校验 Source 调度配置，并在扩展 Processing 能力时明确提示所需的离线维护。 ([#2824](https://github.com/oceanbase/powercontext/pull/2824), [#2858](https://github.com/oceanbase/powercontext/pull/2858), [#2758](https://github.com/oceanbase/powercontext/pull/2758), [#2826](https://github.com/oceanbase/powercontext/pull/2826))

- 通过 POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_PER_ARTIFACT 配置单个 Artifact 的标签上限（默认 32，最高 256），通过 POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_QUERY_LABELS 配置单次查询的标签上限（默认 16，最高 64）。配置修改在 Server 重启后生效。 ([#2816](https://github.com/oceanbase/powercontext/pull/2816))

- Server、Gateway、SDK、CLI 与集成需协调升级。本版本不新增数据库迁移，托管数据库的 schema head 保持为 v1_6_0。处于更早已发布 schema revision 的数据库需要显式离线维护；使用未发布迁移创建的数据库必须重建。每个受支持的源版本、后端和配置组合均需通过安装产物升级验收；发布准备本身不代表已经通过该验收。
