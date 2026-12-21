---
title: 编写插件
description: 用一个目录和 plugin.py 扩展 PowerContext：生成、展示和检索自己的 Artifact，定义 Source 类型，提供接口和 Dashboard 页面。
---

# 编写插件

插件是放在 Server 插件目录下的一个文件夹，入口是其中的 `plugin.py`。它可以：

| 能力 | 说明 |
| --- | --- |
| 生成自己的 Artifact | 声明一个 Artifact family，读取 Source，写出这个 family 的 Artifact；结果通过现有的 Artifact 接口读取、打标签 |
| 展示和检索 | 给出每个版本的默认展示；按需实现检索，让通用检索接口和 Prepared Context 能用上插件的数据 |
| 支持用户修改 | 实现新建、修改、合并、遗忘、恢复方法，让通用 Artifact 接口作用于插件的 family |
| 定义 Source 类型 | 声明插件自己的 Source 类型和 Projection，记录用户要求做的事，例如一次上传 |
| 采集 Source | 用 `SourcePlugin` 从外部系统持续采集，由 Server 或设备上的 runner 按分配的目标执行，见 [Source 插件](../workflows/source-plugins.md) |
| 提供接口 | 声明 HTTP 路由，挂在 `/v1/plugins/<插件名>/api/` 下，由 core 认证并转发给插件 |
| 提供 Dashboard 页面 | 随插件提供静态页面，在 Dashboard 中以沙箱 iframe 展示 |
| 使用专属存储和模型 | 在 core 分配的独立存储中保存自己的数据，调用 Server 配置的 embedding 和生成模型 |

> [!WARNING]
> 插件代码在 Server 的 Python 环境中运行，拥有与部署者相同的系统权限。请仅加载你信任的插件。

## 启用插件目录

设置插件目录并启动 Server：

```bash
export POWERCONTEXT_SERVER_PLUGINS_DIR=/srv/powercontext/plugins
powercontext server run
```

- 目录下每个子目录是一个插件，子目录名就是插件名（小写字母开头，只含小写字母、数字和 `-`）。
- 插件依赖的第三方库需要装进 Server 的 Python 环境，例如 `uv pip install pypdf`。插件目录中的 `requirements.txt` 只是给
  部署者看的说明，Server 不会自动安装。
- 新增、修改或删除插件目录不需要重启 Server，见"更新插件"。
- 前端源码、测试这类只在开发时用到的文件可以和插件放在同一个目录中，见"排除开发文件"。

用管理员凭据查看加载结果：

```bash
curl -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:8000/v1/plugins
```

每个插件的 `status` 为 `loaded` 或 `failed`；失败时 `error` 给出原因，例如声明字段不合法、导入失败。

## 第一个插件：把文本整理成笔记

在插件目录下新建 `notes/plugin.py`：

```python
from powercontext.plugins import (
    ArtifactPlugin, ArtifactWriter, GenerateRequest, Inputs, Rendering, RenderRequest, SearchHit, SearchRequest,
    SearchResult,
)


class Notes:
    def __init__(self, ctx):
        self.ctx = ctx

    async def generate(self, request: GenerateRequest, writer: ArtifactWriter) -> None:
        async with writer.transaction() as tx:
            for source in request.sources:
                text = source.projection["content"]
                await tx.put(writer.stable_id(source.ref.source_id), content={"text": text}, source_refs=[source.ref])

    async def render_artifact(self, request: RenderRequest) -> Rendering:
        return Rendering(text=request.artifact.content["text"])

    async def search_artifacts(self, request: SearchRequest) -> SearchResult:
        query = request.search["query"]
        page = await self.ctx.reads(request.scope_id).list(limit=200)
        hits = [
            SearchHit(ref=item.ref, text=item.content["text"])
            for item in page.items
            if query in item.content["text"]
        ]
        return SearchResult(hits=hits[: request.search.get("limit", 10)])


async def setup(ctx):
    return Notes(ctx)


plugin = ArtifactPlugin(
    family="notes",
    inputs=Inputs(source_types=("content",), projection="powercontext.text-evidence@1"),
    on_sources=True,
    setup=setup,
)
```

重启 Server 后写入一条文本 Source，几秒后就能读到插件生成的 Artifact：

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  http://127.0.0.1:8000/v1/scopes/$SCOPE_ID/sources -d '{"content": "发布先进入华东区域"}'

curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/v1/scopes/$SCOPE_ID/artifacts/notes
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/v1/scopes/$SCOPE_ID/artifacts/notes/$ARTIFACT_ID/rendering
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  http://127.0.0.1:8000/v1/scopes/$SCOPE_ID/artifacts/notes/search -d '{"query": "华东"}'
```

这个插件包含了插件的基本部分：

- **声明** `plugin = ArtifactPlugin(...)`：告诉 core 插件拥有哪个 family、消费哪些 Source、什么时候运行。
- **工厂** `setup(ctx)`：返回插件对象。从环境变量读取插件自己的配置、打开需要的资源，都放在这里。
- **生成** `generate(request, writer)`：收到一批新 Source，写出 Artifact。
- **展示** `render_artifact(request)`：给出一个版本的默认展示，必须实现。
- **检索** `search_artifacts(request)`：用插件自己的方式检索，可选。这个例子只做了子串匹配；正式的插件会用自己的全文或
  向量索引。

## 声明

| 字段 | 说明 |
| --- | --- |
| `family` | 插件拥有的 Artifact family，不能与内置 family 或其他插件重复 |
| `inputs` | `Inputs(source_types=..., projection=..., projections={...}, max_sources=50)`：消费哪些 Source 类型、每种类型以哪个 Projection 交付、一次最多交付多少条。`projection` 适用于所有类型，`projections` 按类型单独指定 |
| `on_sources` | 有新 Source 时运行 |
| `schedule` | `Interval(seconds=...)` 或 `Cron(expression=..., timezone=...)`，定时运行；`timezone` 不填时使用 Server 所在机器的时区。`schedule` 和 `on_sources` 都不填时插件没有后台生成，不需要实现 `generate`，Artifact 只由用户修改和插件接口写入 |
| `scopes` | 只服务这些 Scope；配置了 `schedule` 但不消费 Source 的插件必须填写 |
| `timeout_seconds`、`transaction_timeout_seconds` | 一次生成和其中写事务的时限 |
| `change_timeout_seconds` | 一次用户修改、展示或检索的时限 |
| `host_processes` | 每个 Server 进程中本插件宿主进程数的上限，默认 1；部署者可以覆盖 |
| `upgrade`、`upgrade_timeout_seconds` | 每次加载本版本时在 `setup` 之前调用的数据升级函数及其时限（默认 600 秒），见"更新插件" |
| `setup_timeout_seconds` | `setup` 的时限，默认 60 秒，从 `upgrade` 结束时算起，没有 `upgrade` 时从 core 启动完成时算起 |
| `definitions` | 插件自己的 Source 定义，见"定义 Source 类型" |
| `api` | 插件的接口，见"提供接口" |
| `pages` | Dashboard 页面，见"Dashboard 页面" |
| `setup` | 工厂函数，必须是 async 函数 |

Server 在独立子进程中导入 `plugin.py` 并校验声明；导入失败或声明不合法时，插件标记为 `failed`，不影响 Server 和其他插件。

宿主进程调用 `setup` 后会检查必需方法：缺少 `render_artifact`，或声明了 `schedule` / `on_sources` 却缺少 `generate` 时，插件同样标记为 `failed`。

插件对象上的方法：

| 方法 | 必须实现 | 何时调用 |
| --- | --- | --- |
| `render_artifact` | 是 | 展示接口 |
| `generate` | 声明了 `schedule` 或 `on_sources` 时 | 定时，或有新 Source |
| `search_artifacts` | 否 | 通用检索接口；Prepared Context 中列出该 family |
| `create_artifact`、`update_artifact`、`merge_artifacts`、`forget_artifact`、`restore_artifact` | 否 | 对应的通用修改接口 |
| 路由的处理函数 | 声明了路由时 | 插件自己的接口 |

列出、读取版本和历史、治理状态和标签不调用插件方法，由 core 直接提供。

## 生成 Artifact

`generate` 在 Server 启动的独立 Worker 进程中运行，每个 Scope 一次调用：

- `request.scope_id` 是本次调用的 Scope；`request.sources` 是这次交付的 Source，每条带 `ref`（来源引用）和 `projection`
  （按声明的 Projection 转换后的内容）。
- 写入放在 `async with writer.transaction() as tx:` 里。块内的写操作在一个事务中提交，并与"这批 Source 已处理"的记录一起
  提交；生成失败或超时，这批 Source 会再次交付。
- 调用模型、解析文件等慢操作放在事务之外，事务里只做写入。
- `tx.put(artifact_id, content=..., source_refs=[...])` 写一个新版本，`source_refs` 记录出处。内容与当前版本相同时不产生新版本，
  所以重复交付不会写出重复的版本。`writer.stable_id(...)` 按输入生成稳定的 ID，便于同一条 Source 总是写到同一个 Artifact。
- 事务外用 `writer.get` 等方法读过的 Artifact，写入时 core 会核对它之后有没有变化：内容被修改过，或者被遗忘、恢复、合并过，
  这次写入都会冲突，整批 Source 稍后再次交付，插件基于新状态重新决定。插件不需要自己比较。
- **生命周期与读写辅助**：支持 `tx.set_lifecycle`、`tx.merge`、`tx.revert`、`tx.set_tags`，以及 `writer.get`、`writer.list`、`writer.by_source`。`tx.revert` 和 `tx.set_lifecycle` 返回 `ArtifactChange`，其中 `result.artifact` 为目标快照，`result.restored` 与 `result.retired` 列出同次变更影响的其他 Artifact。
- core 在每个版本上记录写入它的插件名和插件代码的内容摘要，多个 Server 加载了不同版本的插件时可以据此追溯。

生成的 Artifact 与内置 Artifact 一样，可以通过 `/v1/scopes/{scope_id}/artifacts/{family}` 系列接口读取、打标签。

## 展示和检索

core 不理解插件 Artifact 的内容结构，也不为插件建立索引；展示和检索由插件自己完成。

**展示**：`render_artifact(request)` 收到一个确切版本（`request.artifact`），返回 `Rendering(format="markdown", text=...)`，
`format` 也可以是 `"text"`。调用方通过下面的接口获取，不带 `revision` 时取当前版本：

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/v1/scopes/$SCOPE_ID/artifacts/notes/$ARTIFACT_ID/rendering?revision=2"
```

