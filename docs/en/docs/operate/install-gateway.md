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

Core HTTP RPCs connect directly and ignore `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and their lowercase variants, so Core credentials and check results do not pass through an ambient proxy. Model HTTP requests still use environment proxy settings.

Start Core first using [Server deployment](deploy-server.md). For a standalone Gateway connected to Core over HTTP,
configure an accessible Scope and an upstream on the Gateway, then run

```bash
PC_GATEWAY_CORE_BASE=http://127.0.0.1:8000 \
PC_GATEWAY_CORE_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN" \
PC_GATEWAY_DEFAULT_SCOPE=your-scope \
PC_GATEWAY_UPSTREAM_URL_CHAT=https://provider.example/v1/chat/completions \
PC_GATEWAY_UPSTREAM_API_KEY_CHAT="$PROVIDER_API_KEY" \
pc-gateway
```

The default Gateway listener is loopback. For a combined deployment, replace `PC_GATEWAY_CORE_BASE` with
`PC_GATEWAY_CORE_UDS=/path/to/core.sock`; Core must already be listening on that private socket.
`PC_GATEWAY_API_KEY` protects model requests and discovery and is required for a non-loopback listener. It does not replace Core's
credentials for forwarded API, MCP or Dashboard routes. See [authentication boundaries](deploy-server.md#gateway-authentication-boundaries).

`curl --fail http://127.0.0.1:8787/healthz` checks the Gateway listener. Inspect `model_ready` in the response for model route readiness. In a combined UDS deployment, an authenticated
request to `/v1/server-info` through the Gateway should return the same Server identity as Core. Standalone HTTP mode
does not forward Core routes. Provider/model acceptance remains separate from startup and connection checks.

For an upgrade, stop the Gateway, download and verify the matching release, replace the executable, then restart with
the [matching Server and SDK configuration](context-protection.md#upgrade-requirements). Follow the Server's database maintenance requirements separately. Keep the previous binary
for operational rollback; replacing a Gateway binary does not roll back Core's database.

## Gateway routing and Core access

Configure provider destinations and credentials on the Gateway. Core uses its inference profiles for its own calls. The Gateway never takes its destination from a content check, a request header or an upstream redirect. Without a subscription, a named channel or either Chat URL setting, Chat defaults to `http://127.0.0.1:9000/v1/chat/completions`. An explicitly empty Chat URL disables the route. Subscription adapters retain their fixed endpoint restrictions. Claude CLI requires a confirmed non-enforcing Core.

With enforced Core access control, grant the identity behind `PC_GATEWAY_CORE_TOKEN` the following permissions.

| Operation | Required access | Example role |
| --- | --- | --- |
| Discover `/v1/capabilities` | `server.observe` on the deployment | `server.observer` |
| Prepare context or scan content | `scope.read` on the requested Scope, and on referenced Scopes used for recall | `scope.viewer` |
| Capture completed turns | `scope.contribute` on the destination Scope | `scope.contributor` |

For deployments using `PC_GATEWAY_TARGET_BINDING=required`, review the change in destination authority before upgrading. Gateway refuses to start with that setting. Configure the approved local routes before removing it. Unset and `compatible` both use Gateway configuration. Remove `PC_GATEWAY_DEGRADE`. With successful startup discovery, `disabled` runs without content checks, observation does not block delivery, and an unavailable required scan stops the affected action. See [startup discovery and independent model traffic](deploy-server.md#startup-discovery-and-independent-model-traffic).

Model HTTP requests inherit environment proxies and bypass rules. Use `PC_GATEWAY_UPSTREAM_PROXY=direct` to disable inheritance or provide a trusted HTTP/HTTPS proxy URL. Other explicit schemes, including SOCKS, fail before listening. A proxy configuration triggers a startup warning without its value. It does not prove a request used the proxy. HTTP proxies can see model bodies and credentials, HTTPS CONNECT proxies normally see destination metadata, and intercepting proxies may see decrypted traffic. Core HTTP RPCs stay direct.

A loopback listener without `PC_GATEWAY_API_KEY` warns that local processes can invoke the model routes. Explicitly empty or invalid keys fail before listening. Core tokens can contain header-safe characters such as colons. Use separate Gateway and Core credentials. Shared credentials trigger a startup warning.

## Build from source

Check out the matching release tag and run `cargo build --locked --manifest-path gateway/Cargo.toml --release -p pc-gateway-app`.
The executable is `gateway/target/release/pc-gateway`. Source builds without distribution metadata report the Cargo package
version and an unknown commit; official release builds embed the release identity. See the
[Gateway README](https://github.com/oceanbase/powercontext/blob/master/gateway/README.md) for development and tests.
