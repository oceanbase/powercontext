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
| `PC_GATEWAY_API_KEY` | `/gateway/v1/chat/completions`、`/gateway/v1/responses` 及模型列表接口 `/gateway/v1/models`、`/v1/models`、`/models` | 监听非环回地址时必须设为非空值；仅校验模型入口，不授予 Core 权限。 |
| `PC_GATEWAY_CORE_TOKEN` | Gateway 主动发起的 Core RPC | 反向代理转发客户端请求至 Core 时保留客户端自身凭据，不会用此令牌替换。 |
| Core 认证（`POWERCONTEXT_SERVER_ACCESS_MODE=enforced`） | Core API、MCP 与 Dashboard 路由 | 同机 UDS 组合部署对外开放前必须启用 Core 鉴权并配置有效令牌。 |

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
- **传输。** 当请求设置 `stream: true` 时，网关会通过 SSE 实时转发上游模型的输出。API key 渠道和 Kimi、Copilot、Grok 订阅在 Chat Completions 和 Responses 两个接口上都支持流式输出。Qwen 订阅仅支持 Chat Completions，Codex 订阅仅支持 Responses。独立模式下，请求持续有进展时可继续执行。`PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS` 设置 HTTP 连接和读取超时（1–86400 秒，默认 120 秒）。受管调用还以此限制上游总耗时，并受 `PC_GATEWAY_REQUEST_TIMEOUT_SECONDS` 剩余期限约束。请为检查和交付预留时间。Core 的准入有效期与关联窗口仍是独立的授权约束：prepared context 的 300 秒关联窗口到期后，即使两个传输预算都更长，仍会以 `context-refresh-required`（HTTP 409）扣留。网关按可用内存分配共享预算，保留显式配置的输入限制。输入超出容量返回 413，暂时繁忙时可能返回 503。流式交付时若无法保留完整副本，仍跟踪终态和用量，继续转发并跳过本次沉淀。必须将 SSE 转成 JSON 而空间不足时返回 502，不重发。上游连接同时信任有效系统根和内置公共根，证书错误不会自动重试。
- **沉淀。** 开启沉淀后，内存队列最多保留 128 个待写回合，含正在写入的回合。Gateway 按 Scope 和会话保序，异步批量写入。收到明确的容量拒绝后可查询并缓存 `/v1/source-limits`，重新分段。结果未知时仅用原分段、Source ID 和元数据补写。队列满时可能跳过，进程异常退出可能丢失待写回合。临时前缀保存最终模型请求和可重放输出，末段 Source 携带可用句柄，Source 正文排除注入块。句柄过期、被淘汰或估价不划算时，Core 回退普通抽取。写入和抽取都不阻塞用户收到回复。

### Gateway 请求 Scope

向 `/gateway/v1/chat/completions` 或 `/gateway/v1/responses` 发送请求时，可通过 `X-PowerContext-Scope-ID` 请求头指定召回、Core 两阶段检查及采集所用的 Scope：

- **格式校验**：1–256 个可见 ASCII 字符，不含逗号；非法或重复传值返回 HTTP `400 invalid_scope_id`。
- **默认值与隔离**：未传时使用 `PC_GATEWAY_DEFAULT_SCOPE`（默认 `gateway:default`）。同一对话应使用一致 Scope，Gateway 按 Scope 与对话 ID 隔离已准备上下文重放。

> [!WARNING]
> 请仅对可信客户端开放 Gateway。客户端可自行指定其 Core 凭据有权访问的任意 Scope。

### 网关上下文注入

网关按部署形态与配置开关决定是否为 Chat 和 Responses 请求注入上下文：

| 配置项 | 默认行为 | 说明 |
| --- | --- | --- |
| 同机 UDS（`PC_GATEWAY_CORE_UDS`） | 默认开启 | 为可识别会话的新用户消息准备上下文，工具循环在有效期内重放。 |
| 独立 HTTP（`PC_GATEWAY_CORE_BASE`） | 默认关闭 | 设置 `PC_GATEWAY_INJECTION=on` 或 `PC_GATEWAY_INJECTION=conversations` 开启注入。后者与组合部署的默认行为一致，仅对有显式或推导会话 ID 的请求注入。 |
| `PC_GATEWAY_INJECTION=off` | 关闭注入 | 全局禁用上下文注入。 |
| `PC_GATEWAY_INJECTION_RESPONSES=off` | 仅关 Responses | 仅关闭 Responses 入口的上下文注入。 |