同一个版本的展示应该稳定，调用方可以按 family、ID、版本和插件版本缓存。

**检索**：`search_artifacts(request)` 收到通用检索接口的完整请求（`request.search`，包含 `query`、`limit`、`mode`、
`filters`、`fusion` 等调用方发送的全部字段；`include_scores` 由 core 处理，不转交），用插件自己的索引检索，返回 `SearchResult(hits=[SearchHit(ref=..., text=...,
score=...)])`：

- 遇到不支持的字段时请抛出 `InvalidContent`，让接口返回 422，避免静默忽略。
- core 只保留调用者有权读取、仍是当前版本且处于 active 状态的命中，保持插件给出的顺序和分数。
- `text` 是放进智能体上下文的片段，可以是内容的一部分，也可以是展示文本。
- 插件没有实现 `search_artifacts` 时，通用检索接口和 Prepared Context 对该 family 返回 422。

**Prepared Context**：`POST /v1/context/prepare` 的 `assembly.sections` 可以列出插件 family。core 用请求的 `query` 和该项的
`limit` 调用 `search_artifacts`，`request.max_bytes` 是本次请求的字节预算；命中按 section 顺序装进上下文，并引用确切版本。
该项可以带 `search`，其中的字段原样交给插件：

```json
{
  "scope_id": "team-a",
  "query": "发布区域",
  "assembly": {"sections": [{"family": "memory", "limit": 4}, {"family": "notes", "limit": 3, "search": {"mode": "hybrid"}}]}
}
```

## 支持用户修改

插件对象上实现下列方法后，通用 Artifact 接口就对插件的 family 生效；没有实现的方法，对应接口返回 422：

| 方法 | 对应接口 |
| --- | --- |
| `create_artifact(request, writer)` | `POST /v1/scopes/{scope_id}/artifacts`，请求体 `{"family": "<family>", "content": {...}}` |
| `update_artifact(request, writer)` | `PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}`，带 `If-Match` |
| `merge_artifacts(request, writer)` | `POST /v1/scopes/{scope_id}/artifacts/{family}/merges` |
| `forget_artifact(request, writer)` | `POST .../{artifact_id}/forget` |
| `restore_artifact(request, writer)` | `POST .../{artifact_id}/restorations` |

```python
from powercontext.plugins import InvalidContent


class Notes:
    async def update_artifact(self, request, writer) -> None:
        if not request.content.get("text"):
            raise InvalidContent("text is required", field="text")
        async with writer.transaction() as tx:
            await tx.put(request.artifact_id, content=request.content, expected_revision=request.expected_revision)

    async def forget_artifact(self, request, writer) -> None:
        async with writer.transaction() as tx:
            await tx.set_lifecycle(request.artifact_id, "deprecated")
```

