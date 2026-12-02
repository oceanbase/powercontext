---
title: "RFC 0000：跨宿主共享工作区 Scope 绑定"
description: "定义统一的本地工作区身份规则与共享绑定命名空间，使同一本地检出目录只需绑定一次即可在所有 PowerContext 宿主集成间生效，同时兼容既有按宿主隔离的旧绑定。"
---

- Proposal Name: `shared_workspace_scope_bindings`
- Start Date: 2026-12-02
- RFC PR: [oceanbase/powercontext#0000](https://github.com/oceanbase/powercontext/pull/0000)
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
- 在宿主中清除工作区绑定会同时删除该检出目录的共享绑定与当前宿主的旧工作区绑定，避免清除后旧绑定重新生效。
- 若某个宿主确实需要使用独立 Scope，可通过显式 Scope 配置（例如 `POWERCONTEXT_CODEX_SCOPE_ID`）或会话级绑定覆盖。
- 各宿主 Scope 诊断工具以 `allow_default=false` 逐键探测候选绑定键，并报告实际命中的键来源（`shared`、宿主自有工作区键或 `session`），便于排查其他宿主遗留绑定仍在生效的情况。

遵循 [RFC 1345](1345_scope_organization_and_agent_integration.md) 约束，工作区键仅用于查找既有绑定，绝不直接派生或自动创建 `scope_id`。

# Reference-level explanation

## 1. 规范化工作区身份

给定宿主为当前会话上报的目录 `dir`：

```text
root = 在 dir 中执行 `git rev-parse --show-toplevel` 的结果，不在 Git 工作树内时取 dir 自身
path = root 的真实物理路径（绝对路径且解析符号链接；Windows 下剥离非 UNC 的 `\\?\` 前缀并将盘符 `[A-Za-z]:` 统一为大写）
id   = UTF-8(path) 的小写十六进制 SHA-256
```

- 同一检出目录内的所有子目录共享同一个 `root`。在 Git 工作树之外，每个目录各自构成独立工作区。
- 在 Windows 下，解析符号链接并将扩展路径前缀 `\\?\C:\...` 与盘符大小写统一规范化为大写 `C:\...`，保证 Python 与 Node.js 对同一目录产出完全一致的字节序列与哈希。
- 当 `root` 末尾包含尚未创建的子路径时，两种运行时均先解析最深已存在祖先目录的符号链接，再拼接剩余相对路径段进行哈希。
- 共享生命周期辅助模块（`src/powercontext_integration_lifecycle/git_worktree.py` 与 `integrations/lifecycle/git-worktree.ts`）复用 [PR #2875](https://github.com/oceanbase/powercontext/pull/2875) 的单次 Git 调用同时派生共享检出根路径与宿主旧兼容路径，不额外启动 Git 子进程。

## 2. 保留命名空间 `shared`

共享工作区绑定使用以下键结构：

```json
{"integration": "shared", "kind": "workspace", "external_id": "<id>"}
```

Server 端 `ScopeBindingKey.integration` 本身为非空自由字符串（`1..128` 字符）。宿主注册表与能力清单校验将 `shared` 列为保留名，禁止任何宿主集成使用该名称。

## 3. 解析顺序

`POST /v1/scope-bindings/resolve` 依次评估 `explicit_scope_id`、有序 `binding_keys` 与 Server 默认 Scope：

1. 显式 Scope 配置（`explicit_scope_id`）。
2. 会话绑定：当宿主提供会话 ID 时发送 `(host, "session", session_id)`。
3. 当前检出目录共享绑定：`("shared", "workspace", shared_id_own)`。
4. 当前检出目录宿主绑定：`(host, "workspace", legacy_id_own)`（无历史兼容包袱的新增宿主可省略此项）。
5. 链接工作树所属主检出目录共享绑定：`("shared", "workspace", shared_id_main)`。
6. 链接工作树所属主检出目录宿主绑定：`(host, "workspace", legacy_id_main)`。
7. Server 默认 Scope（`allow_default=true`）。

更近的位置优先于主检出目录回退（保持 #2875 语义），同一位置下 `shared` 优先于宿主旧私有键，从而保证重新绑定一次即可统一所有宿主。由于 Server 解析逻辑保持不变，若命中的绑定所指向的目标 Scope 已被删除，解析仍按契约停止并返回 `409 scope_binding_target_missing`。

## 4. 绑定、清除、CLI 与诊断

- **绑定（Bind）**：各宿主工作区脚本与 `powercontext scope binding set <scope_id> --cwd <dir>` 统一写入 `("shared", "workspace", shared_id_own)`。在链接工作树中执行时绑定该工作树自身。
- **清除（Clear）**：各宿主工作区脚本同时清除 `("shared", "workspace", shared_id_own)` 与 `(host, "workspace", legacy_id_own)`，任一存在即返回 `cleared=true`。`powercontext scope binding clear --cwd <dir>` 默认清除共享键；当显式传入 `--integration <host>` 时一并清除共享键与 `<host>` 的旧工作区键。
- **CLI 解析**：`powercontext scope resolve` 支持 `--integration shared` 及全部支持工作区绑定的宿主名（`claude-code`、`codex`、`dsh`、`hermes`、`kimi-code`、`opencode`、`pi`、`workbuddy`、`zcode`、`bub`），输出与对应宿主完全一致的键序列。
- **诊断（Diagnostics）**：宿主 doctor 与 Scope 诊断脚本（仅限诊断命令，不在每轮对话 Hook 中执行）通过 `allow_default=false` 逐键探测 `binding_keys`，直接报告实际命中键的 `integration` 与 `kind`。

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

# Unresolved questions

无。

# Future possibilities

若未来运维场景需要在不设置进程级环境变量 `POWERCONTEXT_<HOST>_SCOPE_ID` 的前提下，仅针对单个检出目录为特定宿主指定独立覆盖绑定，可在 `("shared", "workspace", ...)` 之前引入新的键类型（例如 `kind = "workspace_override"`），无需迁移任何存量绑定。
