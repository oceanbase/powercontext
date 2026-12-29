---
title: Scope 与访问控制
description: 隔离项目上下文、将 Agent 绑定到 Scope，并配置访问权限。
---

# Scope 与访问控制

本指南面向规划多项目隔离与团队权限的开发者和运维人员，说明如何创建与绑定 Scope、开启访问控制，以及在外部权限存储组合部署下恢复所有权写入。

Scope 用于隔离项目上下文。不透明的 `scope_id` 仅标识数据边界，不用于身份认证，也不自动授予访问权限。

## 隔离项目并绑定 Agent

1. **获取或创建 Scope**：调用 `GET /v1/scopes/default` 读取默认 Scope，或调用 `POST /v1/scopes` 创建独立 Scope。保存返回的 `scope_id`，不要从目录名、仓库名或会话 ID 推导。
2. **绑定到宿主**：按[宿主指南](../integrations/index.md)配置显式 Scope 或持久绑定。未绑定时宿主可能共用默认 Scope，仅切换项目目录无法隔离数据。
3. **验证生效 Scope**：保存项目信息前，通过宿主诊断输出或 API 响应确认当前解析到的 Scope。

父子关系仅用于组织层级，显式上下文引用仅声明复用关系；精确、子树与全部 Scope 视图仅改变查询范围，均不放宽调用者权限。

### 绑定丢失与冲突处理

| 场景 | 返回错误 | 处理方式 |
| --- | --- | --- |
| 绑定不存在、显式 ID 无效或直接查询缺失 Scope | `404 scope_not_found` | 检查 Scope ID 或创建新 Scope |
| 持久绑定或默认指针存在，但指向的 Scope 已丢失 | `409 scope_binding_target_missing`（`error.details.scope_id` 保留原目标 ID） | 解析在该绑定处立即停止，不改用其他绑定或默认 Scope。客户端 `Ensure()` 须向上传播冲突，由运维排查丢失、恢复原 Scope 或显式修复绑定 |
| 启用权限控制后，Subject Source 写入无权访问绑定目标 | `403`（响应不含目标 ID） | 在返回绑定冲突前先校验贡献权限 |

## 启用访问控制

共享或远程部署时，按[部署认证](../operate/deploy-server.md)将 `POWERCONTEXT_SERVER_ACCESS_MODE` 设为 `enforced`：