在受管路由上，网关在最新用户消息的最后一个文本片段后追加两个换行和记忆块。客户端每轮发送原始历史。Chat 和 Responses 请求保持内容格式一致时，即使召回内容变化，也有机会保留截至用户原文末尾的公共前缀。实际缓存命中取决于上游。

使用 Responses 时，建议各轮统一采用 `"content":[{"type":"input_text","text":"…"}]`。向字符串形式的内容注入记忆时，网关会将其转换为 `input_text` 片段。如果客户端在下一轮历史中仍以字符串形式发送这条消息，公共 JSON 前缀就会在用户原文之前结束。

召回查询超过 8,192 个 Unicode 字符时，网关保留开头 4,096 个字符、一个换行和末尾 4,095 个字符。模型仍收到完整用户原文。

同一网关进程收到并发的受管用户请求时，如果 Scope、会话标识、截至最后一条用户消息的历史、代码注入设置和准备预算（`max_bytes`）都相同，网关只准备一次上下文。例如，较大的工具定义可能挤占召回空间。网关会为召回预算更充足的请求单独准备上下文。每个请求仍独立接受 Core 的发送前检查和放行前检查，并各自调用模型。首次准备失败时，等待中的请求不注入上下文，仍须接受检查，后续请求可以重新准备。

客户端回传工具结果时可以缩短或省略 `tools`。网关根据工具调用 ID 找回对应分支的准备预算和当前结果（包括空结果），并按当前限制检查完整的续写请求。如果同一回合有多个结果，且工具调用 ID 无法唯一确定对应的结果，网关会跳过重放。Core 仍会执行必需记忆检查。

未启用 Epoch 协调时，对于受管 Chat 流式请求（SSE），如果 Core 允许提前交付，客户端收到工具调用后可以立即回传结果。对应的续写会在自身的请求时限内等待原请求结束，其他工具调用可以继续执行。只有成功放行后才能重放记忆。如果客户端已收到完整的工具调用，但原响应被暂扣或传输中断，网关会为该分支单独保留记录工具调用 ID 指纹和预算的恢复标记。匹配该标记且携带完整历史的续写可以重新准备上下文，仍须通过 Core 的两次检查。

例如，同一回合中准备预算相同的两个请求分别返回工具调用 A 和 B。若 Core 要求 A 刷新上下文，网关会丢弃被拒绝的记忆块。若刷新时预算不变，B 通过自己的检查后可以使用刷新后的结果。若 A 仍在执行时，B 为内容逐字节一致的记忆块完成续期，Core 随后放行的 A 也能继续使用这份记忆。

如果原记忆块已过期或被 Core 拒绝，A 的大工具输出可能使网关只能在更小的预算内重新准备记忆。若使用这份记忆的回复通过 Core 检查并返回工具调用 C，网关会将 C 与这份记忆及其预算关联。C 续写时可以复用这份记忆，B 仍可按原预算重新准备。每次续写都要通过输入大小检查和 Core 的两次检查。

