---
title: 安装 Gateway
description: 下载、校验并运行独立 Gateway，无需安装 Rust。
---

# 安装 Gateway

Gateway 是名为 `pc-gateway` 的独立可执行程序，需要配合运行中的 PowerContext Server（Core）工作。安装 Python 包不会自带 `pc-gateway`。

包含 Gateway 分发产物的发布版本在 [PowerContext GitHub Release](https://github.com/oceanbase/powercontext/releases) 提供四个平台的原生压缩包（早期版本需从源码构建）。

> [!NOTE]
> 下载前请确认目标 Release 四个平台附件齐全且 **Gateway distribution** 流水线执行成功；仅存在 Git 标签说明构建尚未完成分发。

## 支持的平台与运行时基线

| 系统 | 架构 | 压缩包目标 | 运行环境基线 |
| --- | --- | --- | --- |
| Linux | x86_64 | `x86_64-unknown-linux-gnu` | glibc 2.28+ |
| Linux | arm64 | `aarch64-unknown-linux-gnu` | glibc 2.28+ |
| macOS | Intel | `x86_64-apple-darwin` | macOS 15+ |
| macOS | Apple Silicon | `aarch64-apple-darwin` | macOS 15+ |

平台使用注意事项：

- **Linux**：发布包基于 Ubuntu 22.04（原生）与 Rocky Linux 8（容器用户空间）构建验证，不适用于 Alpine/musl 环境；更早的内核或旧发行版不在验证范围内。
- **macOS**：压缩包未签名、未公证，首次运行可能需要按系统安全提示手动放行。
- **依赖独立性**：Core 对 Python/SQLite 的版本要求以及通过 CLI 接入的订阅通道（需在 Gateway 主机安装并登录对应 CLI），均独立于 Gateway 的 glibc 基线。

### Windows

当前不提供原生 Windows 二进制文件或 Gateway 容器镜像。Gateway 依赖 Unix domain socket 与 Unix 信号处理，Windows 用户需在 WSL2（Ubuntu 22.04 或更新版本）内按 Linux 步骤操作，并将 Core 及所需供应商 CLI 一同运行在该 Linux 环境中。分发 CI 尚未验证 WSL2 宿主集成。

## 使用安装脚本一键安装

在安装 PowerContext 时传入 `--gateway`，脚本会自动下载与当前版本匹配的 Gateway 并完成校验：

```bash
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --gateway
```

- `pc-gateway` 安装在 `powercontext` 同一目录下，并受 `--version` 参数控制。
- 可通过 `POWERCONTEXT_GATEWAY_DOWNLOAD_URL` 指定存放同名压缩包与 `.sha256` 文件的 HTTPS 目录（如内网镜像源）。
- 若平台不受支持，脚本在执行任何安装前退出；若下载或校验失败，已安装的 CLI 保持不变，脚本不写入 `pc-gateway` 并返回非零退出码。
- `--gateway` 需要本地 Server 安装环境，不能与 `--profile client` 同时使用。

## 手动下载与校验

以下以 `1.6.1` 为例（请替换为与 Core 匹配的发布版本）。无需安装 Rust 编译器或检出仓库源码，下载后在解压安装前先校验 SHA256：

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

- `--version` 输出 PowerContext 发布版本、完整源码提交哈希与 Rust 目标平台；`--help` 可脱离 Core 单独运行。
- 压缩包内附带记录二进制 SHA256 与平台基线的 `manifest.json`、许可证及 Gateway 文档；Release 页面同时提供覆盖四个平台的 `powercontext-gateway-SHA256SUMS` 与 `powercontext-gateway-manifest.json`。SHA256 校验和仅用于验证文件完整性，不包含代码签名。
- 若 `$HOME/.local/bin` 尚未加入 `PATH`，请将其添加到 shell 启动配置中。

## 连接 Core 并验证

先按[部署 Server](deploy-server.md) 启动 Core。Gateway 连接 Core 的内部 HTTP RPC 默认忽略 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 及其小写变量，避免 Core 凭据经过环境代理；发往上游模型服务的请求仍正常使用环境代理。

独立模式下通过 HTTP 连接 Core，在 Gateway 配置可访问的 Scope 与上游后启动。

```bash
PC_GATEWAY_CORE_BASE=http://127.0.0.1:8000 \
PC_GATEWAY_CORE_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN" \
PC_GATEWAY_DEFAULT_SCOPE=your-scope \
PC_GATEWAY_UPSTREAM_URL_CHAT=https://provider.example/v1/chat/completions \
PC_GATEWAY_UPSTREAM_API_KEY_CHAT="$PROVIDER_API_KEY" \
pc-gateway
```

- **同机组合部署**：将 `PC_GATEWAY_CORE_BASE` 替换为 `PC_GATEWAY_CORE_UDS=/path/to/core.sock`（要求 Core 已监听该私有 socket）。
- **认证边界**：Gateway 默认监听回环地址；监听非回环地址时必须设置 `PC_GATEWAY_API_KEY` 保护模型请求和模型列表接口。转发 Core API、MCP 与 Dashboard 路由仍需独立的 Core 凭据。详见[网关认证边界](deploy-server.md#网关认证边界)。
- **连通性检查**：`curl --fail http://127.0.0.1:8787/healthz` 检查 Gateway 监听状态，返回的 `model_ready` 表示模型路由是否就绪。同机 UDS 部署时，携带认证通过 Gateway 请求 `/v1/server-info` 应返回与 Core 一致的 Server 身份（独立 HTTP 模式不转发 Core 路由）。上游供应商与模型连通性需另行验证。

## 升级与回退

升级时先停止 Gateway，下载并校验与 Core 匹配的新版本，替换可执行文件后按[配套的 Server 和 SDK 升级要求](context-protection.md#升级要求)重启。Core 的数据库迁移需按 Server 规范单独执行。建议保留旧版二进制以便回退进程；回退 Gateway 二进制不会回退 Core 数据库状态。

## 从源码构建

如需从源码编译，检出对应发布标签并执行：

```bash
cargo build --locked --manifest-path gateway/Cargo.toml --release -p pc-gateway-app
```

生成的可执行文件位于 `gateway/target/release/pc-gateway`。未嵌入分发元数据的本地构建在 `--version` 中显示 Cargo 包版本与未知提交，正式发布构建会嵌入完整发布身份。

开发与测试细节参见 [Gateway README](https://github.com/oceanbase/powercontext/blob/master/gateway/README.md)。

## Gateway 路由与 Core 权限

在 Gateway 上配置供应商地址与凭据。Core 的推理配置仅用于自己发起的调用。Gateway 不从内容检查、客户端请求头或上游重定向获取发送目标。未配置订阅、命名渠道及任一 Chat URL 时，Chat 默认使用 `http://127.0.0.1:9000/v1/chat/completions`。显式将 Chat URL 设为空会禁用该路由。订阅适配器仍限制可用的固定端点。Claude CLI 要求确认 Core 处于非 `enforcing` 模式。

Core 开启访问控制后，为 `PC_GATEWAY_CORE_TOKEN` 对应的身份授予以下权限。

| 操作 | 所需权限 | 角色示例 |
| --- | --- | --- |
| 读取 `/v1/capabilities` | 部署上的 `server.observe` | `server.observer` |
| 准备上下文或检查内容 | 所选 Scope 上的 `scope.read`，召回时还需有权读取用到的引用 Scope | `scope.viewer` |
| 采集已完成的回合 | 目标 Scope 上的 `scope.contribute` | `scope.contributor` |

配置了 `PC_GATEWAY_TARGET_BINDING=required` 的部署，升级前需核对发送目标改由 Gateway 管理的影响。保留此设置时 Gateway 会拒绝启动。先在 Gateway 配好允许的路由，再移除该设置。不设置或设为 `compatible` 均使用 Gateway 配置。请移除 `PC_GATEWAY_DEGRADE`。启动发现成功后，`disabled` 无需内容检查，观察模式不阻断交付，必需检查不可用时会停止对应操作。详见[启动确认与独立模型调用](deploy-server.md#启动确认与独立模型调用)。

模型 HTTP 请求继承环境代理和绕过规则。设置 `PC_GATEWAY_UPSTREAM_PROXY=direct` 可禁用继承，也可显式填写可信 HTTP/HTTPS 代理 URL。显式配置 SOCKS 等其他协议时会在监听前报错。存在代理配置时，启动告警不会打印配置值，也不证明请求实际使用了代理。HTTP 代理可见模型正文和凭据，HTTPS CONNECT 代理通常可见目标元数据，拦截式代理可见解密流量。Core HTTP RPC 保持直连。

回环监听未设置 `PC_GATEWAY_API_KEY` 时，Gateway 会提示本机进程可调用模型路由。显式空值或非法密钥会在监听前报错。Core 令牌可以包含冒号等允许用于请求头的字符。建议为 Gateway 和 Core 分别配置凭据，共用凭据会触发启动告警。
