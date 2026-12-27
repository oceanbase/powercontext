# Module maintenance / 模块维护

This is the authoritative register for module ownership. Appointments and permissions follow
[GOVERNANCE.md](GOVERNANCE.md). Daily handling follows the
[issue and PR policy](docs/en/development/issue-pr-policy.md)
([中文](docs/zh/development/issue-pr-policy.md)).

本文件是模块维护责任的统一登记入口。任命和权限遵循 [GOVERNANCE.md](GOVERNANCE.md)，
日常协作遵循 [Issue 与 PR 协作规则](docs/zh/development/issue-pr-policy.md)
（[English](docs/en/development/issue-pr-policy.md)）。

## Ownership register / 维护名单

Each module has owners serving as Active Committers, with equal responsibilities and authority in requirements,
technical decisions and review. OceanBase community coordination and fallback are recorded separately and confer
no additional technical decision authority. Merging
[PR #2942](https://github.com/oceanbase/powercontext/pull/2942) into `master` constitutes approval of the governance
rules and the initial appointments in this roster; later appointments follow [GOVERNANCE.md](GOVERNANCE.md).
OceanBase community fallback contacts for all modules are @frf12 and @hidb4ai.

每个模块的 owner 均为 Active Committer，在需求讨论、技术判断和 review 上权责平等。
OceanBase 社区协调和兜底责任单独列明，不赋予额外的技术决策权。
[PR #2942](https://github.com/oceanbase/powercontext/pull/2942) 合并到 `master` 即通过治理规则及本名单的首批任命决议，
后续任命遵循 [GOVERNANCE.md](GOVERNANCE.md)。各模块的 OceanBase 社区兜底负责人统一为 @frf12 和 @hidb4ai。

| Module / 模块 | Label / 标签 | Module owners / 模块 Owner | OceanBase community fallback / OceanBase 社区兜底负责人 |
| --- | --- | --- | --- |
| Knowledge base / 知识库 | `module:knowledge-base` | [@Zxf-xufeng](https://github.com/Zxf-xufeng), [@Alanxtl](https://github.com/Alanxtl) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) |
| Gateway / 网关 | `module:gateway` | [@frf12](https://github.com/frf12), [@happy-v587](https://github.com/happy-v587), [@NeverENG](https://github.com/NeverENG) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) |
| Core / 核心服务 | `module:core` | [@hidb4ai](https://github.com/hidb4ai), [@frf12](https://github.com/frf12), [@Fengzdadi](https://github.com/Fengzdadi), [@beatenevo](https://github.com/beatenevo) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) |
| Desktop / 桌面端 | `module:desktop` | [@PsiACE](https://github.com/PsiACE), [@knqiufan](https://github.com/knqiufan) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) |
| CLI / 命令行 | `module:cli` | [@Junkrat77](https://github.com/Junkrat77), [@AsperforMias](https://github.com/AsperforMias) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) |
| pc-mate / 社区机器人 | `module:pc-mate` | [@hidb4ai](https://github.com/hidb4ai), [@AlexStocks](https://github.com/AlexStocks) | [@frf12](https://github.com/frf12), [@hidb4ai](https://github.com/hidb4ai) |

Name one owner to lead follow-up on each issue or PR; other owners support discussion, review and coverage.
The module team provides the required response within the deadline. Naming a lead neither creates another primary
module nor resets the clock. OceanBase community fallback contacts coordinate coverage when the team is unavailable.

每个 issue 或 PR 明确一位 owner 主责跟进，其他 owner 协助讨论、评审和补位。
模块团队共同保证在既定时限内完成实质回应；指定跟进人不增加主责模块，也不重置计时。
团队无人可接手时，由 OceanBase 社区兜底负责人协调补位。

Issues use one primary module label. PRs use one to three module labels for the modules affected by their changes;
the description or linked issue identifies one primary coordinator. Name issue discussion contacts in
comments or descriptions; set an issue Assignee only after sufficient discussion, acceptance and the implementer
agrees. PR assignees identify follow-up contacts; review requests identify reviewers. Collaborating modules are listed in the description. Label application alone does
not notify owners; triage follows the bilingual issue and PR policy for mentions, reminders and handoffs.

Issue 使用一个主责模块标签；PR 根据实际改动使用 1 至 3 个模块标签，并在描述或关联 issue 中明确一位主责协调人。Issue 在评论或描述中明确讨论跟进人，
充分讨论并接受、执行人同意接手后才能设置 Assignee；PR 的 assignee 指定跟进人，review request 指定评审人。
协作模块列在描述中。仅打标签不会通知 owner，分流时按中英文协作规则完成 `@`、提醒和交接。

## Module boundaries / 模块边界

| Module / 模块 | Scope and primary paths / 职责与主要路径 |
| --- | --- |
| Knowledge base / 知识库 | Document import, processing, retrieval and reading; plugin-owned business storage. 文档导入、处理、检索、阅读与插件业务存储。`plugins/knowledge-base/`, `frontend/knowledge-base/` |
| Gateway / 网关 | Model protocols, forwarding, context injection, capture and execution of Core verdicts. 模型协议、转发、上下文注入、采集及 Core 裁决执行。`gateway/` |
| Core / 核心服务 | Memory, context preparation, authorization, public persistence/migrations, APIs, SDK, plugin/Source frameworks and shared service operations. 记忆、上下文准备、授权、公共存储与迁移、API、SDK、插件与 Source 框架及公共服务运行。`src/` |
| Desktop / 桌面端 | Desktop interaction, local service integration, installation, upgrades and platform adaptation. 桌面交互、本机服务集成、安装升级和平台适配。`desktop/` |
| CLI / 命令行 | Command-line interaction, configuration and service control; packaging, distribution, installation and upgrades of the CLI. 命令行交互、配置与服务启停管理，以及 CLI 的打包分发、安装与升级。`src/powercontext/cli/`, `website/public/install*` |
| pc-mate / 社区机器人 | A community bot using PC services for Feishu group answers, GitHub follow-up, and verified Experience/Skill reuse. 使用 PC 服务答复飞书群咨询、跟进 GitHub 问题并沉淀和复用经验证的 Experience/Skill。`pc-mate/` |

Core labels apply only to PRs that change files under `src/` outside `src/powercontext/cli/`. Other module labels
follow their actual scope.
Use `module:other` when no specific module label applies, including standalone website, CI, governance or integration
work outside `src/` that does not belong to another module. This is a fallback category, not another owner team;
existing Maintainers and path owners coordinate it. Do not add it merely because a module PR also touches shared files.
Each feature module owns its tests, documentation and release validation. Module labels do not grant exclusive review authority.

只有修改 `src/` 下文件（`src/powercontext/cli/` 除外）的 PR 才使用 `module:core`，其他模块按实际职责标注。
无法归入具体模块的改动使用 `module:other`，例如独立的网站、CI、治理事务，或未涉及 `src/` 且不属于其他模块的集成改动。
这是兜底分类，不新增 owner 团队，由现有 Maintainer 和原路径负责人协调。
已有明确模块的 PR 不因同时修改公共文件而额外添加 `module:other`。
各功能模块负责自身测试、文档和发布验证，模块标签不赋予排他评审权。

## Handoffs and permissions / 交接与权限

Maintain GitHub handles, responsibilities and handoffs through PRs. For leave, record dates and a consenting delegate
in a linked issue or PR; personal reasons are not required. Record review, merge and release permissions separately.
Only Maintainers may merge; only affected module owners may submit or cancel blocking reviews.
Update this register and `.github/CODEOWNERS` together when ownership changes affect code review.
CODEOWNERS follows the last matching path rule and does not itself grant permissions or assign issues.
Repository administrators apply the permissions approved by the decision. Record returns and departures by PR as well.

通过 PR 维护 GitHub 账号、职责和交接安排。请假时在关联 issue 或 PR 中登记日期及已接受代理的人员，
无须说明私人原因。分别记录 review、合并和发布权限。
只有 Maintainer 可以合并；只有受影响模块的 owner 可以发起或取消阻塞性 review。
责任变更涉及代码评审时，同步更新本文件与 `.github/CODEOWNERS`。
CODEOWNERS 采用最后匹配路径规则，本身不授予权限，也不分配 issue；仓库管理员按决议落实权限配置。
恢复任职和退出也通过 PR 登记。

## Review coordination / 评审协调

Until designated by the PMC, existing Maintainers coordinate reviews and escalate unresolved disputes to the PMC.
在 PMC 指定委员会前，由现有 Maintainer 协调评审，未解决争议提交 PMC。
