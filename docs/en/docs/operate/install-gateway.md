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

## Set up the Gateway key

Run this once before starting the services, or during an upgrade. It uses the two environment files from the
[Agent installation guide](../get-started/agent-install.md). Pass your existing file paths if they differ. It reuses
`PC_GATEWAY_API_KEY` from `gateway.env` or generates one, and sets the Server's callback Authorization header to that
key when a callback URL is configured. Point host launchers to `gateway.env` as shown in the Agent installation guide.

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

## Connect to Core

Core HTTP RPCs connect directly and ignore `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and their lowercase variants, so Core credentials and verdicts do not pass through an ambient proxy. Model HTTP requests still use environment proxy settings.

Start Core first using [Server deployment](deploy-server.md). For a standalone Gateway connected to Core over HTTP,
configure an accessible Scope and an upstream provider, then run:

```bash
PC_GATEWAY_CORE_BASE=http://127.0.0.1:8000 \
PC_GATEWAY_API_KEY="$GATEWAY_CLIENT_TOKEN" \
PC_GATEWAY_DEFAULT_SCOPE=your-scope \
PC_GATEWAY_UPSTREAM_PROFILE=approved-provider \
PC_GATEWAY_UPSTREAM_URL_CHAT=https://provider.example/v1/chat/completions \
PC_GATEWAY_UPSTREAM_API_KEY_CHAT="$PROVIDER_API_KEY" \
pc-gateway
```

The default Gateway listener is loopback. For a combined deployment, replace `PC_GATEWAY_CORE_BASE` with
`PC_GATEWAY_CORE_UDS=/path/to/core.sock`; Core must already be listening on that private socket.
`PC_GATEWAY_API_KEY` protects model routes on every listener, including loopback. With Core explicitly authorizing
independent execution, leave `PC_GATEWAY_CORE_TOKEN` unset as in this example. In a managed deployment set it to the
Gateway service credential, distinct from the Gateway key, and [grant that identity access to the selected Scopes](deploy-server.md#gateway-service-permissions).
Forwarded API, MCP and Dashboard requests use their own Core credentials.

In compatible mode, the Gateway uses the configured upstream URL variables (`PC_GATEWAY_UPSTREAM_URL_CHAT`,
`PC_GATEWAY_UPSTREAM_URL_RESPONSES`, or the legacy `PC_GATEWAY_UPSTREAM_URL`). Profile names remain labels in
Core checks. Required mode uses the endpoint and protocol approved by Core for each send. See
[optional Core target binding](#optional-core-target-binding) for mode selection and proxy configuration.
`PC_GATEWAY_DEGRADE=passthrough` requests degraded sends only in compatible mode when Core confirms a
non-enforcing deployment.

Use a matching Core release. For managed execution the Gateway binds Core's capabilities and `gateway.bound-execution`
contract to one authenticated service principal and Server ID. `PC_GATEWAY_DEFAULT_SCOPE` (defaults to
`gateway:default`) supplies the Scope only when `X-PowerContext-Scope-ID` is absent. A single Gateway can serve
multiple authorized Scopes; one Gateway key is not a multi-user isolation boundary.

`curl --fail http://127.0.0.1:8787/healthz` checks Gateway process liveness. Use
`curl -sS -w '\nHTTP %{http_code}\n' http://127.0.0.1:8787/readyz` to see whether model routes have started.
Temporary discovery failures recover in the background. If `restart_required` is true, correct the configuration
or Core condition and restart the Gateway.
In a combined UDS deployment, Core's `/health/live` and `/health/ready` are forwarded unchanged. Standalone HTTP mode
does not forward Core routes. See [Gateway health probes](deploy-server.md#gateway-health-probes) for failure reasons
and recovery. Provider/model acceptance remains separate from readiness.

For an upgrade, stop the Gateway, replace the executable with the matching release, and run [Gateway key setup](#set-up-the-gateway-key).
Update local host launchers that used a placeholder key to read the saved key. If the callback is enabled, reload the
Server's environment before restarting the Gateway. For a registered personal Server use `powercontext service install`
with the same `--env-file`. Follow the Server's [database maintenance requirements](database-migrations.md).


## Optional Core target binding

The default `PC_GATEWAY_TARGET_BINDING=compatible` preserves configured upstream URLs and the two-phase checks on managed routes. Without a subscription or either Chat URL setting, Chat defaults to `http://127.0.0.1:9000/v1/chat/completions`; an explicitly empty Chat URL disables that route. Managed routes require the fixed service identity and per-Scope invocation grants described in [deployment authentication](deploy-server.md#gateway-authentication-boundaries).

The selected mode determines the deployment's destination source:

| Mode | Destination source | Core unavailable after startup |
| --- | --- | --- |
| Unset or `compatible` | Configured Gateway URL; Core checks do not establish that it matches the Core profile | Pause by default; marked memory-free fallback only with explicit `passthrough` and a startup-confirmed non-enforcing Core |
| `required` | Endpoint and matching protocol from each Core send admission, including every retry; no Gateway URL fallback | Pause; no degraded send |

Compatibility warnings do not establish destination equality. Required mode binds each admitted send to its Core-resolved endpoint; this does not prove exclusive delivery through proxies or provider account/region identity. See [the target-binding requirements](https://github.com/oceanbase/powercontext/issues/2460) for the broader contract.

Set `PC_GATEWAY_TARGET_BINDING=required` to use Core as the destination source. Core must advertise `powercontext.context-target.v1`, have target profiles in its inference protection configuration, and run enforced access control. `PC_GATEWAY_CORE_TOKEN` must authenticate an enforced service principal with `server.observe` (`server.observer`) on the Server and `gateway.invoke` (`gateway.user`) on every requested Scope. Checks also require `scope.read`, for example through `scope.viewer`, on each requested Scope. Capture additionally needs `scope.contribute`, for example through `scope.contributor`. Configure matching endpoint, model and protocol values in each Core profile. Chat uses `PC_GATEWAY_UPSTREAM_PROFILE` (default `default`); Responses uses `PC_GATEWAY_UPSTREAM_PROFILE_RESPONSES` and otherwise the Chat profile name. Use separate profiles when serving different protocols.

Both modes use a private UDS, HTTPS, or HTTP with a literal loopback IP address such as `127.0.0.1` or `[::1]`. Required mode pauses model routes during transient discovery failures and requires a compatible capability and identity. Each initial and retry admission must return a valid endpoint and matching renderer protocol. Ordinary `PC_GATEWAY_UPSTREAM_URL*` settings are ignored in this mode. Subscription credentials retain their fixed destination constraints. Claude CLI requires compatible mode and a confirmed non-enforcing Core.

`PC_GATEWAY_DEGRADE=passthrough` keeps its existing memory-free fallback only in compatible mode when startup discovery confirms a non-enforcing Core. It does not bypass explicit Core denials or malformed verdicts. A startup warning states whether this fallback is permitted or inactive based on the discovered Core protection state. Required mode treats it as pause and logs a warning. Unknown or empty target-binding settings are configuration errors.

Model HTTP requests continue to inherit environment proxies, including bypass rules. `PC_GATEWAY_UPSTREAM_PROXY=direct` disables inheritance; an explicit HTTP/HTTPS proxy URL selects a trusted proxy instead. Other explicit proxy schemes, including SOCKS (not enabled in this build), are rejected before listening. Startup warns when proxy configuration is present without logging its value; configuration presence does not prove that a request used a proxy. Target binding does not authorize a proxy or prove exclusive delivery to the endpoint. An HTTP proxy can receive model bodies and provider credentials; an HTTPS CONNECT proxy normally observes destination metadata, and an intercepting proxy can observe decrypted traffic. Core HTTP RPCs remain direct.

Use `PC_GATEWAY_MAX_BODY_BYTES=0` to disable model traffic and run health and configured Core forwarding without model keys, upstream or subscription settings.

## Build from source

Check out the matching release tag and run `cargo build --locked --manifest-path gateway/Cargo.toml --release -p pc-gateway-app`.
The executable is `gateway/target/release/pc-gateway`. Source builds without distribution metadata report the Cargo package
version and an unknown commit; official release builds embed the release identity. See the
[Gateway README](https://github.com/oceanbase/powercontext/blob/master/gateway/README.md) for development and tests.
