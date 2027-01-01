---
title: "RFC 3290: 面向网关捕获会话的多回合聚合前缀抽取"
description: "定义连续多回合窗口边界、可验证来源链绑定、闭式缓存成本路由、默认 one_pass 覆盖范围以及上线前验收评测标准。"
---

- Proposal Name: `multi_turn_coalesced_prefix_extraction`
- Start Date: 2026-12-15
- RFC PR: [oceanbase/powercontext#3290](https://github.com/oceanbase/powercontext/pull/3290)
- Tracking Issue: [oceanbase/powercontext#3177](https://github.com/oceanbase/powercontext/issues/3177)

# Summary

本 RFC 将 PowerContext 现有的网关前缀抽取从单回合原子记忆（[#2413](https://github.com/oceanbase/powercontext/issues/2413)，`_one_turn`）泛化为**可验证、制品无关的多回合聚合前缀复用原语**（`prefixed_window.py`），首版聚焦于 **Atomic Memory**（完整覆盖 `GatewayPrefixedExtractor` 与启用网关前缀抽取后自动选择的默认 `one_pass` 模式 `GatewayPrefixedConversation`）。主要定义四部分内容：（1）连续多回合窗口的严格准入规则（`1 <= k <= K_max`，默认 `K_max = 4`）以及将连续网关捕获 Source 与终轮 `PrefixEntry` 绑定的无正文密码学前缀包含链（`prefix_chain`）；（2）参数化 `k`-turn 证据边界、已注入块隔离与强制格式失败回退；（3）对比现有路径的闭式缓存成本路由门控；（4）清晰区隔的「原型机制可行性验证」与「默认开启前的正式验收评测方案」。

本文是设计提案，不代表相关行为已经发布。

# Motivation

PowerContext Gateway（[#2413](https://github.com/oceanbase/powercontext/issues/2413)）已在有界内存 `PrefixStore` 中短暂保留每个终止回合的线格式请求体、终止响应、`prepared_contexts` 绑定与上游 `session-id`，并通过 `/gateway/v1/extract` 允许 Core 追加抽取指令、直接从服务商提示词缓存中读取对话历史。

在生产与原型验证中，当前单回合原子记忆路径存在四个明确缺口：

1. **单回合窗口限制（`_one_turn`）**：`prefix_handle()` 拒绝包含 2 个及以上连续回合的窗口，即使终轮 `PrefixEntry` 已完整包含窗口内全部先前回合，仍直接回退至非缓存抽取。
2. **短单轮指令开销反噬**：由于 Schema 内联与边界说明为 `/gateway/v1/extract` 增加约 530–600 未缓存 tokens，短增量单轮（`k = 1`）复用经常触发 `not_cheaper` 回退——若强行复用会造成严重成本反噬。将连续 `k` 个回合聚合成一次调用，可在满足 `C_reuse(k) < C_ind(k)` 的区间内将固定指令开销与缓存前缀读费一次性摊薄至 `k` 轮。
3. **缺少跨回合来源链校验**：现有 `gateway_turn` 元数据缺乏可验证的前缀包含链，在同 Scope 并发多会话、客户端 `/rewind`、`/fork` 或客户端侧历史压缩场景下存在 `evidence_id` 静默错绑风险。
4. **缺少可移植缓存遥测与统一格式失败回退**：OpenAI 兼容 Chat Completions 服务商返回的 `usage.prompt_cache_hit_tokens` 尚未映射至 `usage.input_tokens_details.cached_tokens`，且 Schema 内联调用在遇到 `InvalidInferenceOutputError` 时需要一致的独立抽取回退保障。

# Guide-level explanation

## 范围划定与明确 Non-Goals

| 模块 / 能力 | 本 RFC 范围状态 | 收敛理由 |
| --- | --- | --- |
| **Gateway `prefix_chain` + Chat 缓存命中字段映射** | **范围内（Stage 1 PR）** | 极小无破坏增量（142 B/Source）、Responses API 重放信封规范化，以及可移植 `cached_tokens` 遥测。 |
| **Core 共享原语（`prefixed_window.py`）+ Atomic Memory（`1 <= k <= K_max`，含默认 `one_pass`）** | **范围内（Stage 2 PR，默认 opt-in）** | 解锁队列自然累积的多回合窗口，同时覆盖单步抽取与默认 `one_pass` 模式（`ServerSettings.configure_gateway_memory_processing()`）；在通过上线前验收评测前保持 opt-in。 |
| **Experience 与 Handoff** | **本 RFC 范围外（后续演进）** | 现有实现**并非**重发原始对话全文：`experience/incubation.py` 消费的是 `kind == "task-outcome"` 汇总源，`handoff/generation.py` 消费的是经 `DefaultHandoffEvidenceProjector` 投影且受 `max_bytes` 约束的精简证据。后续若为其接入前缀复用，必须以真实输入为基线重新评估，不能拿“重发原文”充当基线。 |
| **Topic Memory** | **本 RFC 范围外（后续独立 PR）** | 共享原语保持接口兼容，但 Topic Memory 的 Probe / Work-Planner / Temporary-Topic 多阶段状态机复杂，后续单独针对单趟 Global Evolver 窗口评估接入。 |
| **Profile 与 Dreaming** | **明确排除（冷路径）** | 每日定时 / 跨会话离线批处理面对冷数据或多会话输入，始终走常规离线路径。 |
| **Worker 主动定时等待攒批与自适应 TTL 校准** | **本 RFC 范围外（后续演进）** | 首版直接消费队列自然累积的连续多回合，避免引入定时器阻塞复杂度与未校准概率参数。 |

## 核心概念

- **连续前缀窗口（Contiguous Prefix Window，`W_k`）**：同一 Scope、同一目标配置、同一线性线格式前缀上的 `k` 个连续网关捕获回合（`1 <= k <= K_max`，默认 `K_max = 4`），终轮 `k` 持有活跃 `prefix_handle`。
- **前缀包含链（Prefix Inclusion Chain，`prefix_chain`）**：Gateway 写入每个捕获 Source 的无正文元数据（`conversation_digest`、`parent_prefix_digest`、`post_turn_digest`、`user_turn_count`），确定性证明回合 `j - 1` 原样位于回合 `j` 之前。
- **动态 `k` 选取（不强制等待）**：`k` 不是写死的等待轮数。Core 从队列自然累积的连续链中取 `k = min(k_avail, K_max)`，当且仅当闭式成本门控确认 `C_reuse(k) < C_ind(k)` 时走 `/gateway/v1/extract`，否则立即无感回退（`not_cheaper`）。当队列积压超过 `K_max`（如连续 10 轮）时，按每批最多 `K_max` 轮切块处理，避免单次塞入过多回合稀释召回。

## 运行示例

1. 用户在同一会话中连续完成 4 个回合（`T1` 至 `T4`）。Gateway 为每轮写入一致的 `conversation_digest` 与链式摘要（`T2.parent == T1.post` … `T4.parent == T3.post`），并在 `T4` 最后一段 Source 写入 `prefix_handle` 与 token 计数。
2. Core 的 `resolve_prefix_window(evidence, max_turns=4)` 在微秒级内完成 4 回合链校验，经闭式成本门控通过后，发起 Atomic Memory 处理（`GatewayPrefixedExtractor` 或默认 `one_pass` 的 `GatewayPrefixedConversation`），将抽取范围锚定到**最后 4 个用户回合**（排除全部 `BEGIN_POWERCONTEXT_*` 注入块）。
3. 若会话前缀已增长至很长（例如 50k–100k tokens），而最近 4 轮增量很短导致 `S + α * P_hit,k + U_k >= S_0 + sum(D_i)`，成本门控直接拒绝（`not_cheaper`）并立刻走常规独立抽取，不等待、不反噬。
4. 若客户端在 `T2` 与 `T3` 之间执行了 `/rewind` 或历史压缩，则 `T3.parent_prefix_digest != T2.post_turn_digest`，校验确定性返回 `chain_broken` 并无感回退常规抽取。

# Reference-level explanation

## 网关来源绑定元数据（`prefix_chain`）

在 `gateway/crates/pc-gateway-core/src/executor.rs` 中，当 `keep_prefix()` 对可信会话回合生效（`call.capture_prefix` 为真、`call.conversation_id` 存在且 `last_user_index(pristine)` 等于最后一条用户消息）时，Gateway 将无正文 `prefix_chain` 对象（紧凑 JSON 精确 142 字节）写入该捕获 `gateway_turn` Source 的**每一段**（`prefix_handle`、`prefix_input_tokens`、`prefix_output_tokens` 仍仅写最后一段）：

```json
{
  "kind": "gateway_turn",
  "turn_digest": "<已有 turn 摘要>",
  "target_profile": "<call.target_profile>",
  "powercontext_capture_coverage": "<已有 coverage>",
  "prefix_chain": {
    "conversation_digest": "<hex(sha256(conversation_id))[:16]>",
    "parent_prefix_digest": "<hex(sha256(canonical_json(pristine_messages[..last_user])))[:16]>",
    "post_turn_digest": "<hex(sha256(canonical_json(pristine_messages + [terminal_assistant_msg])))[:16]>",
    "user_turn_count": 4
  },
  "turn": { "source_id": "...", "part": 1, "parts": 2 },
  "prefix_handle": "<128 位随机 hex，仅最后一段>",
  "prefix_input_tokens": 12400,
  "prefix_output_tokens": 380
}
```

### 规范化摘要与网关遥测规则

- `parent_prefix_digest` 与 `post_turn_digest` 均基于规范化的**原始（注入前 `pristine`）**消息计算（不含动态注入的 `BEGIN_POWERCONTEXT_*` 块），确保在 Responses API（`input`）与 Chat Completions（`messages`）下确定性反映客户端持有的历史。针对 Responses API 输出项，规范化阶段剥离临时重放信封字段 `id` 与 `status`，同时保留语义标识（如 `call_id`）与正文内容，以确保客户端下一轮回传的助手项确定性匹配上一轮 `post_turn_digest`（已在真实 OpenAI Responses API 多轮实测中验证）。
- **能力边界（Conversation Provenance & Prefix-Continuity Verification）**：`prefix_chain` 证明捕获记录之间的线格式父子包含关系、窗口一致性、拦截 `/rewind` / `/fork` / 客户端压缩或会话交错，并精确绑定来源记录；它**不能**证明服务商内部未发生缓存驱逐或一定命中了 KV Cache。真实缓存命中率独立由服务商返回的 `cached_tokens` 遥测验证。
- **无正文不变量**：Source 元数据仅保存截断 SHA-256 十六进制摘要与整数计数，绝不落盘任何提示词、记忆正文或凭据。
- **可移植缓存命中遥测**：在 `gateway/crates/pc-gateway-app/src/ingress.rs` 中将 Chat Completions 的 `usage.prompt_cache_hit_tokens` 映射至 `usage.input_tokens_details.cached_tokens`，确保 Core 在 OpenAI 兼容服务商上准确观测缓存命中数。

## 窗口准入契约（`resolve_prefix_window`）

给定有序证据 `evidence: tuple[EvidenceItem, ...]` 与上限 `max_turns: int = 4`（可配置上限至 `8`）：

1. **逻辑回合分组**：按 `turn = {"source_id", "part", "parts"}` 分组（单段回合不含 `turn`；多段回合必须连续且严格按 `1..parts` 排列）。缺段/乱序一律拒绝（`incomplete_turn_parts`）。
2. **单回合向后兼容路径（`k = 1`）**：最后一段携带有效 `prefix_handle` 与整数 `(prefix_input_tokens, prefix_output_tokens)` 即准入。不含 `prefix_chain` 的历史单回合 Source 保持 100% 兼容。
3. **多回合链校验（`2 <= k <= K_max`）**：
   - 超出 `K_max` 拒绝（`window_too_large`）；
   - 每轮须满足 `kind == "gateway_turn"`（`mixed_source_kind`）、`target_profile` 一致（`target_mismatch`）以及存在 `prefix_chain` 且 `conversation_digest` 一致（`missing_chain_binding` / `mixed_conversations`）；
   - 每对相邻回合 `(j - 1, j)` 须满足：
     - `turn[j].prefix_chain.parent_prefix_digest == turn[j - 1].prefix_chain.post_turn_digest`
     - `turn[j].prefix_chain.user_turn_count == turn[j - 1].prefix_chain.user_turn_count + 1`
     - 否则确定性拒绝（`chain_broken`）；
   - 终轮 `k` 最后一段须携带有效 `prefix_handle` 与整数 `(prefix_input_tokens, prefix_output_tokens)`（`no_prefix` / `prefix_size_unknown`）。
4. **返回值（`PrefixWindowResolution`）**：准入返回 `(CoalescedPrefixWindow, None)`，拒绝返回 `(None, bounded_reason)`。

## 证据边界、提示词对齐与格式失败回退

1. **Schema 内联（Schema Inlining）**：保持顶层请求参数不变（不改 `response_format` / `text.format` 以保护上游缓存键），将目标 JSON Schema 内联在追加用户消息末尾。
2. **参数化 `k`-turn 证据边界（`build_prefixed_evidence_note`）**：
   - 明确将抽取范围锚定在**最后 `k` 个用户回合及其回复**，严禁抽取仅由更早历史轮次或由对话历史中**任意** `BEGIN_POWERCONTEXT_<NAME> ... END_POWERCONTEXT_<NAME>` 注入块所支持的内容；
   - 按时间顺序附带无正文 `source_records(evidence)`（标注 `turn_index` `1..k`、`evidence_id`、多段序号与时间戳），后置校验继续拒绝窗口外引用；
   - **提示词控制变量原则**：任何通用的抽取质量规则（例如将相对日期换算为绝对日历日期）必须同时应用于常规路径与前缀路径（或在对照消融中单独剥离），避免只加在前缀边界说明里导致路径收益与提示词收益混淆。
3. **强制格式失败回退不变量**：
   - 所有通过 `GatewayPrefixedWindowClient` 抽取的消费方**必须**捕获 `InvalidInferenceOutputError`（连同 `PrefixedExtractionUnavailable`）并透明回退至常规独立路径（记录 `fallback_reason="invalid_output"`），杜绝 Schema 内联偶发非法 JSON 导致静默丢事实。

## 共享 Core 原语（`prefixed_window.py`）与 `one_pass` 接入

抽离 `src/powercontext/builtin/inference/prefixed_window.py` 导出：
- `WindowTurnBinding`、`CoalescedPrefixWindow`、`PrefixWindowResolution`
- `resolve_prefix_window(evidence, *, max_turns=4)`
- `build_prefixed_evidence_note(turn_count, *, artifact_family)`
- `estimate_prefixed_cost(instruction_tokens, prefix_input_tokens, prefix_output_tokens, *, cached_input_ratio)`
- `should_use_prefixed_window(window, instruction_text, normal_input_text, estimator, *, cached_input_ratio)`
- `GatewayPrefixedWindowClient`（封装 `/gateway/v1/extract`、`X-PowerContext-Scope-ID`、`one_pass` 多轮延续、可移植 `InferenceUsage` 解析与有界回退码）。

### 一等公民覆盖默认 `one_pass` 模式

在 `src/powercontext/server/settings.py`（`configure_gateway_memory_processing`）中，只要配置了 `prefix_extraction_gateway_url` 且用户未显式覆盖，系统就会自动将 `atomic_memory_processing_mode` 切换为 `"one_pass"`。因此 Stage 2 必须同时将两条 Atomic Memory 路径接入 `prefixed_window.py`：
1. **单步抽取路径（`GatewayPrefixedExtractor`）**：将 `prefix_handle()` 与抽取派发重构至 `resolve_prefix_window()` + `GatewayPrefixedWindowClient`。
2. **默认 `one_pass` 路径（`GatewayPrefixedConversation` + `one_pass.py`）**：将单回合 `PREFIX_EVIDENCE_NOTE` 替换为参数化 `build_prefixed_evidence_note(window.turn_count, ...)`，覆盖 `one_pass` 初始指令与后续延续的成本门控，并在 `resolve_prefix_window()` 拒绝或触发 `InvalidInferenceOutputError` 时无感回退至常规 `one_pass` / 独立抽取路径。

## 动态前缀缓存成本模型与在线路由

设第 `i` 轮（`i = 1..k`）结束时，对话历史的实际缓存命中前缀为 `P_hit,i`（随回合增长，如 `10k -> 12k -> 15k -> 18k`），单轮前缀抽取未命中缓存的后缀为 `U_i`，第 `i` 轮独立 Source 长度为 `D_i`，无状态独立抽取的有效指令成本为 `S_0,eff = α * S_0,hit + S_0,new`（显式计入静态提示词/Schema 模板缓存），聚合前缀抽取指令开销为 `S`（约 530–600 tokens），聚合请求中全部未命中缓存、需全价计算的新增后缀为 `U_agg,k`（不与最后一轮单独的 `U_k` 混淆），`α ∈ (0, 1)` 为统一的厂商无关缓存读取折扣率（可按目标配置调整，默认 `0.1`），`k` 为聚合回合数。

### 三类抽取路径对比（`Atomic Memory`）

1. **无状态独立抽取（计入静态提示词模板缓存）**：
   - 逐轮独立（`k` 次）：`C_stateless_1(k) = sum_{i=1..k}(S_0,eff + D_i)`
   - 合并独立（1 次）：`C_stateless_k(k) = S_0,eff + sum_{i=1..k} D_i`
2. **现有单轮前缀抽取（`k` 次，命中递增的 `P_hit,i`）**：
   - `C_pre_1(k) = sum_{i=1..k}(S + α * P_hit,i + U_i)`
3. **提议聚合 `k` 轮前缀抽取（1 次）**：

```text
C_agg(k) = S + α * P_hit,k + U_agg,k
```

**稳定前缀理论特例**：若假设 `k` 次调用均命中同一稳定前缀 `P_0` 且新增增量 `D_i` 均需全价输入，则逐轮复用成本为 `sum_{i=1..k}(S_0 + α * P_0 + D_i)`，聚合成本为 `S + α * P_0 + sum_{i=1..k} D_i`，净聚合收益为 `(k - 1) * (S_0 + α * P_0) - (S - S_0)`。这表明即便单次抽取已享 `α = 0.1` 缓存折扣，聚合仍可消除 `k - 1` 次重复前缀读取与指令开销。

**真实系统在线路由规则（直接按实际成本选最低）**：真实系统不依赖理想稳定前缀公式，而是在单一厂商无关端到端核算口径（`C_total = C_input + C_output + C_retry + C_reconcile`）下，基于当前窗口实际可观测的 `P_hit,k`、未缓存后缀 `U_agg,k`、静态指令有效成本 `S_0,eff` 与输出/回退预期，直接选择实际成本更低的策略：

```text
Route(W_k) = argmin_{path in {stateless, coalesced}} est_C_total(path, W_k)
```

**超长前缀行为说明**：由于 `α * P_hit,k` 随会话前缀长度线性增长，当会话达到 50k–100k tokens 且最近 `k` 轮增量 `sum(D_i)` 较短时，即便在 `k = K_max` 下 `C_agg(k)` 也会合法地大于 `C_stateless_k(k)`。此时门控**必须**拒绝（`not_cheaper`）并立刻无感回退独立抽取，而不是等待或强行承担不划算的缓存读取费用。

> **Remark（向异构厂商缓存机制的无缝推广）**：不同服务商在最小触发长度 `P_min`、块对齐粒度 `B`（如 DeepSeek 64-token、OpenAI 128-token）、显式写入溢价 `β` 与驱逐窗口 `τ` 上存在差异。无需为各厂商另写独立成本函数，也不改变上述统一路由结构，只需将 `α * P_hit` 替换为期望有效项 `α * E[P_hit] + (P - E[P_hit]) + (β - 1) * W_new`（后台只读复用 `W_new = 0`），即可无缝适配不同商业服务商。

## 原型机制可行性验证（Mechanism & Protocol Feasibility）

我们在隔离原型（413 个 Gateway 单测 + 49 个 pytest 全绿）上接入真实 `pc-gateway` 与四大主流模型生态进行了小规模在线探针测试，用于验证**机制可行性**（`prefix_chain` 绑定、缓存命中透传、门控公式、Responses API 规范化与格式失败回退）。

> **边界声明**：以下数据仅用于证明**机制与协议可行**，**尚未**证明 10k–100k 长会话下的生产净收益、跨模型统计非劣效性、编码会话事实召回率或默认 `one_pass` 模式的端到端等价性。这些结论须由下一节的「上线前验收评测方案」在官方直连环境下给出最终裁决。

### 机制与协议校验（已验证）

| 校验编号 | 验证维度 | 原型实测结果 |
| --- | --- | --- |
| **P1** | `prefix_chain` Source 元数据体积 | **142 B** 紧凑 JSON（零正文） |
| **P2** | 窗口安全矩阵（兼容旧 `k = 1`、合法 `k = 2/4/8`、`/rewind` `chain_broken`、`mixed_conversations`、`mixed_source_kind`、`target_mismatch`、`incomplete_turn_parts`、`window_too_large`） | **10 / 10 (100%)** 单测通过 + 在线模拟 `/rewind` → `chain_broken`（已在 DeepSeek Chat、OpenAI Responses API 与 Gemini Chat 实测通过） |
| **P3** | `resolve_prefix_window()` CPU 延迟（1,000 次微基准） | **p99 = 2.88 µs**（`k = 1`）、**14.71 µs**（`k = 4`）、**24.88 µs**（`k = 8`） |
| **P4** | Responses API 重放信封规范化（`gpt-6.2-sol`） | 在线实测通过：剥离临时 `id`/`status` 并保留 `call_id` 与正文后，`k = 1/2/4` 连续链全部通过且 `/rewind` 确定性拒收（183 个 core + 76 个 app Rust 单测通过） |

### 小规模跨厂商可行性探针（单条 4.8k → 7.3k 编码轨迹；15 题 LoCoMo 冒烟检查）

| 模型家族与协议 | `k = 4` KV 命中 / 较合并常规等效输入变化（`α = 0.10`） | 该 4.8k–7.3k 轨迹最小省钱 `k`（`α = 0.10 / 0.25 / 0.50`） | 15 题 LoCoMo 冒烟（`常规 → k = 4`） | 抽出记忆条数（`常规 → k = 4`） | Schema 合法率（含回退） | 诱饵自回声 |
| --- | ---: | :---: | ---: | ---: | ---: | ---: |
| **DeepSeek**（`deepseek-flash`，Gateway Chat） | **91.6% / -67.9%** | `2 / 4 / 4` | 14/15 → 13/15 | 41 → 65 | 100%（**100%**） | **0%** |
| **OpenAI**（`gpt-6.2-sol`，**Gateway Responses API**） | **87.6% / -47.1%** | `4 / 4 / 不划算` | 12/15 → 11/15 | 35 → 18 | 91.7%（**100%**） | **0%** |
| **Anthropic**（`claude-sonnet-5-5`，原生 Messages + Core 原语） | **88.6% / -64.1%** | `2 / 4 / 4` | 14/15 → 12/15 | 53 → 55 | 100%（**100%**） | **0%** |
| **Google**（`gemini-4-hydrogen`，Gateway Chat） | *（中转站未回传缓存字段）* | — | 13/15 → 13/15 | 36 → 44 | 100%（**100%**） | **0%** |

#### 探针发现与已暴露的待补齐缺口

1. **缓存复用与格式回退跨生态跑通**：回传缓存计数的三家生态在 `k = 4` 上均取得 **87.6%–91.6%** KV 命中；四家诱饵自回声均为 **0%**；`gpt-6.2-sol` 出现 1 次首次 JSON 非法并由 `InvalidInferenceOutputError` 回退成功恢复（**最终 Schema 合法率 100%**）。
2. **在线成本门控不可或缺**：在 `α = 0.50` 下 `gpt-6.2-sol` `k = 4` 比合并常规贵 7.8%；在 DeepSeek 4 轮轨迹上，`k = 1` 前缀复用在 `α = 0.10` 时贵 7.5%、在 `α = 0.25` 时贵 89.9%。
3. **默认开启前必须解决的 5 项评测缺口**：
   - **提示词变量混淆**：原型前缀边界说明中额外引入了相对日期换算规则，而原版常规提示词未包含该规则，因此早期时序题收益无法剥离“路径效应”与“提示词效应”；
   - **小样本统计功效不足**：每模型 15 题（乃至 DeepSeek 50 题）不能以双侧 `p > 0.05` 证明质量等价；
   - **OpenAI 记忆条数偏少**：`gpt-6.2-sol` 在 `prefixed_k4` 下抽出记忆条数从 35 条降至 18 条（尽管 Judge 仅差 1 题），需在大样本上定位原因；
   - **仅覆盖单条短轨迹**：单条 4.8k → 7.3k 轨迹未覆盖 10k / 50k / 100k 真实长会话（届时 `α * P_hit` 将显著增大）；
   - **`one_pass` 尚未单列实测**：探针测的是单步抽取器（`GatewayPrefixedExtractor`），尚未单独评测启用后的默认 `one_pass` 模式（`GatewayPrefixedConversation`）。

## 上线前验收评测方案（默认开启准出门槛）

Stage 1（Gateway `prefix_chain` + 遥测）与 Stage 2（Core `prefixed_window.py` + opt-in 多回合 Atomic Memory）可在显式 opt-in 开关下分阶段推进。**在将多回合聚合前缀抽取设为默认开启前**，必须在官方直连模型端点（非第三方中转站）上完成以下六项准出评测：

1. **控制提示词变量的对照消融**：同时评测三组对照——`常规路径（原版提示词）`、`常规路径 + 相同日期/锚定规则`、`前缀路径（k = 1/2/4）`，严格区分路径影响与提示词影响。
2. **配对功效分析的非劣效性检验**：明确主要质量指标（**QA Accuracy** 与 **Fact F1**）和统计单位（**同一问题的配对结果**）；由预实验配对方差与预期差异反算样本量以检验预设容忍度 `Δ`（例如单侧 95% 配对 Bootstrap CI 下界 `>= -Δ`，`Δ <= 2.5`–`3.0` 个百分点）；跨模型/数据集采用多重比较校正（如 Holm-Bonferroni），并**分维度报告 `single-hop` / `multi-hop` / `temporal` / `open-domain` 子类别**，防止总体区间掩盖单类别退化。
3. **真实编码会话事实核对与时效指标**：加入多轮真实编码会话，围绕应记住的工程事实（文件路径、命令、约束、根因、架构决策）逐条核对召回率与准确率，并同步报告 `k ∈ {1, 2, 4, 8}` 下的 **Memory Freshness**（事实产生到可检索延迟）与 **Extraction Delay**（等待 + 推理耗时）。
4. **多档长前缀配对成本矩阵**：先在 10 条会话上调试，正式验收扩至 **30–50 条独立轨迹**，每条按 **`10k`、`50k`、`100k` tokens** 切片并在相同轨迹上配对比较 `k ∈ {1, 2, 4}`，统计：
   - 各前缀档位下的成本门控放行率（实际触发前缀复用的比例）；
   - 完整端到端真实成本 `C_total = C_input + C_output + C_retry + C_reconcile`（含缓存写/读与回退费用，不重复计算）；
   - 门控放行项的**实际反噬率及其 95% 置信区间**（将 `0%` 设为经验目标而非理论必然保证）。
5. **单独评测 `one_pass` 默认模式**：对 `GatewayPrefixedConversation`（启用网关前缀抽取后的默认模式）单独进行完整 `C_total` 成本与最终记忆库质量（ADD / UPDATE / DELETE 准确性）评测。
6. **官方端点缓存遥测核验**：在官方直连端点确认真实缓存命中计数（包括 Google Gemini 的 `cachedContentTokenCount`、阿里云百炼 Qwen，以及后续 Gateway 新增原生 Anthropic 路由时的原生 Messages 计数）。

# Drawbacks

- **元数据开销**：每个网关捕获 Source 增加 142 字节 JSON（`prefix_chain`）。
- **超长前缀 + 短增量下的触发率下降**：当会话前缀达到 50k–100k tokens 而增量较短时，门控会频繁判定 `not_cheaper` 并回退常规抽取；门控避免了反噬，但实际净省钱幅度取决于真实会话增量分布。
- **召回、输出预算与记忆新鲜度权衡**：增大 `k` 会同时增加证据复杂度、单次输出预算压力与写入延迟（第 2 轮事实可能要到第 4 轮后才可检索）；`max_turns`（默认 `4`，通过 `k ∈ {1, 2, 4, 8}` 经验标定）配合提示词对齐与格式失败回退共同控制这一 Cost–Quality–Freshness 权衡。
- **服务商缓存 TTL 敏感性**：若队列积压超过服务商缓存 TTL，`/gateway/v1/extract` 将按非缓存计费；首版不引入人为定时等待，使抽取紧跟回合结束触发。

# Rationale and alternatives

- **为何采用密码学 `prefix_chain` 而非 `journal_position`？** `journal_position` 无法识别并发多会话交错、`/rewind`、`/fork` 或客户端压缩；`parent_prefix_digest == prev.post_turn_digest` 在零正文落盘下精确证明线格式包含关系（而服务商实际 KV 命中独立由 `cached_tokens` 遥测验证）。
- **为何本 RFC 收敛至 Atomic Memory（含 `one_pass`），并将 Experience / Handoff 移出首版范围？** 现有 `Experience`（`experience/incubation.py`）消费的是 `task-outcome` 摘要，现有 `Handoff`（`handoff/generation.py`）消费的是 `DefaultHandoffEvidenceProjector` 投影结果，而非原始对话全文。公平评估它们是否应改走热前缀，必须以各自的真实输入为基线（并评估绕过摘要投影带来的质量收益是否覆盖前缀读成本），更适合在 `prefixed_window.py` 于 Atomic Memory 验证成熟后另提独立提案。
- **为何默认 `max_turns = 4` 而非 `8`？** `max_turns` 是受记忆新鲜度、输出预算与抽取质量共同约束的最大窗口而非天然召回底线；`4` 是同时跨过 DeepSeek、OpenAI 与 Anthropic 探针盈亏平衡线的保守默认值，后续将通过 `k ∈ {1, 2, 4, 8}` 实测验证；高频短工具循环场景仍可显式配置上限至 `8`。
- **为何保持单一厂商无关成本模型（`α`）而不为各厂商分别维护成本函数？** 单一路由契约避免按厂商维护复杂计费分支与未标定参数，同时直接基于实际观测到的前缀与后缀长度择优路由。

# Prior art

- **PowerContext 单回合前缀抽取**（[#2413](https://github.com/oceanbase/powercontext/issues/2413)，`atomic_memory/prefixed_extraction.py`）与 Gateway `PrefixStore`：奠定了单回合热前缀复用、`one_pass` 延续与 `prepared_contexts` 绑定检查基础；本 RFC 将其泛化为可验证的 `k`-turn 链。
- **前台 Agent 提示词缓存研究**：*Don't Break the Cache*（[arXiv:2601.06007](https://arxiv.org/abs/2601.06007)）与 *Silent and Costly*（[arXiv:2610.34817](https://arxiv.org/abs/2610.34817)）分析了前台前缀保活；本 RFC 将缓存一致性延伸至后台多回合抽取与可验证 `prefix_chain` 来源绑定。
- **提示词压缩中的缓存成本反转**：*CAPC*（[arXiv:2607.15516](https://arxiv.org/abs/2607.15516)）对输入压缩的缓存阶梯反噬进行了建模；本 RFC 面向的是后台记忆抽取的在线成本路由与 `k`-turn 聚合摊销。
- **记忆系统中的静态模板缓存**：*VikingMem*（[arXiv:2605.29640](https://arxiv.org/abs/2605.29640)）缓存静态抽取指令与 Schema；本 RFC 复用前台 Agent 刚生成的实时连续回合对话轨迹热前缀。

# Unresolved questions

1. 将多回合聚合前缀抽取从 opt-in 切换为默认开启时，非劣效容忍阈值 `Δ`（例如允许 2% 还是 3% 下降）与必测目标模型清单应如何定标？
2. `cached_input_ratio`（`α`）按目标配置可配是纳入 Stage 2 PR，还是作为后续小 PR 单独提交？
3. 在完成控制变量消融确认净收益后，相对日期换算规则是否应同步合入常规与前缀两条 Atomic Memory 共享提示词？

# Future possibilities

- **Experience 与 Handoff 基于真实输入的独立评估**：以现有 `task-outcome`（`experience/incubation.py`）与 `DefaultHandoffEvidenceProjector`（`handoff/generation.py`）为真实基线，评估热前缀直出在成本与信息保真度上的权衡。
- **Topic Memory 单趟 Global Evolver 接入**：在批次全部构成单一连续会话窗口且未触发 Work-Planner 拆分时复用 `prefixed_window.py`。
- **Gateway 原生 Anthropic Messages 路由**：在 OpenAI Responses 与 Chat Completions 之外扩展原生 Anthropic 路由，使 Anthropic 缓存会话可直接复用同一网关路径。
- **自适应缓存命中率校准**：将观测到的 `InferenceUsage.cache_read_tokens / prefix_input_tokens` 反馈至按年龄分桶的 `E[P_hit]` 估计器，自动适应不同服务商 TTL 差异与自部署引擎的动态驱逐。
- **可选短空闲攒批窗口**：待观测生产环境真实窗口大小分布后，再评估面向高频短聊天的 10–30 秒可选空闲攒批等待。
