---
title: 理解当前 Git 仓库
description: 为多语言 Git 工作区建立本地代码索引，定位定义、分析关系，并在修改后同步和核对证据。
---

# 理解当前 Git 仓库

本指南面向希望让 Agent 检索代码库结构与调用关系的开发者，说明如何为多语言 Git 工作区建立本地代码索引、查询定义与影响范围，以及在代码修改后同步索引并核对证据。

Memory 保存历史决策与约束，代码查询提供当前工作区的定义、关系和源码证据。两者结合后，Agent 能同时回答“此前为什么这样设计”与“当前代码实际如何实现”。

### 架构与运行边界

- **本地可重建缓存**：代码索引属于可重建的本机缓存，不会把每个函数写入为 Memory、Source 或 Artifact。嵌入式 seekdb 部署将代码图存入本地数据库专用表，其他部署使用独立 SQLite 缓存。
- **零外部依赖解析**：本能力默认关闭。启用后通过 Tree-sitter 提取 UTF-8 Python、TypeScript/JavaScript（含 TSX/JSX）和 Go 语法并保守解析仓库内引用，无需生成模型、Embedding、Node.js 或外部 CodeGraph 服务。
- **静态分析边界**：动态分派、反射、框架隐含调用及不支持的语法可能缺失；标记为 `candidate` 的关系属于静态推断线索，实际调用链路以运行时为准。
- **平台支持**：SQLite 本机索引支持 Linux 和 macOS（依赖 POSIX 文件锁与 SQLite FTS5），嵌入式 seekdb 使用 seekdb 全文检索；Windows 客户端可通过 HTTP 调用该服务，本机索引暂未支持。

<details>
<summary>展开查看解析 Worker 内存保护机制</summary>

- **默认预算**：解析 Worker 默认内存预算为 1 GiB（`limits.worker_memory_bytes`）。
- **Linux 与 macOS 差异**：Linux 通过 `RLIMIT_AS` 限制地址空间；macOS 由父进程约每 100 毫秒采样 Worker 的实际驻留内存（RSS），超限时终止进程（两次采样间可能短暂超限）。
- **失败保护**：内存监测失败时中止构建，防止无保护解析。解析中途超限的文件仍保留文本检索，结构覆盖标为失败；解析开始前失败则保留此前发布的索引。

</details>

## 多语言范围

同一个 Scope 可直接绑定包含 Python、TypeScript/JavaScript 和 Go 的混合仓库，无需分语言建索引。语言由文件扩展名识别：`.jsx` 使用 JavaScript grammar，`.tsx` 使用独立的 TSX grammar。

| 语言 | 文件 | 结构和静态关系 |
| --- | --- | --- |
| Python | `.py`、`.pyi` | 类、函数、方法、词法作用域、显式导入及别名、相对导入和静态重导出 |
| JavaScript / TypeScript | `.js`、`.jsx`、`.mjs`、`.cjs`、`.ts`、`.tsx`、`.mts`、`.cts` | 函数、箭头函数、类和方法；TS 接口、类型及枚举；相对 ESM 导入、具名/默认导出、别名和具名重导出 |
| Go | `.go`，模块身份取自 `go.mod` | 函数、方法、结构体、接口及类型；同包跨文件调用、当前模块内的显式包导入及别名 |

所有语言共用源码摘要、索引代次、查询预算和 `prepare_context`：

- **覆盖率与兜底**：查询证据附带 `language` 字段，`coverage.languages` 按语言统计 `ok`、`partial`、`failed` 数量；语法解析失败的文件记入 `failed`，仍保留基础文本检索。
- **测试候选发现**：JS/TS 的 `.test`、`.spec`、`__tests__` 与 Go 的 `_test.go` 参与测试候选发现，名称匹配始终标为 `candidate`。
- **语言解析边界**：JS/TS 不解析 CommonJS 模块关系、包导出映射、tsconfig 路径别名、通配重导出、继承分派或类型推断；Go 不运行工具链，不解析 workspace/replace 依赖、接口分派或方法接收者类型（条件编译文件可检索，关系降为候选）。
- **跨语言与未解析处理**：动态接收者、参数遮蔽及无法唯一绑定的名称均保留为候选或未解析诊断；跨语言调用（HTTP、RPC、FFI）不作静态推断，其他文本文件保留文件导航与源码读取。

## 配置并构建

### 安装依赖与绑定仓库

源码安装执行 `uv sync --extra code`；部署包安装 `powercontext[server,cli,code]`。由服务运维者为已配置访问控制的 Scope 绑定本地 Git 根目录，HTTP 客户端不能提交任意服务器目录。

