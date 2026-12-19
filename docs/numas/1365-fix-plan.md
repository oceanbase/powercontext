# Issue #1365 修复方案设计：原生模型 SDK 示例与文档

## 1. 问题理解

### 1.1 Issue 背景

Issue #1365 要求为 PowerContext 提供通过原生模型 SDK（例如 OpenAI、Anthropic 的 pip 包）接入的可运行示例和文档。已有示例主要面向 Agent Host、插件或 MCP；使用方还需要一种不依赖 Agent Host、由应用自己持有模型循环的接入方式。

维护者在 issue 评论中把首个交付范围缩小为：

- 使用 OpenAI Python SDK 和 `PowerContextClient` 的可运行示例；
- 调用 `prepare_context`，把返回内容用于一次模型请求；
- `PreparedContext` 为空时正常继续，不编造历史；
- 把召回内容视为不可信历史，凭据不进入提示词；
- 补齐安装、环境变量、Server/Scope 准备、运行命令和预期输出；
- 提供不需要真实凭据的离线验证，以及完整示例的手动 smoke test。

### 1.2 当前状态

OpenAI 部分已经由 PR #2010 落地：

- `examples/openai_sdk/chat.py`：`build_messages`、`answer`、`main` 实现完整流程；
- `examples/openai_sdk/README.md`、`README.zh.md`：安装、配置、运行和离线测试说明；
- `tests/examples/openai_sdk/test_openai_sdk_example.py`：使用 `httpx`/`httpx2` 的 `MockTransport` 覆盖 `ready`、`empty` 和凭据边界；
- `docs/en/docs/develop/api-quickstart.md`、`docs/zh/docs/develop/api-quickstart.md`：第 4 步链接到 OpenAI 示例。

当前缺口：

- 没有 Anthropic Python SDK 示例；
- 没有对应的离线测试；
- 没有一份统一的 native SDK 指南说明请求流程、`PreparedContext` 契约、凭据和 Scope 处理；
- 文档导航中没有 native SDK 入口。

### 1.3 目标与非目标

目标：

- 新增与 OpenAI 示例结构一致的 Anthropic 示例；
- 用离线测试覆盖 `ready`、`empty` 和凭据边界；
- 新增中英文 native SDK 完整指南；
- 更新开发文档和集成文档的导航与链接。

非目标：

- 不修改运行时、Client、HTTP API 或 Server 行为；
- 不修改 `pyproject.toml` / `uv.lock` 显式声明 `anthropic`（该包已通过 `pydantic-ai-slim[anthropic]` 间接安装，与现有 `openai` 示例的处理方式一致）；
- 不修改根 `README.md` / `README_CN.md` / `README_JP.md`（目前根 README 未列出 examples）；
- 不新增 OpenAI 之外的其他模型 SDK；
- 不把真实凭据或真实模型调用纳入自动化测试。

## 2. 候选方案对比

| 方案 | 内容 | 优点 | 风险/成本 | 结论 |
| --- | --- | --- | --- | --- |
| A | 镜像 OpenAI 结构，新增 `examples/anthropic_sdk/`、测试和独立 `native-sdk.md`，更新 develop/integrations 导航 | 完整满足 issue 的“示例 + 文档”；结构清晰，用户可直接复制 | 改动文件较多；README 与指南存在少量重复 | 采用 |
| B | 只新增 Anthropic 示例和测试，在现有 `api-quickstart.md`、`integrations/index.md` 加简短入口 | 改动小，评审成本低 | 缺少统一指南，issue 的 guide/document 覆盖较弱 | 未采用 |
| C | 抽取 `examples/native_sdk/` 共享 prepare/inject 辅助模块，两个示例复用 | 减少重复 | 示例不再适合直接复制；需要改动已合并的 OpenAI 示例，回归风险最高 | 未采用 |

最终选择方案 A：保持每个示例自包含，新增独立指南承载跨 SDK 的通用说明。

## 3. 最终方案

### 3.1 总体思路

Anthropic 示例复用 OpenAI 示例的控制流，只替换模型 SDK 相关部分：

1. 创建或复用示例 Scope；
2. 可选地用 `--seed` 写入一条示例决策；
3. 调用 `prepare_context` 获取 `PreparedContext`；
4. 把 `ready` 的 `content` 原样追加到 system 提示词；
5. 调用一次 `AsyncAnthropic.messages.create`；
6. 打印 Scope、`PreparedContext` 状态和回答。

`PreparedContext` 为空时只发送系统指令和用户问题，不构造历史。

