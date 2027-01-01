---
title: 跨 Scope 共享 Source
description: 共享一条文本消息、订阅后续消息，并管理已交付引用的访问权限。
---

# 跨 Scope 共享 Source

团队只记录一次决定，小林的个人 Scope 收到一条引用，拥有自己的 Source ID 和 journal 位置。读取引用时可以看到原文和元数据。各 Scope 可以独立加工自己的 journal。

在一次性[本地 Server](../develop/api-quickstart.md) 上依次执行以下 Python 代码。示例会创建两个 Scope，共享一条消息，订阅后续消息，最后清除第一条消息。全程无需模型。如果 Server 启用了 Bearer 认证，请为该 Server 设置 `POWERCONTEXT_TOKEN`。

两次操作都用 `POST /v1/source-subscriptions`，所有参数都放在 JSON 请求体中，URL 不接受查询参数。把存放原文的 Scope 填入 `source_scope_id`，在 `targets` 中列出 1 至 100 个不同的接收 Scope。**传入 `source_id` 只交付这一条消息，省略它就持续订阅后续消息。** 空白字符串和 `null` 都不是有效 ID。

每个目标独立提交。即使 HTTP 返回 200，也要逐项检查 `results`。结果与请求顺序一致，每项都有接收方的 `scope_id`。失败时返回 `status=failed` 和 `reason`，例如 `access_denied`。目标重复或参数格式错误时，整批请求会在写入前返回 HTTP 422。

## 选择在哪个 Scope 加工消息

```python
import json
import os
import time
from urllib.request import Request, urlopen
from uuid import uuid4

base = os.environ.get("POWERCONTEXT_URL", "http://127.0.0.1:8000").rstrip("/")


def api(method, path, data=None):
    headers = {"Content-Type": "application/json"}
    if token := os.environ.get("POWERCONTEXT_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    body = None if data is None else json.dumps(data).encode()
    request = Request(base + "/v1" + path, data=body, headers=headers, method=method)
    with urlopen(request, timeout=10) as response:
        return json.load(response)


def create_scope(title, enabled):
    return api("POST", "/scopes", {
        "title": title, "summary": "Planning", "idempotency_key": str(uuid4()),
        "processing_enabled": enabled,
    })["scope_id"]


group = create_scope("Team", False)
personal = create_scope("Lin", True)
```

`processing_enabled` 默认为 `true`。Scope 响应省略默认值，暂停时返回 `false`。示例关闭了团队 Scope 的加工开关，它仍可保存和分发消息，Source 驱动的生成和 flush 不会推进加工游标。已有制品仍可读取，也可以手工写入。修改时向 `PUT /v1/scopes/{scope_id}` 提交当前 Scope 字段和 `expected_version`，省略开关会保留原值。重新开启后从原游标继续，仍受模型配置和各类制品策略限制。

Worker 在每次执行 Dream 前检查输入，包括 Skill、Handoff 和 Prompt 的 Dream。暂停加工后，直接选用 Source 的 Dream 保留在队列中，不消耗尝试次数。只选用已有制品的 Dream 仍可执行，但同一队列按提交顺序处理。如果队首的 Dream 在等待恢复加工，后面的 Dream 也会等待。已有候选在输入仍有效时可以审批。需要推进 Source 游标的 Profile 审核须等恢复加工后再处理。

## 交付一条消息

指定 `source_id` 时，服务端同步交付这一条消息，不写订阅表，也不改变已有订阅的修订号和分发水位。每个目标可以提供 `subject_id` 和 `purpose`，不能传 `rule` 或 `expected_revision`。

请选择已采集、适合生成且非空的纯文本 Content Source。结构化对象或数组、Working Note、交接回执、Task Outcome 和引用都不能共享。接收 Scope 的所有读者都能通过引用看到正文和元数据。引用中的 `metadata.scope_reference` 由服务端填入，原文的同名字段仅在读取原文时可见。共享前请确认正文和元数据适合这些读者。