- **Worktree 隔离**：同一仓库的不同 worktree 需绑定不同 Scope。未配置独立 workspace binding 的 linked Git worktree 会沿用主 checkout 的 Scope，其代码证据来自主 checkout 根目录；如需独立索引，请为 worktree 单独建立 workspace binding。
- **读取与排除规则**：缓存目录必须位于仓库之外。默认仅读取 Git 跟踪文件，并按文件名排除常见凭据文件、符号链接、二进制与构建产物。需分析未跟踪文件时，在绑定中设置 `"include_untracked": true`（`.gitignore` 仍生效）；`exclude` 支持仓库相对路径 glob，`source_roots` 仅影响 Python 导入解析。

在 Server 环境文件中添加仓库配置（将示例 Scope 与路径替换为实际值）：

```dotenv
POWERCONTEXT_SERVER_CODE='{"enabled":true,"cache_dir":"/srv/powercontext/code-cache","repositories":{"scp_demo":{"root":"/srv/git/project","source_roots":["src","."]}}}'
```

### 使用嵌入式 seekdb（可选）

安装 `powercontext[server,cli,code,seekdb]`（源码安装执行 `uv sync --extra code --extra seekdb`，固定使用 `pylibseekdb==1.4.0.post2`），并在同一环境文件中指定数据库：

```dotenv
POWERCONTEXT_SERVER_DATABASE='{"kind":"seekdb","path":"/srv/powercontext/seekdb"}'
```

<details>
<summary>展开查看 seekdb 存储表、共享访问与原子发布细节</summary>

- **表结构与本地缓存**：seekdb 使用 `pc_code_generations`、`pc_code_nodes`、`pc_code_edges` 三张专用表并建立原生全文索引；源码快照、解析 facts、诊断及当前版本指针仍存于 `cache_dir`。数据库与缓存必须在同一主机，仅共享数据库无法跨实例复用索引。
- **版本与并发切换**：`seekdb` extra 固定使用 `pylibseekdb==1.4.0.post2`。CLI 与 Server 可在本机共享同一嵌入式数据库与缓存路径，服务运行期间也可执行构建命令（操作先释放数据库连接，再关闭嵌入式句柄）。切换后端或数据库路径会启用独立缓存绑定，需重建索引（不迁移旧 SQLite 文件）。
- **原子发布与容量统计**：新代次图数据提交成功后才原子切换版本指针；构建中断保留旧代次，活跃读者退出后由 `sync` 或 `clear` 回收旧版本。持久化图与源码均校验摘要；缓存字节上限统计本地文件与图记录序列化大小，不含引擎日志与预留磁盘空间。

</details>

### 构建并检查索引

```bash
powercontext code index --scope scp_demo --env-file /srv/powercontext/server.env
powercontext code status --scope scp_demo --env-file /srv/powercontext/server.env
```

`index` 执行全量重建，`sync` 复用未变化文件的解析事实并重算全图引用。构建完成后原子切换代次，查询期间可并发构建；解析失败或省略的文件会通过 `coverage` 与诊断显式报告。

## 查询与引用

将查询请求保存为 `code-query.json` 并通过 CLI 执行：

```json
{"operation":{"kind":"explore","query":"prepare_context"},"max_bytes":16000}
```

```bash
powercontext code query --scope scp_demo --request-file code-query.json --env-file /srv/powercontext/server.env
```

相同请求也可通过以下入口调用（索引构建与同步仅提供本机管理命令）：

- **HTTP**：`POST /v1/scopes/{scope_id}/code/query`
- **Python Client / Runtime**：`query_code` 或 `code.for_scope(scope_id).query(...)`
- **MCP**：`query_code`（`operation` 参数须为 JSON 对象）

| 操作 | 用途 |
| --- | --- |
| `status` | 检查启用、构建状态及新鲜度 |
| `map` | 按目录浏览文件 |
| `symbols` / `explore` | 定位符号；或为问题组合少量定义和直接关系 |
| `callers` / `callees` | 从已定位符号查询调用者或被调用者 |
| `impact` / `affected_tests` | 查看可能受影响的代码与候选测试，保留关系证据 |
| `read` | 按路径、文件摘要和行范围读取当前源码 |
| `changes` / `impact_changes` | 比较相邻索引代次，结合删除前与修改后的图分析影响 |

- **指纹与源码定位**：关系查询与源码读取需携带前一次定位返回的 `expected_fingerprint`；`read` 还需提供 `path`、`file_sha256`、`start_line`、`end_line`（行号从 1 开始，含终点）。引用证据时请保留指纹、路径、文件摘要、行范围与片段摘要。完整请求结构见 [HTTP API](../develop/http-api.md)。
- **响应预算与部分结果**：成功查询的 JSON 响应受 `max_bytes` 限制（默认 `16000`，允许 `512–32768`），达到遍历或字节上限时标记 `partial`。静态影响分析仅提供候选线索，合并前仍应运行完整测试套件。

