---
title: 预览 Skill 文件清单并下载指定修订
description: 在 Dashboard 中查看某个 Skill 修订的包文件清单，并下载通过大小和摘要校验的指定版本 ZIP。
---

# 预览 Skill 文件清单并下载指定修订

在 Dashboard 中打开任意 Skill 修订（`/dashboard/skill`），即可在复用前预览其文件元数据，并在后续发布新版本后仍下载自己审查过的精确修订。

## 展示内容

- 修订版本号、文件数、压缩包大小与解压后总大小。
- 按目录分组的相对路径（支持嵌套目录和中文路径），展示文件大小、可执行标记与类别（**说明**、**参考**、**脚本**、**其他**）。
- 修订历史提供带精确版本号的入口（`文件 · r<revision>`），切换修订时清单与下载始终指向当前所选版本。

## 校验下载

- 点击 **下载 ZIP（修订 N）** 会使用当前已登录的 Dashboard 会话访问 `/dashboard/skill-package-download`（页面脚本不包含任何凭据）。
- Dashboard 会针对精确的 `(scope, skill_id, revision)` 调用 `POST /v1/skill/package/manifest` 与 `POST /v1/skill/package/download`，在返回 ZIP 前严格校验解码后的字节数与 `archive_size` 一致、SHA-256 与 `archive_digest` 一致。
- 大小或摘要不一致、或响应异常时会阻止下载（HTTP `502`）。
- 下载文件名包含修订号（`<skill>-r<revision>.zip`）。
- 仅含说明文本的修订保持可读，并提示没有可下载的技能包；权限拒绝、修订不可用与传输失败分别展示，不会显示其他修订的文件或生成空 ZIP。
- 预览与下载均不会执行或安装任何脚本。
