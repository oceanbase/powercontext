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

独立模式下通过 HTTP 连接 Core，配置可访问的 Scope 与已批准的上游 profile 后启动：

```bash
PC_GATEWAY_CORE_BASE=http://127.0.0.1:8000 \
PC_GATEWAY_CORE_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN" \
PC_GATEWAY_DEFAULT_SCOPE=your-scope \
PC_GATEWAY_UPSTREAM_PROFILE=approved-provider \
PC_GATEWAY_UPSTREAM_URL_CHAT=https://provider.example/v1/chat/completions \
PC_GATEWAY_UPSTREAM_API_KEY_CHAT="$PROVIDER_API_KEY" \
pc-gateway
```

- **同机组合部署**：将 `PC_GATEWAY_CORE_BASE` 替换为 `PC_GATEWAY_CORE_UDS=/path/to/core.sock`（要求 Core 已监听该私有 socket）。
- **认证边界**：Gateway 默认监听回环地址；监听非回环地址时必须设置 `PC_GATEWAY_API_KEY` 保护两个模型路由。转发 Core API、MCP 与 Dashboard 路由仍需独立的 Core 凭据。详见[网关认证边界](deploy-server.md#网关认证边界)。
- **连通性检查**：`curl --fail http://127.0.0.1:8787/healthz` 检查 Gateway 监听状态；同机 UDS 部署时，携带认证通过 Gateway 请求 `/v1/server-info` 应返回与 Core 一致的 Server 身份（独立 HTTP 模式不转发 Core 路由）。上游供应商与模型连通性需另行验证。

## 升级与回退

升级时先停止 Gateway，下载并校验与 Core 匹配的新版本，替换可执行文件后使用原配置重启；Core 的数据库迁移需按 Server 规范单独执行。建议保留旧版二进制以便回退进程；回退 Gateway 二进制不会回退 Core 数据库状态。

## 检查后台捕获反馈回路

在独立 Gateway 与 Core 后台生成（例如 Topic Memory 生成）协同部署前，可运行只读离线检查，将 Core 实际生效的后台生成路由与 Gateway 配置进行比对。该命令不启动任何服务，不连接数据库，也不调用模型：

```bash
powercontext server check-gateway-capture \
  --env-file core.env \
  --gateway-url http://127.0.0.1:8787/gateway/v1 \
  --gateway-capture on
```

添加 `--json` 可输出与终端摘要包含相同 `finding`、`reason`、`next_step` 和 `scope_note` 字段的结构化 JSON。传入 `--no-env-file` 仅检查进程环境变量；传入 `--process-env-overrides` 可按 `powercontext server run` 的优先级让进程环境变量覆盖 `--env-file`；仅在已确认后台生成端点直连模型服务商、不经过 Gateway 时再传入 `--verified-direct`。

| 参数 | 说明 |
| --- | --- |
| `--env-file` | 使用 Core 现有配置加载器读取的 Core 环境文件（未传 `--no-env-file` 时默认自动发现当前目录的 `.env`）。 |
| `--no-env-file` | 忽略 `.env` 文件，仅检查当前进程环境变量。 |
| `--process-env-overrides` | 允许进程环境变量覆盖 `--env-file`，与 `powercontext server run` 优先级一致。 |
| `--gateway-url` | Gateway 模型基础 URL（例如 `http://127.0.0.1:8787/gateway/v1`）。仅末尾斜杠不同的端点视为相等；仅凭不同的 URL 字符串不能证明是直连路由。 |
| `--gateway-capture` | Gateway 捕获配置（`PC_GATEWAY_SEDIMENT`）：`on`、`off` 或 `unknown`。 |
| `--verified-direct` | 运维人员确认后台生成路由直连模型服务商、绕过 Gateway（若生效端点与 `--gateway-url` 相同则报错）。 |
| `--json` | 输出与终端摘要一致的 JSON 结果。 |

| `finding` | 退出码 | 含义 |
| --- | --- | --- |
| `ruled_out` | `0` | 已排除所检查路由上的这一特定捕获路径（存在单个 ASCII 大小写不敏感的 `X-PowerContext-Turn: internal` 标记、显式关闭捕获且无非法轮次头、无活动代理的已验证直连路由，或未配置后台生成模型）。 |
| `potential_feedback_loop` | `1` | Core 实际生效的后台生成路由会到达所提供的 Gateway，且捕获已开启、缺少 `X-PowerContext-Turn` 头。请核实 Gateway 是否写回 Core 后台处理的同一 Scope；离线配置检查无法证明循环已实际发生。 |
| `input_error` | `2` | 配置或输入错误，包括 Core 配置语法/校验失败、生效回退变量 `OPENAI_BASE_URL` 或 `ANTHROPIC_BASE_URL` 格式错误、代理或 `NO_PROXY` 项非法、CLI 参数非法，或已知 Gateway 路由上存在 Gateway 会返回 HTTP 400 的非法 `X-PowerContext-Turn` 值（例如 `true`）。 |
| `insufficient_information` | `3` | 活动的环境代理、未经验证的不同端点或默认端点、缺少 `--gateway-url` 或未知的 `--gateway-capture` 配置导致无法得出结论。 |

该检查同时解析 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS` 与 SDK 自定义请求头环境变量（`OPENAI_CUSTOM_HEADERS` / `ANTHROPIC_CUSTOM_HEADERS`），按 `httpx2` 规则匹配 `NO_PROXY` 的协议、主机与端口排除项，绝不修改配置文件，并在正常输出、错误输出和调试日志中省略凭据、完整请求头及原始配置。请仅在 Core 后台生成路由上使用 `X-PowerContext-Turn: internal`，切勿将普通用户流量标记为 `internal`。

## 从源码构建

如需从源码编译，检出对应发布标签并执行：

```bash
cargo build --locked --manifest-path gateway/Cargo.toml --release -p pc-gateway-app
```

生成的可执行文件位于 `gateway/target/release/pc-gateway`。未嵌入分发元数据的本地构建在 `--version` 中显示 Cargo 包版本与未知提交，正式发布构建会嵌入完整发布身份。

开发与测试细节参见 [Gateway README](https://github.com/oceanbase/powercontext/blob/master/gateway/README.md)。

## 可选的 Core 目标绑定

默认的 `PC_GATEWAY_TARGET_BINDING=compatible` 保留已配置的上游 URL 和现有两阶段检查。未配置订阅及任一 Chat URL 设置时，Chat 保留默认地址 `http://127.0.0.1:9000/v1/chat/completions`；显式设置空 Chat URL 会禁用该路由。不设置该项时行为相同。仅升级 Core 不会改变目标，也不会要求新增服务角色。启动告警会说明实际发送尚未与 Core 配置的目标绑定。该告警属于运行日志，不是逐次调用的 evidence 标记。

发送目标来源由部署模式决定：

| 模式 | 发送目标来源 | 启动后 Core 不可用 |
| --- | --- | --- |
| 未设置或 `compatible` | Gateway 配置的 URL；Core 检查不证明它与 Core profile 一致 | 默认暂停；仅显式配置 `passthrough` 且启动时确认 Core 不强制保护，才允许带标记的无记忆降级 |
| `required` | 每次 Core 发送准入返回的 endpoint 和匹配协议，包括每次重试；不回退到 Gateway URL | 暂停，不进行降级发送 |

兼容告警不证明目标一致。`required` 模式将每次获准发送绑定到 Core 解析的 endpoint；这不证明经代理时仅该目标收到数据，也不证明服务商账号或区域身份。完整契约见[目标绑定要求](https://github.com/oceanbase/powercontext/issues/2460)。

- **`required` 模式准入与权限**：设置 `PC_GATEWAY_TARGET_BINDING=required` 后，Core 成为发送目标来源。Core 必须声明 `powercontext.context-target.v1`，在推理保护配置中具备目标 profile，并启用强制访问控制。`PC_GATEWAY_CORE_TOKEN` 必须认证强制模式下的 service principal，且在 Server 上拥有 `server.observe`（`server.observer`）、在每个请求 Scope 上拥有 `gateway.invoke`（`gateway.user`）；检查还要求在每个请求 Scope 上具备 `scope.read`（例如通过 `scope.viewer` 获得），捕获还需要 `scope.contribute`（例如通过 `scope.contributor` 获得）。在每个 Core profile 中配置匹配的 endpoint、model 和 protocol：Chat 使用 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）；Responses 使用 `PC_GATEWAY_UPSTREAM_PROFILE_RESPONSES`（未设置时复用 Chat profile 名称）；服务不同协议时应使用独立 profile。
- **传输校验与路由边界**：`required` 模式在探测前校验实际使用的 Core 传输：仅允许私有 UDS、HTTPS，或主机为 `127.0.0.1`、`[::1]` 等字面量回环 IP 的 HTTP，普通 HTTP 主机名（包括 `localhost`）会在监听前被拒绝（此限制不适用于 `compatible` 模式）。无法确认能力或身份时（含超时、探测被拒与响应格式错误）拒绝启动。首次发送与重试的每次准入都必须返回有效 endpoint 和匹配的渲染协议，缺少目标信息时绝不回退到 Gateway URL，且忽略普通 `PC_GATEWAY_UPSTREAM_URL*` 配置。订阅凭据仍受固定目标约束。Claude CLI 仅在 `compatible` 模式且已确认 Core 不强制保护时可用，其不可观察的内部发送无法满足 `required` 绑定。
- **降级策略**：`PC_GATEWAY_DEGRADE=passthrough` 仅在 `compatible` 模式、且启动发现确认 Core 不强制保护时保留现有无记忆降级（不会绕过 Core 的明确拒绝或格式错误的裁决），启动告警会明确说明本次是否允许降级或配置未生效；`required` 模式将其按 `pause` 处理并告警。未知或空的目标绑定配置属于配置错误。
- **代理行为**：模型 HTTP 请求继续继承环境代理（含绕过规则）。`PC_GATEWAY_UPSTREAM_PROXY=direct` 禁止继承；显式 HTTP/HTTPS 代理 URL 则选择一个受信代理；其他显式代理协议（包括当前构建未启用的 SOCKS）会在监听前被拒绝。存在代理配置时启动会告警但不记录配置值（存在配置不证明某次请求实际经过代理，目标绑定也不批准代理或证明仅 endpoint 收到数据：HTTP 代理可接收模型正文与服务商凭据，HTTPS CONNECT 代理通常观察目标元数据，拦截式代理可观察解密流量）。Core HTTP RPC 继续直连。
- **监听密钥与凭据隔离**：loopback 监听未配置 `PC_GATEWAY_API_KEY` 时保留现有行为并告警本机进程可调用模型路由；显式空密钥或非法密钥会在监听前被拒绝，非 loopback 监听仍需要有效密钥。Core token 保留请求头安全的格式（包括冒号），不套用 Gateway 密钥的字符限制。`required` 模式要求 Core 和 Gateway 凭据不同；`compatible` 模式保留共用凭据行为并在启动时告警。健康检查只证明监听可用，不证明模型就绪或目标绑定生效。