## 仓库更新以后

```mermaid
flowchart LR
  A[修改或切换工作区] --> B[旧索引查询返回 code_changed]
  B --> C[本机执行 code sync]
  C --> D[原子发布新 generation]
  D --> E[重新定位并使用新 fingerprint]
```

工作区变动后执行同步命令：

```bash
powercontext code sync --scope scp_demo --env-file /srv/powercontext/server.env
```

- **内容摘要校验**：查询前后均校验实际文件内容摘要，不依赖 HEAD、mtime 或文件大小。内容变更时返回 `409 code_changed`，防止旧关系错配新源码；查询不会隐式触发构建。
- **增量同步与基线**：`sync` 自动处理新增、删除、重命名与调用者重绑定。分析删除影响前需先保存旧 `fingerprint`，同步后将前后指纹一并传给 `impact_changes`。系统仅保留相邻可比较代次；缺少旧代次、切换分支或基线不兼容时返回 `baseline_unavailable`。缓存损坏时会显式报错，可通过 `sync` 修复或 `index` 全量重建。

## 缓存维护与诊断

运维者可清除指定 Scope 的本地缓存（移除部署绑定前请先执行清理）：

```bash
powercontext code clear --scope scp_demo --env-file /srv/powercontext/server.env
```

该命令先取消当前代次发布，再回收无活跃读者的代次，不影响其他 Scope。`retained_reader_generations` 表示仍有查询占用的代次数，待读者退出后由下次 `clear` 或构建回收；清理后须重新执行 `index` 或 `sync` 才能查询。

<details>
<summary>展开查看 Tracing 与 DEBUG 诊断字段</summary>

- **Server Tracing**：记录 `code.query`、`code.verify`、`code.search`、`code.traverse` 与渲染阶段；本机构建的 DEBUG 诊断还包含捕获、提取、解析、存储、发布、缓存字节与覆盖率。
- **隐私与统计约束**：属性仅包含耗时、计数、状态和稳定原因，不记录查询文本、源码或绝对路径。RSS 为进程生命周期高水位，父进程与已回收子进程分开报告，不可相加当作单次请求峰值。
- **路径边界提示**：路径受限的图查询通过 `coverage.path_boundary_edges` 报告范围外邻接边数量，不泄露范围外目标或源码。

</details>

## 可选的自动上下文

`prepare_context` 默认不查询代码；传入 `"include_code": true` 时会执行一次 `explore` 并合并候选。多语言候选统一排序裁剪，`PreparedContext` 保持四字段响应，代码引用仅作临时证据。

- **省略 `assembly`**：沿用既有 Memory、Experience、Topic Memory 选择并合并代码。
- **显式 `assembly: {}`**：保持 Memory 6 条、Experience 2 条的默认选择。
- **`assembly: {"sections": []}` 加 `include_code: true`**：仅返回代码上下文。
- **配额与降级**：代码上限 4 条；同时启用历史类别时，代码至多占总条数与字节预算的一半，未使用额度归还历史内容。关闭代码或索引不可用时，历史上下文使用完整预算；两者均为空返回 `empty`。源码按不可信数据渲染，出处与边界计入字节预算。

### 在 Codex 和 Claude Code Hook 中启用

```dotenv
POWERCONTEXT_CODEX_INCLUDE_CODE=true
POWERCONTEXT_CODEX_REQUEST_TIMEOUT_SECONDS=6
POWERCONTEXT_CODEX_HTTP_BUDGET_SECONDS=8
POWERCONTEXT_CLAUDE_INCLUDE_CODE=true
POWERCONTEXT_CLAUDE_REQUEST_TIMEOUT_SECONDS=6
POWERCONTEXT_CLAUDE_HTTP_BUDGET_SECONDS=8
```

> [!TIP]
> Hook 默认请求超时为 3 秒、HTTP 总预算为 6 秒，较大仓库的代码查询可能触发超时。上述配置为默认上限 5 秒的代码查询留出余量，同时匹配 10 秒的插件 Hook 截止时间。总预算包含 Scope 解析等其他 HTTP 调用，请结合实际部署时延验证。

宿主的 Server 地址、Scope 绑定与认证仍沿用各自安装配置。运行 setup 后，Codex Hook 与原生 MCP 共用 `$CODEX_HOME/config.toml` 中 `[mcp_servers.powercontext]` 下的 URL。建议仅在需要的宿主开启对应变量，并结合实际修复任务检查注入效果。
