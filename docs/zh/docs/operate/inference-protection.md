---
title: 推理隐私保护
description: 在受控供应商传输边界检查最终模型请求与完整原始响应。
---

# 推理隐私保护

PowerContext 可以在自身控制的推理传输边界上，对发往供应商的最终请求与返回给调用方的完整原始响应执行检查。该保护机制通过配置显式启用，不新增数据库表。

Server 自身的生成、嵌入与重排调用也使用 `InferenceConfig.protection.max_payload_bytes` 和 `max_response_bytes`，两者默认均为 16 MiB。在 `enforcing` 模式下，超过对应限制的请求或响应会被拒绝。`InferenceConfig.protection.max_concurrent_responses` 限制的是每个模型客户端缓冲的响应数量，而非整个 Server：默认值为 16 时，单个客户端最多缓冲 16 个响应，仅正文就占用 256 MiB，另需计入解码与检查开销。同时开启生成与嵌入的 Server 会打开两个受保护客户端，两者合计最多缓冲 32 个响应、占用 512 MiB。可调低上限以控制内存占用。

## 检查原则与原文保留

在 `enforcing` 模式下，通过检查的请求正文与受支持的完整响应正文原样透传（包括形式类似占位符的文本）；一旦命中禁止值则直接拒绝，PowerContext 不做替换、脱敏、假名化或事后自动还原。

这种设计避免因替换文本改变模型对真实路径、IP 网段或令牌语义的判断而引发误操作；当模型选择错误操作时，仅靠事后还原文本无法修正该动作。该机制聚焦于传输边界拦截，而非可逆脱敏或语义改写。

## 配置受支持的目标

隐私策略由部署方通过 `InferenceConfig.protection`（或在 Server 中通过 `POWERCONTEXT_SERVER_INFERENCE_PROTECTION` 传入同结构 JSON）进行配置。各模式行为如下：

- `disabled`（默认）：保持原有直通行为，不执行隐私检查。
- `shadow` / `advisory`：仅观察最终生成的请求正文，不检查响应内容，也不阻断交付，不能用于防泄露防护。
- `enforcing`：在请求发出前与响应交付前执行强制检查，任何必需检查失败时直接阻断请求或暂缓响应；提示词优化和前缀复用等选项不能关闭强制检查。

以下为受控文本模型端点启用 `enforcing` 保护的配置示例：

```python
from pydantic import SecretStr

from powercontext.builtin.inference.privacy import InferenceProtectionConfig, UpstreamProfile
from powercontext.builtin.runtime import InferenceConfig

inference = InferenceConfig(
    generation_model="openai:approved-model",
    generation_base_url="https://models.example/v1",
    generation_model_settings={"max_tokens": 1024},
    protection=InferenceProtectionConfig(
        mode="enforcing",
        forbidden_values=(SecretStr("synthetic-secret-for-a-local-test"),),
        targets={
            "coding": UpstreamProfile(
                endpoint="https://models.example/v1/chat/completions",
                model="approved-model",
                protocol="openai-chat",
                context_window_tokens=32768,
                max_output_tokens=1024,
                validated_utf8_token_bound=False,
            )
        },
    ),
)
```

### 配置与约束细节

