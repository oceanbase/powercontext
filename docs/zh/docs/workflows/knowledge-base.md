---
title: 知识库插件
description: 导入 Markdown、HTML 和图片，维护文档版本，并跨知识库 Scope 检索。
---

# 知识库插件

本指南面向搭建团队文档知识库的开发者与运维人员，说明如何安装配置 `knowledge-base` 插件，管理空间与知识库、导入并编辑分块，以及执行跨库混合检索。

`knowledge-base` 插件提供独立的 `document` Artifact family，支持 SQLite、SeekDB 与 OceanBase MySQL 租户，覆盖文档导入、解析、不可变 chunk 管理与混合检索（Dashboard 经 `client.artifacts` 桥接）。

## 第一次检索

本演练使用本地 Dashboard 单身份模式（`POWERCONTEXT_SERVER_ACCESS_MODE=disabled`）和一个 Markdown 文件。上传前请先确认当前版本支持的文件类型：Markdown（`.md`）、HTML（`.html`、`.htm`）以及 PNG、JPEG、WebP 图片；本版本不解析 PDF、Office 和 EPUB 文件。

1. 打开 `/dashboard/plugins/knowledge-base`，选择空间，然后创建或选择一个知识库。本地演练可使用首次访问时自动创建的个人空间。
2. 创建内容为 `Check the backup timestamp before restarting.` 的 `restart.md` 并上传。浏览器能读取文件时可拖拽上传；使用 Server 目录导入时，路径必须位于 `POWERCONTEXT_KB_IMPORT_ROOTS` 之下。
3. 等待文档的处理记录显示 `completed`，并出现当前 revision。上传只表示请求已受理；解析、向量化和索引发布由 Worker 完成。
4. 打开**检索测试**，保持目标知识库选中，选择**全文检索**（`fts`），搜索 `backup timestamp`。
5. 命中项显示匹配段落、所属知识库、文档 revision 和原文来源路径（`restart.md`）。点击**定位分块**，在阅读器中打开该版本，查看分块序号（例如 `#1`）和原文行号范围。如需原始 `chunk_id`，请使用[带认证的 HTTP 示例](#访问入口与权限边界)。全文查询不调用向量模型，文档处理、混合检索和向量检索则需要调用。检索结果是匹配段落，不是生成式回答。

## 在现有 Server 上启用

插件采用复制安装：只安装 Python extra 不会启用插件。Server 与 Worker 必须使用相同的 Python 环境、插件文件和本地文件系统。

1. 确认正在运行的版本。将 `SERVER_URL` 设为现有 Server 的地址，后续步骤沿用该地址。

   ```bash
   SERVER_URL=http://127.0.0.1:8000
   ```

   启用强制鉴权时，将 shell 中的 `POWERCONTEXT_TOKEN` 设为该部署中具有 `server.observe` 权限的 Bearer token：

   ```bash
   curl --fail -H "Authorization: Bearer $POWERCONTEXT_TOKEN" "$SERVER_URL/v1/server-info"
   ```

   如果 `POWERCONTEXT_SERVER_ACCESS_MODE=disabled`，省略认证请求头：

   ```bash
   curl --fail "$SERVER_URL/v1/server-info"
   ```

2. 将 shell 中的 `SERVER_VERSION` 设为上述响应中的 `package_version`（例如 `SERVER_VERSION=1.6.2`）。本地 CLI 的版本可能不同。请使用匹配的发布 tag，并将同一版本的软件包和 extra 安装到 Server 与 Worker 实际使用的环境：

   ```bash
   git clone --depth 1 --branch "powercontext-v${SERVER_VERSION}" https://github.com/oceanbase/powercontext.git
   cd powercontext
   uv pip install "powercontext[server,knowledge-base]==${SERVER_VERSION}" --python /path/to/server/python
   ```

   若使用 `uv tool` 安装，可改为在原工具环境中重装同一版本并加入 extra：

   ```bash
   uv tool install --force "powercontext[cli,server,knowledge-base]==${SERVER_VERSION}"
   ```

   插件 README（[v1.6.2 示例](https://github.com/oceanbase/powercontext/blob/powercontext-v1.6.2/plugins/knowledge-base/README.md)）也列出了依赖与目录安装步骤。

3. 把插件内容（保留目录名 `knowledge-base`）复制到 Server 配置的插件目录：

   ```bash
   export POWERCONTEXT_SERVER_PLUGINS_DIR=/srv/powercontext/plugins
   mkdir -p "$POWERCONTEXT_SERVER_PLUGINS_DIR/knowledge-base"
   cp -R plugins/knowledge-base/. "$POWERCONTEXT_SERVER_PLUGINS_DIR/knowledge-base/"
   ```

   如果原实例已配置插件目录，请沿用原目录。复制目录中的内容，避免重复执行时生成 `knowledge-base/knowledge-base/`。

4. 为知识库准备一个持久化的本地目录，例如：

   ```bash
   export POWERCONTEXT_KB_DATA_DIR=/srv/powercontext/kb-data
   mkdir -p "$POWERCONTEXT_KB_DATA_DIR"
   ```

   在 Server 与 Worker 的环境文件或服务定义中，将 `POWERCONTEXT_KB_DATA_DIR` 设为同一个绝对路径，并将 `POWERCONTEXT_SERVER_PLUGINS_DIR` 设为第 3 步的插件目录。所有进程都要能写入该数据目录，且目录在重启后仍须保留，其中保存上传快照和向量模型缓存。使用容器时，将该目录挂载到 Server 和所有 Worker 的同一路径。升级时，请沿用原有的插件数据库、数据目录、[本地向量模型](#选择本地向量模型)和 FastEmbed 版本。

   重启原有 Server 和所有 Worker，让环境变量生效。在终端执行 `export` 或等待插件重新扫描，都不会更新正在运行的进程环境。

5. 在原 Server 地址检查插件是否被发现，并验证插件接口实际可用。使用部署的管理员 token；若未启用鉴权，可省略认证请求头。

   ```bash
   curl --fail -H "Authorization: Bearer $ADMIN_TOKEN" "$SERVER_URL/v1/plugins"
   curl --fail -H "Authorization: Bearer $ADMIN_TOKEN" "$SERVER_URL/v1/plugins/knowledge-base/api/me/default-space"
   ```

   确认 `knowledge-base` 已加载且没有 `last_check_failure`，并确认第二个请求返回 HTTP 200 及 `space_scope_id`。列表显示已加载，不代表插件已完成初始化。如果插件接口返回 HTTP 503 `plugin_unavailable`，请检查实际服务环境中的共享目录配置与权限。

   如需验证文档处理，在支持 Dashboard 的部署中按[第一次检索](#第一次检索)在同一 Server 上操作。等待 Worker 发布 `restart.md` 后，确认全文检索 `backup timestamp` 能返回示例段落，并标明原文来源为 `restart.md`。若 Dashboard 已关闭，在示例文档发布后，使用[带认证的 HTTP 示例](#访问入口与权限边界)请求同一 Server，核对命中内容与来源。无需 Dashboard 即可[通过 HTTP 上传示例文件](#导入与处理)。

## 本地演示安装与启动

仅安装插件不会升级 Server：目标 Server 须已包含框架契约 [RFC #2659](https://github.com/oceanbase/powercontext/pull/2659) 与实现 [#2660](https://github.com/oceanbase/powercontext/pull/2660)，本插件不携带 core／框架补丁。

请在仓库检出目录中运行以下命令，并确保 `.powercontext/kb-demo` 尚未使用。命令会为插件数据库设置独立的 `POWERCONTEXT_HOME`，安装可选模型和 OCR 依赖，并仅监听本机。若已有索引，请沿用原来的 `POWERCONTEXT_HOME` 和插件数据目录。Server 与 Worker 必须共享相同的 Python 环境、插件代码和本地数据目录。

插件通过 `.pluginignore` 将 `frontend/` 排除在发现、指纹与运行时快照之外：开发时可将 `POWERCONTEXT_SERVER_PLUGINS_DIR` 指向检出目录的 `plugins/`，部署时请从干净检出复制（或排除 `node_modules`）。

```bash
uv sync --locked --extra knowledge-base --extra server --extra cli
mkdir -p "$PWD/.powercontext/kb-demo/plugins/knowledge-base"
cp -R plugins/knowledge-base/. "$PWD/.powercontext/kb-demo/plugins/knowledge-base/"
export POWERCONTEXT_HOME="$PWD/.powercontext/kb-demo/home"
export POWERCONTEXT_KB_DATA_DIR="$PWD/.powercontext/kb-demo/data"
export POWERCONTEXT_KB_IMPORT_ROOTS="$PWD/docs"
export POWERCONTEXT_SERVER_PLUGINS_DIR="$PWD/.powercontext/kb-demo/plugins"
export POWERCONTEXT_SERVER_WORKSPACE="$PWD/.powercontext/kb-demo"
export POWERCONTEXT_SERVER_DATABASE='{"kind":"sqlite","url":"sqlite+aiosqlite:///.powercontext/kb-demo/core.db"}'
export POWERCONTEXT_SERVER_RUNTIME='{"artifact_processing_families":[]}'
export POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true
uv run --no-sync powercontext server run --host 127.0.0.1 --port 8765
```

> [!TIP]
> 首次向量调用会下载固定版本的公开模型；离线部署前请提前准备本地模型缓存。

## 访问入口与权限边界

本地 Dashboard 演练使用单身份部署：`POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true`、`POWERCONTEXT_SERVER_ACCESS_MODE=disabled`，无需登录或逐用户授权。开启强制认证后，所有静态 Server token 持有者共享同一管理员身份；Dashboard 不提供多用户 RBAC、账户或邀请。注入 Authentication Provider 或 AccessControlService 的部署必须关闭 Dashboard。共享 token 与多成员访问限制见[部署 Server](../operate/deploy-server.md#启用鉴权)。

登录后访问 `/dashboard/plugins/knowledge-base`，通过插件顶部导航选择空间和知识库。宿主 Scope 选择器默认不列出插件 Scope；可通过 `?scope=<知识库-scope-id>` 直达指定知识库（不改变默认空间），遇到无权访问的 Scope 时可切回默认空间选择。

| 操作 | 所需权限 | 说明 |
| --- | --- | --- |
| 创建／重命名空间、创建知识库、修改处理配置 | `server.admin` | 管理级配置操作 |
| 导入文档 | Scope `contribute` | 浏览器上传或本地目录导入 |
| 检索与读取配置 | Scope `read` | 单库或跨库检索 |
| 编辑、遗忘已有文档 | 对应文档的 Artifact `write` | 同时校验版本前置条件 |
| 替换已有文档（新上传、重试或重解析） | Scope `contribute`，以及该文档的 Artifact `write` | 路由先要求 `scope.contribute`，接受请求时再要求该文档的 `artifact.write` |

插件页面无法访问会话凭据；Dashboard 桥接仅转发已声明的插件路由及本插件 family 操作，并保留调用者身份与版本前置条件。重放已接受的请求时，沿用原先固定的版本基准和回执。

对某个知识库拥有 Scope `read` 权限的调用者，可在不切换默认空间的情况下直接检索。将 `SERVER_URL` 设为目标 Server 地址，未设置时使用下方的本机地址：

```bash
curl --fail \
  -H "Authorization: Bearer $POWERCONTEXT_TOKEN" \
  -H "Content-Type: application/json" \
  --data '{"query":"backup timestamp","mode":"fts","limit":5}' \
  "${SERVER_URL:-http://127.0.0.1:8000}/v1/plugins/knowledge-base/api/scopes/$KNOWLEDGE_BASE_SCOPE_ID/retrieve"
```

每个 `hits` 项包含 `text`、`chunk_id`、`heading_path`、`locator` 和 `source`；`scope_id` 与 `document` 标识知识库和精确 revision。对 Markdown 命中，`locator` 给出原文行号范围，`source` 是来源引用而非文件名。要核对文件名，请调用 `GET /v1/plugins/knowledge-base/api/scopes/{scope_id}/documents`，用命中的 `document.artifact_id` 匹配文档项的 `ref.artifact_id`，再查看该项的 `content.relative_path`（本演练中为 `restart.md`）。`ACCESS_MODE=disabled` 时可省略 `Authorization` 请求头。

### 数据库后端与导入限制

- **SeekDB / OceanBase**：SeekDB 需额外安装 `--extra seekdb`；OceanBase 按 Server 部署指南准备 MySQL 用户租户。插件在相同后端／账号下使用独立数据库 `powercontext_plugin_knowledge_base`（核心表不增字段）；账号无建库权限时管理员可预建，启动报错会提示准确库名。
- **SQLite**：自动使用框架管理的插件存储目录中的独立数据库文件。
- **本地目录白名单**：`POWERCONTEXT_KB_IMPORT_ROOTS` 按系统路径分隔符指定允许导入的本地目录；留空时禁用 Server 目录导入，仍允许浏览器上传。Server 与 Worker 必须共享本地文件系统。
- **规模上限与边界**：单文件上限 16 MiB，图片上限 2,500 万像素，每批上限 100 个明确路径，单文档默认上限 2,000 个 chunk（可通过 `max_chunks_per_doc` 配置为 100–20,000）。当前支持本地目录导入与浏览器上传，暂不支持远端对象存储、PDF／Office／EPUB 解析、文档恢复、永久清理及生成式问答。

## 空间、创建与重试

空间是插件内部的组织层 Scope，用于归类知识库，不构成核心父 Scope 或权限租户。每个知识库 Scope 隶属于一个空间；首次查询默认空间时会自动创建个人空间，切换默认空间时校验当前版本。可见空间不代表拥有其中全部知识库的权限。

记 `P=/v1/plugins/knowledge-base/api`。常用空间与知识库接口如下：

| 操作 | 接口 | 说明 |
| --- | --- | --- |
| 获取默认空间 | `GET P/me/default-space` | 返回当前主体的默认空间与版本 |
| 切换默认空间 | `PUT P/me/default-space` | 提交 `{space_scope_id, version}` |
| 列出／创建空间 | `GET/POST P/spaces` | 查看可见空间或新建空间 |
| 重命名空间 | `PATCH P/spaces/{space_id}` | 提交 `{title, version}` |
| 列出可读知识库 | `GET P/knowledge-bases?space_scope_id=...` | 仅返回当前主体可读的知识库 |
| 创建知识库 | `POST P/knowledge-bases` | 须指定空间与稳定 `idempotency_key` |

创建知识库时提交以下请求体，返回 `scope_id`、插件配置和配置 `version`：

```json
{"space_scope_id":"<space ID>","title":"Operations","idempotency_key":"operations-create-1"}
```

- **幂等重试**：创建身份由调用者、明确空间和 `idempotency_key` 共同组成。即使默认空间已变更，也请使用**相同正文和请求键**重试；核心 Scope 已创建而插件归属未提交时，重试会修复同一知识库。
- **校验规则**：缺少空间返回 `422`，同一身份变更参数返回冲突。未完成注册的 Scope 不可导入，也不参与空间检索。

## 导入与处理

### 解析与分块流程

Dashboard 支持选择／拖拽上传，以及明确指定 Server 目录文件。文档、检索测试和设置共用内容区，宿主导航保持不变。

Markdown 内图片保留引用；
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

上传前浏览器无法读取文件时会提示重选；已发送但未获明确回执的上传标记为“结果待确认”。在当前窗口重试会沿用原字节与幂等键，仅重试待确认项。

### 提交导入请求

浏览器上传直接将文件字节提交到上传路由：

```text
POST P/scopes/{scope_id}/uploads?relative_path=runbooks/restart.md&idempotency_key=upload-1
Content-Type: application/octet-stream
```

本地目录导入向 `POST P/scopes/{scope_id}/imports` 提交路径清单：

```json
{"root":"/allowed/runbooks","paths":["restart.md","checklist.png"],"idempotency_key":"batch-1"}
```

目录导入按路径逐项返回结果：遇到确定性文件错误、请求冲突或缺少文档写权限时，该项 `accepted` 为 `false`（冲突与权限错误附带 `status` 和 `error`），其余文件继续处理；基础设施故障则使整次请求失败。

- **安全与去重**：本地导入拒绝路径穿越和文件符号链接。OpenDAL 管理按内容寻址的不可变本地快照，Worker 读取时校验摘要。浏览器上传与目录导入拥有独立稳定的 collection 身份：同 collection／路径对应同一文档，字节变化产生新原文 Source，重命名视为新文档。
- **复用与冲突**：字节与配置均未变化时直接复用已发布文档；同一请求键提交不同字节或参数会冲突，使用同一请求键重放时沿用首次接受的配置。
- **后台调度**：接受导入时固定快照、原文 Source、处理配置、向量配置和预期 document revision。仅 `knowledge-base-process` Source 进入框架 cursor／Supervisor，`knowledge-base-file` 仅作不可变证据。确定性输入错误被记录而不阻塞后续文件；基础设施错误沿用框架窗口退避重试，可能阻塞该 Scope 直至修复。

### 图片导入升级

OCR 的 `parser_profile` 包含 Pillow 版本。变更版本前，暂停提交新的 PNG、JPEG 和 WebP 导入请求，等当前 Worker 处理完所有排队中和处理中的图片请求。

- **排队中的导入**。如果请求固定的解析配置与 Worker 当前使用的配置不同，请求会进入 `failed` 状态，报错 `Processing request uses a different parser profile`，不会自动重试。等 Server 和 Worker 使用相同配置后，使用新的 `idempotency_key` 调用 `POST P/scopes/{s}/imports/{request_id}/retry`。新请求会使用已保存的快照和当前解析配置。用新请求 ID 查询处理结果。
- **已发布的图片**。已有版本仍可用。如果当前文档版本记录的 `parser_profile` 与新配置不同，向同一文档再次导入相同字节会报错 `Parser profile changed; explicitly reprocess the document`。如需应用新配置，请先核对人工编辑，再使用新的 `idempotency_key` 和当前文档版本号 `expected_revision` 调用 `POST P/scopes/{s}/documents/{d}/reprocess`。只有在确定要覆盖人工编辑时才将 `manual_edits_policy` 设为 `replace`。

### 状态查询、重试与重解析

| 接口 | 用途 | 关键语义 |
| --- | --- | --- |
| `GET P/scopes/{s}/imports/{request_id}` | 查询导入状态 | 返回 `pending`/`processing`/`failed` 或经核心历史验证的 `completed`，并给出 `relative_path` 与 `published_revision` |
| `POST P/scopes/{s}/imports/{request_id}/retry` | 重试失败导入 | 须传入**新的** `idempotency_key`，基于原请求保存的快照创建新处理请求 |
| `GET P/scopes/{s}/documents` | 查看文档与近期请求 | 采用与状态接口一致的发布校验；已提交任务即使观察记录仍为 `processing` 也显示 `completed` |
| `POST P/scopes/{s}/documents/{d}/reprocess` | 按当前配置重新解析 | 可选 `manual_edits_policy: "replace"` 覆盖人工修改；可选 `expected_revision` 防并发偏离（冲突返回 `409`） |

重解析与人工修改保护规则：

- **保护人工修改**：默认阻止覆盖人工编辑，须在接口传入 `manual_edits_policy: "replace"`（或在 Dashboard 勾选确认）才会覆盖。
- **并发与幂等**：重解析同时固定原文快照与 document revision，并发上传、编辑或遗忘会阻止过期结果发布；同步 chunk 编辑在发布时也会校验治理版本。以相同重解析键及显式参数重试时，返回已接受请求的回执；中断后从原固定基准继续，同键改参返回冲突。
- **权限失效联动**：所选知识库发布变更或读取文档收到 HTTP `403` 时，Dashboard 清除已显示结果并保留筛选条件，重新检索即可刷新。

### 知识库分块设置与向量模型

- **查看与更新设置**：`GET P/scopes/{s}/settings`（要求 Scope `read`）返回归属、配置和版本号；`PATCH P/scopes/{s}/settings` 提交 `{version, chunking: {max_chars, overlap, table_row_mode, max_chunks_per_doc}}`（局部更新会保留未传入的分块字段，`table_row_mode` 支持 `packed` 或 `per_row`，`max_chunks_per_doc` 范围 100–20,000），已有文档在重解析后生效。
- **分块过小报错**：若引用链接无法容纳在 `max_chars` 内，解析会失败且已发布文档不受影响；调大 `max_chars` 后重试失败请求即可。
- **格式扩展**：如需支持新文件格式，可实现内部解析协议并在 `pc_knowledge_base/content.py` 注册扩展名，无需新增 Artifact 插件。

### 选择本地向量模型

启动 Server 和所有 Worker 前，将它们的 `POWERCONTEXT_KB_MODEL` 设为相同的值。插件在本地运行 FastEmbed，独立于 Server 的模型配置。使用不支持的模型名会导致插件初始化失败。若 API 返回 `plugin_unavailable`，请在 Server 日志中查看 `POWERCONTEXT_KB_MODEL` 的信息，并使用下表中的完整模型名。

| `POWERCONTEXT_KB_MODEL` | 固定的 Hugging Face 快照 | 维度 |
| --- | --- | --- |
| 不设置或设为 `BAAI/bge-small-zh-v1.5` | [Qdrant/bge-small-zh-v1.5](https://huggingface.co/Qdrant/bge-small-zh-v1.5/tree/46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59) | 512 |
| `BAAI/bge-small-en-v1.5` | [Qdrant/bge-small-en-v1.5-onnx-Q](https://huggingface.co/Qdrant/bge-small-en-v1.5-onnx-Q/tree/aa8f8b060edb00e03bfdd08813a2949946c8ba55) | 384 |

为英文手册建库时，请新建部署并隔离插件存储。在新实例上按[本地演示安装与启动](#本地演示安装与启动)操作前，先设置以下变量。

```bash
export POWERCONTEXT_KB_MODEL=BAAI/bge-small-en-v1.5
```

首次注册知识库时，整个插件数据库会固定使用同一个向量配置。新建空间或知识库仍会共享索引。使用 SQLite 时，索引保存在 PowerContext 数据目录下的 `plugins/knowledge-base.sqlite3`。只修改核心数据库或 `POWERCONTEXT_KB_DATA_DIR` 仍会使用原有索引。若要使用其他模型，请创建新部署，使用独立的 SQLite 数据目录（`POWERCONTEXT_HOME`）、独立的 SeekDB 实例或隔离的 OceanBase 租户。

升级已有索引时，请保留原模型和 FastEmbed 版本，默认模型的配置指纹保持不变。配置不匹配时，即使维度相同，插件也会拒绝注册新知识库、发布文档及执行包括全文检索在内的查询。在 SeekDB 和 OceanBase 上，向量列维度不匹配会导致插件初始化失败。请恢复原配置并重启所有进程。插件不会转换向量、调整原生向量列的维度，也不会自动改用其他模型。

首次向量化时，插件会将固定版本的文件下载到 `$POWERCONTEXT_KB_DATA_DIR/models`。两个模型的输入上限都是 512 个 token，包含特殊 token。插件只会缩短额外添加的路径、标题和章节前缀。正文或查询超出上限时，请减小分块大小或缩短查询。配置匹配时，全文检索无需加载模型。

## 读取、编辑与遗忘

通用 Artifact GET／历史版本接口返回精简 manifest（标题、结果身份、chunk 数量、原文引用与处理配置）。chunk 正文保存在独立不可变记录中，通过以下接口读取（指定版本不存在时直接报错，不自动读取当前版本）：

| 操作 | 接口路径 |
| --- | --- |
| 文档目录树 | `GET P/scopes/{s}/tree?prefix=...&collection_id=...&cursor=...&limit=100`（`limit` 1–200，游标翻页，附 `index_coverage`） |
| 文档大纲与链接计数 | `GET P/scopes/{s}/documents/{d}/outline`（可选 `?revision=N`，省略返回当前活跃版本） |
| 按章节读取 | `GET P/scopes/{s}/documents/{d}/revisions/{rev}/sections?section_key=...&offset=0&limit=50`（`limit` 1–100，受 64 KiB 单页字节上限保护） |
| 出链与入链 | `GET P/scopes/{s}/documents/{d}/revisions/{rev}/links?direction=both&cursor=...&limit=50`（`direction` 支持 `in`/`out`/`both`，`limit` 1–100） |
| chunk 目录 | `GET P/scopes/{s}/documents/{d}/revisions/{rev}/chunks?offset=0&limit=50`，仅元数据，上限 100 条 |
| 单个 chunk | `GET P/scopes/{s}/documents/{d}/revisions/{rev}/chunks/{chunk_id}` |
| 批量正文 | `POST P/scopes/{s}/documents/{d}/revisions/{rev}/chunks/batch-get`，正文 `{"chunk_ids":["..."]}`，上限 100 个 |

如果知识库有未建索引的切块、尚未升级的词法索引，或缺少文档索引的活跃空版本，目录的 `index_coverage` 返回 `partial`。例如，滚动升级中的旧 Worker 可能删除文档的最后一个切块。覆盖率包含保留的历史切块。重新处理活跃文档会生成或复用该文档的结果，旧结果的索引缺口仍计为 `partial`。读取目录时会以只读方式核对覆盖率。索引不完整时，精确标识符探测可能返回 `unverified`。纯向量检索跳过精确探测。

按集合或路径过滤检索、按需展开链接都依赖文档索引。旧文档缺少索引时，即使路径或集合匹配也可能查不到。使用这些功能前，请核对人工编辑并重新处理受影响的旧文档。

### 编辑与移除 chunk

编辑使用通用 `PUT /v1/scopes/{s}/artifacts/document/{d}` 并携带 `If-Match: "revision:3"`：

```json
{"content":{"operation":"edit_chunk","chunk_id":"<ID>","text":"Verify the latest backup before restarting."}}
```

| 操作类型 | 请求 `content` 格式 | 行为说明 |
| --- | --- | --- |
| 编辑单个 chunk | `{"operation":"edit_chunk","chunk_id":"<ID>","text":"..."}` | 同步新增 document revision，保留原逻辑 chunk ID |
| 移除单个 chunk | `{"operation":"remove_chunk","chunk_id":"<ID>"}` | 同步新增 revision；移除最后一块形成合法空版本 |
| 批量移除 chunk | `{"operation":"remove_chunks","chunk_ids":["<ID1>","<ID2>"]}` | 单次 1–100 个当前版本内不重复 ID；任一无效或冲突则整批拒绝 |

编辑与移除均由核心生成一条包含原始命令的 lineage-only Source；新结果与索引先持久化，再提交 manifest，发布失败不会暴露未引用结果。手动替换正文保留逻辑 chunk ID，重新切块则生成新 ID。

### Dashboard 批量操作与遗忘

- **文档批量操作**：文档总览支持多选后批量遗忘或重解析。全选仅覆盖当前筛选后已加载的可检索文档；切换空间、知识库、筛选条件或文档版本变化时自动退出选择。确认后逐篇调用单文档接口，单篇失败不回滚成功项；失败后请刷新状态再重选。
- **分块重新切块**：界面支持跨已加载分块页多选，历史版本不可修改。先在“设置”调整分块参数，再点击“文档 → 更多 → 重新解析”从原文快照重建分块与索引；存在人工修改时需勾选确认。
- **遗忘文档**：调用 `POST /v1/scopes/{s}/artifacts/document/{d}/forget` 提交 `{revision, state_version}`，将生命周期置为 `deprecated`（不新增版本或编辑 Source）。普通检索立即排除，已授权的历史版本仍可读，原文 Source 与快照继续保留。

## 检索与存储

### 跨库与单库检索

向 `POST P/retrieve` 提交跨库检索请求：

```json
{"space_scope_id":"<space ID>","scope_ids":["<operations Scope>","<development Scope>"],"query":"restart prerequisites","mode":"hybrid","limit":10}
```

- **默认范围**：省略 `space_scope_id` 时使用默认空间；省略 `scope_ids` 选择其中全部可读知识库，传空数组不选任何库。指定不可读或其他空间的库会使整次请求失败。单次上限 20 个库、返回 50 条命中。
- **单库检索**：`POST P/scopes/{s}/retrieve` 直接查询单个知识库，不受默认空间影响；若传 `scope_ids`，须仅包含路径中的知识库，否则返回 `422`。
- **文档内补召回** 默认从前三个命中中选择至多两篇文档，在同一版本内用原问再次检索。每篇文档的首个命中可在 `document_matches` 中附带至多两段其他章节的正文，每段包含标题路径和定位信息。`expand_document: false` 可关闭补召回。主结果保持原排序和数量。
- **链接展开** 默认为 `expand_links: 0`。设为 `1` 时每篇文档合计最多展开 10 条出链和入链，并附上可用的目标摘要。设为 `"auto"` 时，从前两篇文档和文件名或首级标题含原问独立复合标识符（如 `v2_core`）的命中文档中选取，后者优先展开，不改变主结果排序。若链接所在章节的末级标题与原问有至少两个字母或汉字组成的共同分词，例如两者都包含“负责人”，则最多选两篇有匹配标题的文档，在各自首条命中附上最多 10 条匹配出链。出链未截断且不同目标路径不超过两个时，每个已解析的目标在该来源文档中最多附一次摘要。`related_links[].evidence_text` 展示来源标题和锚文本。若锚文本已单独写明目标文件名主干且链接不带片段，则省略重复路径。精确路径以结构化字段为准。引用能说明来源文档写了什么，目标是否已解析请看出链的 `target_revision`。
- **与通用搜索和 Prepared Context 的差异**：通用 document 搜索与 Prepared Context 同样按当前版本过滤。插件检索逐块返回命中；通用 Artifact 搜索适配层召回上限 50 个排序 chunk 并按 document revision 汇总（文档得分取命中 chunk 的最高分，按文档计 `limit`）。Prepared Context 保留汇总片段的 chunk ID、标题路径、原始 Source 引用、位置和人工修改标记，避免同文档的其他命中被 Artifact 级去重丢弃，输出受字节预算约束。

### 索引引擎与数据表

- **检索引擎**：SQLite 使用 FTS5 与 sqlite-vec 余弦距离；SeekDB／OceanBase 使用原生 FULLTEXT 与 VECTOR 存储。检索先融合全文与向量排序，再校验当前 active document／result／模型配置并补充候选，不直接跨库比较原始 BM25 分数。
- **候选规模建议**：每路候选上限 5,000 条；若历史结果规模较大，建议按主题拆分多个知识库以兼顾召回率与查询速度。
- **领域表与备份**：插件领域表为 `pc_knowledge_base_spaces`、`pc_knowledge_base_space_defaults`、`pc_knowledge_base_resources`、`pc_knowledge_base_chunks`、`pc_knowledge_base_doc_index` 和 `pc_knowledge_base_links`（全文／向量索引为派生结构）。核心仍负责 Artifact 版本、生命周期、编辑证据、Source、cursor、租约与重试。备份实例时请同时备份核心数据库、插件数据库和快照目录。

<details>
<summary>展开查看原生全文索引升级、身份字段扩展与部署边界</summary>

- **中文分词与 `kb_tokens_v2` 升级**：原生全文索引使用 `space` 分词器并设 `min_token_size=1` 以保留中文短词。启动时先从已有 tokens 构建 `kb_tokens_v2`，再移除旧的 `kb_tokens`（中断后可重试），全程保留 chunk 身份、正文、向量与 document 版本。升级时请预留索引构建时间，初始化完成后进程才开始服务请求。
- **规范身份字段扩展**：插件身份字段保存带 `user:` 或 `service:` 前缀的完整调用方标识（最长 255 字符身份 ID）。初始化自动将 SeekDB／OceanBase 已有身份列扩展至 263 字符，不改变存量归属（中断可续，SQLite 无需扩展）。
- **默认空间失权处理**：默认空间失去访问权限后，`GET P/me/default-space` 仍返回已保存的 ID／version 及 `available=false`，`GET P/spaces` 仍列出其他可见空间；需显式选择新空间并更新默认值，隐式列表与检索不会自动换库。
- **目录安全与租户隔离**：本地目录导入通过目录描述符逐级打开路径，防止校验后目录或文件被替换为符号链接。SQL 插件库按插件名命名而不按核心库名隔离，同一 SQL 租户内的独立部署须隔离插件库与账号。

</details>

## 故障排查

| 现象 | 首先检查 |
| --- | --- |
| Dashboard 中没有该插件 | 确认 knowledge-base extra 安装在 Server/Worker 实际使用的 Python 环境，`POWERCONTEXT_SERVER_PLUGINS_DIR` 指向包含 `knowledge-base/plugin.py` 的父目录，且 Server 版本包含上述框架契约。调用 `GET /v1/plugins` 查看 `last_check_failure`；新目录通常两个 60 秒扫描周期内加载，修改环境变量后需重启。 |
| 用户无法创建知识库 | 创建知识库和修改处理配置需要 `server.admin`。单身份 Dashboard 的静态 token 即管理员；多用户部署需通过其访问控制提供方授予 `server.admin`，或以具备权限的主体创建。 |
| Server 目录导入被拒绝 | 路径必须位于 `POWERCONTEXT_KB_IMPORT_ROOTS` 的某个根目录下（该变量为空或未设置时禁用目录导入），Server 与 Worker 必须看到同一本地文件系统，文件不能经符号链接或 `..` 访问，且请求不超过 100 个文件和 16 MiB 限制；目录导入禁用时改用浏览器上传。 |
| 上传文件后没有检索结果 | 先检查所选知识库和文档处理状态。所选 Scope 必须包含该文件，处理须达到 `completed` 并发布 revision；已遗忘或处理失败的文档不参与检索。用全文检索查询 `backup timestamp`；若全文查询为空，查看处理错误并重试导入。 |

## 验证

运行默认测试集（仅在临时插件副本中使用确定性向量，正式插件不含模拟向量降级）：

```bash
uv run --locked --extra knowledge-base pytest tests/knowledge_base tests/e2e/test_knowledge_base.py
```

如需验证真实模型或外部数据库，可按需设置以下环境变量：

| 环境变量 | 用途 |
| --- | --- |
| `POWERCONTEXT_TEST_KB_MODELS` | 指向中文模型的本地数据目录，启用真实中文模型验收 |
| `POWERCONTEXT_TEST_KB_EN_MODELS` | 指向独立的英文模型本地数据目录，启用真实英文模型验收 |
| `POWERCONTEXT_TEST_KB_SQL` | 指定隔离的 OceanBase／SeekDB 配置，验证原生索引 |
| `POWERCONTEXT_TEST_KB_SERVER_DATABASE` | 指定隔离的核心数据库配置，验证完整 Server／Worker 流程 |

以下测试为每个模型分别启动 Server 和 Worker，使用全新的 SQLite 存储为两份文档建立索引，重启后核对全文检索、向量检索和混合检索返回的原文引用。若未提前准备好两个模型的缓存，首次运行需要联网。

```bash
POWERCONTEXT_TEST_KB_MODELS="$(mktemp -d)" POWERCONTEXT_TEST_KB_EN_MODELS="$(mktemp -d)" \
  uv run --locked --extra knowledge-base pytest -q tests/e2e/test_knowledge_base_models.py
```

若还要在全新的嵌入式 SeekDB 实例上运行英文用例，请设置 `POWERCONTEXT_TEST_MIGRATION_SEEKDB=1`，并在上述 `uv run` 选项中加入 `--extra seekdb`。该用例会验证原生向量列拒绝不兼容的模型，以及恢复原配置后仍能查到相同的原文引用。
