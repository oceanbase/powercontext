---
title: "RFC 2857：PowerContext 组织、团队与项目"
description: "定义组织、团队与项目的关系，并说明组织管理所需的数据模型、接口和权限。"
---

- Proposal Name: `organization_team_and_project`
- Start Date: 2026-11-26
- RFC PR: [oceanbase/powercontext#2857](https://github.com/oceanbase/powercontext/pull/2857)

# Summary

本 RFC 定义 PowerContext 的组织、团队、成员和项目模型。组织直接拥有团队和项目，团队负责管理成员，
同一成员可以参与组织内的多个项目。首版每套共享数据库最多承载一个组织，可由多个 Server 共同提供服务。

独立使用时，用户无需创建组织，仍通过现有的 Server 和 Scope 接口管理记忆，已有部署中的独立 Scope
保持原样可用。文中“组织”指账号、成员与权限的管理边界，与
[RFC 1345](1345_scope_organization_and_agent_integration.md) 中用于 Scope 树形整理的
`Organization Parent` 是两个独立概念。

# Motivation

团队协作需要统一管理成员和团队名册，但团队归属和项目参与对应不同的协作关系。成员换队时，其现有项目
权限不应随之失效。同一组织也需要能通过增加 Server 副本扩容，同时保持名册、项目和授权判定一致。

# Guide-level explanation

## 独立使用与为自己开立组织

已有部署中的独立 Scope 仍可按原方式使用，个人本地部署不强制启用组织。

如果小梅希望从一开始就按组织模式部署并便于后续拉人协作，她可以在空部署中用部署管理员凭据申请一张
未关联组织的注册邀请码，注册账号并创建默认组织，成为首位组织管理员。她先用个人 Scope 整理笔记，
以后按需要再添加团队和项目。

## 加入组织

组织是管理员接纳用户、管理成员资格的入口。管理员通过邮箱邀请小梅：如果小梅已有账号，她直接接受待处理
邀请；如果她还没有账号，管理员将关联到该组织的邀请码转交给她，小梅用邀请码注册后加入。待处理邀请会
出现在成员名册中，成员资格生效后，小梅就可以在组织内工作。

## 建立团队并安排项目成员

管理员创建平台团队，以及搜索和导入两个项目。团队名册记录小梅和小陈属于平台团队；两个项目直接归组织，
管理员分别授予小梅两个项目的访问权限，只授予小陈搜索项目的访问权限。

```text
Organization
  +-- Platform team ---- roster: Mei, Chen
  +-- Search project --- participants: Mei, Chen
  +-- Import project --- participant: Mei
```

小梅可以打开搜索和导入项目，小陈按所获权限打开搜索项目。小梅在搜索项目中查找或记录决策时，项目记忆
就是其中一个使用场景。

## 换队、退出项目与移出组织

成员的团队归属、项目权限和组织资格分别变化：

| 管理员操作 | 小梅的团队归属 | 小梅的项目访问 | 团队记忆与原有材料 |
| --- | --- | --- | --- |
| 将小梅调到另一团队 | 改为新团队 | 保留搜索和导入项目权限 | 立即失去平台团队记忆访问权 |
| 撤销小梅的导入项目权限 | 保持原团队 | 保留搜索项目权限 | 原有导入项目材料留在原项目 |
| 将小梅移出组织 | 解除团队归属 | 终止组织内全部项目访问 | 终止团队记忆访问，已有材料留在原 Scope |

## 由多个 Server 服务同一个组织

运维人员可以增加第二个 Server 来服务同一组织。两个 Server 共用同一个 OceanBase 逻辑数据库，
用户从任一 Server 访问，看到的成员名册、项目和权限判定都一致。管理员在一个 Server 发出邀请，
小梅可以在另一个 Server 接受。

# Reference-level explanation

## 组织模型与 Scope 归属

| 层级 | Scope 分配 | 用途 |
| --- | --- | --- |
| 组织 | 首版不分配组织级 Scope | 管理成员资格、团队名册和项目目录。 |
| 团队 | 每个团队一个专属 Scope | 保存团队持续工作所需的记忆。 |
| 项目 | 每个项目一个专属 Scope | 保存项目记忆，供组织内参与该项目的成员协作。 |
| 个人 | 每位活跃成员一个专属 Scope | 保存个人记忆，团队或项目关系不授予其读取权限。 |

```text
PowerContext Server
  +-- Organization
      +-- Platform team  ------> Team Scope
      +-- Search project ------> Project Scope
      +-- Mei ----------------> Personal Scope
```

首版每名成员最多归属 0 或 1 个团队，跨团队协作通过同时参与多个项目承接。

团队、项目和活跃成员的专属 Scope 均通过现有 Scope 创建流程新分配，首版不接管已有独立 Scope，同一个
Scope 不能同时归属多个对象。受组织管理的 Scope 不得设置 `parent_scope_id`。Scope 与归属记录一起发布，
创建未完成的 Scope 不出现在任何发现入口。

## 注册、邀请与凭据轮替

### 开户与邀请流转

开立组织和注册账号是两个动作，可以在空库首次注册时一起完成。注册需要有效邀请码，**邀请码是否关联组织，
决定注册者加入已有组织还是开立默认组织**：

```text
Register with a valid invitation code -> Create account
  |
  +-- Code has org ID    -> Join that org with the invited role
  +-- Code has no org ID -> Create default org and join as org admin

Both paths -> Activate membership -> Allocate personal Scope -> Consume code -> First session
```

```text
Invite a registered account --> pending membership --> accept / reject
Invite an unregistered email -> pending membership + signup code
                             -> administrator shares code
                             -> signup joins organization
```

开户和邀请流转遵守以下规则：

- **签发与校验。** 部署管理员在空库签发未关联组织的引导码；组织管理员签发关联当前组织的注册码。邀请码须
  未使用、未撤销且在 7 天有效期内。新账号继承管理员指定的受邀邮箱。库里已有组织时，不再允许签发或首次
  兑换未关联引导码。
- **原子提交与幂等。** 新账号、凭据摘要、必要的组织记录、邀请码消费、成员激活、个人 Scope 和 Access 绑定
  在同一事务提交。组织与原成员关系均保持活跃，且凭据摘要尚未轮替时，用相同邀请码和摘要重试会返回
  组织当前的 slug 和已有的个人 Scope ID。
- **已有账号受邀。** 已有账号只可接受或拒绝发给自己的待处理邀请；接受后激活成员关系并分配个人 Scope，
  拒绝后标记为 `rejected`。重试或并发接受不得产生重复成员或重复个人 Scope。如果邀请码签发后账号经外部
  途径创建，管理员可重新发邀请，将其绑定到该账号在站内接受。
- **取消邀请与移出成员。** 移除成员会删除成员记录；移除尚未注册的受邀者时，同时撤销该组织与该邮箱对应的
  注册邀请码。

### 凭据、会话与轮替

客户端在注册时本地生成随机 Bearer Token 并保存，将它的 SHA-256 摘要随邀请码提交给 Server。后续请求
通过现有 Bearer 认证使用该 Token。

账号的默认组织从本部署内唯一的活跃成员关系推导，首版无需额外存储字段，也不提供组织切换入口。首次组织
会话中，客户端选中该成员的个人 Scope；再次登录时，调用 `GET /v1/my/org-session` 读取默认组织和个人
Scope。部署级默认 Scope、既有绑定和数据保持原样。之后的 Scope 选择沿用
[RFC 1345](1345_scope_organization_and_agent_integration.md) 的顺序（显式选择、持久化绑定、配置的默认
Scope）。选中组织或 Scope 本身不授予读写权限。

账号可以用当前 Token 调用 `PUT /v1/my/account-token` 提交新随机 Token 的 SHA-256 摘要：

1. 客户端先将新 Token 另行保存，确认调用成功后再切换正在使用的凭据。
2. Server 在共享数据库的同一事务中校验当前摘要仍属于调用账号并替换为新摘要，并发提交至多成功一次。
3. 提交后，所有 Server 副本立即要求使用新 Token，账号 ID、成员关系和 Scope 授权不变，且旧注册回执不可再重放。
4. 若响应丢失，客户端可用新 Token 调用 `GET /v1/access/me` 确认账号身份。

部署静态 Token 和外部身份提供方的凭据仍由各自的配置或提供方管理。账号凭据彻底丢失后的恢复属于独立流程。

## 共享数据库与多副本一致性

多个 Server 可以连接同一 OceanBase 实例中的同一逻辑数据库，共同服务该组织。副本共享部署身份、账号、
凭据摘要、组织目录、成员、团队、项目、Scope、Access 绑定以及邀请码校验配置。连接同一物理实例但使用不同
逻辑库的 Server 各自独立。

```text
Server A ----+
             +--> OceanBase logical database --> Organization
Server B ----+                                   +-- Teams
                                                 +-- Projects
```

- **副本无关性。** 副本的进程标识不进入组织、成员或 Scope 的键；同一账号通过任一副本发起请求，命中的是
  同一份成员记录和权限状态。
- **并发与即时撤销。** 开立组织、消费邀请码、成员修改和凭据轮替依赖共享数据库事务与唯一约束，配置不一致
  时拒绝兑换。副本不得凭过期的本地状态继续授权：成员移除、角色变更或权限撤销提交后，任一副本的下一次请求
  必须立即看到结果。
- **数据库迁移。** 迁移按逻辑数据库协调一次，沿用现有的
  [共享数据库迁移流程](../docs/operate/database-migrations.md)。
- **多组织演进预留。** 持久化键、查询和授权均显式使用 `org_id`，账号身份、Access 部署标识和 `org_id`
  分开保存，路由中的组织 `slug` 须匹配当前部署的组织。已有独立 Scope 继续沿用现有访问路径；受组织管理的
  Scope 若无法验证归属，必须拒绝访问。

共享库双副本验收使用部署标识和校验配置一致的两个 Server：在 A 创建团队和项目，B 上应读到相同 ID；通过
任一副本接受邀请，只产生一份成员记录和个人 Scope；在 A 撤销权限后，B 上的下一次请求应被拒绝；重启 B 后，
仍能解析相同的组织与 Scope。

## HTTP API

以下路径相对于 `/v1`。注册接口使用邀请码授权，其余接口要求 Bearer 认证。除本地回环地址外，引导、注册与
凭据轮替接口要求通过 HTTPS 访问（除非显式开启不安全远程 HTTP）。路径参数 `slug` 是组织 slug，
`member_id` 是该组织的成员记录 ID。

JSON 使用小写下划线字段名，时间戳使用 RFC 3339 字符串。对象或数组成功响应返回 `200`（创建团队/项目返回
`201`，空数组表示无记录），`204` 无响应体。请求体中的 `?` 表示可选字段。

### 组织、账号与成员接口

| 方法和路径 | JSON 请求体 | 成功响应 | 行为 |
| --- | --- | --- | --- |
| `POST /org-bootstrap` | `{email, name, slug}` | `200 OrganizationBootstrapResponse` | 部署管理员在空库签发未关联组织的引导码。 |
| `POST /org-registration` | `{invitation_code, token_digest, name?}` | `200 OrganizationSession` | 兑换邀请码并创建账号，按码关联加入已有组织或开立默认组织。 |
| `GET /orgs/{slug}` | — | `Organization` | 活跃成员读取组织详情。 |
| `POST /orgs/{slug}/edit` | `{name?, slug?}` | `204` | 活跃管理员更新提供的字段。 |
| `GET /orgs/{slug}/members` | — | `Member[]` | 活跃管理员列出完整名册和邀请状态。 |
| `GET /orgs/{slug}/member-kinds` | — | `MemberKind[]` | 活跃成员获取固定角色选项。 |
| `POST /orgs/{slug}/members/invite` | `{email, org_member_kind}` | `200 InviteOrganizationMemberResponse` | 活跃管理员邀请已有账号或未注册邮箱。 |
| `POST /orgs/{slug}/members/{member_id}/edit` | `{member_kind}` | `204` | 活跃管理员更改他人角色，不可编辑自己。 |
| `DELETE /orgs/{slug}/members/{member_id}` | — | `204` | 活跃管理员移除他人或取消邀请，不可移除自己。 |
| `GET /my/orgs` | — | `Member[]` | 返回调用者当前的成员记录，最多一条。 |
| `GET /my/org-session` | — | `OrganizationSession` | 从调用者的活跃成员关系解析默认组织和个人 Scope。 |
| `PUT /my/account-token` | `{token_digest}` | `204` | 用当前账号 Token 认证并替换凭据摘要。 |
| `GET /my/org-membership-requests` | — | `MembershipRequest[]` | 列出发给调用者的待接受邀请。 |
| `POST /my/org-membership-requests/{slug}/accept` | — | `204` | 接受调用者自己的待处理邀请。 |
| `POST /my/org-membership-requests/{slug}/reject` | — | `204` | 拒绝调用者自己的待处理邀请。 |

### 团队与项目接口

以下接口只管理归属与发现，记忆读写继续使用现有 Scope API。`team_id` 和 `project_id` 为组织内不透明 ID。

| 方法和路径 | JSON 请求体 | 成功响应 | 行为 |
| --- | --- | --- | --- |
| `POST /orgs/{slug}/teams` | `{name}` | `201 Team` | 活跃管理员创建团队和专属 Scope。 |
| `GET /orgs/{slug}/teams` | — | `Team[]` | 管理员列出全部团队；其他活跃成员仅返回自己所属团队。 |
| `PUT /orgs/{slug}/members/{member_id}/team` | `{team_id: ID or null}` | `204` | 活跃管理员设置活跃成员的团队，`null` 解除归属；未知或外组织团队返回 `404`。 |
| `POST /orgs/{slug}/projects` | `{name}` | `201 Project` | 活跃管理员创建项目和专属 Scope。 |
| `GET /orgs/{slug}/projects` | — | `Project[]` | 管理员列出项目元数据；其他活跃成员仅返回具备读取权限的项目。 |

### 响应结构与错误码

除特别标注外，各字段均为非空字符串。`Member.account_id` 和 `Member.team_id` 可为 `null`。

| 结构 | JSON 字段 |
| --- | --- |
| `Organization` | `name, member_count, state, created_at, updated_at`。`member_count` 为整数，统计该组织全部成员记录（含待接受邀请）。 |
| `Member` | `id, account_id, account_name, account_email, account_avatar_url, org_slug, org_name, org_state, member_kind, state, team_id, created_at, updated_at`。 |
| `MembershipRequest` | `org_name, org_slug, account_id, state, created_at, updated_at`。 |
| `OrganizationBootstrapResponse` | `org_slug, invitation_code`。响应带 `Cache-Control: no-store`。 |
| `OrganizationSession` | `org_slug, personal_scope_id`。注册接口响应带 `Cache-Control: no-store`。 |
| `InviteOrganizationMemberResponse` | `invitation_code`（未注册邮箱返回字符串，已有账号返回 `null`）。响应带 `Cache-Control: no-store`。 |
| `MemberKind` | `value`（`admin` 或 `collaborator`）。 |
| `Team` | `team_id, name, scope_id`。 |
| `Project` | `project_id, name, scope_id`。 |

成员可通过既有的 `POST /v1/access/resources/list` 发现其已获授权的 Scope（包括个人 Scope）。

错误沿用现有 PowerContext HTTP 错误格式：参数无效返回 `400`，未认证返回 `401`，权限不足或邀请码无效/过期/
已撤销返回 `403`，目标组织、成员、团队或待处理邀请不存在返回 `404`。以下冲突返回 `409`：库中已有组织时
签发或首次兑换未关联引导码、重复邀请活跃成员、注册已有账号、或凭据轮替时新摘要与当前 Token、其他账号
Token 或部署已知凭据冲突。

## 新增表与表结构

首版通过一次共享数据库迁移新增以下 7 张表，不修改既有表结构。ID 为不透明字符串，时间戳使用 UTC
RFC 3339 字符串；列默认非空，`?` 表示可空。物理类型由 SQLite 与 OceanBase（MySQL 兼容模式）各自映射。

| 表 | 列 | 键、索引与约束 |
| --- | --- | --- |
| `pc_organizations` | `org_id, singleton, deployment_id, invitation_key_id, slug, name, state, creator_id, created_at, updated_at` | 主键 `org_id`；`slug` 唯一；`singleton` 唯一且约束为 `1`（首版每库最多一条组织记录）；`state` 为 `initializing / active / removed`；记录 `deployment_id` 与 `invitation_key_id` 供多副本校验一致性。 |
| `pc_organization_accounts` | `account_id, invited_email, name, token_digest, created_at` | 主键 `account_id`（对应 Server `PrincipalRef`）；`invited_email` 与 `token_digest`（SHA-256 十六进制摘要）各自唯一。仅存放通过邀请码自助开户的账号。 |
| `pc_organization_members` | `member_id, org_id, account_id?, invite_email, kind, state, invited_at?, created_at, updated_at, team_id?, personal_scope_id?` | 主键 `member_id`；外键 `org_id -> pc_organizations(org_id)`、`(org_id, team_id) -> pc_teams(org_id, team_id)`、`personal_scope_id -> pc_scopes(scope_id)`；`(org_id, account_id)` 唯一、`personal_scope_id` 唯一；索引 `account_id`、`(org_id, invite_email)`、`(org_id, team_id)`；约束 `kind` 为 `admin / collaborator`、`state` 为 `invited / active / rejected / expired`，且 `state = 'active'` 时 `account_id` 与 `personal_scope_id` 均非空。`account_id` 不建指向 `pc_organization_accounts` 的外键，以兼容外部身份提供方账号。 |
| `pc_invitation_codes` | `invitation_id, code, email, org_id?, member_id?, org_name?, org_slug?, member_kind, expire_seconds, created_at, used_at?, deleted_at?` | 主键 `invitation_id`；`code`（邀请码 SHA-256 摘要）唯一；可空外键 `org_id -> pc_organizations(org_id)`；索引 `(org_id, member_id)`；约束两类邀请互斥（空库引导码 `org_id` 为空、`org_name`/`org_slug` 非空且 `member_kind = 'admin'`，兑换后仍保持空的 `org_id`；组织邀请码 `org_id`/`member_id` 非空且 `org_name`/`org_slug` 为空），已消费时 `member_id` 必非空。`member_id` 不建外键，便于成员移除后保留消费回执。 |
| `pc_teams` | `org_id, team_id, name, scope_id` | 主键 `(org_id, team_id)`；`scope_id` 唯一；外键 `org_id -> pc_organizations(org_id)`、`scope_id -> pc_scopes(scope_id)`。 |
| `pc_projects` | `org_id, project_id, name, scope_id` | 主键 `(org_id, project_id)`；`scope_id` 唯一；外键 `org_id -> pc_organizations(org_id)`、`scope_id -> pc_scopes(scope_id)`。不存 `team_id`，项目成员关系直接复用现有 Scope Access 绑定。 |
| `pc_organization_scope_owners` | `scope_id, org_id, owner_kind, owner_id` | 主键 `scope_id`；`(org_id, owner_kind, owner_id)` 唯一；外键 `scope_id -> pc_scopes(scope_id)`、`org_id -> pc_organizations(org_id)`；约束 `owner_kind` 为 `team / project / personal`。在分配受管 Scope 时同事务写入，保证同一 Scope 只能归属一个组织对象，并供数据面授权、后台任务与便携归档直接校验归属。 |

## 认证、权限与记忆访问

### Bearer 认证与三层授权

受保护的请求先由认证提供方将 Bearer Token 解析为 Principal，再按操作类型做权限判定：

```text
Authorization: Bearer <token>
  -> Authenticate
       +-- Invalid credential -> 401
       +-- Valid credential   -> Resolve Principal
            +-- Deployment admin operation -> Check server.admin
            +-- Organization operation ----> Check active membership and org role
            +-- Managed Scope operation ---> Check organization ownership, active membership,
                                              and permission for the target Scope and action
```

账号只提供身份，部署权限、组织角色和 Scope 数据面权限互相独立：

```text
Account
  +-- Server Access binding   -> server.admin
  +-- Organization membership -> admin | collaborator
  +-- Scope Access bindings   -> permissions on specific Scopes
```

| 身份或角色 | 职责与边界 |
| --- | --- |
| 部署管理员 `server.admin` | 管理 Server 部署并在空库签发引导码，作用范围为共享同一部署标识的 Server 副本。使用 `POWERCONTEXT_SERVER_AUTH_TOKEN` 兼容认证时，静态 Token 映射到服务 Principal `server-token` 并获得该角色；它不具备组织成员资格，不能直接通过 HTTP 访问受组织管理的 Scope。 |
| 组织管理员 `admin` | 管理组织、成员名册、邀请、团队和项目元数据。开立组织的注册者默认获得该角色；该角色本身不授予任何记忆的读取权限。 |
| 普通成员 `collaborator` | 以活跃成员身份参与组织，按对应 Scope 的 Access 授权访问记忆。 |

首次自部署时，同一个人可以同时持有部署管理员和组织管理员权限；邀请另一位组织管理员只授予其组织角色。
组织支持多个管理员并存：管理员可以通过邀请直接添加新管理员，也可以通过成员角色编辑将已有成员设为管理员；
交接组织管理权时，由新管理员将原管理员降级或移除（管理员不可编辑或移除自己）。交接前，通过 Access 在
新管理员将负责的各个 Scope 上向其授予 `scope.admin`。通过邀请码开户的账号使用共享数据库中的凭据摘要
认证，配置见 [Server 配置](../docs/operate/configuration.md)。

### 组织操作与 Scope 授权

路由中的 `slug` 用于解析目标组织。组织读取要求活跃成员资格，组织编辑和名册管理要求活跃组织管理员：

```text
Authenticated account + organization slug
  -> Resolve organization ID
  -> Find membership for (account, org)
       +-- not active -> deny
       +-- active     -> read allowed
                           +-- admin role -> edit allowed
```

受组织管理的 Scope 沿用现有 Access 的绑定创建、替换和撤销接口，同时增加组织资格约束：

- 组织管理员只能将团队 Scope 角色授予当前团队的活跃成员（`scope.admin` 也可授予其他活跃组织管理员），将项目
  Scope 角色授予当前组织的活跃成员，且仍须满足 Access 原有的管理权限。
- 创建团队或项目的管理员获得该 Scope 的 `scope.admin`；按现有权限定义，`scope.admin` 不隐含 `scope.read`。
- 成员激活时，通过现有 Access 授予其个人 Scope 的 `scope.contributor`，并与成员记录一并发布。
- Source 和 Artifact 修订版本仍归 Scope 所有，产品组织与 RFC 1345 的 `Organization Parent` 互不替代授权。

### 记忆场景的访问行为

- **团队。** 换队只修改成员的团队归属，原有项目绑定不变。离开原团队后，原团队记忆立即不可访问（需要同时
  满足当前团队归属与目标 Scope 操作权限）。
- **项目。** 符合组织成员条件的用户可同时获得多个项目 Scope 的绑定。一次记忆操作只针对明确选定的单个项目，
  按当前操作和目标校验权限。
- **个人。** 数据面只允许个人 Scope 所属的活跃成员本人执行其获授权的操作。
- **移除成员。** 删除成员记录前先撤销其在组织内的 Scope 绑定。删除生效后，即便仍有其他资源绑定，成员资格
  检查也会立即拒绝访问。移除不迁移记忆，也不改变既有 Scope 归属；以后重新加入须重新授予项目权限。
- **统一拦截面。** 组织活跃、成员活跃与目标 Scope 操作权限三者必须同时满足。该检查覆盖读取、写入、发现和
  Prepare Context 的候选 Scope；Context Reference 不绕过授权，管理组织、名册或项目元数据也不赋予记忆读取权限。

## 后台处理与便携归档

Server 后台处理使用配置的服务身份，执行前检查该身份在目标 Scope 上的当前 Access 授权；对受管 Scope，
还须核验其所属组织与归属关系。配置了后台服务身份时，分配受管 Scope 会在同一事务中向其授予
`scope.contributor`。服务身份发起 HTTP 请求时，适用与普通请求相同的组织资格规则。

历史便携归档为每个受管 Scope 记录组织 ID、所有者类型和所有者 ID。恢复要求目标数据库中已存在同一 Scope、
同一组织和同一归属。当前版本已移除这些命令。中断的恢复须使用启动恢复时的兼容 PowerContext 版本完成，见
[数据库迁移](../docs/operate/database-migrations.md)。恢复组织目录本身使用原生数据库恢复流程。

# Drawbacks

首版托管多个组织需要独立的逻辑数据库和 Server 部署上下文，增加了多组织运维成本（同一组织内部仍可通过增加
Server 副本扩容）。

# Rationale and alternatives

单库单组织已能支撑组织内多团队、多项目协作，同时避免了首版引入请求级组织选择和存量全局状态的租户改造。
如果单服务承载多个组织，每次请求都要确定组织上下文，隔离成员、发现、后台任务和跨资源引用，并检查目标团队、
项目和个人 Scope 是否同属该组织。个人 Scope 按组织和成员定位，同一个人可以在不同组织拥有各自的个人 Scope。
是否需要额外分配组织级 Scope，取决于后续是否需要全组织共享记忆。

# Prior art

[RFC 1345](1345_scope_organization_and_agent_integration.md) 定义了 Scope 的持久化记忆归属。
Server Access 已能对 Scope 资源判定操作权限。

# Unresolved questions

- **已有独立 Scope 的转换与离职个人 Scope 处置。** 首版不做已有独立 Scope 向受管 Scope 的转换；转换需要
  用户理解现有 Scope 关系，并涉及父子拓扑约束（例如子 Scope 不能直接转为顶层受管 Scope，或要求父 Scope
  先完成转换），实现和使用负担都较高，连同成员退出组织后保留个人 Scope 的生命周期规则留待后续评估。
- **受管 Scope 作为其他 Scope 的父节点。** 首版禁止受管 Scope 设置 `parent_scope_id`，但是否允许其他
  Scope 将受管 Scope 设为父节点、以及子 Scope 的组织归属与继承约束如何界定，留待后续确定。
- **成员多团队归属与团队级管理角色。** 首版每名成员最多归属 0 或 1 个团队，是否需要支持单人归属多个团队，
  以及是否需要组织管理员以外的团队管理角色，留待后续工作。
- **换队与降级的残留绑定处理。** 换队时是否同步清理旧团队的 Scope 绑定，以及管理员降级为普通成员时是否
  回收其既有 `scope.admin` 绑定，需要在行为细化时明确。
- **账号密码体系与非 Dashboard 客户端体验。** 面向日常使用的账号密码登录、凭据彻底丢失后的找回流程，
  以及非 Dashboard 客户端（CLI、Desktop、Agent 插件、MCP 与 Gateway）的组织会话与默认 Scope 选择体验，
  留待后续工作。

# Future possibilities

未来可在同一服务内托管多个组织，沿用已经按 `org_id` 归属的数据模型和稳定 ID，补齐请求级组织解析、存量独立
Scope 隔离和后台任务隔离。
