---
title: 评测集成
description: Bub 的评测用途与能力边界。
status: evaluation
icon: FlaskConical
---

# 评测集成

`evaluation`：Bub 专门用于基准评测。仓库将其归为 `evaluation_harness`，与 9 个 Agent Host 和 4 个 Python 框架适配器独立，当前处于 `master_only` 状态。

## 能力与工作方式

Bub 插件通过 Python Client 连接 PowerContext Server，支持 Memory 检索、写入和上下文准备，并可在每次模型调用前注入上下文。事件采集默认关闭，开启后会将已完成事件作为 Source 写入并定期 flush；该集成不提供 Handoff 能力。

## 自动隐私策略与网络配置

自动召回与事件采集遵循[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)：

- **自动召回**：对用户文本执行凭据脱敏（替换为 `[REDACTED]`）并去除首尾空白；超过 8192 个字符或 8192 个 UTF-8 字节时截取末尾最新文本。
- **事件采集**：启用后，若初始任务中包含识别出的凭据，将跳过 `user_prompt` 事件采集，并在采集日志中记录原因 `sensitive_content`（不包含文本内容）。LLM 与工具事件仍按键名和已知凭据执行脱敏。
- **网络连接**：环回 HTTP 默认可用；非环回 HTTP 需设置 `POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP=true`，或传入 `PowerContextSettings(allow_insecure_http=True)`（同时作用于 Hook 和工具调用）。HTTPS 证书校验始终开启。
- **覆盖优先级**：`POWERCONTEXT_BUB_BASE_URL` 与 `POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP` 优先于 Bub 配置文件中的 `base_url` 与 `allow_insecure_http`。配置文件中的允许选项与 `trust_transport_security` 仅对该文件中的地址有效；地址来自环境变量时，需通过环境变量另行允许。

共享客户端配置见[连接远程 Server](../operate/connect-remote-server.md)。Bub 不提供 `powercontext setup` 安装命令。

## 参考资料

- 安装方式与采集开关配置见 [Bub 集成说明](https://github.com/oceanbase/powercontext/blob/master/integrations/bub/README.md)。
- 评测方法与结果见[基准测试](/zh/benchmarks/)。
