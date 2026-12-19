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

## 配置 Gateway 密钥

首次启动服务前或升级时运行一次。命令使用 [Agent 安装指南](../get-started/agent-install.md) 中的两个环境文件，已有环境文件路径不同则传入原路径。它复用 `gateway.env` 中的 `PC_GATEWAY_API_KEY`，缺少时自动生成；Server 配置了回调地址时，用同一密钥设置回调的 Authorization 请求头。宿主启动脚本按 Agent 安装指南读取 `gateway.env`。

```bash
python3 - "$HOME/powercontext/gateway.env" "$HOME/powercontext/.env" <<'PY'
import json
import os
import secrets
import shlex
import sys
from pathlib import Path

gateway, server = map(Path, sys.argv[1:])
gateway_lines = gateway.read_text(encoding="utf-8").splitlines() if gateway.exists() else []
server_lines = server.read_text(encoding="utf-8").splitlines()

def name_of(line):
    return line.partition("=")[0].strip().removeprefix("export ").strip()

def setting(lines, name):
    for line in reversed(lines):
        if name_of(line) == name and "=" in line:
            words = shlex.split(line.partition("=")[2], comments=True)
            return words[0] if words else ""
    return ""

def update(path, lines, **values):
    updated = [line for line in lines if name_of(line) not in values]
    updated.extend(f"{name}={shlex.quote(value)}" for name, value in values.items())
    if path.exists():
        path.chmod(0o600)
    if updated != lines:
        path.write_text("\n".join(updated) + "\n", encoding="utf-8")

os.umask(0o077)
key = setting(gateway_lines, "PC_GATEWAY_API_KEY") or secrets.token_urlsafe(32)
update(gateway, gateway_lines, PC_GATEWAY_API_KEY=key)
if setting(server_lines, "POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL"):
    name = "POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_HEADERS"
    headers = json.loads(setting(server_lines, name) or "{}")
    headers = {name: value for name, value in headers.items() if name.lower() != "authorization"}
    headers["Authorization"] = f"Bearer {key}"
    update(server, server_lines, **{name: json.dumps(headers, ensure_ascii=False)})
PY
```

## 连接 Core 并验证

先按[部署 Server](deploy-server.md) 启动 Core。Gateway 连接 Core 的内部 HTTP RPC 默认忽略 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 及其小写变量，避免 Core 凭据经过环境代理；发往上游模型服务的请求仍正常使用环境代理。

独立模式下通过 HTTP 连接 Core，配置可访问的 Scope 和上游服务商后启动：

```bash
PC_GATEWAY_CORE_BASE=http://127.0.0.1:8000 \
PC_GATEWAY_API_KEY="$GATEWAY_CLIENT_TOKEN" \
PC_GATEWAY_DEFAULT_SCOPE=your-scope \
PC_GATEWAY_UPSTREAM_PROFILE=approved-provider \
PC_GATEWAY_UPSTREAM_URL_CHAT=https://provider.example/v1/chat/completions \
PC_GATEWAY_UPSTREAM_API_KEY_CHAT="$PROVIDER_API_KEY" \
pc-gateway
```

