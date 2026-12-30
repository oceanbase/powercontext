---
title: 配置向量检索
description: 配置 Embedding 模型，启用 Memory 向量与混合检索，并检查 Runtime 报告的检索能力。
---

# 配置向量检索

本指南说明如何配置 Embedding 模型、启用 Memory 的向量与混合检索，并验证 Runtime 的检索能力。启用向量检索需要提供 Embedding 模型、稳定的 profile ID 以及模型的输出维度。

## 1. 设置一份 embedding profile

以下示例使用主 Server 配置文件的受保护副本 `/srv/pc/vectors.env`。保留原库配置，把下列设置写入该文件。清除 shell 中冲突的设置，避免前台启动时覆盖文件中的值。

```dotenv
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL=provider:embedding-model
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID=embedding-model-v1
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION=1024
```

将示例值替换为一个受支持的 provider model、该模型保持稳定的 profile ID，以及其文档给出的输出 dimension。
`POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_NORMALIZATION` 默认值为 `unit`。

输出维度始终要配置，它决定本地向量索引的宽度，并用来校验模型返回的向量。默认还会把这个值作为请求参数 `dimensions` 发给模型。有些 OpenAI 兼容服务不接受该参数，例如硅基流动上的 `BAAI/bge-m3`。这类模型保留文档中的输出维度（bge-m3 为 1024），并在同一个文件中关闭发送。

```dotenv
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_SEND_DIMENSIONS=false
```

## 2. 启动 Server

**已有受管数据库首次启用向量**时，先按[在线向量补算](../operate/vector-backfill.md)用原配置完成升级并停止全部写入，再用新配置准备存储。

```bash
powercontext server prepare-vectors --env-file /srv/pc/vectors.env
```

确认返回 `state=prepared` 后启动一个 Server。全新空库跳过准备步骤，直接启动。

```bash
powercontext server run --env-file /srv/pc/vectors.env
```

使用 SQLite 时，PowerContext 会在打开数据库时加载内置 sqlite-vec extension。extension 与当前 platform 或 SQLite build
不兼容时，启动会失败。

## 3. 验证 capability

```bash
powercontext capabilities
```

结果会报告已启用的 search mode。未配置 embedding profile 时，SQLite full-text search 仍可使用。

### 运行与索引维护说明

- **调用验收**：能力标记表示 Runtime 已加载向量通道；实际调用时还需核对 Source 抽取、向量写入与命中结果（检查方法见[配置模型](../get-started/configure-models.md)）。响应中的 `mode` 应与请求一致，目标身份位于 `hits[].memory.artifact`，`matched_by` 包含 `vector`。
- **严格模式语义**：显式请求 `vector` 或 `hybrid` 时，如果向量服务不可用，接口直接报错，不会静默降级为文本检索。
- **补算进度**　用 `powercontext --json capabilities` 检查 `vector_backfill` 下的 `atomic-memory` 和 `topic-memory` 两项状态。不支持更换或停用 profile，不能修改 ID 或维度绕过不匹配错误。
- **计算成本**：当前 Atomic Memory 的普通向量搜索与抽取阈值枚举均使用精确 L2 距离。普通搜索受返回条数限制，抽取枚举则返回全部符合过滤条件与阈值的结果；耗时随候选向量数和维度增长，评估容量时需计入扫描成本。

`timeout`、`batch size`、存储设置及默认值见[配置](../operate/configuration.md)。
