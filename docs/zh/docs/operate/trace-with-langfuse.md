---
title: 用 Langfuse 查看 trace
description: 通过标准 OTLP 配置，将 PowerContext 的传输、应用与模型调用 Trace 导出到 Langfuse。
---

# 用 Langfuse 查看 trace

PowerContext 为传输层与业务层操作导出 OpenTelemetry span。启用 tracing 后，generation 与 embedding 调用也会纳入同一条 trace，便于串联请求、Memory 操作与底层模型调用。

本文介绍如何通过标准 OTLP 端点将 span 导出到 [Langfuse](https://langfuse.com)。无需改动代码或引入 Langfuse SDK，只需将 [用 Phoenix 查看 trace](trace-with-phoenix.md) 中的 OTLP 环境变量指向 Langfuse。

## 前置条件

准备一台可运行 PowerContext Server 的 Linux 或 macOS 主机，确认已安装以下工具且本机端口 `3000` 与 `8000`（Server 默认端口）未被占用：

```bash
git --version
docker info
docker compose version
uv --version
```

（macOS 需启动 Docker Desktop，并同时具备 `Bash`、`curl` 与 `python3`。）

## 启动 Langfuse

Langfuse 自托管通过 Docker Compose 启动 web、worker、PostgreSQL、ClickHouse、Redis 和 MinIO。仓库默认 Compose 文件包含仅供单机临时体验的默认密钥；如果实例可能被他人访问或长期运行，启动前请替换其中标有 `CHANGEME` 的密码与密钥：

```bash
git clone https://github.com/langfuse/langfuse.git
cd langfuse
docker compose up -d
```

打开 <http://localhost:3000> 完成用户、Organization 与 Project 初始化，在 Project 设置中生成 API Key 并记录 Public Key（`pk-lf-...`）与 Secret Key（`sk-lf-...`）。

- **版本要求**：OTLP 端点需要 Langfuse v3.22.0 及以上版本（本文基于 4.10.0 验证）。
- **无头初始化**：如需可复现的本地配置，可通过 [headless initialization](https://langfuse.com/self-hosting/headless-initialization) 环境变量自动创建项目与密钥。
- **使用 Langfuse Cloud**：跳过本地 Compose 启动步骤，将下文中的 `http://localhost:3000` 替换为对应区域 URL（如 `https://cloud.langfuse.com` 或 `https://us.cloud.langfuse.com`）。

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

Langfuse 使用由 Project Key 编码的 HTTP Basic 认证接收 OTLP 请求。在**终端 A** 中配置环境变量并启动 Server（`powercontext server run` 会保持前台运行）：

```bash
export LANGFUSE_PUBLIC_KEY=pk-lf-replace-me
export LANGFUSE_SECRET_KEY=sk-lf-replace-me
LANGFUSE_AUTH=$(printf '%s:%s' "$LANGFUSE_PUBLIC_KEY" "$LANGFUSE_SECRET_KEY" | base64 | tr -d '\n')

export POWERCONTEXT_SERVER_TRACING_ENABLED=true
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:3000/api/public/otel
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Basic ${LANGFUSE_AUTH},x-langfuse-ingestion-version=4"
export OTEL_SERVICE_NAME=powercontext-server
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4.1-mini
powercontext server run
```

- **端点自动拼接**：OpenTelemetry SDK 会自动在 `OTEL_EXPORTER_OTLP_ENDPOINT` 后追加 `/v1/traces`（发送至 `http://localhost:3000/api/public/otel/v1/traces`，使用 OTLP over HTTP 协议）。
- **即时摄入头**：附加 `x-langfuse-ingestion-version=4` 可让 span 立即进入 Langfuse 处理流程；缺少该头时摄入可能延迟数分钟。
- **凭据安全**：PowerContext 不会在日志中记录模型凭据或 exporter 请求头。

在**终端 B** 中设置连接地址（若 Server 启用了鉴权，请同时导出具备 `server.observe` 权限的 `POWERCONTEXT_CLIENT_API_TOKEN`）：

```bash
export POWERCONTEXT_BASE_URL="${POWERCONTEXT_BASE_URL:-http://127.0.0.1:8000}"
export POWERCONTEXT_CLIENT_SERVER_URL="$POWERCONTEXT_BASE_URL"
```

按以下顺序确认服务状态与能力：

1. 执行 `powercontext --json ready`（或检查 `/health/ready`），自动化脚本应确认返回的 `status` 字段为 `ready`。
2. 执行 `powercontext capabilities`，确认输出包含 `Memory extraction: enabled`。
3. 触发下文的 `flush_memory` 请求，并在 Langfuse **Traces** 视图中确认出现 `chat <model>` observation，验证完整推理与 tracing 链路就绪。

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
    --data "{\"title\":\"Langfuse tracing example\",\"summary\":\"Scope for tracing verification\",\"idempotency_key\":\"${POWERCONTEXT_IDEMPOTENCY_KEY}\"}" \
    "${POWERCONTEXT_BASE_URL}/v1/scopes" \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["scope_id"])'
)"
: "${POWERCONTEXT_SCOPE_ID:?创建 Scope 失败，请检查响应和鉴权后重试}"
export POWERCONTEXT_SCOPE_ID
```

若需检查创建请求的 HTTP 状态与 `X-PowerContext-Request-ID`，可用 `curl -i` 单独运行该请求。随后采集一条 Source 并触发 flush：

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

## 在 Langfuse 中查看 trace

span 采用批量导出，发送请求后稍等几秒再刷新 <http://localhost:3000> 的 **Traces** 视图。Langfuse 以根 span 命名 trace，因此本次 flush 显示为 `HTTP flush_memory`，各层级 observation 对应关系如下：

| Observation | 类型 | 含义 |
| --- | --- | --- |
| `HTTP flush_memory` | SPAN | 入站 HTTP 请求。`metadata.attributes.powercontext.request.id` 与响应头 `X-PowerContext-Request-ID` 一致。 |
| `powercontext flush_memory` | SPAN | 业务层操作，与传输方式无关。 |
| `memory.flush` | SPAN | 处理 Source window 的 Runtime stage（`scope.context`、`scope.lock`、`memory.search`、`context.build` 等 stage 同为 SPAN）。 |
| `memory_extraction run` | AGENT | 单次 generation 任务（Langfuse 读取 span 的 `logfire.msg` 属性命名，对应 Pydantic AI 的 `invoke_agent memory_extraction`）。 |
| `chat <model>` | GENERATION | 发往模型供应商的请求，包含模型名、耗时及 `input`/`output`/`total` token 用量。 |

- **其他任务与协议**：其他 generation 任务沿用相同命名（如 `experience_incubation run`、`memory_rerank run`）。MCP 请求以 `MCP mcp.tools.call` 为根，下挂工具名 `TOOL` 与 `powercontext <operation>` span；readiness 检查默认不生成 trace。定时后台任务以独立 trace 上报，详见[用 Phoenix 查看 trace](trace-with-phoenix.md)。
- **定位与排障**：span 属性保存在 `metadata.attributes.<name>`（资源属性位于 `resourceAttributes.<name>`），可通过响应头 `X-PowerContext-Request-ID` 过滤 `attributes.powercontext.request.id` 精准查找单次请求。失败操作附带 `ERROR` 级别与 `attributes.error.type`。
- **成本统计**：Langfuse 根据模型名称匹配定价规则推算成本；若模型未在内置列表中，可在 Project 模型设置中手动补充定义以汇总成本。

## 隐私边界与停止服务

PowerContext 在推理埋点时默认关闭内容记录，仅导出模型标识、Token 用量、耗时与错误类型，不导出 prompt、模型响应、Memory 正文、搜索 query 与向量（input/output 面板仅显示消息 `role` 与 `part` 类型）。

PowerContext 不向 Langfuse 写入 `user`、`session` 或 `tag` 属性，请通过 metadata 字段筛选 trace。

停止本地 Langfuse 服务：

```bash
docker compose down
```

如需一并清理已存储的 trace 数据，追加 `-v` 参数。注意 span 名称与属性遵循 Pydantic AI 的 GenAI 语义约定，跨大版本升级该依赖时可能发生变化。
