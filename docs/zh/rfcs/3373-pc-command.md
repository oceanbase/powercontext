---
title: "RFC 3373：pc 命令与本地服务管理"
description: "新增短命令 pc，在本地启动、接入、升级和查看 PowerContext。"
---

- Proposal Name: `pc_command`
- Start Date: 2026-12-18
- RFC PR: [oceanbase/powercontext#3373](https://github.com/oceanbase/powercontext/pull/3373)
- Tracking Issue: [oceanbase/powercontext#3296](https://github.com/oceanbase/powercontext/issues/3296)

# Summary

新增短命令 `pc`，在本地启动、接入、升级和查看 PowerContext。现有 `powercontext` 命令全部保留。

# Motivation

今天想在本地用上记忆和 Gateway，要这样做：

```sh
powercontext config init --output .env
powercontext service install --env-file .env
# 下载 pc-gateway，写环境变量，另开终端运行
powercontext setup codex
# 升级：停服务、重装、判断 db-migrate、换 Gateway、再启动
```

这些步骤散在好几个命令里，Gateway 和升级还得自己动手。

RFC 1733 写过，“具体命令名称、平台适配、daemon 运行方式和分发格式由相关专项设计确定”。本 RFC 是本项目命令行入口与本地服务管理这部分的专项设计。

# Guide-level explanation

## 概念

用 `pc` 只需要知道四个概念：

- **Core**：保存和检索记忆的服务，即以前的本地 Server。
- **Gateway**：可选的 OpenAI 兼容模型入口，把 Agent 请求转给上游 API，按需带上 Core 里的上下文。
- **link**：让 Agent 用 MCP 连上 Core。Agent 支持的话，模型请求也走 Gateway。
- **管理方**：负责启停 Core 的一方（CLI、Desktop 或外部程序）。`pc` 只改 CLI 管理的 Core。

```mermaid
flowchart LR
  PC["pc"] -.->|"启停 / 升级"| GW["Gateway"]
  PC -.->|"启停 / 升级"| Core["Core"]
  Desktop["Desktop"] -.->|"启停 / 升级"| Core
  Agent["Coding Agent"] -->|"OpenAI 兼容 API"| GW
  Agent -->|"MCP"| Core
  GW -->|"回环 TCP（容器走 UDS）"| Core
  GW --> LLM["上游模型 API"]
```

虚线是服务管理，实线是运行流量。同一个 Core 只由一方管理。

## 命名

- 命令按操作命名：`up` / `down`、`link` / `unlink`、`update`、`status` / `dashboard`。`pc gateway` 例外，它专门配上游模型地址和密钥。
- 新 Agent 加在 `pc link <agent>` 下，新组件走 `pc up` 的选项，不再加顶层命令。
- 命令本身用短名 `pc`，写进外部配置和系统服务时用全名 `powercontext`。选项统一用连字符，如 `--base-url`、`--api-key`。

## 用法

```sh
# 第一次跑起来
pc gateway                                   # 按提示填上游地址、密钥和模型
pc up                                        # 把 Core 和 Gateway 注册为用户服务
pc status

# 接入与撤销
pc link codex --model gpt-4o-mini            # 只打印
pc link codex --model gpt-4o-mini --write    # 写入独立的 Codex profile
pc link claude-code --write                  # 只接 MCP（Antigravity 同理）
pc unlink codex

# 升级与回退
pc update --check
pc update                                    # 确认后执行
pc update --rollback <id>                    # 回到升级前，之后写入的数据不保留

# 已装 Desktop
pc up                                        # 只把 Gateway 接到 Desktop 的 Core
pc down                                      # 只停 Gateway，加 --all 才连 Desktop 的 Core 一起停
```

## 与 powercontext 的关系

日常操作迁到 `pc`：

```text
powercontext service install / stop / status          ->  pc up / down / status
powercontext config init                              ->  pc gateway   # 上游模型部分
powercontext setup codex / claude-code / antigravity  ->  pc link      # 标准接入
手动升级                                              ->  pc update
```

对这三个 Agent 跑 `setup` 时，终端会多一行提示，推荐改用 `pc link`。需要插件和 Hook 的继续用 `setup`。

`server`（含 `db-migrate`）、`service`、`doctor`、其余 9 个 Agent 的 `setup`，以及内容和运维命令仍留在 `powercontext`。

# Reference-level explanation

## 本地服务与 RFC 3003

`pc up` 把 Gateway 注册成独立的用户服务，经回环 TCP 连 Core。Core 仍用 RFC 1299 的服务注册。

RFC 3003 设想把两者组合注册，中间走 UDS。但本地部署下 Gateway 是可选的，绑在一起后它一停，Core 也连不上。所以本地部署以本 RFC 为准，容器部署仍按 RFC 2199 走组合形态。

## 配置文件与接入记录

```text
~/.config/powercontext/
├── core.env        # Core 设置
├── gateway.env     # Gateway 设置
├── revisions/      # 每次修改写成新文件再切换，旧文件保留在此
└── links.json      # pc link --write 写出的记录
```

`pc` 只改 env 文件里它自己管理的那一块。没有终端时，`pc gateway` 全用参数，密钥从 stdin 读。

`pc unlink` 只删 `links.json` 里记录过、内容也没变过的条目。

## 升级与数据库迁移

`pc update` 调用 `powercontext service` 和 `powercontext server db-migrate`：

```text
停服务 -> 新版本只读跑 plan -> 换新程序 -> 迁移 -> 启动新服务
```

目前要停服后用新版本跑一次 `plan`，才知道要不要迁移。需要迁移但用户没同意时，重新启动旧服务，升级到此结束。迁移开始前出错会自动放回旧程序并启动旧服务，开始后出错则停在原地（同 RFC 1771），由用户选 `--resume` 或 `--rollback`。

只自动升级 macOS 和 Linux 上用 `uv tool` 安装、数据库为 SQLite 或嵌入式 seekdb 的环境。OceanBase 只打印给 DBA 的步骤，其他安装方式只打印升级命令。

# Drawbacks

- `pc` 和 `powercontext` 两个入口并存，且 `pc` 可能和已有的同名命令冲突。
- 暂不支持原生 Windows 上的 Gateway 服务和 `pc update`，以及由 Desktop 管理且开了认证的 Core。

# Rationale and alternatives

- **独立命令**：`powercontext` 已有 20 多个顶层命令，还能被插件扩展。
- **叫 `pc gateway` 而不是 `pc model`**：避免和 Core 的 Embedding、Rerank 混淆。
- **`pc link` 默认只打印**：改动外部 Agent 配置前先让用户确认。

# Prior art

Tailscale 和 Docker Compose 的 `up` / `down` 命令。本仓库相关设计见 RFC 1299、1733、2199、3003。

# Unresolved questions

1. 如果 [Issue #3281](https://github.com/oceanbase/powercontext/issues/3281) 移除了 `db-migrate` 的内置备份，`pc update` 的 SQLite 回退点由谁提供？
2. 老用户自选的 `.env` 和 `~/.config/powercontext/` 之后怎么统一？
3. `setup` 的提示什么时候升级为弃用警告，什么时候移除？

# Future possibilities

- 更多 Agent 接入 `pc link`，以及卸载命令。
- Desktop 只读展示 `pc link` 写入的接入记录。
- 发布 Gateway 镜像。