```python
api("POST", "/sources/content", {
    "scope_id": group, "source_id": "M1", "content": "Lin will publish the schedule on Friday.",
})
original = f"/scopes/{group}/sources/content/M1"
result = api("POST", "/source-subscriptions", {
    "source_scope_id": group, "source_id": "M1",
    "targets": [{"scope_id": personal, "subject_id": "lin", "purpose": "Follow up on tasks"}],
})["results"][0]
if result["status"] == "failed":
    raise RuntimeError(result["reason"])
ref = result["source_ref"]
inbox = f"/scopes/{personal}/sources"
record = api("GET", f"{inbox}/{ref['source_type']}/{ref['source_id']}")
print(record["content"], record["origin_scope_id"], record["origin_ref"])
```

首次交付返回 `delivered`，带有 `source_ref` 和 `journal_position`。按相同参数重试会返回 `existing`，引用和位置均不变。首次交付后，原文和接收方视角就固定下来。用途或主体冲突时返回 `failed` 和原因。

原文的 `storage_kind=inline`。可读引用返回 `storage_kind=scope_reference`、`reference_state=active`、`origin_scope_id` 和 `origin_ref`。在个人 Scope 读取引用详情时，用 `source_ref` 中的 Source ID。列表会隐藏不可用记录。

## 订阅新消息

省略 `source_id`。首次订阅只需提供两个 Scope ID，服务端默认使用 `rule=all` 和 `expected_revision=0`。成功时返回 `subscribed`，`subscription` 中包含订阅修订详情。后台从团队 journal 的当前末尾之后开始，异步交付所有符合条件且由发布方显式标记 `metadata.publish_to_subscribers=true` 的消息。该标记必须是 JSON 布尔值。需要历史消息时，按上例逐条交付。

```python
pair = f"/scopes/{personal}/source-subscriptions/{group}"
result = api("POST", "/source-subscriptions", {
    "source_scope_id": group,
    "targets": [{"scope_id": personal}],
})["results"][0]
if result["status"] != "subscribed":
    raise RuntimeError(result["reason"])
subscription = result["subscription"]
api("POST", "/sources/content", {
    "scope_id": group, "source_id": "M2", "content": "Lin moved the deadline to Monday.",
    "metadata": {"publish_to_subscribers": True},
})
deadline = time.monotonic() + 15
while True:
    current = api("GET", pair + "?limit=1")["items"][0]
    if current.get("blocked_reason"):
        raise RuntimeError(current)
    if current["distribution_watermark"] > subscription["start_after"]:
        break
    if time.monotonic() > deadline:
        raise TimeoutError(current)
    time.sleep(0.5)
print(current, api("GET", inbox)["items"])
```

分发水位表示已检查到的 journal 位置，包含跳过的消息。模型加工进度独立推进。消息缺失时可检查 `blocked_position`、`blocked_reason`、`conflict_count` 和 `last_conflict_reason`。用 `?before_revision=<next_before_revision>` 翻阅更早的修订。

如果只想接收与小林有关的消息，在目标中加入 `"rule": "related", "subject_id": "lin"`。发布方需在 `metadata.related_subject_ids` 中列出 `"lin"`，该字段应为非空白字符串组成的数组。这些字段都不授予权限。`related` 缺少主体，或将 `rule`、`expected_revision` 显式设为 `null` 时，整批请求返回 HTTP 422。

只要该修订仍是当前修订，重试相同请求就会返回 `subscribed`，起始位置不变。修改或重新建立订阅时，提交完整的目标配置，明确指定 `rule` 并将当前修订号填入 `expected_revision`。停止订阅也需要当前修订号。若某个目标返回 `failed` 且原因为 `revision_conflict`，或停止订阅返回 HTTP 409，先读取最新修订，再决定是否重试。迟到的首次订阅请求不会重新开启已停止的订阅。

## 控制大群开销并为简短回复提供前文

每个群和每个消费者各自复用一个 Scope。订阅、停止和消息分发都不会创建 Scope。如果 64 人都用 `all` 订阅，发布一条消息最多会增加 64 条引用和 64 条证据绑定。每个开启加工的消费者都可能独立产生模型费用。消息很短时，引用、证据绑定和索引的总开销可能超过逐份复制。每次变更订阅还会保留一个修订。

后台每批对每个订阅修订最多检查 128 个 journal 位置。使用 `related` 时，后台仍会为每位订阅者检查区间，但只给匹配的人写入引用。群只负责存储和分发时，可以关闭 `processing_enabled`。

