---
title: Install the Gateway
description: Download, verify, and run a standalone Gateway without installing Rust.
---

# Install the Gateway

The Gateway is a separate executable named `pc-gateway` (`pc-gateway.exe` on Windows). It connects to a running
PowerContext Server (Core); installing the Python package does not install the Gateway. The distribution targets
Linux x86_64/arm64, macOS Intel/Apple Silicon, and Windows x64. A release contains an archive only for targets built
by its Gateway distribution workflow. Older releases, and releases published before the Windows target was added,
can lack the Windows `.zip`; use a release whose published assets include the archive you need and whose **Gateway
distribution** verification succeeded. An existing tag or `latest` alone does not mean publication has finished or
that every target is present.

## Supported platforms

| System | Architecture | Archive target | Runtime baseline |
| --- | --- | --- | --- |
| Linux | x86_64 | `x86_64-unknown-linux-gnu` | glibc 2.28+ |
| Linux | arm64 | `aarch64-unknown-linux-gnu` | glibc 2.28+ |
| macOS | Intel | `x86_64-apple-darwin` | macOS 15+ |
| macOS | Apple Silicon | `aarch64-apple-darwin` | macOS 15+ |
| Windows | x64 | `x86_64-pc-windows-msvc` | Windows 11 x64, build 22000+ |

Linux archives are not Alpine/musl builds. macOS archives are unsigned and not notarized; macOS may require
approval under its normal security controls. Windows archives are ZIP files containing `pc-gateway.exe`; Windows 10
and Windows ARM64 are outside the support matrix. A Gateway container image is not provided. CLI-backed subscription
routes still require their provider CLI and sign-in on the Gateway host.

Linux release checks cover native Ubuntu 22.04 and Rocky Linux 8 container userspace on both architectures.
Containers share the runner's kernel, so these checks do not establish compatibility with historical kernels or
entire older distributions. Core's Python and SQLite requirements and each provider CLI's requirements apply
separately from the Gateway's glibc baseline.

### Windows

Native Windows support is limited to Windows 11 x64 build 22000 or later. Core remains experimental on native Windows.
Core's Python prerequisites and database support are separate from the Gateway: a PyPI source installation requires
Python 3.11 or newer, the recommended Core installer can provision a compatible Python 3.12 and uv, and embedded
seekDB is unavailable on Windows. The Gateway executable itself needs neither Python nor Rust. Each Agent host and
provider CLI has its own requirements.

The native CI label `windows-2025` provides Windows Server 2025, not Windows 11. The native development checks for this
initial Windows implementation were executed on Windows 10 Pro 22H2 build 19045, which is outside the supported matrix;
installer tests also use fixture executables, mocked downloads and simulated OS gates. Consequently, these checks do
not certify a clean standard-user Windows 11 installation or upgrade, a published release archive, or live compatibility
with every subscription provider. Those Windows 11, published-artifact and provider/account/CLI checks must be recorded
separately for release acceptance; a debug binary, local controlled provider or successful `--version` is not that
evidence.

Windows rejects UDS configuration. Rather than introducing a Windows-only named-pipe transport, same-host combined
deployments reuse Core's existing loopback HTTP/TCP listener with explicit `PC_GATEWAY_CORE_PROXY=on` and
`PC_GATEWAY_CORE_TOKEN` authentication (loopback alone is never treated as an authentication boundary). You can
alternatively use a WSL2 Ubuntu 22.04 or newer distribution
and follow the Linux instructions **inside WSL2**, with Core and the provider CLI in that Linux environment. WSL2 is
a Linux deployment, not a native Windows build; distribution CI does not validate WSL2 host integration.

## Use the install script

Pass `--gateway` when installing PowerContext. The script installs the Gateway with the same version and performs the download and verification steps below:

```bash tab="macOS / Linux"
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --gateway
```

```powershell tab="Windows"
irm https://powercontext.oceanbase.io/install.ps1 -OutFile install.ps1
powershell -ExecutionPolicy Bypass -File .\install.ps1 --profile local --gateway
```

