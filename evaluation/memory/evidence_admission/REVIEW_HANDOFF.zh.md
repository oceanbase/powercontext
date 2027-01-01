# Issue #2074 审阅交付

本页用于审查当前评估实现及其交付边界。相关 PR 为
[oceanbase/powercontext#2541](https://github.com/oceanbase/powercontext/pull/2541)。
完整说明见 [英文 PR 说明](PR_DESCRIPTION.md)和[中文 PR 说明](PR_DESCRIPTION.zh.md)。
唯一冻结历史结论仍为 **`insufficient_evidence`**；本评估不修改生产准入行为，也不宣称全部验收通过。

## 当前实现与审查重点

- 当前 v18/v19/v20 准备及评分使用 `literal-variants-v2`。
  `exact-literals` 和 `validation-literal-offset` 均有命令、配置路径、作业、阈值四个独立子原子，
  每个子原子绑定精确字面量及实际 UTF-8 源范围。复合句不会被自动判定为一个原子事实。
- 准备身份和审阅上下文绑定评分协议及原子真值。v9/v10 默认 `v1` 行为保留；
  不将当前真值套用到旧会话，不改历史合同、原响应、原评分或冻结哈希。
- 缺少合格正式审阅时，`bounded_projection_follow_up_required` 和 `no_production_change` 均不能形成。
  旧格式 Pipeline 拒绝记录缺少 `score_required` 字段时也受此门槛约束。
- 人工评分追加为 `reviews/<call_id>.human.json`，不覆盖原状态或审计。
  assistant 判断只作为 `assistant_diagnostic_score` 展示，不能代替正式语义判定。
  原诊断保存在旧状态缓存时，追加人工评分后仍须重新核验并保留；缓存分数不符时明确拒绝。
  导入前发现缓存不符时不发布人工派生文件，报告也重新核验，不接受无法通过支持读取路径的追加记录。
- 正常返回的输出读取 `.output.json`；Pipeline 拒绝但 schema 有效的输出读取 `.parsed.json`。
  两条路径都核验原调用、输入、请求、响应、候选及审阅上下文绑定。
  拒绝记录在审阅后仍保持拒绝，不计入已交付事实或合格字面量。
- UDS 启动测试隔离标准日志配置，保留成功/失败退出码及 socket 清理断言，
  不依赖上游已移除的 CLI 日志导入别名。
- v12/v13 的 Git 冻结回归使用独立的临时 Git 仓库，读取真实 HEAD blob；
  验证已提交字节通过，修改后、仅暂存和未跟踪字节被拒绝。
  测试不要求实际项目工作树已提交，也不改变生产冻结守卫。

审查代码时重点确认上述边界和相关回归断言，不把测试数据中的 `reviewer_kind="human"`
解释为真实人员已经完成历史语义审阅。当前能力及错误处理见 [README](README.zh.md)。

## 历史结果与可支持的结论

| arm | 计划及尝试 | 有效 Pipeline 输出 | 已知输出失败 | 历史不可用 | 未运行 |
| --- | ---: | ---: | ---: | ---: | ---: |
| complete-projection-v1 | 42 | 41 | 0 | 1 | 0 |
| window-reduction-v1 | 102 | 102 | 0 | 0 | 0 |
| bounded-fragments-v3 | 327 | 148 | 178 | 1 | 0 |
| 合计 | 471 | 291 | 178 | 2 | 0 |

原线上请求已全部尝试，469 个可用响应曾在其原执行环境回放匹配，两次响应及用量仍不可用。
候选的历史输入覆盖为父事实 495/495、原子事实 531/531；这些计数包含预算及重放，
采用原评分定义，不等于生成保留率，也不证明当前四子原子定义下的指标。

已记录失败包括 177 次错误引用、1 次结构化输出失败，以及 6 个有效 Unicode 输出各保留 1/3 个必需字面量。
历史 `candidate_known_quality_failure_rows=185` 包含一个不可用结果，不能将其全部解释为确认的模型错误。
现有证据否决当前冻结候选进入生产，不证明现状覆盖所有工作负载，也不证明所有有界策略均无价值。

结果包、下载地址及校验和见 [RESULTS_ARTIFACT.md](RESULTS_ARTIFACT.md)。
历史执行修订为 `1515a0d11cc2040d0beb341f6626a33c09cce73b`；
历史代码、锁定环境及复现边界见 [HISTORY_REPRODUCTION.md](HISTORY_REPRODUCTION.md)。
公开归档不含原私有 Source、完整提示或私有响应正文，不能从公开索引恢复这些材料。

## 人工审阅：已记录与未完成

审阅者为任务发起用户本人，公开记录使用 `issue-2074-requesting-user`。
没有建立第二位独立审阅者身份，不能称为独立人工复核。

已报告 46 条抽查描述，覆盖 11 个场景；29 条可唯一定位，17 条仍缺少明确的 arm 或请求下标。
已绑定的部分判断为两处错误归因及 13 个非原子候选。抽查描述不等于完整候选评分，
不能把“未发现问题”展开为所有语义字段通过，也不能直接从未决候选总数中扣除 46。
详情见 [HUMAN_REVIEW.zh.md](HUMAN_REVIEW.zh.md)，定位确认入口见
[REVIEW_CONFIRMATION.zh.md](REVIEW_CONFIRMATION.zh.md)。

| arm | 有效输出中的未决候选 | 被拒绝输出中的未决候选 | 合计 |
| --- | ---: | ---: | ---: |
| complete-projection-v1 | 41 | 0 | 41 |
| window-reduction-v1 | 64 | 0 | 64 |
| bounded-fragments-v3 | 121 | 307 | 428 |
| 合计 | 226 | 307 | 533 |

有效输出待审涉及 133 次调用，被拒绝输出诊断涉及 177 次调用。
队列位于结果包内 `results/v20-review/semantic-review-queue.json`，
失败索引位于 `results/v20-review/failure-audit-index.json`。
候选数、调用数、比较行数及独立事实数不得混用。

若继续交付 `insufficient_evidence`，上述未决项和不可用证据作为明确限制保留；
不要求为收尾重新调用模型，也不要求将候选修到通过。
若需要完整生成质量比较，则须取得原始审计材料，并逐候选判定支持性、归因、原子性、事实覆盖及精确字面量。
完成有效输出的判定，不会自动消除被拒绝输出的诊断未决或两次不可用响应。

## 审阅材料的核对方法

1. 使用 `call_id` 定位私有会话 `state.json` 中的原记录。
2. 使用 `row_id` 打开 `inputs/<row_id>.json`，按从 0 开始的 `input_index` 选择实际输入。
3. 对照 `audit/<call_id>.request.json`，确认允许的 evidence ID 及原始请求内容。
4. 正常返回读取 `.output.json`；schema 有效但被 Pipeline 拒绝时读取 `.parsed.json`。
   同时核对原 `.response-bytes.json` 和 `.review.json`，不能通过改名绕过输出身份校验。
5. 使用准备清单中的 `sample.supports` 核对不可变物化、投影及允许范围，
   同时阅读候选的 `text` 与 `description`。
6. Unicode 检查使用 JSON 解码后的 UTF-8 字节，不做规范化、strip 或换行转换。
7. 人工结论写入新的绑定审阅文件；保留原输入、响应、状态和归档报告，派生报告导出到新位置。

文件索引的 SHA-256 对原文件字节计算；评估绑定使用各自的规范化规则。
原响应绑定为 `digest(raw_bytes.hex())`，候选输出绑定为 `digest(output.model_dump(mode="json"))`。
历史会话须使用匹配执行代码中的 `models.digest` 及评分绑定函数；
当前 `literal-variants-v2` 会话使用 `v18.scoring.ground_truth` 和 `v18.scoring.review_binding`。
后者还绑定评分协议和真值哈希。新旧绑定不能混用，不能重建哈希后覆盖原收据。

当前工作区没有原私有会话审计材料。公开审阅收据及其下载见
[HISTORICAL_REVIEWS.zh.md](HISTORICAL_REVIEWS.zh.md)；收据不能代替缺失的原始内容。
如找回原材料，须在兼容且身份核验通过的环境中建立独立修正分析，保留原归档。

## 工程验证与合并边界

当前本地修复及验证范围见 [PR_DESCRIPTION.zh.md](PR_DESCRIPTION.zh.md#how-was-this-change-tested)。
最终隔离合并固定上游 `bfd1a029c` 后，完整评估目标为 1779 passed、48 skipped、2 deselected，
根环境 recovery/budget 阶段另有 137 passed，完整 UDS 文件 34 passed。
该验证使用 Python 3.14.5；实际分支已通过 `50f15bebe` 合入该上游，完整 Git 树与隔离验证树一致。
之后仅更新发布状态文档；这不能代替当前 PR 或全部 Python 版本的 CI。
模拟 provider 回归不证明历史重评分、独立人工语义判定或新增真实 provider 验收。

上游整合基线、隔离验证与历史整合记录见 [UPSTREAM_INTEGRATION.zh.md](UPSTREAM_INTEGRATION.zh.md)。
旧整合快照中的冲突列表、提交计数和发布状态不能作为当前分支状态。
合并仍需最终代码及上游组合的工程检查、当前提交对应 CI，以及维护者正式审阅。
当前代码的助手核查不构成维护者批准，也不能写入人工语义评分。