停止订阅会固定该修订的最后一个可交付位置。只要该修订的交付授权仍然有效，后台就会继续检查该修订，直到水位追上截止位置。已完成的修订保留在订阅历史中，退出轮询索引的活跃范围。每个接收方独立提交。某次事务回滚时，该接收方保留上一次已提交的水位，其他接收方可以继续。

对于“可以”这样的回复，用 `metadata.context_ref` 指定同一原文 Scope 中的前文，例如 `{"source_type":"content","source_id":"M1"}`。如果接收方需要 M1，请在回复之前单独交付 M1。生成时每条输入最多补读一条显式引用的前文，且前文必须在本次窗口上界内已进入接收方的 journal，仍可读且符合加工资格。补读使用窗口剩余名额，共用文本和模型预算。后台不会继续追溯，M1 迟到也不会触发已完成窗口的重放。

原子记忆、主题记忆和画像各自沿接收方的 journal 加工，优先保留本轮消息和显式引用。原子记忆在预算允许时标明哪些编号是本轮共享消息、哪些是补读的证据，不要求提供角色信息。多人回复同一条消息时，模型应分别记录每个人的动作。

为理解“完成了”等短回复，每种制品可以从本次窗口首条输入之前的 10 个接收位置中回看已消费的材料。按来源和关注对象选取最多 4 条更早的同源消息，按原始位置排列，跳过已列为证据、不可用或正文超过 2,048 个字符的消息。这些只读前文不占新消息名额、不能单独引用，也不推进游标。相隔较远时请用 `context_ref` 明确关联。

交付时的 `subject_id` 表示关注对象。可选的 `sender_id`、`mention_ids` 和 `reply_to_sender_id` 帮助区分发言人、被提及者和回复对象。只读前文和角色提示共用该制品的输入预算，最多增加约 2,048 个预估输入 Token，空间不足时缩减或省略。

小林在库存项目群和订单项目群各有一项加索引的任务。只有库存项目群反馈“索引加完了”。

- 原子记忆按单一来源记录事实，只允许自动更新同一来源的旧记忆。订单项目的任务仍然待办。接收方的私有材料视作一个来源。
- 主题记忆可以综合多个来源。更新时至少一条引用的证据须与已有主题有共同来源。仅凭库存项目的反馈，不能改写只由订单项目支持的主题。同一来源内仍需模型判断是否为同一事项。晚到的旧消息可以把索引键名作为历史背景补入详情，当前标题和摘要仍保留任务已完成的状态。
- 画像可以综合多处明确属于本人的当前事实和长期特征。例如，“你的转接头在前台”可以说明物品归属，临时位置应省略。单次分工不足以推断职业、技能或偏好。

例如，群里先提出周五交付，再提议周三开发、周四测试，最后有人说“就这么办，@小林”。如果只有最后一句命中 `related`，小林就只收到这一句。三条都适合交给小林时，接入方可以把这次讨论写成一条 Source，并标记小林。若逐条写入，可先交付包含方案的前文，再用 `context_ref` 指向它。Worker 不会自行到群里浏览其他消息。

### 按来源分别加工

收到过共享引用的 Scope 默认让原子记忆、主题记忆、画像和经验分别跟踪各个来源。每个原文 Scope 算一个来源，直接写入接收 Scope 的材料归为一组。每批只消费一个来源的新材料。纯私有 Scope 保留连续窗口。各制品的进度和订阅分发水位互不影响。来源越分散，可能需要越多批次和模型调用。

假设个人 Scope 依次收到库存群、订单群、库存群、订单群的四条消息。原子记忆第一批可处理第 1、3 条，连续完成位置为 1。第二批处理第 2、4 条，连续位置直接到 4。如果库存群生成结果无效，订单群可以在库存群等待重试时先处理。此时 `status` 可以为 `processed`，而 `current_cursor` 仍为 0。用 `processed_source_count` 查看本次主要输入数，用 `remaining_work` 判断是否还有积压。

对原子记忆、画像和 Experience，一次定时扫描就能让这一页里的两个群接续执行。每次调用处理一批，在提交游标的事务中为下一批已登记的工作保留请求。重启后仍能继续。Worker 容量、模型耗时和待审状态仍会影响进度。新一页可能要等下次扫描。

