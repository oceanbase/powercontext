---
title: "RFC 3437：成员账号密码认证与分层 Token 体系"
description: "基于 RFC 2857 的组织模型，定义成员账号密码认证、服务端交互会话、显式个人访问令牌以及系统管理 Token 的边界与表结构演进。"
---

- Proposal Name: `account_password_and_tiered_tokens`
- Start Date: 2026-12-22
- RFC PR: [oceanbase/powercontext#3437](https://github.com/oceanbase/powercontext/pull/3437)

# Summary

本 RFC 基于 [RFC 2857](https://github.com/oceanbase/powercontext/pull/2857) 定义的组织、团队和项目模型，扩展 PowerContext 的成员认证机制。

本方案将账号身份与认证凭据解耦。人类组织成员改用“邮箱 + 密码”注册和登录，浏览器通过服务端可撤销的不透明会话保持登录态；Agent、MCP、CLI 与 Desktop 等非交互接入由已登录成员显式创建命名、有期限、可限定范围且可独立撤销的个人访问令牌（Personal Access Token，简称 PAT）；无账密的系统运维管理、空库引导和单机兼容模式继续使用独立的静态部署 Token，后台任务继续使用独立的服务主体。

# Motivation

现有组织模型明确了资源归属与 Access 授权边界，但成员认证仍采用“每账号单个长期 Bearer Token”的模型：本地账号表直接保存唯一 `token_digest`，注册时要求人类在浏览器里生成并抄录随机 Token，Dashboard 的 Cookie 也直接保存该原始 Bearer Token。

这种做法在日常团队使用中带来四个实际问题：

1. **成员入职与登录心智反直觉。** 人类成员只想设密码加入组织并打开 Dashboard，被迫先保管一个无语义的随机机器凭据，并在断网重试时依赖原 Token 摘要恢复。
2. **人机凭据混用，无法按端撤销。** 浏览器会话与 Agent、CLI 共用同一条凭据。某台机器上的 Agent 凭据泄露或轮替 `PUT /v1/my/account-token` 时，所有浏览器和其他工具会一起失效。
3. **浏览器 Cookie 等价于永久 API 秘钥。** 现有 Cookie 只控制浏览器侧过期，服务端无法独立撤销单个会话、限制空闲超时，或隔离浏览器会话与机器 API 凭据。
4. **机器凭据权限过大。** 交给某个项目 Agent 的凭据拥有该成员的全部账号能力，包括访问其他项目，甚至在成员是管理员时执行成员管理或凭据变更。

另一方面，PowerContext 的客户端（HTTP、MCP、CLI、Desktop）和无账密单机运维仍需要 Token 体系。因此需要把凭据按用途分层，同时保持现有的 `PrincipalRef`、组织关系、Scope 归属与 Casbin 授权契约稳定。

# Guide-level explanation

## 无账密系统管理与个人独立使用

个人本地部署或无头运维场景不需要账号密码。管理员仍可通过 `POWERCONTEXT_SERVER_AUTH_TOKEN` 以部署管理员身份（`service:server-token`）管理实例健康、运行配置、独立 Scope，或在空库调用 `POST /v1/org-bootstrap` 签发首个组织引导码。部署静态 Token 不等同于组织成员，不隐式获得受管组织内容的读取权限。

## 首次开立组织与成员受邀加入

运维人员在空库签发引导码并把加入链接发给小梅。小梅打开链接后，页面显示组织名称和只读的受邀邮箱，她填写显示名称和密码即可完成注册。服务端创建她的账号、密码记录、默认组织、管理员成员资格、个人 Scope 与首个浏览器会话，直接进入她的个人工作区。过程中不需要生成、抄录或勾选确认任何 Bearer Token。

之后小梅邀请小陈加入组织：

- 如果小陈还没有账号，小梅从邀请页复制加入链接发给他。小陈打开链接设好密码后自动登录并进入个人 Scope。
- 如果小陈已有账号（包括通过外部身份提供方接入的账号），系统直接生成待处理成员邀请。小陈按原有方式登录后，在“我的组织”页面接受邀请即可，邀请不会修改或重置他原有的密码。

如果小陈提交注册时网络中断、没收到浏览器响应，但服务端已经提交成功，他不需要拿邀请码重试，直接用刚才设置的邮箱和密码登录即可。

## 日常登录、改密与无 SMTP 密码重置

成员在 Dashboard 使用邮箱和密码登录，系统在服务端创建独立会话并下发 `HttpOnly` Cookie。小梅可以在公司电脑和家里笔记本同时登录，并在“账号安全 -> 会话”中单独登出某一台设备。

小梅自主修改密码时，需要输入当前密码。改密成功后，其他浏览器会话立即失效，当前浏览器换发新会话；她可以按需选择是否同时吊销全部已签发的 PAT。

自托管部署常常没有配置邮件服务（SMTP）。如果小陈彻底忘记密码，运维人员在核实本人身份后，通过本地 CLI 或受部署授权的运维接口为小陈签发一条 30 分钟有效的单次恢复链接。小陈打开链接设置新密码后，原有全部浏览器会话和 PAT 立即失效，需要重新登录。

## 为 Agent、MCP、CLI 和 Desktop 签发个人访问令牌

成员不会把自己的登录密码或浏览器 Cookie 交给 Agent。小陈登录 Dashboard 后，打开“账号安全 -> 访问令牌”，按用途创建独立的 PAT，例如：

```text
Name:                Codex - work laptop
Permission profile:  contribute (read and contribute)
Scope:               Project / Search
Lifetime:            90 days
```

服务端生成 `pc_pat_` 开头的秘钥，只在创建结果页展示一次。小陈把它填入宿主工具、MCP 配置、CLI 或 Desktop 原生系统密钥库中。

之后如果这台笔记本丢失，小陈只需撤销 `Codex - work laptop` 这一条 PAT，他的浏览器会话、Desktop 以及其他机器上的 Agent 均不受影响。即便小陈本人是组织管理员，交给 Agent 的 PAT 也无法修改密码、创建新的 PAT、邀请成员或调整项目授权。

## 成员移出组织与权限回收

小梅将小陈移出组织后，小陈在组织内的团队和项目权限立即失效。在单组织部署下，系统同时吊销小陈名下的全部本地 PAT，避免外部自动化继续持有旧凭据；小陈的账号身份和历史审计记录保持不变，后续若被重新邀请，仍可用原账号登录并接受邀请。

# Reference-level explanation

## 身份、凭据与权限三层模型

核心不变量是：**账号是持久身份，凭据是可替换的认证载体，Access 绑定与组织资格决定实际权限**。

```text
                      Account
              PrincipalRef("user", account_id)
                         |
     +-------------------+-------------------+
     |                   |                   |
 Password            Sessions              PATs
 (Argon2id)      (HttpOnly cookie)      (pc_pat_...)
     |                   |                   |
 Human login      Dashboard A/B         Codex / Claude / CLI / Desktop
                         |                   |
                         +---------+---------+
                                   |
                                   v
            AuthenticationResult + CredentialContext
                                   |
                                   v
     Effective Authority = User Access Grants
                         & Org Scope Eligibility
                         & Credential Restrictions
```

| 凭据类型 | 适用场景 | 解析主体 | 存储形态 | 生命周期与边界 |
| --- | --- | --- | --- | --- |
| 密码凭据 | 人类成员登录、重认证、改密 | `user:<account_id>` | `pc_auth_passwords` 存 Argon2id PHC 串 | 仅用于交互认证，不可作 Bearer 使用 |
| 交互会话 | Dashboard 浏览器登录态 | `user:<account_id>` | Cookie 存 `pc_sess_<random>`；库中存 SHA-256 摘要 | 8 小时空闲过期、7 天绝对过期；不可作 API Bearer |
| 个人访问令牌（PAT） | Agent、MCP、CLI、SDK、Desktop | `user:<account_id>` | `pc_pat_<selector>_<random>`；库中存 selector 与 SHA-256 摘要 | 默认 90 天（上限 365 天）；创建时展示一次；禁止管理类操作 |
| 恢复链接 | 无 SMTP 场景下的账号密码重置 | 绑定目标账号与 `password_version` | 库中存 SHA-256 摘要 | 30 分钟有效、单次消费，重置后全量吊销会话与 PAT |
| 部署静态 Token | 无账密运维、空库引导、单机兼容 | `service:server-token` | `POWERCONTEXT_SERVER_AUTH_TOKEN` 环境变量 | 拥有部署管理角色，不隐式访问受管组织记忆 |
| 后台服务 / 外部 IdP | 后台处理 Worker；嵌入式自定义认证 | `service:<bg_id>` / 外部 `PrincipalRef` | 受信任后台上下文或外部 Provider 自管 | 保留既有 SPI 与目录接口；不为外部账号自动建密码 |

`account_id` 在改密、重置、签发/撤销 PAT、角色变更以及移出后重新加入的全过程中保持不变。组织表、成员表、Scope 归属表与 Access 绑定表继续以 `PrincipalRef("user", account_id)` 关联，无需为密码或 PAT 变更主体标识。

## 密码认证与防爆破保护

### 哈希算法与密码策略

Server 复用现有依赖 `cryptography>=46,<51` 提供的 Argon2id 实现，不新增第三方密码库，也不向纯 SDK 客户端引入密码哈希依赖。初始参数如下（上线前按目标部署硬件校准，且支持登录成功时透明升级参数）：

```text
algorithm:   Argon2id (PHC encoding)
memory_cost: 65536 KiB
iterations:  3
lanes:       1
salt:        16 random bytes
output:      32 bytes
```

若运行环境无法提供 Argon2id，启动或 readiness 阶段必须直接报错（fail-closed），不得静默降级为 SHA-256 或其他快哈希。

密码校验与规范化规则：

- 最小长度 15 个 Unicode 字符，最大 256 个字符并设显式 UTF-8 字节上限。
- 允许空格和短语密码，不得裁剪首尾空格、折叠大小写或静默截断，不强制复杂字符组合规则，不向外部服务发送用户密码做强度检测。
- 登录邮箱使用 `strip().casefold()` 规范化。保留 `email_verified_at` 为可空列，明确“管理员填写的受邀邮箱”不等同于已验证邮箱归属。

### 防枚举与资源保护

登录接口对“未知邮箱、密码错误、账号禁用”统一返回 `401 invalid_credentials`，并在目标账号不存在时执行同等开销的 dummy Argon2id 校验，避免明显的响应时间差异。

由于 64 MiB Argon2id 在高并发下可能迅速耗尽内存，密码校验必须满足三条工程约束：

1. 所有 Argon2id 计算在有界线程池和按内存预算配置的本地并发信号量下执行。
2. **禁止在持有组织写锁（`lock_scope_ownership`）或打开数据库写事务期间执行 Argon2id 计算。**
3. 登录与重置请求在执行哈希前先在共享限流表 `pc_auth_rate_limits` 中原子记账。限流键使用部署密钥对规范标识计算的 keyed digest（不落盘原始攻击邮箱）；同一账号 15 分钟内连续失败 5 次进入渐进退避并返回 `429` 与 `Retry-After`，不自动永久锁死账号。

登录和重认证时，Server 读取密码验证记录及对应的 `account_id`、`password_version` 和 `session_epoch`，在事务外完成 Argon2id 校验。校验成功后，Server 在写事务中锁定账号，确认账号仍为 `active` 且这三个值与校验前一致，才可在同一事务内签发会话或更新 `authenticated_at`。任一条件不满足时返回 `401 invalid_credentials`。

## 服务端交互会话与 Dashboard 认证边界

### 会话 Cookie 与跨副本撤销

登录或注册成功后，Server 生成 256-bit 随机秘钥 `pc_sess_<random>`，持久化其 SHA-256 摘要，并下发 Cookie：

```http
Set-Cookie: __Host-pc_session=<opaque-session-secret>;
            Path=/;
            Secure;
            HttpOnly;
            SameSite=Lax;
            Max-Age=604800
```

在显式启用的本地 loopback HTTP 开发模式下，使用不带 `__Host-` 前缀的独立主机作用域 Cookie 名称，禁止依据未受信任的转发头降低生产环境 Cookie 属性。

会话有效性由共享数据库权威判定，撤销敏感读取走强一致路径（首版不做正向凭据缓存）：

```text
account.state == "active"
AND session.revoked_at IS NULL
AND now < session.idle_expires_at
AND now < session.absolute_expires_at
AND session.session_epoch == account.session_epoch
```

默认空闲超时 8 小时、绝对生命周期 7 天；`last_seen_at` 与 `idle_expires_at` 通过条件更新每 5 分钟至多合并写一次。高敏账号操作（改密、创建 PAT、批量撤销会话或 PAT）要求 `authenticated_at` 处于 10 分钟窗口内，超时后需调用重认证接口再次校验密码。

### CSRF 保护与替换 `DashboardAPI` 转发耦合

Cookie 认证仅开放给 Dashboard 页面、账号安全接口和受批准的一方 API，绝不向 MCP 传输、远程技能注册或第三方插件沙箱开放。所有 Cookie 认证的写请求同时校验：

1. 规范同源 `Origin`。
2. 绑定当前会话的 CSRF Token（通过请求头或隐藏表单字段提交，禁止向前端脚本暴露 Session Cookie 原值）。

`DashboardAPI`（`server/dashboard/api.py`）与 `plugin_pages.py` 当前通过 `authentication_headers()` 将 Cookie 改写为 `Authorization: Bearer` 后经进程内 ASGI 调用 `/v1/*`。改用不透明会话后，必须同步移除 Cookie 到 Bearer 的改写逻辑，改为通过**仅限进程内可用的受信任 ContextVar 委托桥**（与 `server/mcp.py` 现有进程内桥接同级别，外部请求头无法触发）传递已认证的 `AuthenticationResult` 与 `CredentialContext`，并保留目标接口的完整 Access 校验与审计来源标识。

对于使用静态部署 Token 登录 Dashboard 的单机兼容场景，不再将静态 Token 明文写入 Cookie，而是签发绑定当前部署配置指纹的独立兼容会话，确保轮替静态 Token 后既有浏览器会话同步失效。

## 个人访问令牌（PAT）与两层权限收敛

### 令牌格式与生命周期

用户通过已重认证的交互会话创建 PAT，服务端生成：

```text
pc_pat_<public_selector>_<random_256bit>
```

其中 `selector` 为非敏感随机前缀，用于列表展示和索引检索；完整令牌仅在创建响应（`Cache-Control: no-store`）中返回一次，库中保存 `selector` 与完整令牌的 SHA-256 摘要，不保存令牌明文。

默认有效期 90 天，可配置上限 365 天，默认禁止创建永不过期的 PAT（自托管部署可通过显式配置开启）。`last_used_at` 在认证成功后每 15 分钟至多条件更新一次，仅作观测用途，不影响撤销与过期的实时判定。

创建 PAT 时，客户端可提供账号内唯一的 `idempotency_key`。Server 在创建令牌的同一事务中保存幂等键的 SHA-256 摘要 `idempotency_digest` 和创建参数的 SHA-256 摘要 `request_digest`。创建参数包括名称、描述、权限档位、资源模式、去重并排序后的 `scope_ids` 和请求指定的有效期。未提供幂等键时，两个摘要均为 `NULL`。

同一账号以相同幂等键和相同参数并发创建或重试时，Server 只创建一枚 PAT。首次创建返回 `201` 和令牌明文，重试返回 `201` 和该令牌的当前元数据，省略 `token` 字段。复用同一键但参数不同的请求返回 `409 idempotency_conflict`。若首次响应丢失，用户可根据元数据撤销该令牌，再用新键创建替代令牌。

### 权限档位与两层强制收敛

PAT 不创建独立 Casbin 角色，也不伪造 `service` 主体。它认证为所属用户 `PrincipalRef("user", account_id)`，同时在请求上下文附加不可变的 `CredentialContext`：

```python
@dataclass(frozen=True, slots=True)
class CredentialContext:
    kind: Literal["session", "pat", "static_bearer", "external"]
    credential_id: str          # session:<id> / pat:<id> / static-bearer / external:<id>
    permission_profile: str | None
    resource_mode: Literal["all_authorized", "selected"] | None
    scope_ids: frozenset[str]
    authenticated_at: datetime | None
```

首版提供 4 个固定权限档位，不引入自由策略语言：

| 档位 | 目标场景 | 允许上限 |
| --- | --- | --- |
| `read` | 只读 Desktop、巡检或检索工具 | 已批准的读取、搜索与发现操作 |
| `contribute` | Agent、MCP、CLI 日常写入 | `read` 加上已批准的记忆写入、贡献与任务提交 |
| `review` | 独立审核工具 | 已批准的审核决策（仅当所属用户本身具备审核权限） |
| `workspace` | 高级工作区工具兼容档 | 全部受支持的工作区数据面操作（不含管理操作） |

无论所属用户是否是组织管理员，PAT **一律禁止**以下操作：修改密码、重认证、管理会话、创建或管理其他 PAT、组织 Bootstrap、部署管理、组织/成员/团队管理、Access 授权管理以及远程凭据注册。

为防止通过 MCP、批量搜索、分页或后台任务绕过限制，PAT 收敛分两层执行：

1. **Layer A（操作准入）。** 在 `openapi/powercontext.yaml` 操作元数据中显式标注允许的 PAT 档位；未标注的新操作对 PAT 默认拒绝（default-deny）。
2. **Layer B（解析后资源交集）。** `AccessControlService` 的 `check`、`check_batch`、`discover_resources`、列表分页与计数聚合、Artifact 归属解析、MCP 内部桥及延迟任务入队前，统一对规范 `ResourceRef` 施加 `CredentialContext.scope_ids` 交集过滤。对于无法证明目标资源集合的操作，对 `selected` 模式 PAT 直接拒绝。

延迟任务入队前，Server 校验 PAT 的权限档位和资源范围，并记录原请求人和已授权的目标资源。Worker 仅在这些目标上执行任务，执行时按原请求人的当前授权和组织资格复核权限，复核失败则拒绝执行。撤销 PAT 后，Server 立即拒绝使用该令牌的新请求。已入队的任务不会因令牌撤销而自动取消。

此外，`_context_binding_identity()` 将自然接收每条会话和每条 PAT 独立的非敏感 `credential_id`（`session:<id>` / `pat:<id>`），从而在同一账号的多设备与多 Agent 间建立绑定隔离。

## 注册、改密、恢复与成员移除状态机

### 注册与断网恢复

`POST /v1/org-registration` 改为接受 `{invitation_code, password, name?}`：

1. 在事务与写锁外完成输入校验、限流检查与 Argon2id 哈希计算。
2. 进入既有组织写锁事务（`lock_scope_ownership`），复核邀请码未过期、未撤销、未使用及组织配置一致。
3. 原子写入 `pc_organization_accounts`、`pc_auth_passwords`、必要时的 `pc_organizations`、激活成员、分配个人 Scope 与初始 Access 绑定、标记邀请码已消费、写入 `pc_auth_sessions`。
4. 提交后返回 `OrganizationSession` 并下发 Session Cookie。

邀请码仅限**单次消费**。服务端不再根据 `consumed_invitation + token_digest` 重放注册回执。若响应丢失，用户直接用刚才提交的邮箱和密码登录恢复；重复提交已消费邀请码返回 `409`，既不会创建重复账号或个人 Scope，也不会覆盖已有密码。

### 改密与无 SMTP 恢复

- **自主改密（`PUT /v1/auth/password`）。** 校验当前密码，在锁外计算新 Argon2id 摘要；在事务内按 `password_version` 乐观锁更新 `pc_auth_passwords`，自增 `accounts.session_epoch` 吊销其他全部会话，作废未使用的恢复链接，并为当前端签发新会话。当 `revoke_tokens=true` 时同时自增 `accounts.token_epoch`。
- **无 SMTP 密码重置。** 首版仅限部署管理员（通过本地 CLI 或显式授权的运维接口）为本地账号签发 30 分钟单次恢复链接，不默认向组织管理员开放（因为签发重置链接等价于账号接管能力），且禁止对外部 IdP 账号签发。重发链接立即作废该账号先前未消费的链接。用户提交 `POST /v1/auth/password/reset` 时，事务内校验恢复码与当前 `password_version` 匹配，消费恢复码，更新密码，并**同时自增 `session_epoch` 与 `token_epoch`**，强制所有浏览器会话与 PAT 即时失效。

### 成员移出组织

移除成员时，系统回收该成员在受管 Scope 上的授权，并保留 `pc_organization_accounts` 记录。在当前单组织模式下，成员移除事务同步自增该账号的 `token_epoch` 吊销其全部本地 PAT，同时保留账号密码登录权以便查看状态或接受后续邀请。

## 认证中间件分发顺序

`server/middleware.py` 按载体和保留前缀严格分发，不出现隐式降级或跨载体回退：

```text
HTTP Request
  -> Check transport security & body limits
  -> Check organization storage access-required guard
  -> Public allowlist (/health, static, /dashboard/join, /v1/org-registration,
                       /v1/auth/login, /v1/auth/password/reset, /dashboard/session)
  -> Dedicated remote-skill auth branch
  -> Reject duplicate/malformed Authorization headers
  -> Has Authorization: Bearer <secret>?
       +-- prefix "pc_pat_"  -> PAT authenticator ONLY (failure -> 401, never fallback)
       +-- prefix "pc_sess_" -> Reject 401 (session secret cannot be used as Bearer)
       +-- other Bearer      -> Configured provider (Static / MultiBearer / External / legacy transition)
                                (failure -> 401, never fallback to Cookie)
  -> No Authorization header & browser/first-party session route?
       +-- Session cookie -> Session authenticator (PAT in cookie -> 401)
                             (mutations require Origin + CSRF token)
  -> Bind AuthenticationResult + CredentialContext (reset in finally)
```

Server 加载配置时拒绝以 `pc_pat_` 或 `pc_sess_` 开头的静态部署 Token。`MultiBearer` 配置仅保存 SHA-256 摘要，加载时无法判断原始令牌的前缀。认证中间件将 `pc_pat_` 仅交给 PAT 认证器，拒绝以 Bearer 提交的 `pc_sess_`。直接调用 `MultiBearer` 时，Provider 在摘要匹配前拒绝这两种前缀。认证后端或数据库不可用时返回 `503`，不降级为匿名请求。

## HTTP API

以下路径相对于 `/v1`，沿用 PowerContext 小写下划线 JSON 字段、UTC RFC 3339 时间戳与统一错误结构。所有返回或提交密码、恢复码、令牌明文的接口均要求 HTTPS（本地 loopback 除外）并附带 `Cache-Control: no-store`，校验失败时不得在错误详情中回显原始敏感输入。

### 新增认证与个人凭据接口

| 方法和路径 | JSON 请求体 | 成功响应 | 认证要求与行为 |
| --- | --- | --- | --- |
| `POST /auth/login` | `{email, password}` | `200 AuthSession` + `Set-Cookie` | 公开（防登录 CSRF + 限流）；校验账密并创建交互会话。 |
| `GET /auth/session` | — | `200 AuthSession` | 交互会话；返回当前账号与会话元数据（区别于 `/my/org-session` 组织上下文）。 |
| `POST /auth/logout` | — | `204` | 交互会话 + CSRF；服务端撤销当前会话并清除 Cookie。 |
| `POST /auth/reauthenticate` | `{password}` | `204` | 交互会话 + CSRF；刷新当前会话的 `authenticated_at` 重认证窗口。 |
| `PUT /auth/password` | `{current_password, new_password, revoke_tokens?}` | `204` + `Set-Cookie` | 交互会话 + CSRF；改密、撤销其他会话并换发当前会话，可选撤销全部 PAT。 |
| `POST /auth/password/reset` | `{code, new_password}` | `204` | 恢复码授权；消费一次性恢复码、更新密码并吊销全部会话与 PAT。 |
| `GET /my/sessions` | — | `200 Session[]` | 交互会话；列出当前账号的活跃浏览器会话元数据。 |
| `DELETE /my/sessions/{session_id}` | — | `204` | 交互会话 + CSRF；撤销指定会话。 |
| `POST /my/sessions/revoke-others` | — | `204` | 交互会话 + 近期重认证 + CSRF；撤销除当前端外全部会话。 |
| `GET /my/tokens` | — | `200 Token[]` | 交互会话；列出当前账号的 PAT 元数据（不含明文与摘要）。 |
| `POST /my/tokens` | `{name, description?, permission_profile, resource_mode, scope_ids?, expires_in_days?, idempotency_key?}` | `201 CreatedToken` | 交互会话 + 近期重认证 + CSRF。仅首次创建返回明文，幂等重试只返回元数据。 |
| `DELETE /my/tokens/{token_id}` | — | `204` | 交互会话 + CSRF；单条撤销指定 PAT。 |
| `POST /my/tokens/revoke-all` | — | `204` | 交互会话 + 近期重认证 + CSRF；撤销当前账号全部 PAT。 |
| `POST /admin/accounts/{account_id}/password-reset` | `{}` | `201 PasswordResetIssueResponse` | 部署级恢复权限（也可通过本地运维 CLI 执行）；签发 30 分钟单次恢复链接。 |

### 既有接口与 Dashboard 入口演进

| 接口 | 演进方式 |
| --- | --- |
| `POST /org-registration` | 请求体由 `{invitation_code, token_digest, name?}` 演进为 `{invitation_code, password, name?}`；成功返回 `200 OrganizationSession` 并下发 Session Cookie。 |
| `PUT /my/account-token` | 标记废弃并在过渡期结束后移除，由 `PUT /auth/password` 与 `/my/tokens` 替代。 |
| `POST /org-bootstrap`, `/orgs/{slug}/*`, `/my/orgs`, `/my/org-session`, `/my/org-membership-requests/*`, `/access/me` | 保持不变。 |
| `POST /dashboard/session` | 表单字段由 `token, next` 演进为 `email, password, csrf, next` 并走统一登录服务；新增显式登出动作，不再用提交空 Token 表达退出；单机静态 Token 模式保留独立次级入口。 |

### 响应结构与错误码

| 结构 | JSON 字段 |
| --- | --- |
| `AuthSession` | `account: {id, email, name}, session: {id, created_at, idle_expires_at, absolute_expires_at}, csrf_token?`。 |
| `Session` | `session_id, current, created_at, last_seen_at, idle_expires_at, absolute_expires_at`。 |
| `Token` | `token_id, selector, name, description, permission_profile, resource_mode, scope_ids, created_at, expires_at, last_used_at, revoked_at`。 |
| `CreatedToken` | 包含 `Token` 全部字段及可选的 `token` 字符串。首次创建时必须返回 `token`，幂等重试时省略该字段。 |
| `PasswordResetIssueResponse` | `recovery_id, code, expires_at`。 |

错误状态码沿用现有规范：`400` 表示参数或密码策略不合规，`401` 表示未认证、凭据无效/过期/已撤销，`403` 表示权限不足、PAT 超出能力/范围约束、CSRF 校验失败或邀请/恢复码无效，`404` 表示目标不存在或不可见，`409` 表示账号冲突、邀请码已消费、同一幂等键对应不同创建参数或版本并发冲突，`429` 表示触发认证限流，`503` 表示认证后端或存储不可用。

## 表结构演进与迁移策略

组织模型包含 7 张表：`pc_organizations`、`pc_organization_accounts`、`pc_organization_members`、`pc_invitation_codes`、`pc_teams`、`pc_projects`、`pc_organization_scope_owners`。本方案在此基础上做以下增量变更：

- `pc_organizations`、`pc_organization_members`、`pc_invitation_codes`、`pc_teams`、`pc_projects`、`pc_organization_scope_owners` 以及全部 `pc_access_*` 表结构保持不变。
- 改造 `pc_organization_accounts`，新增 6 张认证域表。

| 表 | 变更 | 列（`?` 表示可空） | 键、索引与约束 |
| --- | --- | --- | --- |
| `pc_organization_accounts` | 改造 | `account_id, invited_email, name, token_digest?, state, auth_mode, session_epoch, token_epoch, email_verified_at?, created_at, updated_at` | 保留主键 `account_id` 与唯一 `invited_email`；`token_digest` 改为可空（过渡完成后移除）；`state` 约束为 `active / disabled`；`auth_mode` 约束为 `password / legacy_token_pending_enrollment`；`session_epoch` 与 `token_epoch` 默认 `1`。 |
| `pc_auth_passwords` | 新增 | `account_id, password_verifier, password_version, created_at, updated_at` | 主键 `account_id`，外键指向 `pc_organization_accounts(account_id)`；1:0..1 独立存放 Argon2id PHC 串与版本号。 |
| `pc_auth_sessions` | 新增 | `session_id, secret_digest, account_id, session_epoch, created_at, authenticated_at, last_seen_at, idle_expires_at, absolute_expires_at, revoked_at?` | 主键 `session_id`；`secret_digest`（SHA-256 64 位十六进制）唯一；外键 `account_id -> pc_organization_accounts(account_id)`；索引 `(account_id, revoked_at, created_at)`、`(absolute_expires_at)`、`(idle_expires_at)`。 |
| `pc_auth_tokens` | 新增 | `token_id, account_id, selector, secret_digest, token_kind, name, description?, permission_profile, resource_mode, token_epoch, created_at, expires_at?, last_used_at?, revoked_at?, revoked_by?, idempotency_digest?, request_digest?` | 主键 `token_id`；`selector` 与 `secret_digest` 各自唯一，`(account_id, idempotency_digest)` 组合唯一。外键 `account_id -> pc_organization_accounts(account_id)`；索引 `(account_id, revoked_at, created_at)`；约束 `token_kind` 为 `pat / legacy_account_bearer`、`permission_profile` 为 `read / contribute / review / workspace`、`resource_mode` 为 `selected / all_authorized`。 |
| `pc_auth_token_scopes` | 新增 | `token_id, scope_id` | 复合主键 `(token_id, scope_id)`；外键 `token_id -> pc_auth_tokens(token_id)`；`scope_id` 不建级联删除，避免删除 Scope 时将受限 PAT 静默退化为空集合。 |
| `pc_auth_recovery_codes` | 新增 | `recovery_id, account_id, secret_digest, purpose, issued_by_type, issued_by_id, password_version, created_at, expires_at, used_at?, revoked_at?` | 主键 `recovery_id`；`secret_digest` 唯一；外键 `account_id -> pc_organization_accounts(account_id)`；索引 `(account_id, used_at, revoked_at)`；约束 `purpose` 为 `password_reset / legacy_password_enroll`。 |
| `pc_auth_rate_limits` | 新增 | `bucket_key, window_started_at, attempt_count, blocked_until?, updated_at` | 主键 `bucket_key`（64 位 keyed digest）；用于多副本共享登录与恢复防爆破。 |

### 跨库约束与存量账号迁移

全部标识与摘要列沿用 `identity_string(...)` 二进制精确比较语义，兼容 SQLite 与 OceanBase（MySQL 兼容模式），不依赖 SQLite 专属 partial unique index。所有新增认证表均排除在便携归档与默认数据导出之外。

迁移处理分两种情况：

1. **组织表仍在未冻结的 `000` 草案中。** 直接在同一份 `000` 草案中更新表结构，并同步更新双库 schema JSON、`manifest.json` 与 `release/upgrade-support.json`。
2. **组织表已随正式版本冻结发布。** 新增递增迁移版本，不得修改已冻结历史迁移。升级时将存量 `pc_organization_accounts.token_digest` 无损迁入 `pc_auth_tokens(token_kind='legacy_account_bearer')`，把对应账号标记为 `auth_mode='legacy_token_pending_enrollment'`，保留既有 `account_id`、成员资格、Scope 归属与全部 Access 授权。升级后停止签发新的旧式账号 Bearer，由运维通过 `legacy_password_enroll` 恢复链接（或显式开启的限期补录入口）引导旧账号设置密码并替换为命名 PAT，完成后作废旧凭据。绝不把旧 SHA-256 摘要作为密码哈希使用。

## 多副本一致性与验收边界

共享库双副本验收使用配置一致的两个 Server 实例：

- 在副本 A 登录或创建 PAT 后，副本 B 立即认证通过；在副本 B 登出、撤销单条 PAT、改密或重置密码后，副本 A 的下一次请求立即拒绝旧凭据。
- 并发登录失败请求跨副本共享限流计数，且 Argon2id 计算不阻塞组织写锁。
- 副本 A 校验旧密码后，若副本 B 在 A 锁定账号前完成改密或重置，A 返回 `401 invalid_credentials`，不签发会话，也不刷新重认证时间。
- 同一账号在两个副本上以相同幂等键和相同参数并发创建 PAT 时，两个响应的 `token_id` 相同，只有一个响应包含 `token`。同键不同参数返回 `409 idempotency_conflict`。
- 配置加载时拒绝带保留前缀的静态部署 Token。即使摘要匹配，`MultiBearer` 也不能接受带保留前缀的令牌。
- 同一账号并发持有 2 个浏览器会话与 3 条 PAT 时，均解析为同一 `PrincipalRef`；撤销单条 PAT 不影响其他 PAT 与浏览器会话。
- 限定项目 A 的 PAT 无法读取、写入、搜索、发现或统计项目 B；管理员名下的 PAT 无法修改密码、创建 PAT、管理组织成员或授权；通过 MCP 内部桥和延迟任务均无法绕过收敛约束。
- PAT 撤销后，使用该令牌提交的新任务返回 `401`。已入队的任务仍可在原授权范围内执行。若原请求人在执行前失去所需权限，Worker 拒绝执行。
- 全部日志、校验错误体与便携归档不得包含明文密码、会话 Cookie、PAT、邀请码或恢复码。

# Drawbacks

- **密码哈希带来显式 CPU 与内存预算。** Argon2id 相比纯 SHA-256 摘要校验昂贵得多，需要为登录与注册维护独立的并发信号量、线程池与共享限流表，避免高并发登录引发内存压力。
- **服务端会话与限流引入额外写放大与清理任务。** 相比无状态校验，服务端需要维护 `pc_auth_sessions` 与 `pc_auth_rate_limits` 的合并更新与过期行清理。
- **PAT 资源收敛涉及面广。** 仅在路由层做白名单容易在跨 Scope 搜索、聚合计数、分页游标、MCP 内部桥与延迟任务中产生绕过，需要系统性覆盖所有受支持操作。
- **已签发的旧式账号 Bearer Token 需要兼容过渡期。** 这会短期增加配置项、迁移测试与用户升级说明的维护成本。

# Rationale and alternatives

- **为什么用服务端不透明 Session 而不是 JWT？** PowerContext Server 已经直连共享关系数据库并要求成员移除、改密、密码重置和单端登出在全副本即时生效。无状态 JWT 为了实现即时撤销仍要维护黑名单或状态校验，反而增加密钥轮换与令牌泄露窗口复杂度；不透明 Session 直接复用共享库事务即可满足强一致撤销。
- **为什么直接用 `cryptography` 的 Argon2id 而不是 `hashlib.scrypt` 或引入新包？** `cryptography>=46,<51` 已在 Server 依赖图中，免去新增原生构建依赖；相比 `hashlib.scrypt` 在不同 OpenSSL 发行版下的内存上限差异，Argon2id 的 PHC 编码与参数升级语义更清晰。
- **为什么 PAT 仍解析为原用户的 `PrincipalRef` 并叠加凭据约束，而不是为每条 PAT 建独立 `service` 主体或 Casbin 角色？** 建独立主体会复制整套项目授权并在撤销成员或调整项目权限时制造同步漏洞；保持同一用户主体再取 `User Grants & Org Eligibility & PAT Restrictions` 交集，能直接复用现有的授权与审计边界。
- **为什么放弃“已消费邀请码重试恢复”而改用“单次消费 + 账密登录恢复”？** 加盐 Argon2id 无法像无盐摘要那样重算比对，更重要的是已消费的邀请链接不应永久充当二次认证入口。注册已提交后直接用刚设的账密登录语义更简单，安全面更小。
- **为什么无 SMTP 密码重置默认只给部署管理员而不是组织管理员？** 能够拿到重置链接就具备接管目标账号的能力，属于高敏身份运维边界，而非普通组织名册管理职责；首版保守收紧给部署管理员，避免组织管理员隐式获得跨范围读取他人个人 Scope 记忆的通道。

# Prior art

- [RFC 2857](https://github.com/oceanbase/powercontext/pull/2857) 定义了本方案所依赖的组织、团队、项目、成员与受管 Scope 归属模型，并明确将账号密码体系、凭据彻底丢失恢复和非 Dashboard 客户端体验留作后续工作。
- [RFC 1345](1345_scope_organization_and_agent_integration.md) 定义了 Scope 发现与选择优先级，本方案的 PAT 资源收敛与无默认个人 Scope 时的选择行为与其保持一致。
- GitHub Fine-grained Personal Access Tokens 的“前缀标识 + 一次性明文展示 + 固定权限集合 + 选定资源边界 + 独立过期与撤销”模型，以及 OWASP 推荐的 Argon2id 与服务端不透明会话模式，是本设计的主要参考。

# Unresolved questions

- **组织管理员重置本地成员密码的可选开关。** 是否需要在后续版本提供显式部署配置，允许组织管理员在明确接受账号接管信任边界的前提下，为普通本地成员签发密码重置链接。
- **旧式账号 Bearer Token 的兼容期限。** 旧令牌应继续有效多久，如何提醒用户迁移，迁移截止后如何停用旧令牌？这些规则需在发布说明中明确。
- **多组织演进时的 PAT 撤销粒度。** 当前单组织模式下移除成员会吊销该账号全部本地 PAT；未来支持单账号加入多个组织时，需将 PAT 绑定到具体组织或仅回收对应组织的授权而不影响其他组织。

# Future possibilities

- **可选 SMTP 邮件验证与自助密码找回。** 复用 `email_verified_at` 与 `pc_auth_recovery_codes`，在配置了邮件服务的部署上支持用户自助重置密码与邮箱归属校验。
- **Desktop 浏览器辅助设备授权（Device Authorization Flow）。** 让 Desktop 拉起浏览器完成用户登录与授权确认，自动签发设备专属 PAT 并存入原生系统密钥库，免去手工复制粘贴。
- **多因素认证（MFA / Passkeys）与外部身份联邦（OIDC / SAML）。** 在 `pc_organization_accounts` 旁新增 `pc_auth_external_identities(issuer, subject, account_id)` 映射表，在不破坏既有 `account_id` 与 Access 授权的前提下接入企业 SSO 与第二认证因子。
- **独立机器服务账号（Service Accounts）。** 为不绑定具体人类成员离职生命周期的 CI/CD 流水线提供组织级服务账号及专属凭据。