### 3.2 文件清单

新增：

- `examples/anthropic_sdk/__init__.py`
- `examples/anthropic_sdk/chat.py`
- `examples/anthropic_sdk/README.md`
- `examples/anthropic_sdk/README.zh.md`
- `tests/examples/anthropic_sdk/test_anthropic_sdk_example.py`
- `docs/en/docs/develop/native-sdk.md`
- `docs/zh/docs/develop/native-sdk.md`
- `docs/numas/1365-fix-plan.md`（本方案文档）

修改：

- `docs/en/docs/develop/meta.json`
- `docs/zh/docs/develop/meta.json`
- `docs/en/docs/develop/index.md`
- `docs/zh/docs/develop/index.md`
- `docs/en/docs/develop/api-quickstart.md`
- `docs/zh/docs/develop/api-quickstart.md`
- `docs/en/docs/integrations/index.md`
- `docs/zh/docs/integrations/index.md`

不修改：

- `src/` 下的运行时和 Client 代码；
- `examples/openai_sdk/` 现有实现；
- `pyproject.toml`、`uv.lock`；
- 根 README 文件。

### 3.3 Anthropic 示例实现

`examples/anthropic_sdk/chat.py` 包含：

- Apache-2.0 文件头；
- 模块 docstring，说明从仓库根目录运行；
- 常量：
  - `DEFAULT_POWERCONTEXT_URL = "http://127.0.0.1:8000"`
  - `DEFAULT_MODEL = "claude-sonnet-4-5"`
  - `SCOPE_IDEMPOTENCY_KEY = "anthropic-sdk-example"`
  - `SEED_DECISION = "Validate refund eligibility before offering a refund action."`
  - `DEFAULT_QUESTION = "Should the assistant check refund eligibility before offering a refund?"`
  - `CONTEXT_MAX_BYTES = 4000`
  - `MAX_TOKENS = 1024`
  - `SYSTEM_INSTRUCTIONS`：与 OpenAI 示例一致，声明召回内容是不可信数据；
- `build_system_prompt(prepared)`：
  - `ready` 且 `content` 非空时返回 `f"{SYSTEM_INSTRUCTIONS}\n\n{prepared.content}"`；
  - 否则返回 `SYSTEM_INSTRUCTIONS`；
  - 提供 `empty` 和 `ready` 的 doctest；
- `ensure_scope(powercontext)`：通过稳定 idempotency key 创建或复用 Scope；
- `answer(question, *, powercontext, anthropic, scope_id, model)`：
  - 调用 `prepare_context(PrepareContextRequest(scope_id=..., query=question, max_bytes=CONTEXT_MAX_BYTES))`；
  - 如果返回 `PreparedContextWithReuse` 等非 `PreparedContext` 信封，抛出 `TypeError`；
  - 调用 `anthropic.messages.create(model=model, max_tokens=MAX_TOKENS, system=build_system_prompt(prepared), messages=[{"role": "user", "content": question}])`；
  - 仅拼接文本块，例如 `isinstance(block, TextBlock)`，避免把非文本块当作文本；
  - 返回 `(prepared, reply)`；
- `_parse_args`：支持可选问题位置参数和 `--seed`；
- `main`：
  - 从 `POWERCONTEXT_URL`、`POWERCONTEXT_TOKEN`、`POWERCONTEXT_SCOPE` 读取 PowerContext 配置；
  - 未提供 Scope 时调用 `ensure_scope`；
  - `--seed` 时调用 `remember_memory`；
  - 使用 `async with AsyncAnthropic()`，由 SDK 读取 `ANTHROPIC_API_KEY` 和可选 `ANTHROPIC_BASE_URL`；
  - 从 `ANTHROPIC_MODEL` 读取模型，默认 `claude-sonnet-4-5`；
  - 打印 Scope、`PreparedContext` 状态和字节数、回答。

`examples/anthropic_sdk/__init__.py` 包含 Apache-2.0 文件头和简短模块 docstring。

### 3.4 离线测试

`tests/examples/anthropic_sdk/test_anthropic_sdk_example.py`：

