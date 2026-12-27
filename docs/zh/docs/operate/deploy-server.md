---
title: 部署 Server
description: 使用持久化数据、健康检查、鉴权和安全网络边界运行 PowerContext。
---

# 部署 Server

本文面向自托管运维人员与平台工程师，说明如何以个人后台服务、Unix domain socket、Docker 容器或认证模式部署 PowerContext Server。远程客户端连接见[连接远程 Server](connect-remote-server.md)。

Windows 平台目前处于 `experimental` 支持阶段。`powercontext server run` 在前台运行；个人工作站可注册为用户后台服务，生产与团队环境建议运行在容器或系统服务管理器中。在同一个 OceanBase 数据库上运行多个 Server 进程，见[部署形态](configuration.md#部署形态)。

## 运行持久个人 Server

安装并启动当前用户后台服务（Linux 使用 `systemd --user` 并写入 user journal，macOS 使用 `LaunchAgent`，Windows 使用 `Task Scheduler`，后两者日志写入用户数据目录）：

```bash
powercontext service install
powercontext service status
```

`service status` 会返回精确的日志位置或查询命令。

### 配置与约束

- **仅限环回地址**：个人服务仅允许绑定环回地址，若将 `POWERCONTEXT_SERVER_HTTP_HOST` 设为非环回地址，`service install` 会直接拒绝。需要跨主机访问时，请改用容器/系统服务部署，或在同机前端架设反向代理。
- **Windows 登录自启**：未指定 `--start-on-login` 或 `--no-start-on-login` 时会交互询问（直接回车默认不启用）；非交互脚本请显式传入其中之一。
- **保护并指定环境文件**：

  ```bash
  chmod 600 /path/to/powercontext.env
  powercontext config validate --env-file /path/to/powercontext.env
  powercontext service install --env-file /path/to/powercontext.env
  ```

  在 Windows 上需先移除继承权限，仅授权当前用户、`SYSTEM` 与 `Administrators`（确保当前用户为文件所有者）：

  ```powershell
  icacls $env:USERPROFILE\powercontext.env /inheritance:r /grant:r "${env:USERNAME}:(F)" "SYSTEM:(F)" "Administrators:(F)"
  ```

- **凭据与升级维护**：启用 Bearer 鉴权后请直接从环境文件的 `POWERCONTEXT_SERVER_AUTH_TOKEN` 读取令牌（安装摘要不打印明文令牌；默认关闭鉴权且不自动生成）。服务定义仅记录环境文件绝对路径、文件身份元数据及 Windows 所有者 SID，不复制凭据或 shell 环境。升级版本或修改环境文件后，先运行 `service stop` 再使用同一 `--env-file` 重跑 `service install`（即使旧 Python 已删除也可更新注册，服务保持停止等待手动 `service start`；未完成的数据库迁移会阻止更新注册）。

卸载服务注册（保留数据库与日志）：

```bash
powercontext service uninstall
```

## 选择网络边界

Server 默认在无鉴权模式下监听 `127.0.0.1:8000`，仅适合本机客户端使用（无鉴权时切勿监听非环回地址）。对外提供访问时需满足以下要求：

1. 启用 Bearer 鉴权；
2. 将 Server 部署在负责终止 TLS 的反向代理或私有网络边界之后（内置 HTTP 服务不含 TLS 选项，HTTPS 须在外部终止）；
3. 通过 Secret Manager 或受保护的进程环境变量注入 Token；
4. 限制数据目录仅允许 Server 运维账号访问。

## 从已安装工具运行

按[安装和运行](../get-started/install-and-run.md)完成安装后，指定持久化数据目录启动服务（默认 SQLite 数据库与调度状态保存在 `POWERCONTEXT_HOME`，每次重启需保持环境变量一致）：

```bash
export POWERCONTEXT_HOME=/srv/powercontext
powercontext server run
```

当工作目录存在 `.env` 时，`server run` 会自动加载；托管部署建议显式传入 `--env-file` 或由服务管理器直接注入环境变量，避免依赖工作目录（进程环境变量优先级高于环境文件）：

```bash
powercontext config validate --env-file /etc/powercontext/powercontext.env
powercontext server run --env-file /etc/powercontext/powercontext.env
```

> [!WARNING]
> 环境文件可能包含供应商凭据或 Bearer Token，请限制仅运维账号可读。

- **配置模板与参数**：`config init` 生成不含模型的基础配置。完整推理配置见[启用提取与向量搜索](../get-started/configure-models.md)，全量参数见[配置选项](configuration.md)。
- **OpenBLAS 线程默认值**：`server run` 和启动的 Artifact Worker 默认将 OpenBLAS 限制为单线程；若进程环境或环境文件中显式设置了 `OPENBLAS_NUM_THREADS`（或 `OMP_NUM_THREADS` 等 OpenBLAS 支持的变量），则以显式设置为准。导入 SDK 不会修改宿主进程环境。
- **模型缺失提示**：未同时配置 generation 与 embedding 模型时，启动或安装输出会提示受影响的制品功能范围。

## 监听 Unix domain socket

在 Linux 和 macOS 上，同机代理或 Rust Gateway 可通过 Unix domain socket（UDS）访问 Core：

```bash
export POWERCONTEXT_SERVER_HTTP_UDS="$HOME/.pc-run/core.sock"
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN"
powercontext server run
```

也可通过 CLI 参数 `powercontext server run --uds /absolute/path/core.sock` 指定（优先于环境变量）。

- **监听切换**：启用 UDS 后不再创建 TCP listener 并忽略 `POWERCONTEXT_SERVER_HTTP_HOST`/`POWERCONTEXT_SERVER_HTTP_PORT`；同时传入 `--host`/`--port` 会报错。
- **角色支持**：支持 `all` 与 `api` 角色（`api` 仍依赖 OceanBase）；`background` 角色需监听 TCP，拒绝 UDS。

### 目录、权限与代理 HTTPS 头的约束

- **目录与路径要求**：socket 须为不含 `..` 或 `NUL` 的绝对路径，按文件系统编码不超过 103 字节（Windows 拒绝 UDS）。Server 以 `0700` 创建缺失父目录；若父目录已存在，须为有效用户所有的真实目录且同组/其他用户无权限（拒绝符号链接）。socket 权限为 `0600`，同机 Gateway 须以相同用户运行。
- **锁文件与崩溃恢复**：同目录 `core.sock.lock`（权限 `0600`）用于串行化启动并保留在磁盘上。正常退出仅清理本进程创建的 socket；崩溃重启时仅在 socket 身份匹配 lock 记录且连接探测确认失效后才回收（切勿删除 lock 文件）。
- **外部代理 HTTPS**：仅当同用户运行的可信代理终止 HTTPS 且作为唯一外部入口时，设置 `POWERCONTEXT_SERVER_HTTP_UDS_EXTERNAL_SCHEME=https`（仅接受 `http`/`https`，未开 UDS 时禁用）并保留原始 `Host` 头，使 Dashboard 正确校验 Origin 并设置 Secure Cookie（若代理同时转发外部明文 HTTP 则禁止开启）。即使设置 `FORWARDED_ALLOW_IPS=*`，Server 仍忽略 `X-Forwarded-Proto`/`X-Forwarded-For`；`POWERCONTEXT_SERVER_PUBLIC_URL` 仅声明地址，不决定协议校验逻辑。

### 测试与集成限制

通过 UDS 检查服务就绪与受保护接口：

```bash
curl --fail --unix-socket "$POWERCONTEXT_SERVER_HTTP_UDS" http://localhost/health/ready
curl --fail --unix-socket "$POWERCONTEXT_SERVER_HTTP_UDS" \
  --header "Authorization: Bearer ${POWERCONTEXT_DEPLOYMENT_TOKEN}" \
  http://localhost/v1/capabilities
```

Python Client 可传入 HTTPX 的 UDS transport（`http://localhost` 仅作路由标识，所有 API 路径、结构与 Bearer 鉴权规则保持不变）：

```python
import asyncio
import os

import httpx

from powercontext.client import PowerContextClient


async def main():
    transport = httpx.AsyncHTTPTransport(uds=os.environ["POWERCONTEXT_SERVER_HTTP_UDS"], retries=0)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as http:
        client = PowerContextClient(
            "http://localhost",
            token=os.environ["POWERCONTEXT_DEPLOYMENT_TOKEN"],
            http_client=http,
            trust_transport_security=True,
        )
        print((await client.get_capabilities()).model_dump_json())


asyncio.run(main())
```

- **仅支持 TCP 的组件**：个人 `service`、本机 `ops`、Desktop 本机管理与配置向导均拒绝 UDS 配置。
- **远程与宿主连接**：Core 运行在 UDS 时，Agent 宿主与 `powercontext source-agent --server` 须指向前端代理的 HTTP(S) URL；远端 Skill Receiver 仍要求 HTTPS 或环回对端。

同机组合部署时，Rust Gateway（`pc-gateway`）通过该 UDS 入口与 Core 通信；预编译安装步骤参见[安装 Gateway](install-gateway.md)（Core 仍需独立安装与配置）。

### 网关认证边界

| 凭据 / 边界 | 保护范围 | 行为说明 |
| --- | --- | --- |
| `PC_GATEWAY_API_KEY` | `/gateway/v1/chat/completions`、`/gateway/v1/responses` 和模型发现（`/gateway/v1/models` 及其别名 `/v1/models`、`/models`） | 启用模型流量时，所有监听（包括回环地址）都需要有效的非空密钥。 |
| `PC_GATEWAY_CORE_TOKEN` | Gateway 主动发起的 Core RPC | 受管部署用它认证 Gateway 服务主体，且不能与 `PC_GATEWAY_API_KEY` 相同。 |
| Core 认证（`POWERCONTEXT_SERVER_ACCESS_MODE=enforced`） | Core API、MCP 与 Dashboard 路由 | 同机 UDS 组合部署转发时保留客户端自己的 Core 凭据，不使用 Gateway 的 Core token 替换。UDS 不能替代 Core 认证。 |

托管 Gateway 部署要求 Core 将访问控制设为 `enforced`，并为 Gateway 服务身份配置有效的认证凭据，即使推理隐私保护为
`disabled`、`shadow` 或 `advisory` 也不例外。启动 Gateway 前，请设置 `POWERCONTEXT_SERVER_ACCESS_MODE=enforced`
并配置受支持的认证 Provider。当本机 Core 明确发布 `powercontext.gateway-independent.v1` 时，Gateway 可以独立执行，
省略 `PC_GATEWAY_CORE_TOKEN`，保留 Gateway API key。

通过 TCP 调用 Core（`PC_GATEWAY_CORE_BASE`）时，请使用 HTTPS 或显式回环 IP 的 HTTP 地址，例如
`http://127.0.0.1:8000`、`http://[::1]:8000`。普通 HTTP 主机名地址（包括 `http://localhost:8000`）会被拒绝；
DNS 解析不作为回环信任的依据。所有 TCP Core 调用均绕过进程环境中的 HTTP 代理，因此 Core 地址必须可以直连。
也可以改用 `PC_GATEWAY_CORE_UDS`。

### Gateway 服务权限

专用 Gateway 服务主体需要在客户端通过 `X-PowerContext-Scope-ID` 选择的每个 Scope 上获得 `gateway.user`
（`gateway.invoke`），而不只是 `PC_GATEWAY_DEFAULT_SCOPE`；同时要在该部署的 Server resource 上获得
`server.observer`（`server.observe`）。关闭采集时，授予准备所需的 `scope.viewer`（`scope.read`）。若设置
`PC_GATEWAY_SEDIMENT=on`，请改为授予 `scope.contributor`，它同时包含准备所需的 `scope.read` 和 Source 采集所需的
`scope.contribute`。

引导阶段生成的 Server Token 会映射为内置管理员，并获得静态 Scope 角色。单 Token 部署仍需在客户端选择的每个
Scope 上为它授予 `gateway.user`；管理员权限覆盖 Server observer 检查，静态 Scope preset 已包含 viewer/contributor
角色。托管部署建议使用最小权限的专用服务身份。使用内置可写 Access Provider 时，先携带 Gateway Token 确认 Principal，
再由 Access 管理员使用自己的凭据创建所需绑定：

```bash
curl --fail "$CORE_URL/v1/access/me" -H "Authorization: Bearer $PC_GATEWAY_CORE_TOKEN"
curl --fail "$CORE_URL/v1/access/bindings/create" -H "Authorization: Bearer $ACCESS_ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"subject":{"type":"service","id":"server-token"},"resource":{"type":"scope","scope_id":"<scope_id>"},"role":"gateway.user","idempotency_key":"gateway-user-<scope_id>"}'
curl --fail "$CORE_URL/v1/access/bindings/create" -H "Authorization: Bearer $ACCESS_ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"subject":{"type":"service","id":"server-token"},"resource":{"type":"server","deployment_id":"powercontext"},"role":"server.observer","idempotency_key":"gateway-observer-powercontext"}'
curl --fail "$CORE_URL/v1/access/bindings/create" -H "Authorization: Bearer $ACCESS_ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"subject":{"type":"service","id":"server-token"},"resource":{"type":"scope","scope_id":"<scope_id>"},"role":"scope.contributor","idempotency_key":"gateway-contributor-<scope_id>"}'
```

将 `server-token` 替换为返回的 `service` 身份，将 `<scope_id>` 替换为每个允许的 Scope。Server resource 的 deployment ID
来自 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认值为 `powercontext`），若不同请替换。关闭采集时，请用
`scope.viewer` 替代 `scope.contributor`。引导 Server Token 不需要专用身份的 observer 或 Scope reader 绑定。
其他 Access Provider 请使用其对应的角色绑定方式。

### 网关 OAuth 订阅

通过 `PC_GATEWAY_SUBSCRIPTION` 选择上游订阅渠道，HTTP 渠道需配合 `PC_GATEWAY_SUBSCRIPTION_CREDENTIALS` 指定私有凭据文件：

- **复用 CLI 登录**：`codex`、`gemini` 直接复用本机 CLI 登录；`grok` 协同 CLI 续期。
- **独立设备授权**：`copilot`、`qwen`、`kimi` 支持使用 `pc-gateway login` 完成设备授权。
- **CLI 直连渠道**：`claude` 通过本机 CLI 执行。

配置 Core 鉴权与已批准上游 profile 后，在 `gateway/` 下登录并启动：

```bash
install -d -m 700 /path/to/private/oauth
./target/release/pc-gateway login qwen /path/to/private/oauth/qwen.json

PC_GATEWAY_CORE_UDS=/path/to/core.sock \
PC_GATEWAY_CORE_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN" \
PC_GATEWAY_API_KEY="$(. "$HOME/powercontext/gateway.env"; printf '%s' "$PC_GATEWAY_API_KEY")" \
PC_GATEWAY_SUBSCRIPTION=qwen \
PC_GATEWAY_SUBSCRIPTION_CREDENTIALS=/path/to/private/oauth/qwen.json \
PC_GATEWAY_UPSTREAM_PROFILE=approved-qwen \
./target/release/pc-gateway
```

- `login` 命令同样支持 `copilot` 与 `kimi`，创建 `0600` 权限新文件（拒绝覆盖已有文件，重新授权请换新路径）。HTTP 渠道仅接受受支持的 HTTPS 端点，出错或投递不确定时不会自动重放请求。
- 发送模型请求前，以 Gateway 服务用户身份，在相同的工作目录下使用相同的渠道配置运行 [`pc-gateway subscription-status`](https://github.com/oceanbase/powercontext/blob/master/gateway/SUBSCRIPTIONS.md#check-local-credentials)。该命令逐个检查订阅渠道的本地凭据，不访问服务商，也不刷新令牌。看到 `missing` 时，完成登录或检查路径。看到 `unreadable` 时，检查文件权限、格式和登录状态。凭据写入配置的路径后，再次运行命令即可，无需重启 Gateway。`available` 只表示通过本地检查，尚未验证服务商访问权限、额度或模型使用权。Claude 显示为 `cli_managed`。`/healthz` 的 `model_ready` 单独表示路由是否就绪。
- 各渠道约束：`gemini` 关闭 Gateway 上下文注入；`claude` CLI 仅支持单轮新文本请求且要求非 `enforcing` Core 部署；`codex` 端点不强制输出 Token 上限（若 Core 策略强制要求该上限可能会暂缓请求）。详见 [Gateway OAuth 订阅](https://github.com/oceanbase/powercontext/blob/master/gateway/SUBSCRIPTIONS.md)。
- **多渠道配置**：一个 Gateway 进程也可同时服务多个 API-key 服务商和订阅渠道。将 `PC_GATEWAY_CHANNELS` 设为 JSON 数组，或将 `PC_GATEWAY_CHANNELS_FILE` 设为 JSON 文件。每一项包含 `id`、可选的 `profile`、endpoint、服务端凭据、可选的 `adapter`（默认 `api_key`，也可为订阅名称）以及可选的 `models` 列表或别名映射。通过 `X-PowerContext-Channel: <id>` 或 `channel/model` 形式的模型 ID 选择渠道；未显式选择时，先使用唯一匹配的别名，再使用 `PC_GATEWAY_DEFAULT_CHANNEL`。多个渠道映射同一模型名，或含斜杠的字面别名与渠道限定模型名指向不同上游时，返回 `ambiguous_model`；请用请求头显式选择渠道。会话标识按命名渠道隔离，同一会话的后续请求应继续使用原渠道。选中渠道的 endpoint、模型转换、adapter、凭据和 Core profile 同时用于两阶段检查与上游发送。旧的 `PC_GATEWAY_SUBSCRIPTION` 配置仍等价于单渠道配置。命名渠道不会向旧配置指定的上游查询模型列表。文档结构和优先级见 [多渠道](https://github.com/oceanbase/powercontext/blob/master/gateway/SUBSCRIPTIONS.md#multiple-channels)。
- **模型发现**：单订阅模式下，将 `PC_GATEWAY_SUBSCRIPTION_MODELS` 设为 JSON 格式的模型 ID 列表或客户端别名映射。例如，若 Kimi 账号支持 `kimi-for-coding`，可使用 `["kimi-for-coding"]` 或 `{"coding":"kimi-for-coding"}`。命名订阅渠道则分别配置各渠道的 `models`。路由就绪后，`GET /gateway/v1/models` 及其别名接口会返回可明确路由的订阅模型 ID。将返回的 ID 填入 `model`。若使用 `X-PowerContext-Channel` 指定了渠道，模型请求需保留该请求头。模型发现只读取本地配置，不验证账号权限，也不消耗生成额度。未配置模型 ID 时列表为空，可在客户端的 `model` 字段中手动填入已知的上游模型 ID。详见[模型发现](https://github.com/oceanbase/powercontext/blob/master/gateway/SUBSCRIPTIONS.md#model-discovery)。
- 独立路由中，符合条件的 Codex 流式 Responses 请求默认使用上游 WebSocket，客户端无需调整。Gateway 沿用现有线程或会话标识，按已知任务延续服务端路由状态，仅在完整历史匹配时发送增量。受管请求和前缀抽取沿用 HTTP。网络拒绝升级时，Gateway 可在发送模型消息前改用 HTTP。设置 `PC_GATEWAY_CODEX_WEBSOCKET=off` 可直接使用 HTTP。在[网关证据](gateway-evidence.md)中分别对比 `request_body_bytes` 与模型返回的缓存读取量。
- 请勿在未设置递归隔离边界时，将 Core 内部模型生成流量导回自动召回或采集对话的 Gateway。

### 启动确认与独立模型调用

Gateway 启动时读取 `/v1/capabilities`。Core 的访问控制和推理保护均为 `disabled` 时，`context_protection.check_versions` 会包含 `powercontext.gateway-independent.v1`。使用本地上游的兼容路由据此直接调用模型，无需额外开关。强制目标绑定、需要访问授权、其他保护配置及旧 Core 保留两阶段检查。单凭 `enforcing=false` 无法启用独立调用。

- **启动与恢复。** 首次确认失败时模型请求返回 503，后台自动重试。`/healthz` 中的 `model_ready` 表示模型路由是否就绪，`last_recall_succeeded` 为最近一次召回结果，尚无结果时为 `null`。独立调用确认后不定时探测，Core 短暂离线不阻塞模型转发。变更策略、身份或上游时，应一同排空并重启 Gateway。仅修改 Core 不会即时撤回已生效的独立授权。
- **记忆与缓存。** 独立路由按需调用一次 `/v1/context/prepare`，用 `include_reuse=false` 读取普通上下文。同一 Scope、会话与用户问题的工具续写复用原文或空结果，不受旧绑定的五分钟期限影响。新问题再按需召回。Codex 的 `session-id` 和 `prompt_cache_key` 用于维持上游缓存路由，不能代替线程身份。服务商决定实际缓存命中。
- **传输。** 当请求设置 `stream: true` 时，网关会通过 SSE 实时转发上游模型的输出。API key 渠道和 Kimi、Copilot、Grok 订阅在 Chat Completions 和 Responses 两个接口上都支持流式输出。Qwen 订阅仅支持 Chat Completions，Codex 订阅仅支持 Responses。持续有进展时不使用 120 秒和 180 秒总时限。网关按可用内存分配共享预算，保留显式配置的输入限制。输入超出容量返回 413，暂时繁忙时可能返回 503。流式交付时若无法保留完整副本，仍跟踪终态和用量，继续转发并跳过本次沉淀。必须将 SSE 转成 JSON 而空间不足时返回 502，不重发。上游连接同时信任有效系统根和内置公共根，证书错误不会自动重试。
- **沉淀。** 开启沉淀后，内存队列最多保留 128 个待写回合，含正在写入的回合。Gateway 按 Scope 和会话保序，异步批量写入。收到明确的容量拒绝后可查询并缓存 `/v1/source-limits`，重新分段。结果未知时仅用原分段、Source ID 和元数据补写。队列满时可能跳过，进程异常退出可能丢失待写回合。临时前缀保存最终模型请求和可重放输出，末段 Source 携带可用句柄，Source 正文排除注入块。句柄过期、被淘汰或估价不划算时，Core 回退普通抽取。写入和抽取都不阻塞用户收到回复。

### Gateway 请求 Scope

向 `/gateway/v1/chat/completions` 或 `/gateway/v1/responses` 发送请求时，可通过 `X-PowerContext-Scope-ID` 请求头指定召回、Core 两阶段检查及采集所用的 Scope：

- **格式校验**：1–256 个可见 ASCII 字符，不含逗号；非法或重复传值返回 HTTP `400 invalid_scope_id`。
- **选择与授权**：仅在未发送请求头时使用 `PC_GATEWAY_DEFAULT_SCOPE`（默认 `gateway:default`）。Core 用 Gateway 服务主体对所选 Scope 授权，拒绝后不会回落到默认 Scope。请在每个允许的 Scope 上为该主体授予所需权限。
- **隔离**：同一对话应使用一致的 Scope。已准备上下文的重放和抽取回调仅复用所选 Scope 内的数据。单个 Gateway 可服务多个已授权 Scope，无需拆分实例或维护白名单。

> [!WARNING]
> 请仅对可信客户端开放 Gateway。一把 Gateway key 不能隔离不同用户，客户端可以选择已授权给 Gateway 服务主体的 Scope。

### 网关上下文注入

网关按部署形态与配置开关决定是否为 Chat 和 Responses 请求注入上下文：

| 配置项 | 默认行为 | 说明 |
| --- | --- | --- |
| 同机 UDS（`PC_GATEWAY_CORE_UDS`） | 默认开启 | 为可识别会话的请求注入上下文；每条新用户消息准备一次，工具循环后续请求精确重放。 |
| 独立 HTTP（`PC_GATEWAY_CORE_BASE`） | 默认关闭 | 需显式设置 `PC_GATEWAY_INJECTION=on` 或 `conversations` 才会注入；`conversations` 与组合部署的默认行为一致。 |
| `PC_GATEWAY_INJECTION=off` | 关闭注入 | 全局禁用上下文注入。 |
| `PC_GATEWAY_INJECTION_RESPONSES=off` | 仅关 Responses | 仅关闭 Responses 入口的上下文注入。 |

仅用户回合会向 Core 查询上下文。同一回合的后续请求复用已准备的上下文，没有重放身份的非用户尾部不查询；判定规则见[Gateway 调用证据](gateway-evidence.md#回合类型)。

网关按以下优先级识别会话标识：

| 请求头 | 发送方 | 会话归属 |
| --- | --- | --- |
| `X-PowerContext-Conversation-ID` | 接入 PowerContext 的宿主 | 头的取值（优先于其他所有来源） |
| `x-claude-code-session-id` 及 `x-claude-code-agent-id` | Claude Code | 会话，每个子代理各自独立 |
| `x-opencode-session-id` | OpenCode | 会话（子会话独立） |
| `thread-id`（仅 Responses 入口） | Codex | 线程（子代理使用独立线程 ID） |

- **共享头排除与历史哈希推导**：父子代理共享头（如 Codex `session-id`/`prompt_cache_key`、OpenCode `x-opencode-session`/`x-session-affinity`）不用于会话绑定；Claude Code 使用 Anthropic Messages API，需前端代理先转换为 Chat/Responses 并转发上述头才生效。缺少请求头时，网关基于入口、模型、开头指令及首条用户消息哈希识别携带完整历史的请求（`previous_response_id` 或 `conversation` 续接请求必须传会话头；完全同开头的会话请传显式头区分）。
- **无会话 ID 与内部回合**：无法识别会话时，组合部署默认跳过注入并记录 `context injection skipped: no conversation identity`（开启 `PC_GATEWAY_INJECTION=on` 后，含用户消息的请求各自独立准备；准备为空或失败时跳过注入，受管路由仍执行发送检查。若 Core 在准备阶段拒绝认证或授权，则终止请求）。携带 `X-PowerContext-Turn: internal`（仅限单个大小写不敏感 `internal`，其余返回 `400 invalid_turn_header`）的请求在受管路由执行 `before_send` 检查，剥离该头后转发，不准备、不注入、不重放、不加固定指令也不采集回合。
- **代码证据注入**：设置 `PC_GATEWAY_INJECTION_CODE=on`（默认关闭）后，在 Scope 已配置代码仓库的前提下附带代码证据；若重放时因引用文件变更导致校验失败，网关自动丢弃旧重放并重新准备一次，不直接向客户端返回 `withhold`。

### 网关追问消歧

设置 `PC_GATEWAY_CONTEXT_DISAMBIGUATION=on` 并重启网关，可以在召回前用模型解析追问中的指代。此选项默认为 `off`，适用于连接 API 上游的 Chat 和 Responses 入口，且要求开启上下文注入。包含文本且未命中重放的新用户回合最多增加一次调用，使用同一上游和模型。工具续写、内部请求、命中重放的请求，以及引用上游托管历史的请求跳过消歧。

辅助请求保留会话前缀，在末尾追加判断指令。输出可以给出检索 query，也可以跳过召回。Chat 辅助请求会要求上游返回 JSON 对象，网关校验决策后再使用。主请求保留用户原文。受管路由上的两次调用各自接受 Core 的发送与释放检查。辅助调用在主请求总时限内最多用八秒。调用失败或决策无法解析时，如果主请求仍有效，网关使用原 query。已交付给传输层且结果不确定的请求不会重发。缓存命中、延迟和成本取决于实际上游和请求。

### 网关固定指令

网关默认向 Chat 与 Responses 请求注入内置成本指导指令（S）（`X-PowerContext-Turn: internal` 除外），提示模型定向检索、合并读取与针对性验证。设置 `PC_GATEWAY_STEERING=off` 关闭（仅接受 `on`/`off`）。

- **自定义指令文件**：通过 `PC_GATEWAY_STEERING_FILE` 在启动时加载，要求 UTF-8 编码、去空白后非空、不超过 4096 字节且不含 `BEGIN_POWERCONTEXT_` 保留标记，校验失败直接退出（`PC_GATEWAY_STEERING=off` 时忽略）。
- **插入位置与检查**：Responses 入口插在首条 `developer` 消息后（无则插在首条用户消息前）；Chat 入口追加至首条 `system` 消息（无则插在首条用户消息前）。指令文本作为缓存前缀的一部分在受管路由经 Core 检查，与上下文注入相互独立。

### 流式回复

向 `/gateway/v1/responses` 发送后台请求时，请省略 `stream` 或将其设为 `false`。同时设置 `background: true` 和 `stream: true` 时，Gateway 会在联系上游之前返回 HTTP 400。`queued` 或 `in_progress` 状态的响应不会生成已完成回合的 Source。

独立调用按上文实时交付。以下流式规则适用于受管路由。

默认情况下，Gateway 在回复完整且 `before_release` 准许之后才交付。流式客户端要等模型全部生成完，才一次收到整段流。

Core 的保护模式为 `disabled` 时，准许的 `before_send` 带有 `early_release: true`。Gateway 会把流式的 Chat Completions 回复在到达时转发给客户端。

- **适用条件**：请求发到 `/gateway/v1/chat/completions` 且 `stream: true`，上游使用 API key，并以 HTTP 200 和 `text/event-stream` 应答。客户端收到的是上游的原始字节。
- **事后记录**：Gateway 仍缓冲整段回复，用完整正文调用 `before_release`，并沉淀这个回合。这些步骤在客户端拿到回复之后进行，不再推迟回复。
- **仍等完整回复**：`shadow`、`advisory`、`enforcing`，启动时发现 Core 为 enforcing 的 Gateway，Responses 路由，OAuth 订阅，以及上游返回错误或非流式回复。针对 enforcing Core 启动的 Gateway 在重启之前不采用这项许可。

响应正文在上游正文结束时结束。

- **提前断开**：客户端在上游结束之前断开时，调用以 `request_cancelled` 取消。对上游的请求被丢弃，回合不沉淀。
- **已经收完**：客户端已经拿到流的结束标记（`data: [DONE]`）或上游的全部正文之后，再断开不再取消调用。放行记录与沉淀在连接结束后最多还有 20 秒，同时受原有的受管请求总期限（`PC_GATEWAY_REQUEST_TIMEOUT_SECONDS`，默认 180 秒）和停机排空期限（`PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS`，默认 25 秒）约束。模型并发许可保持到它们完成或被停止。
- **上游中途停止**：Gateway 异常结束客户端连接，而不是正常结束这段流。残缺的回复不会被当成完整回复。

转发中的回复超过响应缓冲上限时，仍然转发到结束，但不沉淀，也没有放行记录。调用记录为 `withheld`，并有一次 `buffer_limit_exceeded` 尝试。回复转发之后放行检查失败或 Core 不可用时，已交付的内容无法收回：调用记录保留这一结果和 `early_release`，回合不沉淀。

### Gateway 健康探测

启动时先读取 `/v1/capabilities`。若 Core 显式声明 `powercontext.gateway-independent.v1`，这一份响应即可配置独立路由。
受管模式先解析服务身份，再以同一身份读取 `/v1/capabilities` 和 `/v1/server-info`。Core 须声明兼容 `1.0` 的
`gateway.bound-execution` 契约，包含 `prepare_context` 和 `check_context`。强制目标绑定还需要
`powercontext.context-target.v1`。受管批量采集需要 `capture_content_sources` 和正数的批量上限。每次受管模型发送和响应释放均由 Core 检查所选 Scope 的权限。

每次发现的总预算为十秒。Core 连接失败、超时、HTTP 408、HTTP 429 和 5xx 会暂停模型路由并触发后台重试。
健康检查和已配置的 Core/MCP 转发仍可用。模型路由配置完成后停止发现。Core 身份或能力变更后，重启 Gateway 使其生效。

两个 Gateway 探测均无需认证，也不占用模型或 fallback 并发许可。`GET /healthz` 只报告进程存活，
`GET /readyz` 报告模型实例就绪状态。在同机 UDS 部署中，Gateway 仍原样转发 Core 的 `/health/live` 和 `/health/ready`；
Gateway 就绪探测不会调用这两个端点。

模型路由运行时，`GET /readyz` 返回 HTTP 200 和 `status: ready`，Core 后续掉线时也一样。受管请求仍执行 Core 的发送与释放检查。未就绪时返回 HTTP 503、`status: not_ready` 和
`reason`：

| `reason` | 含义 |
| --- | --- |
| `model_disabled` | 设置了 `PC_GATEWAY_MAX_BODY_BYTES=0`，或在 compatible 模式下所有通道都关闭了 Chat 和 Responses。required 模式可使用 Core 解析的目标。 |
| `core_unavailable` | 初次 Core 发现仍在进行或重试。 |
| `core_identity_rejected` | Core 拒绝认证，或未确认固定的部署和 service Principal。 |
| `core_permission_denied` | Core 拒绝了 `server.observe` 等必需权限。 |
| `core_contract_incompatible` | Core 未声明兼容的必需契约和能力。 |

`restart_required` 为 true 时，修正配置或 Core 条件后重启 Gateway。无效的本地配置和必需启动契约不兼容也可能直接在进程启动时报告。
`default_scope` 返回 `not_checked`。在部署时授予 Scope 权限，并通过一次模型请求验证。

### Gateway 字节容量

- **请求输入上限**：独立路由使用 Gateway 的内存预算，可用 `PC_GATEWAY_MAX_BODY_BYTES` 降低上限。受管路由取 Core 声明的容量、`1 MiB` 解析器上限和配置值（未设置时为 `16 MiB`）三者的最小值。入口 `Content-Length` 和 chunked 读取超限均返回 HTTP 413。受管路由在上下文注入、Steering 和协议渲染后的最终 UTF-8 JSON 超限时返回 HTTP 403 `request_payload_too_large`，请求在发送给上游前终止。
- **禁用模型**：`PC_GATEWAY_MAX_BODY_BYTES=0` 时模型输入返回 HTTP 503 `input_capacity_disabled`。健康检查和 Core 转发继续可用，转发上限用默认的 `16 MiB`。模型密钥、上游和订阅设置均可省略。
- **响应缓冲上限**：固定长度与 chunked/SSE 上游响应默认缓冲上限均为 `1 MiB`（传输层显式配置可进一步收紧；输入 `payload_bytes` 不控制输出额度，且 Core 自身检查上限可能更低；UDS 客户端的 `8 MiB` RPC 上限仅用于内部通信）。响应超限时丢弃响应体，返回 HTTP `400 response_buffer_limit_exceeded`，不释放前缀也不重发。已经按[流式回复](#流式回复)提前转发的回复除外：那种回复会转发到结束，缺少的是沉淀和放行记录。执行记录记为 `Withheld` 与 `PossiblySent`，上游仍可能已计费。较小的完整响应仍须通过 `before_release` 后方可释放。
- **并发、超时与停机排空**：
  - 透明 Core/MCP 转发继续使用部署正文上限，不占用模型输入额度。
  - `PC_GATEWAY_MAX_CONCURRENT`（默认 `64`）分别独立限制模型调用与 fallback 调用并发（活跃 fallback SSE 不占用模型名额，两类合计上限为配置值两倍；`/healthz` 豁免）。模型并发许可覆盖 HTTP/1 连接与本地交付直至响应缓冲写入完毕（响应声明 `Connection: close`）；fallback 许可随响应 body 持有直至 drop，保留认证、keep-alive 与流式转发。
  - 受管模型调用受单调总期限约束（`PC_GATEWAY_REQUEST_TIMEOUT_SECONDS`，默认 `180` 秒，`1..=86400` 整数，覆盖入口、执行与本地交付）；到期直接终止连接并尽力返回错误 JSON（可能截断部分响应）。检测到客户端断连时以 `request_cancelled` 停止本地处理，转发中的回复已经完整之后除外（见[流式回复](#流式回复)）。静默断网由该请求总期限兜底。已确认的终态与发送事实予以保留（如 `ReleaseAuthorized`、`ResponseReceived`），取消不触发重发。
  - `ExecutionSnapshot::local_delivery` 以 `NotStarted`、`InProgress`、`Completed` 与 `Interrupted(reason)` 跟踪本地交付（拒绝与生命周期错误不触发交付）。provider 请求与 HTTP Core RPC 均使用新建 HTTP/1 连接，UDS Core 客户端保留有界空闲池。Gateway 收到停机信号后最多优雅排空 `PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS`（默认 `25` 秒，`1..=86400` 整数），总退出时限为 `PC_GATEWAY_SHUTDOWN_EXIT_SECONDS`（默认 `30` 秒，`1..=86400` 整数，且必须严格大于 `PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS`）；非法或非 UTF-8 超时值会导致启动失败并以退出码 2 退出。
  - fallback 入口对已知 `Content-Length` 超限返回 `413`；未知长度流超限在传输中途返回 `502`（前缀可能已到达 Core，Gateway 不会为统一状态码而整包缓冲 MCP 流）。上述配置均为逐正文上限与分类型并发限制，不构成进程总内存（RSS）硬上限。全局驻留字节记账与输出容量发现属于 [#2464 的 G5-B 后续工作](https://github.com/oceanbase/powercontext/issues/2464)。

### 复用缓存前缀抽取记忆

网关与 Server 同机部署时，抽取已沉淀回合的 Atomic Memory 可复用上游供应商为 Agent 会话保留的提示词缓存，避免重复发送历史对话。

- **开关配置**：网关默认对受支持上游开启前缀抽取；通过 `PC_GATEWAY_PREFIX_EXTRACTION=on|off` 显式控制（其他值拒绝启动）。
- **OAuth 订阅限制**：仅 `codex` 订阅支持前缀抽取，且要求 Core 处于非 `enforcing` 模式（消耗订阅账号额度，不传输出上限）。

- **网关配置**：设置 `PC_GATEWAY_SEDIMENT=on` 开启回合沉淀（默认关闭）。网关在内存中缓存每个回合终止响应对应的实际请求与输出（上限 30 分钟、64 个回合或总计 64 MiB，超限淘汰最早回合回退普通抽取），并在沉淀 Source 元数据中记录不透明句柄及终止响应的输入/输出 Token 数（Chat 需要会话 ID 和单条完整文本，独立路由还支持能完整重建并以 `stop` 结束的流式回复；原始请求与响应本身不入 Source/证据/日志）。沉淀 Source（投影 `gateway-turn-text.v2`）完整保留步骤、工具参数/输出/错误及未知条目（剔除推理密文、ID 等传输元数据，二进制记为字节数占位，不含网关注入块）。单段按 Core 字符估算上限为 `50,000` Token（若 Server 的 `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_INPUT_TOKENS_LIMIT` 默认 `64,000` 更低则以其为准；注意不要把 Server 上限设在 50,000 附近或更低，否则加上抽取指令与元数据后必然超限）。超大回合按步骤边界拆段后通过 `POST /v1/sources/content/batch` 原子写入（要求 `/v1/capabilities` 包含 `context_protection.limits.capture_batch_sources`，超段数或缺失能力时不沉淀）。
- **Server 配置**：将 `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL` 设为网关的本机回环地址和端口。将 `gateway.env` 放在 Server 环境文件的同一目录，安装程序会[同步回调密钥](install-gateway.md#配置-gateway-密钥)。单独配置远程回调时，在 `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_HEADERS` 中设置 `{"Authorization":"Bearer <PC_GATEWAY_API_KEY>"}`。保留常规生成模型用于回退。配置回连地址后，Server 默认使用 `one_pass` 模式整理 Atomic Memory（可通过 `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PROCESSING_MODE` 显式设为 `per_candidate` 或 `one_pass`）。

Server 日志出现 `atomic_memory.prefixed_extraction` 且 `fallback_reason=gateway_key_rejected` 时，本机个人服务使用原 `--env-file` 重新运行 `powercontext service install`。独立配置的回调请核对目标网关的密钥并重新加载 Server 环境。

#### 成本评估、回退与单次整理行为

- **成本比较与执行**：命中缓存的输入仍按供应商缓存价计费。当窗口恰好包含一个完整回合时，Server 对比“前缀复用成本（Core 指令 + 终止响应输出 Token 全价 + 缓存输入 Token × `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_CACHED_INPUT_RATIO` 默认 `0.1`）”与“普通抽取成本（指令 + Source 证据）”，仅当前者更低时向 `POST /gateway/v1/extract` 发起前缀抽取（网关在缓存请求/响应后追加一条用户消息发往 Agent 原目标，保留工具、`prompt_cache_key`、推理与格式设置，受管路由仍走 `before_send`/`before_release` 检查；指令明示跳过 `BEGIN_POWERCONTEXT_*` 注入块）。过长多段回合在首次超预算缩小窗口后会逐段走普通抽取。
- **自动回退条件**：窗口非单完整回合、缺少句柄、复用不划算或规模未知、句柄过期、目标不一致、检查被暂扣/阻断（如 `enforcing` 下 Codex 加密推理）、上游/网关出错（超时阈值遵循 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_TIMEOUT_SECONDS` 默认 30 秒，网关受管请求总期限 `PC_GATEWAY_REQUEST_TIMEOUT_SECONDS` 默认 180 秒）或输出校验失败，均自动回退到普通抽取（超时发出的前缀请求仍可能计费）。每次尝试记录 `atomic_memory.prefixed_extraction` 日志事件（见[日志、指标与追踪](observability.md#operational-fields-与关联)），缓存命中用量随正常生成上报。
- **`one_pass` 整理模式**：开启 `one_pass` 时，整段单次整理对话直接接在前缀后执行，后续每步通过 `continuation` 携带历史回复与新消息按序重发，以充分利用提示缓存（实际命中与用量以供应商上报为准）。成本估算按前两步缓存读取计价（划算前缀阈值约为单步抽取的一半）。若任意一步失败或纠正后仍校验不通过，则整段丢弃并退回普通单次整理对话（仅当复核阶段对多发布身份记忆选择 `revise` 时保留新建记忆）。升级时请保持网关与 Server 同步升级以支持 `continuation`。

## 使用 Docker 运行

镜像内置 `pylibseekdb==1.4.0.post2`，默认使用嵌入式 seekdb。依赖固定为该精确版本，重新构建镜像不会自动选用更新的 seekdb 版本。这一默认值仅适用于 Docker；常规 Python 安装仍默认使用 SQLite。

在仓库根目录构建镜像：

```bash
POWERCONTEXT_VERSION=$(uvx --from hatchling --with hatch-vcs hatchling version)
docker build \
  --file docker/Dockerfile \
  --build-arg "POWERCONTEXT_VERSION=${POWERCONTEXT_VERSION}" \
  --tag powercontext-server:local \
  .
```

使用命名卷挂载 `/data`，并仅将端口发布到宿主机环回地址（镜像内部监听 `0.0.0.0:8000`，务必在 `--publish` 中显式限定 `127.0.0.1`）：

```bash
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --volume powercontext-data:/data \
  powercontext-server:local
```

镜像默认设置 `POWERCONTEXT_HOME=/data`，嵌入式 seekdb 的数据存放在 `/data/seekdb`。容器停止或替换后，命名卷会继续保留数据库与 scheduler 状态。

### 使用绑定挂载或固定挂载点

镜像以 UID/GID `10001:10001` 运行。Docker 会用镜像中的 `/data` 初始化新的命名卷。
绑定挂载沿用宿主目录自身的权限。在 Linux 宿主机上，为容器用户准备专用目录。平台启用用户命名空间重映射时，
应向对应的映射 ID 授权。

```bash
sudo install -d -m 0750 -o 10001 -g 10001 /srv/powercontext-state
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --mount type=bind,source=/srv/powercontext-state,target=/state \
  --env POWERCONTEXT_HOME=/state \
  powercontext-server:local
```

如果平台将持久卷挂载到固定路径，把 `POWERCONTEXT_HOME` 设为该可写路径。
seekdb 默认位于 `$POWERCONTEXT_HOME/seekdb`。如果已设置 `POWERCONTEXT_SERVER_DATABASE_PATH`，
请通过挂载后的路径继续指向原数据库。移动挂载点或修改数据库路径时，存量数据不会自动迁移。

`seekdb.pc-migration.lock` 权限错误指向所配置的 seekdb 路径的父目录。
`cursor-signing.key.lock` 权限错误指向 PowerContext 状态目录。容器用户需要对这两个目录有写权限。

### 继续使用已有 SQLite 数据库

升级使用 SQLite 的部署时，应显式设置 `POWERCONTEXT_SERVER_DATABASE_KIND=sqlite`，复用原数据卷，并保留已有的 `POWERCONTEXT_SERVER_DATABASE_URL` 自定义配置：

```bash
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --volume powercontext-data:/data \
  --env POWERCONTEXT_SERVER_DATABASE_KIND=sqlite \
  powercontext-server:local
```

未自定义 URL 时，上述命令使用 `/data/powercontext.db`。选择 seekdb 会打开另一个数据库，不会自动迁移已有 SQLite 记录。使用嵌入式 seekdb 时，应移除 `POWERCONTEXT_SERVER_DATABASE_URL` 配置；该后端不接受 SQLAlchemy URL。其他后端配置参见[数据库设置](../get-started/install-and-run.md)。

## 启用鉴权

从 Secret Manager 加载高强度 Token 后启动 Server：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN"
powercontext server run
```

运行 Docker 时通过 `--env` 传递环境变量名（不要把明文 Token 写入命令行参数）：

```bash
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --volume powercontext-data:/data \
  --env POWERCONTEXT_SERVER_ACCESS_MODE=enforced \
  --env POWERCONTEXT_SERVER_AUTH_TOKEN \
  powercontext-server:local
```

启用后，所有 API、MCP、`/metrics` 与 `/openapi.json` 请求均需携带 `Authorization: Bearer <token>`（`/health/live`、`/health/ready` 与 `/docs` 页面外壳保持公开，但交互页发起的 API 请求仍需鉴权）。

### Dashboard 与多主体权限隔离

- 设置 `POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true` 可在同一端口启用 `/dashboard/home`（`POWERCONTEXT_SERVER_ACCESS_MODE=enforced` 时要求配置静态 Bearer Token，浏览器登录输入 Server Token 后写入限 `/dashboard` 的 `HttpOnly; SameSite=Strict` Cookie，有效期 8 小时，HTTPS 下加 `Secure`，反向代理须透传正确 `scheme` 与 `Host`；`disabled` 模式下免登录）。
- 静态 Token 所有持有者共享同一管理员身份，不支持多成员 RBAC、SSO 或邀请管理；自定义注入了 `AuthenticationProvider` 或 `AccessControlService` 的部署必须关闭 Dashboard（同时启用会在启动时拒绝）。
- 共享静态 Token 无法防止 Agent 批准自己提交的 Candidate。如需分离提交与审批职责，请配置独立认证 Principal 并仅向审核者授予审核权限（参见[分离 Agent 提交与审核](../workflows/review-candidates.md#分离-agent-提交与审核)）。

### 迁移认证开启前写入的数据

在 `POWERCONTEXT_SERVER_ACCESS_MODE=disabled` 期间写入的数据缺少 Artifact owner 与 Candidate owner attestation。

切换至 `enforced` 后，历史记录仍可读，但修改返回 `403`，审批待审 Candidate 返回 `503 artifact_owner_pending`。请按以下步骤显式补齐归属：

1. **备份数据库**：离线命令需在停服状态下执行（切换前或切换后均可）。
2. **盘点缺口与后台权限**：执行 `powercontext server access-ownership-migrate --action plan` 盘点历史数据（含已合并/已退休 Artifact、已提交 Handoff 与各发布副本）。可附加 `--background-principal service:<后台身份ID>`（即 `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID`）预先核验每个 Scope 的 `scope.contribute` 与 Profile 写权限（单 Token 部署自动计入静态预设权限，Profile 仍单独校验；HTTP 预检在授权存储不可用时返回 `503 relationship_management_unavailable`）。
3. **指定归属 Principal 执行回补**（单用户静态 Token 部署对应 `server-token`）：

   ```bash
   powercontext server access-ownership-migrate \
     --action apply --owner service:server-token --maintenance-confirmed
   ```

   - `--maintenance-confirmed` 要求已停止所有 Server 进程；大型部署可重复传入 `--scope-id` 分批执行，或为不同 Scope 多次指定不同 `--owner`。写入幂等，已有归属及 Candidate attestation 保持不变（冲突时明确报错）。
   - 若恢复记录已确定归属，离线/HTTP `apply` 与预览会报告 `owner-recovery-pending` 或 `owner-recovery-delivered_relation_missing`，待投递任务按[归属恢复流程](../workflows/scopes-and-access.md)处理；使用外部 Access 存储且审计写入失败时，迁移保留可重放任务并优先完成原始审计。
   - 如无停机窗口，可在认证模式下由 `server.admin` 调用 `POST /v1/access/ownership/apply`（先传 `dry_run: true` 预览；`POWERCONTEXT_SERVER_ACCESS_MODE=disabled` 时返回 `503 ownership_migration_unavailable`）。
4. **验证生效**：修改一条历史 Artifact、审批一个此前被阻塞的 Candidate，确认 `plan` 无归属缺口且传入后台 Principal 时 `background` 为空（无权限主体仍应收到 `403`）。

## 检查部署与数据备份

### 健康检查

```bash
# 存活检查
curl --fail http://127.0.0.1:8000/health/live

# 就绪检查（Runtime 或数据库不可用返回 HTTP 503）
curl --fail http://127.0.0.1:8000/health/ready
```

- **探测行为**：Kubernetes 就绪探针或负载均衡器可指向各 `api` / `all` 实例的 `GET /health/ready`。必选检查通过但可选推理检查失败或本地 Artifact Processing Supervisor 降级时，接口返回 `200 / degraded`（允许继续接收流量，`curl --fail` 不会判为失败）；Runtime、数据库或已启用的认证/访问控制提供方不可用时返回 HTTP `503`（`not_ready`），供负载均衡器摘除实例。
- **后台监控与严格校验**：在 `all` 或 `background` 实例上通过 [Supervisor 指标](observability.md#后台处理指标) 单独监控后台加工；若部署要求所有已配置能力均健康，请显式校验 `status == "ready"`：

```bash
curl --fail --silent --show-error http://127.0.0.1:8000/health/ready \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); print(data["status"]); sys.exit(data["status"] != "ready")'
```

开启鉴权后，同时验证受保护接口（更多示例见 [HTTP API](../develop/http-api.md)，配置说明见[配置选项](configuration.md)）：

```bash
curl --fail \
  --header "Authorization: Bearer ${POWERCONTEXT_DEPLOYMENT_TOKEN}" \
  http://127.0.0.1:8000/v1/capabilities
```

### 保护与备份数据

- 定期备份 `POWERCONTEXT_HOME` 目录或挂载至 `/data` 的 Docker volume；执行文件系统级 SQLite 备份前须停止写入或停止 Server。
- 对嵌入式 seekdb 执行文件系统级备份前，同样应先停止 Server（Docker 默认部署亦适用）。
- 严禁将数据库备份或 Bearer Token 提交至代码仓库，并在依赖备份策略前定期演练恢复流程。
