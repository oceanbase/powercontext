---
title: Install the Gateway
description: Download, verify, and run a standalone Gateway without installing Rust.
---

# Install the Gateway

The Gateway is a separate executable named `pc-gateway`. It connects to a running PowerContext Server (Core);
installing the Python package does not install the Gateway. Releases built with the Gateway distribution workflow
attach four native archives to the same [PowerContext GitHub Release](https://github.com/oceanbase/powercontext/releases).
Older releases without these attachments require a source build. Select a release with all four archives and a
successful **Gateway distribution** verification; an existing tag alone does not mean publication has finished.

## Supported platforms

| System | Architecture | Archive target | Runtime baseline |
| --- | --- | --- | --- |
| Linux | x86_64 | `x86_64-unknown-linux-gnu` | glibc 2.28+ |
| Linux | arm64 | `aarch64-unknown-linux-gnu` | glibc 2.28+ |
| macOS | Intel | `x86_64-apple-darwin` | macOS 15+ |
| macOS | Apple Silicon | `aarch64-apple-darwin` | macOS 15+ |

Linux archives are not Alpine/musl builds. macOS archives are unsigned and not notarized; macOS may require
approval under its normal security controls. Windows archives and a Gateway container image are not provided.
CLI-backed subscription routes still require their provider CLI and sign-in on the Gateway host.

Linux release checks cover native Ubuntu 22.04 and Rocky Linux 8 container userspace on both architectures.
Containers share the runner's kernel, so these checks do not establish compatibility with historical kernels or
entire older distributions. Core's Python and SQLite requirements and each provider CLI's requirements apply
separately from the Gateway's glibc baseline.

### Windows

There is no native Windows executable in this release. The Gateway currently depends on Unix socket transport and
Unix signal handling; adding a Windows build runner alone does not provide Windows support.
On Windows, use a WSL2 Ubuntu 22.04 or newer distribution and follow the Linux instructions **inside WSL2**.
Run Core and any provider CLI in the same Linux environment. This uses the Linux package, not a native Windows build;
the distribution CI validates Ubuntu runners, not WSL2 host integration.

## Use the install script

Pass `--gateway` when installing PowerContext. The script installs the Gateway with the same version and performs the download and verification steps below:

```bash
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --gateway
```

`pc-gateway` is installed in the same directory as `powercontext`. The version selected with `--version` also applies to the Gateway. `POWERCONTEXT_GATEWAY_DOWNLOAD_URL` names an HTTPS directory that holds the same archives and `.sha256` files, such as an internal mirror. On an unsupported platform, the script exits before installing anything. If the download or verification fails, the CLI is already installed, but the script does not install or replace `pc-gateway` and exits with a non-zero status. The option requires a local Server installation and cannot be combined with `--profile client`.

## Download and verify

The example selects 1.6.1. Use the same release version as Core. No Rust compiler or repository checkout is needed.
Download the archive and its checksum from the selected release, then verify before extracting or installing:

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

`--version` prints the PowerContext release version, full source commit and Rust target; `--help` works without Core.
The archive also contains `manifest.json` with the binary SHA256 and platform baseline, the project license, and
Gateway documentation. The Release provides `powercontext-gateway-SHA256SUMS` and
`powercontext-gateway-manifest.json` for all four platforms. Checksums detect changed bytes; they are not code signatures.
Add `$HOME/.local/bin` to your shell's PATH if it is not already present.

## Connect to Core

Core HTTP RPCs connect directly and ignore `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and their lowercase variants, so Core credentials and verdicts do not pass through an ambient proxy. Model HTTP requests still use environment proxy settings.

Start Core first using [Server deployment](deploy-server.md). For a standalone Gateway connected to Core over HTTP,
configure an accessible Scope and a matching approved upstream profile, then run:

```bash
PC_GATEWAY_CORE_BASE=http://127.0.0.1:8000 \
PC_GATEWAY_CORE_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN" \
PC_GATEWAY_DEFAULT_SCOPE=your-scope \
PC_GATEWAY_UPSTREAM_PROFILE=approved-provider \
PC_GATEWAY_UPSTREAM_URL_CHAT=https://provider.example/v1/chat/completions \
PC_GATEWAY_UPSTREAM_API_KEY_CHAT="$PROVIDER_API_KEY" \
pc-gateway
```

The default Gateway listener is loopback. For a combined deployment, replace `PC_GATEWAY_CORE_BASE` with
`PC_GATEWAY_CORE_UDS=/path/to/core.sock`; Core must already be listening on that private socket.
`PC_GATEWAY_API_KEY` protects model routes and is required for a non-loopback listener. It does not replace Core's
credentials for forwarded API, MCP or Dashboard routes. See [authentication boundaries](deploy-server.md#gateway-authentication-boundaries).

`curl --fail http://127.0.0.1:8787/healthz` checks the Gateway listener only. In a combined UDS deployment, an authenticated
request to `/v1/server-info` through the Gateway should return the same Server identity as Core. Standalone HTTP mode
does not forward Core routes. Provider/model acceptance remains separate from startup and connection checks.

For an upgrade, stop the Gateway, download and verify the matching release, replace the executable, then restart with
the existing configuration. Follow the Server's database maintenance requirements separately. Keep the previous binary
for operational rollback; replacing a Gateway binary does not roll back Core's database.

## Check for capture feedback loops

In a standalone deployment where Core runs background generation and `pc-gateway` has capture enabled (`PC_GATEWAY_SEDIMENT=on`), routing Core's background generation through the Gateway without `X-PowerContext-Turn: internal` can cause the Gateway to capture Core's own background generation requests as new Sources.

Use the offline, read-only configuration check to inspect Core's effective background generation route against a Gateway endpoint and capture setting without starting any service, connecting to a database, or calling a model:

```bash
powercontext config check-gateway-loop \
  --env-file /path/to/core.env \
  --gateway-url http://127.0.0.1:8787/gateway/v1 \
  --gateway-capture on
```

Key options:

- `--env-file <path>`: load Core settings from an environment file using Core's configuration loader (file-authoritative by default; omit to auto-discover `.env` in the current directory or fall back to process environment, or pass `--no-env-file` to inspect process environment only).
- `--process-env-overrides`: let process environment variables override `--env-file`, matching `powercontext server run`.
- `--gateway-url <url>`: standalone Gateway model endpoint or base URL (for example `http://127.0.0.1:8787/gateway/v1` or `http://127.0.0.1:8787/gateway/v1/chat/completions`). Endpoints that differ only by a trailing slash are treated as equal.
- `--gateway-capture <on|off|unknown>`: Gateway `PC_GATEWAY_SEDIMENT` setting (`unknown` by default).
- `--verified-direct-route`: confirm that you have independently verified that Core's background generation route reaches the model provider directly without passing through the Gateway. Different URL strings alone cannot prove a direct route.
- `--json`: emit the structured JSON report instead of the terminal summary; both formats report the same status and findings and never expose secrets, API keys, bearer tokens, passwords, or raw header values.

Possible statuses and exit codes:

| Status | Exit code | Meaning |
| --- | --- | --- |
| `ruled_out` | `0` | This checked background generation capture path is ruled out by a valid single ASCII case-insensitive `X-PowerContext-Turn: internal` header, explicitly disabled capture (`off`), or `--verified-direct-route` without active outbound proxy variables. |
| `potential_feedback_loop` | `1` | Core's background generation route matches the Gateway, capture is `on`, and `X-PowerContext-Turn` is absent. Verify the target Scope (`X-PowerContext-Scope-ID` or `PC_GATEWAY_DEFAULT_SCOPE`); an offline check cannot establish that a loop actually occurred. |
| `invalid_configuration` | `2` | Invalid Core configuration, invalid CLI inputs, contradictory `--verified-direct-route`, or an invalid `X-PowerContext-Turn` value (such as `true`) on a known Gateway route (which the Gateway rejects with HTTP 400 `invalid_turn_header`). |
| `insufficient_information` | `3` | Missing/unknown endpoint, unknown capture setting, active outbound proxy variables, or an unverified different URL prevents a conclusion; inspect the reported operator verification steps. |

This check does not modify configuration files and applies only to the checked Core background generation route.


## Optional Core target binding

The default `PC_GATEWAY_TARGET_BINDING=compatible` preserves configured upstream URLs and the existing two-phase checks. Without a subscription or either Chat URL setting, Chat retains its default `http://127.0.0.1:9000/v1/chat/completions`; an explicitly empty Chat URL disables that route. Omitting the setting has the same behavior. Upgrading Core alone does not change destinations or require a new service role. The startup warning states that actual sends are not bound to Core's configured target. This warning is an operational log, not a per-call evidence marker.

The selected mode determines the deployment's destination source:

| Mode | Destination source | Core unavailable after startup |
| --- | --- | --- |
| Unset or `compatible` | Configured Gateway URL; Core checks do not establish that it matches the Core profile | Pause by default; marked memory-free fallback only with explicit `passthrough` and a startup-confirmed non-enforcing Core |
| `required` | Endpoint and matching protocol from each Core send admission, including every retry; no Gateway URL fallback | Pause; no degraded send |

Compatibility warnings do not establish destination equality. Required mode binds each admitted send to its Core-resolved endpoint; this does not prove exclusive delivery through proxies or provider account/region identity. See [the target-binding requirements](https://github.com/oceanbase/powercontext/issues/2460) for the broader contract.

Set `PC_GATEWAY_TARGET_BINDING=required` to use Core as the destination source. Core must advertise `powercontext.context-target.v1`, have target profiles in its inference protection configuration, and run enforced access control. `PC_GATEWAY_CORE_TOKEN` must authenticate an enforced service principal with `server.observe` (`server.observer`) on the Server and `gateway.invoke` (`gateway.user`) on every requested Scope. Checks also require `scope.read`, for example through `scope.viewer`, on each requested Scope. Capture additionally needs `scope.contribute`, for example through `scope.contributor`. Configure matching endpoint, model and protocol values in each Core profile. Chat uses `PC_GATEWAY_UPSTREAM_PROFILE` (default `default`); Responses uses `PC_GATEWAY_UPSTREAM_PROFILE_RESPONSES` and otherwise the Chat profile name. Use separate profiles when serving different protocols.

Required mode validates the effective Core transport before discovery: use a private UDS, HTTPS, or HTTP with a literal loopback IP address such as `127.0.0.1` or `[::1]`. Plain HTTP hostnames, including `localhost`, are rejected before listening. This restriction does not apply to compatible mode. Required mode rejects startup if capability or identity cannot be confirmed, including timeouts, rejected probes and malformed replies. Each initial and retry admission must return a valid endpoint and matching renderer protocol; missing target information never falls back to a Gateway URL. Ordinary `PC_GATEWAY_UPSTREAM_URL*` settings are ignored in this mode. Subscription credentials retain their fixed destination constraints. Claude CLI remains available only in compatible mode with a confirmed non-enforcing Core; its unobservable internal sends cannot satisfy required binding.

`PC_GATEWAY_DEGRADE=passthrough` keeps its existing memory-free fallback only in compatible mode when startup discovery confirms a non-enforcing Core. It does not bypass explicit Core denials or malformed verdicts. A startup warning states whether this fallback is permitted or inactive based on the discovered Core protection state. Required mode treats it as pause and logs a warning. Unknown or empty target-binding settings are configuration errors.

Model HTTP requests continue to inherit environment proxies, including bypass rules. `PC_GATEWAY_UPSTREAM_PROXY=direct` disables inheritance; an explicit HTTP/HTTPS proxy URL selects a trusted proxy instead. Other explicit proxy schemes, including SOCKS (not enabled in this build), are rejected before listening. Startup warns when proxy configuration is present without logging its value; configuration presence does not prove that a request used a proxy. Target binding does not authorize a proxy or prove exclusive delivery to the endpoint. An HTTP proxy can receive model bodies and provider credentials; an HTTPS CONNECT proxy normally observes destination metadata, and an intercepting proxy can observe decrypted traffic. Core HTTP RPCs remain direct.

A loopback listener without `PC_GATEWAY_API_KEY` retains its existing behavior and warns that local processes may invoke model routes. An explicitly empty or invalid key is rejected before listening. Non-loopback listeners still require a valid key. Core tokens retain header-safe formats, including colons; they do not use the Gateway key character restrictions. Required mode requires separate Core and Gateway credentials; compatible mode retains shared credentials with a startup warning. Health checks establish listener availability, not model readiness or target binding.

## Build from source

Check out the matching release tag and run `cargo build --locked --manifest-path gateway/Cargo.toml --release -p pc-gateway-app`.
The executable is `gateway/target/release/pc-gateway`. Source builds without distribution metadata report the Cargo package
version and an unknown commit; official release builds embed the release identity. See the
[Gateway README](https://github.com/oceanbase/powercontext/blob/master/gateway/README.md) for development and tests.