- **身份提供方**：部署令牌代表单个管理员。本地成员使用组织账号，外部身份可由注入的 Authentication Provider 提供，详见[配置](../operate/configuration.md)。
- **角色与边界**：通过 `GET /v1/access/me` 检查当前身份与 Provider 能力。Role 与 Binding 共同控制 Server、Scope 与 Artifact 权限：创建 Scope 需 `server.admin`，修改 Prompt 需当前 `scope.admin`，读权限与审批权限相互独立。
- **分离提交与审批**：如需 Agent 提交 Experience/Skill Candidate 并由独立审核者审批，请分别为不同身份分配 `scope.contributor` 与 `scope.reviewer`，并将审核者凭据隔离在 Agent 环境之外（同一 Principal 同时持有两者时仍可自审）。步骤见[分离 Agent 提交与审核](review-candidates.md#分离-agent-提交与审核)。
- **后台与标签权限**：后台定时任务须配置具备相应权限的后台 Principal；标签查询需 `scope.read`，修改标签遵循目标自身写权限，见[标签](manage-artifact-tags.md)与 [Scope Profile](use-profiles.md)。

## 团队使用入口

为团队成员分配独立身份。成员使用 Dashboard 交互会话，为每个工具单独签发个人访问令牌（PAT）。

## 启用组织并接纳成员

启动 Server 时启用 Access 强制模式，配置部署管理员 Token，并让 Scope 和 Access 共用持久化存储。

```dotenv
POWERCONTEXT_SERVER_ACCESS_MODE=enforced
POWERCONTEXT_SERVER_AUTH_TOKEN=<deployment-administrator-token>
```

用部署管理员 Token 调用 `POST /v1/org-bootstrap`，提交组织 `name`、`slug` 和首位管理员的 `email`。
邀请码尚未关联组织。把返回的 `invitation_code` 转交给对方。对方兑换时开立组织，成为首位活跃管理员。
后续由组织管理员通过 `POST /v1/orgs/{slug}/members/invite` 为该组织签发邀请码。已有账号通过
`POST /v1/my/org-membership-requests/{slug}/accept` 接受待处理邀请。

成员打开 `/dashboard/join` 输入邀请码，或通过私下收到的加入链接进入。核对受邀邮箱后设置 15–256 个 Unicode 字符的密码，空格会保留。Python 客户端可调用 `await client.register_organization_account(code, password=password, name=name)`。注册成功后返回个人 Scope ID 并设置 HttpOnly 会话 Cookie。邀请码只能使用一次。若响应丢失，直接用相同邮箱和密码登录。重复兑换返回 `409`。

在**账号安全**中为每个工具创建独立的命名 PAT。检索用 `read`，读写用 `contribute`，审核决策用 `review`，受支持的工作区操作用 `workspace`。选择指定 Scope，或明确允许所有已授权资源。PAT 只能缩小当前授权范围，不能管理账号、成员或权限。成员移出组织后，该账号的全部本地 PAT 失效。

将只展示一次的密钥复制到宿主凭据库。使用 `PowerContextClient(base_url, token=pat)`，或通过 `Authorization: Bearer <pat>` 访问 API 或 MCP。相同幂等键的重复创建请求只返回元数据。丢失密钥后请撤销原令牌并重新签发。没有 `server.observe` 的成员可显式指定 Scope ID，或通过 `POST /v1/access/resources/list` 提交 `{"action":"scope.read","resource_type":"scope"}` 发现可读 Scope。

Server 副本使用相同的 Access 部署 ID 和游标签名密钥。嵌入式部署可向 `create_server_app` 传入已有账号目录，
接纳在 PowerContext 之外配置的认证账号。

每个活跃成员、团队和项目各有一个专属根 Scope。独立 Scope 可以通过 Scope API 组成树。
在受管根下新建或挂入独立 Scope 会返回 `422`。

活跃组织管理员可以通过 `/v1/access/bindings` 系列接口查看、授予、替换和撤销所有团队及项目的 Scope 角色。
即使最后一名直接授权的管理员离开，组织管理员仍可重新分配权限。组织管理员不能降级或移除自己。
组织角色本身不授予记忆读取、内容编辑、审核或 Artifact 分享权限。

新个人 Scope 的所有者获得 `scope.admin`、`scope.contributor` 和 `scope.reviewer`。
这些授权随成员资格生效，不能通过 Access API 转移或撤销。

Workspace 和 Session 的键由调用方共享。解析只取第一个命中的目标，权限不足时停止。
调用方需要目标的 `scope.read`。对独立 Scope，`server.observe` 仍允许查看描述信息。
创建或清除绑定需要 `scope.admin`，组织管理员也可管理团队和项目的绑定。改绑需要同时管理新旧目标。
部署管理员保留对独立绑定的管理权，也可清理遗留的键，无需读取个人内容。修改部署默认值仍需
`server.admin`。管理绑定不会授予内容写入权。
除 `workspace`、`session` 外，其他类型的键仍需 `server.observe` 解析和 `server.admin` 修改。

项目创建者获得 `scope.admin` 和 `scope.contributor`。新团队初始没有成员，需先将人员加入团队再授予角色。
任何活跃组织成员均可通过显式授予的 `scope.admin` 管理指定项目。使用该角色管理团队 Scope 还需属于当前团队。
该角色仅对指定 Scope 生效，不包含 `scope.read`。

降级会移除组织级管理权，仍符合资格的直接授权继续有效。离开团队时撤销原团队的绑定，项目权限保留。
移出组织时撤销该成员在组织内所有受管 Scope 上的绑定。重新加入不会恢复已撤销的授权。

在受管 Scope 上，原 Artifact 所有者需要有效的 `scope.contributor` 授权才能行使所有者权限。
重新加入团队或仅获得 `scope.admin` 不会恢复内容访问。Viewer 授权或显式 Artifact 分享仍可在各自范围内授予读取权限。
重新授予 `scope.contributor` 后，所有者可以再次编辑原 Artifact。独立 Scope 沿用原有所有权规则。

要在受管 Scope 上运行由 Source 触发的自动后台处理，请在该 Scope 上为 `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID`
配置的服务身份授予 `scope.contributor`。后台执行时校验当前 Access 授权和 Scope 归属。同一服务身份直接发起
HTTP 请求时，仍遵循常规组织资格检查。

活跃组织管理员可通过 `GET /v1/orgs/{slug}/members` 获取成员当前的 `personal_scope_id`。
未激活的成员该字段为 `null`。成员移出组织后不再出现在列表中，重新加入后会分配新的个人 Scope。
成员可通过 `GET /v1/my/org-session` 获取自己的个人 Scope ID。

轮换或停用后台服务不会自动撤销旧授权。个人 Scope 所有者和组织管理员都可以通过
`POST /v1/access/bindings/list` 查询旧授权。在 `management_resource` 中指定个人 Scope，
将 `state` 设为 `active`，无需提供旧服务 ID。所有者可查看自己的全部绑定。组织管理员查询其他成员的
个人 Scope 时，只能列出该 Scope 上授予服务的角色，不能查看成员授权、Artifact 分享或个人内容。

找到旧服务的 `scope.contributor` 绑定后，调用 `POST /v1/access/bindings/revoke`，提交
`binding_id`、作为 `expected_version` 的绑定版本 `version` 和新的 `idempotency_key`。
撤销后，恢复旧配置不会恢复该授权。新增和替换服务授权仍限于当前配置的后台服务。

受管 Scope 和独立 Scope 上的显式 Dream 请求都使用原请求者的当前权限。提交结果前撤销请求者所需的权限，
结果将无法发布。仅撤销服务授权会阻止自动处理，原请求者的 Dream 权限保持不变。

成员、团队和项目接口见 [RFC 2857](https://github.com/oceanbase/powercontext/pull/2857)。

## 向团队或项目共享经验

假设你同时参与订单和搜索项目。把订单排障 Scope 放进一份共享，只授权给订单项目。把通用压测 Scope 放进另一份共享，分别授权给两个项目。每份共享内的所有接收方都能取得所选 Scope 中由任何人写入的合格新经验版本。加入项目或创建 Scope 不会扩大共享范围。

### 在 Dashboard 管理共享

用账号登录 Dashboard，打开「记忆共享」(`/dashboard/sharing`)。

- **成员**在「我的共享」里新建共享，按名称搜索并选择来源空间。先保存清单，再逐个添加能读取的团队或项目。授权前核对来源和接收方，确认接收方能保留副本并用 Dream 提炼技能。给已有共享增加来源时，页面会列出所有受影响的接收方。只想给其中一个项目增加来源时，另建一份共享。
- **接收空间的直接管理员**在「接收订阅」里选择团队或项目，按邀请订阅，或为该成员启用自动订阅。规则只覆盖该成员明确授权给当前空间的共享。首次邀请前也可选择「按成员 ID 添加规则」，使用提供者从「我的共享」复制的成员 ID。手动停订的条目保持停订。
- **检查交付**时，区分「待订阅」和「已订阅」。后者表示接收方同意拉取后续版本，不保证已有副本。订阅前的历史版本不会补拉。有读权时可进入「查看经验」核对副本，或另行「选择经验发起 Dream」。若权限或版本发生变化，重新加载并核对范围后再提交。

### 通过 API 管理共享

下列路径均以 `/v1/orgs/{slug}` 为前缀。使用账号会话，写请求沿用组织接口的来源和 CSRF 校验。

1. 提供者用 `POST /shares` 提交名称、唯一的 `request_id` 和 `entries`。每项指定 `source_scope_id` 和 `family: experience`。来源限于自己的个人 Scope 或独立 Scope，须同时具有 `scope.admin` 和 `scope.read`。
2. 从 `GET /shares` 取得共享版本。向 `POST /shares/{share_id}/grants` 提交 `expected_version`、接收方 `recipient`（团队或项目的 `kind` 和 `id`）及 `families: [experience]`。提供者须能读取目标，并明确确认 `retain: true` 和 `derive_skill: true`。扩大来源范围时，通过 `PUT /shares/{share_id}/entries` 提交完整清单，并在 `confirmed_grant_ids` 中确认全部受影响的授权。
3. 目标的直接 Scope 管理员通过 `GET /share-inbox/{kind}/{recipient_id}` 查看邀请。用 `PUT /share-grants/{grant_id}/subscription` 提交授权版本、类型列表和 `enabled: true`。也可用 `PUT /auto-subscriptions` 按接收方、提供者成员 ID 和类型启用自动订阅，首次设置时 `expected_version` 为 0。手动停订优先于自动规则。
4. 将 `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID` 指定的服务授予目标 `scope.contributor` 角色。Server 从订阅或新增来源生效后拉取新版本，无需为服务授予来源读权。用 `GET /deliveries/{scope_id}/{artifact_id}/{revision}` 查询目标副本的回执。只有能读取原件的人可以看到来源标识。

同一经验在拉取前多次修改，只交付最新有效版本。来源已失效时不回退。后续更新沿用同一副本 ID，分别保留已交付版本的回执。同步副本内容只读。

`GET /shares` 返回失效来源 `inactive_source_scope_ids`，收件箱仅显示来源状态 `available`、`partial` 或 `paused`。来源读权或管理权中断后，恢复权限并通过 `PUT /shares/{share_id}/entries` 提交完整清单、当前版本、全部未撤销的授权 ID 和需恢复的 `renew_source_scope_ids`。仅重新授权的来源从此刻开始，其他来源进度不变。提交空清单可暂停全部来源。手动停订在同一共享撤销再授权后仍然有效。

停订或通过 `POST /share-grants/{grant_id}/revoke` 撤销授权会停止后续拉取。目标保留已交付的副本。交付不会触发 Dream。成员可在目标 Scope 内选取副本与本地经验，按现有流程发起 `derive_skill`，审核批准后才生成正式技能。

## 恢复外部所有权写入

> [!NOTE]
> 当前外部所有权恢复机制仅在单节点 SQLite 部署中验证，仅提供应用内 Python 接口（无公共 HTTP、MCP 或 CLI 入口）。

当 `create_server_app` 将内置 Runtime 与业务事务之外的 relationship/audit store 组合使用时，受支持的创建回调会在 `pc_access_owner_recovery` 表保存所有权 intent。

交付失败时请求返回 `503`（业务对象可能已提交）：请保留原业务库，Server 重启后会自动重试 pending intent；不要重复提交非幂等创建、将重试者设为 owner 或手工修改 intent payload。

### 运维盘点与手动重放

具备嵌入应用访问权限的运维人员可查询待恢复项并显式重放：

```python
recovery = app.state.owner_recovery
if recovery is not None:
    pending = await recovery.pending(scope_id=scope_id, limit=100)
    for operation in pending:
        if operation.reason == "payload_invalid":
            # 按 operation_id 调查损坏的 intent；重放会拒绝它。
            continue
        await recovery.replay(operation.operation_id)

    after = None
    while True:
        page = await recovery.inventory_gaps(scope_id, kind="artifact", after=after, limit=100)
        # 仅向可信运维目标导出 page.items。
        after = page.after
        if after is None:
            break
```

<details>
<summary>展开查看盘点分页、缺口状态与存储契约要求</summary>

- **分页与损坏 Intent**：`pending` 同样支持用 operation ID 作为 `after` 分页；传 `kind="candidate"` 可盘点候选归属。存储的 payload 无法解码或与行身份不匹配的 intent 会以 `reason="payload_invalid"` 列出（仅带 `operation_id` 和 `scope_id`，不含 payload 字段），重放它会以 `owner_recovery_payload_invalid` 失败。盘点仅返回 identity 元数据，不含正文；`after` 随扫描 identity 推进，单页 `items` 为空时仍可能有下一页。
- **缺口状态含义**：
  - `unknown`：缺少可信 intent。
  - `delivered_relation_missing`：已完成回执对应的外部 relation 已缺失。
  - `legacy_selector_required`：旧 Memory collection 需提供显式 entry 清单。
  遇到以上状态须基于可信原始证据按运维策略处理；重放不会指定新 owner 或重建已删除的外部 relation，独立读授权也不填补所有权缺口。
- **存储契约**：外部 Artifact 恢复要求存储层支持按事件幂等的 `append_audit_once`（缺失则在业务提交前失败），Relationship writer 须遵守不可变 owner/key 与精确 Candidate target 契约。冲突记录保持 `pending` 等待排查，已完成回执持久保留并纳入业务库备份。

</details>
