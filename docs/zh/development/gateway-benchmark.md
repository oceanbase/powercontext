---
title: "Gateway 本地基准复现"
description: "在真实 Core、Gateway 和本地受控 provider 上重复执行同等检查直连与 Gateway 对照。"
---

# Gateway 本地基准复现

此入口对应 [#2467](https://github.com/oceanbase/powercontext/issues/2467) 的 G8-A。运行的是**真实 Core 进程和真实 Rust Gateway listener**，仅 provider 为固定延迟 20 ms 的本地模拟服务。不发送真实模型请求；其 usage、token、费用、缓存命中和任务质量都记为未执行/未知。需要 Python `server` 开发依赖、`psutil`、Rust 工具链。CI 只执行小样本功能烟测；完整基准由本地显式运行，不是 CI 门禁。

## 交付边界

此命令、负载、预算和报告格式是 **G8-A 的先行交付**；评估器消费 #2466 的 `GatewayProcessFixture`。正式基线还需要在干净的钉住提交上跑满四组负载并归档结果；进程生命周期由 fixture 负责。#2465 的准确重放、#2464 的容量/取消回收和 #2463 的真实用量属于后续 G8-B；阶段 PR 可以先合，不能因此关闭 #2467。预算失守时保留原结论，由相应功能任务决定是否优化，不在评估脚本里绕过强制检查。

## G8-A 验收表

| 项目 | 当前入口可验证 | G8-A 正式验收还需 |
| --- | --- | --- |
| 预登记预算、S/L 负载、结果格式 | 已固定；烟测可检查输出与缺失状态 | 正式执行前确认平台、资源限制及钉住的源码/二进制构建记录 |
| 同等检查的直连 / Gateway 对照 | 本地真实进程小样本与拒绝门禁可验证 | 已消费 #2466 的真实进程公共 fixture；仍需跑满注册负载 |
| 实测基线 | 小样本明确为未评估 | 四个并发组分别完成 ≥200 预热、≥2,000 完成样本、交错 3 轮；归档原始样本与复现命令 |
| 后续费用、准确重放、容量回收 | 一律为未执行或未知 | 属于 G8-B，不能用模拟数值补足 |

烟测标记 `g8a_acceptance=pending`；完整合格的测量若未达到预登记预算，则报告 `g8a_acceptance=failed` 和 `basic_budget_pass=false`，而非待测。正式验收需要四组负载全部达标、干净钉住的源码、release 二进制及通过的预算判定。本地烟测以合成服务凭据启动强制 Access 的 Core，给运行器授予与 Gateway 同一 Scope 的必要权限；直连在发送前必须核对 Core 批准的 endpoint/协议与本地 provider 一致。Gateway 客户端使用另一合成密钥；两个 arm 都向 provider 发送凭据，但凭据不进入 Core 的内容检查。共享 fixture 通过受控测试环境提供本地 provider 目标；评估器仍要求直连 arm 在发送前核对 Core 批准的 endpoint 和协议与该 provider 一致，并通过生产 listener 执行 Gateway arm。评估器只负责 workload、计时、资源采样和报告；#2466 负责启动、就绪、授权、诊断日志和回收。

## 运行前登记

在首次正式运行前保存：预算（S: ΔP99 ≤20 ms、吞吐 ≥90%；L: ΔP99 ≤50 ms、吞吐 ≥80%）、机器和资源上限、负载以及**被测基线的 Gateway/Core 完整提交哈希**。不要在结果出来后换提交或门槛。记录旧版和候选版的准确构建命令、Rust 优化配置和 Python 环境；在各自独立的干净检出目录构建，不拿当前工作区未提交的代码冒充旧版。当前工具按给定二进制、Core 源目录和 Python 解释器运行；哈希和源码提交均写入结果，但无法独立证明二进制由该源码构建，须保留构建记录。

小样本烟测覆盖四组负载和两项严格拒绝门禁，但不构成性能结果、前后对照或 G8-A 验收；必须在干净的钉住提交上运行并归档完整注册负载，才能发布实测基线。

预登记的首个兼容基线的 Gateway/Core 源码提交为上游 master `928b6986e9b02f379c14ae716888547855b3120b`（2026-12-06、benchmark 合入前固定）。这只是待测提交，**不是**已完成的性能测量，也不宣称后续改动已有收益。旧历史锚点 `69b2d7e2ac1aacc05f386d04d4616aa9254b3f5d` 早于 Core 授权目标解析，不符合本运行器的强制检查契约；不能通过削弱检查强行做前后对照。今后要宣称某项改动带来收益，须明确改动，在安全语义兼容的前后钉住提交上运行；不兼容则标不可比。测试脚本使用**本 benchmark 检出目录**的版本；从干净的被测检出目录运行，设置 `RUNNER` 为实际绝对路径：

```bash
cargo build --release --locked --manifest-path gateway/Cargo.toml -p pc-gateway-app --bin pc-gateway
uv sync --extra server
export PC_GATEWAY_BINARY="$PWD/gateway/target/release/pc-gateway"
RUNNER=/absolute/path/to/benchmark-checkout/tests/evaluation/gateway/benchmark.py
uv run python "$RUNNER" \
  --gateway-binary "$PC_GATEWAY_BINARY" \
  --gateway-source "$PWD" --core-source "$PWD" \
  --core-python "$PWD/.venv/bin/python" \
  --output /tmp/gateway-baseline-current
```

`PC_GATEWAY_BINARY` 是 Gateway 集成测试和 benchmark 烟测共用的真实 Gateway
二进制变量。评估器不使用 benchmark 专属的二进制变量；正式运行仍应通过
`--gateway-binary` 显式传入相同路径。

如果单独预登记了某项改动的前后对照，应在两个钉住的检出目录使用相同命令，输出到不同目录。执行器脚本可从同一个 benchmark 检出目录运行，但 `--gateway-source`、`--core-source`、`--core-python` 和 `--gateway-binary` 都必须指向目标检出目录。在当前版本配置约定变化时，不悄悄替换旧版的安全语义：无法完整检查的旧版明确标为不兼容。成功运行后比较：

```bash
uv run python /absolute/path/to/benchmark-checkout/tests/evaluation/gateway/compare.py \
  /tmp/gateway-baseline-before/result.json \
  /tmp/gateway-baseline-after/result.json \
  --output /tmp/gateway-comparison.json
```

运行器在 `environment.core_process_sha256` 中记录自身 Core 启动脚本（`tests/e2e/gateway_core_process.py`）的 SHA-256。即使两个被测检出目录都干净，脚本摘要缺失或不一致也会拒绝比较。旧结果保留为历史证据，新对照需用同一运行器重测双方。

比较命令同时核对各结果目录中 `samples.jsonl` 的 SHA-256、条数，并从原始样本重算组别/轮次/结果、成功延迟分位、吞吐量算术关系以及由此得出的预算和资格结论；样本缺失、被更改或与摘要不符时拒绝比较。吞吐量依赖摘要中记录的每组计时窗口，无法仅凭逐请求样本独立还原；CPU/RSS、环境来源、负向探测和预算阈值也不能由样本文件认证。同目录的 SHA-256 和此一致性检查都不是防止协同改写的签名。`result.json` 记录运行器及其子进程继承的地址空间、打开文件数和 CPU 时间的系统软/硬上限（不支持时标记 `unavailable`）；前后对照拒绝资源上限不一致或缺失的结果。其他容器配额、亲和性及外部限流不由此字段证明相同，正式运行须另行登记。保留结果文件与原始样本同目录归档。

## 方法与结果

每组在相同 Core、相同固定响应 provider 上交错运行直连、Gateway（3 轮，轮次顺序 AB/BA/AB）。S 的输入/输出各 8 KiB、并发 1/8；L 各 256 KiB、并发 1/4。每个 arm/轮先预热 ≥200 次，再以 ≥2,000 个**完成样本**为目标，最多尝试目标数的两倍；达到上限仍不足则标覆盖不完整。`--timeout` 为两组一致的单样本端到端时限，覆盖 Core admission、provider 请求/响应和 Core release。失败、拒绝和超时留在原始样本和计时窗口中，不计入成功分位值，也使预算判定失败。正式预算判定还要求被测检出目录干净、Gateway 使用 release 二进制。更短的 `--samples`、`--warmup` 或 `--rounds` 只能用于烟测，报告明确标为未评估。manifest 记录基准事件循环模式，并查询运行中的 Core 进程以获取其实际 asyncio debug 模式；两者不一致时拒绝运行，比较时也拒绝模式不同的结果。直连组对同一 JSON 负载逐次向真实 Core 执行目标解析形式的 `before_send`，发往相同 provider，缓冲完整响应并执行 `before_release`。Gateway 组启用强制 Core 目标绑定，因此测量期间的 admission 也会解析并授权同一个目标。预检时 provider 将两个 arm 实际接收的字节数和 JSON 语义内容分别与注册负载核对，允许 JSON 键顺序不同；预热和计时时按各自经过验证的预检摘要及字节数校验，不对每条计时请求解析 JSON。fixture 还要求两组对合成禁止输入零发送、对合成禁止输出零客户端内容释放；Gateway 组必须返回不含内容的拒绝 envelope。不复写隐私规则，不使用裸连当“纯 Gateway 开销”。

`ΔP99 = P99(Gateway 首次内容释放) − P99(同等检查直连首次内容释放)`；完成吞吐比为两个 arm **完成数/各自测量时长**之比。这里是非流式 Chat，首个客户端响应正文、strict 释放与完整客户端响应分开记录；本地 provider 不存在真实模型 TTFT。资源采样覆盖 Core 和 Gateway 两个进程，报告是采样峰值 RSS 和 CPU 时间，不是持有字节预算，也不代表每个阶段的精确成本。采样可能漏掉更短的瞬态峰值。路径中的样本是合成内容，但日志仍应作为本地实验文件处理。

输出目录含 `samples.jsonl`（含预热、失败）、`result.json`（环境、提交、负载、预算、轮次结果和原始样本文件的条数/SHA-256）、`report.md` 和分进程启动日志。manifest 会记录选定 Core 解释器的绝对路径，但不解析虚拟环境符号链接。启动/预检失败另写 `failure.json`，不能把部分结果视为通过。所有数字仅适用于记录的平台/提交/负载；安全语义不等价的跨提交延迟变化不能归因于某个功能的纯开销。准确重放、容量/取消回收、完整任务 token/费用及真实模型质量分别依赖 #2465、#2464、#2463 和单独授权实验；本入口未执行时不能关闭整个 #2467。

## SQLite 审计诊断

在本地基准命令中加入 `--audit-timing` 排查 #3567。去掉该参数后重复相同负载，检查探针开销。临时 Core 在检查事件中增加单调时钟时间戳，不记录 SQL、参数或请求内容。启用探针的运行不参与 G8-A 验收，`compare.py` 也不会加载其结果。

`result.json` 按轮次和请求路径报告预热结束后的 `audit_timing`。它统计审计批次数和执行超过 10 ms 的次数，并给出以下三个 SQLAlchemy 区间的 P50/P95/P99，单位为毫秒。

- `execute_ms` 从批量插入审计记录前的游标执行事件到执行后的事件，包含驱动调度。
- `precommit_ms` 从执行返回到开始提交。
- `commit_to_checkin_ms` 包含提交、清理及连接归还连接池的时间。

如果测量请求失败、检查次数异常（每请求两次），或批次计时缺失或无效（每次成功检查一个批次），则该路径的诊断结果标为不完整。这些区间无法单独量出 SQLite 锁等待、工作线程排队或事件循环恢复的时间。各区间的百分位数不能相加得到端到端延迟。
