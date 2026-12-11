---
title: 用 Phoenix 查看 trace
description: 将 PowerContext 的传输、应用与模型调用 Trace 导出到本地 Phoenix 容器。
---

# 用 Phoenix 查看 trace

PowerContext 为传输层与业务层操作导出 OpenTelemetry span。启用 tracing 后，generation 与 embedding 调用也会纳入同一条 trace，便于串联请求、Memory 操作与底层模型调用。

本文介绍如何将这些 span 发送到本地运行的 [Phoenix](https://github.com/Arize-ai/phoenix) 容器。

## 前置条件

准备一台可运行 PowerContext Server 的 Linux 或 macOS 主机，确认已安装 `docker` 与 `uv`（以及 `Bash`、`curl`、`python3`），并确保本机端口 `6006` 与 `8000`（Server 默认端口）未被占用：

```bash
docker info
uv --version
```

（macOS 需先启动 Docker Desktop。）

## 启动 Phoenix

如果已启用[参考监控环境](reference-observability-stack.md)，`powercontext observability up` 会自动启动 Phoenix 并输出地址，`check --exercise` 会直接校验追踪链路，无需执行本节手工命令。

手动启动独立 Phoenix 实例时，在以下两种模式中**二选一**（不要重复执行同名容器命令；建议固定明确镜像标签以保持端口和界面一致）：

- **临时容器**（容器删除后数据清空）：

  ```bash
  docker run -d --name powercontext-phoenix -p 6006:6006 arizephoenix/phoenix:20.1.0
  ```

- **持久化卷容器**（通过命名卷保留 `PHOENIX_WORKING_DIR` SQLite 数据；更多选项见 [Phoenix 存储配置文档](https://arize.com/docs/phoenix/self-hosting/deployment-options/docker)）：

  ```bash
  docker volume create powercontext-phoenix-data
  docker run -d --name powercontext-phoenix -p 6006:6006 \
    -e PHOENIX_WORKING_DIR=/mnt/data \
    -v powercontext-phoenix-data:/mnt/data \
    arizephoenix/phoenix:20.1.0
  ```

Phoenix UI 与 OTLP/HTTP 接收端共用端口 `6006`。本文使用 OTLP/HTTP exporter，无需开放 OTLP/gRPC 端口 `4317`。

> [!NOTE]
> 打开 <http://localhost:6006> 或请求 `GET /v1/traces` 返回 HTTP 200 仅说明服务可达；span 是否写入成功需在 UI 中查询 trace 确认。

## 安装导出依赖

录制并导出 OTLP span 需要安装 `tracing-otlp` 可选依赖（未安装时启用 tracing 会在启动阶段直接报错）：

```bash
uv tool install --python ">=3.11,<3.15" --force "powercontext[cli,server,tracing-otlp] @ git+https://github.com/oceanbase/powercontext.git@master"
```

> [!NOTE]
> 上述命令会从 `master` 拉取最新代码并重建 `uv tool` 环境。如果是为已有运行中的 Server 开启 tracing，必须在**该 Server 实际使用的 Python 环境**中安装 `cli`、`server` 与 `tracing-otlp` 并重启进程：
> - 前台运行：`Ctrl+C` 停止后重新安装并运行 `powercontext server run --env-file /path/to/powercontext.env`。
> - `systemd` / `Supervisor` 托管：确认服务指向更新后的 `powercontext` 可执行文件后通过管理器重启。

## 配置并启动 Server

先按[启用 Memory 提取与向量搜索](../get-started/configure-models.md)准备好 generation model 与供应商凭据（下文以 `openai:gpt-4.1-mini` 为例，请替换为账户可用模型）。

在**终端 A** 中启用 tracing 并启动 Server（`powercontext server run` 会保持前台运行）：

```bash
export POWERCONTEXT_SERVER_TRACING_ENABLED=true
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006
export OTEL_SERVICE_NAME=powercontext-server
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4.1-mini
powercontext server run
```

- **端点自动拼接**：OpenTelemetry SDK 会自动在 `OTEL_EXPORTER_OTLP_ENDPOINT` 后追加 `/v1/traces`（即 `http://localhost:6006/v1/traces`）。
- **鉴权与安全**：若 Phoenix 开启鉴权，通过 `OTEL_EXPORTER_OTLP_HEADERS` 配置请求头；PowerContext 不会在日志中记录模型凭据。

完整链路验收分为以下三层：

| 检查 | 验证范围 |
| --- | --- |
| 打开 <http://localhost:6006>，或检查 HTTP 路由可访问 | Phoenix UI 与 HTTP 服务已启动（尚未验证 span 写入） |
| 启动 Server 后发送请求，并在 Phoenix UI 中查询到对应 span | OTLP/HTTP exporter 已正常发送，Phoenix 已完成接收、存储与查询 |
| `flush_memory` 成功，并在对应 Trace 中看到 `chat <model>` generation span | PowerContext 实际推理与 tracing 完整链路可用 |

在**终端 B** 中设置连接地址（若 Server 启用了鉴权，请同时导出具备 `server.observe` 权限的 `POWERCONTEXT_CLIENT_API_TOKEN`）：

```bash
export POWERCONTEXT_BASE_URL="${POWERCONTEXT_BASE_URL:-http://127.0.0.1:8000}"
export POWERCONTEXT_CLIENT_SERVER_URL="$POWERCONTEXT_BASE_URL"
```

按以下顺序执行检查：

1. 运行 `powercontext --json ready`（或检查 `/health/ready`），自动化脚本应确认 `status` 为 `ready`。
2. 运行 `powercontext capabilities`，确认输出包含 `Memory extraction: enabled`。
3. 执行下文的 `flush_memory` 请求，并在 Phoenix UI 中确认对应 Trace 包含 `chat <model>` span。

## 触发一次推理请求

在**终端 B** 中创建测试 Scope、写入 Source 并执行 `flush_memory`（Memory 提取发生在 `flush` 阶段）。

> [!NOTE]
> 若 Server 已启用鉴权，请先导出 `POWERCONTEXT_CLIENT_API_TOKEN`：创建 Scope 需 `server.admin` 权限，写入 Source 与 `flush` 需该 Scope 的 `scope.contribute` 权限。

```bash
export POWERCONTEXT_BASE_URL="${POWERCONTEXT_BASE_URL:-http://127.0.0.1:8000}"
export POWERCONTEXT_IDEMPOTENCY_KEY="tracing-example-$(date +%s)-$"

if [[ -n "${POWERCONTEXT_CLIENT_API_TOKEN:-}" ]]; then
  POWERCONTEXT_AUTH_ARGS=(--header "Authorization: Bearer ${POWERCONTEXT_CLIENT_API_TOKEN}")
else
  POWERCONTEXT_AUTH_ARGS=()
fi

POWERCONTEXT_SCOPE_ID="$(
  set -o pipefail
  curl --fail --silent --show-error \
    "${POWERCONTEXT_AUTH_ARGS[@]}" \
    --header 'content-type: application/json' \
    --data "{\"title\":\"Phoenix tracing example\",\"summary\":\"Scope for tracing verification\",\"idempotency_key\":\"${POWERCONTEXT_IDEMPOTENCY_KEY}\"}" \
    "${POWERCONTEXT_BASE_URL}/v1/scopes" \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["scope_id"])'
)"
: "${POWERCONTEXT_SCOPE_ID:?创建 Scope 失败，请检查响应和鉴权后重试}"
export POWERCONTEXT_SCOPE_ID
```

若需查看创建请求的 HTTP 状态与 `X-PowerContext-Request-ID`，可用 `curl -i` 单独运行该请求。随后采集一条 Source 并触发 flush：

```bash
export POWERCONTEXT_SOURCE_ID="tracing-example-$(date +%s)-$"

curl --fail --show-error -i -X POST "${POWERCONTEXT_BASE_URL}/v1/sources/content" \
  "${POWERCONTEXT_AUTH_ARGS[@]}" \
  -H 'content-type: application/json' \
  -d "{\"scope_id\":\"${POWERCONTEXT_SCOPE_ID}\",\"source_id\":\"${POWERCONTEXT_SOURCE_ID}\",\"content\":\"I always book aisle seats.\"}"
```

```bash
curl --fail --show-error -i -X POST "${POWERCONTEXT_BASE_URL}/v1/memory/flush" \
  "${POWERCONTEXT_AUTH_ARGS[@]}" \
  -H 'content-type: application/json' \
  -d "{\"scope_id\":\"${POWERCONTEXT_SCOPE_ID}\"}"
```

## 在 Phoenix 中查看 trace

span 采用批量导出，发送请求后稍等几秒再打开 <http://localhost:6006>，选择 `default` project 下 `powercontext-server` 最新的 trace。配置了兼容的 embedding model 与 vector index 时，完整树结构如下：

```text
HTTP flush_memory
└── powercontext flush_memory
    ├── scope.context
    ├── scope.lock
    └── memory.flush
        ├── invoke_agent memory_extraction
        │   └── chat <model>
        ├── embeddings <model>
        └── memory.commit
```

| Span | 含义 |
| --- | --- |
| `HTTP flush_memory` | 入站 HTTP 请求，`powercontext.request.id` 与响应头 `X-PowerContext-Request-ID` 一致。 |
| `powercontext flush_memory` | 业务层操作，与传输层协议无关。 |
| `memory.flush` | 处理 Source window 的 Runtime stage，实际触发抽取时推理 span 嵌套在其下。 |
| `invoke_agent memory_extraction` | 单次 generation 任务名称（标识用途，非模型名）。 |
| `chat <model>` | 发往模型供应商的请求，包含 Token 用量与耗时。 |
| `memory.commit` | 原子提交已准备好的 Memory 写入并推进 Source cursor 的事务。 |

Scope 相关操作还会在业务层下挂载以下内部 stage span（只读查询不获取写锁，无 `scope.lock`）：

| Span | 含义 |
| --- | --- |
| `scope.context` | 从配置 provider 解析 Scope 上下文；内置 provider 耗时接近零，外部 provider 存在 I/O 时可见。 |
| `scope.lock` | 等待 Scope 写锁直到获取成功；`powercontext.scope.lock.contended` 标记进入时是否发生争用。 |
| `memory.capture` | 解析并持久化单条 Content Source（不含 Source 标识或正文）。 |
| `memory.flush` | 在 `flush_memory` 或定时激活下处理有界 Source window；空窗口（no-op）不产生推理或提交子 span。 |
| `memory.commit` | 原子应用 Memory plan 与 cursor 更新，仅记录 entry-version 数量，不记录标识或正文。 |
| `memory.search` | `search_memory` 或 `prepare_context` 中的 Memory 检索；若配置了 embedding/rerank 则嵌套其下。 |
| `memory.rerank` | 实际重排调用；使用模型重排时会嵌套 `invoke_agent memory_rerank`。 |
| `experience.search` | `prepare_context` 中的 Experience 召回（即使未配置独立召回也会记录该阶段）。 |
| `experience.incubation` | 进程内 Experience 孵化操作。 |
| `context.build` | 根据召回候选同步筛选并渲染最终 prepared context 的步骤。 |

- **其他推理任务**：`experience_incubation`、`experience_generation`、`skill_generation`、`handoff_generation` 与 `memory_rerank` 沿用相同命名；配置 embedding model 后，向量请求作为 `embeddings <model>` 挂在触发操作下。
- **MCP 与健康检查**：MCP 请求以 `MCP mcp.tools.call` 替代 `HTTP` 根 span；readiness 探活默认不生成 trace，避免健康检查产生单 span 噪音。

## 后台 Worker span

每次 Scope Worker 调用（含定时调度与显式 flush）均开启独立 trace，根 span 的 `powercontext.operation.unit` 为 `background`，不继承 HTTP/MCP trace。

Memory、Topic Memory、Experience 与 Profile 共用以下生命周期 span：

| Span | 含义 |
| --- | --- |
| `artifact_processing.worker` | 单次有界 Scope 调用，涵盖进程拉起至持久化完成确认。 |
| `artifact_processing.worker.start` | 创建并启动隔离的 Worker 子进程。 |
| `artifact_processing.worker.wait` | 等待子进程返回或本次调用超时。 |
| `artifact_processing.worker.acknowledge` | 核对当前 fence 及分配的请求代数是否已持久化确认。 |

- 仅当请求已持久化确认（含已确认的 NOOP）时，根 span 记为 `success`；子进程正常退出但未持久化确认时记为 `failure`；其他状态包括 `cancelled`、`cursor_conflict` 与 `head_conflict`。每次重试产生新的独立根 span。
- 生命周期 span 记录 `powercontext.artifact_processing.family`，失败根 span 附带 `powercontext.artifact_processing.failure` 类别（如 `timeout`、`worker_failed`、`missing_durable_acknowledgement`、`leadership_lost`），不含 Scope ID、request ID、Source 数据或模型正文。推理在隔离子进程中运行，因此模型 span 不会挂入父进程生命周期 trace。

## 隐私边界与容器管理

PowerContext 在推理埋点时默认关闭内容记录，span 仅保留模型标识、Token 用量、耗时与错误类型，不导出 prompt、模型响应、Memory 内容或向量（消息属性仅含结构不含正文）。

按需停止、重启或清理 Phoenix 容器：

```bash
# 暂停容器（保留数据）
docker stop powercontext-phoenix

# 恢复容器
docker start powercontext-phoenix

# 删除容器（若未使用持久化卷会一并清除 trace 数据）
docker rm -f powercontext-phoenix

# 仅在确认不再需要历史数据时删除命名卷
docker volume rm powercontext-phoenix-data
```

span 名称与属性遵循 Pydantic AI 的 GenAI 语义约定，跨大版本升级该依赖时可能发生变化。
