---
title: "RFC 0000: 面向热路径制品家族的多回合聚合前缀抽取"
description: "定义连续多回合窗口边界、可验证来源链绑定、极简闭式缓存成本路由，以及面向热路径制品家族的量化验收指标。"
---

- Proposal Name: `multi_turn_coalesced_prefix_extraction`
- Start Date: 2026-12-15
- RFC PR: [oceanbase/powercontext#0000](https://github.com/oceanbase/powercontext/pull/0000)
- Tracking Issue: [oceanbase/powercontext#3177](https://github.com/oceanbase/powercontext/issues/3177)

# Summary

本 RFC 将 PowerContext 现有的网关前缀抽取从单回合原子记忆（[#2413](https://github.com/oceanbase/powercontext/issues/2413)，`_one_turn`）泛化为**可验证、制品无关的多回合聚合前缀复用原语**，并聚焦于三个核心热路径制品家族：**Atomic Memory**、**Experience** 与 **Handoff**。主要定义四部分内容：（1）连续多回合窗口的严格准入规则，以及将连续网关捕获 Source 与终轮 `PrefixEntry` 绑定的无正文密码学前缀包含链（`prefix_chain`）；（2）参数化 `k`-turn 正向锚定证据边界、已注入块隔离与强制格式失败回退；（3）与现有独立抽取及单轮前缀路径对比的极简闭式缓存成本路由模型；（4）可复现的量化验收指标与跨厂商复测验证结果。

本文是设计提案，不代表相关行为已经发布。

# Motivation

PowerContext Gateway（[#2413](https://github.com/oceanbase/powercontext/issues/2413)）已在有界内存 `PrefixStore` 中短暂保留每个终止回合的线格式请求体、终止响应、`prepared_contexts` 绑定与上游 `session-id`，并通过 `/gateway/v1/extract` 允许 Core 追加抽取指令、直接从服务商提示词缓存中读取对话历史。

在生产与实测中，当前单回合原子记忆路径存在四个明确缺口：

1. **单回合窗口限制（`_one_turn`）**：`prefix_handle()` 拒绝包含 2 个及以上连续回合的窗口，即使终轮 `PrefixEntry` 已完整包含窗口内全部先前回合，仍直接回退至非缓存抽取。
2. **短单轮指令开销反噬**：由于 Schema 内联与边界说明为 `/gateway/v1/extract` 增加约 530–600 未缓存 tokens，短增量单轮（`k = 1`）复用经常触发 `not_cheaper` 回退——若强行复用最高造成 **29.5× 成本反噬**。将连续 `k` 个回合聚合成一次调用，可把固定指令开销与缓存前缀读费一次性摊薄至 `k` 轮。
3. **整任务热路径制品的复用缺失**：`/gateway/v1/extract` 与 `PrefixStore` 本身完全制品无关，但 **Experience**（任务终止经验提炼）与 **Handoff**（会话切窗交接单）目前仍按 1.0× 原价重复预填充同一段热轨迹。
4. **缺少跨回合来源链校验，且原版纯否定守卫存在漏抽**：
   - 现有 `gateway_turn` 元数据缺乏可验证的前缀包含链，在同 Scope 并发多会话、客户端 `/rewind`、`/fork` 或客户端侧历史压缩场景下存在 `evidence_id` 静默错绑风险；
   - 50 题事实问答实测表明，原版纯否定措辞的 `PREFIX_EVIDENCE_NOTE` 因相对日期未换算与保守漏抽，较独立抽取下降 10 个百分点（46.0% vs. 56.0%）。

# Guide-level explanation

## 范围划定与明确 Non-Goals

| 模块 / 能力 | 本 RFC 范围状态 | 收敛理由 |
| --- | --- | --- |
| **Gateway `prefix_chain` + Chat 缓存命中字段映射** | **范围内（Stage 1 PR）** | 极小无破坏增量（142 B/Source）+ 补齐可移植 `cached_tokens` 遥测。 |
| **Core 共享原语（`prefixed_window.py`）+ Atomic Memory（`1 <= k <= K_max`，含 `one_pass`）** | **范围内（Stage 2 PR）** | 解锁队列自然累积的多回合窗口，并修复原版守卫漏抽问题。 |
| **Experience 与 Handoff 热路径接入（`1-Write, N-Read`）** | **范围内（Stage 3 PR）** | 整任务/整会话天然处于深度正收益区（实测降本 ~73%–84%）。 |
| **Topic Memory** | **本 RFC 范围外（后续独立 PR）** | 共享原语保持接口兼容，但 Topic Memory 的 Probe / Work-Planner / Temporary-Topic 多阶段状态机复杂，后续单独针对单趟 Global Evolver 窗口接入。 |
| **Profile 与 Dreaming** | **明确排除（冷路径）** | 每日定时 / 跨会话离线批处理面对冷数据或多会话输入，始终走常规离线路径。 |
| **Worker 主动定时等待攒批与自适应 TTL 校准** | **本 RFC 范围外（后续演进）** | 首版直接消费队列自然累积的连续多回合与任务结束窗口，避免引入定时器阻塞复杂度与未校准概率参数。 |

## 核心概念

- **连续前缀窗口（Contiguous Prefix Window，`W_k`）**：同一 Scope、同一目标配置、同一线性线格式前缀上的 `k` 个连续网关捕获回合（`1 <= k <= K_max`），终轮 `k` 持有活跃 `prefix_handle`。
- **前缀包含链（Prefix Inclusion Chain，`prefix_chain`）**：Gateway 写入每个捕获 Source 的无正文元数据（`conversation_digest`、`parent_prefix_digest`、`post_turn_digest`、`user_turn_count`），确定性证明回合 `j - 1` 原样位于回合 `j` 之前。
- **共享热前缀扇出（`1-Write, N-Read`）**：由于 `PrefixStore::get` 在 TTL 内只读无损，Atomic Memory、Experience 与 Handoff 可共享同一个终轮 `prefix_handle`，避免为每个制品按原价重发整段对话。

## 运行示例

1. 用户在同一会话中连续完成 4 个回合（`T1` 至 `T4`）。Gateway 为每轮写入一致的 `conversation_digest` 与链式摘要（`T2.parent == T1.post` … `T4.parent == T3.post`），并在 `T4` 最后一段 Source 写入 `prefix_handle` 与 token 计数。
2. Core 的 `resolve_prefix_window()` 在微秒级内完成 4 回合链校验，经闭式成本门控通过后，发起一次 `/gateway/v1/extract` 调用并正向锚定到**最后 4 个用户回合**（排除全部 `BEGIN_POWERCONTEXT_*` 注入块）。
3. 任务结束时，Experience 与 Handoff 消费方可在 TTL 内复用同一 `handle`（`1-Write, 3-Read`），各自独立执行 Core 两阶段检查与成本门控。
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
- **无正文不变量**：Source 元数据仅保存截断 SHA-256 十六进制摘要与整数计数，绝不落盘任何提示词、记忆正文或凭据。
- **可移植缓存命中遥测**：在 `gateway/crates/pc-gateway-app/src/ingress.rs` 中将 Chat Completions 的 `usage.prompt_cache_hit_tokens` 映射至 `usage.input_tokens_details.cached_tokens`，确保 Core 在 OpenAI 兼容服务商上准确观测缓存命中数。

## 窗口准入契约（`resolve_prefix_window`）

给定有序证据 `evidence: tuple[EvidenceItem, ...]` 与上限 `max_turns: int = 8`：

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

## 正向锚定证据边界与格式失败回退

1. **Schema 内联（Schema Inlining）**：保持顶层请求参数不变（不改 `response_format` / `text.format` 以保护上游缓存键），将目标 JSON Schema 内联在追加用户消息末尾。
2. **参数化 `k`-turn 正向锚定边界（`build_prefixed_evidence_note`）**：
   - 正向要求模型提取**最后 `k` 个用户回合及其回复**中的**全部**持久信息，显式利用更早历史作为只读背景将代词、实体名和相对时间换算为绝对日历日期；
   - 严禁抽取仅由早于这最后 `k` 轮的历史、或由对话历史中**任意** `BEGIN_POWERCONTEXT_<NAME> ... END_POWERCONTEXT_<NAME>` 注入块所支持的旧内容；
   - 按时间顺序附带无正文 `source_records(evidence)`（标注 `turn_index` `1..k`、`evidence_id`、多段序号与时间戳），后置校验继续拒绝窗口外引用。
3. **强制格式失败回退不变量**：
   - 所有通过 `GatewayPrefixedWindowClient` 抽取的消费方**必须**捕获 `InvalidInferenceOutputError`（连同 `PrefixedExtractionUnavailable`）并透明回退至常规独立抽取器（记录 `fallback_reason="invalid_output"`），杜绝轻量模型偶发非法 JSON 导致静默丢事实。

## 共享 Core 原语（`prefixed_window.py`）与消费方接入

抽离 `src/powercontext/builtin/inference/prefixed_window.py` 导出：
- `WindowTurnBinding`、`CoalescedPrefixWindow`、`PrefixWindowResolution`
- `resolve_prefix_window(evidence, *, max_turns=8)`
- `build_prefixed_evidence_note(turn_count, *, artifact_family)`
- `estimate_prefixed_cost(instruction_tokens, prefix_input_tokens, prefix_output_tokens, *, cached_input_ratio)`
- `should_use_prefixed_window(window, instruction_text, normal_input_text, estimator, *, cached_input_ratio)`
- `GatewayPrefixedWindowClient`（封装 `/gateway/v1/extract`、`X-PowerContext-Scope-ID`、`one_pass` 多轮延续、可移植 `InferenceUsage` 解析与有界回退码）。

分阶段接入顺序：
1. **Atomic Memory**（`atomic_memory/prefixed_extraction.py`）：将 `prefix_handle()`、`GatewayPrefixedExtractor` 与 `GatewayPrefixedConversation`（`one_pass`）重构至 `prefixed_window.py`。
2. **Experience**（`experience/generation.py` / `incubation.py`）与 **Handoff**（`handoff/generation.py`）：当 `resolve_prefix_window()` 校验通过且成本门控批准时经 `GatewayPrefixedWindowClient` 复用终轮热前缀，否则无缝走原有路径，保持精确引用与 `omissions` 契约不变。

## 极简闭式缓存成本模型与现有路径对比

设第 `k` 轮终止时，可复用历史热前缀为 `P_hit,k`，`U_k` 为前缀抽取请求中需全价计算的新增内容（终轮助手输出及未对齐零头），`D_i` 为第 `i` 轮 Source 增量长度（均值 `D_bar`），`S` 为前缀复用追加指令开销（内联 JSON Schema + 边界说明 + Source 记录，约 530–600 tokens），`S_0` 为独立抽取指令开销（约 150–300 tokens），`α ∈ (0, 1)` 为服务商缓存读取折扣率（可按目标配置调整，默认 `0.1`），`k` 为聚合回合数，`N` 为复用同一终轮前缀扇出的整轨迹热路径制品数。

### 1. 细粒度增量制品（`Atomic Memory`，聚合 `k` 轮）

- **现有逐轮独立抽取（`k` 次）**：`C_ind_1(k) = sum_{i=1..k}(S_0 + D_i)`
- **现有合并独立抽取（1 次）**：`C_ind_k(k) = S_0 + sum_{i=1..k} D_i`
- **现有单轮前缀抽取（`k` 次）**：`C_pre_1(k) = sum_{i=1..k}(S + α * P_hit,i + U_i)`
- **提议聚合 `k` 轮前缀抽取（1 次）**：

```text
C_reuse(P_k, k) = S + α * P_hit,k + U_k
```

**在线路由条件**：当且仅当 `C_reuse(P_k, k) < C_ind(k)` 时走 `/gateway/v1/extract`。在常增量近似下（`D_i ≈ D_bar`），最小严格省钱聚合轮数为：

```text
k >= k_min = floor((S + α * P_hit,k + U_k) / (S_0 + D_bar)) + 1
```

若在 `K_max` 内仍无法满足 `C_reuse < C_ind`，**不等待**，立即无感回退常规独立抽取（`not_cheaper`）。

### 2. 整任务/整会话制品 `N` 路扇出（`Experience` / `Handoff` / 任务末 `Atomic Memory`）

- **核算边界**：前台正常推理已承担 1 次缓存写入（沉没成本）。后台 `1-Write, N-Read` 对比的是后台 `N` 次缓存读（`C_reuse = N * (S + α * P_hit + U)`）与后台 `N` 次独立全价重传（`C_ind = N * (S_0 + P_hit + U)`）。
- 两侧 `N * U` 抵消后，盈亏平衡条件化简为：

```text
C_reuse < C_ind  <=>  P_hit > (S - S_0) / (1 - α)
```

在 `α = 0.1`、`S - S_0 ≈ 500` 时仅需 `P_hit > 556` tokens 即进入净省钱区，在典型编码长轨迹中实测节省 **~73%–84%**。

> **Remark（向异构厂商缓存机制的推广）**：不同服务商在最小触发长度 `P_min`、块对齐粒度 `B`（如 DeepSeek 64-token、OpenAI 128-token）、显式写入溢价 `β` 与驱逐窗口 `τ` 上存在差异。不改变上述路由结构，只需将 `α * P_hit` 替换为期望有效项 `α * E[P_hit] + (P - E[P_hit]) + (β - 1) * W_new`（后台只读扇出 `W_new = 0`），即可无缝推广至任意商业或自部署后端。

## 量化验收指标与实测验证结果

以下全部指标均基于原型实现（413 个 Gateway 单测 + 49 个 pytest 全绿）接入真实在线模型 API 与真实 `pc-gateway` 遥测实测汇总。

### 量化验收记分表

| 指标编号 | 验收维度 | 目标阈值 | 原型实测结果 | 状态 |
| --- | --- | --- | --- | :---: |
| **M1a** | `prefix_chain` Source 元数据体积 | `< 220 B` / Source | **142 B**（紧凑 JSON，零正文） | 通过 |
| **M1b** | 窗口安全矩阵（兼容旧 `k = 1`、合法 `k = 2/4/8`、`/rewind` 断链、跨会话、非网关交错、目标不匹配、缺段、超 `K_max`） | `100%`（零来源错绑） | **10 / 10 (100%)**（含在线模拟 `/rewind` → `chain_broken`） | 通过 |
| **M1c** | `resolve_prefix_window()` CPU 延迟（1,000 次微基准） | `p99 < 1 ms` | **p99 = 2.88 µs**（`k = 1`）、**14.71 µs**（`k = 4`）、**24.88 µs**（`k = 8`） | 通过 |
| **M2a** | 成本门控零反噬安全性（33 个真实在线决策点，`α ∈ {0.10, 0.25, 0.50}`） | 放行项中反噬次数 `= 0` | **100% 零反噬安全（6/6 放行全实际省钱，0 次反贵）**；总一致率 84.85%（28/33，其余 5 项均为 1%–10% 边缘保守回退） | 通过 |
| **M2b** | 多回合编码轨迹净降本（`k = 4` 较合并常规，4.8k → 7.3k 前缀） | `α = 0.10` 时 `> 40%` | **-67.94%**（`α = 0.10`）、**-42.88%**（`α = 0.25`）、**-1.11%**（`α = 0.50`）；总耗时 **4.38s**（快于合并常规 5.10s / 逐轮 9.59s）；`k_min` 公式（2 / 3 / 4）与实测翻转点一致 | 通过 |
| **M3** | 核心 3 制品热前缀扇出（`Atomic + Experience + Handoff`，11.2k 终轮 handle） | KV 命中 `>= 85%`，`α = 0.10` 降本 `>= 75%`，Schema `100%` | **93.61% KV 命中**（`34,176 / 36,509`），**-83.91%**（`α = 0.10`）/ **-69.56%**（`α = 0.25`）/ **-45.66%**（`α = 0.50`），**100% Schema 与引用合法** | 通过 |
| **M4a** | 50 题 LoCoMo 严格 QA 非退化与自回声（`prefixed_anchored_guard` + 回退） | 较独立抽取 McNemar `p > 0.05`；自回声 `0%` | **28/50 (56.0%) vs. 28/50 (56.0%，McNemar `p = 1.00`)**；Cat 2 时序 **+21.4 pts**（64.3% vs. 42.9%）；原版守卫掉至 46.0%（-10 pts）；KV 命中 **90.3%**；自回声 **0.0%** | 通过 |
| **M4b** | 单位成本质量（**QPC**，每等效输入 Token 换取的质量） | 严格高于独立抽取与 `k = 1` | LoCoMo `k = 4` F1-QPC：**0.564** vs. 合并常规 **0.464（+21.4%）** 与 `k = 1` **0.169（3.3×）**；6 任务连续编码 Resolve-QPC：**0.468** vs. 传统记忆 **0.312（+50.0%）** 与无记忆 **0.211（+121.8%）** | 通过 |

### 真实编码轨迹多回合翻转明细（4 连续回合，4.8k → 7.3k Tokens）

| 抽取路径 | 真实 Input | 真实 Cached | KV 命中率 | 合法率 | 总耗时 | 等效输入（`α = 0.10 / 0.25 / 0.50`） | 较合并常规节省（`α = 0.10 / 0.25`） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 逐轮常规（×4） | 5,685 | 0 | 0.0% | 4/4 | 9,587 ms | 5,685 / 5,685 / 5,685 | -25.8% / -25.8% |
| 合并常规 `k = 4`（×1） | 4,520 | 0 | 0.0% | 1/1 | 5,096 ms | 4,520 / 4,520 / 4,520 | 基线 |
| 逐轮前缀 `k = 1`（×4） | 27,209 | 24,832 | 91.3% | 4/4 | 5,878 ms | 4,860.2 / 8,585 / 14,793 | -7.5% / -89.9%（反噬） |
| 2 轮聚合 `k = 2`（×2） | 14,555 | 13,312 | 91.5% | 2/2 | 7,563 ms | 2,574.2 / 4,571 / 7,899 | **+43.0%** / -1.1% |
| **4 轮聚合 `k = 4`（×1）** | **8,246** | **7,552** | **91.6%** | **1/1** | **4,375 ms** | **1,449.2 / 2,582 / 4,470** | **+67.94% / +42.88%** |

### 主流通用模型跨厂商复测结果（4 大主流模型生态）

采用完全一致的 4 轮编码轨迹、3 制品扇出轨迹与 15 题固定 LoCoMo-10 事实问答集（固定单一 Judge 消除评判漂移），我们在**四大主流模型生态**上完成了 Token 节省与产出质量一致性复测：

| 模型家族与协议 | `k = 4` KV 命中 / 等效输入节省（`α = 0.10`） | 3 制品扇出 KV 命中 / 节省（`α = 0.10`） | 较合并常规最小省钱 `k`（`α = 0.10 / 0.25 / 0.50`） | 15 题 LoCoMo Judge（`常规 → k = 4`） | Token F1（`常规 → k = 4`） | Schema 合法率（含回退） | 诱饵自回声 |
| --- | ---: | ---: | :---: | ---: | ---: | ---: | ---: |
| **DeepSeek**（`deepseek-flash`，Gateway Chat） | **91.6% / -67.9%** | **93.6% / -83.9%** | `2 / 4 / 4` | 14/15 → **13/15** | 42.6% → **47.1%** | 100%（**100%**） | **0%** |
| **OpenAI**（`gpt-6.2-sol`，**Gateway Responses API**） | **87.6% / -47.1%** | **87.6% / -73.0%** | `4 / 4 / 不划算` | 12/15 → **11/15** | 35.7% → 31.2% | 91.7%（**100%**） | **0%** |
| **Anthropic**（`claude-sonnet-5-5`，原生 Messages + Core 原语） | **88.6% / -64.1%** | **92.0% / -82.5%** | `2 / 4 / 4` | 14/15 → **12/15** | 15.0% → **24.1%** | 100%（**100%**） | **0%** |
| **Google**（`gemini-4-hydrogen`，Gateway Chat） | *（中转站未回传缓存字段）* | *（未回传）* | — | 13/15 → **13/15** | 61.4% → **62.9%** | 100%（**100%**） | **0%** |

#### 跨模型核心结论

1. **Token 节省在三大主流缓存生态稳定复现**：在回传缓存计数的全部三家生态（DeepSeek、OpenAI Responses、Anthropic Messages）上，`k = 4` 多回合聚合在 `α = 0.10` 下较合并常规节省 **47.1%–67.9%** 等效输入，3 制品扇出（`Atomic + Experience + Handoff`）KV 命中 **87.6%–93.6%**、节省 **73.0%–83.9%**。
2. **产出质量一致性与格式回退验证**：四家生态的诱饵自回声均为 **0%**；Token F1 在 3/4 个模型上反超合并常规（DeepSeek +4.5%、Claude +9.1%、Gemini +1.5%）；OpenAI `gpt-6.2-sol` 出现 1 次首次 JSON 非法并经 Core `InvalidInferenceOutputError` 回退成功恢复（**最终 Schema 合法率全员 100%**）。全部 60 题次汇总 Judge 准确率为常规 **53/60（88.3%）** vs. `k = 4` **49/60（81.7%）**（Gemini 精确持平，DeepSeek/GPT 各差 1 题，Claude 差 2 题）；全局默认开启前建议针对主力强模型补跑 50+ 题进一步确认统计显著性。
3. **协议与门控实测发现**：真实 OpenAI Responses API（`gpt-6.2-sol`）与 Gemini Chat（`gemini-4-hydrogen`）均成功通过真实网关捕获的 `k = 4` 连续链校验，并对模拟 `/rewind` 确定性返回 `chain_broken`；门控反噬在 GPT 上为 **0/13**、在 Claude 8k-token 扇出上为 **0/6**（但在 4k-token 扇出中因一次回退重试出现 3/9 边缘反噬），印证初期应保持 opt-in 并按目标配置标定 `α`；Gateway 原生 Anthropic Messages 路由留作后续独立扩展。

# Drawbacks

- **元数据开销**：每个网关捕获 Source 增加 142 字节 JSON（`prefix_chain`）。
- **轻量模型多回合漏抽风险**：过大的 `k` 可能稀释抽取召回率；通过 `max_turns` 硬上限（默认 8）、正向锚定指令与强制格式失败回退缓解。
- **服务商缓存 TTL 敏感性**：若队列积压超过服务商缓存 TTL，`/gateway/v1/extract` 将按非缓存计费；首版不引入人为定时等待，使抽取紧跟回合结束触发。

# Rationale and alternatives

- **为何采用密码学 `prefix_chain` 而非 `journal_position`？** `journal_position` 无法识别并发多会话交错、`/rewind`、`/fork` 或客户端压缩；`parent_prefix_digest == prev.post_turn_digest` 在零正文落盘下精确证明原样包含关系。
- **为何本 RFC 收敛至 Atomic Memory、Experience 与 Handoff（将 Topic Memory 延后）？** 这三个热路径制品均具备清晰的单趟抽取/合成边界且立刻产生高额收益；Topic Memory 的多阶段 Probe / Work-Planner 引擎更适合在 `prefixed_window.py` 稳定后单独立 PR 接入。
- **为何 Stage 1 采用单参数 `α` 闭式门控而不暴露运行时命中概率参数？** 避免为尚未实现的校准模块引入未标定参数，同时在 33 个真实在线门控决策点上已实现 100% 零反噬安全。

# Prior art

- **PowerContext 单回合前缀抽取**（[#2413](https://github.com/oceanbase/powercontext/issues/2413)，`atomic_memory/prefixed_extraction.py`）与 Gateway `PrefixStore`：奠定了单回合热前缀复用与 `prepared_contexts` 绑定检查基础；本 RFC 将其泛化为可验证的 `k`-turn 链与 3 制品热路径扇出。
- **前台 Agent 提示词缓存研究**：*Don't Break the Cache*（[arXiv:2601.06007](https://arxiv.org/abs/2601.06007)）与 *Silent and Costly*（[arXiv:2610.34817](https://arxiv.org/abs/2610.34817)）分析了前台前缀保活；本 RFC 将缓存一致性延伸至后台多制品抽取与可验证 `prefix_chain` 来源绑定。
- **提示词压缩中的缓存成本反转**：*CAPC*（[arXiv:2607.15516](https://arxiv.org/abs/2607.15516)）对输入压缩的缓存阶梯反噬进行了建模；本 RFC 面向的是后台记忆抽取的在线成本路由与 `k`-turn 聚合摊销。
- **记忆系统中的静态模板缓存**：*VikingMem*（[arXiv:2605.29640](https://arxiv.org/abs/2605.29640)）缓存静态抽取指令与 Schema；本 RFC 复用前台 Agent 刚生成的实时完整对话轨迹热前缀并向多制品扇出（`1-Write, N-Read`）。

# Unresolved questions

1. 默认 `max_turns`（`K_max`）应设为 `4`（轻量模型上召回更稳）还是 `8`（编码工具循环摊销更高）？
2. `cached_input_ratio`（`α`）按目标配置可配是纳入 Stage 2 PR，还是作为后续小 PR 单独提交？

# Future possibilities

- **Topic Memory 单趟 Global Evolver 接入**：在批次全部构成单一连续会话窗口且未触发 Work-Planner 拆分时复用 `prefixed_window.py`。
- **自适应缓存命中率校准**：将观测到的 `InferenceUsage.cache_read_tokens / prefix_input_tokens` 反馈至按年龄分桶的 `E[P_hit]` 估计器，自动适应不同服务商 TTL 差异与自部署引擎的动态驱逐。
- **可选短空闲攒批窗口**：待观测生产环境真实窗口大小分布后，再评估面向高频短聊天的 10–30 秒可选空闲攒批等待。
