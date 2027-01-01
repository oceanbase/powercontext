---
title: 检查 Gateway 捕获回环风险
description: 在独立部署启用捕获型 Gateway 前，离线只读检查 Core 后台生成路由是否存在潜在捕获回环。
---

# 检查 Gateway 捕获回环风险

在独立部署场景下，可以使用 `scripts/check_gateway_capture_loop.py` 离线检查 Core 的后台 Topic Memory 生成路由是否可能经过启用捕获的 Gateway，且缺少合法的 `X-PowerContext-Turn: internal` 标记。

该工具严格保持只读：不会启动任何服务、连接数据库、发起网络或模型请求，也不会修改配置文件。它复用 Core 现有的 `powercontext.server.configuration.server_settings_context` 加载器，因此嵌套 JSON、扁平环境变量覆盖与文件优先规则均与 Core 一致。

对于 OpenAI 和 Anthropic SDK 路由，工具先读取生效的 `OPENAI_CUSTOM_HEADERS` 或 `ANTHROPIC_CUSTOM_HEADERS` 环境设置，再按 SDK 的合并顺序应用 Core 显式生成请求头，匹配实际请求头的大小写不敏感行为。已提供但非法的 SDK 备用 URL 属于配置错误，而非端点未知。

## 用法

```bash
uv run python scripts/check_gateway_capture_loop.py \
  --env-file /path/to/core.env \
  --gateway-url https://gateway.example/v1 \
  --gateway-capture enabled \
  --format text
```

将 `--format text` 替换为 `--format json` 可输出结构化 JSON；两种格式返回的 `scope`、`finding`、`reason` 和 `next_step` 完全一致。

### 参数说明

- `--env-file PATH`：离线加载指定的 Core 环境文件。默认文件优先（与原生服务和维护命令一致）。
- `--process-env-overrides`：允许进程环境变量中的 `POWERCONTEXT_SERVER_*` 覆盖 `--env-file`（与 `server run` 一致）。
- `--gateway-url URL`：由运维提供的 Gateway 模型端点。对比时会规范化末尾斜杠、scheme/host 大小写和默认端口（`80`/`443`）。
- `--gateway-capture {enabled,disabled,unknown}`：由运维提供的 Gateway 捕获/沉淀开关状态（默认：`unknown`）。
- `--verified-direct`：声明已核实不同的后台生成 URL 确实绕过 Gateway。仅凭 URL 字符串不同不能证明为直连路由。
- `--proxy-configured`：当存在环境变量之外的透明代理或外部代理导致路由不可确认时使用。
- `--debug`：输出脱敏后的诊断元数据，不包含凭据、完整请求头或原始配置值。

## 检查结果与退出码

| 结果（`finding`） | 退出码 | 含义 |
| --- | --- | --- |
| `ruled_out` | `0` | 在当前被检查路由上，合法的 `X-PowerContext-Turn: internal`（ASCII 大小写不敏感）、显式关闭捕获或 `--verified-direct` 排除了该捕获路径。 |
| `potential_feedback_loop` | `1` | 后台生成路由与 Gateway 端点一致、捕获已启用且缺少 `X-PowerContext-Turn`。请核实目标 Scope；配置检查本身不能证明回环已经发生。 |
| `invalid_configuration` | `2` | Core 配置加载器拒绝了环境文件或字段配置，或已提供的生成端点非法（与“信息不足”分开报告）。 |
| `invalid_input` | `2` | `--gateway-url` 非法、`--verified-direct` 与匹配端点冲突，或已知 Gateway 路由上的 `X-PowerContext-Turn` 非法（例如 `true`，Gateway 会返回 HTTP 400）。 |
| `insufficient_information` | `3` | 端点、捕获状态或代理路由不足以得出结论。请按 `next_step` 核实缺失信息。 |

## 安全与脱敏边界

- 结论仅适用于当前检查的后台生成路由。
- 切勿给普通用户流量添加 `X-PowerContext-Turn: internal`。
- 正常输出、错误输出和 `--debug` 输出均会省略凭据、完整请求头、请求头取值、URL 中的 userinfo/query/fragment、代理变量值以及原始配置内容。