首次准备结果为空时不注入上下文。没有匹配重放身份的非用户回合跳过召回。判定规则见 [Gateway 调用证据](gateway-evidence.md#回合类型)。

**长时间工具调用。** 下述续期和恢复规则依赖当前的受管路由机制。Core 签发有时限的复用绑定，每次发送请求和放行响应都须经 Core 批准。[RFC 3392](https://github.com/oceanbase/powercontext/pull/3392) 的设计取消了复用绑定和逐次审批，仅保留 `before_send` 和 `before_release` 用于内容扫描。在该设计中，首次召回结果保持不变，直到回合结束。工具续写未命中缓存时，网关跳过召回。

受管路由最多重放五分钟，Core 绑定先过期时以绑定为准。对于已获准注入的非空结果，缓存满 60 秒且剩余有效期不超过 125 秒时，携带完整历史的工具续写可以触发续期。125 秒的固定阈值包括默认的 120 秒上游 HTTP 超时和 5 秒的 Core 检查余量。调整 `PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS` 不会改变该阈值。

- **过期前。** 只有记忆块的内容逐字节一致时，网关才会接受新绑定。512 字节的最低预算仅适用于发起新的准备请求。如果剩余预算低于这个门槛，或续期失败、返回空结果或返回不同文本，网关会为发起续期的请求和每个等待中的请求分别复查原记忆块和绑定。只有两者仍有效且符合该请求的输入预算时，才会复用。原到期时间保持不变，后续工具步骤仍可尝试续期。若绑定在模型生成期间过期，Core 仍可能暂扣回复，网关返回 HTTP 409 `context-refresh-required`。
- **过期后。** 网关根据回合标识、过期时间信息及数量受限的工具调用 ID 指纹，最多再识别该回合 30 分钟，基于最后一条用户原文重新召回，不复用过期的上下文、绑定或改写查询。召回结果可能变化。条目被淘汰、进程重启或请求引用上游托管历史时，无法这样恢复。

恢复期间如果准备失败或返回空结果，在记忆可选的情况下，Core 仍可放行新的工具调用。网关会将新工具调用的 ID 指纹加入恢复标记。下一次携带完整历史的续写可在原恢复期限内重试。

未启用 Epoch 协调时，并发续写可以共享一次准备。每个请求仍须独立接受 Core 的发送前检查和放行前检查。

网关按以下优先级识别会话标识：

| 请求头 | 发送方 | 会话归属 |
| --- | --- | --- |
| `X-PowerContext-Conversation-ID` | 接入 PowerContext 的宿主 | 头的取值（优先于其他所有来源） |
| `x-claude-code-session-id` 及 `x-claude-code-agent-id` | Claude Code | 会话，每个子代理各自独立 |
| `x-opencode-session-id` | OpenCode | 会话（子会话独立） |
| `thread-id`（仅 Responses 入口） | Codex | 线程（子代理使用独立线程 ID） |

- **共享头排除与历史哈希推导**：父子代理共享头（如 Codex `session-id`/`prompt_cache_key`、OpenCode `x-opencode-session`/`x-session-affinity`）不用于会话绑定；Claude Code 使用 Anthropic Messages API，需前端代理先转换为 Chat/Responses 并转发上述头才生效。缺少请求头时，网关基于入口、模型、开头指令及首条用户消息哈希识别携带完整历史的请求（`previous_response_id` 或 `conversation` 续接请求必须传会话头；完全同开头的会话请传显式头区分）。
- **无会话 ID 与内部回合**：未启用 Epoch 协调且无法识别会话时，组合部署默认跳过注入并记录 `context injection skipped: no conversation identity`（开启 `PC_GATEWAY_INJECTION=on` 后，有可用用户文本的新用户回合可各自独立准备；首次准备为空或失败时不注入上下文，受管路由仍须接受检查）。携带 `X-PowerContext-Turn: internal`（仅限单个大小写不敏感 `internal`，其余返回 `400 invalid_turn_header`）的请求在受管路由执行 `before_send` 检查，剥离该头后转发，不准备、不注入、不重放、不加固定指令也不采集回合。
- 启用 **Session Epoch 协调**（`PC_GATEWAY_STATE_TOKEN`）后，压缩、摘要等内部请求须携带与普通回合相同的会话 ID。可信 Session 适配器开启的 Epoch 同一时间只允许一个请求执行。缺少会话 ID、没有匹配的 Epoch 或 Epoch 已被其他请求占用时，网关在向上游发送请求前返回 `409 epoch_conflict`。若提供了会话请求头但无法解析出有效 ID，网关返回 `400 invalid_epoch_context`。
- 网关按 Epoch 句柄分别缓存准备好的上下文和复用绑定。同一 Epoch 内的工具调用可跨执行版本复用绑定。切换 Epoch 后，即使历史消息和工具调用 ID 完全相同，也会使用独立的缓存。若 Core 在网关运行期间重启，模型请求会返回 HTTP 503 和 `detail: gateway_restart_required`。请停止旧网关并确认进程已退出，待 Core 就绪后重新启动网关。Session 适配器需通过 Epoch 私有接口的 `GET /process` 读取新的进程代次并解析会话，再继续执行。标记为 `unknown` 的中断发送需要显式恢复。
- 网关收到上游完整响应后，若 Core 明确拒绝放行，网关会记录 `failed`。此时会话可以接受新请求或切换到另一个 Epoch。如果流式响应不完整，网关会保留 Core 的拒绝结果，但记录 `unknown`，需要显式恢复。网关不会自动重发被拒绝的请求。若 Core 暂时不可用，运行中的网关会沿用原执行身份重试释放所有权。Core 定期分批清理无人占用的 Epoch，每批最多 100 条，仅清理过期时间和最后更新时间均已过去至少 24 小时的记录。保留的 Epoch 记录（包括已关闭、已过期和前代记录）计入默认准入上限：每条 8 KiB、每个会话 64 条且 256 KiB、全局 16,384 条且 64 MiB。超过上限时，私有接口 `open` 和 `transition` 返回 HTTP 409，响应体为 `{"detail":"Gateway epoch conflict"}`。切换被拒绝后，原 Epoch 仍处于活跃状态，已有切换结果仍可读取。
- **代码证据注入**：设置 `PC_GATEWAY_INJECTION_CODE=on`（默认关闭）后，在 Scope 已配置代码仓库的前提下附带代码证据；若重放时因引用文件变更导致校验失败，网关自动丢弃旧重放并重新准备一次，不直接向客户端返回 `withhold`。

### 查看网关缓存用量

通过同一网关发送两轮请求，再用相同的 `PC_GATEWAY_LISTEN` 配置（默认 `127.0.0.1:8787`）运行命令。命令读取 `/gateway/metrics`，无需 API 密钥，也不会调用模型。计数从当前进程启动时开始累计。

```bash
pc-gateway cache
pc-gateway cache --json
```

- **Local replays**（`local.hit_replay`）统计本地重放次数，包含空结果。每次重放省去一次 Core 召回，无法据此判断上游复用了多少 token。续期失败计入 `local.failed`，即使网关复用了仍有效的记忆块。
- **Provider hits**（`provider.hit_rate`）统计已知缓存读取量的完整主响应中，读取量大于零的比例。辅助调用不计入。
- **Cached input**（`provider.token_share`）仅统计同时上报缓存读取量和输入量的响应，用缓存 token 总数除以输入 token 总数。**Usage coverage**（`provider.usage_coverage`）表示同时上报两项的响应占完整主响应的比例。缺少数据或比例无法计算时显示 `unknown`，JSON 中为 `null`。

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

### Gateway 字节容量

启动时 Gateway 从 `/v1/capabilities` 读取 `ContextProtectionCapabilities`：

- **启动校验**：要求 `check_versions`、`payload_versions`、`reuse_versions`、`reuse_families`、`enforcing` 与 `limits` 字段完整、包含 `v1` 且 `limits.payload_bytes` 为正整数。
- **恢复与生效时机。** 初次能力发现失败时两个模型入口返回 HTTP 503，后台自动重试。成功后通过重启应用配置变化。以下检查容量和绝对期限适用于受管路由。

受管 Chat 和 Responses **默认允许 1 MiB 输入**（1,048,576 字节）。如需调大，请在已有的 `POWERCONTEXT_SERVER_INFERENCE_PROTECTION` JSON 中修改输入上限，保留现有模式、目标和规则。例如，若当前 shell 已导出该配置，可用以下命令将输入上限改为 4 MiB。将修改应用到 Server 环境后，先重启 Server，再重启网关。

```bash
updated=$(printf '%s' "${POWERCONTEXT_SERVER_INFERENCE_PROTECTION:?}" | jq -ce '.max_payload_bytes = 4194304') &&
  export POWERCONTEXT_SERVER_INFERENCE_PROTECTION="$updated"
```

实际输入上限取 Core 声明的 `limits.payload_bytes`、`PC_GATEWAY_MAX_BODY_BYTES`（默认 16 MiB）与 8 MiB 三者中的最小值。网关配置为零时禁用模型输入，返回 HTTP 503 `input_capacity_disabled`。要使用超过 1 MiB 的输入，请同时升级两端。按**完整 UTF-8 JSON** 计算大小，包括历史、工具结果和内联图片的 Base64 字符串。一张 3 MiB 的图片仅编码后就已占 4 MiB，还要计算外层 JSON。强制保护模式的文本与工具检查仍会拒绝不支持的图片内容。上游限制仍然生效。

调高 `max_payload_bytes` 不会扩大模型上下文窗口。在 `enforcing` 模式下，Core 按每个请求字节至少 1 个 token 估算输入预算，再加上 `protocol_token_reserve` 和请求指定的输出上限。若 `context_window_tokens` 设为 1,000,000，即使输入上限调到 8 MiB，1.5 MiB 的文本请求仍会收到 HTTP 400 `context_window_exceeded`。

- **入口检查。** 网关检查 Content-Length 和分块读取的实际字节数。输入过大时返回 HTTP 413。网关启动时向 `/v1/capabilities` 发送 `X-PowerContext-Check-Limits: 1`。支持此能力的 Server 还会按 `http.max_request_body_bytes`（默认 16 MiB）声明 `limits.check_request_bytes`。完整的 `before_send` 请求须满足这一独立限制，包括绑定和 JSON 二次转义。
- **记忆召回。** 网关先为渲染后的客户端请求和固定指令预留空间，单次准备上限为 8,192 字节，扣除分隔符后不足 512 字节则跳过本次准备。注入或重放后再次核对实际正文和检查请求的大小。若记忆块放不下，网关会移除整个块，将完整原请求重新提交 Core 审核。遇到模型窗口拒绝，仅在 Core 同时明确返回 `context_window_exceeded` 和 `optional-context-does-not-fit` 时才能这样处理。必须提供记忆的目标仍须满足该要求。用户原文、图片和工具输出均不裁剪。若原请求仍超过任一字节上限，发送模型前返回 HTTP 403 `request_payload_too_large`。
- **内存预算。** 进程在能力发现时按可用内存的三分之一计算预算，并计入可见的 cgroup 限制。受管输入按正文长度的 16 倍加 JSON 结构开销预留内存，分块输入逐步预留。前缀和沉淀任务共用此预算。单个请求超过总预算时返回 HTTP 413 `request_body_too_large`，并发占满预算时返回 HTTP 503 `capacity_busy`。
- **响应缓冲上限**：固定长度与 chunked/SSE 上游响应默认缓冲上限均为 `1 MiB`（传输层显式配置可进一步收紧；输入 `payload_bytes` 不控制输出额度，且 Core 自身检查上限可能更低；UDS 客户端的 `8 MiB` RPC 上限仅用于内部通信）。响应超限时丢弃响应体，返回 HTTP `400 response_buffer_limit_exceeded`，不释放前缀也不重发。已经按[流式回复](#流式回复)提前转发的回复除外：那种回复会转发到结束，缺少的是沉淀和放行记录。执行记录记为 `Withheld` 与 `PossiblySent`，上游仍可能已计费。较小的完整响应仍须通过 `before_release` 后方可释放。
- **并发、超时与停机排空**：
  - 透明 Core/MCP 转发继续使用部署正文上限，不占用模型输入额度。
  - `PC_GATEWAY_MAX_CONCURRENT`（默认 `64`）分别独立限制模型调用与 fallback 调用并发（活跃 fallback SSE 不占用模型名额，两类合计上限为配置值两倍；`/healthz` 豁免）。模型并发许可覆盖 HTTP/1 连接与本地交付直至响应缓冲写入完毕（响应声明 `Connection: close`）；fallback 许可随响应 body 持有直至 drop，保留认证、keep-alive 与流式转发。
  - 受管模型调用受单调总期限约束（`PC_GATEWAY_REQUEST_TIMEOUT_SECONDS`，默认 `180` 秒，`1..=86400` 整数，覆盖入口、执行与本地交付）；到期直接终止连接并尽力返回错误 JSON（可能截断部分响应）。检测到客户端断连时以 `request_cancelled` 停止本地处理，转发中的回复已经完整之后除外（见[流式回复](#流式回复)）。静默断网由该请求总期限兜底。已确认的终态与发送事实予以保留（如 `ReleaseAuthorized`、`ResponseReceived`），取消不触发重发。
  - `ExecutionSnapshot::local_delivery` 以 `NotStarted`、`InProgress`、`Completed` 与 `Interrupted(reason)` 跟踪本地交付（拒绝与生命周期错误不触发交付）。provider 请求与 HTTP Core RPC 均使用新建 HTTP/1 连接，UDS Core 客户端保留有界空闲池。Gateway 收到停机信号后最多优雅排空 `PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS`（默认 `25` 秒，`1..=86400` 整数），总退出时限为 `PC_GATEWAY_SHUTDOWN_EXIT_SECONDS`（默认 `30` 秒，`1..=86400` 整数，且必须严格大于 `PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS`）；非法或非 UTF-8 超时值会导致启动失败并以退出码 2 退出。
  - fallback 入口对已知 `Content-Length` 超限返回 `413`；未知长度流超限在传输中途返回 `502`（前缀可能已到达 Core，Gateway 不会为统一状态码而整包缓冲 MCP 流）。上述配置均为逐正文上限与分类型并发限制，不构成进程总内存（RSS）硬上限。

### 复用缓存前缀抽取记忆

网关与 Server 同机部署时，抽取已沉淀回合的 Atomic Memory 可复用上游供应商为 Agent 会话保留的提示词缓存，避免重复发送历史对话。

- **开关配置**：网关默认对受支持上游开启前缀抽取；通过 `PC_GATEWAY_PREFIX_EXTRACTION=on|off` 显式控制（其他值拒绝启动）。
- **OAuth 订阅限制**：仅 `codex` 订阅支持前缀抽取，且要求 Core 处于非 `enforcing` 模式（消耗订阅账号额度，不传输出上限）。

- **网关配置**：设置 `PC_GATEWAY_SEDIMENT=on` 开启回合沉淀（默认关闭）。网关在内存中缓存每个回合终止响应对应的实际请求与输出（上限 30 分钟、64 个回合或总计 64 MiB，超限淘汰最早回合回退普通抽取），并在沉淀 Source 元数据中记录不透明句柄及终止响应的输入/输出 Token 数（Chat 需要会话 ID 和单条完整文本，独立路由还支持能完整重建并以 `stop` 结束的流式回复；原始请求与响应本身不入 Source/证据/日志）。沉淀 Source（投影 `gateway-turn-text.v2`）完整保留步骤、工具参数/输出/错误及未知条目（剔除推理密文、ID 等传输元数据，二进制记为字节数占位，不含网关注入块）。单段按 Core 字符估算上限为 `50,000` Token（若 Server 的 `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_INPUT_TOKENS_LIMIT` 默认 `64,000` 更低则以其为准；注意不要把 Server 上限设在 50,000 附近或更低，否则加上抽取指令与元数据后必然超限）。超大回合按步骤边界拆段后通过 `POST /v1/sources/content/batch` 原子写入（要求 `/v1/capabilities` 包含 `context_protection.limits.capture_batch_sources`，超段数或缺失能力时不沉淀）。
- **Server 配置**：设置 `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL` 指向网关地址（网关启用密钥时同时配置 `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_HEADERS='{"Authorization":"Bearer <PC_GATEWAY_API_KEY>"}'`），并保留常规生成模型作为回退路径。配置回连地址后，Server 默认使用 `one_pass` 模式整理 Atomic Memory（可通过 `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PROCESSING_MODE` 显式设为 `per_candidate` 或 `one_pass`）。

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
