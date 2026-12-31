---
title: 检查 Gateway 捕获反馈环路
description: 以只读、离线方式检查 Core 后台 Topic Memory 生成路由与 Gateway 捕获配置是否存在潜在反馈环路。
---

# 检查 Gateway 捕获反馈环路

当 PowerContext Core 在后台生成 Topic Memory 时，其模型请求可能会经过开启了会话捕获（`PC_GATEWAY_SEDIMENT=on`）的 PowerContext Gateway。如果 Gateway 将这些后台请求与回复写回 Core 正在处理的同一个 Scope，生成的内容可能会再次触发后台处理。

在部署独立环境前，可以使用只读、离线的 Gateway 捕获检查工具，在不启动任何服务、不连接数据库、不调用模型的前提下，检查 Core 生效的后台生成路由配置。

## 运行检查

可以通过 Server CLI 或仓库脚本运行检查：

```bash
pc server check-gateway-capture \
  --env-file ./core.env \
  --gateway-endpoint http://127.0.0.1:18080/gateway/v1 \
  --gateway-capture on
```

或运行仓库中的独立脚本：

```bash
uv run python scripts/check_gateway_capture_loop.py \
  --env-file ./core.env \
  --gateway-endpoint http://127.0.0.1:18080/gateway/v1 \
  --gateway-capture on
```

添加 `--json` 可输出结构化 JSON，其中的 `finding`、`reason` 和 `next_step` 与终端摘要完全一致。添加 `--process-environment-overrides` 可按 `pc server run` 的优先级规则加载配置（进程环境变量覆盖 `--env-file`），添加 `--debug` 可输出脱敏后的诊断元数据。

## 检查结论与退出码

| 结论（`finding`） | 退出码 | 说明 |
| --- | --- | --- |
| `ruled_out` | `0` | 仅针对所检查的后台 Topic Memory 生成路由，该捕获路径已被排除：已配置合法的 `X-PowerContext-Turn: internal`（ASCII 大小写不敏感）、已显式关闭 Gateway 捕获（`--gateway-capture off`），或运维人员已确认直连且无代理路由（`--direct-route-verified`）。 |
| `potential_feedback_loop` | `1` | 后台生成路由指向所提供的 Gateway、捕获已开启且缺少 `X-PowerContext-Turn: internal` 请求头。请核对 Gateway 的目标 Scope 是否与 Core 处理的 Scope 一致。配置检查本身无法证明实际已发生环路。 |
| `invalid_configuration` | `2` | Core 配置加载失败、参数冲突，或已知指向 Gateway 的路由配置了非法的 `X-PowerContext-Turn` 值（例如 `true`，Gateway 会返回 HTTP 400 拒绝该请求）。 |
| `insufficient_information` | `3` | 存在代理路由（`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` 或 `--proxy-routing`）、缺少 Gateway 端点或捕获开关信息，或仅凭不同的 URL 字符串无法证明直连（DNS 别名或反向代理仍可能转发到 Gateway）。 |

## 使用边界

- **只读且离线**：检查过程不会修改任何配置文件，也不会启动服务、访问数据库或发起网络请求。
- **仅限后台路由**：修复建议仅针对 Core 后台生成路由（`POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS`），切勿将普通用户流量标记为 `X-PowerContext-Turn: internal`。
- **凭据脱敏**：正常输出、错误输出和 `--debug` 输出均不包含凭据、完整请求头或原始配置内容。
- **端点规范化**：仅末尾斜杠不同的端点（例如 `/gateway/v1` 与 `/gateway/v1/`）视为等价。