- core 先检查调用者的权限和版本，再调用方法；提交写入时按调用者给出的版本再校验一次，期间被其他写入改变则返回 409
  （修改内容时为 412），插件不必自己重复检查。方法只负责校验内容并完成约定的那一次写入。
- 接口返回本次写入提交的版本，即使之后已有其他写入。
- 抛出 `InvalidContent` 时接口返回 422，错误信息展示给调用者。
- 用户修改会以修改人的身份记录出处，与内置 Artifact 的修改相同。记录的是请求中的 `content` 原文：方法可以把它当作对一次
  修改的描述，写入另行算出的内容，出处里保留的仍是调用者提交的那一份。

## 定义 Source 类型

Source 记录"发生了什么、用户要求做什么"。插件可以定义自己的 Source 类型，例如"上传了一个文件"或"编辑了一段内容"，
并在生成时消费它们：

```python
from pydantic import BaseModel
from powercontext.sources import Source, SourceMaterialization


class TicketInput(BaseModel):            # 提交时的输入
    key: str
    title: str


class TicketSource(Source):              # 保存在 core 中的 Source
    title: str


class TicketProjection:                  # 交付给 generate 的内容
    name = "tickets.ticket"
    version = "1"
    source_class = TicketSource
    output_class = TicketInput

    def project(self, source, /):
        return TicketInput(key=source.name, title=source.title)


class TicketDefinition:
    name = "ticket"                      # Source 类型名
    version = "1"
    input_class = TicketInput
    source_class = TicketSource
    projections = (TicketProjection(),)

    async def resolve(self, value, /):
        return TicketSource(
            name=value.key, definition_version=self.version,
            materialization=SourceMaterialization.CAPTURED, description="A ticket", title=value.title,
        )

    async def read(self, source, /):
        return TicketProjection().project(source)


plugin = ArtifactPlugin(
    family="tickets",
    inputs=Inputs(source_types=("ticket",), projection="tickets.ticket@1"),
    on_sources=True,
    definitions=(TicketDefinition(),),
    setup=setup,
)
```

- 插件加载时，core 登记这些 Source 类型。之后调用方可以用通用 Source 接口写入：
  `POST /v1/scopes/{scope_id}/sources`，请求体 `{"source_type": "ticket", "content": {"key": "OPS-7", "title": "..."}}`。
  插件校验输入并解析成 Source；输入不合法返回 422。
- 插件自己的接口中用 `ctx.sources.submit(scope_id, "ticket", TicketInput(...))` 提交。
- Source 的 `name` 是它在 Scope 中的身份，同一个 `name` 重复提交得到同一条 Source。
- 修改了 Source 或 Projection 的结构时，提高定义的 `version`，并在 `resolve` 中把 `definition_version` 设为新版本。core 按
  名称和版本登记，新旧版本并存；已经保存的旧 Source 仍按旧版本解读。
- 一个插件消费多种 Source 类型、各自需要不同的 Projection 时，用 `projections` 分别指定：

  ```python
  Inputs(source_types=("upload", "edit"), projections={"upload": "kb.upload@1", "edit": "kb.edit@1"})
  ```

  `generate` 中按 `source.ref.source_type` 区分。

> [!TIP]
> 若插件不生成 Artifact、只提供 Source 类型，或需从外部系统持续采集，请改用 `SourcePlugin`（详见[Source 插件](../workflows/source-plugins.md)）。`SourcePlugin` 同样支持声明 `api`、`pages` 和 `upgrade`。

## 提供接口

插件可以声明自己的 HTTP 路由，处理函数是插件对象上的 async 方法：

```python
from pydantic import BaseModel
from powercontext.plugins import ApiError, ApiRequest, PluginApi, Route


class NewTicket(BaseModel):
    scope_id: str
    key: str
    title: str


class Tickets:
    def __init__(self, ctx):
        self.ctx = ctx

    async def open_ticket(self, request: ApiRequest) -> dict:
        body: NewTicket = request.body
        await self.ctx.require("scope.contribute", body.scope_id)
        ref = await self.ctx.sources.submit(body.scope_id, "ticket", TicketInput(key=body.key, title=body.title))
        return {"source_id": ref.source_id}


plugin = ArtifactPlugin(
    ...,
    api=PluginApi(routes=(
        Route(method="POST", path="/tickets", handler="open_ticket", access="authenticated",
              body="json", request_model=NewTicket),
    )),
)
```

- 路由挂在 `/v1/plugins/<插件名>/api<path>`，例如 `POST /v1/plugins/tickets/api/tickets`。调用方使用与其他接口相同的凭据。
- `access` 决定 core 在调用前做的检查：
  - `authenticated`：只要求已登录；
  - `scope.read` / `scope.contribute`：要求调用者对 `scope_param` 指定的路径参数中的 Scope 具备该权限。
