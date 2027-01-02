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

首次启动后，可通过 [Dashboard 或 CLI](../operate/configuration.md#管理-server-配置) 调整已有模型。Generation、Rerank、Decision 的模型标识和 Generation 服务地址由所有副本共享。Rerank 和 Decision 的独立服务地址按 `config_id` 设置。修改后需重启使用这些配置的进程。若变更会改变已登记的后台处理能力，Server 会拒绝在线保存。

模型凭据仍由各副本的部署环境提供。修改模型或地址前，请确认目标服务有权接收相应凭据。Embedding Profile 仅供查看。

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

已有部署首次添加 Generation 时，请先完成数据库结构升级，再通过 `processing-migrate` 离线切换后台处理配置。已有 Scope、Source 和 Memory 会保留。

- **已启用统一配置管理**的部署可在停服前用 `powercontext config show --live --name generation_model` 查询已保存的值。值为 `null` 时，仅修改环境文件并重启不会启用模型。下方的 `apply` 会将首次添加的模型和指定的服务地址与后台处理能力一起保存，其他受管参数保持不变。
- **尚未初始化统一配置**的部署可跳过在线查询。完成迁移后，首次启动新版 Server 时仍须提供相同的模型和服务地址，由 Server 写入初值。

在维护用的 `powercontext.env` 中保留原有部署设置，填写 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL`。使用自定义服务地址时，一并填写 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL`。为每个需要调用模型的副本准备好凭据。

暂停自动重启，停止所有 Server、Worker 和其他写入者，并按[备份说明](../operate/database-migrations.md#备份选择)保留恢复所需的文件。本次切换请选用新的迁移 ID，三步均使用同一 ID 和同一份环境文件。将 `PLAN_ID` 替换为第一步返回的 `plan_id`。

以下示例使用 SQLite 自动备份。使用嵌入式 seekDB 或 OceanBase 时，请先手动备份，将 `plan` 和 `apply` 的备份选项改为 `--backup manual`，在 `apply` 中加上 `--backup-confirmed`。OceanBase 还需在固定维护主机上执行三步，每步传入相同的 `--evidence-dir` 和 `--lock-coordination single-host`。详见 [Processing 配置维护](../operate/database-migrations.md#processing-配置维护)。

```shell
powercontext server processing-migrate --action plan --env-file powercontext.env \
  --migration-id add-generation-1 --backup auto
powercontext server processing-migrate --action apply --env-file powercontext.env \
  --migration-id add-generation-1 --plan-id PLAN_ID --backup auto --maintenance-confirmed --yes
powercontext server processing-migrate --action verify --env-file powercontext.env \
  --migration-id add-generation-1
```

- 非交互执行 `apply` 时，请提供 `--plan-id`、`--backup` 和 `--yes`，否则会返回 `confirmation_required`。若修改迁移 ID，或变更本次要写入主库的模型或服务地址，请重新执行 `plan`。沿用旧计划会返回 `plan_changed`。
- 数据库已有向量时，每一步都要保留原来的 Embedding 设置。缺失或与库中声明不符时，迁移会以 `embedding_profile_mismatch` 停止。
- 等 `verify` 返回 `"state": "ready"` 后再启动各副本。启动后用以下命令核对已保存的模型和地址，并按[启动后检查](#启动后检查)确认服务状态。迁移验证不检查模型服务连通性。

```bash
powercontext config show --live --name generation_model
powercontext config show --live --name generation_base_url
```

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