The executable is installed in the same directory as `powercontext` (`pc-gateway.exe` on Windows), and the script prints the PATH command for a new terminal. The version selected with `--version` also applies to the Gateway; choose a release that contains its archive. `POWERCONTEXT_GATEWAY_DOWNLOAD_URL` names an HTTPS directory that holds the same archives and `.sha256` files, such as an internal mirror. On an unsupported platform, the script exits before installing anything. If the download or verification fails, the CLI may already be installed, but the script does not install or replace the Gateway and exits with a non-zero status. The option requires a local Server installation (`--profile local`) and cannot be combined with `--profile client`. The Windows installer also checks for x64 and build 22000+ and does not stop or restart a running Gateway.

## Download and verify

Use the same release version as Core, and select a Release whose published assets contain the archive for your platform.
The examples use `<version>` as a placeholder; replace it with that release version before running the commands.
No Rust compiler or repository checkout is needed. Download the archive and its checksum, then verify before extracting
or installing:

```bash tab="macOS / Linux"
set -eu
version='<version>'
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

```powershell tab="Windows"
$Version = '<version>'
$ExpectedCommit = '<full-source-commit>'
$Target = 'x86_64-pc-windows-msvc'
$Archive = "powercontext-gateway-$Version-$Target.zip"
$Base = "https://github.com/oceanbase/powercontext/releases/download/powercontext-v$Version"
$Directory = "gateway-$Version-$Target"
New-Item -ItemType Directory -Force -Path $Directory | Out-Null
Set-Location $Directory
Invoke-WebRequest "$Base/$Archive" -OutFile $Archive
Invoke-WebRequest "$Base/$Archive.sha256" -OutFile "$Archive.sha256"
$Checksum = (Get-Content -LiteralPath "$Archive.sha256" -Raw).Trim() -split '\s+'
if ($Checksum.Count -ne 2 -or $Checksum[1] -cne $Archive) { throw 'Invalid checksum file.' }
$Actual = (Get-FileHash -LiteralPath $Archive -Algorithm SHA256).Hash.ToLowerInvariant()
if ($Actual -ne $Checksum[0].ToLowerInvariant()) { throw 'Archive SHA256 mismatch.' }
Expand-Archive -LiteralPath $Archive -DestinationPath . -Force
if ($ExpectedCommit -cnotmatch '^[0-9a-f]{40}$') { throw 'Set ExpectedCommit to the release source commit.' }
$Manifest = Get-Content -LiteralPath '.\manifest.json' -Raw | ConvertFrom-Json
if ($Manifest.format -ne 1 -or $Manifest.version -cne $Version -or
    $Manifest.source_commit -cne $ExpectedCommit -or $Manifest.target -cne $Target -or
    $Manifest.minimum_platform -cne 'Windows 11 x64' -or
    $Manifest.binary_sha256 -cnotmatch '^[0-9a-f]{64}$') {
    throw 'Gateway manifest release identity verification failed.'
}
$BinaryHash = (Get-FileHash -LiteralPath '.\pc-gateway.exe' -Algorithm SHA256).Hash.ToLowerInvariant()
if ($BinaryHash -cne $Manifest.binary_sha256) { throw 'Gateway binary hash mismatch.' }
$Reported = (& .\pc-gateway.exe --version | Out-String).Trim()
$ExpectedReport = "pc-gateway $Version ($ExpectedCommit; $Target)"
if ($LASTEXITCODE -ne 0 -or $Reported -cne $ExpectedReport) { throw 'Gateway version identity mismatch.' }
& .\pc-gateway.exe --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Gateway help verification failed.' }
$Destination = Join-Path $HOME '.local\bin'
New-Item -ItemType Directory -Force -Path $Destination | Out-Null
Copy-Item -LiteralPath '.\pc-gateway.exe' -Destination (Join-Path $Destination 'pc-gateway.exe') -Force
$env:PATH = "$Destination;$env:PATH"
```

`--version` prints the PowerContext release version, full source commit and Rust target; `--help` works without Core.
Set `$ExpectedCommit` to the full source commit published for the selected Release before running the manual Windows
verification. For a complete five-target Release, use the `source_commit` in `powercontext-gateway-manifest.json`; also
compare the archive hash with `powercontext-gateway-SHA256SUMS` when that catalog is available. The commands above
verify the archive checksum, required manifest fields, binary SHA256, exact version identity and help exit status before
copying the executable. The archive also contains the project license and Gateway documentation. Older or partial
Releases can contain only individual archives and `.sha256` files. Checksums detect changed bytes; they are not code
signatures. Add the installation directory to PATH for new terminals if it is not already present.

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

The default Gateway listener is loopback. On Linux or macOS, for a combined deployment, replace
`PC_GATEWAY_CORE_BASE` with `PC_GATEWAY_CORE_UDS=/path/to/core.sock`; Core must already be listening on that private
socket. On Windows, leave `PC_GATEWAY_CORE_BASE` set to the Core URL and explicitly enable HTTP forwarding:

```powershell
$env:PC_GATEWAY_CORE_BASE = 'http://127.0.0.1:8000'
$env:PC_GATEWAY_CORE_PROXY = 'on'
.\pc-gateway.exe
```

Port discovery is explicit: configure Core with `POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1` and a fixed
`POWERCONTEXT_SERVER_HTTP_PORT`, and use the same port in `PC_GATEWAY_CORE_BASE` (`8000` in the example). The Gateway
does not allocate or discover the Core listener port and does not read Core's `.env` file; the two settings must agree.
Set `PC_GATEWAY_CORE_TOKEN` to the same valid Core service credential used by Core's legacy Bearer authentication, or
to another authenticated identity authorized for the required Scope. Also set the Scope, upstream profile, upstream
URL and provider key in the same PowerShell session as shown in the standalone example. Do not set
`PC_GATEWAY_CORE_UDS` on Windows. HTTP proxy mode accepts plain HTTP Core bases on loopback hosts such as `127.0.0.1`,
`::1`, or `localhost`, with an optional port and path prefix; HTTPS, remote hosts, URL credentials, query strings and
fragments are rejected. Combined HTTP forwarding has the same Core-route and conversation-injection behavior as UDS.
`PC_GATEWAY_API_KEY` protects model routes and is required for a non-loopback listener. Loopback placement is not an
authentication boundary. The Gateway key does not replace Core's credentials for forwarded API, MCP or Dashboard
routes, and `PC_GATEWAY_CORE_TOKEN` is not substituted for the client's Core credential. See
[authentication boundaries](deploy-server.md#gateway-authentication-boundaries).

`curl --fail http://127.0.0.1:8787/healthz` (`curl.exe` in Windows PowerShell) checks the Gateway listener only. In a
combined UDS or Windows HTTP-proxy deployment, an authenticated request to `/v1/server-info` through the Gateway should
return the same Server identity as Core. Standalone HTTP mode does not forward Core routes. Provider/model acceptance
remains separate from startup and connection checks.