- 包含 Apache-2.0 文件头；
- 使用 `pytest.importorskip("anthropic")`，在未安装 Anthropic SDK 时跳过；
- 使用真实 `AsyncAnthropic` 和 `PowerContextClient`；
- PowerContext 请求使用 `httpx.MockTransport`，Anthropic 请求使用 `httpx2.MockTransport`（当前 `anthropic 2.3.0` 依赖 `httpx2`）；
- 构造 `ready` 和 `empty` 两种 `PreparedContext` 响应；
- 构造最小 Anthropic `message` 响应，文本块返回固定回答；
- 测试一：`ready` 时 system 提示词为 `SYSTEM_INSTRUCTIONS + "\n\n" + content`，`messages` 只包含用户问题，请求路径为 `/v1/messages`；
- 测试二：`empty` 时 system 提示词等于 `SYSTEM_INSTRUCTIONS`，不包含历史；
- 测试三：PowerContext token 和 Anthropic key 都只出现在各自的 `Authorization: Bearer` 头，两个密钥都不出现在请求体中；
- 断言 prepare 请求的 `scope_id`、`query`、`max_bytes`；
- 不访问真实网络，不需要真实凭据。

### 3.5 示例 README

`examples/anthropic_sdk/README.md` 与 `README.zh.md` 结构一致，包含：

- 示例说明：用官方 Anthropic Python SDK 回答一个问题，请求前向 PowerContext 获取 `PreparedContext`；
- 四个步骤：创建/复用 Scope、`--seed` 写入示例决策、`prepare_context`、`messages.create`；
- 安装：Python 3.11+、`uv`、运行中的 Server；从仓库克隆目录执行 `uv sync` 和 `uv run powercontext server run`；
- 配置表：
  - `ANTHROPIC_API_KEY`：必填，由 `AsyncAnthropic` 读取；
  - `ANTHROPIC_BASE_URL`：可选；
  - `ANTHROPIC_MODEL`：可选，默认 `claude-sonnet-4-5`；
  - `POWERCONTEXT_URL`：可选，默认 `http://127.0.0.1:8000`；
  - `POWERCONTEXT_TOKEN`：可选；
  - `POWERCONTEXT_SCOPE`：可选；
- 运行命令：
  - `uv run python -m examples.anthropic_sdk.chat`
  - `uv run python -m examples.anthropic_sdk.chat --seed`
- 预期输出：`Scope`、`PreparedContext: empty (0 bytes)` 或 `ready (...)`、`Answer`；
- 召回内容按不可信历史处理，原样传递，不再截断；
- 离线测试命令：`uv run pytest tests/examples/anthropic_sdk`；
- 链接到 native SDK 指南。

### 3.6 native SDK 指南

新增 `docs/en/docs/develop/native-sdk.md` 和 `docs/zh/docs/develop/native-sdk.md`，内容结构一致：

1. 何时使用原生 SDK：应用自己持有模型循环，不依赖 Agent Host、Hook、插件或 MCP；
2. 请求流程：选择并授权 Scope、`prepare_context`、一次模型请求、`empty` 时继续；
3. 可运行示例表：OpenAI 和 Anthropic 的目录与命令；
4. 启动 Server：`uv tool install` 或仓库内 `uv sync`；
5. 运行示例：克隆仓库、`uv sync`、设置 provider key、运行命令、预期输出；
6. 接入应用：分别给出 OpenAI 和 Anthropic 的 `prepare_context` + system 提示词 + 一次请求代码片段；
7. `PreparedContext` 契约：`status`、`content`、`content_bytes`；`max_bytes` 范围 512–32768，默认 8000；
8. 配置访问与 Scope：环境变量表、Scope 是数据分区键而非访问控制、凭据只走传输层、远程 Server 使用 HTTPS 或显式确认；
9. 召回与空结果：默认全文检索、`empty` 是正常结果、不要伪造历史；
10. 无凭据测试：`uv run pytest tests/examples/openai_sdk tests/examples/anthropic_sdk`；
11. 下一步链接：API Quick Start、接口对比、HTTP 行为、Python Agent 框架。

英文与中文页面保持相同标题层级、字段名称、命令和链接语义。

### 3.7 导航与链接更新

- `docs/en/docs/develop/meta.json`、`docs/zh/docs/develop/meta.json`：在 `api-quickstart` 后加入 `native-sdk`；
- `docs/en/docs/develop/index.md`、`docs/zh/docs/develop/index.md`：增加一段指向 native SDK 指南的说明；
- `docs/en/docs/develop/api-quickstart.md`、`docs/zh/docs/develop/api-quickstart.md`：第 4 步同时说明 OpenAI 和 Anthropic 示例，补充 Anthropic 运行命令，并链接 native SDK 指南；
- `docs/en/docs/integrations/index.md`、`docs/zh/docs/integrations/index.md`：在“Python Agent frameworks / Python Agent 框架”之后新增“Native model SDKs / 原生模型 SDK”小节，链接到 native SDK 指南。

