---
title: 知识库插件
description: 导入 Markdown、HTML 和图片，维护文档版本，并跨知识库 Scope 检索。
---

# 知识库插件

`knowledge-base` 插件实现 [RFC #2570](https://github.com/oceanbase/powercontext/pull/2570)，拥有 `document` Artifact family，
支持 SQLite、嵌入式 SeekDB 和 OceanBase MySQL 租户，提供导入、解析、不可变 chunk 结果、混合检索和 Dashboard 页面。

要求 Server 版本包含框架 RFC [#2659](https://github.com/oceanbase/powercontext/pull/2659) 和实现
[#2660](https://github.com/oceanbase/powercontext/pull/2660) 所定义的契约。本插件不携带 core／框架补丁。
Dashboard 文档操作使用框架 `client.artifacts` 桥接。

## 安装与启动

从仓库检出目录执行。以下命令创建独立本地实例、安装可选模型／OCR 依赖，并仅监听本机。
首次向量调用下载固定版本的公开模型；离线部署前应准备模型缓存。Server 与 Worker 必须使用相同的 Python 环境、插件代码和本地数据目录。
插件通过 `.pluginignore` 把 `frontend/` 排除在发现、指纹和运行时快照之外。可以按下面的命令 staging 整个
`plugins/knowledge-base/`，开发时也可以把 `POWERCONTEXT_SERVER_PLUGINS_DIR` 直接指向 checkout 的 `plugins/`；
部署时应从干净检出复制，或复制时排除 `node_modules`。

```bash
uv sync --locked --extra knowledge-base --extra server --extra cli
mkdir -p "$PWD/.powercontext/kb-demo/plugins"
mkdir -p "$PWD/.powercontext/kb-demo/plugins"
cp -R plugins/knowledge-base "$PWD/.powercontext/kb-demo/plugins/knowledge-base"
export POWERCONTEXT_KB_DATA_DIR="$PWD/.powercontext/kb-demo/data"
export POWERCONTEXT_KB_IMPORT_ROOTS="$PWD/docs"
export POWERCONTEXT_SERVER_PLUGINS_DIR="$PWD/.powercontext/kb-demo/plugins"
export POWERCONTEXT_SERVER_WORKSPACE="$PWD/.powercontext/kb-demo"
export POWERCONTEXT_SERVER_DATABASE='{"kind":"sqlite","url":"sqlite+aiosqlite:///.powercontext/kb-demo/core.db"}'
export POWERCONTEXT_SERVER_RUNTIME='{"artifact_processing_families":[]}'
export POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true
uv run --no-sync powercontext server run --host 127.0.0.1 --port 8765
```

沿用部署的认证与权限配置，登录后打开 `/dashboard/plugins/knowledge-base`，在插件顶部导航中选择空间和知识库。
宿主 Scope 选择器默认不列出插件创建的 Scope。通过显式 `?scope=<知识库-scope-id>` URL 可定位所属空间并打开知识库，
不改变用户默认空间。
普通或不可访问的知识库 Scope 会显示提示，用户可在默认空间中选择知识库或切换空间。
空间创建／重命名、知识库创建和处理配置要求 `server.admin`；导入要求 Scope contribute，检索要求 Scope read；
编辑与遗忘还检查 Artifact 权限。插件页面拿不到会话凭据；Dashboard 桥接仅转发已声明的插件路由，以及显式启用的本插件 family 操作，
保留调用者身份和版本前置条件。
针对已有文档的新替换请求，包括文件变化后重新上传、重试和显式重解析，还要求该文档的 Artifact write 权限。
重放已经接受的请求时，保留原先固定的版本基准和回执。

使用 SeekDB 时另安装 `--extra seekdb` 并配置核心 SeekDB 数据库。OceanBase 按 Server 部署指南准备 MySQL 用户租户与核心数据库。
插件使用相同后端／账号的独立数据库，名称为 `powercontext_plugin_knowledge_base`。
账号不能创建数据库时，管理员可预建，启动错误会给出准确名称。核心表不增加字段。
SQLite 使用框架管理的插件存储目录中的独立数据库文件。

`POWERCONTEXT_KB_IMPORT_ROOTS` 使用操作系统路径分隔符列出允许的本地目录；空值禁用 Server 目录导入，仍允许浏览器上传。
单文件上限 16 MiB，图片上限 2,500 万像素，每批最多 100 个明确路径，单文档最多 2,000 个 chunk。
Server／Worker 必须共享本地文件系统。本期不包含远端对象存储、PDF／Office／EPUB、恢复、永久清理和生成式问答。

## 空间、创建与重试

空间是插件内部的组织层 Scope，不是核心父 Scope 或权限租户。每个知识库 Scope 属于一个空间。
首次解析默认空间时创建个人空间；默认关系以认证主体为键，切换时检查当前版本。可见空间不意味着具有其中知识库的权限。

记 `P=/v1/plugins/knowledge-base/api`。通过 `GET P/me/default-space` 获取默认空间。
创建知识库时必须明确指定空间和稳定的请求键：

```json
{"space_scope_id":"<space ID>","title":"Operations","idempotency_key":"operations-create-1"}
```

将其提交到 `POST P/knowledge-bases`，返回 `scope_id`、插件配置和配置 `version`。
创建身份包含调用者、明确的空间和请求键。即使默认空间已改变，也用**相同正文和请求键**重试；
核心 Scope 已创建而插件归属未提交时，重试修复同一个知识库。缺少空间返回 422，同一身份变更创建参数则冲突。
没有完成注册的 Scope 不允许导入，也不进入空间检索。

`GET/POST P/spaces` 列表／创建空间，`PATCH P/spaces/{space_id}` 用 `{title,version}` 重命名。
`PUT P/me/default-space` 接收 `{space_scope_id,version}`；`GET P/knowledge-bases?space_scope_id=...` 只返回可读知识库。

## 导入与处理

通过插件顶部导航选择空间和知识库，在选择器旁新建知识库；文档、检索测试和设置共用完整内容区。宿主 Dashboard 导航保持不变。

首次上传前若浏览器无法读取文件，页面会提示重新选择。已发送的上传未收到明确回执时显示“结果待确认”，即使重试时读取原文件失败，也会保留该状态。在当前导入窗口重试会沿用原文件字节和幂等键，只重试待确认项。

Dashboard 支持选择／拖拽上传，以及明确指定 Server 目录文件。Markdown 内图片保留引用；
独立导入的 PNG／JPEG／WebP 图片使用 RapidOCR 和 ONNX Runtime，生成带原始文字框、阅读顺序、置信度的 Markdown 文本块。
HTML 由 trafilatura 抽取正文并清理导航、广告和页脚，按标题、段落、列表、表格、代码和引用生成结构化块，
并保留每个块所映射到的正文节点路径。
HTML 块在 `locator` 旁发布 `source_locator`：`kind` 为 `markup`，`path` 是该块映射到的正文节点，`block` 表示块的类型；
`block`、`language`、`rows`、`columns` 仅在该 chunk 仍对应单个节点时描述整块，合并后不再成立时会被清空。

`block_char_start`、`block_char_end` 是合并后、切分前的渲染块文本中的零基、左闭右开偏移。对于长正文块，`rendered_block[start:end]` 就是 chunk 文本。长代码块切分后，偏移选中其中的代码正文；每个返回片段会补齐自己的起止围栏，并将围栏计入 `max_chars`。这些新增围栏不计入定位区间。偏移不指向原始 HTML，也不用于切片接口返回的 chunk 字符串。

节点路径可重放，因为解析结果与记录的
`parser_profile` 绑定，该 profile 概括了 trafilatura 版本、抽取输出设置和映射实现；任一项变化都需要显式重新处理，文档才会重新发布。
Prepared Context 只携带块类型。Markdown 保留指向存档文件的 `line_start`、`line_end`，Prepared Context 会把它们投影为
有界的 `source_locator`。
Markdown 与 HTML 都按标题组织和合并块，OCR 文本按阅读顺序排列。切分在配置的长度内优先选择句子和行边界；HTML 还会为每个代码片段保留完整围栏，并确保正文切分边界不截断 Markdown 转义。默认最大 360 字符、重叠 40 字符；向量化前检查完整输入的 tokenizer 长度。
Markdown 中的 HTML 块（包括 HTML 表格）在 chunk 中保留原始内容和出处行号。

浏览器上传把文件字节提交到：

```text
POST P/scopes/{scope_id}/uploads?relative_path=runbooks/restart.md&idempotency_key=upload-1
Content-Type: application/octet-stream
```

本地导入向 `POST P/scopes/{scope_id}/imports` 提交：

```json
{"root":"/allowed/runbooks","paths":["restart.md","checklist.png"],"idempotency_key":"batch-1"}
```

目录导入按路径逐项返回结果。确定性的文件错误、请求冲突或缺少文档写权限时，该项 `accepted` 为 false；冲突和权限错误还包含
`status` 和 `error`。其余文件继续处理，成功项保留请求与 Source 回执；基础设施故障仍会使请求失败。

本地导入拒绝路径穿越和文件符号链接。OpenDAL 管理按内容寻址的不可变本地快照，Worker 读取时校验摘要。
浏览器上传和目录导入拥有独立、稳定的 collection 身份。同 collection／路径对应同一文档；字节变化产生新原文 Source，重命名视为新文档。
字节与配置未变化时可复用已发布文档，不重复解析；同一请求键提交不同字节／显式参数会冲突，重试沿用首次接受时固定的配置。

接受导入时固定快照、原文 Source、处理配置、向量模型配置和预期 document revision。
只有 `knowledge-base-process` Source 进入框架 cursor／Supervisor，`knowledge-base-file` 仅作为不可变证据。
不新增插件任务队列或调度器。确定性的输入错误被记录，后续文件仍可处理；基础设施错误沿用框架窗口重试／退避，可能阻塞该 Scope，直到故障修复。

`GET P/scopes/{s}/imports/{request_id}` 显示 pending／processing／failed，或经核心历史验证的完成状态，同时单独展示可用版本。
`POST .../imports/{request_id}/retry` 接收**新的** `idempotency_key`，创建新处理请求。
状态响应及文档列表的 `requests` 包含 `relative_path`，未发布文档也能按文件名识别。
Dashboard 的“重新提交解析”使用该请求保存的快照；默认保护人工修改，只有勾选确认才发送
`manual_edits_policy:"replace"`。这也支持人工编辑后上传新版原文产生的处理冲突。
`GET P/scopes/{s}/documents` 返回的近期请求采用相同的发布校验；即使处理观察记录仍为 processing，已提交的任务也返回 completed。
状态接口和近期请求中的 `published_revision` 表示该请求实际发布的版本，未发布时为 null。原文和配置未变化时，导入成功并沿用当前版本。所选知识库发布变更或读取其文档时收到 HTTP 403，Dashboard 会清除已显示的检索结果并保留检索条件。重新检索即可获取当前结果。
`POST P/scopes/{s}/documents/{d}/reprocess` 按当前配置重新解析；可选 `manual_edits_policy:"replace"` 明确允许替换人工修改，
否则冲突的重解析失败。可选 `expected_revision` 在文档已偏离选中版本时以 HTTP 409 拒绝新请求；Dashboard 总是传入此条件。
重解析同时固定原文快照及其对应的 document revision。并发上传、编辑或遗忘会阻止过期处理结果发布，
包括读取快照期间发生的变化；如需使用最新原文，应提交新的重解析请求。
以相同重解析键和显式文档／策略／版本条件重试时，返回已接受请求的回执，即使原文件或处理配置已经变化。
Source 登记中断时也从原先固定的输入和版本基准继续，不以当前 revision 重新确定基准；同键改用其他文档、策略、版本条件或操作会返回冲突。
同步 chunk 编辑在发布时也检查治理版本；向量准备期间发生遗忘时，编辑会被拒绝。

`GET P/scopes/{s}/settings` 返回知识库归属、配置及配置版本，要求 Scope read 权限。
`PATCH P/scopes/{s}/settings` 接收 `{version,chunking:{max_chars,overlap}}`；已有文档只在重解析后改变。
如果引用链接无法容纳在分块大小内，解析会失败，已发布文档保持不变。请增大 `max_chars` 后重试失败的处理请求。
部署使用插件独立、固定版本的 `BAAI/bge-small-zh-v1.5` 512 维模型，不继承核心模型。
本期不支持在线切换模型，配置指纹不一致时拒绝处理。后续解析器可实现内部解析协议并在
`pc_knowledge_base/content.py` 注册扩展名，不需要新增 Artifact 插件。

## 读取、编辑与遗忘

通用 Artifact GET／历史版本接口返回精简 manifest，包括标题、结果身份、chunk 数量、原文引用和处理配置。
chunk 正文保存在独立不可变记录中，通过以下插件接口读取：

| 操作 | `P/scopes/{s}/documents/{d}/revisions/{rev}` 下的接口 |
| --- | --- |
| chunk 目录 | `GET /chunks?offset=0&limit=50`，仅元数据，最多 100 条 |
| 单个 chunk | `GET /chunks/{chunk_id}` |
| 批量正文 | `POST /chunks/batch-get`，正文 `{"chunk_ids":["..."]}`，最多 100 个 |

明确版本不存在时不会回退到当前版本。编辑使用通用 `PUT /v1/scopes/{s}/artifacts/document/{d}`，
带 `If-Match: "revision:3"`：

```json
{"content":{"operation":"edit_chunk","chunk_id":"<ID>","text":"Verify the latest backup before restarting."}}
```

移除 chunk 使用 `operation:"remove_chunk"`，不传 `text`。编辑和移除操作都同步完成，新增一个 document revision，
并由核心生成包含原始编辑命令的 lineage-only Source。手动替换正文保留逻辑 chunk ID，重新切块生成新 ID。
移除最后一块形成合法空版本，历史 chunk 和索引继续保留。
批量移除使用 `{"content":{"operation":"remove_chunks","chunk_ids":["<ID1>","<ID2>"]}}`，
沿用相同的版本前置条件。一次接受 1–100 个当前版本内、不重复的 chunk ID；任一 ID 无效或版本冲突时整批拒绝。
一次成功的批量操作只生成一个 document revision 和一条编辑证据 Source。
文档总览支持多选后批量遗忘或重新解析。全选仅包含当前筛选后已加载的可检索文档；切换空间、知识库或筛选条件会清空选择，
版本变化的文档会退出选择。确认时固定每篇文档的 Scope 和版本，逐篇调用现有单文档接口并展示结果；单篇失败不回滚其他成功项。
重新解析默认保护人工修改，只有在确认框明确勾选后才允许覆盖。“已提交解析”不代表解析完成，最终状态在处理记录中查看。
失败后应先刷新状态再重新选择，不自动重试整批操作。

界面支持跨已加载分块页多选，切换版本时清空选择，历史版本不允许修改。
重新分块可先在“设置”调整参数，再执行“文档 → 更多 → 重新解析”，从保存的原文快照重新生成分块及检索索引；
存在人工修改时需要确认替换。后台完成后会刷新版本、目录，并使旧的检索结果失效。

新结果及索引先持久化，再提交 manifest；发布失败只留下不可见的未引用结果。

`POST /v1/scopes/{s}/artifacts/document/{d}/forget` 接收 `{revision,state_version}`。
遗忘把生命周期改为 deprecated，不新增文档版本和编辑 Source。普通检索立即排除，已授权的明确历史版本仍可读取。
原文 Source 和快照保留。本期不实现 Source 删除、级联删除或恢复。

## 检索与存储

```json
{"space_scope_id":"<space ID>","scope_ids":["<operations Scope>","<development Scope>"],"query":"restart prerequisites","mode":"hybrid","limit":10}
```

提交到 `POST P/retrieve`。省略空间时解析当前默认空间；省略 `scope_ids` 选择其中可读知识库，明确传空数组则不选择任何库。
明确选择不可读或其他空间的知识库会使整个请求失败。最多选择 20 个库、返回 50 个命中。
`POST P/scopes/{s}/retrieve` 直接查询单库，不受默认空间影响；若传 `scope_ids`，必须只包含路径中的知识库，
空数组或其他知识库返回 422，不会静默忽略。通用 document 搜索与 Prepared Context 复用当前版本过滤。
插件检索接口逐块返回结果。通用 Artifact 搜索适配层最多召回 50 个排序后的 chunk，按 document revision 汇总，limit 按文档计数；
文档得分取其最佳命中 chunk 的得分。Prepared Context 接收汇总片段，文本中保留 chunk ID、标题路径、原始 Source 引用、位置和人工修改标记，
避免 Artifact 级去重丢掉同一文档的其他命中片段；输出仍受上下文字节预算限制。

SQLite 使用 FTS5 和 sqlite-vec 余弦距离；SeekDB／OceanBase 使用原生 FULLTEXT 和 VECTOR 存储／距离计算。
先融合全文与向量排序，再校验当前 active document／result／模型配置，并补充候选，不直接比较各库原始 BM25 分数。
命中包含 Scope、明确文档版本、chunk ID、原始 Source 和位置。每路候选最多 5,000；大量历史结果可能影响召回率，本期不承诺大规模性能。

原生全文索引使用 space 分词器并设置 `min_token_size=1`，保留插件分词产生的中文短词。
启动时先从已有投影的 tokens 构建 `kb_tokens_v2`，再移除旧的 `kb_tokens` 索引；升级中断后可重试。
该过程保留 chunk 身份、正文、向量及 document 版本，无需重新解析原文。升级时应预留索引构建时间；
初始化完成后，进程才开始处理知识库请求。

插件身份字段保留完整的规范调用方标识，包括 `user:` 或 `service:` 前缀及最长 255 字符的身份 ID。
初始化会将 SeekDB／OceanBase 中已有的身份字段扩展到 263 字符，不改变已存身份、默认空间或归属关系。
扩展中断后可继续执行；SQLite 无需扩展列宽。

四张插件领域表为 `pc_knowledge_base_spaces`、`pc_knowledge_base_space_defaults`、`pc_knowledge_base_resources`、
`pc_knowledge_base_chunks`；全文／向量投影属于派生结构。核心仍管理 Artifact 版本、生命周期、编辑证据、Source、cursor、租约与重试。
备份实例时应一起保留核心数据库、插件数据库和快照目录。

## 验证

```bash
uv run --locked --extra knowledge-base pytest tests/knowledge_base tests/e2e/test_knowledge_base.py
```

默认端到端测试只在临时插件副本中使用确定性向量，正式插件没有模拟向量回退。
设置 `POWERCONTEXT_TEST_KB_MODELS` 为已准备模型的本地数据目录，可额外运行真实向量模型验收。
设置 `POWERCONTEXT_TEST_KB_SQL` 为隔离的 OceanBase／SeekDB 配置以验证原生投影；
设置 `POWERCONTEXT_TEST_KB_SERVER_DATABASE` 为隔离核心数据库配置以验证完整 Server／Worker 流程。

默认空间失去访问权限后，`GET P/me/default-space` 仍返回自己的已保存 ID／version 和 `available=false`，
`GET P/spaces` 仍能列出其他可见空间。显式选择空间并用保存的 version 更新默认值；隐式列表／检索不会自动换库。
本地目录导入通过目录描述符逐级打开路径，拒绝校验后根目录、祖先或文件被替换为符号链接。
SQL 插件库按插件名命名，不按 core 库名隔离；同一 SQL tenant 内独立部署需隔离插件库／账号。
