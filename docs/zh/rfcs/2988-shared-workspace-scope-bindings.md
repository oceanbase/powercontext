---
title: "RFC 2988：跨宿主共享工作区 Scope 绑定"
description: "定义统一的本地工作区身份规则与共享绑定命名空间，使同一本地检出目录只需绑定一次即可在所有 PowerContext 宿主集成间生效，同时兼容既有按宿主隔离的旧绑定。"
---

- Proposal Name: `shared_workspace_scope_bindings`
- Start Date: 2026-12-02
- RFC PR: [oceanbase/powercontext#2988](https://github.com/oceanbase/powercontext/pull/2988)
- Tracking Issue: [oceanbase/powercontext#2879](https://github.com/oceanbase/powercontext/issues/2879)

# Summary

在不改动 Server、HTTP API 和数据库表结构的前提下，使各宿主插件与 CLI 工具在同一本地检出目录上共享持久工作区 Scope 绑定。所有支持目录绑定的宿主统一计算同一规范化检出身份（取 Git 顶层目录或非 Git 工作树下的当前目录，解析真实物理路径并跨平台规范化后计算 SHA-256），并将工作区绑定写入保留集成名 `shared`。解析时在当前检出目录及链接 Git 工作树（linked worktree）的主检出目录两个层级上，均优先尝试共享工作区键，再回退宿主既有的私有工作区键。

# Motivation

当前各宿主集成在读写工作区绑定时均将自身的 `integration` 名称写入 `ScopeBindingKey`，且不同宿主采用了三套互不兼容的路径哈希计算方式：

| 宿主分组 | 参与哈希的目录 | 符号链接处理 |
| --- | --- | --- |
| Claude Code、Codex、WorkBuddy、ZCode | Git 顶层目录，非 Git 下为当前目录 | 解析为真实路径 |
| Kimi Code、Hermes、Bub | 当前工作目录 | 解析为真实路径 |
| DSH、OpenCode、Pi | 当前工作目录 | 保留原路径（`path.resolve`） |

当用户为某个代码仓创建独立 Scope 并在一个宿主中完成绑定后，换用另一个宿主打开同一检出目录会无法命中该绑定，进而静默回退到 Server 的默认 Scope。这不仅导致跨宿主切换时丢失已积累的项目记忆、将新采集的对话错误写入默认 Scope，还迫使用户为 `M` 个仓库和 `N` 个宿主重复执行 `M * N` 次手工绑定。

# Guide-level explanation

将本地仓库检出目录绑定到指定 Scope 后，本机所有 PowerContext 宿主集成立即共享该绑定：

```bash
powercontext scope binding set scp_repo --cwd /path/to/repo
```

通过任意宿主自带的工作区绑定脚本执行绑定同样会写入该共享绑定。随后无论在 Claude Code、Codex、OpenCode、Pi、DSH、Kimi Code、ZCode、WorkBuddy、Hermes 还是 Bub 中打开 `/path/to/repo`、子目录 `/path/to/repo/packages/api`、指向该目录的符号链接或该仓库的链接 Git 工作树，均会统一解析到 `scp_repo`。

存量环境无需执行数据迁移：

- 在某个检出目录写入共享绑定之前，各宿主继续命中各自原有的宿主工作区绑定。
- 在该检出目录重新绑定一次即会写入 `("shared", "workspace", <id>)`，所有已升级宿主均会优先命中该共享绑定并覆盖旧的宿主级绑定。
- 在宿主中清除工作区绑定会同时删除该检出目录的共享绑定与当前宿主的旧工作区绑定，避免清除后旧绑定重新生效；运行 `powercontext scope binding clear --cwd /path/to/repo` 默认一并清除共享键及该目录可推导出的全部存量宿主旧工作区键。
- 在会话启动时自动钉住已解析 Scope 的宿主（Codex 与 OpenCode）在会话中途修改工作区绑定时，已开启的活跃会话保持原 Scope，新启动会话采用新的工作区绑定。
- 若某个宿主确实需要使用独立 Scope，可通过显式 Scope 配置（例如 `POWERCONTEXT_CODEX_SCOPE_ID`）或会话级绑定覆盖。
- 各宿主 Scope 诊断工具以 `allow_default=false` 逐键探测候选绑定键，并同时报告命中的键来源（`shared`、宿主自有工作区键或 `session`）以及实际采用的规范化根路径与来源（`git_root`、`directory` 或 `home_guard`）。

遵循 [RFC 1345](1345_scope_organization_and_agent_integration.md) 约束，工作区键仅用于查找既有绑定，绝不直接派生或自动创建 `scope_id`。PowerContext MCP 服务端点永远不自行计算工作区键，由宿主层利用每次事件自带的工作目录解析并注入 `scope_id`。

# Reference-level explanation

## 1. 规范化工作区身份

给定宿主为当前会话上报的目录 `dir`（存在前导 `~` 时先展开）：

```text
top  = 在 dir 中执行 `git rev-parse --show-toplevel` 的输出（Python 与 Node.js 均按 UTF-8 解码）
root = top；但若 Git 无输出，或当 top != dir 且 top 的规范路径等于用户家目录、家目录的祖先或文件系统根目录时，
       root 回退为 dir 自身
path = 已存在目录 root 的操作系统规范路径：
       - Node.js：`fs.realpathSync.native(root)`（并通过 `statSync` 确认为目录）
       - Python： `os.path.realpath(root)`（在 macOS 上进一步通过 `fcntl.F_GETPATH` 获取内核规范大小写与 NFD/NFC 形式，与 `realpathSync.native` 保持逐字节一致）
       - Windows：剥离前导 `\\?\` 并将 `\\?\UNC\` 转为 `\\`，盘符 `[A-Za-z]:` 统一为大写
id   = 严格 UTF-8(path) 字节序列的小写十六进制 SHA-256
```

若 `root` 在磁盘上不是已存在的目录，或其规范路径无法按严格 UTF-8 编码，则宿主在该位置不发送 `shared` 工作区键，其余候选键照常发送。

- 同一检出目录内的所有子目录共享同一个 `root`。在 Git 工作树之外，每个目录各自构成独立工作区。Git submodule 上报其自身工作树顶层，作为独立工作区处理。
- 家目录、家目录祖先及文件系统根目录守卫可防止用户在家目录执行 `git init`（如管理 dotfiles）或根目录存在残留 `.git` 时，将家目录下所有无关非仓库目录折叠为同一工作区。
- 存量宿主的旧 `<host>:workspace` 派生逻辑按本 RFC 之前的实现逐字节冻结（`HostProfile.legacy_workspace_binding` 默认设为 `False`，仅在既有宿主中显式开启）。唯一有意例外位于非 UTF-8 代码页（如 `cp936`）的 Windows 环境：Python 的 Git 辅助函数现显式按 UTF-8 解码 `git rev-parse` 输出而不再使用系统 ANSI 代码页，避免非 ASCII Git 路径乱码或抛出 `UnicodeDecodeError`；此前在这类路径上由乱码字符串生成的旧绑定重新绑定一次即可。
- 共享生命周期辅助模块（`src/powercontext_integration_lifecycle/git_worktree.py` 与 `integrations/lifecycle/git-worktree.ts`）复用 [PR #2875](https://github.com/oceanbase/powercontext/pull/2875) 的单次 Git 调用同时派生共享检出根路径与宿主旧兼容路径，不额外启动 Git 子进程，并兼容 Python 3.9+ 标准库。

## 2. 保留命名空间 `shared`

共享工作区绑定使用以下键结构：

```json
{"integration": "shared", "kind": "workspace", "external_id": "<id>"}
```

Server 端 `ScopeBindingKey.integration` 本身为非空自由字符串（`1..128` 字符）。宿主注册表与能力清单校验将 `shared` 列为保留名，禁止任何宿主集成使用该名称。

## 3. 解析顺序与会话交互

`POST /v1/scope-bindings/resolve` 依次评估 `explicit_scope_id`、有序 `binding_keys` 与 Server 默认 Scope：

1. 显式 Scope 配置（`explicit_scope_id`）。
2. 会话绑定：当宿主提供会话 ID 时发送 `(host, "session", session_id)`。
3. 当前检出目录共享绑定：`("shared", "workspace", shared_id_own)`。
4. 当前检出目录宿主绑定：`(host, "workspace", legacy_id_own)`（无历史兼容包袱的新增宿主省略此项）。
5. 链接工作树所属主检出目录共享绑定：`("shared", "workspace", shared_id_main)`。
6. 链接工作树所属主检出目录宿主绑定：`(host, "workspace", legacy_id_main)`。
7. Server 默认 Scope（`allow_default=true`）。

更近的位置优先于主检出目录回退（保持 #2875 语义），同一位置下 `shared` 优先于宿主旧私有键，从而保证重新绑定一次即可统一所有宿主。由于 Server 解析逻辑保持不变，若命中的绑定所指向的目标 Scope 已被删除，解析仍按契约停止并返回 `409 scope_binding_target_missing`。

Codex 与 OpenCode 在未配置显式 Scope 时会将新会话首次解析出的 Scope 写入 `(host, "session", session_id)`。由于会话绑定排在工作区绑定之前，在会话中途修改工作区绑定不会改变已钉住的旧会话，新开启的会话将自动命中新的工作区绑定。

## 4. 绑定、清除、CLI、离线维护与诊断

- **绑定（Bind）**：各宿主工作区脚本对已存在目录写入 `("shared", "workspace", shared_id_own)`。`powercontext scope binding set <scope_id> --cwd <dir>` 校验 `<dir>` 存在、拒绝非 `shared` 的 `--integration` 参数，写入共享绑定并在人类可读输出中打印采用的根路径。
- **清除（Clear）**：各宿主工作区脚本同时清除 `("shared", "workspace", shared_id_own)` 与 `(host, "workspace", legacy_id_own)`，任一存在即返回 `cleared=true`。`powercontext scope binding clear --cwd <dir>` 在未指定 `--integration` 时默认清除 `shared` 及全部 10 个存量宿主在该目录可推导出的旧工作区键（`--integration shared` 仅清 `shared`，`--integration <host>` 清 `shared` 与 `<host>`）。
- **已删除目录的离线维护**：当 `<dir>` 已从磁盘删除（例如已执行 `git worktree remove`）时，`powercontext scope binding clear --cwd <dir>` 与 `powercontext import-sessions` 通过最深已存在祖先目录尽力推导规范路径，使残留绑定仍可被清除、已删工作树的历史 Codex 会话仍可导入。
- **CLI 解析**：`powercontext scope resolve` 支持 `--integration shared` 及全部支持工作区绑定的宿主名（`claude-code`、`codex`、`dsh`、`hermes`、`kimi-code`、`opencode`、`pi`、`workbuddy`、`zcode`、`bub`），输出与对应宿主完全一致的键序列。
- **诊断（Diagnostics）**：宿主 doctor 与 Scope 诊断脚本（仅限诊断命令，不在每轮对话 Hook 中执行）通过 `allow_default=false` 逐键探测 `binding_keys`，报告 `matched_key`、`resolved_root` 与 `root_source`。

# Drawbacks

- 单次 `POST /v1/scope-bindings/resolve` 请求最多携带 5 个 `binding_keys`（1 个会话键加链接工作树下最多 4 个工作区键），较此前最多 3 个键在全部未命中时至多增加 2 次主键查询。
- 其他宿主的旧私有绑定在未被该宿主清除前仍保留在存储中，但在存在共享绑定时会被自然遮蔽。

# Rationale and alternatives

- **使用 Git 远端 URL 作为工作区身份**：不采用。非 Git 目录或无远端仓库没有 URL，同一仓库可能存在多个远端或不同 URL 写法，且同一机器上刻意绑定到不同 Scope 的两个本地克隆目录会发生冲突。
- **绑定时向本机所有已安装宿主逐一扇出写入**：不采用。不同宿主的子目录与符号链接派生结果依然不一致，且后续新安装的宿主仍会漏掉此前建立的绑定。
- **由 Server 在查询工作区键时忽略 `integration` 字段**：不采用。这会改变存量数据的键契约，在不同宿主曾绑定不同 Scope 时产生歧义，且无法解决各宿主路径哈希不一致的问题。

# Prior art

- [RFC 1345](1345_scope_organization_and_agent_integration.md) 定义了 Server 拥有的不透明 `scope_id` 以及仅用于查找绑定的外部 `ScopeBindingKey`。
- [PR #2875](https://github.com/oceanbase/powercontext/pull/2875) 在不改动 Server 的前提下，通过 Python 与 TypeScript 共享生命周期辅助模块实现了链接 Git 工作树向主检出目录的有序 `binding_keys` 回退。

# Unresolved questions and boundaries

- **多机或容器相同挂载路径边界**：工作区身份仅哈希本地检出目录规范路径，不引入机器 ID。当多台机器或多个 devcontainer 在完全相同的路径（例如 `/workspaces/app`）挂载仓库并连接同一个 PowerContext Server 时，它们会共享该路径对应的工作区绑定；不同路径仍保持独立。
- **Git 未安装、超时或 `safe.directory` 拒绝**：当 Git 在超时预算内无法返回顶层目录时，`root` 安全回退为 `dir`（诊断中 `root_source = "directory"`），不会阻断会话请求。
- **按 `cwd` 派生宿主的子目录遗留绑定**：`powercontext scope binding clear --cwd <dir>` 会清除 `<dir>` 及其 Git 顶层对应的旧键；若升级前曾在 `dsh`、`opencode`、`pi`、`kimi-code`、`hermes` 或 `bub` 的某个深层子目录单独创建过旧绑定且当前不存在遮蔽它的共享绑定，则需对该子目录传入 `--cwd` 予以清除。
- **存活检出内已删除子目录的离线推导**：当 `<dir>` 本身已不存在时，离线 `clear --cwd <dir>` 与 `import-sessions` 按最深已存在祖先拼接原相对尾部推导，不会继续向上探测外层 Git 顶层（否则当已删除的嵌套工作树位于 `<repo>/.worktrees/wt` 时会误删主检出目录的共享绑定）。如需清除存活检出目录的共享绑定，请对检出根目录或其中任一存活子目录执行 `clear --cwd`。
- **Windows 长路径策略（`LongPathsEnabled=0`）**：在未开启长路径支持（Windows 默认 `LongPathsEnabled=0`）的系统上，当工作区根路径本身达到或超过 `MAX_PATH`（约 260 字符）且未携带 `\\?\` 前缀时，Python 标准库目录检查会失败并省略 `shared` 键，而 Node.js（`libuv`）仍能解析；根路径短于 `MAX_PATH` 的常规检出不受影响。
- **跨平台验证覆盖范围**：在 Windows 上，Python `ntpath.realpath` 与 Node `fs.realpathSync.native` 底层均调用 `GetFinalPathNameByHandleW`，跨运行时路径、目录联接（junction）与家目录守卫一致性在 CI 的 Linux 与 `windows-latest` 任务中持续验证；macOS `fcntl.F_GETPATH` 的 APFS 大小写与 NFD/NFC 一致性已在 macOS 本机验证（CI 未单独配置 macOS Python 测试任务）。

# Future possibilities

若未来运维场景需要在不设置进程级环境变量 `POWERCONTEXT_<HOST>_SCOPE_ID` 的前提下，仅针对单个检出目录为特定宿主指定独立覆盖绑定，可在 `("shared", "workspace", ...)` 之前引入新的键类型（例如 `kind = "workspace_override"`），无需迁移任何存量绑定。