- **敏感值配置**：真实禁止值应存放在受保护的部署配置中，不要写入代码仓库。`SecretStr` 仅在打印配置时隐藏原文，规则匹配仍使用实际配置值。
- **窗口与 Token 校验**：上述示例中的 `validated_utf8_token_bound=False` 会暂缓请求发送；部署方需确认目标模型 tokenizer 与协议模板满足保守 UTF-8 上界和协议预留后，再将其设为 `True`。字符数估算无法代替精确窗口预算；生成模型必须声明窗口大小和输出限制，且最终请求必须包含有效的正整数输出上限，超预算即暂缓。若供应商响应中的模型名与请求别名不同，需在 `response_models` 中明确列出。
- **匹配规则与覆盖范围**：规则匹配配置的精确禁止值，以及可选的 `email`、`private_key`、`api_token` 三类有限格式，覆盖原始 JSON、解码文本、工具参数与数字词法表示。适用范围不包括重复 JSON 键、不透明图片/音频/文件、未知请求字段、不完整输出及通用语义 DLP 分类。
- **协议特定限制**：
  - `openai-responses`：有界 profile 要求显式设置布尔值 `store: false`（省略、`null` 或启用存储均会暂缓），因为 Responses 默认存储响应，参见提供方的[数据保留约定](https://developers.openai.com/api/docs/guides/conversation-state#data-retention-for-model-responses)；内置 Pydantic AI Responses 模型可在 model settings 中设置 `openai_store: false`。未展开的 `item_reference` 输入（含省略 `type` 或设为 `null` 的引用）因无法检查历史内容或计入窗口预算也会暂缓，请直接提供完整文本与工具输入。
  - `Anthropic`：文档输入仅支持内联纯文本来源；PDF/base64、URL、Files API 引用及含图片的文档会暂缓。
  - **图片生成**：Responses 图片生成工具及不透明的 `image_generation_call` 结果在输入与输出边界均暂缓。
- **传输边界与重试语义**：
  - 内置 OpenAI/Anthropic、Embedding 与 Rerank 路径在原生 SDK 完成格式转换后、最终 HTTP transport 层执行检查。观察模式保留原有重试策略（有显式预算约束的 worker 仍关闭 SDK 重试）；`enforcing` 模式关闭 SDK 传输层自动重试，阶段内的有界 schema 重试在每次实际发送前都会重新检查。
  - 必需隐私错误会穿透 advisory 降级路径，不会退化为空提取结果或已消费的 Memory HOLD。Memory 写入 gate 遇到拒绝时，flush 在发布前失败，Source 窗口保持待处理状态以便修正策略或输出后重试。
  - 独立 Topic Memory worker 的每个生成阶段继承同一部署策略，拒绝后不发布也不确认处理完成，Source 窗口保持待处理。无法控制最终传输边界的自定义推理对象在 `enforcing` 模式下会被明确拒绝注入。

## 失败时的供应商用量与流式处理

### 用量统计口径

供应商返回的输入、输出、缓存读取、缓存写入与推理 Token 计数和本地估算分开记录，缺失计数保持未知。即使响应在交付前被拒绝，供应商侧仍可能已产生费用；已知用量会随异常保留并通过现有 Scope 用量记录器上报。注意部分供应商的缓存读取 Token 已计入输入 Token，汇总时切勿重复累加。

### 流式 SSE 缓冲检查

本地 protected transport 支持单 choice 的有界 OpenAI Chat SSE 与 Responses SSE，需显式配置 `allow_streaming=true`：

- 交付前先缓冲完整流式响应，拼接并检查文本、工具参数、思考内容与拒绝信息（含跨事件拆分的片段；Chat 检查覆盖 `reasoning` 与 `reasoning_content`）。
- Responses 流必须收到成功的 `response.completed` 事件；即使最终快照省略了部分字段，初始内容和增量片断仍会被完整检查。
- 遇到条目身份冲突、流不完整、提供方错误事件，或内容组装索引出现非无符号 JSON 整数写法（如 `-0`、`0.0`、`0e0`）时，响应一律暂缓交付。
- 通过检查的流保持原始字节供 SDK 读取；字节数、超时和并发上限依然生效，其他未受支持的流式协议直接暂缓。严格缓冲机制会延迟首段内容到达调用方的时间。

## 缓存参数与成本统计边界

原生缓存参数仍交由最终 provider adapter 复用 Pydantic AI model settings 处理。显式 TTL/retention 需由受信目标 profile 批准；当请求正文、目标或相关协议头发生变化时，受保护的 transport 会在 SDK 格式转换后重新检查完整请求。

保持输入前缀稳定有助于命中供应商缓存，但实际缓存命中率、物理隔离、延迟变化以及数据保留行为均由上游供应商决定，隐私保护组件本身不创建也不验证协议之外的供应商缓存。

- **完整成本口径**：核算单次成功任务成本时，应合并计入查询 Embedding、生成输入/输出、辅助调用、预热、失败与重试（缺失 usage 或价格保持未知），以供应商实际返回用量为准（即使超过请求输出上限）。
- **基线区分**：评估收益时建议分别报告输入缩减、完整任务 Token/费用、输出质量与延迟。已有的 Atomic 证据正文去重与查询向量复用属于基线能力，不计入推理隐私保护的新增收益。