- **细粒度权限校验**：处理函数内用 `ctx.require(action, scope_id)` 检查权限（不足返回 403），`ctx.allowed(...)` 返回布尔值。若接口仅接收请求并交由后台 `generate` 修改已有 Artifact，需先用 `ctx.require("artifact.write", scope_id, artifact_id=...)` 校验调用者对本插件 family 下该 Artifact 的写权限。
- **读写核心数据**：`ctx.reads(scope_id)` 按调用者权限读取；`ctx.writer(scope_id)` 和 `ctx.sources.submit(...)` 仅限已确认 `scope.contribute` 的 Scope。修改已有 Artifact（含标签、handle 和生命周期）另需 `artifact.write`，否则返回 403。
- 按字段查同一 Scope 和本插件 family 中的活跃版本，可用
  `ctx.reads(scope_id).active_content_values(integer_field="count", equals=0, string_field="result_id")`。
  两个字段都须为顶层字段，且分别符合整数和字符串类型。结果按 Artifact ID 排序，每项包含 ID 和字符串值。
  `integer_field` 和 `string_field` 都必须是匹配 `[a-zA-Z_][a-zA-Z0-9_]{0,127}` 的 ASCII 标识符，最多 128 个字符。
  续页时将末项 ID 传为 `after`。每页默认 100 项，最多 500 项。
- **操作出处**：接口中的直接写入不自动记录“谁做了什么”。需要出处时，可像上例一样将操作提交为 Source，再由 `generate` 写入新版本并引用。
- **管理插件专属 Scope**：调用 `ctx.scopes.create(...)` 和 `ctx.scopes.update(scope_id, expected_version=..., ...)` 需具备 `server.admin`（更新不存在的 Scope 返回 404，非本插件创建返回 403）；`ctx.scopes.list()` 返回本插件创建且调用者可读的 Scope。
- 插件创建的 Scope 只通过插件使用：`GET /v1/scopes` 的列表不包含它们，所以 Dashboard 的 Scope 选择器、桌面端和 Agent 的
  `list_scopes` 都看不到，插件卸载后也一样。带上 `external_reference_kind=powercontext.plugin` 时列出的就是这些 Scope。这只
  影响列表：按 ID 读取 Scope、访问其中的数据和权限判定都不变。
- `request.body` 按 `body` 声明是校验后的 `request_model` 实例、`bytes` 或 `None`；`request.path_params`、`request.query`、
  `request.caller` 分别是路径参数、查询参数和调用者。
- 返回值：Pydantic 模型或 dict 返回 JSON；`BinaryResponse(content=..., content_type=..., filename=...)` 返回文件；
  `None` 返回 204。抛出 `ApiError(status, code, message)` 返回对应的 4xx 错误。
- 请求体上限：JSON 默认 1 MiB，二进制默认 32 MiB，可以用 `max_body_bytes` 为单个路由声明，但不会超过部署者设置的
  `POWERCONTEXT_SERVER_PLUGIN_API_MAX_BODY_BYTES`。超出时 core 返回 413，不调用插件。
- 每次调用受 `timeout_seconds`（默认 30 秒）约束，超时返回 504。
- 路由声明 `mcp=True`（需要填写 `description`，请求体只能是 JSON 或没有）时，同时作为 Server MCP 端点上的工具，工具名为
  `<插件名>__<handler>`，参数由路径参数、`query` 和 `body` 组成。调用工具等同于以 MCP 会话的身份调用该路由；`GET` 且
  `access` 为 `scope.read` 或 `authenticated` 的路由标为只读工具。
  - 工具名取自 handler，作为不同 MCP 工具提供的路由要使用不同的 handler。多个路由共用一个 handler 时，只给其中一个声明
    `mcp=True` 作为工具入口；两个都声明时插件检查失败。
  - `query` 和 `body` 是查询参数和请求体的保留参数名。MCP 路由的路径参数使用 `{document_id}`、`{scope_id}` 这类业务名称；
    路径参数名为 `query` 或 `body` 的 MCP 路由（例如 `/documents/{body}`）插件检查失败。
- `GET /v1/plugins/<插件名>/openapi.json` 返回 core 根据路由声明生成的 OpenAPI 文档。接口的兼容性由插件自己负责，需要不兼容
  的变更时可以在路径中带上版本，例如 `/v2/notes`。

### 宿主进程与并发模型

