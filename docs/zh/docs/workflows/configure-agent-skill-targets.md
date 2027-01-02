---
title: 将 Skill 安装到 Agent
description: 注册本地 Codex 或 Claude Code 的 Skill 目录，用于发现已有 Skill 和发布经过批准的托管 Skill。
---

# 将 Skill 安装到 Agent

本指南面向需要对接本地或远端 Agent Skill 目录的开发者与运维人员。在扫描外部 Skill 或通过接口发布已批准的托管 Skill 前，需先注册对应的本地 target 目录。

## 安装前检查指定版本

在 Dashboard 的「经验与技能」中打开「技能」，核对版本号。「技能包信息」按目录列出相对文件名、字节数和可执行标记。无需注册安装目标即可查看。在历史版本中点击「文件」可切换到指定版本。早期仅含说明的版本可能没有压缩包。

「下载 ZIP」只获取正在查看的版本，例如 `skill-r1.zip`。服务端先核对该版本的文件清单、字节数和 SHA-256 摘要，再发送存储的 ZIP。预览和下载均不会安装或运行文件。使用前请自行审查脚本。传输或校验失败时，点击「重新加载」可重试该版本。若访问被拒绝，请检查登录会话和权限。

## 1. 设置 target 配置

```bash
export POWERCONTEXT_SERVER_EXTERNAL_SKILLS='{
  "host_id": "workstation-1",
  "targets": [
    {
      "target_id": "codex-project",
      "agent_kind": "codex",
      "installation_scope": "project",
      "path": "/srv/project/.agents/skills",
      "allow_managed_publish": true
    }
  ]
}'
```

| 字段 | 说明 |
| --- | --- |
| `target_id` | 每个目录的唯一标识 |
| `agent_kind` | 支持 `codex` 或 `claude_code` |
| `installation_scope` | 支持 `user`、`project` 或 `plugin` |
| `path` | Server 所在主机上的 Skill 目录（例如 Claude Code 的 `/srv/project/.claude/skills`） |
| `allow_managed_publish` | 默认 `false`；仅在允许已认证 Server 发布托管 Skill 的 target 上设为 `true` |

## 2. 重启并检查

重启 Server 后，在**运行 Server 的主机**上执行扫描。`path` 是 Server 所在主机的路径；远程 Server 不会因为这个配置
而写入你本地电脑的 Skill 目录。先设置一个已有 Scope ID，再验证扫描结果：

```bash
export POWERCONTEXT_SCOPE_ID='已有的-scope-id'
powercontext external-skill scan --scope-id "$POWERCONTEXT_SCOPE_ID"
powercontext external-skill list --scope-id "$POWERCONTEXT_SCOPE_ID"
```

列表中的 package 必须来自 target 的直接子目录，并且包含可读取的 `SKILL.md`。要核对某个 package 的精确版本，先从
`list` 响应复制 `external_skill_id` 和 `fingerprint`，再执行：

```bash
powercontext external-skill resolve \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --fingerprint 'SHA256_FROM_LIST' \
  EXTERNAL_SKILL_ID
```

### 扫描、发布与远程主机边界

- **只读核对**：`resolve` 仅读取并校验主机本地 package，不安装或执行。文件内容变化后 `fingerprint` 会失效，需重新 scan 并核对差异。Server 只扫描配置 target 下的直接子目录，不推断 home 目录。
- **发布限制**：`allow_managed_publish` 默认为 `false`；发布只能写入已允许的 target，不能指定任意路径，也不会覆盖外部或已被修改的 package。
- **跨主机发布**：如果 Server 与 Agent 不在同一主机，请使用已注册的 remote receiver target 和独立的 receiver 凭据。发布前先读取精确的 managed Skill Revision，发布后核对 receiver 返回的 generation、tree digest 和本地冲突状态。

> [!WARNING]
> 跨主机发布时，请勿把远程路径写成当前用户的本地路径，也不要将普通用户 Bearer token 当作 receiver 凭据。

配置 schema 和兼容格式见[配置](../operate/configuration.md)。
