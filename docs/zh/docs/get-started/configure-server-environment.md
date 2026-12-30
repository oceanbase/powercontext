---
title: 配置 Server 环境
description: 通过显式环境文件生成、检查、校验并运行 PowerContext。
---

# 配置 Server 环境

用 `.env` 提供数据库连接、监听端口、凭据等部署设置，并为首次启动指定模型、后台调度等参数的初值。Server 将受管参数保存在主库中。初始化后，请通过 [Dashboard 或 CLI](../operate/configuration.md#管理-server-配置) 修改这些参数。

## 1. 生成文件

```bash
powercontext config init --output .env
```

命令默认打开中英文交互向导，按以下顺序完成配置：

- **向导语言**：首次使用依次读取 `LC_ALL`、`LC_MESSAGES`、`LANG` 与系统语言偏好（不支持时默认英语），也可显式传 `--language zh` / `--language en`；再次配置已有文件时会记住上次语言。
- **核心模块**：依次选择存储后端、使用场景、记忆能力、Dashboard 与访问方式，以及所选能力必需的模型连接。基础记忆无需模型 API；自动处理和语义检索需配置对应模型。已有文件可按模块修改。
- **Dashboard 与认证默认值**：首次本地配置默认关闭 Dashboard 和认证，远程场景默认启用认证。修改已有配置时，接受默认选项会保留原有设置。
- **Agent 与 Scope 绑定**：每次选择一个 Agent（可继续添加），分别选择默认 Scope、已有 Scope 或计划新建独立 Scope。独立 Scope 默认使用 `codex-<随机串>` 等标题，实际 `scope_id` 以 Server 创建后返回的不透明 ID 为准。
- **嵌入式 seekdb 依赖**：选择 seekdb 且缺少依赖时，向导征得同意后会在后台增量安装，失败时输出手动安装命令。
- **输出范围**：保存前会展示摘要供核对。向导只生成 `.env` 和后续操作说明，不自动启动 Server、安装插件或迁移数据库。

如需生成无模型的基础模板，使用模板模式：

```bash
powercontext config init --template --output .env
```

> [!NOTE]
> 模板模式覆盖已有文件需加 `--force`（若会移除推理设置或凭据，还需额外确认）；两种模式替换文件前都会自动备份。macOS 和 Linux 下生成的文件与备份均为 `0600` 权限，请通过向导隐藏输入、环境变量或密钥管理器提供凭据，不要传入命令行参数。Windows 支持为 `experimental`，用于个人服务前请按[部署 Server](../operate/deploy-server.md)收紧文件 ACL。

### 本地 Dashboard 与可选认证

首次本地配置开启 Dashboard 时，向导默认不启用认证（不生成 Server Token，浏览器、HTTP API 和 MCP 均可直连）：

```dotenv
POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1
POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true
POWERCONTEXT_SERVER_ACCESS_MODE=disabled
```

- **启用认证**：在向导中开启访问认证后，向导自动生成 token 并为所选 Agent 写入凭据；手动配置时设置 `POWERCONTEXT_SERVER_ACCESS_MODE=enforced` 与 `POWERCONTEXT_SERVER_AUTH_TOKEN`。
- **共用与保留**：Dashboard、HTTP API 和 MCP 共用同一认证设置；远程场景默认启用认证；修改已有认证配置时保留原 token 和访问模式。

### 选择或修改 Web / Server 端口

Dashboard、HTTP API 和 MCP 共用同一个 Server 监听端口，没有独立的 Dashboard 端口。

- **首次设置端口**：在向导本地场景的 **Dashboard 与访问** 中输入端口（如 `18000`，允许 `1–65535`）。向导首次建议 `17429`，运行时与 `--template` 默认仍为 `8000`。
- **端口冲突探测**：向导会探测本机端口是否被占用。若选择继续使用被占端口，须在启动 Server 前手动停止占用进程（探测不预留端口，也不检测远端 SSH 转发端口）。
- **修改已有端口**：重新运行向导并选择 **只修改指定模块 → Dashboard 与访问**，修改后选择 **查看并保存**（保存为 `POWERCONTEXT_SERVER_HTTP_PORT`）。修改端口后请同步更新已有 Agent 连接。
- **重启生效**：保存 `.env` 不会热重载进程；请先停止运行中的 Server，再执行 `powercontext server run --env-file .env`。例如设为 `18000` 后，Dashboard 位于 `http://127.0.0.1:18000/`，MCP 位于 `http://127.0.0.1:18000/mcp`（CLI 参数与进程环境变量优先于文件）。
- **远程与 SSH 转发**：远程访问时公开 HTTPS URL 与内部监听端口相互独立；使用 SSH 转发时分别指定 Server 端口和本地转发端口，再执行向导生成的隧道命令。

### 为另一个 Agent 安装相同连接

`powercontext setup` 会为每个 Agent 统一解析连接地址，供插件、MCP 配置和按 URL 绑定的凭据共用（默认读取当前目录 `.env`，也可显式传 `--env-file`，读取过程不执行文件中的命令）：

```bash
powercontext setup --env-file .env codex
powercontext setup --env-file .env pi
```

- **参数位置与冲突检查**：`--env-file` 必须放在 Agent 名称之前。安装时会检查地址是否与已有 Agent 配置冲突，不静默覆盖；无客户端地址时使用公开 URL 或根据 `POWERCONTEXT_SERVER_HTTP_PORT` 生成本地地址。
- **显式覆盖与重启**：存在冲突时可显式传入 `--server-url`（如 `powercontext setup --env-file .env codex --server-url http://127.0.0.1:18000`），并清理进程环境中冲突的 URL 变量。Hermes 和 OpenClaw 仍沿用各自原生认证配置；修改连接后请重启对应 Agent。

## 2. 检查并校验

```bash
powercontext config show --env-file .env
powercontext config validate --env-file .env
```

这两条命令只检查文件。`config show` 隐藏已识别的凭据。`config validate` 校验 Server 设置，并在配置推理模型或相关 Runtime 功能时校验 Runtime 组装。要查看 Server 已保存的值，请在启动后使用 `powercontext config show --live`。

## 3. 使用同一份配置启动

```bash
powercontext server run
```

`server run` 自动加载当前目录的 `.env`（可用 `--env-file <path>` 指定其他文件，或 `--no-env-file` 跳过文件）。部署设置和首次初始化的参数按 CLI 参数 > 进程环境变量 > 环境文件 > 默认值的顺序取值。对已初始化的受管参数，修改 `.env` 后重启也会沿用主库中的值。命令启动时会打印实际加载文件的绝对路径，不输出凭据。

保持 Server 运行，在另一终端加载客户端配置并检查状态：

```bash
set -a
. ./.env
set +a
powercontext ready
powercontext capabilities
powercontext config show --live --name memory_max_workers
```

该步骤为检查命令注入客户端地址与可选 Server Token。接下来按 `.env.next-steps.md` 创建 Scope、安装插件，并按[快速开始](quickstart.md)验收真实记忆。全部变量与默认值见[配置](../operate/configuration.md)。