接口、展示、检索和用户修改方法在插件专属的宿主进程组中运行，不与其他插件共用。加载后启动首个常驻进程；所有进程繁忙且有排队请求时按需扩容（上限 `host_processes`），多余进程空闲 5 分钟后回收。

`setup(ctx)` 在每个宿主进程中各执行一次，不要假设所有请求都落在同一个进程中。

- 一个宿主进程同时处理多个请求，都在同一个事件循环上。调用超过时限时，core 只取消这个请求（写事务随之回滚）并返回 504，
  同一进程中的其他请求不受影响。
- 阻塞事件循环会让取消无法生效，宿主进程的心跳也随之中断。心跳中断 5 秒后 core 终止该进程：在此之前已经超过自身时限的
  请求返回 504，终止时仍在进行中的请求（包括造成阻塞的那个）返回 503，进程退避后重启。CPU 密集或同步阻塞的代码放进 `await asyncio.to_thread(...)`；需要几分钟的工作交给
  后台的 `generate`。
- Prepared Context 中的插件 section 在插件不可用（超时、宿主进程不可用或检索失败）时省略，回执中记录该 family 的检索
  失败，其他 section 照常返回。

## 专属存储和模型

```python
from sqlalchemy import text


async def setup(ctx):
    engine = ctx.storage.engine()          # 只指向本插件的存储
    async with engine.begin() as connection:
        await connection.execute(text("CREATE TABLE IF NOT EXISTS notes_index (id TEXT PRIMARY KEY, body TEXT)"))
    return Notes(ctx)
```

- **异步引擎与后端映射**：`ctx.storage.engine()` 返回指向本插件专属存储的 SQLAlchemy 异步引擎（SQLite 为数据目录下的 `plugins/<插件名>.sqlite3`，OceanBase / seekdb 为同实例下的 `powercontext_plugin_<插件名>`，`-` 替换为 `_`）。可通过 `ctx.storage.backend` 判断后端类型（`sqlite`、`oceanbase`、`seekdb`），表结构与迁移由插件自行管理。
- OceanBase 和 seekdb 上的库在插件加载时由 core 创建，已存在则直接使用。Server 的数据库登录没有建库权限时，由部署者
  事先建好并授权。库不存在又无法创建，或者库名超过 64 个字符（插件名超过 44 个字符）时，插件照常加载，调用
  `ctx.storage.engine()` 时报错并说明原因。
- 这块存储不在 core 的事务里。大块内容（文件、向量）建议按内容摘要保存，再在 Artifact 中引用摘要：写入重试或事务回滚只会
  留下没人引用的记录，不会让 Artifact 指向错误的数据。
- 存储属于整个插件，不按 Scope 隔离。按 `scope_id` 划分数据，并在读取时确认数据属于本次请求的 Scope。
- `ctx.models` 是 Server 配置的模型，两种都没配置时为 `None`：
  - `await ctx.models.embed(["..."])` 返回向量，`ctx.models.embedding_dimension` 是维度；
  - `await ctx.models.generate([ChatMessage(role="user", content="...")], max_tokens=500)` 返回生成的文本；
  - 用 `embedding_available`、`generation_available` 判断是否配置；调用未配置的模型时抛出 `ModelUnavailable`。

## Dashboard 页面

声明了接口的插件可以提供页面：

```python
plugin = ArtifactPlugin(..., pages=PluginPages(directory="ui", entry="index.html", title={"zh": "工单", "en": "Tickets"}))
```

`ui/index.html` 中引用 core 提供的客户端脚本，通过它调用本插件的接口：

```html
<script src="/dashboard/plugins/_client.js"></script>
<script>
  const client = powercontextPluginClient();
  const { language, theme, scopeId } = await client.context();
  const response = await client.request("POST", "/tickets", { json: { scope_id: scopeId, key: "OPS-7", title: "磁盘满" } });
  if (response.ok) console.log(response.json);
</script>
```

- 页面出现在 Dashboard 左侧导航中，地址是 `/dashboard/plugins/<插件名>`。
- 页面运行在沙箱 iframe 中，拿不到用户的登录会话；请求由 Dashboard 以当前用户的身份转发，只能调用本插件声明的路由和本插件
  family 的通用 Artifact 接口。
- `client.request(method, path, options)` 的 `options` 可以有 `json`、`body`（例如文件的 `ArrayBuffer`）、`contentType` 和
  `query`；返回 `status`、`ok`、`json`、`blob`、`filename`。
