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

烟测标记 `g8a_acceptance=pending`。完整合格的测量若未达到预登记预算，则报告 `g8a_acceptance=failed` 和 `basic_budget_pass=false`。正式验收需要四组负载全部达标、干净钉住的源码、release 二进制及通过的预算判定。

按 [RFC #3392](../rfcs/3392-gateway-turn-context-lifecycle.md) 的约定，模型路由只在 Gateway 配置。共享 fixture 将 Gateway 的上游设为受控的本地 provider，并让直连客户端访问同一个端点。Gateway 组经过生产环境使用的监听入口。Core 对两组都执行 Scope 访问控制和内容扫描，不选择或批准 provider。

两组使用相同的合成服务凭据，在测试 Scope 中拥有 `scope.viewer` 角色。Gateway 客户端使用单独的合成密钥。两组都只将 provider 凭据发给 provider，Core 的扫描内容不含这些凭据。评估器负责负载、计时、资源采样和报告。#2466 的共享 fixture 负责启动、就绪、授权、诊断日志和回收。

## 运行前登记

在首次正式运行前保存：预算（S: ΔP99 ≤20 ms、吞吐 ≥90%；L: ΔP99 ≤50 ms、吞吐 ≥80%）、机器和资源上限、负载以及**被测基线的 Gateway/Core 完整提交哈希**。不要在结果出来后换提交或门槛。记录旧版和候选版的准确构建命令、Rust 优化配置和 Python 环境；在各自独立的干净检出目录构建，不拿当前工作区未提交的代码冒充旧版。当前工具按给定二进制、Core 源目录和 Python 解释器运行；哈希和源码提交均写入结果，但无法独立证明二进制由该源码构建，须保留构建记录。

小样本烟测覆盖四组负载和两项严格拒绝门禁，但不构成性能结果、前后对照或 G8-A 验收；必须在干净的钉住提交上运行并归档完整注册负载，才能发布实测基线。

在原有的 Core 目标审批契约下，2026-12-06 预登记的首个 Gateway/Core 待测基线为上游 master `928b6986e9b02f379c14ae716888547855b3120b`。这次登记没有给出性能结果或收益。更早的历史锚点 `69b2d7e2ac1aacc05f386d04d4616aa9254b3f5d` 早于目标审批机制，已与该契约不兼容。复现原实验或比较其报告时，请使用 [#3062](https://github.com/oceanbase/powercontext/pull/3062) 中的运行器和比较器。

按 RFC #3392 运行时需要另行预登记新基线。当前比较器要求两份报告的 `environment` 都包含 `context_check_schema=powercontext.context-check.v2` 和 `protection=enforcing`，拒绝旧契约的报告。若要说明某项改动带来的性能收益，须指明改动，并在相同契约下测量前后两个钉住的提交。契约不兼容时应标记为不可比，保留完整检查。

将 `RUNNER` 设为**本 benchmark 检出目录**中脚本的绝对路径。在干净的**被测检出目录**根目录执行以下命令。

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

比较命令同时核对各结果目录中 `samples.jsonl` 的 SHA-256、条数，并从原始样本重算组别/轮次/结果、成功延迟分位、吞吐量算术关系以及由此得出的预算和资格结论；样本缺失、被更改或与摘要不符时拒绝比较。吞吐量依赖摘要中记录的每组计时窗口，无法仅凭逐请求样本独立还原；CPU/RSS、环境来源、负向探测和预算阈值也不能由样本文件认证。同目录的 SHA-256 和此一致性检查都不是防止协同改写的签名。`result.json` 记录运行器及其子进程继承的地址空间、打开文件数和 CPU 时间的系统软/硬上限（不支持时标记 `unavailable`）；前后对照拒绝资源上限不一致或缺失的结果。其他容器配额、亲和性及外部限流不由此字段证明相同，正式运行须另行登记。保留结果文件与原始样本同目录归档。

## 方法与结果

每个并发组都在同一个 Core 和本地固定响应 provider 上交错运行直连与 Gateway 两条路径（3 轮，轮次顺序 AB/BA/AB）。S 的输入/输出各 8 KiB、并发 1/8。L 的输入/输出各 256 KiB、并发 1/4。每条路径每轮先预热 ≥200 次，再以 ≥2,000 个**完成样本**为目标，最多尝试目标数的两倍。`--timeout` 为两组一致的单样本端到端时限，覆盖 Core 输入扫描、provider 请求/响应和 Core 输出扫描。达到尝试上限仍不足则标记该轮覆盖不完整。失败、拒绝和超时留在原始样本和计时窗口中，不计入成功延迟分位值，也使预算判定失败。正式预算判定还要求被测检出目录干净、Gateway 使用 release 二进制。更短的 `--samples`、`--warmup` 或 `--rounds` 只能用于烟测，报告明确标为**未评估**。manifest 记录基准事件循环模式，并查询运行中的 Core 进程以获取其实际 asyncio debug 模式。两者不一致时拒绝运行，比较时也拒绝模式不同的结果。

两组都先请同一个真实 Core 扫描渲染后的 JSON 输入（`before_send`），通过后再发送给 provider。两组都缓冲完整响应，交给 Core 扫描输出（`before_release`），通过后才向客户端交付内容。每次扫描都要求 Core 返回与请求阶段匹配、覆盖完整的 enforcing 模式 v2 放行结果。

预检时 provider 将两组实际接收的字节数和 JSON 语义内容分别与登记的负载核对，允许 JSON 键顺序不同。预热和计时时则按各自经过验证的预检摘要及字节数校验，不对每条计时请求解析 JSON。fixture 要求两组遇到合成禁止输入时都不向上游发送请求，遇到禁止输出时都不向客户端交付任何模型内容。Gateway 组必须返回不含模型内容的拒绝响应。fixture 不重新实现隐私规则，也不使用裸连来衡量“纯 Gateway 开销”。

`ΔP99 = P99(Gateway 首次内容释放) − P99(同等检查直连首次内容释放)`；完成吞吐比为两个 arm **完成数/各自测量时长**之比。这里是非流式 Chat，首个客户端响应正文、strict 释放与完整客户端响应分开记录；本地 provider 不存在真实模型 TTFT。资源采样覆盖 Core 和 Gateway 两个进程，报告是采样峰值 RSS 和 CPU 时间，不是持有字节预算，也不代表每个阶段的精确成本。采样可能漏掉更短的瞬态峰值。路径中的样本是合成内容，但日志仍应作为本地实验文件处理。

输出目录含 `samples.jsonl`（含预热、失败）、`result.json`（环境、提交、负载、预算、轮次结果和原始样本文件的条数/SHA-256）、`report.md` 和分进程启动日志。manifest 会记录选定 Core 解释器的绝对路径，但不解析虚拟环境符号链接。启动/预检失败另写 `failure.json`，不能把部分结果视为通过。所有数字仅适用于记录的平台/提交/负载；安全语义不等价的跨提交延迟变化不能归因于某个功能的纯开销。准确重放、容量/取消回收、完整任务 token/费用及真实模型质量分别依赖 #2465、#2464、#2463 和单独授权实验；本入口未执行时不能关闭整个 #2467。