- **同机组合部署**：将 `PC_GATEWAY_CORE_BASE` 替换为 `PC_GATEWAY_CORE_UDS=/path/to/core.sock`，Core 必须已监听该私有 socket。
- **认证边界**：`PC_GATEWAY_API_KEY` 保护所有监听地址的模型路由，包括回环地址。Core 显式允许独立执行时，和本例一样省略 `PC_GATEWAY_CORE_TOKEN`。受管部署将它设为与 Gateway 密钥独立的服务身份凭据，并[为该身份授予所选 Scope 的权限](deploy-server.md#gateway-服务权限)。转发的 Core API、MCP 与 Dashboard 请求使用客户端自己的 Core 凭据。

在 compatible 模式下，Gateway 使用配置的上游 URL（`PC_GATEWAY_UPSTREAM_URL_CHAT`、
`PC_GATEWAY_UPSTREAM_URL_RESPONSES`，或旧的 `PC_GATEWAY_UPSTREAM_URL`）。profile 名称仍是 Core 检查中携带的
标签。required 模式使用每次发送由 Core 批准的 endpoint 和 protocol。模式选择与代理配置见
[可选的 Core 目标绑定](#可选的-core-目标绑定)。`PC_GATEWAY_DEGRADE=passthrough` 仅在 compatible 模式且
Core 确认部署为非 enforcing 时请求降级发送。

使用匹配的 Core 版本。受管模式下，Gateway 将 Core 的能力和 `gateway.bound-execution` 契约绑定到同一已认证的服务主体和 Server ID。`PC_GATEWAY_DEFAULT_SCOPE`
（默认值为 `gateway:default`）仅在未发送 `X-PowerContext-Scope-ID` 时提供 Scope。单个 Gateway 可以服务多个已授权的
Scope；一把 Gateway key 不构成多用户隔离边界。

`curl --fail http://127.0.0.1:8787/healthz` 检查 Gateway 进程存活。使用
`curl -sS -w '\nHTTP %{http_code}\n' http://127.0.0.1:8787/readyz` 查看模型路由是否已启动。发现阶段的临时故障会在后台自动恢复。若 `restart_required` 为 true，请修正配置或 Core 条件后重启 Gateway。同机 UDS 部署会原样转发 Core 的 `/health/live` 和 `/health/ready`。独立 HTTP 模式只服务 Gateway 路由。故障原因和恢复方式见
[Gateway 健康探测](deploy-server.md#gateway-健康探测)。供应商和模型验收与实例就绪相互独立。

## 升级与回退

升级时先停止 Gateway，替换为与 Core 匹配的新版本，再运行[配置 Gateway 密钥](#配置-gateway-密钥)。把原来使用占位密钥的本机宿主启动脚本改为读取已保存的密钥。开启回调时，重新加载 Server 的环境后再启动 Gateway。已注册的个人 Server 使用原 `--env-file` 重新运行 `powercontext service install`。数据库维护参见[数据库迁移](database-migrations.md)。

## 从源码构建

如需从源码编译，检出对应发布标签并执行：

```bash
cargo build --locked --manifest-path gateway/Cargo.toml --release -p pc-gateway-app
```

生成的可执行文件位于 `gateway/target/release/pc-gateway`。未嵌入分发元数据的本地构建在 `--version` 中显示 Cargo 包版本与未知提交，正式发布构建会嵌入完整发布身份。

开发与测试细节参见 [Gateway README](https://github.com/oceanbase/powercontext/blob/master/gateway/README.md)。

## 可选的 Core 目标绑定

默认的 `PC_GATEWAY_TARGET_BINDING=compatible` 保留已配置的上游 URL 和受管路由的两阶段检查。未配置订阅及任一 Chat URL 时，Chat 使用默认地址 `http://127.0.0.1:9000/v1/chat/completions`；显式设置空 Chat URL 会禁用该路由。受管路由需要[部署认证](deploy-server.md#网关认证边界)中规定的固定服务身份和逐 Scope 调用授权。

发送目标来源由部署模式决定：

| 模式 | 发送目标来源 | 启动后 Core 不可用 |
| --- | --- | --- |
| 未设置或 `compatible` | Gateway 配置的 URL；Core 检查不证明它与 Core profile 一致 | 默认暂停；仅显式配置 `passthrough` 且启动时确认 Core 不强制保护，才允许带标记的无记忆降级 |
| `required` | 每次 Core 发送准入返回的 endpoint 和匹配协议，包括每次重试；不回退到 Gateway URL | 暂停，不进行降级发送 |

兼容告警不证明目标一致。`required` 模式将每次获准发送绑定到 Core 解析的 endpoint；这不证明经代理时仅该目标收到数据，也不证明服务商账号或区域身份。完整契约见[目标绑定要求](https://github.com/oceanbase/powercontext/issues/2460)。

- **`required` 模式准入与权限**：设置 `PC_GATEWAY_TARGET_BINDING=required` 后，Core 成为发送目标来源。Core 必须声明 `powercontext.context-target.v1`，在推理保护配置中具备目标 profile，并启用强制访问控制。`PC_GATEWAY_CORE_TOKEN` 必须认证强制模式下的 service principal，且在 Server 上拥有 `server.observe`（`server.observer`）、在每个请求 Scope 上拥有 `gateway.invoke`（`gateway.user`）；检查还要求在每个请求 Scope 上具备 `scope.read`（例如通过 `scope.viewer` 获得），捕获还需要 `scope.contribute`（例如通过 `scope.contributor` 获得）。在每个 Core profile 中配置匹配的 endpoint、model 和 protocol：Chat 使用 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）；Responses 使用 `PC_GATEWAY_UPSTREAM_PROFILE_RESPONSES`（未设置时复用 Chat profile 名称）；服务不同协议时应使用独立 profile。
- **传输与路由**：两种模式都使用私有 UDS、HTTPS 或 `127.0.0.1`、`[::1]` 等字面量回环 IP 的 HTTP。`required` 模式在发现阶段遇到临时故障时暂停模型路由，待确认兼容能力和身份后启动。首次发送与重试的每次准入都须返回有效 endpoint 和匹配的渲染协议。该模式忽略普通 `PC_GATEWAY_UPSTREAM_URL*` 配置，订阅凭据仍受固定目标约束。Claude CLI 要求 `compatible` 模式和已确认的非 enforcing Core。
- **降级策略**：`PC_GATEWAY_DEGRADE=passthrough` 仅在 `compatible` 模式、且启动发现确认 Core 不强制保护时保留现有无记忆降级（不会绕过 Core 的明确拒绝或格式错误的裁决），启动告警会明确说明本次是否允许降级或配置未生效；`required` 模式将其按 `pause` 处理并告警。未知或空的目标绑定配置属于配置错误。
- **代理行为**：模型 HTTP 请求继续继承环境代理（含绕过规则）。`PC_GATEWAY_UPSTREAM_PROXY=direct` 禁止继承；显式 HTTP/HTTPS 代理 URL 则选择一个受信代理；其他显式代理协议（包括当前构建未启用的 SOCKS）会在监听前被拒绝。存在代理配置时启动会告警但不记录配置值（存在配置不证明某次请求实际经过代理，目标绑定也不批准代理或证明仅 endpoint 收到数据：HTTP 代理可接收模型正文与服务商凭据，HTTPS CONNECT 代理通常观察目标元数据，拦截式代理可观察解密流量）。Core HTTP RPC 继续直连。
- **禁用模型**：设置 `PC_GATEWAY_MAX_BODY_BYTES=0` 后，仅运行健康检查和已配置的 Core 转发，无需模型密钥、上游或订阅配置。
