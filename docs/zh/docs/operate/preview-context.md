---
title: 预览问题准备的上下文
description: 在 Dashboard 中按不同内容类型与字节预算预览 POST /v1/context/prepare 返回的精确文本、UTF-8 字节数与回执信息。
---

# 预览问题准备的上下文

打开 Dashboard 的 **上下文预览** 页面（`/dashboard/context-preview`），即可测试在当前 Scope 下针对某个问题调用 `POST /v1/context/prepare` 返回的精确上下文、字节占用与省略情况。

## 使用步骤

1. 登录 Dashboard 并选择目标 Scope。打开页面或修改输入条件均不会触发任何 prepare 请求。
2. 输入非空问题，勾选任意组合的 **原子记忆（`memory`）**、**经验（`experience`）**、**画像（`profile`）**、**主题记忆（`topic-memory`）**，并设置 `512`–`32,768` 字节之间的预算（默认 `4,096`）。
   - 请求按固定顺序构造 `assembly.sections`，每类最多 `1` 条；Atomic Memory 在请求中始终映射为 `memory`，即使回执条目显示为 `atomic-memory`。
3. 点击 **预览上下文** 后才会发送一次 `include_receipt=true` 的 `POST /v1/context/prepare` 请求：
   - 提交可能触发检索、产生模型调用并记录诊断信息，但不会生成回答、向会话投递上下文或修改默认配置。
   - 页面原样展示返回文本、实际 UTF-8 字节数与请求预算；**复制原始文本**会精确复制返回的原始字符串。
   - 若返回了回执，将展示选中条目（来源 Scope、精确版本、字节数、是否截断）和省略原因及数量；若未返回回执，仍保留原始文本与复制按钮，且不对省略原因做任何假设。
   - 权限拒绝和服务失败会与空结果明确区分；空结果仅在回执支持时说明字节预算省略（如 `no_fitting_truncation`、`below_min_bytes`）或检索无匹配，否则仅提示未返回上下文。
4. 修改问题、类型或预算后，现有结果会标记为已过期；切换 Scope 会清空输入与结果并丢弃迟到的旧响应。