For an upgrade, stop the Gateway, download and verify the matching release, replace the executable, then restart with
the existing configuration. On Windows, press Ctrl-C in its console or run `pc-gateway.exe stop <pid>`, then confirm
that the process has exited before replacing the EXE. The stop command only signals shutdown; drain and total exit
deadlines are 25 and 30 seconds after the Gateway receives the first stop signal, excluding stop-CLI startup time.
An installer failure before the replacement step leaves an existing Gateway EXE unchanged. For a download, checksum,
manifest, version or help error, correct the release/network problem and rerun the installer. For a replacement error
caused by a running Gateway, stop it, confirm that it has exited, and rerun. If a manual copy or replacement fails, stop
the process if necessary and restore the saved previous EXE before restarting it. A failed first installation may leave
no Gateway EXE while the separately installed Core CLI remains available. Follow the Server's database maintenance
requirements separately. Keep the previous binary for operational rollback; replacing a Gateway binary does not roll
back Core's database.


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
On Linux or macOS, the executable is `gateway/target/release/pc-gateway`; on Windows it is
`gateway\target\release\pc-gateway.exe` (Rust's MSVC toolchain and Visual Studio C++ build tools are required). Source
builds without distribution metadata report the Cargo package version and an unknown commit; official release builds
embed the release identity. See the
[Gateway README](https://github.com/oceanbase/powercontext/blob/master/gateway/README.md) for development and tests.
