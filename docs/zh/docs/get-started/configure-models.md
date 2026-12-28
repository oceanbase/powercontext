---
title: 配置模型与完整记忆
description: 理解 Generation、Embedding、后台调度及各制品的触发条件，验证模型驱动的记忆处理。
---

# 配置模型与完整记忆

[快速开始](quickstart.md)默认通过向导配置完整记忆。本页说明需要准备的模型 API、各能力的触发条件，以及保存配置后的策略与验收步骤。

## 模型连接怎么选

运行 `powercontext config init --language zh --output .env`，选择完整记忆或自定义能力。向导按所选能力收集连接信息；API 协议指模型服务商的接口协议，与你使用的 Coding Agent 无关。

| 连接 | 用途 | 需要准备 |
| --- | --- | --- |
| Generation | Memory 提取、Topic Memory、Profile、Experience 和 Skill 生成 | 服务支持的协议、完整 Base URL、API key、生成模型名 |
| Embedding | 语义检索与向量索引 | Embedding API 地址、凭据、模型名、模型实际支持的维度 |
| Rerank（可选） | 对检索候选进一步排序 | 按向导选择复用生成连接或单独配置重排连接 |

配置要点：

- **基础记忆与已有订阅**：基础记忆不要求独立 Generation API（Agent 通过 MCP 显式保存内容，Server 不自动处理普通 Source）。想用 Codex、Claude Code 等已有订阅代替 API key，见[使用已有订阅](#使用已有订阅)。
- **协议选择**：“OpenAI-compatible Chat Completions”“OpenAI Responses”与“Anthropic-compatible Messages”对应不同接口协议，请按模型服务商实际提供的协议选择（第三方 OpenAI 兼容服务选 OpenAI-compatible）。向导只保存配置，连通性与额度在启动后通过 `ready` 和实际处理检验。
- **Embedding 与 Profile ID**：Embedding 可与 Generation 共用地址和凭据，但通常使用不同模型；向量维度必须与模型实际输出一致。Embedding Profile ID 标识模型、维度与向量约定，首次使用接受默认建议即可，复用已有向量数据时请保持 ID 和维度不变。

以 OpenAI provider 为例，模型标识采用 `provider:model-name` 格式（请替换为所选 provider 实际支持的模型名）：

```dotenv
OPENAI_API_KEY=<从受保护的环境或 secret manager 提供>
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4.1-mini
```

## 向已初始化的部署添加生成模型

如果同时首次启用 Embedding，请先按[在线向量补算](../operate/vector-backfill.md)准备向量存储。两个模型可以写在同一份环境文件里，后续步骤无需修改。

首次启动时未配置模型的部署，在后续添加 Generation 时会保留其 Scope、Source 和 Memory。添加模型只会新增 Processing 能力，
不会撤回部署已经拥有的任何能力。SQLite 和嵌入式 seekDB 由单个进程独占整库，因此 Server 会在下次启动时记录新能力。
如果只新增 Generation，可以直接以新配置启动。这次启动会运行已登记的 Processing 配置切换：使先前进程留下的 Lease 失效，
并像下文的离线切换一样记录证据。SQLite 会先照常备份；嵌入式 seekDB 这一步没有恢复点。如果启动中断，
下次以相同配置启动会继续完成切换。记录任何内容之前，启动会先组合所配置的运行时，并检查 Worker 所需的身份。
Server 无法据此启动的配置（例如未登记的 Family 名称，或缺少对应模型的调度）会被拒绝，声明和日志保持原样，
原先可用的配置仍可启动。保持无模型配置的部署不受影响，其已记录的声明不会改变。

其他所有变更仍走离线切换：撤回能力（例如移除某个模型）、修改 Supervisor 模式或绑定，
以及 OceanBase 上的任何变更（单个实例无法证明其他实例已经停止）。
备份数据库并停止旧 Server、Worker 和写入，然后依次执行 `plan`、`apply` 和 `verify`。
每一步都必须加载新配置，来源可以是 `--env-file` 或当前目录下发现的 `.env`；三步必须使用同一个新的 migration ID，因为计划与两者绑定。

```shell
powercontext server processing-migrate --action plan --env-file powercontext.env \
  --migration-id remove-generation-1 --backup auto
powercontext server processing-migrate --action apply --env-file powercontext.env \
  --migration-id remove-generation-1 --plan-id <plan_id> --backup auto --maintenance-confirmed --yes
powercontext server processing-migrate --action verify --env-file powercontext.env \
  --migration-id remove-generation-1
```

- **执行校验**：`plan` 输出 `apply` 所需的 `plan_id`。非交互运行 `apply` 缺少 `--plan-id`、`--backup` 或 `--yes` 时返回 `confirmation_required`；migration ID 与 `plan` 不一致时返回 `plan_changed`。
- **启动时机与限制**：离线切换后，等 `verify` 报告 `"server_ready": true` 再用新配置启动 Server。已存储向量的数据库也走同一套切换：每一步加载的配置中，除了新的 Generation 设置，还要保留创建这些向量的 Embedding 设置；Embedding Profile 缺失或与库中不一致时，切换会以 `embedding_profile_mismatch` 停止，切换前已存储的向量仍可检索。交互式确认与中断恢复见[后台处理状态迁移](../operate/artifact-processing-migration.md)。

## 使用已有订阅

Server 可复用你已有的订阅代替 Generation API key，用于生成 Memory、Experience 和 Profile。支持 Codex CLI、Claude Code、GitHub Copilot、Grok CLI、Gemini CLI、Qwen Code 和 Kimi Code。

先在 Server 主机准备好订阅登录凭据，再在 `.env` 中配置对应 provider 前缀（向导暂不提供订阅选项，以 Codex CLI 为例）：

```dotenv
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-codex:<model-name>
```

不要设置 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL` 和 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS`。切换前确认以下适用范围：

- **不支持的能力**：不支持 Topic Memory 和 Dream，请先移除显式的 Topic Memory 处理或调度配置。
- **推理保护与 Embedding**：内置[推理保护](../operate/inference-protection.md)保持默认 `disabled`；Embedding 仍需单独配置连接。
- **额度与权限**：生成请求计入订阅用量限额，账号需具备所选模型的使用权限。

各订阅的模型前缀、登录方式与续期见[复用已有订阅凭据](../../development/pydantic-ai-inference.md#复用已有订阅凭据)。

## 各记忆能力的触发条件

| 能力 | 自动产生内容的条件 |
| --- | --- |
| Memory | 普通 Source 已采集、Generation 可用、Memory 处理调度启用 |
| Topic Memory | 有可归纳的 Source、Generation 满足 Topic 的配置要求、Topic 调度启用 |
| Profile | Generation 和 Profile 调度启用，且目标 Scope 的生成策略已启用 |
| Experience | 具有任务结果语义的 `task-outcome` Source；产生候选，默认进入人工审核 |
| Skill | 按需触发生成；没有“聊一句就自动生成 Skill”的固定调度 |
| 语义检索 | Embedding 可用、模型与已有向量 Profile/维度一致 |

Memory、Topic Memory 和 Experience 各有独立检查周期，Profile 使用独立 cron；调整时需配合修改单次请求超时与 Worker 总超时。

Experience 与 Skill 的审核流程见[经验工作流](../workflows/create-and-review-experience.md)与[Scope 画像](../workflows/use-profiles.md)。

## 启动后检查

在 Server 终端校验并启动服务：

```bash
powercontext config validate --env-file .env
powercontext server run --env-file .env
```

在另一终端仅加载客户端环境并检查状态（无需暴露含模型凭据的 Server `.env`）：

```bash
set -a
. ./.env
set +a
powercontext ready
powercontext capabilities
```

- **就绪状态**：`ready` 返回 `degraded` 说明模型配置或连通性异常。
- **检索能力**：`capabilities` 若只有 `auto, fts` 而缺少 `vector, hybrid`，请检查 Embedding 连接、Profile ID 和向量维度。

## 为 Scope 启用 Profile 策略

先按[快速开始](quickstart.md#3-创建-scope-并安装-codex-插件)创建并绑定真实 Scope，再重新加载客户端环境。

以下示例为 Codex Scope 启用“生成后人工审核”（Claude Code 请将首行换为 `POWERCONTEXT_CLAUDE_SCOPE_ID`），仅在 404 时用版本 `0`：

```bash
export POWERCONTEXT_TEST_SCOPE_ID="$POWERCONTEXT_CODEX_SCOPE_ID"
python3 - <<'PY'
import json
import os
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

base = os.environ["POWERCONTEXT_CLIENT_SERVER_URL"].rstrip("/")
scope = quote(os.environ["POWERCONTEXT_TEST_SCOPE_ID"], safe="")
url = f"{base}/v1/scopes/{scope}/profile-policy"
headers = {
    "Authorization": "Bearer " + os.environ["POWERCONTEXT_CLIENT_API_TOKEN"],
    "Content-Type": "application/json",
}
try:
    with urlopen(Request(url, headers=headers), timeout=30) as response:
        version = json.load(response)["version"]
except HTTPError as error:
    if error.code != 404:
        raise
    version = 0
payload = json.dumps({
    "generation_enabled": True,
    "activation_mode": "review_required",
    "expected_version": version,
}).encode()
with urlopen(Request(url, data=payload, headers=headers, method="PUT"), timeout=30) as response:
    print(json.dumps(json.load(response), indent=2))
PY
```

- **并发版本校验**：发生版本冲突时请重新读取再更新，不要固定传入 `expected_version: 0`。
- **生成时机**：启用策略不会立即生成内容，而是按 cron 处理有新 Source 的 Scope（审核模式先生成 Candidate）。需要立即验证时，按[Scope 画像](../workflows/use-profiles.md)调用 Profile flush。

## 验证真实提取与召回

主验收按[快速开始](quickstart.md#4-按所选模式验收记忆)完成：

1. Agent 普通输入进入绑定 Scope 的 Source。
2. Topic Memory 出现对应主题和证据。
3. 第二条相关输入进入 Source 后，检查主题内容或修订是否反映更新。
4. 新会话使用同一 Scope 召回并返回 citation。

如需单独诊断 Memory 自动提取，在真实 Source 入库后调用 flush：

```bash
curl -fsS -X POST "$POWERCONTEXT_CLIENT_SERVER_URL/v1/memory/flush" \
  -H "Authorization: Bearer $POWERCONTEXT_CLIENT_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"scope_id\":\"$POWERCONTEXT_CODEX_SCOPE_ID\"}"
```

然后列出当前记忆：

```bash
curl -fsS -X POST "$POWERCONTEXT_CLIENT_SERVER_URL/v1/atomic-memory/list" \
  -H "Authorization: Bearer $POWERCONTEXT_CLIENT_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"scope_id\":\"$POWERCONTEXT_CODEX_SCOPE_ID\",\"limit\":50}"
```

- **核对游标与状态**：检查 `flush` 返回的 `previous_cursor` 与 `current_cursor` 是否推进；返回 `idle` 说明当前无待处理 Source（可能已由后台任务消费）。查看用量可运行 `powercontext stats --scope-id "$POWERCONTEXT_CODEX_SCOPE_ID"`。
- **核对记忆与出处**：列表 `items` 返回真实 `artifact`、正文、状态和 `state_version`（用 `next_cursor` 翻页）；需核对 Source 依据时，按对应 `ArtifactRef` 读取精确版本的 lineage。

| 现象 | 优先检查 |
| --- | --- |
| Source 为空 | Hook 是否加载、采集是否启用、URL/Token/Scope 是否一致 |
| Source 有内容但主题不更新 | Topic 调度、模型错误、Worker 状态及内容是否值得更新 |
| 请求超时 | 模型连接与响应时间、单次请求及 Worker 超时，避免只改检查周期 |
| Dashboard 与 Agent 内容不同 | 两者的 Server 地址和真实 Scope ID |
| 新会话找不到内容 | Scope 绑定、上下文组装/显式搜索、保存记录及 citation |

更多检查见[故障排查](../operate/troubleshoot.md)与[完整配置参考](../operate/configuration.md)。