- **调用通用 Artifact 接口**：`client.artifacts(method, path, options)` 直接调用本插件 family 的通用接口（无需声明路由）。`path` 拼接在 `/v1/scopes/{scope_id}/artifacts/{family}` 后（如 `""` 对应列表/新建、`/{artifact_id}` 对应读写、`/{artifact_id}/forget` 对应遗忘）；`options` 支持 `scopeId` 和 `ifMatch`，返回值额外包含 `etag` 和 `location`。页面无法访问其他 family。
- 页面要做成单页应用：页面跳转后 Dashboard 会停止转发，提示用户重新打开。沙箱中不能使用 `alert`、`confirm` 等浏览器对话框。
- 只提供静态文件（HTML、JavaScript、CSS、图片、字体），单个文件不超过 5 MiB；脚本只能来自插件自己的目录和
  `/dashboard/plugins/_client.js`。

## 排除开发文件

插件目录里的文件都属于插件的一个版本：Server 按它们计算内容摘要，并把它们复制进只读快照，只有 `__pycache__` 例外。
前端源码、`node_modules`、测试这类只在开发时用到的文件如果也放在插件目录里，在插件目录下的 `.pluginignore` 中列出它们，
Server 就不会读取：

```text
# 只在开发时使用
frontend/
tests/
```

- 每行一个名字，对应插件目录下的一个直接子项（文件或目录）。末尾的 `/` 可有可无，空行和以 `#` 开头的行被跳过。
- 不支持路径和通配符。`frontend/src`、`*.log` 这样的行、重复的名字，以及忽略 `plugin.py` 或 `.pluginignore` 自身，都会让
  插件检查失败，`last_check_failure` 指出所在的行。
- 列出的名字在目录中不存在不算错误，所以部署时可以不带开发文件。
- 被忽略的子项不计入内容摘要，也不进入快照：修改它们不会产生新版本，插件代码不能从中导入，页面也不能提供其中的文件。
  运行时要用的文件不要列进去，包括页面所在的目录。
- `.pluginignore` 本身属于插件版本，修改它会产生新版本。它可以是符号链接，但和插件目录中的其他链接一样，必须指向插件
  目录之内。
- 没有 `.pluginignore` 的插件，目录中的所有文件都属于版本。

这样一个插件的全部源码可以放在一个目录中：开发时把 `POWERCONTEXT_SERVER_PLUGINS_DIR` 指向存放它的目录，部署时复制整个目录。
`.pluginignore` 只决定 Server 读取什么，不影响复制：从执行过 `npm ci` 的目录直接 `cp -R`，`node_modules` 仍会被复制到部署
机上。部署时从干净的检出复制，或者在复制时排除这些目录：

```bash
rsync -a --exclude node_modules my-plugin/ /srv/powercontext/plugins/my-plugin/
```

不经过快照、直接读取插件目录的地方遵守同样的规则，例如设备上的 `powercontext source-agent` 和归档命令对插件声明的检查。
被忽略的子项在这些地方仍在磁盘上，所以下面两种情况在加载时就按失败处理，结果与 Server 一致：页面的入口文件位于被忽略
的子项之下，或者它本身被忽略；`plugin.py` 在导入时用到了被忽略子项中的模块。不合法的 `.pluginignore` 在运行任何插件
代码之前就被拒绝。检查只针对 `plugin.py` 这次导入带进来的模块，所以放在被忽略目录里的测试可以加载它旁边的插件。

插件运行时的代码不得依赖被忽略的子项，这条规则由插件作者负责遵守。加载时的检查只覆盖最常见的错误，有两种情况查不到：

- 推迟到运行时的导入，例如写在函数体内的 `import`。加载时这行代码没有执行。
- 加载之前已经被同一进程中其他代码导入过的模块。Python 直接复用它，这次导入不会再带进来。

这两种情况下，直接读取目录的地方能加载成功，Server 的快照中没有这些文件，导入会失败。要查出它们，需要在整个进程存活期间
拦截导入，这会影响进程中与插件无关的代码，包括正在导入 `tests/` 的测试运行器，代价高于它能避免的问题，所以框架不做。
绕过这条规则造成的失败由插件自己承担：把一个子项列进 `.pluginignore`，就是声明插件运行时不需要它。

## 更新插件

每个 Server 进程每隔 `POWERCONTEXT_SERVER_PLUGINS_RESCAN_SECONDS`（默认 60 秒，0 关闭）扫描一次插件目录，按文件内容判断
插件是否变化：

