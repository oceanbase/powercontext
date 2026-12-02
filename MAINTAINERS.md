# Module maintenance / 模块维护

This is the authoritative register for module ownership. Appointments and permissions follow
[GOVERNANCE.md](GOVERNANCE.md). Daily handling follows the
[issue and PR policy](docs/en/development/issue-pr-policy.md)
([中文](docs/zh/development/issue-pr-policy.md)).

本文件是模块维护责任的统一登记入口。任命和权限遵循 [GOVERNANCE.md](GOVERNANCE.md)，
日常协作遵循 [Issue 与 PR 协作规则](docs/zh/development/issue-pr-policy.md)
（[English](docs/en/development/issue-pr-policy.md)）。

## Ownership register / 维护名单

Each module has project-side and community-side owners, all serving as Active Committers. Project-side owners
coordinate internal and community work and provide OceanBase community fallback coverage. The roster below records the proposed
appointments for [PR #2942](https://github.com/oceanbase/powercontext/pull/2942); it does not assert individual consent,
completed approval or granted repository permissions. OceanBase community fallback coverage for all five modules is assigned to @frf12 and @hidb4ai; review committee appointments remain unassigned.
Until appointments take effect, existing Maintainers handle triage and name an acting discussion contact in each issue comment or description.

每个模块设置项目侧和社区侧 owner，均定位为 Active Committer。项目侧 owner 协调内部与社区工作并承担 OceanBase 社区兜底。
下表记录 [PR #2942](https://github.com/oceanbase/powercontext/pull/2942) 中的任命人选，
不表示已经取得每位候选人的同意、完成批准或授予仓库权限。五个模块的 OceanBase 社区兜底负责人统一为 @frf12 和 @hidb4ai；review 委员会人员仍待指定。
任命生效前，由现有 Maintainer 分流，并在每个 issue 中明确临时跟进人。

| Module / 模块 | Label / 标签 | Project owner / 项目侧 owner | Community owner / 社区侧 owner | OceanBase community backup / OceanBase 社区替补 | Appointment / 任命记录 | Status / 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| Knowledge base / 知识库 | `module:knowledge-base` | [@Zxf-xufeng](https://github.com/Zxf-xufeng) | [@Alanxtl](https://github.com/Alanxtl) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) | [#2942](https://github.com/oceanbase/powercontext/pull/2942) | Proposed / 待批准 |
| Gateway / 网关 | `module:gateway` | [@frf12](https://github.com/frf12) | [@happy-v587](https://github.com/happy-v587), [@NeverENG](https://github.com/NeverENG) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) | [#2942](https://github.com/oceanbase/powercontext/pull/2942) | Proposed / 待批准 |
| Core / 核心服务 | `module:core` | [@hidb4ai](https://github.com/hidb4ai), [@frf12](https://github.com/frf12) | [@Fengzdadi](https://github.com/Fengzdadi), [@beatenevo](https://github.com/beatenevo) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) | [#2942](https://github.com/oceanbase/powercontext/pull/2942) | Proposed / 待批准 |
| Desktop / 桌面端 | `module:desktop` | [@PsiACE](https://github.com/PsiACE) | [@knqiufan](https://github.com/knqiufan) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) | [#2942](https://github.com/oceanbase/powercontext/pull/2942) | Proposed / 待批准 |
| pc-mate / 社区机器人 | `module:pc-mate` | [@hidb4ai](https://github.com/hidb4ai) | [@AlexStocks](https://github.com/AlexStocks) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) | [#2942](https://github.com/oceanbase/powercontext/pull/2942) | Proposed / 待批准 |

When a side has multiple owners, name one responding owner from each side on the issue or PR; the others support
review and coverage. Both sides must provide the required response within the existing deadline. Naming responders
neither creates another primary module nor resets the clock.

同一侧有多位 owner 时，在 issue 或 PR 上分别明确项目侧、社区侧的一位响应负责人，其余人员协助评审与补位。
双方仍须在既定时限内完成规定回应；指定响应人不增加主责模块，也不重置计时。

The five labels above identify the single primary module for each issue and PR. Name issue discussion contacts in
comments or descriptions; set an issue Assignee only after sufficient discussion, acceptance and the implementer
agrees. PR assignees identify follow-up contacts; review requests identify reviewers. Collaborating modules are listed in the description. Label application alone does
not notify owners; triage follows the bilingual issue and PR policy for mentions, reminders and handoffs.

以上五个标签用于确定每个 issue 和 PR 唯一的主责模块。Issue 在评论或描述中明确讨论跟进人，
充分讨论并接受、执行人同意接手后才能设置 Assignee；PR 的 assignee 指定跟进人，review request 指定评审人。
协作模块列在描述中。仅打标签不会通知 owner，分流时按中英文协作规则完成 `@`、提醒和交接。

## Module boundaries / 模块边界

| Module / 模块 | Scope and primary paths / 职责与主要路径 |
| --- | --- |
| Knowledge base / 知识库 | Document import, processing, retrieval and reading; plugin-owned business storage. 文档导入、处理、检索、阅读与插件业务存储。`plugins/knowledge-base/`, `frontend/knowledge-base/` |
| Gateway / 网关 | Model protocols, forwarding, context injection, capture and execution of Core verdicts. 模型协议、转发、上下文注入、采集及 Core 裁决执行。`gateway/` |
| Core / 核心服务 | Memory, context preparation, authorization, public persistence/migrations, APIs, SDK, plugin/Source frameworks and shared service operations. 记忆、上下文准备、授权、公共存储与迁移、API、SDK、插件与 Source 框架及公共服务运行。`src/powercontext/`, `openapi/`, `src/powercontext_service_bootstrap/` |
| Desktop / 桌面端 | Desktop interaction, local service integration, installation, upgrades and platform adaptation. 桌面交互、本机服务集成、安装升级和平台适配。`desktop/` |
| pc-mate / 社区机器人 | A community bot using PC services for Feishu group answers, GitHub follow-up, and verified Experience/Skill reuse. 使用 PC 服务答复飞书群咨询、跟进 GitHub 问题并沉淀和复用经验证的 Experience/Skill。Implementation paths are assigned with the first implementation PR. 实现路径随首个实现 PR 登记。 |

Specific module paths take precedence over shared paths. Integrations and their lifecycle helpers are coordinated by
Core unless an issue identifies another primary module. Shared CI, releases, deployment, website and community
operations are coordinated by existing Maintainers, with Core as the issue's administrative module when no more
specific module applies. Each feature module owns its tests, documentation and release validation, regardless of
where those files live. A module label identifies the primary coordinator, not exclusive review authority.

具体模块路径优先于公共路径。集成及生命周期辅助代码默认由 Core 协调，issue 可以指定更合适的主责模块。
公共 CI、发布、部署、网站和社区事务由现有 Maintainer 协调，没有更具体归属时以 Core 作为 issue 的管理归属。
各功能模块负责自身测试、文档和发布验证，不因文件所在目录改变责任。模块标签确定牵头方，不赋予排他评审权。

## Availability and permissions / 可用状态与权限

Record accepted appointments with GitHub handles, scope, approval links and active status. Record leave with dates
and a consenting delegate; personal reasons are not required. Status values are Unassigned, Proposed, Active, On leave and
Recruiting. Maintain permission scope in the appointment record, including review, merge and release permissions
separately. Only Maintainers may merge; only affected module owners may submit or cancel blocking reviews.
Update this register and `.github/CODEOWNERS` together when approved ownership changes affect code review.
CODEOWNERS follows the last matching path rule and does not itself grant permissions or assign issues. Preserve existing
owners until replacements have accepted. Record returns and departures by PR as well.

任命获批后登记 GitHub 账号、职责、批准链接和任职状态。请假登记日期及已接受代理的人员，无须说明私人原因。
状态包括待任命、待批准、在任、请假和招募中。任命记录分别说明 review、合并和发布权限。
只有 Maintainer 可以合并；只有受影响模块的 owner 可以发起或取消阻塞性 review。
获批的责任变更涉及代码评审时，同步更新本文件与 `.github/CODEOWNERS`。
CODEOWNERS 采用最后匹配路径规则，本身不授予权限，也不分配 issue；替代人员接受前保留现有责任人。
恢复任职和退出也通过 PR 登记。

## Review coordination / 评审协调

| Responsibility / 职责 | Members or contact / 成员或联系人 | Appointment / 任命记录 |
| --- | --- | --- |
| Review committee / Review 委员会 | | |

Until designated by the PMC, existing Maintainers coordinate reviews and escalate unresolved disputes to the PMC.
在 PMC 指定委员会前，由现有 Maintainer 协调评审，未解决争议提交 PMC。
