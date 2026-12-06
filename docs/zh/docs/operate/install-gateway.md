---
title: 安装 Gateway
description: 下载、校验并运行独立 Gateway，无需安装 Rust。
---

# 安装 Gateway

Gateway 是名为 `pc-gateway` 的独立可执行文件，需要连接正在运行的 PowerContext Server（Core）；
安装 Python 包不会安装 Gateway。使用 Gateway 分发工作流构建的版本会在同一个
[PowerContext GitHub Release](https://github.com/oceanbase/powercontext/releases) 中提供四个平台的原生压缩包。
没有这些附件的旧版本需要从源码构建。请选择四个平台附件齐全且 **Gateway distribution** 验证成功的版本；
仅有标签不代表分发已完成。

## 支持的平台

| 系统 | 架构 | 压缩包目标 | 运行环境基线 |
| --- | --- | --- | --- |
| Linux | x86_64 | `x86_64-unknown-linux-gnu` | glibc 2.28+ |
| Linux | arm64 | `aarch64-unknown-linux-gnu` | glibc 2.28+ |
| macOS | Intel | `x86_64-apple-darwin` | macOS 15+ |
| macOS | Apple Silicon | `aarch64-apple-darwin` | macOS 15+ |

Linux 压缩包不是 Alpine/musl 构建。macOS 压缩包未签名、未公证，系统可能要求按正常安全机制批准运行。
目前不提供 Windows 压缩包和 Gateway 容器镜像。通过 CLI 运行的订阅通道仍需要在 Gateway 所在主机安装对应 CLI 并登录。

Linux 发布检查覆盖两个架构上的原生 Ubuntu 22.04 环境和 Rocky Linux 8 容器用户空间。
容器共享 runner 的内核，因此这些检查不能证明历史内核或整个旧发行版的兼容性。
Core 对 Python、SQLite 的要求，以及各供应商 CLI 的运行要求，均独立于 Gateway 的 glibc 基线。

### Windows

本次发布不提供原生 Windows 可执行文件。Gateway 目前依赖 Unix socket 传输和 Unix 信号处理，
仅增加 Windows 构建任务不能实现 Windows 支持。
Windows 用户可在 WSL2 中使用 Ubuntu 22.04 或更新版本，并**在 WSL2 内**按下文的 Linux 步骤操作。
Core 和所需的提供方 CLI 也应运行在同一 Linux 环境中。这使用的是 Linux 包，并非原生 Windows 构建；
分发 CI 验证的是 Ubuntu runner，尚未验证 WSL2 宿主集成。

## 使用安装脚本

安装 PowerContext 时传入 `--gateway`，脚本会安装版本相同的 Gateway，并完成下文的下载与校验：

```bash
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --gateway
```

`pc-gateway` 安装在 `powercontext` 所在的目录。`--version` 指定的版本同样适用于 Gateway；`POWERCONTEXT_GATEWAY_DOWNLOAD_URL` 可以指定存放同名压缩包和 `.sha256` 文件的 HTTPS 目录，例如内部镜像。平台不受支持时，脚本在安装任何内容之前退出。下载或校验失败时，CLI 已经安装，但脚本不会安装或替换 `pc-gateway`，并以非零状态退出。该选项需要本地 Server 安装，不能与 `--profile client` 同时使用。

## 下载与校验

以下以 1.6.1 为例，请选择与 Core 相同的发布版本。无需 Rust 编译器或仓库源码。
从选定的 Release 下载压缩包及校验文件，在解压或安装之前完成校验：

```bash
set -eu
version=1.6.1
case "$(uname -s)/$(uname -m)" in
  Linux/x86_64) target=x86_64-unknown-linux-gnu ;;
  Linux/aarch64|Linux/arm64) target=aarch64-unknown-linux-gnu ;;
  Darwin/x86_64) target=x86_64-apple-darwin ;;
  Darwin/arm64) target=aarch64-apple-darwin ;;
  *) echo "Unsupported platform" >&2; exit 1 ;;
esac
archive="powercontext-gateway-$version-$target.tar.gz"
base="https://github.com/oceanbase/powercontext/releases/download/powercontext-v$version"
mkdir -p "gateway-$version-$target"
cd "gateway-$version-$target"
curl --fail --location --output "$archive" "$base/$archive"
curl --fail --location --output "$archive.sha256" "$base/$archive.sha256"
if command -v sha256sum >/dev/null 2>&1; then
  sha256sum --check "$archive.sha256"
else
  shasum -a 256 --check "$archive.sha256"
fi
tar -xzf "$archive"
./pc-gateway --version
mkdir -p "$HOME/.local/bin"
install -m 755 pc-gateway "$HOME/.local/bin/pc-gateway"
export PATH="$HOME/.local/bin:$PATH"
```

`--version` 显示 PowerContext 发布版本、完整源码提交和 Rust 目标平台；`--help` 无需 Core 即可运行。
压缩包还包含记录二进制 SHA256 和平台基线的 `manifest.json`、项目许可证及 Gateway 文档。
Release 提供覆盖四个平台的 `powercontext-gateway-SHA256SUMS` 和 `powercontext-gateway-manifest.json`。
校验和用于发现字节变化，不是代码签名。若 shell 尚未包含 `$HOME/.local/bin`，请将它加入 PATH。

## 连接 Core

Core HTTP RPC 直接连接 Core，忽略 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 及其小写形式，避免 Core 凭据和判定经过环境代理。模型 HTTP 请求仍使用环境代理设置。

先按 [Server 部署](deploy-server.md) 启动 Core。独立 Gateway 通过 HTTP 连接 Core 时，
配置可访问的 Scope 和上游服务商，然后运行：

```bash
PC_GATEWAY_CORE_BASE=http://127.0.0.1:8000 \
PC_GATEWAY_CORE_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN" \
PC_GATEWAY_API_KEY="$GATEWAY_CLIENT_TOKEN" \
PC_GATEWAY_DEFAULT_SCOPE=your-scope \
PC_GATEWAY_UPSTREAM_PROFILE=approved-provider \
PC_GATEWAY_UPSTREAM_URL_CHAT=https://provider.example/v1/chat/completions \
PC_GATEWAY_UPSTREAM_API_KEY_CHAT="$PROVIDER_API_KEY" \
pc-gateway
```

Gateway 默认监听回环地址。同机组合部署时，将 `PC_GATEWAY_CORE_BASE` 替换为
`PC_GATEWAY_CORE_UDS=/path/to/core.sock`；Core 必须已经监听该私有 socket。
`PC_GATEWAY_API_KEY` 保护模型路由，所有监听（包括回环地址）都必须配置，且不能与 `PC_GATEWAY_CORE_TOKEN` 相同；
它不替代转发 API、MCP 和 Dashboard 路由所需的
Core 凭据。详见[认证边界](deploy-server.md#网关认证边界)。

在 compatible 模式下，Gateway 使用配置的上游 URL（`PC_GATEWAY_UPSTREAM_URL_CHAT`、
`PC_GATEWAY_UPSTREAM_URL_RESPONSES`，或旧的 `PC_GATEWAY_UPSTREAM_URL`）。profile 名称仍是 Core 检查中携带的
标签。required 模式使用每次发送由 Core 批准的 endpoint 和 protocol。模式选择与代理配置见
[可选的 Core 目标绑定](#可选的-core-目标绑定)。`PC_GATEWAY_DEGRADE=passthrough` 仅在 compatible 模式且
Core 确认部署为非 enforcing 时请求降级发送。

请使用匹配的 Core 版本：该版本须声明兼容 `1.0` 版本的 `gateway.bound-execution`，并在每次探测调用中确认已认证身份。
Gateway 在启动时固定服务主体和 Server ID；必需探测失败会暂停模型路由，直到重启。`PC_GATEWAY_DEFAULT_SCOPE`
（默认值为 `gateway:default`）仅在未发送 `X-PowerContext-Scope-ID` 时提供 Scope。单个 Gateway 可以服务多个已授权的
Scope；一把 Gateway key 不构成多用户隔离边界。

`curl --fail http://127.0.0.1:8787/healthz` 检查 Gateway 进程存活。使用
`curl -sS -w '\nHTTP %{http_code}\n' http://127.0.0.1:8787/readyz` 查看 HTTP 状态和独立的默认 Scope 诊断，HTTP 503
也会显示。若 `restart_required` 为 true，请修正配置或恢复 Core 条件后重启 Gateway。该值为 false 不代表运行中的 Gateway
可以采用新的 Core 身份。同机 UDS 部署会原样转发 Core 的
`/health/live` 和 `/health/ready`。独立 HTTP 模式不转发 Core 路由。故障原因和恢复方式见
[Gateway 健康探测](deploy-server.md#gateway-健康探测)。供应商和模型验收与实例就绪相互独立。

升级时先停止 Gateway，下载并校验匹配版本，替换可执行文件后使用原配置重启。
Server 的数据库维护要求需要单独遵循。保留旧二进制以便回退程序；替换 Gateway 二进制不会回退 Core 数据库。

## 从源码构建

检出对应发布标签，运行 `cargo build --locked --manifest-path gateway/Cargo.toml --release -p pc-gateway-app`。
可执行文件位于 `gateway/target/release/pc-gateway`。未设置分发元数据的源码构建显示 Cargo 包版本及未知提交；
正式发布构建会嵌入发布身份。开发和测试说明见
[Gateway README](https://github.com/oceanbase/powercontext/blob/master/gateway/README.md)。


## 可选的 Core 目标绑定

默认的 `PC_GATEWAY_TARGET_BINDING=compatible` 保留已配置的上游 URL 和现有两阶段检查。未配置订阅及任一 Chat URL 设置时，Chat 保留默认地址 `http://127.0.0.1:9000/v1/chat/completions`；显式设置空 Chat URL 会禁用该路由。不设置该项时行为相同。仅升级 Core 不会改变目标。两种模式都要求[部署认证](deploy-server.md#网关认证边界)中规定的固定服务身份和逐 Scope 调用授权。启动告警会说明实际发送尚未与 Core 配置的目标绑定。该告警属于运行日志，不是逐次调用的 evidence 标记。

发送目标来源由部署模式决定：

| 模式 | 发送目标来源 | 启动后 Core 不可用 |
| --- | --- | --- |
| 未设置或 `compatible` | Gateway 配置的 URL；Core 检查不证明它与 Core profile 一致 | 默认暂停；仅显式配置 `passthrough` 且启动时确认 Core 不强制保护，才允许带标记的无记忆降级 |
| `required` | 每次 Core 发送准入返回的 endpoint 和匹配协议，包括每次重试；不回退到 Gateway URL | 暂停，不进行降级发送 |

兼容告警不证明目标一致。required 模式将每次获准发送绑定到 Core 解析的 endpoint；这不证明经代理时仅该目标收到数据，也不证明服务商账号或区域身份。完整契约见[目标绑定要求](https://github.com/oceanbase/powercontext/issues/2460)。

设置 `PC_GATEWAY_TARGET_BINDING=required` 后，Core 成为发送目标来源。Core 必须声明 `powercontext.context-target.v1`，在推理保护配置中具备目标 profile，并启用强制访问控制。`PC_GATEWAY_CORE_TOKEN` 必须认证强制模式下的 service principal，且在 Server 上拥有 `server.observe`（`server.observer`）、在每个请求 Scope 上拥有 `gateway.invoke`（`gateway.user`）。检查还要求在每个请求 Scope 上具备 `scope.read`，例如通过 `scope.viewer` 获得。捕获还需要 `scope.contribute`，例如通过 `scope.contributor` 获得。在每个 Core profile 中配置匹配的 endpoint、model 和 protocol。Chat 使用 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）；Responses 使用 `PC_GATEWAY_UPSTREAM_PROFILE_RESPONSES`，未设置时复用 Chat profile 名称。服务不同协议时应使用独立 profile。

两种模式都在探测前校验实际使用的 Core 传输：使用私有 UDS、HTTPS，或主机为 `127.0.0.1`、`[::1]` 等字面量回环 IP 的 HTTP。普通 HTTP 主机名（包括 `localhost`）会在监听前被拒绝。required 模式无法确认能力或身份时拒绝启动，包括超时、探测被拒绝和响应格式错误。首次发送与重试的每次准入都必须返回有效 endpoint 和匹配的渲染协议；缺少目标信息时绝不回退到 Gateway URL。该模式忽略普通 `PC_GATEWAY_UPSTREAM_URL*` 配置。订阅凭据仍受固定目标约束。Claude CLI 仅在 compatible 模式且已确认 Core 不强制保护时可用；其不可观察的内部发送无法满足 required 绑定。

`PC_GATEWAY_DEGRADE=passthrough` 仅在 compatible 模式、且启动发现确认 Core 不强制保护时保留现有无记忆降级。它不会绕过 Core 的明确拒绝或格式错误的裁决。启动告警会根据探测到的 Core 保护状态，明确说明本次是否允许该降级或该配置未生效。required 模式将其按 pause 处理并告警。未知或空的目标绑定配置属于配置错误。

模型 HTTP 请求继续继承环境代理，包括绕过规则。`PC_GATEWAY_UPSTREAM_PROXY=direct` 禁止继承；显式 HTTP/HTTPS 代理 URL 则选择一个受信代理。其他显式代理协议（包括当前构建未启用的 SOCKS）会在监听前被拒绝。存在代理配置时启动会告警，但不记录配置值；存在配置不证明某次请求实际经过代理。目标绑定不批准代理，也不证明仅 endpoint 收到数据。HTTP 代理可以接收模型正文和服务商凭据；HTTPS CONNECT 代理通常观察目标元数据，拦截式代理则可观察解密流量。Core HTTP RPC 继续直连。

所有监听（包括 loopback）都要求有效的 `PC_GATEWAY_API_KEY` 和与其不同的有效 `PC_GATEWAY_CORE_TOKEN`。两种模式都会在监听前拒绝缺失、空值、非法或共用的凭据。Core 必须确认强制访问控制和固定的已认证 service principal；每次由 Gateway 发起的发现与执行调用都绑定该身份。健康检查证明监听可用；使用 `/readyz` 查看实例就绪状态，并保留每次请求的权限检查。