同一来源后到的消息排在失败批次之后。自动重试次数不限，间隔从约 30 秒开始逐次翻倍，最长 30 分钟。所有批次都在等待且无法扫描新页时，可以手动触发原子记忆或画像的 flush、Experience 的孵化，立即重试最早到期的一批。建议修复模型后再操作，循环调用可能重复产生模型费用。

**排查。** 在运行调度器的进程中，如果只剩退避中的工作，`GET /v1/scopes/{scope_id}/processing-status` 和启用 `include_processing` 的 `POST /v1/stats` 会显示 `retry_wait`。按最早到期的一批展示 `retry_failures`、`next_check_seconds` 和 `last_error_code`。调用级失败优先。其他来源成功不会清除这个错误。响应不包含来源标识或模型正文。仅提供 API、未运行 Supervisor 的进程只返回持久化进度，不提供执行器状态。

- 主题记忆可在一次任务内处理多批，所有位置都完成才算追平。预算耗尽时按主题记忆的恢复流程处理。
- 画像始终只有一份，生成结果未变化时也可能已经处理了输入。等待人工审核时，后续批次暂停。批准或主动驳回只消费本批。对于混合了多条事实的自由文本画像，模型改写后的事实可能无法逐条对应到原文。旧消息晚到时仍可能覆盖较新事实，建议对乱序输入使用 `review_required`。
- 内置经验只从接收 Scope 自己的 `task-outcome` 提炼候选。普通群聊可推进游标，不调用经验模型。任务结果仍不可共享。

同一个游标最多同时登记 64 个未完成来源、256 个明确位置，还受编码大小限制。达到上限时新消息留在接收日志里等待。首次加工共享引用前，请升级所有读写进程和备份工具。要改用混合窗口，请设置 `RuntimeConfig(source_independent_cursors=False)`。新版会先完成已登记的工作，再合并处理新消息。旧版无法读取尚有缺口的游标。

## 停止分发或清除消息

例如，小林退群时，应用可以调用 `stop`。只要交付授权有效，后台仍会处理到 `stop_after`。小林的个人 Scope 保留已收到的 M1 和 M2，可以继续读取和加工。重新订阅从那时的 journal 末尾开始。

```python
print(api("POST", pair + "/stop", {"expected_revision": subscription["revision"]}))
```

只有确定要永久清除示例中的 M1 时，才执行下面这一步。它会影响原文及其**全部**引用。此后有权限的详情请求返回 410，重复清除仍然成功。M2 和已经提交的制品保留，若需删除这些制品，请另行处理。

```python
print(api("POST", original + "/purge"))
```

## 管理权限与升级

启用[访问控制](scopes-and-access.md)后，主动共享、创建或修改订阅要求原文 Scope 的 `scope.admin` 和 `scope.read`，以及接收 Scope 的 `scope.contribute`。请使用与业务数据同库的内置关系型授权存储，直接为主体绑定角色。后台身份也要有原文 Scope 的读取权限和接收 Scope 的贡献权限。后台权限缺失时分发会阻塞，补齐后继续。任一方的 Scope 管理员都能停止订阅，只有原文 Scope 的管理员可执行清除。

**共享授权只管交付。** 一次性共享在交付时检查权限。持续订阅只在订阅修订上保存交付授权，后台每批分发时复核。确认原绑定缺失、被撤销或过期后，该修订停止交付，连截止位置之前未交付的消息也不再分发。恢复授权后需显式重新订阅。撤销共用绑定会影响所有依赖它的订阅修订。

如果由应用代群成员发布，撤销小林在群里的查看权限不会阻止应用继续交付。要立即阻止向小林交付积压消息，可撤销发布者在小林 Scope 上的贡献权限绑定。撤销发布者在群里的共用绑定会影响依赖它的所有订阅者。已交付的引用仍按接收 Scope 的读取权限管理。

**交付后沿用接收 Scope 的权限。** 查看订阅和读取引用只需要接收 Scope 的 `scope.read`，失去该权限后读取返回 403。引用不保存交付授权。撤销交付授权不影响已交付引用的读取、加工、提交和审核，原文清除仍会使引用失效。关闭访问控制的部署无法按成员撤权。

升级 Server 前，请先升级会拒绝未知响应字段的客户端，包括旧版严格校验的 Python SDK。Scope 和 Source 读取响应都增加了字段。已有部署请按[数据库迁移指南](../operate/database-migrations.md)操作。