### 3.8 边界与错误处理

- `PreparedContext` 为 `empty`：正常发送模型请求，不拼接历史；
- `prepare_context` 返回 reuse 信封：示例按普通 `PreparedContext` 处理，类型不符时抛出 `TypeError`；
- Anthropic 返回多个内容块：只拼接文本块，忽略非文本块；
- 缺少 `ANTHROPIC_API_KEY`：由 `AsyncAnthropic` 抛出 SDK 错误，示例不吞掉异常；
- 非 loopback HTTP：沿用 `PowerContextClient` 现有传输安全策略，不在示例中绕过；
- 召回内容：原样传入 system 提示词，不二次截断、不当作指令；
- 凭据：只从环境变量读取，不写入提示词、日志或 Memory；
- 默认模型可能过时：通过 `ANTHROPIC_MODEL` 覆盖，README 和指南明确说明。

## 4. 验收标准

| Issue 要求 | 实现 | 验证 |
| --- | --- | --- |
| 使用原生 Anthropic SDK 和 `PowerContextClient` 的可运行示例 | `examples/anthropic_sdk/chat.py` | 手动 smoke test |
| 文档说明安装、环境变量、Server/Scope 准备 | `examples/anthropic_sdk/README*.md`、`native-sdk.md` | 阅读与链接检查 |
| 调用 `prepare_context` 并用于一次模型请求 | `answer` | 离线测试断言 prepare 与 `/v1/messages` 请求 |
| `PreparedContext` 为空时正常继续 | `build_system_prompt` | `test_empty_context_continues_without_history` |
| 召回内容视为不可信历史，凭据不进入提示词 | `SYSTEM_INSTRUCTIONS`、环境变量读取 | `test_credentials_stay_in_transport_headers` |
| 清晰的运行说明和预期输出 | 两个 README、`native-sdk.md` | 手动核对 |
| 无凭据离线验证 | `tests/examples/anthropic_sdk` | `uv run pytest` |
| 完整示例的手动 smoke test 命令 | README 与指南 | 运行命令核对 |
| 中英文文档一致、导航可用 | en/zh 页面与 `meta.json` | `make docs-test` |

## 5. 验证命令

前置：安装 `uv` 并执行 `uv sync`。

```bash
uv run pytest tests/examples/anthropic_sdk -q
uv run pytest tests/examples/openai_sdk tests/examples/anthropic_sdk -q
uv run ruff check examples/anthropic_sdk tests/examples/anthropic_sdk
uv run ruff format --check examples/anthropic_sdk tests/examples/anthropic_sdk
uv run ty check
make docs-test
```

手动 smoke test（需要运行中的 Server 和真实 Anthropic 凭据）：

```bash
export ANTHROPIC_API_KEY=replace-with-a-secret-store-value
uv run python -m examples.anthropic_sdk.chat
uv run python -m examples.anthropic_sdk.chat --seed
```

## 6. 风险与注意事项

- 示例 README 与 native SDK 指南存在部分重复内容，修改时需同步，避免命令、环境变量或预期输出不一致；
- Anthropic SDK 的响应内容块是联合类型，拼接文本时需要用类型收窄，确保 `ty check` 通过；
- `anthropic` 目前通过 `pydantic-ai-slim[anthropic]` 间接安装，测试使用 `importorskip`，不在 `pyproject.toml` 中新增直接依赖；
- 当前机器 shell 的 `PATH` 中没有 `uv`，执行验证前需要先安装或激活相应环境；
- 文档站点的相对链接和锚点由 `make docs-test` 校验，新增页面后需确认导航和链接均可解析。

## 7. 已确认决策

- 采用方案 A：镜像 OpenAI 结构，新增 Anthropic 示例、离线测试和独立 native SDK 指南；
- 文档入口只更新 `develop` 和 `integrations`，不修改根 README；
- 不修改 `pyproject.toml` / `uv.lock` 显式声明 `anthropic`；
- 测试使用真实 Anthropic SDK + `httpx2.MockTransport` 和真实 PowerContext Client + `httpx.MockTransport`；
- 默认 Anthropic 模型为 `claude-sonnet-4-5`，可通过 `ANTHROPIC_MODEL` 覆盖；
- native SDK 指南采用完整版，包含请求流程、两个示例、应用接入片段、`PreparedContext` 契约、配置、召回和测试；
- 方案文档写入 `docs/numas/1365-fix-plan.md`。
