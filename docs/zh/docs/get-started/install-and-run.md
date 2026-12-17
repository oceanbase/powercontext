---
title: 安装和运行
description: 安装最新稳定版 PowerContext，并运行本地 Server。
---

# 安装和运行

本页说明如何安装 PowerContext 并运行本地或个人 Server。首次连接 Agent 时，按[快速开始](quickstart.md)操作；连接已有远程 Server 时，见[远程连接指南](../operate/connect-remote-server.md)。

## 平台支持

| 平台 | 状态 |
| --- | --- |
| macOS、Linux | 支持 |
| Windows | `experimental` |

Windows 的 CLI、Server 和个人服务支持为试验性，且嵌入式 seekDB 不支持 Windows。下文 Bash 示例需在 Bash 环境中执行。

## 使用推荐安装脚本

脚本在独立的 `uv tool` 环境中安装 CLI 和本地 Server，优先复用兼容的 Python 和 `uv`，缺少时在用户目录自动补齐，无需管理员权限。

- **前置要求**：macOS / Linux 需要 Bash 和 `curl`（或 `wget`）；Windows 需要 PowerShell 5.1 或更新版本。

```bash tab="macOS / Linux"
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash
```

```powershell tab="Windows"
powershell -ExecutionPolicy Bypass -c "& ([scriptblock]::Create((irm https://powercontext.oceanbase.io/install.ps1)))"
```

使用 `wget` 时，执行 `wget -qO- https://powercontext.oceanbase.io/install.sh | bash`。

> [!TIP]
> 安装完成后，先执行脚本打印的 `PATH` 命令，再在终端使用 `powercontext` 或启动 Agent。脚本不会修改 shell 启动文件或 Windows 持久 `PATH`。

默认安装最新稳定版及本地 Server 依赖；只连接远程 Server 时可传入 `--profile client`，再按[远程连接指南](../operate/connect-remote-server.md)配置。

### 同时安装 Gateway（可选）

传入 `--gateway` 可同时安装与 CLI 版本一致的 [Gateway](../operate/install-gateway.md)：

```bash
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --gateway
```

- **适用范围**：仅限本地 Server 安装（`--profile local`），需 Linux glibc 2.28+ 或 macOS 15+；Windows 安装脚本不提供该选项。
- **校验与落位**：脚本先校验平台，再从对应 GitHub Release 下载压缩包，核验 SHA256 与 `pc-gateway --version` 后放入 `powercontext` 同目录。该步骤仅安装二进制，不自动配置或启动 Gateway。

## 配置并安装个人服务

在 macOS 或 Linux 上运行配置向导：

```bash
powercontext config init --output .env
```

在向导中选择本机使用与 loopback 绑定并保存 `.env`（Linux 需可用的 `systemd --user`；Windows 服务配置见[部署 Server](../operate/deploy-server.md)）。

校验配置并注册个人后台服务：

```bash
powercontext config validate --env-file .env
powercontext service install --env-file .env
powercontext service status
```

服务会在终端关闭后继续运行。加载客户端环境并检查连接：

```bash
set -a
. ./.env
set +a
powercontext ready
powercontext capabilities
```

修改 `.env`（含写入 Scope ID）后，需重新运行 `powercontext service install --env-file .env` 并重新加载环境。

