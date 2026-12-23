---
title: "RFC 3373：pc 命令与本地服务管理"
description: "新增短命令 pc，在本地启动、接入、升级和查看 PowerContext。"
---

- Proposal Name: `pc_command`
- Start Date: 2026-12-18
- RFC PR: [oceanbase/powercontext#3373](https://github.com/oceanbase/powercontext/pull/3373)
- Tracking Issue: [oceanbase/powercontext#3296](https://github.com/oceanbase/powercontext/issues/3296)

# Summary

新增短命令 `pc`，在这台机器上启动、接入、升级和查看 PowerContext。现有 `powercontext` 命令全部保留。

`pc` 只管以当前用户服务形式原生运行的 Core 和 Gateway。容器部署按 RFC 2199，远程 Core 用 `powercontext --server-url` 访问。`pc status` 和 `pc link` 读取本机的服务注册，不接受 URL。

# Motivation

今天想在本地用上记忆和 Gateway，要这样做：

```sh
powercontext config init --output .env
powercontext service install --env-file .env
# 下载 pc-gateway，写环境变量，另开终端运行
powercontext setup codex
# 升级：停服务、重装、判断 db-migrate、换 Gateway、再启动
```

这些步骤散在好几个命令里，Gateway 和升级还得自己动手。RFC 1733 写过，“具体命令名称、平台适配、daemon 运行方式和分发格式由相关专项设计确定”。本 RFC 是本项目命令行入口与本地服务管理这部分的专项设计。

# Guide-level explanation

## 概念

用 `pc` 只需要知道四个概念：

- **Core**：保存和检索记忆的服务，即以前的本地 Server。
- **Gateway**：可选的 OpenAI 兼容模型入口，把 Agent 请求转给上游 API，按需带上 Core 里的上下文。
- **link**：把 Agent 接到 PowerContext。一个 link 包含 MCP 部分，让 Agent 用上 Core 的记忆工具，还可以有 Gateway 部分，让它的模型请求经过 Gateway。
- **管理方**：在这台机器上运行 Core 的一方。CLI 和 Desktop 由 Core 的服务注册区分。没有注册、但 `127.0.0.1:8000` 上有 Core 应答时，算外部程序。Desktop 应用装没装、开没开都不影响。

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

虚线是服务管理，实线是运行流量。同一个 Core 只有一个管理方，`pc` 从不启动、停止、升级或配置不归它管理的 Core。管理方是 Desktop 或外部程序时，`pc up` 只把 Gateway 接到那个 Core，`pc down` 只停 Gateway，`--share-with-core` 会被拒绝。`pc dashboard` 只在 Desktop 是管理方时打开 Desktop。`pc status` 和 `pc link` 在任何管理方下都能用。

## 命名

- 命令按操作命名。`up` / `down` 和 `link` / `unlink` 成对出现，`configure`、`update`、`status`、`dashboard` 单独存在。
- 新 Agent 加在 `pc link <agent>` 下，新组件走 `pc up` 的选项，不再加顶层命令。
- 命令本身用短名 `pc`，写进外部配置和系统服务时用全名 `powercontext`。选项统一用连字符，如 `--base-url`、`--api-key`。

## 用法

```sh
# 第一次跑起来
pc configure                                 # 按提示填模型 API 地址、密钥和默认模型
pc up                                        # 以用户服务启动 Core 和 Gateway
pc status

# 接入与撤销
pc link codex                                # 只打印
pc link codex --write                        # 只接 MCP
pc link codex --model gpt-4o-mini --write    # 接 MCP，并写入走 Gateway 的 Codex profile
pc link claude-code --write
pc unlink codex

# 升级与回退
pc update --check
pc update                                    # 确认后执行
pc update --rollback <id>                    # 回到升级前，之后写入的数据不保留
```

## 与 powercontext 的关系

`powercontext` 负责运行和操作一个 Core，`pc` 负责把这台机器准备好。本地的日常操作迁到 `pc`：

```text
powercontext service install / stop / status          ->  pc up / down / status
powercontext setup codex / claude-code / antigravity  ->  pc link
手动升级                                              ->  pc update
```

`service`、`setup`、`doctor` 会保留到 `pc` 能替代它们为止。`pc update` 仍然调用 `powercontext service`，`setup` 还服务另外 9 个 Agent 以及它们的插件和 Hook，`doctor` 检查的正是这些插件。Desktop 直接调用同一套服务代码，所以以后能移除的只有命令，不是代码。在那之前，对上面三个 Agent 跑 `setup` 时，终端会多一行提示，推荐改用 `pc link`。

`server`（含 `db-migrate`）、`config init` 以及内容和运维命令仍留在 `powercontext`，因为不管 Core 跑在本机、容器还是远程主机，都要用到它们。`config init` 写出完整的 Server env，包括 Embedding 和 Rerank，而 `pc configure` 只设置模型 API。

# Reference-level explanation

## 本地服务

`pc up` 以用户服务启动 Core 和 Gateway（macOS 上是 launchd，Linux 上是 systemd）。第一次运行时会先注册服务，并在输出里说明。关掉终端后它们继续运行，重新登录后也会再起来。这参照的是 `tailscale up`，而不是前台运行的 `docker compose up`：Agent 随时会连接，跟某个终端绑在一起的进程会把它们断开。想在前台运行 Core，继续用 `powercontext server run`。

`pc down` 停掉 `pc up` 启动的服务，重新登录后也保持停止。服务文件和设置都保留，下次 `pc up` 原样恢复。

Gateway 是独立的服务，经回环 TCP 连 Core。它默认只监听回环地址。`pc up --gateway-listen` 可以换成别的地址，这时 Gateway 会要求访问密钥。Core 仍用 RFC 1299 的服务注册。

RFC 3003 设想把两者组合注册，中间走 UDS。但本地部署下 Gateway 是可选的，绑在一起后它一停，Core 也连不上。所以本地部署以本 RFC 为准，容器部署仍按 RFC 2199 走组合形态。

## 接入

`pc link` 写入 Agent 支持的那些部分。Codex 要用 `--profile powercontext-gateway` 启动才会走 Gateway 部分，`pc link` 会打印这条命令。Gateway 部分只在传了 `--model` 时写入，对不支持的 Agent 传 `--model` 会直接报错：

```text
Agent         MCP   Gateway
codex         支持  支持
claude-code   支持  不支持，Gateway 不提供 Anthropic Messages API
antigravity   支持  不支持
```

`pc status` 列出每条接入记录、用到的部分，以及文件是否仍与 `links.json` 一致、记录的 Core 地址是否仍是当前地址。这项检查是只读的：比对文件哈希和记录的 Core 地址，不调用任何 Agent CLI。`pc unlink` 删除仍然一致的条目。用户改过的条目留在磁盘上，在输出里点名，并从 `links.json` 中去掉。

## 配置

```text
~/.config/powercontext/
├── core.env, gateway.env   # pc 第一次修改前读取一次
├── revisions/              # 服务实际运行的文件，另留最近 3 份
├── state.json              # 指向当前生效的文件
└── links.json              # pc link --write 写出的记录
```

服务会钉住它运行的文件，文件一变就拒绝启动。所以 `pc` 从不原地修改：每次改动都写成 `revisions/` 下的新文件，再让 `state.json` 指过去。从这以后，修改 `core.env` 或 `gateway.env` 不会生效，原地修改 `revisions/` 下的文件会让下次启动失败。`pc status` 和 `pc up` 会提示这种修改。

一个文件里，每个名字只有一个值。`pc` 在一个标记块里写入或删除一份固定的名字清单，比如模型 API 设置和 Gateway 地址。如果其中某个名字已经出现在文件别处，`pc` 会原地替换那一行并给出提示。其他行保持原样。shell 里的环境变量不会进入服务。

改动在下次 `pc up` 时生效。`pc configure --restart`，或在终端里被询问时答 yes，可以让 Core 的改动立即生效。模型 API 只有在 `pc configure --share-with-core` 时才进入 Core，它只写 Core 的三项 Generation 设置，不动 Embedding 和 Rerank。没有终端时，`pc configure` 全用参数，密钥从 stdin 读。

## 升级与数据库迁移

`pc update` 调用 `powercontext service` 和 `powercontext server db-migrate`：

```text
停服务 -> 新版本只读跑 plan -> 换新程序 -> 迁移 -> 启动新服务
```

目前要停服后用新版本跑一次 `plan`，才知道要不要迁移。需要迁移但用户没同意时，重新启动旧服务，升级到此结束。迁移开始前出错会自动放回旧程序并启动旧服务，开始后出错则停在原地（同 RFC 1771），由用户选 `--resume` 或 `--rollback`。

只自动升级 macOS 和 Linux 上用 `uv tool` 安装、数据库为 SQLite 或嵌入式 seekdb 的环境。OceanBase 只打印给 DBA 的步骤，其他安装方式只打印升级命令。

# Drawbacks

- `pc` 和 `powercontext` 两个入口并存，且 `pc` 可能和已有的同名命令冲突。
- 暂不支持：原生 Windows 上的 Gateway 服务和 `pc update`；由 Desktop 管理且开了认证的 Core；Core 由其他管理方管理时的 `pc update`，此时 Gateway 也停在当前版本。

# Rationale and alternatives

- **独立命令**：`powercontext` 已有 20 多个顶层命令，还能被插件扩展。
- **叫 `pc configure`，而不是 `pc gateway`、`pc config` 或 `pc model`**：和 `aws configure` 一样，它只保存凭据和默认值，即模型 API 地址、密钥、默认模型，以及是否共享给 Core 的 Generation。其余非密钥运行时设置归以后的 Core 配置 API。`gateway` 读起来像在管理 Gateway 进程，`config` 像是和 `powercontext config` 并列的通用设置工具，`model` 则像连 Core 的 Embedding 和 Rerank 也一起管。
- **`pc link` 默认只打印**：改动外部 Agent 配置前先让用户确认。

# Prior art

Tailscale 和 Docker Compose 的 `up` / `down` 命令，以及 `aws configure`。本仓库相关设计见 RFC 1299、1733、2199、3003。

# Unresolved questions

1. 如果 [Issue #3281](https://github.com/oceanbase/powercontext/issues/3281) 移除了 `db-migrate` 的内置备份，`pc update` 的 SQLite 回退点由谁提供？
2. Core 交给 `pc` 管理后，`pc` 不写的那些 Core 设置，比如 Embedding 或老用户自己的 `.env`，在 Core 有配置 API 之前怎么修改？
3. `service`、`setup`、`doctor` 什么时候开始给出弃用警告，什么时候移除？

# Future possibilities

- 更多 Agent 接入 `pc link`，以及移除服务注册的选项。
- 让 `pc link` 和 `pc status` 指向远程 Core。
- Desktop 只读展示 `pc link` 写入的接入记录。
- 发布 Gateway 镜像。