- **双次确认与快照切换**：目录内容连续两次扫描一致且有变更时，Server 复制为只读快照并在检查通过后切换（变更最晚在两个扫描间隔后生效；删除目录需连续两次缺失才卸载）。支持将插件目录设为符号链接并切换指向发布；目录内部符号链接按目标内容复制，指向目录外的链接会导致检查失败。`.pluginignore` 中列出的子项不参与比较，也不进入快照，见[排除开发文件](#排除开发文件)。
- **平滑过渡**：插件代码仅从快照导入。新版本宿主进程就绪后承接新请求；旧版本宿主进程处理完在途请求后退出，已开始的后台 `generate` 由旧版本完成。
- **失败保护与退避重试**：检查、`upgrade`、注册失败或启动超时时均保持旧版本运行，并在 `GET /v1/plugins/<插件名>` 的 `last_check_failure` 记录原因（同时保留 `version_digest` 与 `activated_at`）。失败版本 5 分钟后重试并指数退避（最长 1 小时），修改目录立即触发重检；因 family 冲突失败的插件在冲突解除后下次扫描重检。
- 宿主进程的启动分三个阶段，各自计时，超时的阶段写进 `last_check_failure`：core 启动和导入插件（60 秒，`start_timeout`）、
  `upgrade`（`upgrade_timeout_seconds`，`upgrade_timeout`）、`setup`（`setup_timeout_seconds`，`setup_timeout`）。
  依赖很重的插件把耗时的导入放进 `setup`，并按需调大 `setup_timeout_seconds`。
- 多个 Server 实例各自扫描，在所有实例完成切换之前，不同实例可能使用不同版本。同一台机器上共用数据目录的多个 Server
  进程（例如 `api` 和 `background` 进程）各自保存快照，只删除自己的；进程异常退出留下的快照由之后启动的进程清理。

`upgrade(ctx)` 用于插件数据的升级，每次加载一个插件版本都会调用（包括 Server 启动时），插件自己判断是否需要做什么：

```python
from sqlalchemy import text


async def upgrade(ctx):
    async with ctx.storage.engine().begin() as connection:
        await connection.execute(text("CREATE TABLE IF NOT EXISTS note_tags (note_id TEXT, tag TEXT)"))

plugin = ArtifactPlugin(family="notes", setup=setup, upgrade=upgrade)
```

- 每个加载新版本的 Server 实例都会执行，必须可以重复执行，也可以在多个实例上同时执行；需要互斥时在专属存储中自己加锁。
- 只做快速的变更，例如专属存储的 schema 变更。大量数据的格式变化在读取时惰性迁移，或者提供单独的迁移脚本由部署者在
  升级前执行。
- **权限与事务边界**：`ctx.reads(scope_id)` 与 `ctx.writer(scope_id)` 以插件身份运行，单次 `upgrade` 最多开启一个写事务块，`ctx.caller`、`ctx.require`、`ctx.sources`、`ctx.scopes` 不可用。启用权限控制时，插件使用 `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID` 指定的后台身份（需对目标 Scope 具备 `scope.contribute`）；未配置时仍可修改专属存储，但写 Artifact 会失败。
- 升级期间旧版本可能仍在其他实例上运行，先做新旧版本都能使用的变更，等旧版本不再运行后再在后续版本中清理。core 不支持
  降级，旧代码读不了新数据由插件负责。

## 排错

| 现象 | 处理 |
| --- | --- |
| `/v1/plugins` 中插件为 `failed` | 查看 `error`：导入失败时检查依赖是否装进了 Server 环境；缺少必须实现的方法时补上方法 |
| 接口返回 503 | 宿主进程正在启动或重启，或者因事件循环被阻塞而被终止；查看 Server 日志中的插件错误 |
| 接口返回 504 `plugin_timeout` | 调用超过了时限；耗时的工作放进 `asyncio.to_thread` 或交给 `generate`，或者调大时限 |
| 接口返回 500 `plugin_error` | 处理函数抛出了未处理的异常；Server 日志记录了异常类型 |
| 修改插件后没有生效 | 等待两个扫描间隔；查看 `GET /v1/plugins/<插件名>` 的 `last_check_failure` 和 Server 日志中的 `plugin.changed` |
| 生成的 Artifact 没有出现 | 用 `GET /v1/plugins/<插件名>/scopes` 查看各 Scope 是否还有待处理的 Source |

## 当前限制

- 插件依赖由部署者手动安装到 Server 环境。
- 插件代码拥有与 Server 相同的系统权限；宿主进程和 Worker 仅用于故障隔离，无法隔离不可信代码。