开发、排障或缺少原生服务管理器时，改用[前台运行](#运行本地-server)。Scope 创建与记忆验收见[快速开始](quickstart.md)。

要在已有 Server 上启用可选的知识库插件，请按[在现有 Server 上启用](../workflows/knowledge-base.md#在现有-server-上启用)操作。插件采用复制安装，不包含在默认安装中；该节涵盖版本匹配、环境准备、加载验证和第一次检索。

## 安装 Agent 集成

先安装目标 Agent 自身的 CLI，再安装与当前 PowerContext 版本匹配的集成（以 Codex 为例）：

```bash
powercontext setup codex --ref "powercontext-v$(powercontext --version)"
```

需要交互选择宿主时，运行 `powercontext setup --ref "powercontext-v$(powercontext --version)"`，再按对应[集成指南](../integrations/index.md)检查连接并启用 Hook。

也可以在安装脚本中同步配置宿主集成：

- **`--host <agent>`**：安装时同步接入指定宿主，可重复传入多个（需安装 Git 与对应宿主前置依赖）。
- **`--env-file <PATH>`**：将已有连接文件传给 `setup`。
- **`--no-hosts`**：显式跳过宿主集成（不能与 `--host` 同用）。宿主支持范围见[能力矩阵](../integrations/capabilities.md)。

## 选择脚本安装版本

不传 `--version` 时默认安装或升级到兼容的最新稳定版（等同于 `--version latest`，排除预发布版）。固定版本时传入版本号，例如安装 PowerContext 1.6.3：

```bash tab="macOS / Linux"
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --version 1.6.3
```

```powershell tab="Windows"
irm https://powercontext.oceanbase.io/install.ps1 -OutFile install.ps1
powershell -ExecutionPolicy Bypass -File .\install.ps1 --version 1.6.3
```

也可指定预发布版（如 `1.3.0rc1`）。若所选索引缺少目标版本，安装会中止并保留原有工具；镜像站同步可能有延迟。

## 下载失败时使用镜像

使用 `--region cn` 切换至中国区域镜像：

```bash tab="macOS / Linux"
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --region cn
```

```powershell tab="Windows"
irm https://powercontext.oceanbase.io/install.ps1 -OutFile install.ps1
powershell -ExecutionPolicy Bypass -File .\install.ps1 --region cn
```

`--region auto|cn|global` 优先于 `POWERCONTEXT_INSTALL_REGION`。未指定时按时区和 locale 自动判断，默认使用全球源（可用 `--region global` 强制指定）。

各组件来源相互独立，更换包索引不会改变 Python 或 `uv` 的下载地址：

| 下载内容 | 显式设置 | 中国区域自动源 | 全球源 |
| --- | --- | --- | --- |
| PowerContext 和 Python 包 | `--index-url URL`、uv 索引变量或 `uv.toml` | 清华 PyPI 镜像 | PyPI |
| uv 安装器 | `POWERCONTEXT_UV_INSTALLER_URL` | USTC uv release 镜像 | Astral 安装器 |
| uv 二进制 | `UV_DOWNLOAD_URL` 或 `UV_INSTALLER_GITHUB_BASE_URL` | USTC uv release 镜像 | Astral release 渠道 |
| Python 发行版 | `UV_PYTHON_INSTALL_MIRROR` | NJU python-build-standalone 镜像 | uv 默认渠道 |

镜像选择与重试规则：

- **显式配置优先**：已有 `uv` 索引、`uv.toml` 或 Python 镜像配置优先于自动镜像；`--index-url` 更改默认包索引，私有索引凭据走 `uv` 认证（不读取 `PIP_INDEX_URL` / `PIP_EXTRA_INDEX_URL`）。支持 `UV_ASTRAL_MIRROR_URL` 的 `uv` 版本会接收该变量。
- **失败切换**：自动镜像不可达时可改用官方源；若镜像可达但缺少请求版本，会直接报错。可改用 `--region global` 或显式索引重试。
- **自动重试**：macOS 和 Linux 下 `curl` 遇到超时、拒绝连接或临时 HTTP 错误时，最多重试 3 次，每次建连（包括 DNS、TCP 和 TLS）上限 15 秒。下载 uv 安装脚本时，如果 `curl` 报告 TLS 连接错误（退出码 35），引导脚本可在 120 秒的重试窗口内从同一 URL 额外下载一次。证书校验始终开启，已启动的安装器不会重新执行。

## 安装失败后恢复

| 失败情况 | 处理方式 |
| --- | --- |
| Python 或 uv 下载失败 | 检查上表中的下载设置，重新运行安装器 |
| 包解析或下载失败 | 检查所选索引和请求版本后重试 |
| 包已安装，但命令验证失败 | 检查报错命令，使用已知可用的 `--version` 重试；旧可执行文件可能已经被替换 |
| Agent 集成安装失败 | 保留已安装的 PowerContext，使用错误提示中的发行 tag 重试 `powercontext setup` |

- **离线重装**：仅在本地已有 `uv`、兼容 Python 和全部依赖缓存时，才设置 `UV_OFFLINE=1`。
- **自定义安装目录**：通过 `UV_INSTALL_DIR` 指定 `uv` 安装目录，通过 `UV_TOOL_BIN_DIR` 指定 `powercontext` 命令目录。

## 使用 uv 手动安装

已有 Python 3.11+、Git 和 [`uv`](https://docs.astral.sh/uv/) 时，可直接安装或升级最新稳定版并接入 Agent：

```bash
uv tool install --upgrade --force "powercontext[cli,server]"
powercontext setup codex --ref "powercontext-v$(powercontext --version)"
```

### 选择版本

固定版本时需确保包与 Agent 集成一致。以 PowerContext 1.6.3 为例：Python 包版本为 `1.6.3`，对应 Git tag 为 `powercontext-v1.6.3`：

```bash
uv tool install --force "powercontext[cli,server]==1.6.3"
powercontext setup codex --ref powercontext-v1.6.3
```

宿主支持范围和维护状态见[能力矩阵](../integrations/capabilities.md)。

### 从源码安装与角色选择

从 PyPI 安装最新稳定版：

```bash
uv tool install --upgrade --force "powercontext[cli,server]"
```

从源码安装固定版本（以 PowerContext 1.6.3 为例）：

```bash
uv tool install --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@powercontext-v1.6.3"
```

- **角色按需选择**：仅连接远程 Server 时安装 `cli` extra 即可使用 `setup`、`doctor` 和远程内容命令；运行本地 Server 或使用 `service` 命令还需 `server` extra。缺少依赖时，CLI 会提示缺失模块。
- **Git 安装细节**：该命令不保留本地仓库副本，沿用本机 Git 凭据与 SSH 设置（需要 SSH 时替换为 SSH URL）。传入 `--force` 可刷新目标 ref 的最新 commit；替换 `@` 后的 ref 可安装其他分支或 tag（`master` 可能含未发布改动）。

## 运行本地 Server

开发、排障或临时使用时可前台运行 Server（同地址已有个人服务时需先停止）：

```bash
powercontext server run
```

未提供环境变量或环境文件时，默认行为如下：

- 监听 `127.0.0.1:8000`，并在 `/mcp` 启用 Streamable HTTP MCP；
- 创建默认 Scope 并在用户数据目录初始化持久化 SQLite 数据库；
- 无需推理服务即可执行显式 Memory 操作；按 `Ctrl-C` 正常关闭，再次启动复用同一数据库。

### 启用本地 Dashboard（可选）

Dashboard 是默认关闭的本地内容查看器，无需单独安装前端或配置模型。本地免 token 启用时在环境文件中写入：

```dotenv
POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1
POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true
POWERCONTEXT_SERVER_ACCESS_MODE=disabled
```

需要认证时，设置 `POWERCONTEXT_SERVER_ACCESS_MODE=enforced` 与长随机 `POWERCONTEXT_SERVER_AUTH_TOKEN`（或在[向导](configure-server-environment.md#本地-dashboard-与可选认证)中开启）。

校验并启动：

```bash
chmod 600 /path/to/powercontext.env
powercontext config validate --env-file /path/to/powercontext.env
powercontext server run --env-file /path/to/powercontext.env
```

启动后访问 `http://127.0.0.1:8000/dashboard/home`（更改端口时替换为实际端口）：

- **访问与认证**：未启用认证可直接进入；启用后使用 Server Token 登录，已连接的 Agent 亦需配置同一 token。CLI 不自动读取目录中的 `.env` 文件。
- **查看内容**：首次进入选中默认 Scope，无数据时显示空状态。通过 Agent 或 API 写入记忆后刷新即可查看（Dashboard 与 Agent 须连接同一 Server 和 Scope）。页面只负责查看与导出，不采集会话、不运行生成，也不批准候选。
- **画像与交接导出**：在**画像**页通过**版本历史**核对修订来源（只读，不改变当前画像）；在**交接**页点击**导出 Markdown** 下载精确版本正文、遗漏和引用。

> [!NOTE]
> 启用认证时，所有 token 持有者共享同一身份。多成员 RBAC 部署应保持 Dashboard 关闭，改由 API、MCP 或宿主集成访问。详见[部署 Server](../operate/deploy-server.md)。

如需启用模型抽取或向量搜索，请继续阅读[启用提取与向量搜索](configure-models.md)。

## 使用嵌入式 seekDB

在提供兼容 `pylibseekdb` wheel 的 Linux 和 macOS 上可使用嵌入式 seekDB（Windows 不支持）。安装时加入 `seekdb` extra：

```bash
uv tool install --force "powercontext[cli,server,seekdb]==1.6.3"
```

从 SQLite 切换时，先移除 `POWERCONTEXT_SERVER_DATABASE_URL`（seekDB 不接受 SQLAlchemy URL），再指定后端启动：

```bash
unset POWERCONTEXT_SERVER_DATABASE_URL
export POWERCONTEXT_SERVER_DATABASE_KIND=seekdb
powercontext server run
```

- **环境文件加载**：当前目录存在 `.env` 时 `server run` 会自动加载，可通过 shell 环境变量覆盖，或用 `--env-file <path>` / `--no-env-file` 显式控制（进程管理器和容器建议显式传参）。
- **库名与数据目录**：默认使用专用数据库 `powercontext`（自动创建缺失库并初始化表），可通过 `POWERCONTEXT_SERVER_DATABASE_DATABASE` 指定其他库名（不允许含反引号）。数据默认存于用户数据目录的 `seekdb` 子目录（设置 `POWERCONTEXT_HOME` 时为 `$POWERCONTEXT_HOME/seekdb`），仅需自定义位置时设置 `POWERCONTEXT_SERVER_DATABASE_PATH`。

在另一终端确认就绪状态：

```bash
powercontext doctor
powercontext ready
powercontext capabilities
```

### 已有 seekDB 部署

升级前先备份 seekDB 实例和配置，再显式指定保留旧库 `test`：

```bash
export POWERCONTEXT_SERVER_DATABASE_KIND=seekdb
export POWERCONTEXT_SERVER_DATABASE_DATABASE=test
powercontext server run
```

请保持原有的 `POWERCONTEXT_SERVER_DATABASE_PATH` 或 `POWERCONTEXT_HOME`（实例目录与库名相互独立，修改任一项都会指向不同数据）。若未显式指定库名且 `test` 中已存在 `pc_` 前缀表，启动会中止并要求选择库名，不会自动迁移或删除旧库。

<details><summary>展开查看从 test 库迁移到新库的步骤</summary>

1. 保持使用 `test` 并完成完整备份，验证当前引擎版本的导出与导入流程。
2. 停止源库全部写入进程，准备目标库，导出并导入结构与数据。
3. 校验身份与关联关系，重建并查询目标库 Code 索引（代码图引用绑定了实例与数据库，不能仅复制关系表）。
4. 通过 PowerContext 验证读取结果；切换后保持旧库停写，记录实例路径、库名、备份位置、切换时间与校验结果，确认所有部署不再访问旧库后再清理。

</details>

## 使用 OceanBase

连接已有 OceanBase **MySQL 兼容模式的用户租户**（PowerContext 不负责创建实例、租户或账户）：

```bash
export POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase
# 凭据应保存在密钥管理服务或受保护的环境文件中。
export POWERCONTEXT_SERVER_DATABASE_URL='mysql+aoceanbase://user%40tenant:encoded-password@host:2881/?charset=utf8mb4'
```

- **URL 格式**：使用 `mysql+aoceanbase` 驱动、显式端口与 `charset=utf8mb4`，用户名和密码中的保留字符需百分号编码（如 `user@tenant` 写为 `user%40tenant`）。
- **库名规则**：省略路径时默认使用 `powercontext`；自定义库名放在 URL 路径中（如 `/team_context?charset=utf8mb4`，不支持 `db`/`database` 查询参数）。库名支持 1～64 个 BMP 字符，禁止控制字符、斜杠、反斜杠、点、反引号、首尾空白及系统库名。

### 建库与表结构初始化

首次部署完整 Server 时，先在**同一租户**中手动建库并向应用账户授权：

```sql
CREATE DATABASE IF NOT EXISTS `powercontext` CHARACTER SET utf8mb4;
```

- **完整 Server 部署**：建库后按[数据库迁移](../operate/database-migrations.md)对登记的 Server bundle 执行 `plan`、`apply` 和 `verify`，确认数据库就绪再运行 `powercontext server run`（Server 启动仅检查就绪，不自动建表或升级表结构）。
- **Python SDK 初始化**：优先直接连接目标库；仅当收到明确的“数据库不存在”错误时，才尝试执行 `CREATE DATABASE IF NOT EXISTS` 并建表。认证或网络错误不会触发建库或切库。

### OceanSeek

OceanSeek 使用同一 `oceanbase` kind 和 `mysql+aoceanbase://` URL 格式，不是单独的存储 kind。已验证支持从
**OceanSeek 4.6.3.0**（`SELECT VERSION()` 报告 `OceanSeek-v4.6.3.0`）的 **MySQL 兼容模式用户租户**
（`ob_compatibility_mode = MYSQL`）开始。

- **应用与迁移权限**：为部署账户授予目标数据库上的 DDL/DML 权限（`SELECT`、`INSERT`、`UPDATE`、`DELETE`、
  `CREATE`、`ALTER`、`INDEX`、`DROP`），以及用于维护身份校验的 `effective_tenant_id()`、
  `oceanbase.GV$OB_PARAMETERS` 和 `oceanbase.DBA_OB_TENANTS` 读取权限。
- **Fork 备份权限与限制**：`ForkBackupProvider` 识别 OceanSeek `4.6.3+`，并检查 `SHOW GRANTS` 直接权限
  （`FORK DATABASE` 需 `*.*` 或 `` `<database>`.* `` 上的 `SELECT` 与 `*.*` 上的 `CREATE`；`FORK TABLE` 需 `*.*` 或
  `` `<database>`.* `` 上的 `SELECT` 和 `CREATE`）、MySQL 租户模式以及 `BASE TABLE` 对象覆盖。Fork 保留的是同实例快照
  而非独立容灾，保留对象和后续写入会占用额外空间；在发行版验收证据覆盖目标表结构与升级路径前，自动备份
  `--backup auto` 保持禁用（需要备份的已填充数据库返回 `backup_unsupported`，空库全新初始化返回 `not_required`）。
  OceanSeek `4.6.3.0` 上普通表和仅含全文索引的表支持 `FORK TABLE` 与 `FORK DATABASE`，但包含 HNSW 向量索引的表执行
  这两项操作都会报 `1235` 错误（因此启用向量索引的 PowerContext 数据库也无法使用整库 Fork）。启用向量的部署在迁移时请使用
  `--backup manual`（或在适用时使用 `--backup skip`）。
- **完整 Server 部署**：先创建目标数据库，并在启动 `powercontext server run` 前显式运行带
  `--evidence-dir <path>` 和 `--lock-coordination single-host` 的 `powercontext server db-migrate` 命令。

### 独立 seekdb 服务器

独立 seekdb 服务器复用 `oceanbase` kind 与 `mysql+aoceanbase://` URL（无需 `pylibseekdb` 或本地引擎目录）。

当 `ob_compatibility_mode` 缺失或为空且 `VERSION()` 含 `-OceanBase seekdb-` 时，维护命令自动识别为独立 seekdb。

- **预先建库与显式迁移**：所选数据库须预先存在，使用 `db-migrate` 带 `--evidence-dir <path>` 和 `--lock-coordination single-host` 确认就绪后再运行 `powercontext server run`。
- **只读巡检边界**：`OceanBaseProfile.open()` 可按需建库，`open_existing()` 与 `attach()` 只连已有库。只读巡检（`plan`、`verify` 等）不创建缺失库或目录；seekDB 只读巡检要求实例目录已初始化，路径缺失或目录为空时直接报错。

## 验证安装

```bash
powercontext doctor
powercontext ready
powercontext capabilities
```

- **`powercontext doctor`**：检查已安装包、Server 存活与就绪状态，不要求先安装 Agent 集成。
- **`powercontext ready`**：检查数据库和所有已配置的推理服务（Runtime 或数据库故障返回 `not_ready`；推理服务故障返回 `degraded`，不影响数据库操作）。
- **`powercontext capabilities`**：查看当前运行服务的已启用能力。故障排查见[排查问题](../operate/troubleshoot.md)，长期运行或远程部署见[部署 Server](../operate/deploy-server.md)。

## 更新或替换安装

<!-- upgrade-support:start -->
数据库升级支持以通过完整 Server 验收的来源版本、目标产物、后端和配置组合为准。
<!-- upgrade-support:end -->

升级已有部署前，请确认当前版本和后端已有对应的升级路径，或先在独立环境、数据库和端口试用新版：

- **完成全量数据库迁移**：单纯替换程序包不会迁移数据库。升级已有数据库需按[数据库迁移](../operate/database-migrations.md)执行全量迁移，并确认 `state=ready` 与 `server_ready=true`（[Artifact 处理迁移](../operate/artifact-processing-migration.md)和 [Atomic Memory 迁移](../operate/atomic-memory-migration.md)仅覆盖各自局部数据，升级矩阵详见[准备发布](../../development/releasing.md)）。
- **检查 Dream 与 Candidate 路由**：升级前请先查看 [Dream 协调升级要求](../workflows/review-dream-revisions.md#协调升级)。新版将 `/v1/artifact-candidates/*` 统一替换为 `/v1/candidates/*`，Dream 客户端需升级到契约 2，并在排空未完成任务后执行显式迁移。
- **同步升级客户端与 CLI**：包含[上下文复用与最终准入](../operate/context-protection.md)的 Server 会在 `/v1/capabilities` 中返回 `context_protection` 字段（关闭保护开关时同样返回），旧版 Python SDK 的 `get_capabilities()` 与 CLI 会因未知字段而失败。升级 Server 时，请同步将连接的 Python SDK 和 CLI 升级到匹配的发布版本或 Git ref。

安装 1.6.3 到独立环境以试用新建部署：

```bash
uv venv /path/to/powercontext-preview
uv pip install --python /path/to/powercontext-preview/bin/python "powercontext[cli,server]==1.6.3"
```

在独立环境安装其他 Git ref：

```bash
uv pip install --python /path/to/powercontext-preview/bin/python "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@<ref>"
```

连接新建部署的客户端及 Agent 集成应使用匹配的 ref。请保留原部署的数据库位置与配置，不要用原库测试新版启动（Windows 虚拟环境解释器位于 `Scripts/python.exe`）。

## 为 Python 项目安装角色

需要在应用中导入异步 Client SDK 时，将其添加到应用自身环境：

```bash
uv add "powercontext[client]==1.6.3"
```

| Extra | 用途 |
| --- | --- |
| `builtin` | 进程内 Python 组合（内置 SQLite / OceanBase） |
| `server` | 运行 PowerContext Server |
| `client` | Python 异步 HTTP Client SDK |
| `cli` | 基于 Server 的命令行工具 |

> [!NOTE]
> 安装在 `uv tool` 隔离环境中的 extra 无法被其他 Python 项目直接导入。
